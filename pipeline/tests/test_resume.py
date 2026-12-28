import json
import os
import sys

import trimesh
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import run_job


def _job_dir(tmp_path, options=None, source="input.png"):
    Image.new("RGB", (32, 32), (120, 60, 30)).save(tmp_path / source)
    (tmp_path / "job.json").write_text(
        json.dumps({"id": "resume1", "options": options or {"engine": "hi3d", "quality": "fine"}, "source": source})
    )
    return str(tmp_path)


def test_checkpoint_roundtrip_and_stale_file(tmp_path):
    job_dir = _job_dir(tmp_path)
    artifact = tmp_path / "hi3d_refined.glb"
    artifact.write_bytes(b"glb-one")
    key = run_job._fingerprint("hi3d-refine", {"resolution": 1536}, [os.path.join(job_dir, "input.png")])

    run_job._checkpoint_put(job_dir, "hi3d-refine", key, str(artifact))
    hit = run_job._checkpoint_get(job_dir, "hi3d-refine", key)
    assert hit and hit["path"] == str(artifact)

    assert run_job._checkpoint_get(job_dir, "hi3d-refine", key + "x") is None

    artifact.write_bytes(b"glb-two")
    assert run_job._checkpoint_get(job_dir, "hi3d-refine", key) is None


def test_fingerprint_tracks_source_and_settings(tmp_path):
    job_dir = _job_dir(tmp_path)
    image = os.path.join(job_dir, "input.png")
    base = run_job._fingerprint("hi3d-refine", {"resolution": 1536}, [image])
    assert base == run_job._fingerprint("hi3d-refine", {"resolution": 1536}, [image])
    assert base != run_job._fingerprint("hi3d-refine", {"resolution": 1024}, [image])
    (tmp_path / "input.png").write_bytes(b"other-photo")
    assert base != run_job._fingerprint("hi3d-refine", {"resolution": 1536}, [image])


def test_voxel_pitch_coarsens_to_fit_budget():
    requested = 225.0 / 200.0
    extent = [238.0, 494.6, 225.0]
    pitch = run_job._fit_voxel_pitch(extent, requested, budget=12_000_000)
    assert pitch is not None and pitch > requested
    grid = [round(x / pitch) for x in extent]
    assert grid[0] * grid[1] * grid[2] <= 12_000_000
    assert run_job._fit_voxel_pitch(extent, requested, budget=10**12) == requested


def test_resume_adopts_legacy_refine_with_matching_sidecar(monkeypatch, tmp_path):
    job_dir = _job_dir(tmp_path)
    refine = tmp_path / "hi3d_refined.glb"
    trimesh.creation.box(extents=[2.0, 4.0, 6.0]).export(str(refine))
    options = {"engine": "hi3d", "quality": "fine"}
    settings = run_job.hi3d_settings(options)
    (tmp_path / "hi3d_refined.glb.json").write_text(
        json.dumps({"input": run_job._file_digest(str(tmp_path / "input.png")), "settings": settings, "url": "http://gpu/old"})
    )

    def boom(*a, **k):
        raise AssertionError("the GPU must not be contacted when adopting an old refine")

    import hi3d_api
    import vast_hi3d

    monkeypatch.setattr(hi3d_api, "configured", lambda: True)
    monkeypatch.setattr(vast_hi3d, "ensure_ready", boom)
    monkeypatch.setattr(hi3d_api, "generate", boom)

    sys.argv = ["run_job.py", "--dir", job_dir, "--image", os.path.join(job_dir, "input.png"), "--stage", "render", "--resume"]
    run_job.main()

    assert os.path.exists(os.path.join(job_dir, "model.glb"))
    ckpt = json.loads((tmp_path / "checkpoint.json").read_text())
    assert ckpt["hi3d-refine"]["url"] == "http://gpu/old"


