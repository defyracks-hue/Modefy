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


class AlreadyExistsError(Exception):
    pass


class FakeStatus:
    def __init__(self, state_name="running", exit_code=None, termination_reason_name=None, is_running=True):
        self.state_name = state_name
        self.exit_code = exit_code
        self.termination_reason_name = termination_reason_name
        self.message = None
        self.is_running = is_running


class FakeStream:
    def __init__(self, text=""):
        self._text = text

    def read(self):
        return self._text


class FakeFileEntry:
    def __init__(self, path, size):
        self.path = path
        self.size = size


class FakeUploadBatch:
    def __init__(self, volume, force):
        self.volume = volume
        self.force = force

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def put_file(self, local_file, remote_path):
        data = Path(local_file).read_bytes()
        normalized = str(remote_path).lstrip("/")
        if normalized in self.volume.files and not self.force:
            raise FileExistsError(normalized)
        self.volume.files[normalized] = data
        self.volume.upload_calls.append((str(local_file), normalized, self.force))


class FakeVolume:
    def __init__(self, name, initial_files=None):
        self.name = name
        self.files = {k.lstrip("/"): bytes(v) for k, v in (initial_files or {}).items()}
        self.upload_calls = []
        self.remove_calls = []
        self.listdir_calls = []
        self.force_flags = []

    def seed_file(self, path, data):
        self.files[str(path).lstrip("/")] = bytes(data)

    def batch_upload(self, force=False):
        self.force_flags.append(force)
        return FakeUploadBatch(self, force)

    def read_file(self, path):
        key = str(path).lstrip("/")
        if key not in self.files:
            raise FileNotFoundError(key)
        data = self.files[key]
        return iter([data[i : i + 4] for i in range(0, len(data), 4)])

    def listdir(self, path, recursive=False):
        prefix = str(path).rstrip("/")
        self.listdir_calls.append((prefix, recursive))
        entries = []
        for key in sorted(self.files):
            if key == prefix or key.startswith(prefix + "/"):
                entries.append(FakeFileEntry(key, len(self.files[key])))
        return entries

    def remove_file(self, path, recursive=False):
        prefix = str(path).rstrip("/")
        self.remove_calls.append((prefix, recursive))
        if prefix in self.files:
            del self.files[prefix]
        if recursive:
            for key in [k for k in self.files if k.startswith(prefix + "/")]:
                del self.files[key]


class FakeSandbox:
    def __init__(self, object_id):
        self.object_id = object_id
        self.name = None
        self.poll_script = []
        self.poll_hook = None
        self.poll_calls = 0
        self.exit_code = None
        self.terminated = False
        self.stdout = FakeStream()
        self.stderr = FakeStream()

    def poll(self):
        self.poll_calls += 1
        if self.poll_hook is not None:
            self.poll_hook(self, self.poll_calls)
        if self.poll_script:
            value = self.poll_script.pop(0)
            if value is not None:
                self.exit_code = value
                self.terminated = True
            return value
        return self.exit_code

    def status(self):
        if self.terminated or self.exit_code is not None:
            return FakeStatus(
                state_name="terminated",
                exit_code=self.exit_code,
                termination_reason_name="completed",
                is_running=False,
            )
        return FakeStatus(state_name="running", exit_code=None, is_running=True)

    def terminate(self, wait=False):
        self.terminated = True
        if self.exit_code is None:
            self.exit_code = 0
        return self.exit_code if wait else None


class _FailingStreamAfter:
    """Stdout replacement that fails after a number of progress lines."""

    def __init__(self, allowed, error_cls=BrokenPipeError):
        self.allowed = allowed
        self.error_cls = error_cls
        self.progress_lines = 0

    def write(self, text):
        if text.startswith("@@PROGRESS"):
            self.progress_lines += 1
        if self.progress_lines > self.allowed:
            raise self.error_cls("progress output failed")
        return len(text)

    def flush(self):
        pass


def make_fake_modal():
    state = {
        "app_lookups": [],
        "image_lookups": [],
        "volume_calls": [],
        "create_calls": [],
        "terminate_calls": [],
        "from_id_calls": [],
        "from_name_calls": [],
        "sandboxes": [],
        "volume_obj": None,
        "initial_files": {},
        "on_create": None,
        "create_error": None,
        "terminate_error": None,
        "from_id_error": None,
        "next_id": 1,
    }
    fake = types.ModuleType("modal")
    fake.state = state
    fake.exception = types.SimpleNamespace(
        NotFoundError=NotFoundError,
        AlreadyExistsError=AlreadyExistsError,
    )

    class App:
        def __init__(self, name):
            self.name = name

    def lookup(name, create_if_missing=False, **kwargs):
        state["app_lookups"].append({"name": name, "create_if_missing": create_if_missing, **kwargs})
        return App(name)

    class _FakeImage:
        def __init__(self, name, registry=None):
            self.name = name
            self.registry = registry
            self.object_id = "im-fake"
            self.build_calls = 0

        def build(self):
            self.build_calls += 1
            return self

    class Image:
        @staticmethod
        def from_name(name, **kwargs):
            state["image_lookups"].append({"name": name, **kwargs})
            return _FakeImage(name)

        @staticmethod
        def from_registry(tag, **kwargs):
            state["image_lookups"].append({"registry": tag, **kwargs})
            return _FakeImage(tag, registry=tag)

    class Volume:
        @staticmethod
        def from_name(name, create_if_missing=False, version=None, **kwargs):
            state["volume_calls"].append(
                {"name": name, "create_if_missing": create_if_missing, "version": version, **kwargs}
            )
            volume = FakeVolume(name, state["initial_files"])
            state["volume_obj"] = volume
            return volume

    class Sandbox:
        @staticmethod
        def create(*args, **kwargs):
            state["create_calls"].append({"args": list(args), "kwargs": kwargs})
            if state["create_error"] is not None:
                raise state["create_error"]
            sandbox = FakeSandbox(f"sb-{state['next_id']}")
            state["next_id"] += 1
            sandbox.name = kwargs.get("name")
            state["sandboxes"].append(sandbox)
            if state["on_create"] is not None:
                state["on_create"](sandbox, args, kwargs)
            return sandbox

        @staticmethod
        def from_id(sandbox_id, **kwargs):
            state["from_id_calls"].append(sandbox_id)
            if state["from_id_error"] is not None:
                raise state["from_id_error"]
            for sandbox in state["sandboxes"]:
                if sandbox.object_id == sandbox_id:
                    return sandbox
            raise NotFoundError(sandbox_id)

        @staticmethod
        def from_name(app_name, name):
            state["from_name_calls"].append((app_name, name))
            for sandbox in state["sandboxes"]:
                if sandbox.name == name and not sandbox.terminated:
                    return sandbox
            raise NotFoundError(name)

    def fake_terminate(sandbox):
        original = sandbox.terminate

        def wrapped(wait=False):
            state["terminate_calls"].append(sandbox.object_id)
            if state["terminate_error"] is not None:
                raise state["terminate_error"]
            return original(wait=wait)

        sandbox.terminate = wrapped

    original_create = Sandbox.create

    class WrappedSandbox:
        @staticmethod
        def create(*args, **kwargs):
            sandbox = original_create(*args, **kwargs)
            fake_terminate(sandbox)
            return sandbox

        @staticmethod
        def from_id(sandbox_id, **kwargs):
            return Sandbox.from_id(sandbox_id, **kwargs)

        @staticmethod
        def from_name(app_name, name):
            return Sandbox.from_name(app_name, name)

    fake.App = types.SimpleNamespace(lookup=lookup)
    fake.Image = Image
    fake.Volume = Volume
    fake.Sandbox = WrappedSandbox
    return fake


class ModalRunnerTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmpdir = Path(self._tmp.name)
        self.job_id = "job1"
        self.job_dir = self.tmpdir / "job"
        self.job_dir.mkdir()
        self.input_path = self.tmpdir / "input.png"
        self.input_path.write_bytes(b"png-input-bytes")
        self.settings = {"resolution": 512, "num_inference_steps": 5, "scheduler": "euler"}
        self.fake = make_fake_modal()
        self.fake.state["initial_files"] = {
            "hi3d-jobs/weights/hy3dgen/bake-manifest.json": b'{"version": 1}'
        }
        self.modules_patch = mock.patch.dict(sys.modules, {"modal": self.fake})
        self.modules_patch.start()
        self.addCleanup(self.modules_patch.stop)
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "MODAL_APP_NAME": "modefy-hi3d",
                "MODAL_IMAGE_NAME": "modefy-hi3d-runtime",
                "MODAL_VOLUME_NAME": "modefy-hi3d-data",
                "MODAL_TOKEN_ID": "ak-test-1234",
                "MODAL_TOKEN_SECRET": "as-test-9876",
                "MODAL_POLL_SECONDS": "0.01",
                "MODAL_RESOLVE_DIGEST": "0",
                "MODAL_SANDBOX_TIMEOUT": "300",
            },
            clear=False,
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def _volume(self):
        return self.fake.state["volume_obj"]

    def _result_doc(self, *, ok=True, glb_bytes=b"glTF-refined", overrides=None):
        result = {
            "schema": 1,
            "jobId": self.job_id,
            "ok": ok,
            "error": None if ok else "RuntimeError: worker exploded",
            "inputSha256": modal_hi3d.sha256_file(self.input_path),
            "settingsSha256": modal_hi3d.settings_sha256(self.settings),
            "settings": self.settings,
            "glb": "refined.glb" if ok else None,
            "glbBytes": len(glb_bytes) if ok else 0,
            "glbSha256": hashlib.sha256(glb_bytes).hexdigest() if ok else None,
            "prepare": {"printReady": True, "watertight": True},
            "scheduler": "euler",
            "startedAt": 1.0,
            "updated": 2.0,
        }
        if overrides:
            result.update(overrides)
        return result

    def _seed_remote_result(self, *, ok=True, glb_bytes=b"glTF-refined", overrides=None):
        volume = self._volume()
        result = self._result_doc(ok=ok, glb_bytes=glb_bytes, overrides=overrides)
        if ok:
            volume.seed_file(f"hi3d-jobs/{self.job_id}/refined.glb", glb_bytes)
        volume.seed_file(f"hi3d-jobs/{self.job_id}/result.json", json.dumps(result).encode())
        volume.seed_file(f"hi3d-jobs/{self.job_id}/job.log", b"worker log line\n")
        return result

    def _seed_remote_job_files(self):
        self.fake.state["initial_files"].update(
            {
                f"hi3d-jobs/{self.job_id}/input.png": b"old-input",
                f"hi3d-jobs/{self.job_id}/result.json": b'{"ok": true}',
                f"hi3d-jobs/{self.job_id}/refined.glb": b"glTF-refined",
                f"hi3d-jobs/{self.job_id}/job.log": b"worker log line\n",
            }
        )

    def _run(self, *extra, stdout=None, stderr=None):
        out = stdout if stdout is not None else io.StringIO()
        err = stderr if stderr is not None else io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = modal_hi3d.main(
                [
                    "run",
                    "--job-id",
                    self.job_id,
                    "--input",
                    str(self.input_path),
                    "--job-dir",
                    str(self.job_dir),
                    "--settings-json",
                    json.dumps(self.settings),
                    "--timeout",
                    "300",
                    *extra,
                ]
            )
        out_text = out.getvalue() if hasattr(out, "getvalue") else ""
        err_text = err.getvalue() if hasattr(err, "getvalue") else ""
        return rc, out_text, err_text

    def _sidecar(self):
        return json.loads((self.job_dir / "modal-sandbox.json").read_text(encoding="utf-8"))

    def _result_line(self, stdout):
        lines = [line for line in stdout.splitlines() if line.startswith("@@RESULT ")]
        self.assertEqual(len(lines), 1, stdout)
        return json.loads(lines[0][len("@@RESULT ") :])

    def _wire_worker(self, *, glb_bytes=b"glTF-refined", exit_code=0, ok=True, overrides=None, write_result=True):
        seen = {"create_state": [], "poll_states": []}

        def on_create(sandbox, args, kwargs):
            seen["create_state"].append(self._sidecar()["state"])
            sandbox.poll_script = [None, exit_code]

            def poll_hook(sb, n):
                seen["poll_states"].append(self._sidecar()["state"])
                if n == 2 and write_result:
                    self._seed_remote_result(ok=ok, glb_bytes=glb_bytes, overrides=overrides)

            sandbox.poll_hook = poll_hook

        self.fake.state["on_create"] = on_create
        return seen

    def test_prewarm_builds_b300_image_and_runs_gpu_selftest(self):
        with mock.patch.dict(os.environ, {"MODAL_GPU": "B300"}):
            def on_create(sandbox, args, kwargs):
                sandbox.stdout = FakeStream("SELFTEST_OK\n")
                sandbox.poll_script = [0]

            self.fake.state["on_create"] = on_create
            code, report = modal_hi3d.prewarm(timeout=60)
        self.assertEqual(code, 0, report)
        self.assertTrue(report["ok"])
        self.assertEqual(report["gpu"], "B300")
        call = self.fake.state["create_calls"][0]
        self.assertEqual(call["args"][:2], ["python3", "/app/b300_selftest.py"])
        self.assertEqual(call["kwargs"]["gpu"], "B300")
        self.assertEqual(call["kwargs"]["cpu"], 2.0)
        self.assertEqual(call["kwargs"]["memory"], 4096)
        self.assertEqual(
            self.fake.state["image_lookups"][0],
            {"registry": "ghcr.io/defyracks-hue/modefy-hi3d:b300"},
        )

    def test_b300_gpu_uses_registry_image_and_b300_sandbox(self):
        with mock.patch.dict(os.environ, {"MODAL_GPU": "B300"}):
            self._wire_worker()
            rc, stdout, _stderr = self._run()
        self.assertEqual(rc, 0, stdout)
        kwargs = self.fake.state["create_calls"][0]["kwargs"]
        self.assertEqual(kwargs["gpu"], "B300")
        self.assertEqual(kwargs["cpu"], 16.0)
        self.assertEqual(kwargs["memory"], 32768)
        self.assertEqual(
            self.fake.state["image_lookups"][0],
            {"registry": "ghcr.io/defyracks-hue/modefy-hi3d:b300"},
        )
        self.assertEqual(kwargs["env"]["HI3D_CFG_BATCH"], "1")
        self.assertEqual(kwargs["env"]["HI3D_FP8"], "0")
        self.assertTrue(kwargs["env"]["HI3D_SDPA_BACKENDS"].startswith("cudnn,flash"))
        self.assertEqual(kwargs["env"]["HI3D_TIMING"], "1")

    def test_happy_lifecycle_creates_one_h200_sandbox_and_cleans_up(self):
        seen = self._wire_worker()
        rc, stdout, _stderr = self._run()

        self.assertEqual(rc, 0, stdout)
        create_calls = self.fake.state["create_calls"]
        self.assertEqual(len(create_calls), 1)
        args = create_calls[0]["args"]
        kwargs = create_calls[0]["kwargs"]
        volume = self._volume()

        self.assertEqual(args[:2], ["python3", "/app/modal_job.py"])
        self.assertEqual(args[args.index("--job-id") + 1], self.job_id)
        self.assertEqual(args[args.index("--input") + 1], "/data/hi3d-jobs/job1/input.png")
        self.assertEqual(args[args.index("--output") + 1], "/data/hi3d-jobs/job1/refined.glb")
        self.assertEqual(args[args.index("--result") + 1], "/data/hi3d-jobs/job1/result.json")
        self.assertEqual(json.loads(args[args.index("--settings-json") + 1]), self.settings)

        self.assertEqual(kwargs["gpu"], "H200")
        self.assertEqual(kwargs["runtime"], "gvisor")
        self.assertEqual(kwargs["timeout"], 300)
        self.assertEqual(kwargs["name"], "modefy-hi3d-job1")
        self.assertEqual(list(kwargs["volumes"].keys()), ["/data"])
        self.assertIs(kwargs["volumes"]["/data"], volume)
        self.assertEqual(self.fake.state["app_lookups"][0]["name"], "modefy-hi3d")
        self.assertTrue(self.fake.state["app_lookups"][0]["create_if_missing"])
        self.assertEqual(self.fake.state["image_lookups"][0]["name"], "modefy-hi3d-runtime")
        self.assertEqual(
            self.fake.state["volume_calls"][0],
            {"name": "modefy-hi3d-data", "create_if_missing": True, "version": 2},
        )
        env = kwargs["env"]
        self.assertEqual(env["HI3D_WARM_TRITON"], "0")
        self.assertEqual(env["HI3D_LOCAL_FILES_ONLY"], "1")
        self.assertEqual(env["HI3D_WEIGHTS_REQUIRED"], "1")
        self.assertEqual(env["HI3D_DATA_DIR"], "/data/hi3d-jobs")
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
        self.assertFalse(any("TOKEN" in key for key in env))

        self.assertEqual(volume.upload_calls[0][1], "hi3d-jobs/job1/input.png")
        self.assertTrue(all(flag for flag in volume.force_flags))

        self.assertEqual(seen["create_state"], ["creating"])
        self.assertTrue(seen["poll_states"])
        self.assertEqual(set(seen["poll_states"]), {"running"})

        local_glb = self.job_dir / "hi3d_refined.glb"
        self.assertEqual(local_glb.read_bytes(), b"glTF-refined")
        meta = json.loads((self.job_dir / "hi3d_refined.glb.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["input"], modal_hi3d.sha256_file(self.input_path))
        self.assertEqual(meta["id"], self.job_id)
        self.assertEqual(meta["prepare"], {"printReady": True, "watertight": True})
        self.assertEqual(meta["scheduler"], "euler")
        self.assertEqual(meta["settingsSha256"], modal_hi3d.settings_sha256(self.settings))
        remote = json.loads((self.job_dir / "hi3d_remote.json").read_text(encoding="utf-8"))
        self.assertEqual(remote["backend"], "modal")
        self.assertEqual(remote["remote_id"], self.job_id)
        self.assertEqual(remote["sandbox_id"], "sb-1")
        self.assertEqual(remote["status"], "done")

        self.assertEqual(self.fake.state["terminate_calls"], ["sb-1"])
        self.assertEqual([k for k in volume.files if k.startswith("hi3d-jobs/job1/")], [])
        self.assertIn("hi3d-jobs/weights/hy3dgen/bake-manifest.json", volume.files)

        sidecar = self._sidecar()
        self.assertEqual(sidecar["state"], "terminated")
        self.assertEqual(sidecar["sandboxId"], "sb-1")
        self.assertEqual(sidecar["exitCode"], 0)
        self.assertIsNone(sidecar["error"])
        self.assertFalse(sidecar["reused"])

        result = self._result_line(stdout)
        self.assertEqual(result["glb"], str(local_glb))
        self.assertEqual(result["scheduler"], "euler")
        self.assertEqual(result["prepare"], {"printReady": True, "watertight": True})
        self.assertFalse(result["reused"])
        self.assertEqual(result["sandboxId"], "sb-1")

    def test_remote_result_is_reused_without_a_sandbox(self):
        self.fake.state["initial_files"].update(
            {
                "hi3d-jobs/job1/refined.glb": b"glTF-remote-reuse",
                "hi3d-jobs/job1/input.png": b"old-input",
            }
        )
        result = self._result_doc(glb_bytes=b"glTF-remote-reuse")
        self.fake.state["initial_files"]["hi3d-jobs/job1/result.json"] = json.dumps(result).encode()
        self.fake.state["initial_files"]["hi3d-jobs/job1/job.log"] = b"worker log\n"

        rc, stdout, _stderr = self._run()

        self.assertEqual(rc, 0, stdout)
        self.assertEqual(self.fake.state["create_calls"], [])
        self.assertEqual(self.fake.state["terminate_calls"], [])
        self.assertEqual(self.fake.state["app_lookups"], [])
        self.assertEqual(self.fake.state["image_lookups"], [])
        volume = self._volume()
        self.assertEqual((self.job_dir / "hi3d_refined.glb").read_bytes(), b"glTF-remote-reuse")
        self.assertEqual([k for k in volume.files if k.startswith("hi3d-jobs/job1/")], [])
        sidecar = self._sidecar()
        self.assertEqual(sidecar["state"], "terminated")
        self.assertTrue(sidecar["reused"])
        result_line = self._result_line(stdout)
        self.assertTrue(result_line["reused"])
        self.assertIsNone(result_line["sandboxId"])

        rc2, stdout2, _stderr2 = self._run()
        self.assertEqual(rc2, 0, stdout2)
        self.assertEqual(self.fake.state["create_calls"], [])
        self.assertEqual(self.fake.state["terminate_calls"], [])
        self.assertTrue(self._result_line(stdout2)["reused"])

    def test_stale_remote_result_fails_without_starting_a_sandbox(self):
        stale = self._result_doc()
        stale["settingsSha256"] = "0" * 64
        self.fake.state["initial_files"]["hi3d-jobs/job1/result.json"] = json.dumps(stale).encode()
        self.fake.state["initial_files"]["hi3d-jobs/job1/refined.glb"] = b"stale-glb"

        rc, stdout, _stderr = self._run()

        self.assertEqual(rc, 1)
        self.assertEqual(self.fake.state["create_calls"], [])
        self.assertEqual(self.fake.state["terminate_calls"], [])
        self.assertIn("stale", stdout)
        self.assertIn("stale", self._sidecar()["error"])
        volume = self._volume()
        self.assertIn("hi3d-jobs/job1/result.json", volume.files)
        self.assertIn("hi3d-jobs/job1/refined.glb", volume.files)
        self.assertFalse((self.job_dir / "hi3d_refined.glb").exists())

    def test_cancel_marker_before_creation_stops_without_a_sandbox(self):
        (self.job_dir / "modal-cancel").write_text("cancel\n", encoding="utf-8")

        rc, stdout, _stderr = self._run()

        self.assertEqual(rc, 1)
        self.assertEqual(self.fake.state["create_calls"], [])
        self.assertEqual(self.fake.state["terminate_calls"], [])
        self.assertIn("cancelled", stdout.lower())
        sidecar = self._sidecar()
        self.assertEqual(sidecar["state"], "terminated")
        self.assertIn("cancelled", sidecar["error"].lower())
        self.assertFalse((self.job_dir / "modal-cancel").exists())
        self.assertEqual(self.fake.state["volume_calls"], [])

    def test_cancel_marker_after_creation_terminates_exactly_once(self):
        def on_create(sandbox, args, kwargs):
            (self.job_dir / "modal-cancel").write_text("cancel\n", encoding="utf-8")
            sandbox.poll_script = [None, 0]

        self.fake.state["on_create"] = on_create

        rc, stdout, _stderr = self._run()

        self.assertEqual(rc, 1)
        self.assertEqual(len(self.fake.state["create_calls"]), 1)
        self.assertEqual(self.fake.state["terminate_calls"], ["sb-1"])
        self.assertIn("cancelled", stdout.lower())
        sidecar = self._sidecar()
        self.assertEqual(sidecar["state"], "terminated")
        self.assertIn("cancelled after Sandbox creation", sidecar["error"])
        self.assertFalse((self.job_dir / "modal-cancel").exists())
        volume = self._volume()
        self.assertEqual([k for k in volume.files if k.startswith("hi3d-jobs/job1/")], [])
        self.assertFalse((self.job_dir / "hi3d_refined.glb").exists())

    def test_cancel_marker_while_running_terminates_exactly_once(self):
        def on_create(sandbox, args, kwargs):
            sandbox.poll_script = [None, 0]

            def poll_hook(sb, n):
                (self.job_dir / "modal-cancel").write_text("cancel\n", encoding="utf-8")

            sandbox.poll_hook = poll_hook

        self.fake.state["on_create"] = on_create

        rc, stdout, _stderr = self._run()

        self.assertEqual(rc, 1)
        self.assertEqual(len(self.fake.state["create_calls"]), 1)
        self.assertEqual(self.fake.state["terminate_calls"], ["sb-1"])
        self.assertIn("cancelled while the Sandbox was running", self._sidecar()["error"])
        self.assertIn("cancelled", stdout.lower())
        self.assertFalse((self.job_dir / "modal-cancel").exists())

    def test_worker_exit_code_1_records_failure_saves_log_and_terminates_once(self):
        self._wire_worker(ok=False, write_result=True, exit_code=1)

        rc, stdout, stderr = self._run()

        self.assertEqual(rc, 1)
        self.assertEqual(len(self.fake.state["create_calls"]), 1)
        self.assertEqual(self.fake.state["terminate_calls"], ["sb-1"])
        self.assertIn("@@ERROR", stdout)
        self.assertIn("worker exploded", stdout)
        self.assertIn("worker exploded", stderr)
        failure_log = self.job_dir / "hi3d_modal_failure.log"
        self.assertTrue(failure_log.is_file())
        text = failure_log.read_text(encoding="utf-8")
        self.assertIn("remote job.log", text)
        self.assertIn("worker log line", text)
        self.assertIn("worker exploded", text)
        self.assertIn("remote result.json", text)
        sidecar = self._sidecar()
        self.assertEqual(sidecar["state"], "terminated")
        self.assertEqual(sidecar["exitCode"], 1)
        self.assertIn("worker exploded", sidecar["error"])
        volume = self._volume()
        self.assertEqual([k for k in volume.files if k.startswith("hi3d-jobs/job1/")], [])
        self.assertFalse((self.job_dir / "hi3d_refined.glb").exists())

    def test_worker_crash_without_result_json_fails_is_actionable_and_terminates_once(self):
        self._wire_worker(exit_code=1, write_result=False)

        rc, stdout, _stderr = self._run()

        self.assertEqual(rc, 1)
        self.assertEqual(self.fake.state["terminate_calls"], ["sb-1"])
        self.assertIn("without writing result.json", stdout)
        self.assertTrue((self.job_dir / "hi3d_modal_failure.log").is_file())
        self.assertEqual(self._sidecar()["state"], "terminated")

    def test_missing_weight_manifest_fails_before_sandbox_creation(self):
        self.fake.state["initial_files"] = {}

        rc, stdout, _stderr = self._run()

        self.assertEqual(rc, 1)
        self.assertEqual(self.fake.state["create_calls"], [])
        self.assertEqual(self.fake.state["terminate_calls"], [])
        self.assertIn("seed", stdout.lower())
        self.assertEqual(self._sidecar()["state"], "terminated")
        self.assertIn("weight manifest", self._sidecar()["error"])
        self.assertFalse((self.job_dir / "hi3d_refined.glb").exists())

    def test_tokens_are_redacted_from_errors_logs_and_sidecar(self):
        self.fake.state["create_error"] = RuntimeError(
            "auth failed for ak-test-1234 and as-test-9876"
        )

        rc, stdout, stderr = self._run()

        self.assertEqual(rc, 1)
        self.assertEqual(len(self.fake.state["create_calls"]), 1)
        self.assertEqual(self.fake.state["terminate_calls"], [])
        env = self.fake.state["create_calls"][0]["kwargs"]["env"]
        self.assertFalse(any("TOKEN" in key for key in env))
        self.assertNotIn("ak-test-1234", env.values())
        self.assertNotIn("as-test-9876", env.values())

        sidecar_text = (self.job_dir / "modal-sandbox.json").read_text(encoding="utf-8")
        failure_text = (self.job_dir / "hi3d_modal_failure.log").read_text(encoding="utf-8")
        for blob in (stdout, stderr, sidecar_text, failure_text):
            self.assertNotIn("ak-test-1234", blob)
            self.assertNotIn("as-test-9876", blob)
        self.assertIn("[REDACTED]", stdout)
        self.assertIn("[REDACTED]", sidecar_text)
        self.assertIn("[REDACTED]", failure_text)
        self.assertEqual(self._sidecar()["state"], "terminated")

    def test_empty_glb_is_never_reported_as_success(self):
        self._wire_worker(glb_bytes=b"")

        rc, stdout, _stderr = self._run()

        self.assertEqual(rc, 1)
        self.assertEqual(self.fake.state["terminate_calls"], ["sb-1"])
        self.assertFalse((self.job_dir / "hi3d_refined.glb").exists())
        self.assertIn("missing or empty", stdout)
        self.assertIn("missing or empty", self._sidecar()["error"])
        self.assertTrue((self.job_dir / "hi3d_modal_failure.log").is_file())
        volume = self._volume()
        self.assertEqual([k for k in volume.files if k.startswith("hi3d-jobs/job1/")], [])

    def test_missing_glb_and_hash_mismatch_are_failures(self):
        seen_overrides = {"glb": "refined.glb", "glbSha256": "f" * 64}
        self._wire_worker(overrides=seen_overrides)

        rc, stdout, _stderr = self._run()

        self.assertEqual(rc, 1)
        self.assertIn("sha256 mismatch", stdout)
        self.assertFalse((self.job_dir / "hi3d_refined.glb").exists())
        self.assertEqual(self.fake.state["terminate_calls"], ["sb-1"])

    def test_missing_remote_glb_is_a_failure(self):
        def on_create(sandbox, args, kwargs):
            sandbox.poll_script = [None, 0]

            def poll_hook(sb, n):
                if n == 2:
                    result = self._result_doc()
                    self._volume().seed_file(
                        f"hi3d-jobs/{self.job_id}/result.json", json.dumps(result).encode()
                    )

            sandbox.poll_hook = poll_hook

        self.fake.state["on_create"] = on_create

        rc, stdout, _stderr = self._run()

        self.assertEqual(rc, 1)
        self.assertIn("missing on the Modal Volume", stdout)
        self.assertFalse((self.job_dir / "hi3d_refined.glb").exists())
        self.assertEqual(self.fake.state["terminate_calls"], ["sb-1"])
        self.assertEqual([k for k in self._volume().files if k.startswith("hi3d-jobs/job1/")], [])

    def test_nonzero_exit_code_with_ok_result_is_a_failure(self):
        self._wire_worker(exit_code=2)

        rc, stdout, _stderr = self._run()

        self.assertEqual(rc, 1)
        self.assertIn("exited 2 after reporting success", stdout)
        self.assertFalse((self.job_dir / "hi3d_refined.glb").exists())
        self.assertEqual(self.fake.state["terminate_calls"], ["sb-1"])

    def test_terminate_api_failure_keeps_sidecar_running_and_remote_data(self):
        self._wire_worker()
        self.fake.state["terminate_error"] = RuntimeError("terminate api down")

        rc, stdout, _stderr = self._run()

        self.assertEqual(rc, 1)
        self.assertEqual(self.fake.state["terminate_calls"], ["sb-1"])
        self.assertIn("terminate failed", stdout)
        sidecar = self._sidecar()
        self.assertEqual(sidecar["state"], "running")
        self.assertIn("terminate failed", sidecar["error"])
        volume = self._volume()
        self.assertIn("hi3d-jobs/job1/input.png", volume.files)
        self.assertIn("hi3d-jobs/job1/result.json", volume.files)

    def test_failure_log_write_failure_keeps_remote_folder(self):
        self._wire_worker(ok=False, write_result=True, exit_code=1)

        with mock.patch.object(modal_hi3d, "_write_failure_log", side_effect=OSError("disk full")):
            rc, stdout, _stderr = self._run()

        self.assertEqual(rc, 1)
        self.assertEqual(self.fake.state["terminate_calls"], ["sb-1"])
        self.assertIn("could not write the failure log", stdout)
        sidecar = self._sidecar()
        self.assertEqual(sidecar["state"], "terminated")
        self.assertIn("could not write the failure log", sidecar["error"])
        self.assertIn("kept the remote folder", sidecar["error"])
        self.assertFalse(sidecar["cleanup"]["ok"])
        self.assertIn("kept the remote folder", sidecar["cleanup"]["error"])
        volume = self._volume()
        self.assertIn("hi3d-jobs/job1/job.log", volume.files)
        self.assertIn("hi3d-jobs/job1/result.json", volume.files)

    def test_adopts_a_running_sandbox_from_the_sidecar_instead_of_creating_a_second(self):
        existing = self._fake_existing_sandbox("sb-existing")
        modal_hi3d.write_sidecar(
            self.job_dir,
            job_id=self.job_id,
            state="running",
            sandbox_id="sb-existing",
            sandbox_name="modefy-hi3d-job1",
            timeout=300,
            started_at=1.0,
        )
        existing.poll_script = [0]

        def poll_hook(sb, n):
            self._seed_remote_result()

        existing.poll_hook = poll_hook

        rc, stdout, _stderr = self._run()

        self.assertEqual(rc, 0, stdout)
        self.assertEqual(self.fake.state["create_calls"], [])
        self.assertEqual(self.fake.state["from_id_calls"], ["sb-existing"])
        self.assertEqual(self.fake.state["terminate_calls"], ["sb-existing"])
        self.assertEqual((self.job_dir / "hi3d_refined.glb").read_bytes(), b"glTF-refined")

    def test_terminate_subcommand_is_idempotent_and_handles_creating(self):
        existing = self._fake_existing_sandbox("sb-running")
        modal_hi3d.write_sidecar(
            self.job_dir,
            job_id=self.job_id,
            state="running",
            sandbox_id="sb-running",
            sandbox_name="modefy-hi3d-job1",
            timeout=300,
            started_at=1.0,
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = modal_hi3d.main(
                ["terminate", "--job-id", self.job_id, "--job-dir", str(self.job_dir)]
            )
        self.assertEqual(rc, 0)
        report = json.loads(out.getvalue())
        self.assertTrue(report["terminated"])
        self.assertEqual(self.fake.state["terminate_calls"], ["sb-running"])
        self.assertTrue(existing.terminated)
        self.assertEqual(self._sidecar()["state"], "terminated")

        out2 = io.StringIO()
        with contextlib.redirect_stdout(out2):
            rc2 = modal_hi3d.main(
                ["terminate", "--job-id", self.job_id, "--job-dir", str(self.job_dir)]
            )
        self.assertEqual(rc2, 0)
        report2 = json.loads(out2.getvalue())
        self.assertEqual(report2["reason"], "already-terminated")
        self.assertEqual(self.fake.state["terminate_calls"], ["sb-running"])

        creating_dir = self.tmpdir / "creating"
        creating_dir.mkdir()
        modal_hi3d.write_sidecar(
            creating_dir,
            job_id=self.job_id,
            state="creating",
            sandbox_id=None,
            sandbox_name="modefy-hi3d-job1",
            timeout=300,
            started_at=1.0,
        )
        out3 = io.StringIO()
        with contextlib.redirect_stdout(out3):
            rc3 = modal_hi3d.main(
                ["terminate", "--job-id", self.job_id, "--job-dir", str(creating_dir)]
            )
        self.assertEqual(rc3, 0)
        report3 = json.loads(out3.getvalue())
        self.assertEqual(report3["reason"], "cancel-marker-written")
        self.assertTrue((creating_dir / "modal-cancel").is_file())
        self.assertEqual(self.fake.state["terminate_calls"], ["sb-running"])

        empty_dir = self.tmpdir / "empty"
        empty_dir.mkdir()
        out4 = io.StringIO()
        with contextlib.redirect_stdout(out4):
            rc4 = modal_hi3d.main(
                ["terminate", "--job-id", self.job_id, "--job-dir", str(empty_dir)]
            )
        self.assertEqual(rc4, 0)
        self.assertEqual(json.loads(out4.getvalue())["reason"], "no-sidecar")

        gone_dir = self.tmpdir / "gone"
        gone_dir.mkdir()
        modal_hi3d.write_sidecar(
            gone_dir,
            job_id=self.job_id,
            state="running",
            sandbox_id="sb-gone",
            sandbox_name="modefy-hi3d-job1",
            timeout=300,
            started_at=1.0,
        )
        out5 = io.StringIO()
        with contextlib.redirect_stdout(out5):
            rc5 = modal_hi3d.main(
                ["terminate", "--job-id", self.job_id, "--job-dir", str(gone_dir)]
            )
        self.assertEqual(rc5, 0)
        report5 = json.loads(out5.getvalue())
        self.assertTrue(report5["terminated"])
        self.assertEqual(report5["sandboxId"], "sb-gone")
        self.assertEqual(
            json.loads((gone_dir / "modal-sandbox.json").read_text(encoding="utf-8"))["state"],
            "terminated",
        )

    def _write_running_sidecar(self, sandbox_id="sb-existing", job_dir=None):
        modal_hi3d.write_sidecar(
            job_dir or self.job_dir,
            job_id=self.job_id,
            state="running",
            sandbox_id=sandbox_id,
            sandbox_name="modefy-hi3d-job1",
            timeout=300,
            started_at=1.0,
        )

    def test_missing_manifest_preserves_and_terminates_prior_running_sandbox(self):
        existing = self._fake_existing_sandbox("sb-existing")
        self._write_running_sidecar("sb-existing")
        self.fake.state["initial_files"] = {}

        rc, stdout, _stderr = self._run()

        self.assertEqual(rc, 1)
        self.assertEqual(self.fake.state["create_calls"], [])
        self.assertEqual(self.fake.state["terminate_calls"], ["sb-existing"])
        self.assertTrue(existing.terminated)
        sidecar = self._sidecar()
        self.assertEqual(sidecar["state"], "terminated")
        self.assertEqual(sidecar["sandboxId"], "sb-existing")
        self.assertIn("weight manifest", sidecar["error"])
        self.assertIn("weight manifest", stdout)

    def test_early_input_failure_keeps_prior_running_sidecar_intact(self):
        self._fake_existing_sandbox("sb-existing")
        self._write_running_sidecar("sb-existing")
        self.input_path.unlink()

        rc, _stdout, _stderr = self._run()

        self.assertEqual(rc, 1)
        self.assertEqual(self.fake.state["create_calls"], [])
        self.assertEqual(self.fake.state["terminate_calls"], [])
        self.assertEqual(self.fake.state["from_id_calls"], [])
        sidecar = self._sidecar()
        self.assertEqual(sidecar["state"], "running")
        self.assertEqual(sidecar["sandboxId"], "sb-existing")
        self.assertEqual(sidecar["sandboxName"], "modefy-hi3d-job1")
        self.assertIn("input image not found", sidecar["error"])

    def test_non_notfound_adoption_lookup_error_fails_closed_and_preserves_sidecar(self):
        self._fake_existing_sandbox("sb-existing")
        self._write_running_sidecar("sb-existing")
        self.fake.state["from_id_error"] = RuntimeError("modal control plane unavailable")

        rc, stdout, _stderr = self._run()

        self.assertEqual(rc, 1)
        self.assertEqual(self.fake.state["create_calls"], [])
        self.assertEqual(self.fake.state["terminate_calls"], [])
        self.assertEqual(self.fake.state["from_name_calls"], [])
        sidecar = self._sidecar()
        self.assertEqual(sidecar["state"], "running")
        self.assertEqual(sidecar["sandboxId"], "sb-existing")
        self.assertIn("could not inspect prior Sandbox", sidecar["error"])
        self.assertIn("modal control plane unavailable", stdout)

    def test_prior_running_sandbox_missing_from_modal_allows_a_fresh_sandbox(self):
        self._write_running_sidecar("sb-gone")
        self._wire_worker()

        rc, stdout, _stderr = self._run()

        self.assertEqual(rc, 0, stdout)
        self.assertEqual(len(self.fake.state["create_calls"]), 1)
        self.assertEqual(self.fake.state["from_id_calls"], ["sb-gone"])
        self.assertEqual(self.fake.state["terminate_calls"], ["sb-1"])
        sidecar = self._sidecar()
        self.assertEqual(sidecar["state"], "terminated")
        self.assertEqual(sidecar["sandboxId"], "sb-1")

    def test_local_artifact_without_valid_sha256_is_not_reused(self):
        input_sha = modal_hi3d.sha256_file(self.input_path)
        settings_sha = modal_hi3d.settings_sha256(self.settings)
        base_meta = {
            "input": input_sha,
            "settingsSha256": settings_sha,
            "id": self.job_id,
            "url": "modal://modefy-hi3d/jobs/job1",
        }
        probe_dir = self.tmpdir / "probe"
        probe_dir.mkdir()
        (probe_dir / "hi3d_refined.glb").write_bytes(b"corrupt-local-glb-bytes")
        for meta in (
            base_meta,
            {**base_meta, "glbSha256": "abc123"},
            {**base_meta, "glbSha256": "0" * 64},
            {**base_meta, "glbSha256": "f" * 64, "glbBytes": 1},
        ):
            (probe_dir / "hi3d_refined.glb.json").write_text(json.dumps(meta), encoding="utf-8")
            self.assertIsNone(modal_hi3d._local_artifact_match(probe_dir, input_sha, settings_sha))

        (self.job_dir / "hi3d_refined.glb").write_bytes(b"corrupt-local-glb-bytes")
        (self.job_dir / "hi3d_refined.glb.json").write_text(json.dumps(base_meta), encoding="utf-8")
        self._wire_worker()

        rc, stdout, _stderr = self._run()

        self.assertEqual(rc, 0, stdout)
        self.assertEqual(len(self.fake.state["create_calls"]), 1)
        self.assertEqual((self.job_dir / "hi3d_refined.glb").read_bytes(), b"glTF-refined")
        self.assertFalse(self._result_line(stdout)["reused"])

    def test_local_artifact_without_sha256_cannot_succeed_when_manifest_missing(self):
        input_sha = modal_hi3d.sha256_file(self.input_path)
        settings_sha = modal_hi3d.settings_sha256(self.settings)
        (self.job_dir / "hi3d_refined.glb").write_bytes(b"corrupt-local-glb-bytes")
        (self.job_dir / "hi3d_refined.glb.json").write_text(
            json.dumps(
                {
                    "input": input_sha,
                    "settingsSha256": settings_sha,
                    "id": self.job_id,
                    "url": "modal://modefy-hi3d/jobs/job1",
                }
            ),
            encoding="utf-8",
        )
        self.fake.state["initial_files"] = {}

        rc, stdout, _stderr = self._run()

        self.assertEqual(rc, 1)
        self.assertEqual(self.fake.state["create_calls"], [])
        self.assertNotIn("@@RESULT", stdout)

    def test_terminate_subcommand_exits_nonzero_when_terminate_raises(self):
        self._fake_existing_sandbox("sb-running")
        self._write_running_sidecar("sb-running")
        self.fake.state["terminate_error"] = RuntimeError("terminate api down")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = modal_hi3d.main(
                ["terminate", "--job-id", self.job_id, "--job-dir", str(self.job_dir)]
            )

        self.assertEqual(rc, 1)
        report = json.loads(out.getvalue())
        self.assertEqual(report["reason"], "error")
        self.assertFalse(report["terminated"])
        self.assertIn("terminate api down", report["error"])
        self.assertEqual(self._sidecar()["state"], "running")
        self.assertEqual(self._sidecar()["sandboxId"], "sb-running")
        self.assertFalse((self.job_dir / "modal-cancel").exists())

        self.fake.state["terminate_error"] = None
        out2 = io.StringIO()
        with contextlib.redirect_stdout(out2):
            rc2 = modal_hi3d.main(
                ["terminate", "--job-id", self.job_id, "--job-dir", str(self.job_dir)]
            )
        self.assertEqual(rc2, 0)
        self.assertTrue(json.loads(out2.getvalue())["terminated"])
        self.assertEqual(self._sidecar()["state"], "terminated")

    def test_terminate_deletes_remote_job_dir_and_reports_cleanup(self):
        self._seed_remote_job_files()
        self._fake_existing_sandbox("sb-running")
        self._write_running_sidecar("sb-running")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = modal_hi3d.main(
                ["terminate", "--job-id", self.job_id, "--job-dir", str(self.job_dir)]
            )

        self.assertEqual(rc, 0)
        report = json.loads(out.getvalue())
        self.assertTrue(report["terminated"])
        self.assertEqual(report["reason"], "terminated")
        self.assertEqual(report["cleanup"], {"ok": True, "path": f"hi3d-jobs/{self.job_id}"})
        self.assertEqual(self.fake.state["terminate_calls"], ["sb-running"])
        volume = self._volume()
        self.assertEqual([k for k in volume.files if k.startswith(f"hi3d-jobs/{self.job_id}/")], [])
        self.assertIn("hi3d-jobs/weights/hy3dgen/bake-manifest.json", volume.files)
        sidecar = self._sidecar()
        self.assertEqual(sidecar["state"], "terminated")
        self.assertEqual(sidecar["cleanup"], {"ok": True, "path": f"hi3d-jobs/{self.job_id}"})

    def test_terminate_not_found_sandbox_still_cleans_seeded_remote_folder(self):
        self._seed_remote_job_files()
        self._write_running_sidecar("sb-gone")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = modal_hi3d.main(
                ["terminate", "--job-id", self.job_id, "--job-dir", str(self.job_dir)]
            )

        self.assertEqual(rc, 0)
        report = json.loads(out.getvalue())
        self.assertTrue(report["terminated"])
        self.assertEqual(report["reason"], "terminated")
        self.assertEqual(report["sandboxId"], "sb-gone")
        self.assertEqual(report["cleanup"], {"ok": True, "path": f"hi3d-jobs/{self.job_id}"})
        self.assertEqual(self.fake.state["from_id_calls"], ["sb-gone"])
        self.assertEqual(self.fake.state["terminate_calls"], [])
        volume = self._volume()
        self.assertEqual([k for k in volume.files if k.startswith(f"hi3d-jobs/{self.job_id}/")], [])
        sidecar = self._sidecar()
        self.assertEqual(sidecar["state"], "terminated")
        self.assertEqual(sidecar["cleanup"], {"ok": True, "path": f"hi3d-jobs/{self.job_id}"})

    def test_terminate_already_terminated_sidecar_still_cleans_remote_folder(self):
        self._seed_remote_job_files()
        modal_hi3d.write_sidecar(
            self.job_dir,
            job_id=self.job_id,
            state="terminated",
            sandbox_id="sb-old",
            sandbox_name="modefy-hi3d-job1",
            timeout=300,
            exit_code=0,
            started_at=1.0,
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = modal_hi3d.main(
                ["terminate", "--job-id", self.job_id, "--job-dir", str(self.job_dir)]
            )

        self.assertEqual(rc, 0)
        report = json.loads(out.getvalue())
        self.assertEqual(report["reason"], "already-terminated")
        self.assertFalse(report["terminated"])
        self.assertTrue(report["cleanup"]["ok"])
        self.assertEqual(self.fake.state["from_id_calls"], [])
        self.assertEqual(self.fake.state["terminate_calls"], [])
        volume = self._volume()
        self.assertEqual([k for k in volume.files if k.startswith(f"hi3d-jobs/{self.job_id}/")], [])
        sidecar = self._sidecar()
        self.assertEqual(sidecar["state"], "terminated")
        self.assertTrue(sidecar["cleanup"]["ok"])

    def test_terminate_no_sidecar_writes_cancel_marker_and_removes_remote_folder(self):
        self._seed_remote_job_files()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = modal_hi3d.main(
                ["terminate", "--job-id", self.job_id, "--job-dir", str(self.job_dir)]
            )

        self.assertEqual(rc, 0)
        report = json.loads(out.getvalue())
        self.assertEqual(report["reason"], "no-sidecar")
        self.assertTrue((self.job_dir / "modal-cancel").is_file())
        self.assertFalse((self.job_dir / "modal-sandbox.json").exists())
        self.assertTrue(report["cleanup"]["ok"])
        volume = self._volume()
        self.assertEqual([k for k in volume.files if k.startswith(f"hi3d-jobs/{self.job_id}/")], [])

    def test_terminate_failure_reports_cleanup_not_done_and_keeps_remote_data(self):
        self._seed_remote_job_files()
        self._fake_existing_sandbox("sb-running")
        self._write_running_sidecar("sb-running")
        self.fake.state["terminate_error"] = RuntimeError("terminate api down")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = modal_hi3d.main(
                ["terminate", "--job-id", self.job_id, "--job-dir", str(self.job_dir)]
            )

        self.assertEqual(rc, 1)
        report = json.loads(out.getvalue())
        self.assertEqual(report["reason"], "error")
        self.assertFalse(report["terminated"])
        self.assertFalse(report["cleanup"]["ok"])
        self.assertTrue(report["cleanup"]["skipped"])
        self.assertIn("terminate api down", report["error"])
        self.assertEqual(self.fake.state["volume_calls"], [])
        self.assertEqual(self._sidecar()["state"], "running")

    def test_terminate_cleanup_failure_is_reported_and_retried(self):
        self._seed_remote_job_files()
        self._fake_existing_sandbox("sb-running")
        self._write_running_sidecar("sb-running")
        out = io.StringIO()
        with mock.patch.object(modal_hi3d, "remove_remote_job_dir", side_effect=OSError("volume read-only")):
            with contextlib.redirect_stdout(out):
                rc = modal_hi3d.main(
                    ["terminate", "--job-id", self.job_id, "--job-dir", str(self.job_dir)]
                )

        self.assertEqual(rc, 1)
        report = json.loads(out.getvalue())
        self.assertTrue(report["terminated"])
        self.assertEqual(report["reason"], "terminated")
        self.assertFalse(report["cleanup"]["ok"])
        self.assertIn("volume read-only", report["cleanup"]["error"])
        volume = self._volume()
        self.assertIn(f"hi3d-jobs/{self.job_id}/input.png", volume.files)
        sidecar = self._sidecar()
        self.assertEqual(sidecar["state"], "terminated")
        self.assertFalse(sidecar["cleanup"]["ok"])

        out2 = io.StringIO()
        with contextlib.redirect_stdout(out2):
            rc2 = modal_hi3d.main(
                ["terminate", "--job-id", self.job_id, "--job-dir", str(self.job_dir)]
            )
        self.assertEqual(rc2, 0)
        report2 = json.loads(out2.getvalue())
        self.assertEqual(report2["reason"], "already-terminated")
        self.assertTrue(report2["cleanup"]["ok"])
        volume2 = self._volume()
        self.assertEqual([k for k in volume2.files if k.startswith(f"hi3d-jobs/{self.job_id}/")], [])
        self.assertTrue(self._sidecar()["cleanup"]["ok"])

    def test_broken_pipe_during_progress_still_cleans_remote_folder(self):
        self._wire_worker(ok=False, exit_code=1)
        pipe = _FailingStreamAfter(4)

        rc, _stdout, _stderr = self._run(stdout=pipe, stderr=pipe)

        self.assertEqual(rc, 1)
        failure_log = self.job_dir / "hi3d_modal_failure.log"
        self.assertTrue(failure_log.is_file())
        self.assertIn("worker exploded", failure_log.read_text(encoding="utf-8"))
        self.assertEqual(self.fake.state["terminate_calls"], ["sb-1"])
        sidecar = self._sidecar()
        self.assertEqual(sidecar["state"], "terminated")
        self.assertTrue(sidecar["cleanup"]["ok"])
        volume = self._volume()
        self.assertEqual([k for k in volume.files if k.startswith(f"hi3d-jobs/{self.job_id}/")], [])

    def test_progress_oserror_also_still_cleans_remote_folder(self):
        self._wire_worker(ok=False, exit_code=1)
        pipe = _FailingStreamAfter(4, OSError)

        rc, _stdout, _stderr = self._run(stdout=pipe, stderr=pipe)

        self.assertEqual(rc, 1)
        failure_log = self.job_dir / "hi3d_modal_failure.log"
        self.assertTrue(failure_log.is_file())
        self.assertIn("worker exploded", failure_log.read_text(encoding="utf-8"))
        self.assertEqual(self.fake.state["terminate_calls"], ["sb-1"])
        sidecar = self._sidecar()
        self.assertEqual(sidecar["state"], "terminated")
        self.assertTrue(sidecar["cleanup"]["ok"])
        volume = self._volume()
        self.assertEqual([k for k in volume.files if k.startswith(f"hi3d-jobs/{self.job_id}/")], [])

    def test_already_exists_error_adopts_the_named_running_sandbox(self):
        existing = self._fake_existing_sandbox("sb-named")
        existing.poll_script = [None, 0]

        def poll_hook(sb, n):
            if n == 2:
                self._seed_remote_result()

        existing.poll_hook = poll_hook
        self.fake.state["create_error"] = AlreadyExistsError("sandbox name already exists")

        rc, stdout, _stderr = self._run()

        self.assertEqual(rc, 0, stdout)
        self.assertEqual(len(self.fake.state["create_calls"]), 1)
        self.assertEqual(
            self.fake.state["from_name_calls"],
            [("modefy-hi3d", modal_hi3d.sandbox_name_for(self.job_id))],
        )
        self.assertEqual(self.fake.state["terminate_calls"], ["sb-named"])
        self.assertEqual((self.job_dir / "hi3d_refined.glb").read_bytes(), b"glTF-refined")

    def test_long_job_id_gets_collision_free_sandbox_name(self):
        self.job_id = "m" * 80
        self._wire_worker()

        rc, stdout, _stderr = self._run()

        self.assertEqual(rc, 0, stdout)
        name = self.fake.state["create_calls"][0]["kwargs"]["name"]
        self.assertEqual(name, modal_hi3d.sandbox_name_for(self.job_id))
        self.assertLessEqual(len(name), 63)
        other = modal_hi3d.sandbox_name_for("m" * 79 + "n")
        self.assertNotEqual(name, other)
        self.assertLessEqual(len(other), 63)

    def test_adopted_sandbox_worker_failure_cleans_remote_folder(self):
        existing = self._fake_existing_sandbox("sb-existing")
        self._write_running_sidecar("sb-existing")
        self.fake.state["initial_files"].update(
            {
                "hi3d-jobs/job1/input.png": b"old-input",
                "hi3d-jobs/job1/job.log": b"worker died\n",
            }
        )
        existing.poll_script = [None, 1]

        rc, stdout, _stderr = self._run()

        self.assertEqual(rc, 1)
        self.assertEqual(self.fake.state["create_calls"], [])
        self.assertEqual(self.fake.state["from_id_calls"], ["sb-existing"])
        self.assertEqual(self.fake.state["terminate_calls"], ["sb-existing"])
        self.assertTrue(existing.terminated)
        failure_log = self.job_dir / "hi3d_modal_failure.log"
        self.assertTrue(failure_log.is_file())
        text = failure_log.read_text(encoding="utf-8")
        self.assertIn("worker died", text)
        self.assertIn("without writing result.json", text)
        sidecar = self._sidecar()
        self.assertEqual(sidecar["state"], "terminated")
        self.assertEqual(sidecar["sandboxId"], "sb-existing")
        volume = self._volume()
        self.assertEqual([k for k in volume.files if k.startswith("hi3d-jobs/job1/")], [])
        self.assertIn("hi3d-jobs/weights/hy3dgen/bake-manifest.json", volume.files)
        self.assertIn("without writing result.json", stdout)

    def test_cancel_marker_before_start_terminates_prior_running_sandbox(self):
        existing = self._fake_existing_sandbox("sb-existing")
        self._write_running_sidecar("sb-existing")
        (self.job_dir / "modal-cancel").write_text("cancel\n", encoding="utf-8")

        rc, stdout, _stderr = self._run()

        self.assertEqual(rc, 1)
        self.assertEqual(self.fake.state["create_calls"], [])
        self.assertEqual(self.fake.state["from_id_calls"], ["sb-existing"])
        self.assertEqual(self.fake.state["terminate_calls"], ["sb-existing"])
        self.assertTrue(existing.terminated)
        self.assertFalse((self.job_dir / "modal-cancel").exists())
        sidecar = self._sidecar()
        self.assertEqual(sidecar["state"], "terminated")
        self.assertEqual(sidecar["sandboxId"], "sb-existing")
        self.assertIn("cancelled", sidecar["error"].lower())
        self.assertIn("cancelled", stdout.lower())

    def test_cancel_marker_before_start_keeps_marker_when_prior_terminate_fails(self):
        existing = self._fake_existing_sandbox("sb-existing")
        self._write_running_sidecar("sb-existing")
        (self.job_dir / "modal-cancel").write_text("cancel\n", encoding="utf-8")
        self.fake.state["terminate_error"] = RuntimeError("terminate api down")

        rc, stdout, _stderr = self._run()

        self.assertEqual(rc, 1)
        self.assertEqual(self.fake.state["create_calls"], [])
        self.assertEqual(self.fake.state["terminate_calls"], ["sb-existing"])
        self.assertFalse(existing.terminated)
        self.assertTrue((self.job_dir / "modal-cancel").exists())
        sidecar = self._sidecar()
        self.assertEqual(sidecar["state"], "running")
        self.assertEqual(sidecar["sandboxId"], "sb-existing")
        self.assertIn("cancel requested", sidecar["error"].lower())
        self.assertIn("could not be terminated", sidecar["error"])
        self.assertIn("terminate api down", stdout)

    def test_cancel_marker_before_start_keeps_marker_when_prior_cannot_be_inspected(self):
        self._fake_existing_sandbox("sb-existing")
        self._write_running_sidecar("sb-existing")
        (self.job_dir / "modal-cancel").write_text("cancel\n", encoding="utf-8")
        self.fake.state["from_id_error"] = RuntimeError("modal control plane unavailable")

        rc, stdout, _stderr = self._run()

        self.assertEqual(rc, 1)
        self.assertEqual(self.fake.state["create_calls"], [])
        self.assertEqual(self.fake.state["terminate_calls"], [])
        self.assertTrue((self.job_dir / "modal-cancel").exists())
        sidecar = self._sidecar()
        self.assertEqual(sidecar["state"], "running")
        self.assertEqual(sidecar["sandboxId"], "sb-existing")
        self.assertIn("could not be inspected", sidecar["error"])
        self.assertIn("modal control plane unavailable", stdout)

    def test_inspect_reports_sidecar_sandbox_and_remote_folder(self):
        self._wire_worker()
        rc, _stdout, _stderr = self._run()
        self.assertEqual(rc, 0)

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = modal_hi3d.main(
                ["inspect", "--job-id", self.job_id, "--job-dir", str(self.job_dir)]
            )
        self.assertEqual(rc, 0)
        report = json.loads(out.getvalue())
        self.assertEqual(report["jobId"], self.job_id)
        self.assertEqual(report["sidecar"]["state"], "terminated")
        self.assertEqual(report["sandbox"]["id"], "sb-1")
        self.assertEqual(report["sandbox"]["state"], "terminated")
        self.assertEqual(report["sandbox"]["exitCode"], 0)
        self.assertFalse(report["remote"]["exists"])
        self.assertEqual(report["remote"]["files"], [])

    def _fake_existing_sandbox(self, sandbox_id):
        sandbox = FakeSandbox(sandbox_id)
        sandbox.name = "modefy-hi3d-job1"
        self.fake.state["sandboxes"].append(sandbox)
        state = self.fake.state

        def wrapped_terminate(wait=False):
            state["terminate_calls"].append(sandbox_id)
            if state["terminate_error"] is not None:
                raise state["terminate_error"]
            sandbox.terminated = True
            if sandbox.exit_code is None:
                sandbox.exit_code = 0
            return sandbox.exit_code if wait else None

        sandbox.terminate = wrapped_terminate
        return sandbox


if __name__ == "__main__":
    unittest.main()
