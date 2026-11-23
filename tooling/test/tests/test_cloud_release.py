from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[3]


def test_qualification_never_selects_the_product_resources_or_deploys_with_missing_secrets(
    tmp_path: Path,
):
    web = tmp_path / "checkout/apps/web"
    (web / "scripts").mkdir(parents=True)
    source = ROOT / "apps/web"
    script = web / "scripts/cloud-release.mjs"
    shutil.copy(source / "scripts/cloud-release.mjs", script)
    shutil.copy(source / "wrangler.jsonc", web)
    product = json.loads((web / "wrangler.jsonc").read_text())
    log = tmp_path / "commands"
    pnpm = tmp_path / "pnpm"
    pnpm.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$COMMAND_LOG"\n')
    pnpm.chmod(0o700)

    def run(*args):
        return subprocess.run(
            ["node", script, *args],
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "COMMAND_LOG": str(log)},
        )

    prod_id = product["d1_databases"][0]["database_id"]
    assert run("qualification-config", prod_id).returncode == 2
    new_id = str(uuid4())
    assert run("qualification-config", new_id).returncode == 0
    path = web / ".wrangler/qualification/wrangler.json"
    qualification = json.loads(path.read_text())
    assert qualification["routes"] == [
        {"pattern": "qualification.thesistrace.com", "custom_domain": True}
    ]
    assert qualification["d1_databases"][0]["database_id"] == new_id
    assert qualification["r2_buckets"] != product["r2_buckets"]
    assert not set(b["bucket_name"] for b in qualification["r2_buckets"]) & set(
        b["bucket_name"] for b in product["r2_buckets"]
    )
    assert qualification["name"] != product["name"]
    secret_path = tmp_path / "private.json"
    secrets = {key: "private-value-" * 3 for key in product["secrets"]["required"]}
    secrets.pop("WORKOS_OPERATOR_ORGANIZATION_ID")
    secret_path.write_text(json.dumps(secrets))
    secret_path.chmod(0o600)
    assert run("deploy", "qualification", secret_path).returncode == 2
    assert not log.exists()
    secrets["WORKOS_OPERATOR_ORGANIZATION_ID"] = "org_qualification"
    secret_path.write_text(json.dumps(secrets))
    result = run("deploy", "qualification", secret_path)
    assert result.returncode == 0, result.stderr
    assert log.read_text().splitlines() == [
        "exec",
        "wrangler",
        "deploy",
        "--config",
        str(path),
        "--secrets-file",
        str(secret_path),
    ]
    assert "private-value" not in result.stdout + result.stderr + log.read_text()
    qualification["routes"] = product["routes"]
    path.write_text(json.dumps(qualification))
    assert run("deploy", "qualification", secret_path).returncode == 2
