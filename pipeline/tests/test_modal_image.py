from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
PIPELINE_DIR = ROOT / "pipeline"
if str(PIPELINE_DIR) not in sys.path:
    sys.path.insert(0, str(PIPELINE_DIR))

import modal_hi3d  # noqa: E402


class NotFoundError(Exception):
    pass


class AuthError(Exception):
    pass


class FakeStream:
    def __init__(self, text=""):
        self._text = text

    def read(self):
        return self._text


class FakeFileEntry:
    def __init__(self, path, size):
        self.path = path
        self.size = size


class FakeVolume:
    def __init__(self, name):
        self.name = name
        self.files = {}
        self.reload_calls = 0
        self.commit_calls = 0
        self.read_calls = []
        self.listdir_calls = []

    def seed(self, path, data):
        self.files[str(path).lstrip("/")] = bytes(data)

    def read_file(self, path):
        key = str(path).lstrip("/")
        self.read_calls.append(key)
        if key not in self.files:
            raise FileNotFoundError(key)
        data = self.files[key]
        return iter([data[i : i + 7] for i in range(0, len(data), 7)])

    def listdir(self, path, recursive=False):
        prefix = str(path).strip("/")
        self.listdir_calls.append((prefix, recursive))
        if not prefix:
            return [FakeFileEntry(key, len(self.files[key])) for key in sorted(self.files)]
        entries = []
        for key in sorted(self.files):
            if key == prefix or key.startswith(prefix + "/"):
                entries.append(FakeFileEntry(key, len(self.files[key])))
        return entries

    def reload(self):
        self.reload_calls += 1

    def commit(self):
        self.commit_calls += 1


class FakeImage:
    def __init__(self, name, state, *, dockerfile=False, python_version=None):
        self.name = name
        self.state = state
        self.dockerfile = dockerfile
        self.python_version = python_version
        self.pip_packages = []
        self.local_files = []
        self.object_id = None
        self.build_calls = 0

    def pip_install(self, *packages, **_kwargs):
        self.pip_packages.extend(str(package) for package in packages)
        return self

    def add_local_file(self, local_path, remote_path, *, copy=False):
        self.local_files.append((str(local_path), remote_path, copy))
        return self

    def build(self):
        self.build_calls += 1
        if self.state.get("auth_error") is not None:
            raise self.state["auth_error"]
        if self.dockerfile:
            self.object_id = self.state.get("next_image_id") or "im-built-1"
            return self
        if self.name not in self.state["images"]:
            raise NotFoundError(f"Image {self.name!r} not found in environment 'main'")
        self.object_id = self.state["images"][self.name]
        return self

    def publish(self, name):
        if self.object_id is None:
            raise RuntimeError("Cannot publish an image that has not been built")
        self.state["published"].append((name, self.object_id))
        self.state["images"][name] = self.object_id
        self.name = name


class FakeFunction:
    def __init__(self, fn, kwargs, state):
        self.fn = fn
        self.kwargs = kwargs
        self.state = state

    def remote(self, *args, **kwargs):
        self.state["function_calls"].append((self.kwargs, args, kwargs))
        if self.state.get("function_error") is not None:
            raise self.state["function_error"]
        hook = self.state.get("function_hook")
        if hook is not None:
            return hook(self.fn, self.kwargs, args, kwargs)
        if self.state.get("execute_functions"):
            return self.fn(*args, **kwargs)
        return {"downloaded": True, "verifyExitCode": 0, "verifyOutput": "ok"}


class FakeApp:
    def __init__(self, name, state):
        self.name = name
        self.state = state

    def function(self, **kwargs):
        def decorator(fn):
            return FakeFunction(fn, kwargs, self.state)

        return decorator

    @contextlib.contextmanager
    def run(self):
        self.state["app_runs"].append(self.name)
        yield self


class FakeStatus:
    def __init__(self, exit_code=None):
        self.state_name = "terminated" if exit_code is not None else "running"
        self.exit_code = exit_code
        self.termination_reason_name = "completed" if exit_code is not None else None
        self.message = None
        self.is_running = exit_code is None


class FakeSandbox:
    def __init__(self, stdout, stderr, exit_code, state):
        self.stdout = FakeStream(stdout)
        self.stderr = FakeStream(stderr)
        self.exit_code = exit_code
        self.state = state
        self.poll_calls = []
        self.terminated = 0

    def poll(self):
        values = self.state.get("sandbox_poll_script")
        if values:
            value = values.pop(0)
            self.poll_calls.append(value)
            return value
        self.poll_calls.append(self.exit_code)
        return self.exit_code

    def status(self):
        return FakeStatus(self.exit_code)

    def terminate(self, wait=False):
        self.terminated += 1
        self.state["sandbox_terminations"].append(self)


