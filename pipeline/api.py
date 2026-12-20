#!/usr/bin/env python3
"""
Modefy API client for pipeline subprocesses.

Provides HTTP methods for pipeline to report progress, checkpoints, and artifacts
to the Modefy server. Reads server URL and job ID from environment variables.
"""

import json
import os
import sys
import time
from typing import Any, Dict, List, Optional, Union
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class ModefyAPIError(Exception):
    """Raised when Modefy API returns an error response."""

    def __init__(self, status: int, message: str, body: Optional[str] = None):
        self.status = status
        self.message = message
        self.body = body
        super().__init__(f"Modefy API error {status}: {message}")


class ModefyAPI:
    """
    HTTP client for Modefy server API.

    Reads configuration from environment variables:
    - MODEFY_API_URL: Base URL of Modefy server (e.g., http://127.0.0.1:7690/Modefy)
    - MODEFY_JOB_ID: Current job ID
    - MODEFY_API_TOKEN: Optional auth token for future use
    """

    def __init__(
        self,
        base_url: Optional[str] = None,
        job_id: Optional[str] = None,
        timeout: float = 30.0,
        max_retries: int = 1,
    ):
        """
        Initialize ModefyAPI client.

        Args:
            base_url: Server base URL (e.g., "http://127.0.0.1:7690/Modefy").
                      If None, reads from MODEFY_API_URL env var.
            job_id: Job ID. If None, reads from MODEFY_JOB_ID env var.
            timeout: Request timeout in seconds.
            max_retries: Number of retries on 5xx errors (default 1).
        """
        self.base_url = (base_url or os.getenv("MODEFY_API_URL") or "").rstrip("/")
        self.job_id = job_id or os.getenv("MODEFY_JOB_ID") or ""
        self.timeout = timeout
        self.max_retries = max_retries

        if not self.base_url:
            raise ValueError("MODEFY_API_URL not set and no base_url provided")
        if not self.job_id:
            raise ValueError("MODEFY_JOB_ID not set and no job_id provided")

        self._token = os.getenv("MODEFY_API_TOKEN")

    def _request(
        self,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]] = None,
        retry_count: int = 0,
    ) -> Any:
        """
        Make HTTP request to Modefy API.

        Args:
            method: HTTP method (GET, POST, etc.)
            path: API path (e.g., "/jobs/abc123/progress")
            body: JSON-serializable request body (for POST/PUT)
            retry_count: Internal retry counter

        Returns:
            Parsed JSON response

        Raises:
            ModefyAPIError: On HTTP error or network failure
        """
        url = f"{self.base_url}{path}"
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"

        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")

        req = Request(url, data=data, headers=headers, method=method)

        try:
            with urlopen(req, timeout=self.timeout) as resp:
                response_body = resp.read().decode("utf-8")
                if resp.status >= 400:
                    raise ModefyAPIError(resp.status, f"HTTP {resp.status}", response_body)
                if response_body:
                    return json.loads(response_body)
                return None
        except HTTPError as e:
            body_text = e.read().decode("utf-8") if e.fp else ""
            if 500 <= e.code < 600 and retry_count < self.max_retries:
                time.sleep(0.5 * (retry_count + 1))
                return self._request(method, path, body, retry_count + 1)
            raise ModefyAPIError(e.code, f"HTTP {e.code}", body_text)
        except URLError as e:
            if retry_count < self.max_retries:
                time.sleep(0.5 * (retry_count + 1))
                return self._request(method, path, body, retry_count + 1)
            raise ModefyAPIError(0, f"Network error: {e}")

    # ==================== Job Progress ====================

    def progress(
        self,
        progress: Optional[int] = None,
        stage: Optional[str] = None,
        phase: Optional[str] = None,
        message: Optional[str] = None,
        error: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Report job progress to server.

        Args:
            progress: Progress percentage (0-100)
            stage: Current stage name (e.g., "render", "views")
            phase: Current phase (e.g., "render", "views", "review")
            message: Human-readable status message
            error: Error message if job failed

        Returns:
            Server response (typically {"ok": true})
        """
        body: Dict[str, Any] = {}
        if progress is not None:
            body["progress"] = max(0, min(100, int(progress)))
        if stage:
            body["stage"] = stage[:80]
        if phase:
            body["phase"] = phase[:40]
        if message:
            body["message"] = message[:500]
        if error:
            body["error"] = error[:500]

        if not body:
            return {"ok": True}

        return self._request("POST", f"/api/jobs/{self.job_id}/progress", body)

    # ==================== Checkpoints ====================

    def checkpoint_get(
        self, stage: str, keys: Union[str, List[str]]
    ) -> Optional[Dict[str, Any]]:
        """
        Retrieve a checkpoint from server.

        Args:
            stage: Checkpoint stage (e.g., "hunyuan-kaggle", "hi3d-refine", "views")
            keys: Single key string or list of candidate keys to try

        Returns:
            Checkpoint dict with keys: key, file_path, digest, meta, created_at, updated_at
            or None if not found
        """
        key_list = [keys] if isinstance(keys, str) else list(keys)
        for key in key_list:
            try:
                return self._request("GET", f"/api/jobs/{self.job_id}/checkpoints/{stage}?key={key}")
            except ModefyAPIError as e:
                if e.status == 404:
                    continue
                raise
        return None

    def checkpoint_put(
        self,
        stage: str,
        key: str,
        file_path: str,
        meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Store a checkpoint on server.

        Args:
            stage: Checkpoint stage (e.g., "hunyuan-kaggle", "hi3d-refine", "views")
            key: Checkpoint fingerprint key
            file_path: Path to checkpoint file (relative to job dir or absolute)
            meta: Optional metadata (URL, prepare report, etc.)

        Returns:
            Server response (typically {"ok": true})
        """
        body = {
            "key": key,
            "file_path": file_path,
            "digest": self._file_digest(key),  # Note: server expects digest of file_path
        }
        if meta:
            body["meta"] = meta

        return self._request("POST", f"/api/jobs/{self.job_id}/checkpoints/{stage}", body)

    def artifact_register(
        self,
        filename: str,
        rel_path: str,
        size_bytes: int,
        mime: str,
        stage: str,
    ) -> Dict[str, Any]:
        body = {
            "filename": filename,
            "rel_path": rel_path,
            "size_bytes": size_bytes,
            "mime": mime,
            "stage": stage,
        }
        return self._request("POST", f"/api/jobs/{self.job_id}/artifacts", body)

    def artifacts_list(self) -> List[Dict[str, Any]]:
        result = self._request("GET", f"/api/jobs/{self.job_id}/artifacts")
        return result.get("artifacts", []) if isinstance(result, dict) else []

    def job_metadata(self) -> Dict[str, Any]:
        return self._request("GET", f"/api/jobs/{self.job_id}")

    @staticmethod
    def _file_digest(path: str) -> str:
        import hashlib

        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()


_default_api: Optional[ModefyAPI] = None


def get_api() -> ModefyAPI:
    global _default_api
    if _default_api is None:
        _default_api = ModefyAPI()
    return _default_api


def progress(
    progress: Optional[int] = None,
    stage: Optional[str] = None,
    phase: Optional[str] = None,
    message: Optional[str] = None,
    error: Optional[str] = None,
) -> Dict[str, Any]:
    return get_api().progress(progress, stage, phase, message, error)


def checkpoint_get(stage: str, keys: Union[str, List[str]]) -> Optional[Dict[str, Any]]:
    return get_api().checkpoint_get(stage, keys)


def checkpoint_put(
    stage: str, key: str, file_path: str, meta: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    return get_api().checkpoint_put(stage, key, file_path, meta)


def artifact_register(
    filename: str, rel_path: str, size_bytes: int, mime: str, stage: str
) -> Dict[str, Any]:
    return get_api().artifact_register(filename, rel_path, size_bytes, mime, stage)


def job_metadata() -> Dict[str, Any]:
    return get_api().job_metadata()