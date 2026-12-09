"""The GPU API must not be an open door.

Modefy publishes the API port on a public Vast IP, so the bearer token is the
only thing between a port scanner and a rented GPU. These tests pin the checks
that were previously missing entirely: the server never looked at the
Authorization header, and the token the client sent was ignored.
"""
from __future__ import annotations

import importlib
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "docker-hi3d"))


def _load(monkeypatch, tmp_path, **env):
    monkeypatch.setenv("HI3D_DATA_DIR", str(tmp_path))
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    sys.modules.pop("server", None)
    return importlib.import_module("server")


def test_a_request_without_the_token_is_rejected(tmp_path, monkeypatch):
    server = _load(monkeypatch, tmp_path, HI3D_API_TOKEN="s3cret")

    assert server._token_ok(None) is False
    assert server._token_ok("") is False
    assert server._token_ok("Bearer wrong") is False
    assert server._token_ok("s3cret") is False


def test_the_matching_bearer_token_is_accepted(tmp_path, monkeypatch):
    server = _load(monkeypatch, tmp_path, HI3D_API_TOKEN="s3cret")

    assert server._token_ok("Bearer s3cret") is True
    assert server._token_ok("  Bearer s3cret  ") is True


def test_no_token_means_closed_unless_explicitly_allowed(tmp_path, monkeypatch):
    server = _load(monkeypatch, tmp_path)
    assert server._token_ok(None) is False

    server = _load(monkeypatch, tmp_path, HI3D_ALLOW_NO_TOKEN="1")
    assert server._token_ok(None) is True


def test_the_rate_limiter_bounds_submissions_per_caller(tmp_path, monkeypatch):
    server = _load(monkeypatch, tmp_path)
    limiter = server._RateLimiter(2)
    now = 1000.0

    assert limiter.allow("1.2.3.4", now) is True
    assert limiter.allow("1.2.3.4", now) is True
    assert limiter.allow("1.2.3.4", now) is False
    assert limiter.allow("5.6.7.8", now) is True
    assert limiter.allow("1.2.3.4", now + 61) is True


def test_pruning_spares_live_jobs_and_the_triton_cache(tmp_path, monkeypatch):
    for name in ("old1", "old2", "new1", "triton-cache"):
        (tmp_path / name).mkdir()
    old = time.time() - 10 * 3600
    for name in ("old1", "old2"):
        os.utime(tmp_path / name, (old, old))

    server = _load(monkeypatch, tmp_path)
    with server._jobs_lock:
        server._jobs["old2"] = server.Job(id="old2", status="running")

    removed = server._prune_jobs(keep=1, ttl_hours=72)

    assert sorted(removed) == ["old1"]
    assert (tmp_path / "old2").exists()
    assert (tmp_path / "new1").exists()
    assert (tmp_path / "triton-cache").exists()


def test_pruning_drops_jobs_past_the_ttl_even_when_recent(tmp_path, monkeypatch):
    (tmp_path / "stale").mkdir()
    old = time.time() - 100 * 3600
    os.utime(tmp_path / "stale", (old, old))

    server = _load(monkeypatch, tmp_path)
    removed = server._prune_jobs(keep=99, ttl_hours=72)

    assert removed == ["stale"]
    assert not (tmp_path / "stale").exists()