def make_fake_modal():
    state = {
        "images": {},
        "volumes": {},
        "published": [],
        "dockerfile_calls": [],
        "debian_slim_calls": [],
        "image_name_calls": [],
        "volume_calls": [],
        "function_calls": [],
        "app_lookups": [],
        "app_runs": [],
        "sandbox_calls": [],
        "sandbox_stdout": "",
        "sandbox_stderr": "",
        "sandbox_exit": 0,
        "sandbox_terminations": [],
        "next_image_id": "im-built-1",
        "auth_error": None,
        "function_error": None,
        "function_hook": None,
        "execute_functions": False,
        "sandbox_error": None,
    }
    fake = types.ModuleType("modal")
    fake.state = state
    fake.exception = types.SimpleNamespace(NotFoundError=NotFoundError, AuthError=AuthError)

    @contextlib.contextmanager
    def enable_output(*_args, **_kwargs):
        yield

    fake.enable_output = enable_output

    class Image:
        @staticmethod
        def from_dockerfile(path, **kwargs):
            state["dockerfile_calls"].append({"path": path, **kwargs})
            return FakeImage(str(path), state, dockerfile=True)

        @staticmethod
        def from_name(name, **kwargs):
            state["image_name_calls"].append({"name": name, **kwargs})
            return FakeImage(name, state)

        @staticmethod
        def from_registry(tag, **kwargs):
            state.setdefault("image_registry_calls", []).append({"tag": tag, **kwargs})
            state["images"].setdefault(tag, "im-registry-1")
            return FakeImage(tag, state)

        @staticmethod
        def debian_slim(python_version=None, **kwargs):
            state["debian_slim_calls"].append({"python_version": python_version, **kwargs})
            return FakeImage("debian-slim", state, python_version=python_version)

    class Volume:
        @staticmethod
        def from_name(name, create_if_missing=False, version=None, **kwargs):
            state["volume_calls"].append(
                {"name": name, "create_if_missing": create_if_missing, "version": version, **kwargs}
            )
            if state.get("auth_error") is not None:
                raise state["auth_error"]
            if name not in state["volumes"]:
                if not create_if_missing:
                    raise NotFoundError(f"Volume {name!r} not found in environment 'main'")
                state["volumes"][name] = FakeVolume(name)
            return state["volumes"][name]

    class Sandbox:
        @staticmethod
        def create(*args, **kwargs):
            state["sandbox_calls"].append({"args": list(args), "kwargs": kwargs})
            if state.get("sandbox_error") is not None:
                raise state["sandbox_error"]
            return FakeSandbox(
                state["sandbox_stdout"],
                state["sandbox_stderr"],
                state["sandbox_exit"],
                state,
            )

    class App(FakeApp):
        def __init__(self, name=None):
            super().__init__(name, state)

        @staticmethod
        def lookup(name, create_if_missing=False):
            state["app_lookups"].append({"name": name, "create_if_missing": create_if_missing})
            return FakeApp(name, state)

    fake.Image = Image
    fake.Volume = Volume
    fake.Sandbox = Sandbox
    fake.App = App
    return fake


def complete_manifest():
    manifest = {}
    index = 0
    for _name, repo, _path, files in modal_hi3d.WEIGHT_GROUP_SPECS:
        entry = {"repo": repo, "revision": "r1", "files": {}}
        for filename in files:
            index += 1
            digest = hashlib.sha256(f"{repo}/{filename}".encode("utf-8")).hexdigest()
            entry["files"][filename] = [100 + index, digest]
        manifest[repo] = entry
    return manifest


def seed_volume_files(volume, manifest):
    volume.seed(modal_hi3d.MANIFEST_PATH, json.dumps(manifest).encode("utf-8"))
    for _name, repo, path, files in modal_hi3d.WEIGHT_GROUP_SPECS:
        for filename in files:
            size = manifest[repo]["files"][filename][0]
            volume.seed(f"{path}/{filename}", b"x" * size)


def healthy_doctor_payload(**overrides):
    payload = {
        "baked_in_image": False,
        "baked_paths": [],
        "manifestExists": True,
        "bakeScriptExists": True,
        "workerExists": True,
        "backgroundImports": {"rembg": True, "onnxruntime": True},
        "backgroundError": "",
        "verifyExitCode": 0,
        "verifyOutput": "baked 0.13 GB -> /data/hi3d-jobs/weights/hi3d",
    }
    payload.update(overrides)
    return modal_hi3d.DOCTOR_MARKER + json.dumps(payload)


class FakePopen:
    def __init__(self, spec):
        self.spec = spec
        self.cmd = spec["cmd"]
        self.stdout = iter(spec.get("lines", ["bake output\n"]))
        self.returncode = spec.get("code", 0)
        self.spec["commands"].append(self.cmd)

    def wait(self):
        if self.spec.get("on_run") is not None:
            self.spec["on_run"](self.cmd)
        return self.returncode


class ModalImageTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmpdir = Path(self._tmp.name)
        self.fake = make_fake_modal()
        self.fake.state["images"]["modefy-hi3d-runtime"] = "im-existing"
        self.modules_patch = mock.patch.dict(sys.modules, {"modal": self.fake})
        self.modules_patch.start()
        self.addCleanup(self.modules_patch.stop)
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "MODAL_APP_NAME": "modefy-hi3d",
                "MODAL_IMAGE_NAME": "modefy-hi3d-runtime",
                "MODAL_VOLUME_NAME": "modefy-hi3d-data",
                "MODAL_TOKEN_ID": "ak-test-secret-1234",
                "MODAL_TOKEN_SECRET": "as-test-secret-5678",
                "MODAL_POLL_SECONDS": "0.01",
                "MODAL_RESOLVE_DIGEST": "0",
            },
            clear=False,
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def _call_main(self, *argv):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = modal_hi3d.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def _seeded_volume(self, name="modefy-hi3d-data", manifest=None):
        volume = FakeVolume(name)
        seed_volume_files(volume, manifest or complete_manifest())
        self.fake.state["volumes"][name] = volume
        return volume

    def test_dockerfile_default_bakes_and_guards_both_steps(self):
        text = (ROOT / "docker-hi3d" / "Dockerfile").read_text(encoding="utf-8-sig")
        self.assertIn("ARG BAKE_WEIGHTS=1", text)
        self.assertIn("ARG FLASH_ATTN_MAX_JOBS=64", text)
        self.assertIn('MAX_JOBS="${FLASH_ATTN_MAX_JOBS}"', text)
        self.assertIn('if [ "${BAKE_WEIGHTS}" = "1" ]; then python3 /app/bake_weights.py;', text)
        self.assertIn('if [ "${BAKE_WEIGHTS}" = "1" ]; then python3 /app/bake_weights.py --verify;', text)
        for line in text.splitlines():
            if line.startswith("RUN") and "bake_weights.py" in line:
                self.assertIn("BAKE_WEIGHTS", line, line)

    def test_dockerfile_copies_modal_job_worker_before_entrypoint_and_chmod(self):
        text = (ROOT / "docker-hi3d" / "Dockerfile").read_text(encoding="utf-8-sig")
        self.assertIn("COPY modal_job.py /app/modal_job.py", text)
        job_at = text.index("COPY modal_job.py /app/modal_job.py")
        self.assertGreater(job_at, text.index("COPY server.py /app/server.py"))
        self.assertGreater(job_at, text.index("COPY postprocess.py /app/postprocess.py"))
        self.assertLess(job_at, text.index("COPY entrypoint.sh /app/entrypoint.sh"))
        self.assertLess(job_at, text.index("RUN chmod +x /app/entrypoint.sh"))
        self.assertIn("ARG BAKE_WEIGHTS=1", text)
        self.assertIn('if [ "${BAKE_WEIGHTS}" = "1" ]; then python3 /app/bake_weights.py;', text)
        self.assertIn('if [ "${BAKE_WEIGHTS}" = "1" ]; then python3 /app/bake_weights.py --verify;', text)

    def test_dockerfile_pins_background_removal_deps_in_the_dependency_layer(self):
        text = (ROOT / "docker-hi3d" / "Dockerfile").read_text(encoding="utf-8-sig")
        lines = text.splitlines()
        blocks = []
        for index, line in enumerate(lines):
            if "pip3 install -c /etc/sparc3d-constraints.txt" in line:
                block = line
                cursor = index
                while block.rstrip().endswith("\\") and cursor + 1 < len(lines):
                    cursor += 1
                    block += "\n" + lines[cursor]
                blocks.append(block)
        self.assertEqual(len(blocks), 1, blocks)
        layer = blocks[0]
        self.assertIn("onnxruntime==1.23.0", layer)
        self.assertIn("rembg==2.0.69", layer)
        self.assertIn("pymeshlab", layer)
        self.assertIn("fast-simplification==0.2.0", layer)
        for variant in ("Dockerfile.arm64", "Dockerfile.sm120"):
            variant_text = (ROOT / "docker-hi3d" / variant).read_text(encoding="utf-8-sig")
            self.assertIn("onnxruntime==1.23.0", variant_text)
            self.assertIn("rembg==2.0.69", variant_text)
        self.assertIn("ARG BAKE_WEIGHTS=1", text)
        self.assertIn("COPY modal_job.py /app/modal_job.py", text)

    def test_build_image_uses_no_bake_args_and_publishes_named_image(self):
        report = modal_hi3d.build_image()
        self.assertTrue(report["ok"])
        self.assertEqual(report["image"], "modefy-hi3d-runtime")
        self.assertEqual(report["imageId"], "im-built-1")
        calls = self.fake.state["dockerfile_calls"]
        self.assertEqual(len(calls), 1)
        call = calls[0]
        self.assertEqual(call["path"], str(ROOT / "docker-hi3d" / "Dockerfile"))
        self.assertEqual(call["context_dir"], str(ROOT / "docker-hi3d"))
        self.assertEqual(call["build_args"]["BAKE_WEIGHTS"], "0")
        self.assertEqual(call["build_args"]["FLASH_ATTN_MAX_JOBS"], "4")
        self.assertEqual(call["platform"], "linux/amd64")
        self.assertEqual(self.fake.state["published"], [("modefy-hi3d-runtime", "im-built-1")])

    def test_build_image_rejects_a_missing_dockerfile(self):
        with self.assertRaises(modal_hi3d.ModalJobError):
            modal_hi3d.build_image(dockerfile=self.tmpdir / "missing.Dockerfile")
        self.assertEqual(self.fake.state["dockerfile_calls"], [])

    def test_seed_env_keeps_every_weight_path_under_the_volume(self):
        env = modal_hi3d.seed_env()
        self.assertEqual(env["BAKE_ROOT"], "/data/hi3d-jobs/weights/hy3dgen")
        self.assertEqual(env["BAKE_SPARC3D_DIR"], "/data/hi3d-jobs/weights/hi3d")
        self.assertEqual(env["U2NET_HOME"], "/data/hi3d-jobs/weights/u2net")
        self.assertEqual(env["HY3DGEN_MODELS"], "/data/hi3d-jobs/weights/hy3dgen")
        self.assertEqual(env["HI3D_MODEL"], "/data/hi3d-jobs/weights/hi3d")
        self.assertEqual(
            env["HI3D_DINO_MODEL"],
            "/data/hi3d-jobs/weights/hy3dgen/local/facebook/dinov2-large",
        )
        self.assertEqual(
            env["HI3D_CLIP_MODEL"],
            "/data/hi3d-jobs/weights/hy3dgen/local/openai/clip-vit-large-patch14",
        )
        for key in (
            "BAKE_ROOT",
            "BAKE_SPARC3D_DIR",
            "U2NET_HOME",
            "HY3DGEN_MODELS",
            "HI3D_MODEL",
            "HI3D_DINO_MODEL",
            "HI3D_CLIP_MODEL",
        ):
            self.assertTrue(env[key].startswith("/data/hi3d-jobs/weights/"), (key, env[key]))
        self.assertEqual(
            modal_hi3d.MANIFEST_CONTAINER_PATH,
            "/data/hi3d-jobs/weights/hy3dgen/bake-manifest.json",
        )

    def test_seed_volume_creates_v2_cpu_function_and_verifies_host_manifest(self):
        def hook(fn, fn_kwargs, args, kwargs):
            volume = self.fake.state["volumes"]["modefy-hi3d-data"]
            seed_volume_files(volume, complete_manifest())
            volume.commit()
            return {"downloaded": True, "verifyExitCode": 0, "verifyOutput": "baked ok"}

        self.fake.state["function_hook"] = hook
        code, report = modal_hi3d.seed_volume()
        self.assertEqual(code, 0, report)
        self.assertTrue(report["ok"])
        self.assertTrue(report["downloaded"])
        self.assertTrue(report["verify"]["ok"])
        self.assertEqual(len(report["weight_groups"]), 5)
        self.assertTrue(all(group["present"] for group in report["weight_groups"].values()))
        volume = self.fake.state["volumes"]["modefy-hi3d-data"]
        self.assertEqual(volume.commit_calls, 1)
        self.assertEqual(volume.reload_calls, 0)
        volume_call = [call for call in self.fake.state["volume_calls"] if call["name"] == "modefy-hi3d-data"][-1]
        self.assertEqual(volume_call["create_if_missing"], True)
        self.assertEqual(volume_call["version"], 2)
        self.assertEqual(len(self.fake.state["function_calls"]), 1)
        fn_kwargs, _args, call_kwargs = self.fake.state["function_calls"][0]
        self.assertEqual(call_kwargs["download"], True)
        self.assertEqual(fn_kwargs["image"].python_version, "3.11")
        self.assertIn("huggingface_hub", fn_kwargs["image"].pip_packages)
        self.assertIn(
            (str(ROOT / "docker-hi3d" / "bake_weights.py"), "/app/bake_weights.py", True),
            fn_kwargs["image"].local_files,
        )
        self.assertEqual(fn_kwargs["volumes"], {"/data": volume})
        self.assertIs(fn_kwargs["serialized"], True)
        self.assertEqual(fn_kwargs["timeout"], modal_hi3d.SEED_TIMEOUT)
        self.assertNotIn("gpu", fn_kwargs)
        self.assertNotIn("min_containers", fn_kwargs)
        for key in ("BAKE_ROOT", "BAKE_SPARC3D_DIR", "U2NET_HOME", "HY3DGEN_MODELS", "HI3D_MODEL"):
            self.assertEqual(fn_kwargs["env"][key], modal_hi3d.seed_env()[key])
        self.assertIn("modefy-hi3d", self.fake.state["app_runs"])

    def test_seed_reuses_verified_existing_manifest_without_downloading(self):
        volume = self._seeded_volume()

        def hook(fn, fn_kwargs, args, kwargs):
            volume.commit()
            return {"downloaded": False, "verifyExitCode": 0, "verifyOutput": "already baked"}

        self.fake.state["function_hook"] = hook
        code, report = modal_hi3d.seed_volume()
        self.assertEqual(code, 0, report)
        self.assertFalse(report["downloaded"])
        self.assertEqual(self.fake.state["function_calls"][0][2]["download"], False)

    def test_seed_function_runs_bake_then_verify_and_commits(self):
        commands = []

        def on_run(cmd):
            if cmd[2:] == []:
                volume = self.fake.state["volumes"]["modefy-hi3d-data"]
                seed_volume_files(volume, complete_manifest())

        spec = {"commands": commands, "code": 0, "on_run": on_run}

        def popen_factory(cmd, **_kwargs):
            return FakePopen({**spec, "cmd": cmd})

        self.fake.state["execute_functions"] = True
        with mock.patch("subprocess.Popen", side_effect=popen_factory):
            with contextlib.redirect_stdout(io.StringIO()):
                code, report = modal_hi3d.seed_volume()
        self.assertEqual(code, 0, report)
        self.assertTrue(report["downloaded"])
        self.assertEqual(
            commands,
            [
                [sys.executable, "/app/bake_weights.py"],
                [sys.executable, "/app/bake_weights.py", "--verify"],
            ],
        )
        volume = self.fake.state["volumes"]["modefy-hi3d-data"]
        self.assertEqual(volume.commit_calls, 1)
        self.assertTrue(report["ok"])

    def test_seed_function_verify_failure_is_not_a_success(self):
        codes = iter([0, 1])
        commands = []

        def popen_factory(cmd, **_kwargs):
            return FakePopen({"commands": commands, "cmd": cmd, "code": next(codes)})

        self.fake.state["execute_functions"] = True
        with mock.patch("subprocess.Popen", side_effect=popen_factory):
            with contextlib.redirect_stdout(io.StringIO()):
                code, report = modal_hi3d.seed_volume()
        self.assertEqual(code, 1)
        self.assertFalse(report["ok"])
        self.assertTrue(any("--verify failed" in error for error in report["errors"]), report["errors"])
        self.assertEqual(self.fake.state["volumes"]["modefy-hi3d-data"].commit_calls, 0)

    def test_seed_uses_a_python_311_seed_image_without_the_runtime_image(self):
        del self.fake.state["images"]["modefy-hi3d-runtime"]

        def hook(fn, fn_kwargs, args, kwargs):
            volume = self.fake.state["volumes"]["modefy-hi3d-data"]
            seed_volume_files(volume, complete_manifest())
            volume.commit()
            return {"downloaded": True, "verifyExitCode": 0, "verifyOutput": "baked ok"}

        self.fake.state["function_hook"] = hook
        code, report = modal_hi3d.seed_volume()
        self.assertEqual(code, 0, report)
        self.assertEqual(self.fake.state["debian_slim_calls"][0]["python_version"], "3.11")
        self.assertEqual(report["seedPython"], "3.11")
        self.assertEqual(self.fake.state["image_name_calls"], [])

    def test_doctor_with_b300_gpu_pulls_registry_image(self):
        self._seeded_volume()
        self.fake.state["sandbox_stdout"] = healthy_doctor_payload() + "\n"
        with mock.patch.dict(os.environ, {"MODAL_GPU": "B300"}):
            code, report = modal_hi3d.doctor()
        self.assertEqual(code, 0, report)
        self.assertEqual(report["gpu"], "B300")
        self.assertEqual(report["image"], "ghcr.io/defyracks-hue/modefy-hi3d:b300")
        self.assertEqual(
            self.fake.state["image_registry_calls"][0]["tag"],
            "ghcr.io/defyracks-hue/modefy-hi3d:b300",
        )
        sandbox_call = self.fake.state["sandbox_calls"][0]
        self.assertEqual(
            sandbox_call["kwargs"]["image"].name,
            "ghcr.io/defyracks-hue/modefy-hi3d:b300",
        )
        self.assertNotIn("gpu", sandbox_call["kwargs"])

    def test_b300_dockerfile_is_no_bake_and_targets_sm_103(self):
        text = (ROOT / "docker-hi3d" / "Dockerfile.b300").read_text(encoding="utf-8-sig")
        self.assertIn("FROM python:3.10-slim-bookworm", text)
        self.assertIn("ARG TORCH_CUDA_ARCH_LIST=10.3", text)
        self.assertIn("COPY modal_job.py /app/modal_job.py", text)
        self.assertIn("COPY hi3d_fp8.py /app/hi3d_fp8.py", text)
        self.assertIn("COPY native_sparse.py /app/native_sparse.py", text)
        self.assertIn("COPY b300_selftest.py /app/b300_selftest.py", text)
        self.assertIn("COPY b300_smoke_test.py /app/b300_smoke_test.py", text)
        self.assertIn("COPY gpu_prepare.py /app/gpu_prepare.py", text)
        self.assertIn("RUN python3 /app/b300_smoke_test.py", text)
        self.assertIn("RUN python3 /tmp/b300-patches/apply_b300.py", text)
        self.assertIn("HI3D_CFG_BATCH=1", text)
        self.assertIn("HI3D_FP8=0", text)
        self.assertIn("HI3D_FAST_LOAD=1", text)
        self.assertIn("HI3D_SDPA_BACKENDS=cudnn,flash,efficient,math", text)
        self.assertNotIn("RUN python3 /app/bake_weights.py", text)
        smoke = (ROOT / "docker-hi3d" / "b300_smoke_test.py").read_text(encoding="utf-8")
        self.assertIn("sm_103", smoke)
        patch = (ROOT / "docker-hi3d" / "patches" / "apply_b300.py").read_text(encoding="utf-8")
        self.assertIn("HI3D_CFG_BATCH", patch)
        self.assertIn("batch_sample", patch)
        self.assertIn("assign=True", patch)
        self.assertIn('torch.device("meta")', patch)
        self.assertIn("register_buffer(\"freqs\"", patch)
        self.assertIn("low_cpu_mem_usage=True", patch)
        self.assertIn("fast checkpoint load failed", patch)
        self.assertIn("RUN python3 /tmp/b300-patches/patch_rembg.py", text)
        rembg_patch = (ROOT / "docker-hi3d" / "patches" / "patch_rembg.py").read_text(encoding="utf-8")
        self.assertIn("pymatting", rembg_patch)
        self.assertIn("alpha_matting_cutout", rembg_patch)

    def test_doctor_happy_path_reports_five_groups_and_no_baked_weights(self):
        volume = self._seeded_volume()
        self.fake.state["sandbox_stdout"] = healthy_doctor_payload() + "\n"
        code, report = modal_hi3d.doctor()
        self.assertEqual(code, 0, report)
        self.assertTrue(report["ok"])
        self.assertTrue(report["image_present"])
        self.assertTrue(report["volume_present"])
        self.assertEqual(report["image_id"], "im-existing")
        self.assertTrue(report["manifest"]["present"])
        self.assertEqual(
            set(report["weight_groups"]),
            {"hi3d", "coarse", "dino", "clip", "u2net"},
        )
        self.assertTrue(all(group["present"] for group in report["weight_groups"].values()))
        self.assertTrue(report["all_weight_groups_verified"])
        self.assertIs(report["worker_present"], True)
        self.assertIs(report["background_removal_present"], True)
        self.assertIsNone(report["background_removal_error"])
        self.assertIs(report["baked_in_image"], False)
        self.assertTrue(report["verify"]["ok"])
        self.assertEqual(report["errors"], [])

        self.assertEqual(len(self.fake.state["sandbox_calls"]), 1)
        sandbox_call = self.fake.state["sandbox_calls"][0]
        self.assertEqual(sandbox_call["args"][:2], ["python3", "-c"])
        self.assertIn("--verify", sandbox_call["args"][2])
        self.assertIn("/app/modal_job.py", sandbox_call["args"][2])
        self.assertIn("rembg", sandbox_call["args"][2])
        self.assertIn("onnxruntime", sandbox_call["args"][2])
        self.assertEqual(sandbox_call["kwargs"]["image"].name, "modefy-hi3d-runtime")
        self.assertEqual(sandbox_call["kwargs"]["volumes"], {"/data": volume})
        self.assertEqual(sandbox_call["kwargs"]["env"]["BAKE_ROOT"], "/data/hi3d-jobs/weights/hy3dgen")
        self.assertNotIn("gpu", sandbox_call["kwargs"])
        self.assertEqual(len(self.fake.state["sandbox_terminations"]), 1)
        self.assertEqual(volume.read_calls, [modal_hi3d.MANIFEST_PATH])
        self.assertEqual(volume.reload_calls, 0)

    def test_doctor_missing_worker_fails_with_rebuild_message(self):
        self._seeded_volume()
        self.fake.state["sandbox_stdout"] = healthy_doctor_payload(workerExists=False) + "\n"
        code, report = modal_hi3d.doctor()
        self.assertEqual(code, 1)
        self.assertFalse(report["ok"])
        self.assertIs(report["worker_present"], False)
        joined = "\n".join(report["errors"])
        self.assertIn("/app/modal_job.py", joined)
        self.assertIn("python pipeline/modal_hi3d.py build-image", joined)

    def test_doctor_requires_boolean_worker_check(self):
        self._seeded_volume()
        payload = json.loads(healthy_doctor_payload().split(modal_hi3d.DOCTOR_MARKER, 1)[1])
        payload.pop("workerExists")
        self.fake.state["sandbox_stdout"] = modal_hi3d.DOCTOR_MARKER + json.dumps(payload) + "\n"
        code, report = modal_hi3d.doctor()
        self.assertEqual(code, 1)
        self.assertFalse(report["ok"])
        self.assertIsNone(report["worker_present"])
        self.assertTrue(any("workerExists" in error for error in report["errors"]), report["errors"])

    def test_doctor_missing_background_removal_deps_fails_with_rebuild_message(self):
        self._seeded_volume()
        self.fake.state["sandbox_stdout"] = healthy_doctor_payload(
            backgroundImports={"rembg": False, "onnxruntime": True},
            backgroundError="rembg: ModuleNotFoundError: No module named 'rembg'",
        ) + "\n"
        code, report = modal_hi3d.doctor()
        self.assertEqual(code, 1)
        self.assertFalse(report["ok"])
        self.assertIs(report["background_removal_present"], False)
        self.assertIn("rembg", report["background_removal_error"])
        joined = "\n".join(report["errors"])
        self.assertIn("background removal", joined)
        self.assertIn("rembg", joined)
        self.assertIn("python pipeline/modal_hi3d.py build-image", joined)

    def test_doctor_missing_onnxruntime_only_fails(self):
        self._seeded_volume()
        self.fake.state["sandbox_stdout"] = healthy_doctor_payload(
            backgroundImports={"rembg": True, "onnxruntime": False},
            backgroundError="onnxruntime: ModuleNotFoundError: No module named 'onnxruntime'",
        ) + "\n"
        code, report = modal_hi3d.doctor()
        self.assertEqual(code, 1)
        self.assertFalse(report["ok"])
        self.assertIs(report["background_removal_present"], False)
        self.assertIn("onnxruntime", report["background_removal_error"])

    def test_doctor_requires_boolean_background_imports(self):
        self._seeded_volume()
        payload = json.loads(healthy_doctor_payload().split(modal_hi3d.DOCTOR_MARKER, 1)[1])
        payload.pop("backgroundImports")
        self.fake.state["sandbox_stdout"] = modal_hi3d.DOCTOR_MARKER + json.dumps(payload) + "\n"
        code, report = modal_hi3d.doctor()
        self.assertEqual(code, 1)
        self.assertFalse(report["ok"])
        self.assertIsNone(report["background_removal_present"])
        self.assertTrue(any("backgroundImports" in error for error in report["errors"]), report["errors"])

    def test_doctor_requires_both_background_modules_reported(self):
        self._seeded_volume()
        self.fake.state["sandbox_stdout"] = healthy_doctor_payload(
            backgroundImports={"rembg": True}
        ) + "\n"
        code, report = modal_hi3d.doctor()
        self.assertEqual(code, 1)
        self.assertIsNone(report["background_removal_present"])
        self.assertTrue(any("backgroundImports" in error for error in report["errors"]), report["errors"])

    def test_doctor_missing_volume_fails_and_names_seed_command(self):
        self.fake.state["sandbox_stdout"] = healthy_doctor_payload(manifestExists=False) + "\n"
        code, report = modal_hi3d.doctor()
        self.assertEqual(code, 1)
        self.assertFalse(report["ok"])
        self.assertFalse(report["volume_present"])
        joined = "\n".join(report["errors"])
        self.assertIn("python pipeline/modal_hi3d.py seed", joined)
        self.assertNotIn("seed --volume", joined)
        self.assertFalse(report["all_weight_groups_verified"])

    def test_doctor_empty_volume_fails_and_names_seed_command(self):
        self.fake.state["volumes"]["modefy-hi3d-data"] = FakeVolume("modefy-hi3d-data")
        self.fake.state["sandbox_stdout"] = healthy_doctor_payload(
            manifestExists=False,
            verifyExitCode=None,
            verifyOutput="",
        ) + "\n"
        code, report = modal_hi3d.doctor()
        self.assertEqual(code, 1)
        self.assertFalse(report["ok"])
        self.assertTrue(report["volume_present"])
        self.assertFalse(report["manifest"]["present"])
        self.assertFalse(report["verify"]["ok"])
        self.assertTrue(any("seed" in error for error in report["errors"]), report["errors"])
        self.assertTrue(
            any("python pipeline/modal_hi3d.py seed" in error for error in report["errors"]),
            report["errors"],
        )

    def test_doctor_custom_empty_volume_names_the_volume_flag(self):
        self.fake.state["volumes"]["fresh-empty-volume"] = FakeVolume("fresh-empty-volume")
        self.fake.state["sandbox_stdout"] = healthy_doctor_payload(
            manifestExists=False,
            verifyExitCode=None,
        ) + "\n"
        code, report = modal_hi3d.doctor(volume="fresh-empty-volume")
        self.assertEqual(code, 1)
        self.assertTrue(
            any(
                "python pipeline/modal_hi3d.py seed --volume fresh-empty-volume" in error
                for error in report["errors"]
            ),
            report["errors"],
        )

    def test_doctor_missing_group_fails_and_names_seed_command(self):
        manifest = complete_manifest()
        del manifest["rembg/u2net.onnx"]
        volume = FakeVolume("modefy-hi3d-data")
        volume.seed(modal_hi3d.MANIFEST_PATH, json.dumps(manifest).encode("utf-8"))
        for _name, repo, path, files in modal_hi3d.WEIGHT_GROUP_SPECS:
            if repo not in manifest:
                continue
            for filename in files:
                size = manifest[repo]["files"][filename][0]
                volume.seed(f"{path}/{filename}", b"x" * size)
        self.fake.state["volumes"]["modefy-hi3d-data"] = volume
        self.fake.state["sandbox_stdout"] = healthy_doctor_payload(
            verifyExitCode=1,
            verifyOutput="manifest names an unknown source? missing u2net",
        ) + "\n"
        code, report = modal_hi3d.doctor()
        self.assertEqual(code, 1)
        self.assertFalse(report["weight_groups"]["u2net"]["present"])
        self.assertFalse(report["all_weight_groups_verified"])
        self.assertFalse(report["verify"]["ok"])
        self.assertTrue(any("u2net" in error for error in report["errors"]), report["errors"])
        self.assertTrue(
            any("python pipeline/modal_hi3d.py seed" in error for error in report["errors"]),
            report["errors"],
        )

    def test_doctor_detects_wrong_volume_file_size(self):
        manifest = complete_manifest()
        volume = FakeVolume("modefy-hi3d-data")
        volume.seed(modal_hi3d.MANIFEST_PATH, json.dumps(manifest).encode("utf-8"))
        for _name, repo, path, files in modal_hi3d.WEIGHT_GROUP_SPECS:
            for filename in files:
                size = manifest[repo]["files"][filename][0]
                if repo == "facebook/dinov2-large" and filename == "model.safetensors":
                    size += 1
                volume.seed(f"{path}/{filename}", b"x" * size)
        self.fake.state["volumes"]["modefy-hi3d-data"] = volume
        self.fake.state["sandbox_stdout"] = healthy_doctor_payload() + "\n"
        code, report = modal_hi3d.doctor()
        self.assertEqual(code, 1)
        self.assertFalse(report["weight_groups"]["dino"]["present"])
        self.assertIn("model.safetensors", report["weight_groups"]["dino"]["missingInVolume"])
        self.assertFalse(report["all_weight_groups_verified"])

    def test_doctor_missing_image_fails_with_build_image_and_no_sandbox(self):
        del self.fake.state["images"]["modefy-hi3d-runtime"]
        self.fake.state["volumes"]["modefy-hi3d-data"] = self._seeded_volume()
        code, report = modal_hi3d.doctor()
        self.assertEqual(code, 1)
        self.assertFalse(report["ok"])
        self.assertFalse(report["image_present"])
        self.assertIsNone(report["baked_in_image"])
        self.assertEqual(self.fake.state["sandbox_calls"], [])
        self.assertTrue(any("build-image" in error for error in report["errors"]), report["errors"])

    def test_doctor_wrong_image_tag_fails(self):
        with mock.patch.dict(os.environ, {"MODAL_IMAGE_NAME": "modefy-hi3d-runtime:wrong"}):
            self.fake.state["volumes"]["modefy-hi3d-data"] = self._seeded_volume()
            code, report = modal_hi3d.doctor()
        self.assertEqual(code, 1)
        self.assertFalse(report["image_present"])
        self.assertIn("modefy-hi3d-runtime:wrong", "\n".join(report["errors"]))
        self.assertTrue(any("build-image" in error for error in report["errors"]))
        self.assertEqual(self.fake.state["sandbox_calls"], [])

    def test_doctor_baked_weights_are_detected_and_fail(self):
        self._seeded_volume()
        self.fake.state["sandbox_stdout"] = healthy_doctor_payload(
            baked_in_image=True,
            baked_paths=["/opt/hi3d-models/Hi3Dv1.0"],
        ) + "\n"
        code, report = modal_hi3d.doctor()
        self.assertEqual(code, 1)
        self.assertFalse(report["ok"])
        self.assertIs(report["baked_in_image"], True)
        self.assertFalse(report["all_weight_groups_verified"])
        joined = "\n".join(report["errors"])
        self.assertIn("baked weights", joined)
        self.assertIn("/opt/hi3d-models/Hi3Dv1.0", joined)
        self.assertIn("build-image", joined)

    def test_doctor_verify_failure_fails(self):
        self._seeded_volume()
        self.fake.state["sandbox_stdout"] = healthy_doctor_payload(
            verifyExitCode=1,
            verifyOutput="baked file missing: u2net.onnx",
        ) + "\n"
        code, report = modal_hi3d.doctor()
        self.assertEqual(code, 1)
        self.assertFalse(report["ok"])
        self.assertFalse(report["verify"]["ok"])
        self.assertFalse(report["all_weight_groups_verified"])
        self.assertTrue(
            any("--verify failed" in error for error in report["errors"]),
            report["errors"],
        )

    def test_doctor_fails_closed_without_a_result_marker(self):
        self._seeded_volume()
        self.fake.state["sandbox_stdout"] = "all good! weights verified\n"
        code, report = modal_hi3d.doctor()
        self.assertEqual(code, 1)
        self.assertFalse(report["ok"])
        self.assertFalse(report["verify"]["ok"])
        self.assertTrue(
            any("without a result marker" in error for error in report["errors"]),
            report["errors"],
        )

    def test_doctor_fails_closed_when_sandbox_exit_is_nonzero_even_with_ok_marker(self):
        self._seeded_volume()
        self.fake.state["sandbox_stdout"] = healthy_doctor_payload() + "\n"
        self.fake.state["sandbox_exit"] = 1
        code, report = modal_hi3d.doctor()
        self.assertEqual(code, 1)
        self.assertFalse(report["ok"])
        self.assertFalse(report["verify"]["ok"])

    def test_doctor_fails_when_bake_script_is_missing_from_image(self):
        self._seeded_volume()
        self.fake.state["sandbox_stdout"] = healthy_doctor_payload(bakeScriptExists=False) + "\n"
        code, report = modal_hi3d.doctor()
        self.assertEqual(code, 1)
        self.assertFalse(report["verify"]["ok"])
        self.assertTrue(any("/app/bake_weights.py" in error for error in report["errors"]))

    def test_doctor_missing_token_is_actionable_and_redacted(self):
        secret_id = os.environ["MODAL_TOKEN_ID"]
        secret_key = os.environ["MODAL_TOKEN_SECRET"]
        self.fake.state["auth_error"] = AuthError(
            f"Token missing. leaked {secret_id} and {secret_key}"
        )
        code, stdout, stderr = self._call_main("doctor")
        self.assertEqual(code, 1)
        report = json.loads(stdout)
        self.assertFalse(report["ok"])
        self.assertFalse(report["image_present"])
        joined = "\n".join(report["errors"])
        self.assertIn("MODAL_TOKEN_ID", joined)
        self.assertIn("MODAL_TOKEN_SECRET", joined)
        self.assertNotIn(secret_id, stdout)
        self.assertNotIn(secret_key, stdout)
        self.assertNotIn(secret_id, stderr)
        self.assertNotIn(secret_key, stderr)

    def test_doctor_sandbox_error_is_reported_not_success(self):
        self._seeded_volume()
        self.fake.state["sandbox_error"] = RuntimeError("sandbox exploded")
        code, report = modal_hi3d.doctor()
        self.assertEqual(code, 1)
        self.assertFalse(report["ok"])
        self.assertFalse(report["verify"]["ok"])
        self.assertTrue(any("doctor Sandbox failed" in error for error in report["errors"]))

    def test_manifest_weight_report_rejects_malformed_entries(self):
        self.assertFalse(any(group["present"] for group in modal_hi3d.manifest_weight_report(None).values()))
        self.assertFalse(any(group["present"] for group in modal_hi3d.manifest_weight_report({}).values()))
        manifest = complete_manifest()
        manifest["facebook/dinov2-large"]["files"]["config.json"] = [0, "digest"]
        report = modal_hi3d.manifest_weight_report(manifest)
        self.assertFalse(report["dino"]["present"])
        self.assertIn("config.json", report["dino"]["missing"])
        self.assertTrue(report["coarse"]["present"])

    def test_doctor_main_prints_json_and_exits_nonzero_on_empty_volume(self):
        self.fake.state["volumes"]["empty"] = FakeVolume("empty")
        self.fake.state["sandbox_stdout"] = healthy_doctor_payload(
            manifestExists=False,
            verifyExitCode=None,
        ) + "\n"
        code, stdout, stderr = self._call_main("doctor", "--volume", "empty")
        self.assertEqual(code, 1)
        report = json.loads(stdout)
        self.assertFalse(report["ok"])
        self.assertIn("seed --volume empty", stderr)
        self.assertIn("doctor:", stderr)


