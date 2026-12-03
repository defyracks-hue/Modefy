"""ComfyUI HTTP client for the portrait post-stage: submit, wait, download."""

from __future__ import annotations

import json
import os
import time
import urllib.parse
from dataclasses import dataclass

import requests

DEFAULT_BASE_URL = os.environ.get("COMFY_URL", "http://127.0.0.1:8188")
COMFY_URL_FILE = os.environ.get("MODEFY_COMFY_URL_FILE", "/var/lib/modefy/comfy-url")


def resolve_base_url() -> str:
    url = os.environ.get("COMFY_URL", "").strip()
    if url:
        return url
    try:
        with open(COMFY_URL_FILE) as handle:
            return handle.read().strip() or DEFAULT_BASE_URL
    except OSError:
        return DEFAULT_BASE_URL


class ComfyError(RuntimeError):
    pass


@dataclass
class ComfyFile:
    filename: str
    subfolder: str
    type: str
    data: bytes


class ComfyClient:
    def __init__(self, base_url: str = "", timeout: float = 120.0) -> None:
        self.base_url = (base_url or resolve_base_url()).rstrip("/")
        self.timeout = timeout

    def _url(self, path: str) -> str:
        return f"{self.base_url}/{path.lstrip('/')}"

    def upload_image(self, path: str) -> dict:
        with open(path, "rb") as handle:
            response = requests.post(
                self._url("/upload/image"),
                files={"image": (os.path.basename(path), handle, "image/png")},
                data={"overwrite": "true"},
                timeout=self.timeout,
            )
        if response.status_code >= 400:
            raise ComfyError(f"upload {response.status_code}: {response.text[:300]}")
        return response.json()

    def submit(self, workflow: dict, client_id: str = "modefy") -> str:
        response = requests.post(
            self._url("/prompt"),
            json={"prompt": workflow, "client_id": client_id},
            timeout=self.timeout,
        )
        if response.status_code >= 400:
            raise ComfyError(f"prompt {response.status_code}: {response.text[:300]}")
        payload = response.json()
        prompt_id = payload.get("prompt_id")
        if not prompt_id:
            raise ComfyError(f"prompt returned no id: {payload}")
        return prompt_id

    def history(self, prompt_id: str) -> dict:
        response = requests.get(self._url(f"/history/{prompt_id}"), timeout=self.timeout)
        if response.status_code >= 400:
            raise ComfyError(f"history {response.status_code}: {response.text[:300]}")
        return response.json()

    def wait(self, prompt_id: str, timeout: float = 1800.0, interval: float = 2.0) -> dict:
        deadline = time.time() + timeout
        while time.time() < deadline:
            history = self.history(prompt_id)
            entry = history.get(prompt_id)
            if entry:
                status = entry.get("status", {})
                if status.get("completed"):
                    return entry
                if status.get("status_str") in {"error", "failed"} or status.get("messages"):
                    messages = status.get("messages", [])
                    if any(str(m[0]).lower().startswith("execution_error") for m in messages if isinstance(m, list)):
                        raise ComfyError(f"workflow failed: {json.dumps(messages)[:400]}")
            time.sleep(interval)
        raise ComfyError(f"workflow {prompt_id} timed out after {timeout:.0f}s")

    def view(self, filename: str, subfolder: str = "", type: str = "output") -> bytes:
        query = urllib.parse.urlencode({"filename": filename, "subfolder": subfolder, "type": type})
        response = requests.get(self._url(f"/view?{query}"), timeout=self.timeout)
        if response.status_code >= 400:
            raise ComfyError(f"view {response.status_code}: {response.text[:300]}")
        return response.content

    def run(self, workflow: dict, out_dir: str, timeout: float = 1800.0) -> list[str]:
        prompt_id = self.submit(workflow)
        entry = self.wait(prompt_id, timeout)
        os.makedirs(out_dir, exist_ok=True)
        written = []
        for node_output in entry.get("outputs", {}).values():
            items = node_output if isinstance(node_output, list) else (
                node_output.get("images", []) + node_output.get("gltf", []) + node_output.get("files", [])
            )
            for item in items:
                filename = item.get("filename")
                if not filename:
                    continue
                data = self.view(filename, item.get("subfolder", ""), item.get("type", "output"))
                target = os.path.join(out_dir, os.path.basename(filename))
                with open(target, "wb") as handle:
                    handle.write(data)
                written.append(target)
        if not written:
            raise ComfyError(f"workflow {prompt_id} produced no downloadable file")
        return written