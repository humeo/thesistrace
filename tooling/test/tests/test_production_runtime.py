from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
from pathlib import Path

import pytest
from production_configuration_fixtures import VALID_ENVIRONMENT, _run

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ["node", ROOT / "tooling/dev/runtime.mjs", "production"]


@pytest.mark.parametrize("mode", ["production", "qualification"])
@pytest.mark.parametrize(
    ("action", "value", "arguments"),
    [
        ("update-data", "2026-11-20", "market update --through 2026-11-20"),
        ("adopt-data", "data_" + "1" * 64, "market adopt --data-ref data_" + "1" * 64),
    ],
)
def test_market_commands_run_once_on_an_explicit_retained_volume(
    tmp_path: Path, mode: str, action: str, value: str, arguments: str
) -> None:
    config = tmp_path / "market.env"
    config.write_text(
        f"THESISTRACE_ENVIRONMENT={mode}\nTHESISTRACE_COMPUTE_IMAGE=compute:abcdef0\n"
        "THESISTRACE_DATA_VOLUME=retained-ashares\n"
        + ("THESISTRACE_TUSHARE_TOKEN=fixture-vendor-token\n" if action == "update-data" else "")
    )
    config.chmod(0o600)
    log = tmp_path / "docker.log"
    command = ["node", ROOT / "tooling/dev/runtime.mjs", mode, action, value]
    result = _run(tmp_path, config, action, stat_result="0:600", command=command, command_log=log)
    assert result.returncode == 0, result.stderr
    calls = log.read_text().splitlines()
    assert len(calls) == 1
    assert "compose.market.yaml run --rm --no-deps -T " + arguments in calls[0]
    assert "fixture-vendor-token" not in calls[0]
    config.write_text(config.read_text().replace("THESISTRACE_DATA_VOLUME=retained-ashares\n", ""))
    result = _run(tmp_path, config, action, stat_result="0:600", command=command, command_log=log)
    assert result.returncode == 2 and "THESISTRACE_DATA_VOLUME" in result.stderr
    assert log.read_text().splitlines() == calls


def test_production_runtime_validates_before_rendering_or_starting(
    tmp_path: Path,
) -> None:
    environment_file = tmp_path / "production.env"
    environment_file.write_text(VALID_ENVIRONMENT)
    environment_file.chmod(0o600)
    command_log = tmp_path / "docker.log"
    completed = _run(
        tmp_path,
        environment_file,
        "up",
        stat_result="0:600",
        command_log=command_log,
    )

    assert completed.returncode == 0, completed.stderr
    commands = command_log.read_text().splitlines()
    assert len(commands) == 2
    assert "config --quiet" in commands[0]
    assert "up --detach --no-build --wait --wait-timeout 300" in commands[1]
    assert all("--env-file" in command for command in commands)
    assert "OwnerRuntime" not in command_log.read_text()
    assert completed.stdout == ""
    assert completed.stderr == ""


def test_production_runtime_prevents_ambient_security_overrides(
    tmp_path: Path,
) -> None:
    environment_file = tmp_path / "production.env"
    environment_file.write_text(VALID_ENVIRONMENT)
    environment_file.chmod(0o600)
    environment_log = tmp_path / "docker-environment.log"

    completed = _run(
        tmp_path,
        environment_file,
        "validate",
        stat_result="0:600",
        environment_log=environment_log,
        ambient_overrides={
            "BETTER_AUTH_SECRET": "ambient-secret-must-not-override",
            "THESISTRACE_AGENT_MODEL_REGISTRY": "ambient-registry-must-not-override",
            "THESISTRACE_AGENT_OPENAI_API_KEY": "ambient-provider-must-not-override",
            "THESISTRACE_MCP_SIGNING_PRIVATE_JWK": "ambient-private-key-must-not-override",
            "THESISTRACE_INTERNAL_API_ORIGIN": "http://ambient.invalid",
            "THESISTRACE_TUSHARE_TOKEN": "ambient-token-must-not-override",
        },
    )

    assert completed.returncode == 0, completed.stderr
    lines = environment_log.read_text().splitlines()
    assert lines == [
        "public_origin=https://gateway.example.test",
        "auth_secret=unset",
        "tushare_token=unset",
        "agent_registry=unset",
        "agent_provider=unset",
        "mcp_private_key=unset",
    ]
    assert "ambient" not in completed.stdout + completed.stderr


@pytest.mark.parametrize("metadata", ["501:600", "0:640"])
def test_production_runtime_rejects_non_root_or_non_0600_environment(
    tmp_path: Path,
    metadata: str,
) -> None:
    environment_file = tmp_path / "production.env"
    environment_file.write_text(VALID_ENVIRONMENT)
    environment_file.chmod(0o600)
    completed = _run(tmp_path, environment_file, "up", stat_result=metadata)

    assert completed.returncode == 2
    assert completed.stdout == ""
    assert json.loads(completed.stderr)["code"] == "PRODUCTION_ENV_FILE_PERMISSIONS_INVALID"


