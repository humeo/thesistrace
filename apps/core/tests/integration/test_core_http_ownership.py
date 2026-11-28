from __future__ import annotations

from uuid import UUID

from fastapi.testclient import TestClient

from thesistrace._postgres import PostgresDatabase
from thesistrace.entrypoints.authentication import InvalidLoginSession
from thesistrace.entrypoints.http import create_app
from thesistrace.entrypoints.runtime import CoreSettings
from thesistrace.entrypoints.schema import CORE_SCHEMAS, initialize_core
from thesistrace.researcher import ResearcherIdentity

PUBLIC_ORIGIN = "https://ownership.test"
RESEARCHER_A = ResearcherIdentity(
    researcher_id=UUID("40000000-0000-4000-8000-000000000004"),
    email="http-owner-a@example.test",
    display_label="HTTP Owner A",
)
RESEARCHER_B = ResearcherIdentity(
    researcher_id=UUID("50000000-0000-4000-8000-000000000005"),
    email="http-owner-b@example.test",
    display_label="HTTP Owner B",
)


class CookieIdentityVerifier:
    async def verify(self, cookie: str | None) -> ResearcherIdentity:
        identities = {
            "session=owner-a": RESEARCHER_A,
            "session=owner-b": RESEARCHER_B,
        }
        try:
            return identities[cookie]
        except KeyError as error:
            raise InvalidLoginSession from error


def test_two_researchers_have_http_success_and_known_id_non_enumeration() -> None:
    settings = CoreSettings.from_environment()
    _drop_core_schemas(settings.database_url)
    initialize_core(settings.database_url)
    app = create_app(
        settings,
        auth_verifier=CookieIdentityVerifier(),
        public_origin=PUBLIC_ORIGIN,
    )
    headers_a = {"cookie": "session=owner-a", "origin": PUBLIC_ORIGIN}
    headers_b = {"cookie": "session=owner-b", "origin": PUBLIC_ORIGIN}

    with TestClient(app) as client:
        for headers, identity in (
            (headers_a, RESEARCHER_A),
            (headers_b, RESEARCHER_B),
        ):
            bootstrap = client.post("/api/researcher/bootstrap", headers=headers)
            assert bootstrap.status_code == 200
            assert bootstrap.json()["researcher_id"] == str(identity.researcher_id)

        folder = client.post(
            "/api/research-folders",
            headers=headers_a,
            json={"request_id": "owner-a", "name": "Owner A Folder"},
        )
        assert folder.status_code == 201
        assert client.get(
            "/api/research-folders",
            headers={"cookie": "session=owner-a"},
        ).status_code == 200
        assert client.patch(
            f"/api/research-folders/{folder.json()['folder_id']}",
            headers=headers_b,
            json={"request_id": "owner-b", "name": "Owner B Cannot See This"},
        ).status_code == 404

        assert all(
            item["folder_id"] != folder.json()["folder_id"]
            for item in client.get("/api/research-folders", headers=headers_b).json()["items"]
        )


def _drop_core_schemas(database_url: str) -> None:
    database = PostgresDatabase(database_url)
    database.open()
    try:
        with database.transaction() as transaction:
            for schema in reversed((*CORE_SCHEMAS, "thesistrace_meta")):
                transaction.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
    finally:
        database.close()
