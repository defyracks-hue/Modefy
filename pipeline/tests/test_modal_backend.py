from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DOCKER_DIR = ROOT / "docker-hi3d"
PIPELINE_DIR = ROOT / "pipeline"
for _path in (str(DOCKER_DIR), str(PIPELINE_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import server  # noqa: E402
import modal_job  # noqa: E402
import modal_hi3d  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_server_jobs(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "DATA_DIR", tmp_path / "server-jobs")
    server.DATA_DIR.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(server, "API_TOKEN", "")
    monkeypatch.setattr(server, "ALLOW_NO_TOKEN", True)
    with server._jobs_lock:
        server._jobs.clear()
    yield
    with server._jobs_lock:
        server._jobs.clear()


def _write_png(path: Path) -> Path:
    from PIL import Image

    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGBA", (8, 8), (255, 0, 0, 255)).save(path)
    return path


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_weights_required_raises_before_bake(tmp_path, monkeypatch):
    manifest = tmp_path / "weights" / "bake-manifest.json"
    monkeypatch.setattr(server, "WEIGHTS_MANIFEST", manifest)
    monkeypatch.setattr(server, "WEIGHTS_REQUIRED", True)
    calls = []

    def boom(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("bake_weights.py must not run when weights are required")

    monkeypatch.setattr(server.subprocess, "Popen", boom)
    with pytest.raises(RuntimeError, match="HI3D_WEIGHTS_REQUIRED=1"):
        server._ensure_weights("job-weights")
    assert calls == []


def test_weights_required_accepts_an_existing_manifest(tmp_path, monkeypatch):
    manifest = tmp_path / "weights" / "bake-manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(server, "WEIGHTS_MANIFEST", manifest)
    monkeypatch.setattr(server, "WEIGHTS_REQUIRED", True)

    def boom(*args, **kwargs):
        raise AssertionError("weights are present; nothing to download")

    monkeypatch.setattr(server.subprocess, "Popen", boom)
    server._ensure_weights("job-weights-present")


def test_weights_required_env_flag_is_read_at_import(tmp_path, monkeypatch):
    monkeypatch.setenv("HI3D_WEIGHTS_REQUIRED", "1")
    monkeypatch.setenv("BAKE_ROOT", str(tmp_path / "weights"))
    monkeypatch.setenv("HI3D_DATA_DIR", str(tmp_path / "data"))
    spec = importlib.util.spec_from_file_location("server_weights_env_test", DOCKER_DIR / "server.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "server_weights_env_test", mod)
    spec.loader.exec_module(mod)
    assert mod.WEIGHTS_REQUIRED is True
    calls = []
    monkeypatch.setattr(mod.subprocess, "Popen", lambda *a, **k: calls.append((a, k)))
    with pytest.raises(RuntimeError, match="weight manifest"):
        mod._ensure_weights("env-job")
    assert calls == []


def test_job_from_settings_clamps_and_maps_fields():
    job = server.job_from_settings(
        "j1",
        Path("in.png"),
        {
            "resolution": 999,
            "num_inference_steps": 999,
            "coarse_steps": 0,
            "coarse_octree": 9999,
            "remove_bg": "0",
            "target_faces": -5,
            "scheduler": "Euler",
            "prepare": False,
            "prepare_faces": 1234,
            "target_mm": 500,
            "seed": "17",
        },
    )
    assert job.resolution == 1024
    assert job.num_inference_steps == 200
    assert job.coarse_steps == 1
    assert job.coarse_octree == 512
    assert job.remove_bg is False
    assert job.target_faces == 0
    assert job.scheduler == "euler"
    assert job.prepare is False
    assert job.prepare_faces == 1234
    assert job.target_mm == 300.0
    assert job.seed == 17

    defaults = server.job_from_settings("j2", Path("in.png"), {"scheduler": "nope"})
    assert defaults.resolution == 1024
    assert defaults.num_inference_steps == 25
    assert defaults.coarse_steps == 30
    assert defaults.coarse_octree == 256
    assert defaults.scheduler == "heun"
    assert defaults.prepare is True


def test_run_one_job_reuses_coarse_refine_prepare_and_writes_custom_output(tmp_path, monkeypatch):
    input_path = _write_png(tmp_path / "in.png")
    job = server.job_from_settings(
        "pipeline01",
        input_path,
        {"resolution": 512, "num_inference_steps": 3, "scheduler": "euler", "remove_bg": False},
    )
    with server._jobs_lock:
        server._jobs[job.id] = job
    monkeypatch.setattr(server, "_ensure_weights", lambda job_id: None)
    monkeypatch.setattr(server, "REMOVE_BG", False)

    class FakeMesh:
        faces = [0, 0, 0]
        vertices = [0, 0, 0]

        def export(self, path):
            Path(path).write_bytes(b"glTF-one-job")

    print_prep = types.ModuleType("postprocess")
    print_prep.calls = []

    def fake_prepare(mesh, target_faces, target_mm):
        print_prep.calls.append((target_faces, target_mm))
        return mesh, {"printReady": True, "watertight": True}

    print_prep.prepare = fake_prepare
    monkeypatch.setitem(sys.modules, "postprocess", print_prep)
    monkeypatch.setattr(server, "_generate_coarse", lambda *a, **k: FakeMesh())
    monkeypatch.setattr(server, "_refine", lambda *a, **k: types.SimpleNamespace(mesh=FakeMesh()))

    output_path = tmp_path / "remote" / "custom.glb"
    finished = server.run_one_job(job, output_path=output_path)

    assert finished.status == "done"
    assert finished.error is None
    assert finished.prepare_report == {"printReady": True, "watertight": True}
    assert finished.scheduler == "euler"
    assert print_prep.calls == [(0, 225.0)]
    assert output_path.read_bytes() == b"glTF-one-job"
    assert "done glb=custom.glb" in (server._job_dir("pipeline01") / "job.log").read_text()


def test_modal_job_success_writes_result_and_syncs(tmp_path, monkeypatch):
    input_path = tmp_path / "input.png"
    input_path.write_bytes(b"png-bytes")
    output_path = tmp_path / "remote" / "refined.glb"
    result_path = tmp_path / "remote" / "result.json"
    sync_calls = []

    def fake_sync():
        sync_calls.append(True)
        return 0

    def fake_run_one_job(job, output_path=None):
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(b"glTF-result")
        server._set_job(
            job.id,
            status="done",
            progress=100,
            glb_path=output_path,
            prepare_report={"printReady": True, "faces": 10},
            error=None,
        )
        return server._get_job(job.id)

    monkeypatch.setattr(modal_job, "_sync_data", fake_sync)
    monkeypatch.setattr(server, "run_one_job", fake_run_one_job)
    settings = {"resolution": 512, "num_inference_steps": 5, "scheduler": "euler"}
    rc = modal_job.main(
        [
            "--job-id",
            "job-ok",
            "--input",
            str(input_path),
            "--output",
            str(output_path),
            "--result",
            str(result_path),
            "--settings-json",
            json.dumps(settings),
        ]
    )

    assert rc == 0
    assert sync_calls == [True]
    result = json.loads(result_path.read_text(encoding="utf-8"))
    assert result["ok"] is True
    assert result["jobId"] == "job-ok"
    assert result["glb"] == "refined.glb"
    assert result["glbBytes"] == len(b"glTF-result")
    assert result["glbSha256"] == _sha256(b"glTF-result")
    assert result["prepare"] == {"printReady": True, "faces": 10}
    assert result["scheduler"] == "euler"
    assert result["inputSha256"] == _sha256(b"png-bytes")
    assert result["settingsSha256"] == modal_hi3d.settings_sha256(settings)
    assert result["error"] is None


def test_modal_job_failure_writes_result_runs_sync_and_exits_1(tmp_path, monkeypatch):
    input_path = tmp_path / "input.png"
    input_path.write_bytes(b"png-bytes")
    output_path = tmp_path / "remote" / "refined.glb"
    result_path = tmp_path / "remote" / "result.json"
    sync_calls = []

    def fake_run_one_job(job, output_path=None):
        server._set_job(job.id, status="failed", error="RuntimeError: simulated GPU fault")
        server._job_log(job.id, "failed RuntimeError: simulated GPU fault")
        return server._get_job(job.id)

    monkeypatch.setattr(modal_job, "_sync_data", lambda: sync_calls.append(True) or 0)
    monkeypatch.setattr(server, "run_one_job", fake_run_one_job)
    rc = modal_job.main(
        [
            "--job-id",
            "job-fail",
            "--input",
            str(input_path),
            "--output",
            str(output_path),
            "--result",
            str(result_path),
            "--settings-json",
            "{}",
        ]
    )

    assert rc == 1
    assert sync_calls == [True]
    result = json.loads(result_path.read_text(encoding="utf-8"))
    assert result["ok"] is False
    assert "simulated GPU fault" in result["error"]
    assert result["glb"] is None
    assert "simulated GPU fault" in (server._job_dir("job-fail") / "job.log").read_text()


def test_modal_job_rejects_an_empty_glb_as_failure(tmp_path, monkeypatch):
    input_path = tmp_path / "input.png"
    input_path.write_bytes(b"png-bytes")
    output_path = tmp_path / "remote" / "refined.glb"
    result_path = tmp_path / "remote" / "result.json"

    def fake_run_one_job(job, output_path=None):
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(b"")
        server._set_job(job.id, status="done", progress=100, glb_path=output_path, error=None)
        return server._get_job(job.id)

    monkeypatch.setattr(modal_job, "_sync_data", lambda: 0)
    monkeypatch.setattr(server, "run_one_job", fake_run_one_job)
    rc = modal_job.main(
        [
            "--job-id",
            "job-empty",
            "--input",
            str(input_path),
            "--output",
            str(output_path),
            "--result",
            str(result_path),
        ]
    )

    assert rc == 1
    result = json.loads(result_path.read_text(encoding="utf-8"))
    assert result["ok"] is False
    assert "missing or empty" in result["error"]


def test_modal_job_required_weights_fails_before_bake(tmp_path, monkeypatch):
    input_path = _write_png(tmp_path / "input.png")
    output_path = tmp_path / "remote" / "refined.glb"
    result_path = tmp_path / "remote" / "result.json"
    manifest = tmp_path / "weights" / "bake-manifest.json"
    sync_calls = []
    popen_calls = []
    coarse_calls = []

    def boom_popen(*args, **kwargs):
        popen_calls.append((args, kwargs))
        raise AssertionError("bake_weights.py must not be invoked for a Modal job")

    def boom_coarse(*args, **kwargs):
        coarse_calls.append((args, kwargs))
        raise AssertionError("no GPU work may start without the weight manifest")

    monkeypatch.setattr(server, "WEIGHTS_REQUIRED", True)
    monkeypatch.setattr(server, "WEIGHTS_MANIFEST", manifest)
    monkeypatch.setattr(server, "REMOVE_BG", False)
    monkeypatch.setattr(server.subprocess, "Popen", boom_popen)
    monkeypatch.setattr(server, "_generate_coarse", boom_coarse)
    monkeypatch.setattr(modal_job, "_sync_data", lambda: sync_calls.append(True) or 0)

    rc = modal_job.main(
        [
            "--job-id",
            "job-weights",
            "--input",
            str(input_path),
            "--output",
            str(output_path),
            "--result",
            str(result_path),
            "--settings-json",
            json.dumps({"remove_bg": False}),
        ]
    )

    assert rc == 1
    assert popen_calls == []
    assert coarse_calls == []
    assert sync_calls == [True]
    result = json.loads(result_path.read_text(encoding="utf-8"))
    assert result["ok"] is False
    assert "HI3D_WEIGHTS_REQUIRED=1" in result["error"]
    assert not output_path.exists()


def test_modal_hi3d_job_env_uses_volume_weight_paths():
    env = modal_hi3d.job_env()
    assert env["HI3D_WARM_TRITON"] == "0"
    assert env["HI3D_LOCAL_FILES_ONLY"] == "1"
    assert env["HI3D_WEIGHTS_REQUIRED"] == "1"
    assert env["HI3D_DATA_DIR"] == "/data/hi3d-jobs"
    assert env["TRITON_CACHE_DIR"] == "/data/hi3d-jobs/triton-cache"
    for key in (
        "BAKE_ROOT",
        "BAKE_SPARC3D_DIR",
        "U2NET_HOME",
        "HY3DGEN_MODELS",
        "HI3D_MODEL",
        "HI3D_DINO_MODEL",
        "HI3D_CLIP_MODEL",
    ):
        assert env[key].startswith("/data/hi3d-jobs/weights/"), (key, env[key])
    assert env["HI3D_MODEL"] == "/data/hi3d-jobs/weights/hi3d"
    assert env["BAKE_ROOT"] == "/data/hi3d-jobs/weights/hy3dgen"
    assert env["BAKE_SPARC3D_DIR"] == "/data/hi3d-jobs/weights/hi3d"
    assert env["U2NET_HOME"] == "/data/hi3d-jobs/weights/u2net"
    assert not any("TOKEN" in key for key in env)


def test_modal_hi3d_redactor_hides_tokens(monkeypatch):
    monkeypatch.setenv("MODAL_TOKEN_ID", "ak-secret-1234")
    monkeypatch.setenv("MODAL_TOKEN_SECRET", "as-secret-9876")
    redact = modal_hi3d.redactor_from_env()
    text = redact("auth failed for ak-secret-1234 with as-secret-9876 (both bad)")
    assert "ak-secret-1234" not in text
    assert "as-secret-9876" not in text
    assert text.count("[REDACTED]") == 2


def test_modal_hi3d_sidecar_is_written_atomically(tmp_path):
    job_dir = tmp_path / "job"
    payload = modal_hi3d.write_sidecar(
        job_dir,
        job_id="job1",
        state="creating",
        sandbox_id=None,
        sandbox_name="modefy-hi3d-job1",
        timeout=1200,
        started_at=1.0,
    )
    assert payload["state"] == "creating"
    on_disk = json.loads((job_dir / "modal-sandbox.json").read_text(encoding="utf-8"))
    assert on_disk["jobId"] == "job1"
    assert on_disk["state"] == "creating"
    assert [p.name for p in job_dir.iterdir()] == ["modal-sandbox.json"]
    assert modal_hi3d.read_sidecar(job_dir)["timeout"] == 1200


def test_modal_hi3d_remote_paths_and_job_id_validation():
    assert modal_hi3d.volume_job_dir("job1") == "hi3d-jobs/job1"
    assert modal_hi3d.sandbox_job_dir("job1") == "/data/hi3d-jobs/job1"
    assert modal_hi3d.remote_input_path("job1", Path("photo.JPG")) == "hi3d-jobs/job1/input.jpg"
    assert modal_hi3d.remote_input_path("job1", Path("noext")) == "hi3d-jobs/job1/input.png"
    with pytest.raises(modal_hi3d.ModalJobError):
        modal_hi3d.validate_job_id("../escape")
    with pytest.raises(modal_hi3d.ModalJobError):
        modal_hi3d.volume_job_dir("a/b")


def test_validate_job_id_rejects_dot_segments_and_unsafe_leads():
    for bad in (".", "..", ".hidden", "-dash", "_under", "a/b", "", "a" * 81):
        with pytest.raises(modal_hi3d.ModalJobError):
            modal_hi3d.validate_job_id(bad)
    assert modal_hi3d.validate_job_id("a") == "a"
    assert modal_hi3d.validate_job_id("mxjob-1") == "mxjob-1"
    assert modal_hi3d.validate_job_id("a" * 80) == "a" * 80
    with pytest.raises(modal_hi3d.ModalJobError):
        modal_hi3d.volume_job_dir(".")


def test_sandbox_name_for_long_ids_does_not_collide_on_truncation():
    first = "a" * 70 + "1"
    second = "a" * 70 + "2"
    assert modal_hi3d.validate_job_id(first) == first
    name_first = modal_hi3d.sandbox_name_for(first)
    name_second = modal_hi3d.sandbox_name_for(second)
    assert name_first != name_second
    for name in (name_first, name_second):
        assert len(name) <= 63
        assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}", name)
    assert modal_hi3d.sandbox_name_for("job1") == "modefy-hi3d-job1"
    short_max = "a" * 40
    assert modal_hi3d.sandbox_name_for(short_max) == "modefy-hi3d-" + short_max
    longer = "a" * 41
    hashed = modal_hi3d.sandbox_name_for(longer)
    assert len(hashed) == 63
    assert hashed != "modefy-hi3d-" + "a" * 51


def test_modal_job_rejects_dot_segment_job_id(tmp_path, monkeypatch):
    input_path = tmp_path / "input.png"
    input_path.write_bytes(b"png")
    result_path = tmp_path / "result.json"
    sync_calls = []
    monkeypatch.setattr(modal_job, "_sync_data", lambda: sync_calls.append(True) or 0)
    rc = modal_job.main(
        [
            "--job-id",
            "..",
            "--input",
            str(input_path),
            "--output",
            str(tmp_path / "out.glb"),
            "--result",
            str(result_path),
        ]
    )
    assert rc == 1
    assert sync_calls == [True]
    result = json.loads(result_path.read_text(encoding="utf-8"))
    assert result["ok"] is False
    assert "job_id" in result["error"]


def test_modal_hi3d_timeout_from_env_and_override(monkeypatch):
    monkeypatch.delenv("MODAL_SANDBOX_TIMEOUT", raising=False)
    assert modal_hi3d.sandbox_timeout() == 1800
    monkeypatch.setenv("MODAL_SANDBOX_TIMEOUT", "1200")
    assert modal_hi3d.sandbox_timeout() == 1200
    assert modal_hi3d.sandbox_timeout(2400) == 2400
    with pytest.raises(modal_hi3d.ModalJobError):
        modal_hi3d.sandbox_timeout(0)


def test_modal_hi3d_load_settings_accepts_inline_and_file(tmp_path):
    inline = modal_hi3d.load_settings('{"resolution": 512, "scheduler": "euler"}')
    assert inline == {"resolution": 512, "scheduler": "euler"}
    path = tmp_path / "settings.json"
    path.write_text('{"resolution": 1536}', encoding="utf-8")
    assert modal_hi3d.load_settings(str(path)) == {"resolution": 1536}
    assert modal_hi3d.load_settings("") == {}
    with pytest.raises(modal_hi3d.ModalJobError):
        modal_hi3d.load_settings("[1, 2, 3]")
