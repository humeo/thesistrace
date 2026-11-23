from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ["node", ROOT / "tooling/dev/runtime.mjs", "production"]

VALID_ENVIRONMENT = """\
THESISTRACE_ENVIRONMENT=production
THESISTRACE_COMPUTE_IMAGE=thesistrace-compute:abcdef0123
THESISTRACE_INTERNAL_API_ORIGIN=https://gateway.example.test
THESISTRACE_S3_ENDPOINT_URL=https://account.r2.cloudflarestorage.com
THESISTRACE_S3_BUCKET=thesistrace-research
THESISTRACE_S3_ACCESS_KEY_ID=fixture-id
THESISTRACE_S3_SECRET_ACCESS_KEY=fixture-secret
THESISTRACE_TUSHARE_TOKEN=fixture-vendor-key
THESISTRACE_RESEARCH_NODE_A_TOKEN=distinct-fixture-research-node-a-0001
THESISTRACE_RESEARCH_NODE_B_TOKEN=distinct-fixture-research-node-b-0002
THESISTRACE_DATA_NODE_TOKEN=distinct-fixture-dataset-node-c-0003
"""


def _run(
    tmp_path: Path,
    environment_file: Path,
    action: str,
    *,
    stat_result: str,
    command: list[str | Path] | None = None,
    docker_program: str | None = None,
    command_log: Path | None = None,
    environment_log: Path | None = None,
    ambient_overrides: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    # The CLI uses Node's filesystem metadata, not a shell stat subprocess.
    # Only ownership is simulated on non-root developer machines; parsing is real.
    uid, mode = stat_result.split(":")
    prelude = tmp_path / "filesystem-metadata.mjs"
    prelude.write_text(
        "import fs from 'node:fs'; import {syncBuiltinESMExports} from 'node:module';"
        "const original=fs.lstatSync;fs.lstatSync=(...args)=>{const stat=original(...args);"
        f"if(String(args[0])==={json.dumps(str(environment_file))}){{stat.uid={int(uid)};"
        f"stat.mode=(stat.mode & ~0o777)|0o{mode};}}return stat;}};syncBuiltinESMExports();"
    )
    docker = bin_dir / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        'if [ -n "${PRODUCTION_RUNTIME_ENV_LOG-}" ]; then\n'
        "  printf 'public_origin=%s\\nauth_secret=%s\\ntushare_token=%s\\n' "
        '"${THESISTRACE_INTERNAL_API_ORIGIN-unset}" '
        '"${BETTER_AUTH_SECRET-unset}" '
        '"${THESISTRACE_TUSHARE_TOKEN-unset}" >>"$PRODUCTION_RUNTIME_ENV_LOG"\n'
        "  printf 'agent_registry=%s\\nagent_provider=%s\\n' "
        '"${THESISTRACE_AGENT_MODEL_REGISTRY-unset}" '
        '"${THESISTRACE_AGENT_OPENAI_API_KEY-unset}" >>"$PRODUCTION_RUNTIME_ENV_LOG"\n'
        "  printf 'mcp_private_key=%s\\n' "
        '"${THESISTRACE_MCP_SIGNING_PRIVATE_JWK-unset}" >>"$PRODUCTION_RUNTIME_ENV_LOG"\n'
        "fi\n"
        'if [ -n "${PRODUCTION_RUNTIME_COMMAND_LOG-}" ]; then\n'
        '  printf \'%s\\n\' "docker $*" >>"$PRODUCTION_RUNTIME_COMMAND_LOG"\n'
        "fi\n"
    )
    if docker_program is not None:
        docker.write_text(docker_program)
    docker.chmod(0o755)
    environment = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "THESISTRACE_ENV_FILE": str(environment_file),
        "NODE_OPTIONS": f"--import={prelude}",
    }
    if command_log is not None:
        environment["PRODUCTION_RUNTIME_COMMAND_LOG"] = str(command_log)
    if environment_log is not None:
        environment["PRODUCTION_RUNTIME_ENV_LOG"] = str(environment_log)
    if ambient_overrides is not None:
        environment.update(ambient_overrides)
    return subprocess.run(
        command if command is not None else [*SCRIPT, action],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
