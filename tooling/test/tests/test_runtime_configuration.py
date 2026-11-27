from __future__ import annotations

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def test_live_tushare_reads_only_its_private_token(tmp_path: Path) -> None:
    config = tmp_path / "operator.env"
    config.write_text("THESISTRACE_TUSHARE_TOKEN=fixture-provider-token\nRESEND_API_KEY=unrelated\n")
    config.chmod(0o600)
    uv = tmp_path / "uv"
    uv.write_text(
        "#!/bin/sh\n"
        'test "$THESISTRACE_TUSHARE_TOKEN" = fixture-provider-token && '
        'test -z "${RESEND_API_KEY-}" && '
        'test "$*" = "run --project apps/core python apps/core/tools/check_live_tushare.py"\n'
    )
    uv.chmod(0o700)
    environment = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}",
                   "THESISTRACE_ENV_FILE": str(config), "THESISTRACE_TUSHARE_TOKEN": "ambient"}
    command = ["node", ROOT / "tooling/config/cli.mjs", "live-tushare"]
    result = subprocess.run(command, env=environment, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    config.write_text("THESISTRACE_TUSHARE_TOKEN=\n")
    missing = subprocess.run(command, env=environment, capture_output=True, text=True)
    assert missing.returncode == 2 and "CONFIG_VALUE_MISSING" in missing.stderr
    assert "ambient" not in missing.stderr


def test_private_configuration_and_templates_have_distinct_git_policies() -> None:
    result = subprocess.run(
        ["git", "check-ignore", "--no-index", ".env", "local.env", ".env.private",
         "apps/web/.dev.vars.local", ".env.example"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.stdout.splitlines() == [
        ".env", "local.env", ".env.private", "apps/web/.dev.vars.local",
    ]
    dockerignore = (ROOT / ".dockerignore").read_text().splitlines()
    assert ".env" in dockerignore
    assert "**/*.env" in dockerignore
    assert "**/.dev.vars.*" in dockerignore
    assert "**/.wrangler" in dockerignore