@pytest.mark.parametrize(
    ("replacement", "code"),
    [
        (
            "THESISTRACE_COMPUTE_IMAGE=compute:latest",
            "PRODUCTION_IMAGE_REVISION_REQUIRED",
        ),
        (
            "THESISTRACE_INTERNAL_API_ORIGIN=http://gateway.example.test",
            "PRODUCTION_ORIGIN_INVALID",
        ),
        (
            "THESISTRACE_S3_ENDPOINT_URL=https://user:pass@bucket.example",
            "PRODUCTION_ORIGIN_INVALID",
        ),
        ("THESISTRACE_DATA_VOLUME=not/a/volume", "PRODUCTION_DATA_VOLUME_REQUIRED"),
        (
            "THESISTRACE_RESEARCH_NODE_B_TOKEN=short-test-token",
            "PRODUCTION_NODE_IDENTITIES_INVALID",
        ),
        (
            "THESISTRACE_RESEARCH_NODE_B_TOKEN=distinct-fixture-research-node-a-0001",
            "PRODUCTION_NODE_IDENTITIES_INVALID",
        ),
        (
            "UNRELATED_DEPLOYMENT_SECRET=should-not-be-present",
            "CONFIG_VARIABLE_UNKNOWN",
        ),
    ],
)
def test_production_runtime_rejects_invalid_compute_configuration(
    tmp_path: Path,
    replacement: str,
    code: str,
) -> None:
    key = replacement.split("=", maxsplit=1)[0]
    source = (
        "\n".join(
            replacement if line.startswith(f"{key}=") else line
            for line in VALID_ENVIRONMENT.splitlines()
        )
        + "\n"
    )
    if not any(line.startswith(f"{key}=") for line in VALID_ENVIRONMENT.splitlines()):
        source += replacement + "\n"
    environment_file = tmp_path / "production.env"
    environment_file.write_text(source)
    environment_file.chmod(0o600)
    completed = _run(tmp_path, environment_file, "up", stat_result="0:600")

    assert completed.returncode == 2
    assert code in completed.stderr
    assert replacement.split("=", maxsplit=1)[1] not in completed.stderr


def test_production_runtime_rejects_relative_in_repository_and_duplicate_files(
    tmp_path: Path,
) -> None:
    relative = subprocess.run(
        [*SCRIPT, "up"],
        cwd=ROOT,
        env={**os.environ, "THESISTRACE_ENV_FILE": "production.env"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert relative.returncode == 2
    assert "PRODUCTION_ENV_FILE_PATH_INVALID" in relative.stderr

    repository = _run(
        tmp_path,
        ROOT / ".env.example",
        "up",
        stat_result="0:600",
    )
    assert repository.returncode == 2
    assert "PRODUCTION_ENV_FILE_PATH_INVALID" in repository.stderr

    duplicated = tmp_path / "duplicate.env"
    duplicated.write_text(VALID_ENVIRONMENT + "THESISTRACE_S3_ACCESS_KEY_ID=duplicate_fixture\n")
    duplicated.chmod(0o600)
    duplicate = _run(tmp_path, duplicated, "up", stat_result="0:600")
    assert duplicate.returncode == 2
    assert "CONFIG_VARIABLE_DUPLICATED" in duplicate.stderr


def test_node_registration_is_private_repeatable_and_rejects_implicit_rotation(
    tmp_path: Path,
) -> None:
    config = tmp_path / "compute.env"
    config.write_text(VALID_ENVIRONMENT)
    config.chmod(0o600)
    result = _run(tmp_path, config, "node-identities", stat_result="0:600")
    assert result.returncode == 0, result.stderr
    values = dict(line.split("=", 1) for line in VALID_ENVIRONMENT.splitlines())
    for key in (
        "THESISTRACE_RESEARCH_NODE_A_TOKEN",
        "THESISTRACE_RESEARCH_NODE_B_TOKEN",
        "THESISTRACE_S3_SECRET_ACCESS_KEY",
    ):
        assert values[key] not in result.stdout
    with sqlite3.connect(":memory:") as db:
        migration = next((ROOT / "apps/web/migrations").glob("*compute_lease*.sql")).read_text()
        db.execute(migration.split(";", 1)[0])
        db.execute(result.stdout)
        db.execute(result.stdout)
        expected = hashlib.sha256(values["THESISTRACE_RESEARCH_NODE_A_TOKEN"].encode()).hexdigest()
        assert db.execute(
            "SELECT token_sha256 FROM compute_nodes WHERE node_id='research-a'"
        ).fetchone() == (expected,)
        assert db.execute("SELECT count(*) FROM compute_nodes").fetchone() == (2,)
        config.write_text(
            VALID_ENVIRONMENT.replace(values["THESISTRACE_RESEARCH_NODE_B_TOKEN"], "x" * 48)
        )
        changed = _run(tmp_path, config, "node-identities", stat_result="0:600")
        assert changed.returncode == 0, changed.stderr
        original = db.execute("SELECT * FROM compute_nodes ORDER BY node_id").fetchall()
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(changed.stdout)
        assert db.execute("SELECT * FROM compute_nodes ORDER BY node_id").fetchall() == original


def test_qualification_compute_checks_the_environment_before_starting(tmp_path: Path) -> None:
    config = tmp_path / "qualification.env"
    config.write_text(
        VALID_ENVIRONMENT.replace("ENVIRONMENT=production", "ENVIRONMENT=qualification")
    )
    config.chmod(0o600)
    log = tmp_path / "docker.log"
    command = ["node", ROOT / "tooling/dev/runtime.mjs", "qualification", "up"]
    result = _run(tmp_path, config, "up", stat_result="0:600", command=command, command_log=log)
    assert result.returncode == 2 and "QUALIFICATION_BINDINGS_INVALID" in result.stderr
    assert not log.exists()
    config.write_text(
        config.read_text()
        .replace("gateway.example.test", "qualification.thesistrace.com")
        .replace("BUCKET=thesistrace-research", "BUCKET=thesistrace-qualification-research")
    )
    result = _run(tmp_path, config, "up", stat_result="0:600", command=command, command_log=log)
    assert result.returncode == 0, result.stderr
    assert all(
        "--project-name thesistrace-qualification-compute " in line
        for line in log.read_text().splitlines()
    )
