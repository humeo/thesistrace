from __future__ import annotations

import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from mcp.client import Client
from mcp.client.stdio import StdioServerParameters, stdio_client
from research_agent_mcp_runtime import (
    core_environment,
)

from thesistrace.entrypoints.research_agent_mcp import (
    RESEARCH_CANCEL_ENABLE_ENVIRONMENT,
)
from thesistrace.entrypoints.runtime import (
    CoreSettings,
)


@asynccontextmanager
async def _mcp_client(
    settings: CoreSettings,
    stderr_path: Path,
    *,
    enable_research_cancel: bool = False,
    environment: dict[str, str] | None = None,
) -> AsyncIterator[Client]:
    executable = Path(sys.executable).with_name("thesistrace-research-agent-mcp")
    stderr_path.parent.mkdir(parents=True, exist_ok=True)
    with stderr_path.open("w+") as errlog:
        async with Client(
            stdio_client(
                StdioServerParameters(
                    command=str(executable),
                    cwd=Path.cwd(),
                    env={
                        **core_environment(settings),
                        **({} if environment is None else environment),
                        **(
                            {RESEARCH_CANCEL_ENABLE_ENVIRONMENT: "true"}
                            if enable_research_cancel
                            else {}
                        ),
                    },
                ),
                errlog=errlog,
            )
        ) as client:
            yield client
