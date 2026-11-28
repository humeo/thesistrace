import json
import socket
from functools import partial
from pathlib import Path

import anyio
import httpx
import uvicorn
from core_runtime import (
    TEST_RESEARCHER,
    drop_product_schemas,
    isolated_core_settings,
)
from mcp_http_fixture import _app, _DeterministicOAuthIssuer
from mcp_types.version import LATEST_HANDSHAKE_VERSION
from test_policy_backtest import monthly_cash

from thesistrace._postgres import PostgresDatabase
from thesistrace.entrypoints.schema import initialize_core
from thesistrace.research_agent.mcp_server import RESEARCH_AGENT_MAX_WIRE_REQUEST_BYTES
from thesistrace.research_authoring import ResearchAuthoringService
from thesistrace.research_authoring.batches import BatchCommand
from thesistrace.research_authoring.catalog import definitions
from thesistrace.research_authoring.programs import RUNTIME_REF
from thesistrace.research_kernel.strategy_program_runtime import get_strategy_runtime
from thesistrace.researcher import ResearcherService


def _prepare(tmp_path):
    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    settings.batch_attempt_control_directory.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        ResearcherService(database).bootstrap(TEST_RESEARCHER)
    finally:
        database.close()
    return settings


def test_maximum_framework_batch_reaches_authorization_over_chunked_real_http(tmp_path: Path):
    settings = _prepare(tmp_path)
    issuer = _DeterministicOAuthIssuer()
    app = _app(settings, issuer)
    constraints = ResearchAuthoringService().constraints()
    modules = {}
    for stage in constraints.framework.stages:
        prefix = stage.source_template + "#"
        source = prefix + "\x01" * (constraints.python_program.maximum_source_bytes - len(prefix))
        get_strategy_runtime().validate(source)
        modules[stage.stage] = {
            "kind": "python",
            "program": {"runtime_ref": RUNTIME_REF, "source": source},
        }
    scheduled = monthly_cash({"catalog_ref": definitions()[0]}, ["2026-08-03"] * 22)
    plan = scheduled["plan"]
    plan["task"]["strategy"]["policy"] = {
        "kind": "framework",
        "universe_ref": "top300",
        "signals": {},
        "modules": modules,
    }
    batch = {
        "batch_kind": "independent_strategies",
        "request_id": "legal-chunked-framework-batch",
        "scope": {"period": scheduled["run"]["period"], "universe_ref": "top300"},
        "items": [
            {
                "item_key": str(index),
                "plan": plan,
                "initial_state": scheduled["run"]["initial_state"],
            }
            for index in range(20)
        ],
    }
    BatchCommand.model_validate(batch)
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "submit_research_batch", "arguments": batch},
        },
        separators=(",", ":"),
    ).encode()
    assert 29 * 1024**2 < len(body) < RESEARCH_AGENT_MAX_WIRE_REQUEST_BYTES

    async def exercise():
        async with app.router.lifespan_context(app):
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                server = uvicorn.Server(
                    uvicorn.Config(
                        app,
                        lifespan="off",
                        access_log=False,
                        log_level="warning",
                    )
                )
                async with anyio.create_task_group() as group:
                    group.start_soon(partial(server.serve, sockets=[listener]))
                    try:
                        with anyio.fail_after(10):
                            while not server.started:
                                await anyio.sleep(0.01)

                        async def chunks():
                            for offset in range(0, len(body), 64 * 1024):
                                yield body[offset : offset + 64 * 1024]
                                await anyio.sleep(0.001)

                        async with httpx.AsyncClient(timeout=30) as client:
                            response = await client.post(
                                f"http://127.0.0.1:{listener.getsockname()[1]}/mcp",
                                content=chunks(),
                                headers={
                                    "Host": "core.test",
                                    "Origin": "https://codex.test",
                                    "Authorization": f"Bearer {issuer.issue()}",
                                    "Content-Type": "application/json",
                                    "Accept": "application/json, text/event-stream",
                                    "MCP-Protocol-Version": LATEST_HANDSHAKE_VERSION,
                                },
                            )
                        assert response.status_code == 200, response.text
                        result = response.json()["result"]
                        assert result["isError"] is True
                        assert result["structuredContent"]["error"]["code"] == "FORBIDDEN"
                    finally:
                        server.should_exit = True

    try:
        anyio.run(exercise)
    finally:
        drop_product_schemas(settings)
