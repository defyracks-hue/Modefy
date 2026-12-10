from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "docker-hi3d" / "bake_weights.py"


@pytest.fixture()
def bake(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("bake_weights", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "ROOT", tmp_path)
    return module


def _fake_sparc(recorded, files):
    entry = recorded.setdefault("sparc", {"repo": "sparc", "revision": "r1", "files": {}})
    entry["files"].update({name: [1, "d"] for name in files})


def _fake_hf(repo, base, names, recorded):
    entry = recorded.setdefault(repo, {"repo": repo, "revision": "r1", "files": {}})
    entry["files"].update({name: [1, "d"] for name in names})


def _fake_u2net(recorded):
    recorded["rembg/u2net.onnx"] = {"url": "u", "files": {"u2net.onnx": [1, "d"]}}


def test_groups_cover_the_allowlist(bake):
    assert tuple(name for files in bake.SPARC3D_GROUPS.values() for name in files) == bake.SPARC3D_FILES
    assert set(bake.GROUPS) == {
        "sparc3d-vae",
        "sparc3d-512",
        "sparc3d-1024",
        "coarse",
        "encoders",
        "u2net",
    }


def test_group_runs_merge_into_one_manifest(bake, monkeypatch, tmp_path):
    monkeypatch.setattr(bake, "_bake_sparc3d", _fake_sparc)
    monkeypatch.setattr(bake, "_bake_hf_repo", _fake_hf)
    monkeypatch.setattr(bake, "_bake_u2net", _fake_u2net)

    bake.download(("sparc3d-vae",))
    bake.download(("sparc3d-512",))
    bake.download(("coarse", "encoders", "u2net"))

    manifest = json.loads((tmp_path / bake.MANIFEST).read_text())
    assert set(manifest["sparc"]["files"]) == set(bake.SPARC3D_GROUPS["sparc3d-vae"]) | set(
        bake.SPARC3D_GROUPS["sparc3d-512"]
    )
    for repo in (bake.COARSE_ID, bake.DINO_ID, bake.CLIP_ID, "rembg/u2net.onnx"):
        assert repo in manifest


def test_progress_prints_every_twenty_percent(bake, monkeypatch, capsys):
    monkeypatch.setenv("BAKE_PROGRESS", "1")
    progress = bake._Progress(100)
    for count in (19, 2, 20, 40, 19):
        progress.add(count)
    out = capsys.readouterr().out
    for pct in (20, 40, 60, 80, 100):
        assert f"weights {pct}%" in out


def test_progress_is_silent_without_the_flag(bake, monkeypatch, capsys):
    monkeypatch.delenv("BAKE_PROGRESS", raising=False)
    bake._Progress(100).add(100)
    assert capsys.readouterr().out == ""


def test_download_creates_a_missing_manifest_directory(bake, monkeypatch, tmp_path):
    monkeypatch.setattr(bake, "_bake_sparc3d", _fake_sparc)
    root = tmp_path / "missing" / "hy3dgen"
    monkeypatch.setattr(bake, "ROOT", root)
    bake.download(("sparc3d-vae",))
    assert (root / bake.MANIFEST).is_file()


def test_unknown_group_is_rejected(bake, monkeypatch):
    def explode(*_args, **_kwargs):
        raise AssertionError("no download should start")

    monkeypatch.setattr(bake, "_bake_sparc3d", explode)
    with pytest.raises(SystemExit, match="unknown bake group"):
        bake.download(("nope",))


def test_parse_args_selects_groups(bake):
    assert bake._parse_args([])[0] == bake.GROUPS
    assert bake._parse_args(["--group", "coarse"])[0] == ("coarse",)
    assert bake._parse_args(["--group=coarse", "--group", "coarse"])[0] == ("coarse",)
    assert bake._parse_args(["--verify"])[1] is True
    with pytest.raises(SystemExit):
        bake._parse_args(["--group"])
    with pytest.raises(SystemExit):
        bake._parse_args(["--wat"])
