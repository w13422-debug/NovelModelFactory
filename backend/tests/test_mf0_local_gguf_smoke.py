from __future__ import annotations

import hashlib
import os
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from model_factory.autodl.profiles import AutoDLError
from model_factory.mf0 import training_runtime_service as runtime
from model_factory.server.app import create_app
from tests.test_mf0_training_runtime import _connection, _seed


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _fake_cli(path: Path, *, exit_code: int) -> Path:
    revision = runtime.load_toolchain_lock()["components"]["llama_cpp"]["revision"]
    if os.name == "nt":
        path = path.with_suffix(".cmd")
        path.write_text(
            "@echo off\n"
            f'if "%1"=="--version" (echo version fixture ({revision[:8]}) & exit /b 0)\n'
            f"echo fixture smoke stdout\necho fixture smoke stderr 1>&2\nexit /b {exit_code}\n",
            encoding="ascii",
        )
    else:
        path.write_text(
            "#!/bin/sh\n"
            f'[ "$1" = "--version" ] && echo "version fixture ({revision[:8]})" && exit 0\n'
            f"echo fixture-smoke-stdout\necho fixture-smoke-stderr >&2\nexit {exit_code}\n",
            encoding="ascii",
        )
        path.chmod(0o755)
    return path.resolve()


def _ready(
    connection: sqlite3.Connection,
    home: Path,
    *,
    kind: str = "gguf_q4_k_m",
    format_name: str = "gguf",
    quantization: str | None = "Q4_K_M",
    role: str = "merged",
    artifact_state: str = "local_verified",
    experiment_state: str = "downloading",
) -> tuple[str, str, Path]:
    experiment_id, _ = _seed(connection, home)
    model = home / "models" / "merged-q4_k_m.gguf"
    model.parent.mkdir(parents=True)
    model.write_bytes(b"fake GGUF bytes; orchestration test only")
    digest = _sha256(model.read_bytes())
    local_relpath = (
        model.relative_to(home).as_posix() if artifact_state == "local_verified" else None
    )
    # Project the aggregate through its legal remote pipeline states.  The test
    # fixture does not pretend those remote phases actually ran.
    connection.execute(
        "UPDATE mf0_training_experiment SET state = 'running_phase' WHERE id = ?",
        (experiment_id,),
    )
    if experiment_state in {"remote_succeeded", "downloading"}:
        connection.execute(
            "UPDATE mf0_training_experiment SET state = 'remote_succeeded' WHERE id = ?",
            (experiment_id,),
        )
    if experiment_state == "downloading":
        connection.execute(
            "UPDATE mf0_training_experiment SET state = 'downloading' WHERE id = ?",
            (experiment_id,),
        )
    connection.execute(
        """
        INSERT INTO mf0_training_artifact(
            id, experiment_id, kind, format, quantization, role, remote_relpath,
            local_relpath, artifact_sha256, size, generation_no, state
        ) VALUES ('artifact', ?, ?, ?, ?, ?, 'remote/model.gguf', ?, ?, ?, 1, ?)
        """,
        (
            experiment_id,
            kind,
            format_name,
            quantization,
            role,
            local_relpath,
            digest,
            model.stat().st_size,
            artifact_state,
        ),
    )
    connection.commit()
    return experiment_id, "artifact", model


def test_success_records_nonreplace_receipt_and_advances_only_after_exit_zero(
    tmp_path: Path,
) -> None:
    connection = _connection()
    experiment_id, artifact_id, model = _ready(connection, tmp_path)
    cli = _fake_cli(tmp_path / "fake-llama-cli", exit_code=0)

    receipt = runtime.run_local_gguf_smoke(
        connection,
        tmp_path,
        experiment_id=experiment_id,
        artifact_id=artifact_id,
        llama_cli_path=cli,
    )
    assert receipt["state"] == "succeeded"
    assert receipt["schema"] == runtime.LOCAL_GGUF_SMOKE_SCHEMA
    assert receipt["artifact_role"] == "merged_q4_k_m"
    assert receipt["exit_code"] == 0
    assert receipt["llama_cli_path"] == str(cli)
    assert receipt["llama_cli_sha256"] == runtime.sha256_file(cli)
    assert receipt["model_sha256"] == runtime.sha256_file(model)
    assert receipt["llama_cpp_revision"] == runtime.load_toolchain_lock()["components"][
        "llama_cpp"
    ]["revision"]
    assert receipt["prompt"] == runtime.LOCAL_GGUF_SMOKE_PROMPT
    assert receipt["seed"] == 20260812
    assert receipt["token_count"] == 64
    assert connection.execute(
        "SELECT state FROM mf0_training_experiment WHERE id = ?", (experiment_id,)
    ).fetchone()[0] == "local_verified"
    for name in ("stdout", "stderr", "receipt"):
        path = tmp_path.joinpath(*Path(receipt[f"{name}_relpath"]).parts)
        assert path.is_file()
        assert runtime.sha256_file(path) == receipt[f"{name}_sha256"]

    replay = runtime.run_local_gguf_smoke(
        connection,
        tmp_path,
        experiment_id=experiment_id,
        artifact_id=artifact_id,
        llama_cli_path=cli,
    )
    assert replay["id"] == receipt["id"]
    assert connection.execute("SELECT COUNT(*) FROM mf0_local_gguf_smoke").fetchone()[0] == 1
    model.unlink()
    with pytest.raises(AutoDLError) as missing_model:
        runtime.run_local_gguf_smoke(
            connection,
            tmp_path,
            experiment_id=experiment_id,
            artifact_id=artifact_id,
            llama_cli_path=cli,
        )
    assert missing_model.value.code == "local_gguf_smoke_model_invalid"
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        connection.execute(
            "UPDATE mf0_local_gguf_smoke SET prompt = 'changed' WHERE id = ?",
            (receipt["id"],),
        )
    connection.rollback()
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        connection.execute("DELETE FROM mf0_local_gguf_smoke WHERE id = ?", (receipt["id"],))