def test_fresh_hi3d_job_calls_generate_and_checkpoints(monkeypatch, tmp_path):
    job_dir = _job_dir(tmp_path)
    refine = tmp_path / "hi3d_refined.glb"
    trimesh.creation.box(extents=[2.0, 4.0, 6.0]).export(str(refine))

    calls = []

    def fake_generate(image, out_dir, emit, job_id, settings=None):
        calls.append({"image": image, "dir": out_dir, "id": job_id, "settings": settings})
        return {"glb": str(refine), "url": "http://gpu/jobs/fresh"}

    import hi3d_api
    import vast_hi3d

    # This test drives the legacy single-instance path (it fakes ensure_ready);
    # leaving the pool on would lease from a live daemon instead.
    monkeypatch.setenv("HI3D_GPU_POOL", "0")
    monkeypatch.setenv("HI3D_GPU_BACKEND", "vast")
    # Record these so pytest restores the URL and token run_job.main() writes directly.
    monkeypatch.setenv("HI3D_API_URL", "")
    monkeypatch.setenv("HI3D_API_TOKEN", "")
    monkeypatch.setattr(hi3d_api, "configured", lambda: False)
    monkeypatch.setattr(vast_hi3d, "configured", lambda: True)
    monkeypatch.setattr(vast_hi3d, "ensure_ready", lambda emit=None: "http://gpu:8080")
    monkeypatch.setattr(vast_hi3d, "mark_active", lambda: None)
    monkeypatch.setattr(vast_hi3d, "mark_idle", lambda: None)
    monkeypatch.setattr(hi3d_api, "generate", fake_generate)

    sys.argv = ["run_job.py", "--dir", job_dir, "--image", os.path.join(job_dir, "input.png"), "--stage", "render"]
    run_job.main()

    assert len(calls) == 1
    assert calls[0]["id"] == "resume1"
    assert calls[0]["image"].endswith("source.png")
    for name in ("model.stl", "model.obj", "model.glb"):
        assert os.path.exists(os.path.join(job_dir, name))
    ckpt = json.loads((tmp_path / "checkpoint.json").read_text())
    assert ckpt["hi3d-refine"]["url"] == "http://gpu/jobs/fresh"


def test_resume_skips_gpu_when_refine_is_checkpointed(monkeypatch, tmp_path):
    job_dir = _job_dir(tmp_path)
    refine = tmp_path / "hi3d_refined.glb"
    trimesh.creation.box(extents=[2.0, 4.0, 6.0]).export(str(refine))
    settings = run_job.hi3d_settings({"engine": "hi3d", "quality": "fine"})
    key = run_job._fingerprint(
        "hi3d-refine", {"engine": "hi3d", "settings": settings}, [os.path.join(job_dir, "input.png")]
    )
    run_job._checkpoint_put(job_dir, "hi3d-refine", key, str(refine), url="http://gpu/jobs/x")

    def boom(*a, **k):
        raise AssertionError("the GPU must not be contacted on a resumed job")

    import hi3d_api
    import vast_hi3d

    monkeypatch.setattr(hi3d_api, "configured", lambda: True)
    monkeypatch.setattr(vast_hi3d, "ensure_ready", boom)
    monkeypatch.setattr(hi3d_api, "generate", boom)

    sys.argv = [
        "run_job.py", "--dir", job_dir, "--image", os.path.join(job_dir, "input.png"), "--stage", "render", "--resume",
    ]
    run_job.main()

    for name in ("model.stl", "model.obj", "model.glb"):
        assert os.path.exists(os.path.join(job_dir, name))
    ckpt = json.loads((tmp_path / "checkpoint.json").read_text())
    assert ckpt["hi3d-refine"]["url"] == "http://gpu/jobs/x"


def test_refine_checkpoint_carries_the_gpu_prepare_report(tmp_path):
    """A resumed job must not lose what the GPU already did to the surface.

    Without the report, the host falls back to its own coarse voxel repair and
    re-creates the blockiness the GPU prep exists to prevent.
    """
    job_dir = str(tmp_path)
    glb = tmp_path / "hi3d_refined.glb"
    glb.write_bytes(b"glTF-payload")
    report = {"printReady": True, "inPlaceRepair": True, "closure": {"boundaryEdges": 0, "pinchedEdges": 6, "edgeLimit": 1493}}
    run_job._checkpoint_put(job_dir, "hi3d-refine", "k1", str(glb), url="http://box/jobs/1", prepare=report)

    found = run_job._checkpoint_get(job_dir, "hi3d-refine", ["k1"])
    assert found is not None
    assert found["prepare"] == report
    assert found["url"] == "http://box/jobs/1"