class CleanupVolume:
    def __init__(self, remove_error=None, listdir_error=None, files=None):
        self.files = dict(files or {})
        self.remove_error = remove_error
        self.listdir_error = listdir_error
        self.remove_calls = []
        self.listdir_calls = []

    def remove_file(self, path, recursive=False):
        self.remove_calls.append((path, recursive))
        if self.remove_error is not None:
            raise self.remove_error
        prefix = str(path).rstrip("/")
        for key in list(self.files):
            if key == prefix or key.startswith(prefix + "/"):
                del self.files[key]

    def listdir(self, path, recursive=False):
        self.listdir_calls.append((path, recursive))
        if self.listdir_error is not None:
            raise self.listdir_error
        prefix = str(path).rstrip("/")
        return [
            FakeFileEntry(key, len(value))
            for key, value in sorted(self.files.items())
            if key == prefix or key.startswith(prefix + "/")
        ]


class RemoteCleanupTest(unittest.TestCase):
    def test_vanished_remote_folder_listdir_not_found_is_clean(self):
        volume = CleanupVolume(listdir_error=NotFoundError('path "hi3d-jobs/job1" does not exist'))
        self.assertEqual(modal_hi3d.remove_remote_job_dir(volume, "job1"), [])

    def test_vanished_remote_folder_remove_not_found_is_clean(self):
        error = NotFoundError('path "hi3d-jobs/job1" does not exist')
        volume = CleanupVolume(remove_error=error, listdir_error=error)
        self.assertEqual(modal_hi3d.remove_remote_job_dir(volume, "job1"), [])

    def test_builtin_file_not_found_is_clean(self):
        volume = CleanupVolume(
            remove_error=FileNotFoundError("gone"),
            listdir_error=FileNotFoundError("gone"),
        )
        self.assertEqual(modal_hi3d.remove_remote_job_dir(volume, "job1"), [])

    def test_cleanup_remote_treats_vanished_folder_as_clean(self):
        volume = CleanupVolume(
            files={"hi3d-jobs/job1/refined.glb": b"x"},
            listdir_error=NotFoundError('path "hi3d-jobs/job1" does not exist'),
        )
        with contextlib.redirect_stdout(io.StringIO()):
            error = modal_hi3d._cleanup_remote(volume, "job1", modal_hi3d.Redactor([]))
        self.assertIsNone(error)

    def test_volume_not_found_is_not_treated_as_missing_folder(self):
        error = NotFoundError("Volume 'modefy-hi3d-data' not found in environment 'main'")
        volume = CleanupVolume(remove_error=error)
        with self.assertRaises(NotFoundError):
            modal_hi3d.remove_remote_job_dir(volume, "job1")

    def test_real_cleanup_errors_still_fail(self):
        volume = CleanupVolume(remove_error=RuntimeError("rpc exploded"))
        with self.assertRaises(RuntimeError):
            modal_hi3d.remove_remote_job_dir(volume, "job1")
        volume = CleanupVolume(remove_error=RuntimeError("rpc exploded"))
        with contextlib.redirect_stdout(io.StringIO()):
            error = modal_hi3d._cleanup_remote(volume, "job1", modal_hi3d.Redactor([]))
        self.assertIsNotNone(error)
        self.assertIn("remote cleanup failed", error)


if __name__ == "__main__":
    unittest.main()
