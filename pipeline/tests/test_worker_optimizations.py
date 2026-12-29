from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOCKER_DIR = ROOT / "docker-hi3d"
if str(DOCKER_DIR) not in sys.path:
    sys.path.insert(0, str(DOCKER_DIR))

import server  # noqa: E402


def test_keep_coarse_resident_env_override(monkeypatch):
    monkeypatch.setenv("HI3D_KEEP_COARSE_RESIDENT", "1")
    assert server._keep_coarse_resident() is True
    monkeypatch.setenv("HI3D_KEEP_COARSE_RESIDENT", "0")
    assert server._keep_coarse_resident() is False


def test_instrument_pipeline_records_and_restores():
    class DummyPipeline:
        def _sample_latents(self, value):
            return value + 1

        @staticmethod
        def _extract_mesh(value):
            return value * 2

    pipeline = DummyPipeline()
    timings = {}
    wrapped = server._instrument_pipeline(pipeline, timings)
    assert set(wrapped) == {"_sample_latents", "_extract_mesh"}
    assert pipeline._sample_latents(2) == 3
    assert pipeline._extract_mesh(3) == 6
    assert timings["profile_calls"] == {"_sample_latents": 1, "_extract_mesh": 1}
    assert set(timings["profile_s"]) == {"_sample_latents", "_extract_mesh"}
    server._restore_pipeline(pipeline, wrapped)
    assert "_sample_latents" not in pipeline.__dict__
    assert "_extract_mesh" not in pipeline.__dict__
    assert pipeline._sample_latents(5) == 6
    assert pipeline._extract_mesh(4) == 8


def test_lazy_transformer_defers_loading_until_first_use():
    calls = []

    class Model:
        def __init__(self):
            self.devices = []
            self.answer = 42

        def to(self, device):
            self.devices.append(device)
            return self

        def eval(self):
            return self

        def __call__(self, value):
            return value + 1

    def load():
        calls.append("load")
        return Model()

    lazy = server._LazyTransformer(load)
    lazy.to("cuda")
    assert calls == []
    assert lazy(4) == 5
    assert calls == ["load"]
    assert lazy(5) == 6
    assert calls == ["load"]
    assert lazy.answer == 42


def test_prefetch_transformers_skips_512_on_fast_start_1024(monkeypatch):
    monkeypatch.setenv("HI3D_FAST_LOAD", "0")
    events = []

    class Pipeline:
        @property
        def transformer_512(self):
            events.append("512")
            return object()

        @property
        def transformer_1024(self):
            events.append("1024")
            return object()

    job = server.job_from_settings(
        "pf-fast", Path("in.png"), {"resolution": 1024, "fast_start": True}
    )
    server._prefetch_transformers(Pipeline(), job)
    assert events == ["1024"]

    events.clear()
    job = server.job_from_settings(
        "pf-full", Path("in.png"), {"resolution": 1024, "fast_start": False}
    )
    server._prefetch_transformers(Pipeline(), job)
    assert events == ["512", "1024"]

    events.clear()
    job = server.job_from_settings("pf-512", Path("in.png"), {"resolution": 512})
    server._prefetch_transformers(Pipeline(), job)
    assert events == ["512"]