def test_failed_smoke_is_receipted_and_does_not_advance_experiment(tmp_path: Path) -> None:
    connection = _connection()
    experiment_id, artifact_id, _ = _ready(connection, tmp_path)
    cli = _fake_cli(tmp_path / "fake-llama-cli", exit_code=9)
    receipt = runtime.run_local_gguf_smoke(
        connection,
        tmp_path,
        experiment_id=experiment_id,
        artifact_id=artifact_id,
        llama_cli_path=cli,
    )
    assert (receipt["state"], receipt["exit_code"]) == ("failed", 9)
    assert connection.execute(
        "SELECT state FROM mf0_training_experiment WHERE id = ?", (experiment_id,)
    ).fetchone()[0] == "downloading"


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"role": "base"}, "local_gguf_smoke_artifact_ineligible"),
        ({"quantization": "F16"}, "local_gguf_smoke_artifact_ineligible"),
        ({"kind": "gguf_f16"}, "local_gguf_smoke_artifact_ineligible"),
        ({"format_name": "json"}, "local_gguf_smoke_artifact_ineligible"),
        ({"artifact_state": "remote_frozen"}, "local_gguf_smoke_artifact_ineligible"),
        ({"experiment_state": "remote_succeeded"}, "local_gguf_smoke_experiment_state_invalid"),
    ],
)
def test_rejects_ineligible_artifact_or_state(
    tmp_path: Path, overrides: dict[str, str], code: str
) -> None:
    connection = _connection()
    experiment_id, artifact_id, _ = _ready(connection, tmp_path, **overrides)  # type: ignore[arg-type]
    cli = _fake_cli(tmp_path / "fake-llama-cli", exit_code=0)
    with pytest.raises(AutoDLError) as captured:
        runtime.run_local_gguf_smoke(
            connection,
            tmp_path,
            experiment_id=experiment_id,
            artifact_id=artifact_id,
            llama_cli_path=cli,
        )
    assert captured.value.code == code
    assert connection.execute("SELECT COUNT(*) FROM mf0_local_gguf_smoke").fetchone()[0] == 0


def test_rejects_missing_or_wrong_revision_cli(tmp_path: Path) -> None:
    connection = _connection()
    experiment_id, artifact_id, _ = _ready(connection, tmp_path)
    with pytest.raises(AutoDLError) as missing:
        runtime.run_local_gguf_smoke(
            connection,
            tmp_path,
            experiment_id=experiment_id,
            artifact_id=artifact_id,
            llama_cli_path=tmp_path / "missing.exe",
        )
    assert missing.value.code == "local_llama_cli_missing"

    wrong = _fake_cli(tmp_path / "fake-llama-cli", exit_code=0)
    wrong.write_text(
        "@echo off\necho version fixture (1234567)\nexit /b 0\n"
        if os.name == "nt"
        else "#!/bin/sh\necho 'version fixture (1234567)'\nexit 0\n",
        encoding="ascii",
    )
    if os.name != "nt":
        wrong.chmod(0o755)
    with pytest.raises(AutoDLError) as mismatch:
        runtime.run_local_gguf_smoke(
            connection,
            tmp_path,
            experiment_id=experiment_id,
            artifact_id=artifact_id,
            llama_cli_path=wrong,
        )
    assert mismatch.value.code == "local_llama_cli_revision_mismatch"


def test_http_route_and_runtime_summary_expose_receipt(tmp_path: Path) -> None:
    home = tmp_path / "home"
    app = create_app(data_dir=home)
    cli = _fake_cli(tmp_path / "fake-llama-cli", exit_code=0)
    with TestClient(app) as client:
        assert client.portal is not None
        experiment_id, artifact_id, _ = client.portal.call(_ready, app.state.database, home)
        response = client.post(
            f"/api/v1/mf0/qlora/experiments/{experiment_id}/local-gguf-smoke",
            json={
                "artifact_id": artifact_id,
                "llama_cli_path": str(cli),
                "confirmation": "run-local-gguf-smoke",
            },
        )
        assert response.status_code == 200, response.text
        receipt = response.json()["data"]
        assert receipt["state"] == "succeeded"
        assert receipt["command"][0] == str(cli)
        summary = client.get(
            f"/api/v1/mf0/qlora/experiments/{experiment_id}/runtime"
        ).json()["data"]
        assert summary["local_gguf_smokes"] == [receipt]


def test_fake_cli_tests_orchestration_not_real_model_loading() -> None:
    assert "fake executable" in runtime.run_local_gguf_smoke.__doc__
