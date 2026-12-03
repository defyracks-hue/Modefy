from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KAGGLE = os.environ.get("KAGGLE_BIN") or str(ROOT / ".venv-kaggle" / "bin" / "kaggle")
NOTEBOOK = ROOT / "vendor" / "hunyuan-kaggle" / "hunyuan3d_2_1_kaggle_dual_t4.ipynb"
WEIGHTS_URL_FILE = Path(os.environ.get("HY3D_WEIGHTS_URL_FILE", "/etc/modefy/hy3d-weights.url"))
POLL_SECONDS = max(5, int(os.environ.get("KAGGLE_POLL_SECONDS", "20")))
TIMEOUT_SECONDS = max(300, int(os.environ.get("KAGGLE_TIMEOUT_SECONDS", "5400")))


class KaggleError(RuntimeError):
    pass


def configured() -> bool:
    return bool(os.environ.get("KAGGLE_API_TOKEN") and os.environ.get("KAGGLE_USERNAME"))


def _env() -> dict[str, str]:
    env = os.environ.copy()
    env.setdefault("KAGGLE_CONFIG_DIR", "/var/lib/modefy/.kaggle")
    env.setdefault("PYTHONUNBUFFERED", "1")
    return env


def _run(args: list[str], log: list[str], cwd: Path | None = None, timeout: int = 300) -> str:
    cmd = [KAGGLE, *args]
    log.append("$ " + " ".join(args))
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            env=_env(),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise KaggleError(f"Kaggle command timed out: {' '.join(args[:2])}") from exc
    out = (proc.stdout or "").strip()
    if out:
        log.append(out[-4000:])
    if proc.returncode != 0:
        tail = out[-1200:] or f"exit code {proc.returncode}"
        raise KaggleError(f"Kaggle {args[0]} {args[1]} failed: {tail}")
    return out


def _slug(value: str) -> str:
    value = re.sub(r"[^a-z0-9-]+", "-", value.lower()).strip("-")
    return value[:48] or "modefy"


def _wait_dataset(ref: str, log: list[str], emit, timeout: int = 600) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            out = _run(["datasets", "status", ref], log, timeout=60).lower()
        except KaggleError:
            time.sleep(5)
            continue
        if "ready" in out:
            return
        if "error" in out or "failed" in out:
            raise KaggleError(f"Kaggle dataset {ref} failed: {out[-600:]}")
        emit(36, "Kaggle: waiting for input dataset")
        time.sleep(5)
    raise KaggleError(f"Kaggle input dataset {ref} did not become ready")


def _weights_url() -> str:
    try:
        return WEIGHTS_URL_FILE.read_text().strip()
    except OSError:
        return ""


def _write_kernel_notebook(destination: Path, base_url: str, settings: dict | None = None) -> None:
    notebook = json.loads(NOTEBOOK.read_text())
    settings = settings or {}
    if base_url or settings:
        # Python literal, not JSON: the cell is executed, and JSON false/null are NameErrors there.
        settings_literal = repr({key: settings[key] for key in sorted(settings)})
        notebook["cells"].insert(
            3,
            {
                "cell_type": "code",
                "execution_count": None,
                "id": "weights-base-url",
                "metadata": {},
                "outputs": [],
                "source": [
                    f"WEIGHTS_BASE_URL = {json.dumps(base_url or '')}\n",
                    f"HUNYUAN_SETTINGS = {settings_literal}\n",
                    "print(\"Weights server:\", \"configured\" if WEIGHTS_BASE_URL else \"not configured\")\n",
                ],
            },
        )
    destination.write_text(json.dumps(notebook, indent=1) + "\n")


def _extract_glb(output_dir: Path, destination: Path, log: list[str], require_textured: bool = True) -> Path:
    for archive in sorted(output_dir.rglob("*.zip")):
        target = output_dir / "extracted" / archive.stem
        target.mkdir(parents=True, exist_ok=True)
        try:
            with zipfile.ZipFile(archive) as zf:
                zf.extractall(target)
            log.append(f"extracted {archive.name}")
        except zipfile.BadZipFile as exc:
            log.append(f"bad zip {archive.name}: {exc}")
    candidates = sorted(
        [p for p in output_dir.rglob("*.glb") if p.is_file()],
        key=lambda p: (p.name != "textured_mesh.glb", len(p.parts), p.name),
    )
    if require_textured:
        textured = [p for p in candidates if p.name == "textured_mesh.glb"]
        if not textured:
            raise KaggleError(
                "Kaggle finished without textured_mesh.glb: the texture stage failed. See kaggle.log/kernels logs."
            )
        chosen = textured[0]
    else:
        white = [p for p in candidates if p.name == "white_mesh.glb"]
        if not white:
            raise KaggleError("Kaggle finished without white_mesh.glb: the shape stage produced no mesh.")
        chosen = white[0]
    shutil.copy2(chosen, destination)
    log.append(f"selected {chosen} -> {destination.name}")
    return destination


