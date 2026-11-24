from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize("kind,field,product_target,qualification_target", [
    ("services", "service", "product-data", "qualification-data"),
    ("vpc_services", "service_id", "00000000-0000-4000-8000-000000000aa1",
     "00000000-0000-4000-8000-000000000002"),
])
def test_release_requires_the_selected_environment_resources_and_secrets(
    tmp_path: Path, kind: str, field: str, product_target: str, qualification_target: str,
):
    web = tmp_path / "checkout/apps/web"
    (web / "scripts").mkdir(parents=True)
    source = ROOT / "apps/web"
    script = web / "scripts/cloud-release.mjs"
    shutil.copy(source / "scripts/cloud-release.mjs", script)
    shutil.copy(source / "wrangler.jsonc", web)
    (web / "node_modules").symlink_to(source / "node_modules", target_is_directory=True)
    product_path = web / "wrangler.jsonc"
    product = json.loads(product_path.read_text())
    for binding_type in ("services", "vpc_services"):
        product.pop(binding_type, None)
    product["env"] = {"review": {"services": [], "vpc_services": [], "routes": []}}
    product["vars"]["DATASETS"] = "https://data.example.test"
    product_path.write_text(json.dumps(product))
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
            env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}",
                 "COMMAND_LOG": str(log), "CLOUDFLARE_ENV": "review"},
        )

    prod_id = product["d1_databases"][0]["database_id"]
    assert run("qualification-config", prod_id).returncode == 2
    secret_path = tmp_path / "private.json"
    secrets = {key: "private-value-" * 3 for key in product["secrets"]["required"]}
    secrets["WORKOS_OPERATOR_ORGANIZATION_ID"] = "org_qualification"
    secret_path.write_text(json.dumps(secrets))
    secret_path.chmod(0o600)
    missing = run("deploy", "product", secret_path)
    assert missing.returncode == 2 and "DATASETS" in missing.stderr
    assert run("check", "product").returncode == 2
    assert not log.exists()

    product_binding = {"binding": "DATASETS", field: product_target}
    product[kind] = [product_binding]
    product["env"]["review"][kind] = [product_binding]
    product_path.write_text(json.dumps(product))
    conflict = run("deploy", "product", secret_path)
    assert conflict.returncode == 2 and "DATASETS" in conflict.stderr
    assert not log.exists()

    product["vars"].pop("DATASETS")
    product_path.write_text(json.dumps(product))
    assert run("check", "product").returncode == 0
    bound_product = run("deploy", "product", secret_path)
    assert bound_product.returncode == 0, bound_product.stderr
    assert log.read_text().splitlines()[3:6] == ["--env=", "--config", str(product_path)]
    log.unlink()
    new_id = str(uuid4())
    assert run("qualification-config", new_id).returncode == 0
    path = web / ".wrangler/qualification/wrangler.json"
    qualification = json.loads(path.read_text())
    assert qualification["routes"] == [
        {"pattern": "qualification.thesistrace.com", "custom_domain": True}
    ]
    assert qualification["d1_databases"][0]["database_id"] == new_id
    assert qualification["r2_buckets"] != product["r2_buckets"]
    assert {b["bucket_name"] for b in qualification["r2_buckets"]}.isdisjoint(
        b["bucket_name"] for b in product["r2_buckets"])
    assert qualification["name"] != product["name"]
    assert kind not in qualification
    assert "env" not in qualification
    missing = run("deploy", "qualification", secret_path)
    assert missing.returncode == 2 and "DATASETS" in missing.stderr

    shared_target = product_target.upper() if kind == "vpc_services" else product_target
    qualification[kind] = [{"binding": "DATASETS", field: shared_target}]
    path.write_text(json.dumps(qualification))
    shared = run("deploy", "qualification", secret_path)
    assert shared.returncode == 2 and "separate" in shared.stderr
    qualification[kind] = [{"binding": "DATASETS", field: "https://dataset.example.test"}]
    path.write_text(json.dumps(qualification))
    invalid = run("deploy", "qualification", secret_path)
    assert invalid.returncode == 2 and "DATASETS" in invalid.stderr

    qualification_binding = {"binding": "DATASETS", field: qualification_target}
    qualification[kind] = [qualification_binding, qualification_binding]
    path.write_text(json.dumps(qualification))
    assert run("deploy", "qualification", secret_path).returncode == 2

    qualification[kind] = [{**qualification_binding, "remote": 7}]
    path.write_text(json.dumps(qualification))
    malformed = run("deploy", "qualification", secret_path)
    assert malformed.returncode == 2 and "remote" in malformed.stderr
    assert not log.exists()

    qualification[kind] = [qualification_binding]
    path.write_text(json.dumps(qualification, sort_keys=True))
    checked = run("check", "qualification")
    assert checked.returncode == 0, checked.stderr
    assert checked.stdout.strip() == str(path)
    secret_path.write_text(json.dumps({
        key: value for key, value in secrets.items() if key != "WORKOS_OPERATOR_ORGANIZATION_ID"
    }))
    missing_secret = run("deploy", "qualification", secret_path)
    assert missing_secret.returncode == 2 and "Expected bindings" in missing_secret.stderr
    assert not log.exists()

    secret_path.write_text(json.dumps(secrets))
    result = run("deploy", "qualification", secret_path)
    assert result.returncode == 0, result.stderr
    assert log.read_text().splitlines() == [
        "exec",
        "wrangler",
        "deploy",
        "--env=",
        "--config",
        str(path),
        "--secrets-file",
        str(secret_path),
    ]
    assert "private-value" not in result.stdout + result.stderr + log.read_text()
    log.unlink()
    qualification["routes"] = product["routes"]
    path.write_text(json.dumps(qualification))
    assert run("deploy", "qualification", secret_path).returncode == 2
    assert not log.exists()
