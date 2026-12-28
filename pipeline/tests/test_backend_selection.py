import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import run_job


def _resolve(monkeypatch, backend, api_url):
    if backend is None:
        monkeypatch.delenv("HI3D_GPU_BACKEND", raising=False)
    else:
        monkeypatch.setenv("HI3D_GPU_BACKEND", backend)
    if api_url is None:
        monkeypatch.delenv("HI3D_API_URL", raising=False)
    else:
        monkeypatch.setenv("HI3D_API_URL", api_url)
    return run_job.resolve_hi3d_gpu_backend()


@pytest.mark.parametrize(
    "backend,api_url,expected",
    [
        (None, None, "vast"),
        (None, "http://127.0.0.1:18188", "static"),
        ("static", "http://127.0.0.1:18188", "static"),
        ("static", None, "static"),
        ("vast", "http://127.0.0.1:18188", "vast"),
        ("vast", None, "vast"),
        ("modal", "http://127.0.0.1:18188", "modal"),
        ("modal", None, "modal"),
    ],
)
def test_backend_matrix(monkeypatch, backend, api_url, expected):
    assert _resolve(monkeypatch, backend, api_url) == expected


def test_unset_precedence_keeps_static_over_vast(monkeypatch):
    assert _resolve(monkeypatch, None, "http://127.0.0.1:18188") == "static"
    assert _resolve(monkeypatch, None, None) == "vast"


@pytest.mark.parametrize("value", ["bogus", "moda", "modal,static", "gpu", "cloud"])
def test_invalid_backend_fails_clearly(monkeypatch, value):
    with pytest.raises(ValueError, match=r"Invalid HI3D_GPU_BACKEND=.*expected static, vast or modal"):
        _resolve(monkeypatch, value, "http://127.0.0.1:18188")
