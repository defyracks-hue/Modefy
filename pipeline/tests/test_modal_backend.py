from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import json
import os
import re
import sys
import types
from pathlib import Path

import pytest
import trimesh

ROOT = Path(__file__).resolve().parents[2]
DOCKER_DIR = ROOT / "docker-hi3d"
PIPELINE_DIR = ROOT / "pipeline"
for _path in (str(DOCKER_DIR), str(PIPELINE_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import server  # noqa: E402
import modal_job  # noqa: E402
import modal_hi3d  # noqa: E402
import hi3d_api  # noqa: E402
import run_job  # noqa: E402
import vast_hi3d  # noqa: E402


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


# --- T4: run_job.py Modal routing and lifecycle ------------------------------

_FAKE_MODAL_SOURCE = '''
import hashlib
import json
import os
import shutil
import sys
import time

argv = sys.argv[1:]

def arg(name, default=""):
    return argv[argv.index(name) + 1] if name in argv else default

cmd = argv[1] if len(argv) > 1 else ""
job_id = arg("--job-id")
job_dir = arg("--job-dir")
log = os.environ.get("FAKE_MODAL_LOG", "")
if log:
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"cmd": cmd, "jobId": job_id, "jobDir": job_dir, "argv": argv}) + "\\n")

if cmd == "terminate":
    sidecar_path = os.path.join(job_dir, "modal-sandbox.json")
    try:
        with open(sidecar_path, encoding="utf-8") as fh:
            sidecar = json.load(fh)
    except Exception:
        sidecar = {"jobId": job_id}
    sidecar["state"] = "terminated"
    with open(sidecar_path, "w", encoding="utf-8") as fh:
        json.dump(sidecar, fh)
    print(json.dumps({"jobId": job_id, "terminated": True}))
    sys.exit(0)

if cmd != "run":
    sys.exit(2)

mode = os.environ.get("FAKE_MODAL_MODE", "ok")
if mode == "fail":
    print("@@ERROR simulated Modal failure", flush=True)
    print("simulated Modal failure", file=sys.stderr, flush=True)
    sys.exit(1)
if mode == "silent":
    sys.exit(0)
if mode == "bad-result":
    print("@@RESULT not-json", flush=True)
    sys.exit(0)
if mode == "no-glb":
    print("@@RESULT " + json.dumps({"id": job_id, "url": "modal://fake", "prepare": {}}), flush=True)
    sys.exit(0)
if mode == "result-then-fail":
    print("@@RESULT " + json.dumps({"glb": os.path.join(job_dir, "hi3d_refined.glb"), "id": job_id}), flush=True)
    sys.exit(1)
if mode == "ok-false":
    print("@@RESULT " + json.dumps({"ok": False, "error": "worker claimed failure", "glb": os.path.join(job_dir, "hi3d_refined.glb")}), flush=True)
    sys.exit(0)

os.makedirs(job_dir, exist_ok=True)
if mode == "slow":
    time.sleep(float(os.environ.get("FAKE_MODAL_SLEEP_SECONDS", "0.4")))
sandbox_id = os.environ.get("FAKE_MODAL_SANDBOX_ID", "sb-fake-1")
print("@@PROGRESS 5 Uploading the input image to the Modal Volume", flush=True)
print("@@PROGRESS 20 Starting the Modal H200 Sandbox", flush=True)
print("@@PROGRESS 60 Waiting for the Modal H200 worker", flush=True)
glb_dest = os.path.join(job_dir, "hi3d_refined.glb")
if mode == "empty-glb":
    open(glb_dest, "wb").close()
elif mode != "missing-glb":
    shutil.copyfile(os.environ["FAKE_MODAL_GLB"], glb_dest)
payload = {
    "glb": glb_dest,
    "id": job_id,
    "url": "modal://modefy-hi3d/sandboxes/" + sandbox_id,
    "prepare": {"watertight": True, "printReady": True, "hostClean": False},
    "scheduler": "euler",
    "sandboxId": sandbox_id,
    "reused": False,
    "bytes": os.path.getsize(glb_dest) if os.path.exists(glb_dest) else 0,
    "sha256": "0" * 64,
}
input_path = arg("--input")
input_sha = ""
if input_path and os.path.isfile(input_path):
    with open(input_path, "rb") as fh:
        input_sha = hashlib.sha256(fh.read()).hexdigest()
settings = json.loads(arg("--settings-json", "{}") or "{}")
if os.path.exists(glb_dest):
    with open(glb_dest + ".json", "w", encoding="utf-8") as fh:
        json.dump({"input": input_sha, "settings": settings, "id": job_id, "url": payload["url"], "prepare": payload["prepare"], "scheduler": "euler"}, fh)
with open(os.path.join(job_dir, "modal-sandbox.json"), "w", encoding="utf-8") as fh:
    json.dump({"jobId": job_id, "state": "terminated", "sandboxId": sandbox_id}, fh)
print("@@PROGRESS 100 Done", flush=True)
print("@@RESULT " + json.dumps(payload), flush=True)
sys.exit(0)
'''


@pytest.fixture(autouse=True)
def _isolate_modal_env(monkeypatch, tmp_path):
    for name in (
        "HI3D_GPU_BACKEND",
        "HI3D_API_URL",
        "HI3D_API_TOKEN",
        "VAST_API_KEY",
        "HI3D_VAST_IMAGE",
        "HI3D_VAST_IMAGE_5090D",
        "HI3D_GPU_POOL",
        "HI3D_GPU_DAEMON_URL",
        "MODAL_PY",
        "MODAL_SANDBOX_TIMEOUT",
        "MODAL_MAX_CONCURRENT_JOBS",
        "FAKE_MODAL_LOG",
        "FAKE_MODAL_GLB",
        "FAKE_MODAL_MODE",
        "FAKE_MODAL_SANDBOX_ID",
        "FAKE_MODAL_SLEEP_SECONDS",
        "MODEFY_MODAL_KEEPALIVE_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HI3D_VAST_STATE_PATH", str(tmp_path / "vast-state.sqlite3"))
    monkeypatch.setenv("HI3D_GPU_DAEMON_AUTOSTART", "0")
    monkeypatch.setenv("HI3D_GPU_DAEMON_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("HI3D_POLL_SECONDS", "0.02")
    monkeypatch.setenv("HI3D_VAST_GPU", "gb10")


def _write_glb(path: Path) -> Path:
    mesh = trimesh.creation.icosphere(subdivisions=2, radius=0.6)
    path.write_bytes(mesh.export(file_type="glb"))
    return path


def _fake_modal_py(tmp_path: Path) -> tuple[Path, Path, Path]:
    script = tmp_path / "fake-modal-py"
    log = tmp_path / "modal-calls.jsonl"
    glb = _write_glb(tmp_path / "fixture.glb")
    script.write_text(f"#!{sys.executable}\n" + _FAKE_MODAL_SOURCE, encoding="utf-8")
    script.chmod(0o755)
    return script, log, glb


def _modal_calls(log: Path) -> list[dict]:
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]


def _setup_hi3d_job(tmp_path: Path, job_id: str = "modaljob1", options: dict | None = None):
    from PIL import Image

    job_dir = tmp_path / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (48, 48), (30, 90, 160)).save(job_dir / "input.png")
    opts = {"engine": "hi3d", "quality": "draft", "texture": False, "base": False, "rig": "none"}
    if options:
        opts.update(options)
    (job_dir / "job.json").write_text(
        json.dumps({"id": job_id, "options": opts, "source": "input.png"}), encoding="utf-8"
    )
    return job_dir, str(job_dir / "input.png")


def _run_main(job_dir, image, resume: bool = False, stage: str = "render", views: str | None = None):
    sys.argv = ["run_job.py", "--dir", str(job_dir), "--image", str(image), "--stage", stage]
    if views:
        sys.argv += ["--views", views]
    if resume:
        sys.argv.append("--resume")
    run_job.main()


def _forbid_vast(monkeypatch):
    calls = []

    def forbidden(label):
        def inner(*args, **kwargs):
            calls.append(label)
            raise AssertionError(f"{label} must not be called")
        return inner

    for name in ("lease_acquire", "lease_release", "ensure_ready", "load_state"):
        monkeypatch.setattr(vast_hi3d, name, forbidden(f"vast_hi3d.{name}"))
    monkeypatch.setattr(run_job, "_pool_acquire", forbidden("_pool_acquire"))
    monkeypatch.setattr(run_job, "_start_gpu_heartbeat", forbidden("_start_gpu_heartbeat"))
    monkeypatch.setattr(run_job, "_release_pool_gpu", forbidden("_release_pool_gpu"))
    return calls


def _forbid_gpu(monkeypatch):
    calls = _forbid_vast(monkeypatch)

    def forbidden(*args, **kwargs):
        calls.append("hi3d_api.generate")
        raise AssertionError("hi3d_api.generate must not be called in Modal mode")

    monkeypatch.setattr(hi3d_api, "generate", forbidden)
    return calls


def _modal_env(monkeypatch, script: Path, log: Path, glb: Path, mode: str = "ok"):
    monkeypatch.setenv("HI3D_GPU_BACKEND", "modal")
    monkeypatch.setenv("MODAL_PY", str(script))
    monkeypatch.setenv("FAKE_MODAL_LOG", str(log))
    monkeypatch.setenv("FAKE_MODAL_GLB", str(glb))
    monkeypatch.setenv("FAKE_MODAL_MODE", mode)


def _last_result(output: str) -> dict:
    lines = [line for line in output.splitlines() if line.startswith("@@RESULT ")]
    assert lines, output[-2000:]
    return json.loads(lines[-1][len("@@RESULT "):])


def test_hi3d_modal_confirmed_job_runs_one_sandbox_with_prepare_report(tmp_path, monkeypatch, capsys):
    script, log, glb = _fake_modal_py(tmp_path)
    job_dir, image = _setup_hi3d_job(tmp_path)
    provider_calls = _forbid_gpu(monkeypatch)
    _modal_env(monkeypatch, script, log, glb)

    _run_main(job_dir, image)

    runs = [call for call in _modal_calls(log) if call["cmd"] == "run"]
    assert len(runs) == 1
    assert runs[0]["jobId"] == "modaljob1"
    assert runs[0]["jobDir"] == str(job_dir)
    assert "--input" in runs[0]["argv"]
    settings = json.loads(runs[0]["argv"][runs[0]["argv"].index("--settings-json") + 1])
    assert settings["resolution"] == 512
    assert settings["prepare"] is True
    assert provider_calls == []
    assert not os.path.exists(os.environ["HI3D_VAST_STATE_PATH"])

    assert (job_dir / "model.stl").stat().st_size > 0
    assert (job_dir / "model.obj").stat().st_size > 0
    assert (job_dir / "model.glb").stat().st_size > 0
    checkpoint = json.loads((job_dir / "checkpoint.json").read_text(encoding="utf-8"))
    assert checkpoint["hi3d-refine"]["file"] == "hi3d_refined.glb"
    assert checkpoint["hi3d-refine"]["prepare"]["printReady"] is True

    out = capsys.readouterr().out
    assert "@@PROGRESS" in out
    assert "Starting the Modal H200 job" in out
    result = _last_result(out)
    assert result["engine"] == "Hi3D v1.0"
    assert result["stats"]["gpuPrepare"]["watertight"] is True
    assert result["stats"]["gpuPrepare"]["printReady"] is True
    assert result["stats"]["hi3d"].startswith("modal://")
    assert "model.glb" in result["files"]


def test_hi3d_modal_adopts_sidecar_without_helper_and_keeps_prepare_report(tmp_path, monkeypatch, capsys):
    script, log, glb = _fake_modal_py(tmp_path)
    job_dir, image = _setup_hi3d_job(tmp_path)
    provider_calls = _forbid_gpu(monkeypatch)
    _modal_env(monkeypatch, script, log, glb)

    _run_main(job_dir, image)
    capsys.readouterr()
    assert len([call for call in _modal_calls(log) if call["cmd"] == "run"]) == 1
    assert (job_dir / "hi3d_refined.glb.json").is_file()
    (job_dir / "checkpoint.json").unlink()

    monkeypatch.setenv("MODAL_PY", str(tmp_path / "helper-not-installed"))
    _run_main(job_dir, image, resume=True)
    second = capsys.readouterr()
    assert len([call for call in _modal_calls(log) if call["cmd"] == "run"]) == 1
    assert "Reusing the refined mesh" in second.out
    result = _last_result(second.out)
    assert result["stats"]["resumed"] is True
    assert result["stats"]["gpuPrepare"]["printReady"] is True
    assert provider_calls == []


def test_modal_keepalive_is_emitted_while_helper_is_silent_and_progress_mapping_is_kept(tmp_path, monkeypatch):
    script, log, glb = _fake_modal_py(tmp_path)
    job_dir, image = _setup_hi3d_job(tmp_path)
    _modal_env(monkeypatch, script, log, glb, mode="slow")
    monkeypatch.setenv("FAKE_MODAL_SLEEP_SECONDS", "0.35")
    monkeypatch.setenv("MODEFY_MODAL_KEEPALIVE_SECONDS", "0.05")
    events = []

    def emit(pct, message, *args, **kwargs):
        events.append((int(pct), message))

    out = run_job._modal_refine(
        image,
        str(job_dir),
        emit,
        "modaljob1",
        {"resolution": 512, "prepare": True, "scheduler": "heun"},
    )

    assert out["glb"] == str(job_dir / "hi3d_refined.glb")
    assert (job_dir / "hi3d_refined.glb").stat().st_size > 0
    keepalives = [event for event in events if event[1] == "Modal H200 job still running"]
    assert len(keepalives) >= 2
    assert keepalives[0][0] == 20
    assert [pct for pct, _ in events] == sorted(pct for pct, _ in events)
    real = [
        (pct, message)
        for pct, message in events
        if message not in ("Modal H200 job still running", "Starting the Modal H200 job")
    ]
    assert [pct for pct, _ in real] == [23, 33, 59, 85]
    assert real[-1][1] == "Modal H200 job finished"


def test_hi3d_modal_resume_reuses_checkpoint_without_a_second_sandbox(tmp_path, monkeypatch, capsys):
    script, log, glb = _fake_modal_py(tmp_path)
    job_dir, image = _setup_hi3d_job(tmp_path)
    provider_calls = _forbid_gpu(monkeypatch)
    _modal_env(monkeypatch, script, log, glb)

    _run_main(job_dir, image)
    first = capsys.readouterr()
    assert len([call for call in _modal_calls(log) if call["cmd"] == "run"]) == 1
    assert first.out.count("@@RESULT") == 1

    # The checkpoint alone must satisfy the resume; the helper is not needed.
    monkeypatch.setenv("MODAL_PY", str(tmp_path / "helper-not-installed"))
    _run_main(job_dir, image, resume=True)
    second = capsys.readouterr()
    assert len([call for call in _modal_calls(log) if call["cmd"] == "run"]) == 1
    assert "Reusing the refined mesh" in second.out
    result = _last_result(second.out)
    assert result["stats"]["resumed"] is True
    assert result["stats"]["gpuPrepare"]["printReady"] is True
    assert (job_dir / "model.glb").stat().st_size > 0
    assert provider_calls == []


@pytest.mark.parametrize(
    "mode,needle",
    [
        ("fail", "simulated Modal failure"),
        ("silent", "without a @@RESULT"),
        ("bad-result", "invalid @@RESULT"),
        ("no-glb", "no refined GLB path"),
        ("missing-glb", "missing or empty"),
        ("empty-glb", "missing or empty"),
        ("result-then-fail", "Modal Hi3D job failed"),
        ("ok-false", "worker claimed failure"),
    ],
)
def test_hi3d_modal_failure_never_falls_back_to_vast(tmp_path, monkeypatch, capsys, mode, needle):
    script, log, glb = _fake_modal_py(tmp_path)
    job_dir, image = _setup_hi3d_job(tmp_path)
    provider_calls = _forbid_gpu(monkeypatch)
    _modal_env(monkeypatch, script, log, glb, mode=mode)
    monkeypatch.setenv("VAST_API_KEY", "vast-should-not-run")
    monkeypatch.setenv("HI3D_VAST_IMAGE", "ghcr.io/should/not:run")
    monkeypatch.setenv("HI3D_API_URL", "http://static.should.not:18188")

    with pytest.raises(SystemExit) as exc:
        _run_main(job_dir, image)

    assert exc.value.code == 1
    output = capsys.readouterr()
    text = output.out + output.err
    assert "@@ERROR" in output.out
    assert needle in text
    assert provider_calls == []
    assert len([call for call in _modal_calls(log) if call["cmd"] == "run"]) == 1
    assert not (job_dir / "model.stl").exists()
    assert not os.path.exists(os.environ["HI3D_VAST_STATE_PATH"])


class _DeterministicClock:
    """Monotonic clock that only moves when modal_hi3d sleeps."""

    def __init__(self, max_sleeps: int = 8):
        self.now = 0.0
        self.sleeps: list[float] = []
        self.max_sleeps = max_sleeps

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        self.sleeps.append(seconds)
        if len(self.sleeps) > self.max_sleeps:
            raise AssertionError("timeout polling exceeded the deterministic clock budget")


class _NeverExitingSandbox:
    """Fake Modal Sandbox whose poll() never returns an exit code."""

    def __init__(self, sandbox_id: str, clock: _DeterministicClock):
        self.object_id = sandbox_id
        self.name: str | None = None
        self.poll_times: list[float] = []
        self.terminate_calls: list[bool] = []
        self.terminated = False
        self.clock = clock
        self.stdout = types.SimpleNamespace(read=lambda: "sandbox stdout tail\n")
        self.stderr = types.SimpleNamespace(read=lambda: "sandbox stderr tail\n")

    def poll(self):
        self.poll_times.append(self.clock.now)
        return None

    def terminate(self, wait: bool = False):
        self.terminate_calls.append(bool(wait))
        self.terminated = True
        return None

    def status(self):
        if not self.terminated:
            return types.SimpleNamespace(
                state_name="running",
                exit_code=None,
                termination_reason_name=None,
                message=None,
                is_running=True,
            )
        return types.SimpleNamespace(
            state_name="terminated",
            exit_code=None,
            termination_reason_name="timeout",
            message="Sandbox deadline exceeded",
            is_running=False,
        )


def _fake_timeout_modal(clock: _DeterministicClock):
    state = {"create_calls": [], "sandbox": None}
    volume = types.SimpleNamespace()
    volume.files = {"hi3d-jobs/weights/hy3dgen/bake-manifest.json": b'{"version": 1}'}
    volume.uploaded = []
    volume.remove_calls = []

    class Batch:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def put_file(self, local_file, remote_path):
            key = str(remote_path).lstrip("/")
            volume.files[key] = Path(local_file).read_bytes()
            volume.uploaded.append(key)

    def read_file(path):
        key = str(path).lstrip("/")
        if key not in volume.files:
            raise FileNotFoundError(key)
        data = volume.files[key]
        return iter(data[i : i + 4] for i in range(0, len(data), 4))

    def listdir(path, recursive=False):
        prefix = str(path).rstrip("/")
        return [
            types.SimpleNamespace(path=key, size=len(value))
            for key, value in sorted(volume.files.items())
            if key == prefix or key.startswith(prefix + "/")
        ]

    def remove_file(path, recursive=False):
        prefix = str(path).rstrip("/")
        volume.remove_calls.append((prefix, recursive))
        for key in list(volume.files):
            if key == prefix or (recursive and key.startswith(prefix + "/")):
                del volume.files[key]

    volume.batch_upload = lambda force=False: Batch()
    volume.read_file = read_file
    volume.listdir = listdir
    volume.remove_file = remove_file

    def volume_from_name(name, create_if_missing=False, version=None, **kwargs):
        return volume

    def app_lookup(name, create_if_missing=False, **kwargs):
        return types.SimpleNamespace(name=name)

    def image_from_name(name, **kwargs):
        return types.SimpleNamespace(name=name)

    def sandbox_create(*args, **kwargs):
        state["create_calls"].append({"args": list(args), "kwargs": kwargs})
        sandbox = _NeverExitingSandbox("sb-timeout-1", clock)
        sandbox.name = kwargs.get("name")
        state["sandbox"] = sandbox
        return sandbox

    fake = types.ModuleType("modal")
    fake.Volume = types.SimpleNamespace(from_name=volume_from_name)
    fake.App = types.SimpleNamespace(lookup=app_lookup)
    fake.Image = types.SimpleNamespace(from_name=image_from_name)
    fake.Sandbox = types.SimpleNamespace(create=sandbox_create)
    return fake, state, volume


def test_modal_hi3d_hard_timeout_terminates_once_and_writes_failure_log(tmp_path, monkeypatch, capsys):
    job_id = "timeoutjob1"
    job_dir = tmp_path / job_id
    input_path = _write_png(job_dir / "input.png")
    provider_calls = _forbid_gpu(monkeypatch)
    monkeypatch.setenv("VAST_API_KEY", "vast-should-not-run")
    monkeypatch.setenv("HI3D_VAST_IMAGE", "ghcr.io/should/not:run")
    monkeypatch.setenv("HI3D_API_URL", "http://static.should.not:18188")
    timeout_s = 30
    monkeypatch.setenv("MODAL_POLL_SECONDS", "60")

    clock = _DeterministicClock()
    fake_modal, state, volume = _fake_timeout_modal(clock)
    monkeypatch.setitem(sys.modules, "modal", fake_modal)
    monkeypatch.setattr(
        modal_hi3d,
        "time",
        types.SimpleNamespace(time=lambda: 1000.0, monotonic=clock.monotonic, sleep=clock.sleep),
    )

    rc = modal_hi3d.main(
        [
            "run",
            "--job-id",
            job_id,
            "--input",
            str(input_path),
            "--job-dir",
            str(job_dir),
            "--settings-json",
            json.dumps({"resolution": 512, "scheduler": "euler"}),
            "--timeout",
            str(timeout_s),
        ]
    )

    assert rc == 1
    deadline = timeout_s + modal_hi3d.WAIT_GRACE_SECONDS
    expected_error = f"Sandbox sb-timeout-1 did not finish within {deadline}s"
    sandbox = state["sandbox"]
    assert sandbox is not None
    assert len(state["create_calls"]) == 1
    assert state["create_calls"][0]["kwargs"]["timeout"] == timeout_s
    assert state["create_calls"][0]["kwargs"]["gpu"] == "H200"
    assert len(sandbox.poll_times) >= 2
    assert clock.now > deadline
    assert sandbox.terminate_calls == [True]
    assert sandbox.terminated is True
    assert volume.uploaded == [f"hi3d-jobs/{job_id}/input.png"]

    sidecar = modal_hi3d.read_sidecar(job_dir)
    assert sidecar is not None
    assert sidecar["state"] == "terminated"
    assert sidecar["sandboxId"] == "sb-timeout-1"
    assert sidecar["timeout"] == timeout_s
    assert sidecar["exitCode"] is None
    assert sidecar["error"].startswith("ModalJobError: ")
    assert expected_error in sidecar["error"]

    failure_log = job_dir / modal_hi3d.FAILURE_LOG_NAME
    assert failure_log.is_file()
    text = failure_log.read_text(encoding="utf-8")
    assert expected_error in text
    assert "--- stdout ---" in text
    assert "sandbox stdout tail" in text
    assert "--- stderr ---" in text
    assert "sandbox stderr tail" in text
    assert '"state": "terminated"' in text
    assert '"terminationReason": "timeout"' in text

    out = capsys.readouterr()
    assert "@@ERROR" in out.out
    assert expected_error in out.out
    assert expected_error in out.err

    assert provider_calls == []
    assert not os.path.exists(os.environ["HI3D_VAST_STATE_PATH"])
    assert not (job_dir / "hi3d_refined.glb").exists()
    assert not (job_dir / "hi3d_remote.json").exists()
    assert volume.remove_calls == [(f"hi3d-jobs/{job_id}", True)]
    assert not [key for key in volume.files if key.startswith(f"hi3d-jobs/{job_id}/")]


@pytest.mark.parametrize("kind", ["missing", "directory", "noexec"])
def test_hi3d_modal_missing_or_malformed_modal_py_fails_without_vast(tmp_path, monkeypatch, capsys, kind):
    job_dir, image = _setup_hi3d_job(tmp_path)
    provider_calls = _forbid_gpu(monkeypatch)
    bad = tmp_path / "bad-modal-py"
    if kind == "directory":
        bad.mkdir()
    elif kind == "noexec":
        bad.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        bad.chmod(0o644)
    monkeypatch.setenv("HI3D_GPU_BACKEND", "modal")
    monkeypatch.setenv("MODAL_PY", str(bad))
    monkeypatch.setenv("VAST_API_KEY", "vast-should-not-run")
    monkeypatch.setenv("HI3D_VAST_IMAGE", "ghcr.io/should/not:run")
    monkeypatch.setenv("HI3D_API_URL", "http://static.should.not:18188")

    with pytest.raises(SystemExit) as exc:
        _run_main(job_dir, image)

    assert exc.value.code == 1
    text = capsys.readouterr().out
    assert "MODAL_PY" in text
    assert ".venv-modal" in text
    assert "install.sh" in text
    assert provider_calls == []
    assert not (job_dir / "model.stl").exists()
    assert not os.path.exists(os.environ["HI3D_VAST_STATE_PATH"])


def _fake_hi3d_generate(glb: Path, calls: list):
    def generate(image, job_dir, emit, job_id, settings=None):
        calls.append(
            {
                "url": os.environ.get("HI3D_API_URL"),
                "token": os.environ.get("HI3D_API_TOKEN"),
                "job_id": job_id,
            }
        )
        dest = Path(job_dir) / "hi3d_refined.glb"
        dest.write_bytes(glb.read_bytes())
        return {
            "glb": str(dest),
            "id": job_id,
            "url": (os.environ.get("HI3D_API_URL") or "") + "/jobs/" + str(job_id),
            "prepare": {"printReady": True, "watertight": True},
            "scheduler": "heun",
        }
    return generate


def test_static_backend_uses_only_hi3d_api_url_without_vast_calls(tmp_path, monkeypatch):
    glb = _write_glb(tmp_path / "fixture.glb")
    job_dir, image = _setup_hi3d_job(tmp_path)
    vast_calls = _forbid_vast(monkeypatch)
    generate_calls = []
    monkeypatch.setattr(hi3d_api, "generate", _fake_hi3d_generate(glb, generate_calls))
    monkeypatch.setenv("HI3D_GPU_BACKEND", "static")
    monkeypatch.setenv("HI3D_API_URL", "http://static.test:18188")
    monkeypatch.setenv("VAST_API_KEY", "vast-unused")
    monkeypatch.setenv("HI3D_VAST_IMAGE", "ghcr.io/unused/image")

    _run_main(job_dir, image)

    assert generate_calls == [{"url": "http://static.test:18188", "token": None, "job_id": "modaljob1"}]
    assert vast_calls == []
    assert not os.path.exists(os.environ["HI3D_VAST_STATE_PATH"])
    assert (job_dir / "model.stl").stat().st_size > 0


def test_explicit_static_without_api_url_fails_without_vast_fallback(tmp_path, monkeypatch, capsys):
    job_dir, image = _setup_hi3d_job(tmp_path)
    vast_calls = _forbid_vast(monkeypatch)
    generate_calls = []
    monkeypatch.setattr(hi3d_api, "generate", _fake_hi3d_generate(tmp_path / "unused.glb", generate_calls))
    monkeypatch.setenv("HI3D_GPU_BACKEND", "static")
    monkeypatch.setenv("VAST_API_KEY", "vast-unused")
    monkeypatch.setenv("HI3D_VAST_IMAGE", "ghcr.io/unused/image")

    with pytest.raises(SystemExit) as exc:
        _run_main(job_dir, image)

    assert exc.value.code == 1
    text = capsys.readouterr().out
    assert "HI3D_GPU_BACKEND=static requires HI3D_API_URL" in text
    assert generate_calls == []
    assert vast_calls == []
    assert not os.path.exists(os.environ["HI3D_VAST_STATE_PATH"])


def test_explicit_vast_pool_ignores_hi3d_api_url(tmp_path, monkeypatch):
    glb = _write_glb(tmp_path / "fixture.glb")
    job_dir, image = _setup_hi3d_job(tmp_path)
    vast_calls = _forbid_vast(monkeypatch)
    acquired = []

    def fake_pool_acquire(job_id, gpu):
        acquired.append((job_id, gpu, os.environ.get("HI3D_API_URL")))
        return {"url": "http://pool.test:1234", "apiToken": "lease-token"}

    monkeypatch.setattr(run_job, "_pool_acquire", fake_pool_acquire)
    monkeypatch.setattr(run_job, "_start_gpu_heartbeat", lambda job_id: types.SimpleNamespace(set=lambda: None))
    monkeypatch.setattr(run_job, "_release_pool_gpu", lambda job_id: None)
    generate_calls = []
    monkeypatch.setattr(hi3d_api, "generate", _fake_hi3d_generate(glb, generate_calls))
    monkeypatch.setenv("HI3D_GPU_BACKEND", "vast")
    monkeypatch.setenv("HI3D_GPU_POOL", "1")
    monkeypatch.setenv("HI3D_API_URL", "http://static-ignored.test:18188")

    _run_main(job_dir, image)

    assert acquired == [("modaljob1", "gb10", None)]
    assert generate_calls == [{"url": "http://pool.test:1234", "token": "lease-token", "job_id": "modaljob1"}]
    assert vast_calls == []
    assert (job_dir / "model.stl").stat().st_size > 0


def test_explicit_vast_legacy_rental_ignores_hi3d_api_url(tmp_path, monkeypatch):
    glb = _write_glb(tmp_path / "fixture.glb")
    job_dir, image = _setup_hi3d_job(tmp_path)
    leased = []
    seen = {}

    monkeypatch.setattr(vast_hi3d, "lease_acquire", lambda job_id: leased.append(("acquire", job_id)))
    monkeypatch.setattr(vast_hi3d, "lease_release", lambda job_id: leased.append(("release", job_id)))

    def fake_ensure_ready(emit=None, timeout_s=None):
        seen["url_during_ensure"] = os.environ.get("HI3D_API_URL")
        return "http://vast-rental.test:18080"

    monkeypatch.setattr(vast_hi3d, "ensure_ready", fake_ensure_ready)
    monkeypatch.setattr(vast_hi3d, "load_state", lambda: types.SimpleNamespace(api_token="vast-token"))
    generate_calls = []
    monkeypatch.setattr(hi3d_api, "generate", _fake_hi3d_generate(glb, generate_calls))
    monkeypatch.setenv("HI3D_GPU_BACKEND", "vast")
    monkeypatch.setenv("HI3D_GPU_POOL", "0")
    monkeypatch.setenv("HI3D_API_URL", "http://static-ignored.test:18188")
    monkeypatch.setenv("VAST_API_KEY", "vast-key")
    monkeypatch.setenv("HI3D_VAST_IMAGE", "ghcr.io/example/hi3d:sm120")

    _run_main(job_dir, image)

    assert seen["url_during_ensure"] in (None, "")
    assert generate_calls == [{"url": "http://vast-rental.test:18080", "token": "vast-token", "job_id": "modaljob1"}]
    assert leased == [("acquire", "modaljob1"), ("release", "modaljob1")]
    assert (job_dir / "model.stl").stat().st_size > 0


def test_unset_backend_keeps_static_precedence_at_run_time(tmp_path, monkeypatch):
    glb = _write_glb(tmp_path / "fixture.glb")
    job_dir, image = _setup_hi3d_job(tmp_path)
    vast_calls = _forbid_vast(monkeypatch)
    generate_calls = []
    monkeypatch.setattr(hi3d_api, "generate", _fake_hi3d_generate(glb, generate_calls))
    monkeypatch.setenv("HI3D_API_URL", "http://static.test:18188")

    _run_main(job_dir, image)

    assert generate_calls == [{"url": "http://static.test:18188", "token": None, "job_id": "modaljob1"}]
    assert vast_calls == []


def test_unset_backend_without_static_url_uses_vast_pool(tmp_path, monkeypatch):
    glb = _write_glb(tmp_path / "fixture.glb")
    job_dir, image = _setup_hi3d_job(tmp_path)
    acquired = []

    def fake_pool_acquire(job_id, gpu):
        acquired.append(job_id)
        return {"url": "http://pool.test:4321", "apiToken": "pool-token"}

    monkeypatch.setattr(run_job, "_pool_acquire", fake_pool_acquire)
    monkeypatch.setattr(run_job, "_start_gpu_heartbeat", lambda job_id: types.SimpleNamespace(set=lambda: None))
    monkeypatch.setattr(run_job, "_release_pool_gpu", lambda job_id: None)
    generate_calls = []
    monkeypatch.setattr(hi3d_api, "generate", _fake_hi3d_generate(glb, generate_calls))
    monkeypatch.setenv("HI3D_GPU_POOL", "1")

    _run_main(job_dir, image)

    assert acquired == ["modaljob1"]
    assert generate_calls == [{"url": "http://pool.test:4321", "token": "pool-token", "job_id": "modaljob1"}]


def test_flux_views_stage_never_calls_the_modal_helper(tmp_path, monkeypatch):
    script, log, glb = _fake_modal_py(tmp_path)
    job_dir, image = _setup_hi3d_job(tmp_path, options={"path": "multiview"})
    flux = types.ModuleType("flux_views")

    def fake_views(prepared, out_dir, prompt, emit, views=None, strength=0.5):
        from PIL import Image

        out = {}
        for name in views or []:
            p = Path(out_dir) / f"{name}.png"
            Image.new("RGB", (16, 16), (1, 2, 3)).save(p)
            out[name] = str(p)
        return out, "fake-flux"

    flux.generate_views = fake_views
    monkeypatch.setitem(sys.modules, "flux_views", flux)
    _modal_env(monkeypatch, script, log, glb)

    _run_main(job_dir, image, stage="views", views="left,right,back")

    assert _modal_calls(log) == []


def test_hunyuan_engine_never_calls_the_modal_helper(tmp_path, monkeypatch):
    script, log, glb = _fake_modal_py(tmp_path)
    job_dir, image = _setup_hi3d_job(tmp_path, options={"engine": "hunyuan"})
    kaggle = types.ModuleType("hunyuan_kaggle")
    kaggle.generate = lambda *args, **kwargs: {"glb": str(glb), "url": ""}
    monkeypatch.setitem(sys.modules, "hunyuan_kaggle", kaggle)
    _modal_env(monkeypatch, script, log, glb)

    _run_main(job_dir, image)

    assert _modal_calls(log) == []
    assert (job_dir / "model.stl").stat().st_size > 0
    assert (job_dir / "model.obj").stat().st_size > 0
    assert (job_dir / "model.glb").stat().st_size > 0


def test_triposr_engine_never_calls_the_modal_helper(tmp_path, monkeypatch):
    from PIL import Image

    script, log, glb = _fake_modal_py(tmp_path)
    job_dir, image = _setup_hi3d_job(tmp_path, options={"engine": "triposr"})
    rembg = types.ModuleType("rembg")
    rembg.new_session = lambda name: object()
    rgba = Image.new("RGBA", (16, 16), (10, 20, 30, 255))
    tsr = types.ModuleType("tsr")
    tsr_utils = types.ModuleType("tsr.utils")
    tsr_utils.remove_background = lambda image, session: rgba.copy()
    tsr_utils.resize_foreground = lambda cut, ratio: cut
    mesh = trimesh.creation.icosphere(subdivisions=2, radius=0.6)

    class FakeRenderer:
        def set_chunk_size(self, n):
            pass

    class FakeModel:
        def __init__(self):
            self.renderer = FakeRenderer()

        def to(self, device):
            return self

        def eval(self):
            return self

        def __call__(self, images, device="cpu"):
            return ["codes"]

        def extract_mesh(self, codes, flag, resolution=None):
            return [mesh.copy()]

    tsr_system = types.ModuleType("tsr.system")
    tsr_system.TSR = types.SimpleNamespace(from_pretrained=lambda *a, **k: FakeModel())
    torch = types.ModuleType("torch")
    torch.set_num_threads = lambda n: None
    torch.inference_mode = lambda: contextlib.nullcontext()
    tsr.utils = tsr_utils
    tsr.system = tsr_system
    monkeypatch.setitem(sys.modules, "rembg", rembg)
    monkeypatch.setitem(sys.modules, "tsr", tsr)
    monkeypatch.setitem(sys.modules, "tsr.utils", tsr_utils)
    monkeypatch.setitem(sys.modules, "tsr.system", tsr_system)
    monkeypatch.setitem(sys.modules, "torch", torch)
    _modal_env(monkeypatch, script, log, glb)

    _run_main(job_dir, image)

    assert _modal_calls(log) == []
    assert (job_dir / "model.stl").stat().st_size > 0
    assert (job_dir / "model.glb").stat().st_size > 0