def generate(
    image: str | Path,
    job_dir: str | Path,
    emit,
    job_id: str,
    settings: dict | None = None,
    paint_image: str | Path | None = None,
    views: dict | None = None,
) -> dict:
    if not configured():
        raise KaggleError("Kaggle is not configured. Add KAGGLE_API_TOKEN and KAGGLE_USERNAME.")
    if not NOTEBOOK.exists():
        raise KaggleError("Vendored Hunyuan notebook is missing.")

    user = os.environ["KAGGLE_USERNAME"].strip()
    slug_id = _slug(job_id)[-8:]
    input_slug = f"modefy-in-{slug_id}"
    kernel_slug = f"modefy-hunyuan-{slug_id}"
    input_ref = f"{user}/{input_slug}"
    kernel_ref = f"{user}/{kernel_slug}"
    weights_ref = (os.environ.get("KAGGLE_WEIGHTS_DATASET") or "").strip()

    work = Path(job_dir) / "kaggle"
    input_dir = work / "input"
    kernel_dir = work / "kernel"
    output_dir = work / "output"
    for directory in (input_dir, kernel_dir, output_dir):
        directory.mkdir(parents=True, exist_ok=True)

    shutil.copy2(image, input_dir / "input.png")
    # The texture stage can be pointed at the untouched photo while the shape stage keeps the FLUX render.
    if paint_image:
        shutil.copy2(paint_image, input_dir / "paint.png")
    # Multi-view shape conditioning: the front/left/right/back renders as separate inputs.
    staged_views = {}
    for view in ("front", "left", "right", "back"):
        source = (views or {}).get(view)
        if source and Path(source).is_file():
            shutil.copy2(source, input_dir / f"mv-{view}.png")
            staged_views[view] = f"mv-{view}.png"
    if len(staged_views) == 4 and settings is not None:
        settings = dict(settings)
        settings["multiview"] = True
    (input_dir / "dataset-metadata.json").write_text(
        json.dumps(
            {
                "title": f"Modefy input {slug_id}",
                "id": input_ref,
                "licenses": [{"name": "CC0-1.0"}],
            }
        )
    )

    log: list[str] = []
    started = time.time()
    try:
        emit(30, "Kaggle: uploading source image")
        _run(["datasets", "create", "-p", str(input_dir), "--dir-mode", "zip"], log, timeout=600)
        _wait_dataset(input_ref, log, emit)
        emit(38, "Kaggle: input dataset ready")

        kernel_notebook = kernel_dir / NOTEBOOK.name
        _write_kernel_notebook(kernel_notebook, _weights_url(), settings)
        try:
            notebook = json.loads(kernel_notebook.read_text())
            notebook.get("metadata", {}).pop("kaggle", None)
            kernel_notebook.write_text(json.dumps(notebook))
        except Exception:
            pass
        sources = [input_ref]
        if weights_ref:
            sources.append(weights_ref)
        env_ref = os.environ.get("MODEFY_FACE_ENV_REF", "").strip()
        if env_ref and env_ref not in sources:
            sources.append(env_ref)
        (kernel_dir / "kernel-metadata.json").write_text(
            json.dumps(
                {
                    "id": kernel_ref,
                    "title": f"Modefy Hunyuan {slug_id}",
                    "code_file": NOTEBOOK.name,
                    "language": "python",
                    "kernel_type": "notebook",
                    "is_private": True,
                    "enable_gpu": True,
                    "enable_tpu": False,
                    "enable_internet": True,
                    "machine_shape": "NvidiaTeslaT4",
                    "dataset_sources": sources,
                    "competition_sources": [],
                    "kernel_sources": [],
                    "model_sources": [],
                }
            )
        )

        emit(42, "Kaggle: starting GPU notebook")
        accelerator = os.environ.get("KAGGLE_ACCELERATOR", "NvidiaTeslaT4")
        _run(["kernels", "push", "-p", str(kernel_dir), "--accelerator", accelerator], log, timeout=300)

        deadline = time.time() + (max(TIMEOUT_SECONDS, 7200) if (settings or {}).get("multiview") else TIMEOUT_SECONDS)
        last_status = ""
        while time.time() < deadline:
            try:
                status = _run(["kernels", "status", kernel_ref], log, timeout=90)
            except (KaggleError, OSError) as exc:
                log.append(str(exc))
                time.sleep(POLL_SECONDS)
                continue
            low = status.lower()
            if "complete" in low:
                break
            if "error" in low or "cancel" in low:
                raise KaggleError(f"Kaggle kernel failed: {status[-800:]}")
            if "running" in low:
                last_status = "Kaggle GPU: shaping and texturing"
            elif "queued" in low:
                last_status = "Kaggle: waiting for a GPU worker"
            elapsed = time.time() - started
            budget = max(TIMEOUT_SECONDS, 7200) if (settings or {}).get("multiview") else TIMEOUT_SECONDS
            emit(min(82, 46 + int(elapsed / max(1, budget) * 36)), last_status or "Kaggle: working")
            time.sleep(POLL_SECONDS)
        else:
            raise KaggleError("Kaggle run exceeded the 90 minute timeout.")

        emit(84, "Kaggle: downloading model")
        try:
            _run(["kernels", "output", kernel_ref, "-p", str(output_dir)], log, timeout=900)
        except KaggleError as exc:
            log.append(str(exc))
        glb = _extract_glb(
            output_dir,
            Path(job_dir) / "hunyuan-textured.glb",
            log,
            require_textured=bool((settings or {}).get("texture", True)),
        )
        return {
            "glb": str(glb),
            "kernel": kernel_ref,
            "url": f"https://www.kaggle.com/code/{kernel_ref}",
            "seconds": round(time.time() - started, 1),
        }
    finally:
        (Path(job_dir) / "kaggle.log").write_text("\n\n".join(log)[-120_000:])
