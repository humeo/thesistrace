from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from itertools import count

import httpx2
import jwt
from core_runtime import TEST_RESEARCHER
from jwt import PyJWTError
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.auth.provider import AccessToken

from thesistrace.entrypoints.http import create_app
from thesistrace.entrypoints.runtime import CoreSettings
from thesistrace.operational_events import OperationalEvent
from thesistrace.research_agent import (
    RESEARCH_AGENT_TOOL_NAMES,
    ResearchAgentHTTPConfiguration,
    ResearchAgentScope,
)

_ISSUER_URL = "https://issuer.test/"
_RESOURCE_URL = "https://core.test/mcp"
_TRUSTED_ORIGIN = "https://codex.test"
_TEST_NOW = 2_000_000_000
_SIGNING_KEY = "deterministic-local-oauth-signing-key"


class _DeterministicOAuthIssuer:
    def __init__(self) -> None:
        self._grant_overrides: dict[str, tuple[str, ...]] = {}
        self._token_ids = count()

    def issue(
        self,
        *,
        scopes: tuple[str, ...] = (ResearchAgentScope.RESEARCH_READ.value,),
        lifetime_seconds: int = 120,
        not_before_seconds: int = 0,
        issuer: str = _ISSUER_URL,
        audience: str = _RESOURCE_URL,
        signing_key: str = _SIGNING_KEY,
    ) -> str:
        return jwt.encode(
            {
                "iss": issuer,
                "aud": audience,
                "sub": str(TEST_RESEARCHER.researcher_id),
                "client_id": "codex_test_client",
                "iat": _TEST_NOW,
                "nbf": _TEST_NOW + not_before_seconds,
                "exp": _TEST_NOW + lifetime_seconds,
                "jti": f"token_{next(self._token_ids)}",
                "scope": " ".join(scopes),
            },
            signing_key,
            algorithm="HS256",
        )

    def replace_grant(self, token: str, scopes: tuple[str, ...]) -> None:
        self._grant_overrides[token] = scopes

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            claims = jwt.decode(
                token,
                _SIGNING_KEY,
                algorithms=["HS256"],
                issuer=_ISSUER_URL,
                audience=_RESOURCE_URL,
                options={
                    "require": [
                        "iss",
                        "aud",
                        "sub",
                        "client_id",
                        "iat",
                        "nbf",
                        "exp",
                        "jti",
                        "scope",
                    ],
                    "verify_exp": False,
                    "verify_iat": False,
                    "verify_nbf": False,
                },
            )
        except PyJWTError:
            return None
        temporal_claims = (claims["iat"], claims["nbf"], claims["exp"])
        if any(type(value) is not int for value in temporal_claims):
            return None
        if claims["iat"] > _TEST_NOW or claims["nbf"] > _TEST_NOW:
            return None
        if claims["exp"] <= _TEST_NOW:
            return None
        if not isinstance(claims["scope"], str):
            return None
        scopes = self._grant_overrides.get(token, tuple(claims["scope"].split()))
        return AccessToken(
            token=token,
            client_id=claims["client_id"],
            scopes=list(scopes),
            expires_at=claims["exp"],
            resource=_RESOURCE_URL,
            subject=claims["sub"],
            claims={"iss": claims["iss"], "jti": claims["jti"]},
        )


def _app(
    settings: CoreSettings,
    issuer: _DeterministicOAuthIssuer,
    *,
    deployment_tool_allowlist: frozenset[str] = RESEARCH_AGENT_TOOL_NAMES,
    events: list[OperationalEvent] | None = None,
    event_sink=None,
):
    selected_event_sink = (
        event_sink
        if event_sink is not None
        else (lambda _event: None)
        if events is None
        else events.append
    )
    return create_app(
        settings,
        event_sink=selected_event_sink,
        enable_research_agent_http=True,
        research_agent_http=ResearchAgentHTTPConfiguration(
            token_verifier=issuer,
            issuer_url=_ISSUER_URL,
            resource_server_url=_RESOURCE_URL,
            deployment_tool_allowlist=deployment_tool_allowlist,
            allowed_hosts=("core.test",),
            supported_scopes=frozenset(ResearchAgentScope),
            allowed_origins=(_TRUSTED_ORIGIN,),
        ),
    )


@asynccontextmanager
async def _mcp_client(app, token: str) -> AsyncIterator[Client]:
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app),
        base_url="https://core.test",
        headers={
            "Authorization": f"Bearer {token}",
            "Origin": _TRUSTED_ORIGIN,
        },
    ) as http_client:
        async with Client(
            streamable_http_client(
                _RESOURCE_URL,
                http_client=http_client,
            ),
            mode="legacy",
        ) as client:
            yield client
