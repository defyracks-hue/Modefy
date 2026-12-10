"""Multi-instance GPU pool: scheduling, rental limits and Vast reconciliation.

One daemon owns this object. It decides which job runs on which GPU, starts a
stopped instance when none is free, rents only under the instance and hourly
cost limits, and is the only process that calls the Vast API for the pool.
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
import uuid
from dataclasses import dataclass, fields
from typing import Any, Callable

import vast_hi3d as vast
from gpu_manager import GpuManager, list_actions, manager as default_manager, record_action

BILLING_STATUSES = {"provisioning", "starting", "running", "stopping"}
LIVE_STATUSES = {"provisioning", "starting", "running", "stopping", "stopped", "error"}


@dataclass
class GpuSettings:
    idle_stop_seconds: float = 300.0
    stopped_keep_seconds: float = 86400.0
    max_instances: int = 2
    max_per_card: int = 1
    max_parallel_jobs: int = 1
    max_hourly_dph: float = 1.0
    sweep_seconds: float = 60.0
    acquire_timeout_seconds: float = 1800.0
    start_timeout_seconds: float = 1800.0
    heartbeat_ttl_seconds: float = 180.0

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "GpuSettings":
        out = cls()
        for item in fields(out):
            if item.name in data:
                value = data[item.name]
                setattr(out, item.name, type(getattr(out, item.name))(value))
        return out

    def as_dict(self) -> dict[str, Any]:
        return {item.name: getattr(self, item.name) for item in fields(self)}

    def merged(self, patch: dict[str, Any]) -> "GpuSettings":
        out = self.as_dict()
        for key, value in (patch or {}).items():
            if key in out and value is not None:
                out[key] = value
        return GpuSettings.from_dict(out)

    def validate(self) -> None:
        if self.idle_stop_seconds < 30:
            raise ValueError("idle_stop_seconds must be at least 30")
        if self.stopped_keep_seconds < 0:
            raise ValueError("stopped_keep_seconds cannot be negative")
        if not 1 <= self.max_instances <= 8:
            raise ValueError("max_instances must be between 1 and 8")
        if not 1 <= self.max_per_card <= 4:
            raise ValueError("max_per_card must be between 1 and 4")
        if not 1 <= self.max_parallel_jobs <= 8:
            raise ValueError("max_parallel_jobs must be between 1 and 8")
        if self.max_parallel_jobs > self.max_instances:
            raise ValueError("max_parallel_jobs cannot exceed max_instances")
        if self.max_hourly_dph < 0:
            raise ValueError("max_hourly_dph cannot be negative (0 means no limit)")
        if not 10 <= self.sweep_seconds <= 3600:
            raise ValueError("sweep_seconds must be between 10 and 3600")
        if not 60 <= self.acquire_timeout_seconds <= 7200:
            raise ValueError("acquire_timeout_seconds must be between 60 and 7200")
        if not 60 <= self.start_timeout_seconds <= 3600:
            raise ValueError("start_timeout_seconds must be between 60 and 3600")
        if not 30 <= self.heartbeat_ttl_seconds <= 3600:
            raise ValueError("heartbeat_ttl_seconds must be between 30 and 3600")


@dataclass
class GpuInstance:
    instance_id: str
    gpu: str
    status: str
    public_url: str | None = None
    api_token: str | None = None
    offer_id: str | None = None
    dph: float = 0.0
    image: str | None = None
    created_at: float = 0.0
    last_seen: float | None = None
    last_used_at: float | None = None
    stopped_at: float | None = None
    last_error: str | None = None

    @classmethod
    def from_row(cls, row: Any) -> "GpuInstance":
        known = {item.name for item in fields(cls)}
        return cls(**{key: row[key] for key in row.keys() if key in known})

    def as_dict(self, include_token: bool = False) -> dict[str, Any]:
        out = {item.name: getattr(self, item.name) for item in fields(self)}
        if not include_token:
            out["api_token"] = "••••" if out["api_token"] else None
        return out


@dataclass
class GpuAssignment:
    job_id: str
    instance_id: str | None
    gpu: str
    status: str
    requested_at: float
    assigned_at: float | None = None
    released_at: float | None = None
    heartbeat: float | None = None
    pid: int = 0
    boot: str = ""

    @classmethod
    def from_row(cls, row: Any) -> "GpuAssignment":
        known = {item.name for item in fields(cls)}
        return cls(**{key: row[key] for key in row.keys() if key in known})

    def as_dict(self) -> dict[str, Any]:
        return {item.name: getattr(self, item.name) for item in fields(self)}


class GpuPool:
    def __init__(
        self,
        manager: GpuManager | None = None,
        client_factory: Callable[[], Any] | None = None,
        emit: Callable[..., None] | None = None,
    ):
        self.manager = manager or default_manager()
        self._client_factory = client_factory or vast._vast_client
        self._emit = emit or (lambda *args, **kwargs: None)
        self._cv = threading.Condition(threading.RLock())
        self._workers: dict[str, threading.Thread] = {}
        self._stop = threading.Event()

    def _client(self) -> Any:
        return self._client_factory()

    def _log(self, level: str, message: str, detail: str | None = None) -> None:
        try:
            self._emit(level, message, detail)
        except Exception:
            pass

    def settings(self) -> GpuSettings:
        with self.manager.connection() as conn:
            rows = {row["key"]: json.loads(row["value"]) for row in conn.execute("SELECT key, value FROM gpu_settings")}
        return GpuSettings.from_dict(rows)

    def update_settings(self, patch: dict[str, Any]) -> GpuSettings:
        unknown = set(patch or {}) - {item.name for item in fields(GpuSettings)}
        if unknown:
            raise ValueError(f"unknown GPU settings: {', '.join(sorted(unknown))}")
        merged = self.settings().merged(patch)
        merged.validate()
        with self.manager.connection(write=True) as conn:
            for key, value in merged.as_dict().items():
                if key in (patch or {}):
                    conn.execute(
                        "INSERT OR REPLACE INTO gpu_settings(key, value) VALUES(?, ?)",
                        (key, json.dumps(value)),
                    )
        return merged

    def instances(self) -> list[GpuInstance]:
        with self.manager.connection() as conn:
            return [GpuInstance.from_row(row) for row in conn.execute("SELECT * FROM gpu_instances ORDER BY created_at")]

    def instance(self, instance_id: str | None) -> GpuInstance | None:
        if not instance_id:
            return None
        with self.manager.connection() as conn:
            row = conn.execute("SELECT * FROM gpu_instances WHERE instance_id=?", (str(instance_id),)).fetchone()
        return GpuInstance.from_row(row) if row else None

    def assignment(self, job_id: str) -> GpuAssignment | None:
        with self.manager.connection() as conn:
            row = conn.execute("SELECT * FROM gpu_assignments WHERE job_id=?", (str(job_id),)).fetchone()
        return GpuAssignment.from_row(row) if row else None

    def assignments(self, status: str | None = None) -> list[GpuAssignment]:
        sql = "SELECT * FROM gpu_assignments"
        params: tuple[Any, ...] = ()
        if status:
            sql += " WHERE status=?"
            params = (status,)
        sql += " ORDER BY requested_at"
        with self.manager.connection() as conn:
            return [GpuAssignment.from_row(row) for row in conn.execute(sql, params)]

    def queue(self) -> list[dict[str, Any]]:
        """Waiting assignments, oldest first: job id, card and request time."""
        return [
            {"job_id": a.job_id, "gpu": a.gpu, "requested_at": a.requested_at}
            for a in self.assignments("waiting")
        ]

    def actions(self, limit: int = 50) -> list[dict[str, Any]]:
        """Recent GPU actions, newest first; empty when the state DB is missing."""
        return list_actions(limit)

    def _active_instance_ids(self, conn: Any) -> set[str]:
        rows = conn.execute("SELECT instance_id FROM gpu_assignments WHERE status='active' AND instance_id IS NOT NULL")
        return {str(row["instance_id"]) for row in rows}

    def spend(self, instances: list[GpuInstance] | None = None) -> float:
        items = instances if instances is not None else self.instances()
        return round(sum(float(item.dph or 0) for item in items if item.status in BILLING_STATUSES), 3)

    def _can_start(self, inst: GpuInstance, settings: GpuSettings, instances: list[GpuInstance]) -> bool:
        if settings.max_hourly_dph <= 0:
            return True
        spend = sum(float(i.dph or 0) for i in instances if i.status in BILLING_STATUSES and i.instance_id != inst.instance_id)
        return spend + float(inst.dph or 0) <= settings.max_hourly_dph + 1e-9

    def _can_rent(self, gpu: str, settings: GpuSettings, instances: list[GpuInstance]) -> bool:
        live = [i for i in instances if i.status != "destroyed"]
        if len(live) >= settings.max_instances:
            return False
        if len([i for i in live if i.gpu == gpu]) >= settings.max_per_card:
            return False
        if settings.max_hourly_dph <= 0:
            return True
        estimate = float(vast.GPU_PROFILES[gpu]["dph"])
        spend = sum(float(i.dph or 0) for i in instances if i.status in BILLING_STATUSES)
        return spend + estimate <= settings.max_hourly_dph + 1e-9

    def _payload(self, assignment: GpuAssignment, inst: GpuInstance) -> dict[str, Any]:
        return {
            "jobId": assignment.job_id,
            "instanceId": inst.instance_id,
            "gpu": inst.gpu,
            "url": inst.public_url,
            "apiToken": inst.api_token,
            "dph": inst.dph,
        }

    def acquire(
        self,
        job_id: str,
        gpu: str = "gb10",
        pid: int = 0,
        boot: str = "",
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        gpu = "5090d" if str(gpu).lower() in {"5090d", "5090", "rtx5090", "rtx 5090", "sm120"} else "gb10"
        settings = self.settings()
        timeout = float(timeout_s or settings.acquire_timeout_seconds)
        deadline = time.time() + timeout
        with self._cv:
            current = self.assignment(job_id)
            if current and current.status == "active" and current.instance_id:
                inst = self.instance(current.instance_id)
                if inst and inst.public_url:
                    return self._payload(current, inst)
            if not current or current.status in {"released", "lost", "cancelled"}:
                self._enqueue_locked(job_id, gpu, pid, boot)
            self._tick_locked()
            while True:
                current = self.assignment(job_id)
                if current and current.status == "active" and current.instance_id:
                    inst = self.instance(current.instance_id)
                    if inst and inst.public_url:
                        return self._payload(current, inst)
                if current and current.status == "cancelled":
                    raise RuntimeError(f"GPU request for job {job_id} was cancelled")
                remaining = deadline - time.time()
                if remaining <= 0:
                    raise TimeoutError(f"No GPU became available for job {job_id} in {int(timeout)}s")
                self._cv.wait(min(remaining, 15))
                self._tick_locked()

    def _enqueue_locked(self, job_id: str, gpu: str, pid: int, boot: str) -> None:
        now = time.time()
        with self.manager.connection(write=True) as conn:
            conn.execute("DELETE FROM gpu_assignments WHERE job_id=?", (job_id,))
            conn.execute(
                "INSERT INTO gpu_assignments(job_id, instance_id, gpu, status, requested_at, heartbeat, pid, boot) "
                "VALUES(?, NULL, ?, 'waiting', ?, ?, ?, ?)",
                (job_id, gpu, now, now, int(pid or 0), str(boot or "")),
            )

    def release(self, job_id: str) -> None:
        now = time.time()
        with self._cv:
            current = self.assignment(job_id)
            if current is None:
                return
            with self.manager.connection(write=True) as conn:
                if current.status == "active":
                    conn.execute(
                        "UPDATE gpu_assignments SET status='released', released_at=? WHERE job_id=?",
                        (now, job_id),
                    )
                    if current.instance_id:
                        conn.execute(
                            "UPDATE gpu_instances SET last_used_at=? WHERE instance_id=?",
                            (now, current.instance_id),
                        )
                elif current.status == "waiting":
                    conn.execute("UPDATE gpu_assignments SET status='cancelled', released_at=? WHERE job_id=?", (now, job_id))
            self._tick_locked()
            self._cv.notify_all()

    def heartbeat(self, job_id: str) -> None:
        with self._cv:
            with self.manager.connection(write=True) as conn:
                conn.execute("UPDATE gpu_assignments SET heartbeat=? WHERE job_id=?", (time.time(), job_id))

    def _reap_locked(self, now: float, settings: GpuSettings) -> None:
        boot = vast._boot_id()
        with self.manager.connection(write=True) as conn:
            rows = list(conn.execute("SELECT * FROM gpu_assignments WHERE status IN ('waiting','active')"))
            for row in rows:
                a = GpuAssignment.from_row(row)
                beat = float(a.heartbeat or a.assigned_at or a.requested_at or 0)
                stale = now - beat > settings.heartbeat_ttl_seconds
                dead = bool(a.pid) and not vast._pid_alive(int(a.pid))
                wrong_boot = bool(a.boot and boot and a.boot != boot)
                if a.status == "waiting":
                    stale = stale and now - a.requested_at > settings.acquire_timeout_seconds + 60
                if stale or dead or wrong_boot:
                    conn.execute("UPDATE gpu_assignments SET status='lost', released_at=? WHERE job_id=?", (now, a.job_id))
                    if a.instance_id:
                        conn.execute("UPDATE gpu_instances SET last_used_at=? WHERE instance_id=?", (now, a.instance_id))

    def _assign_locked(self, job_id: str, instance_id: str) -> None:
        now = time.time()
        with self.manager.connection(write=True) as conn:
            conn.execute(
                "UPDATE gpu_assignments SET instance_id=?, status='active', assigned_at=?, heartbeat=? WHERE job_id=?",
                (instance_id, now, now, job_id),
            )
            conn.execute("UPDATE gpu_instances SET last_used_at=? WHERE instance_id=?", (now, instance_id))
        self._cv.notify_all()

    def _spawn_locked(self, key: str, fn: Callable[..., Any], *args: Any) -> None:
        thread = self._workers.get(key)
        if thread is not None and thread.is_alive():
            return
        thread = threading.Thread(target=self._run_worker, args=(key, fn, args), daemon=True, name=f"gpu-{key}")
        self._workers[key] = thread
        thread.start()

    def _run_worker(self, key: str, fn: Callable[..., Any], args: tuple[Any, ...]) -> None:
        try:
            fn(*args)
        except Exception as exc:
            self._log("warn", f"GPU worker {key} failed", str(exc))
        finally:
            with self._cv:
                self._workers.pop(key, None)
                self._cv.notify_all()

    def _tick_locked(self) -> None:
        settings = self.settings()
        now = time.time()
        self._reap_locked(now, settings)
        instances = self.instances()
        assignments = self.assignments()
        active = self.assignments("active")
        busy = {str(a.instance_id) for a in active if a.instance_id}

        for assignment in [a for a in assignments if a.status == "waiting"]:
            running = [
                i for i in instances
                if i.gpu == assignment.gpu and i.status == "running" and i.public_url and i.instance_id not in busy
            ]
            if running:
                chosen = sorted(running, key=lambda i: (float(i.dph or 0), i.created_at))[0]
                self._assign_locked(assignment.job_id, chosen.instance_id)
                busy.add(chosen.instance_id)
                continue
            stopped = [i for i in instances if i.gpu == assignment.gpu and i.status == "stopped"]
            if stopped:
                chosen = sorted(stopped, key=lambda i: i.created_at)[0]
                if self._can_start(chosen, settings, instances):
                    self._spawn_locked(f"start:{chosen.instance_id}", self._start_worker, chosen.instance_id)
                    continue
            if self._can_rent(assignment.gpu, settings, instances):
                self._spawn_locked(f"rent:{assignment.gpu}", self._rent_worker, assignment.gpu)

        for inst in instances:
            if inst.status == "running" and inst.instance_id not in busy:
                idle_since = float(inst.last_used_at or inst.created_at or now)
                if now - idle_since >= settings.idle_stop_seconds:
                    self._spawn_locked(f"stop:{inst.instance_id}", self._stop_worker, inst.instance_id)
            if inst.status == "stopped" and inst.stopped_at is not None:
                if now - float(inst.stopped_at) >= settings.stopped_keep_seconds:
                    self._spawn_locked(f"destroy:{inst.instance_id}", self._destroy_worker, inst.instance_id)
            if inst.status == "error" and inst.stopped_at is not None:
                if now - float(inst.stopped_at) >= settings.stopped_keep_seconds:
                    self._spawn_locked(f"destroy:{inst.instance_id}", self._destroy_worker, inst.instance_id)
        self._cv.notify_all()

    def tick(self, reconcile: bool = True) -> dict[str, Any]:
        rows = None
        if reconcile:
            try:
                rows = vast._list_instances(self._client())
            except Exception as exc:
                self._log("warn", "Vast listing failed during GPU reconcile", str(exc))
        with self._cv:
            if rows is not None:
                self._reconcile_locked(rows)
            self._tick_locked()
        return self.status()

    def _reconcile_locked(self, rows: list[dict[str, Any]]) -> None:
        now = time.time()
        owned = [row for row in rows if vast._labelled_instance(row)]
        seen: set[str] = set()
        with self.manager.connection(write=True) as conn:
            for row in owned:
                iid = str(row.get("id", row.get("instance_id")))
                if not iid or iid == "None":
                    continue
                seen.add(iid)
                status = _pool_status(vast._instance_status(row))
                gpu = _row_gpu(row)
                url = vast._instance_public_url(row)
                token = vast._instance_env_token(row) or None
                try:
                    dph = float(row.get("dph_total") or row.get("min_bid") or 0)
                except (TypeError, ValueError):
                    dph = 0.0
                if dph <= 0:
                    dph = float(vast.GPU_PROFILES[gpu]["dph"])
                existing = conn.execute("SELECT * FROM gpu_instances WHERE instance_id=?", (iid,)).fetchone()
                if existing is None:
                    conn.execute(
                        "INSERT INTO gpu_instances(instance_id, gpu, status, public_url, api_token, offer_id, dph, image, "
                        "created_at, last_seen, last_used_at, stopped_at, last_error) "
                        "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                        (
                            iid, gpu, status, url, token,
                            str(row.get("bundle_id") or ""), dph,
                            vast._instance_image(row) or None,
                            float(row.get("start_date") or now), now,
                            now if status == "running" else None,
                            now if status == "stopped" else None,
                        ),
                    )
                else:
                    conn.execute(
                        "UPDATE gpu_instances SET gpu=?, status=?, public_url=COALESCE(?, public_url), "
                        "image=COALESCE(?, image), dph=?, last_seen=?, "
                        "stopped_at=CASE WHEN ?='stopped' THEN COALESCE(stopped_at, ?) ELSE NULL END "
                        "WHERE instance_id=?",
                        (gpu, status, url, vast._instance_image(row) or None, dph, now, status, now, iid),
                    )
                    # A running container's env is the only token that works, so
                    # follow it. A stopped one keeps the tracked token: the start
                    # worker writes it back into the template before waking it.
                    if status == "running":
                        conn.execute(
                            "UPDATE gpu_instances SET api_token=COALESCE(?, api_token) WHERE instance_id=?",
                            (token, iid),
                        )
                    else:
                        conn.execute(
                            "UPDATE gpu_instances SET api_token=COALESCE(api_token, ?) WHERE instance_id=?",
                            (token, iid),
                        )
            for row in conn.execute("SELECT instance_id, status FROM gpu_instances"):
                iid = str(row["instance_id"])
                if iid in seen or iid.startswith("pending-"):
                    continue
                conn.execute("UPDATE gpu_assignments SET status='lost', released_at=? WHERE instance_id=? AND status='active'", (now, iid))
                conn.execute("UPDATE gpu_instances SET status='destroyed' WHERE instance_id=?", (iid,))
            conn.execute("DELETE FROM gpu_instances WHERE status='destroyed' AND last_seen IS NOT NULL AND last_seen < ?", (now - 86400,))
            conn.execute("DELETE FROM gpu_assignments WHERE status IN ('released','lost','cancelled') AND released_at < ?", (now - 86400,))
        self._cv.notify_all()

    def _wait_url(self, client: Any, instance_id: str, timeout_s: float) -> str:
        deadline = time.time() + max(30, timeout_s)
        seen = False
        while time.time() < deadline:
            rows = vast._list_instances(client)
            row = None
            if rows is not None:
                row = next((r for r in rows if str(r.get("id", r.get("instance_id"))) == str(instance_id)), None)
                if row is None and seen:
                    raise RuntimeError(f"Vast instance {instance_id} disappeared while starting")
            if row is not None:
                seen = True
                status = vast._instance_status(row)
                if status in vast._DEAD_STATUSES:
                    raise RuntimeError(f"Vast instance {instance_id} ended ({status})")
                if status in vast._PAUSED_STATUSES:
                    raise RuntimeError(f"Vast instance {instance_id} did not start ({status})")
                url = vast._instance_public_url(row)
                if url and vast._http_reachable(url):
                    return url
            time.sleep(5)
        raise RuntimeError(f"Timed out waiting for Vast instance {instance_id}")

    def _start_worker(self, instance_id: str) -> None:
        try:
            client = self._client()
            settings = self.settings()
            inst = self.instance(instance_id)
            row = vast._find_instance(client, instance_id)
            token = (inst.api_token if inst else None) or None
            template_changed = False
            if row is not None:
                env_token = vast._instance_env_token(row)
                token = token or env_token or secrets.token_urlsafe(32)
                want_image = vast.vast_image(inst.gpu) if inst else None
                image_changed = bool(
                    want_image
                    and vast._image_ref(want_image) != vast._image_ref(vast._instance_image(row))
                )
                if image_changed or token != env_token or vast.instance_env_drift(row, token):
                    try:
                        vast.apply_instance_template(
                            client,
                            instance_id,
                            token,
                            image=want_image or vast._instance_image(row),
                            emit=self._log,
                        )
                        template_changed = True
                    except Exception as exc:
                        if image_changed:
                            raise
                        if not env_token:
                            raise
                        token = env_token
                        self._log("warn", "Could not re-apply the GPU API token", str(exc))
            with self._cv:
                with self.manager.connection(write=True) as conn:
                    conn.execute(
                        "UPDATE gpu_instances SET status='starting', last_error=NULL, api_token=?, "
                        "image=COALESCE(?, image) WHERE instance_id=?",
                        (token, vast.vast_image(inst.gpu) if inst else None, instance_id),
                    )
                self._cv.notify_all()
            if template_changed:
                # A plain start resumes the old container; the rewritten env and
                # image only reach the server when the container is re-created.
                try:
                    client.recycle_instance(id=instance_id)
                except Exception as exc:
                    record_action("recycle", via="pool", instance_id=instance_id, status="error", detail=str(exc)[:300])
                    raise
                record_action("recycle", via="pool", instance_id=instance_id)
                try:
                    client.set_instance_state(id=instance_id, new_state="running")
                except Exception as exc:
                    self._log("warn", "Recycle already starting the instance", str(exc))
            else:
                client.set_instance_state(id=instance_id, new_state="running")
            url = self._wait_url(client, instance_id, settings.start_timeout_seconds)
            with self._cv:
                with self.manager.connection(write=True) as conn:
                    conn.execute(
                        "UPDATE gpu_instances SET status='running', public_url=?, stopped_at=NULL, last_seen=?, last_used_at=? WHERE instance_id=?",
                        (url, time.time(), time.time(), instance_id),
                    )
                self._tick_locked()
            record_action("start", via="pool", instance_id=instance_id, detail=url)
        except Exception as exc:
            record_action("start", via="pool", instance_id=instance_id, status="error", detail=str(exc)[:300])
            with self._cv:
                with self.manager.connection(write=True) as conn:
                    conn.execute(
                        "UPDATE gpu_instances SET status='error', last_error=?, stopped_at=COALESCE(stopped_at, ?) WHERE instance_id=?",
                        (str(exc)[:500], time.time(), instance_id),
                    )
                self._cv.notify_all()

    def _rent_worker(self, gpu: str) -> None:
        placeholder = f"pending-{uuid.uuid4().hex[:10]}"
        instance_id: str | None = None
        try:
            client = self._client()
            settings = self.settings()
            image = vast.vast_image(gpu)
            if not image:
                raise RuntimeError(
                    f"No image configured for {vast.gpu_label(gpu)}. "
                    "Set the Hi3D Docker image in Settings, or HI3D_VAST_IMAGE."
                )
            offer = vast._select_offer(client, None, gpu)
            offer_id = offer.get("id", offer.get("offer_id"))
            dph = vast._offer_dph_total(offer)
            with self._cv:
                instances = self.instances()
                if not self._can_rent(gpu, settings, instances):
                    return
                if settings.max_hourly_dph > 0:
                    spend = sum(float(i.dph or 0) for i in instances if i.status in BILLING_STATUSES)
                    if spend + dph > settings.max_hourly_dph + 1e-9:
                        return
                with self.manager.connection(write=True) as conn:
                    conn.execute(
                        "INSERT INTO gpu_instances(instance_id, gpu, status, dph, offer_id, image, created_at, last_seen) "
                        "VALUES(?, ?, 'provisioning', ?, ?, ?, ?, ?)",
                        (placeholder, gpu, dph, str(offer_id), image, time.time(), time.time()),
                    )
            disk = float(vast._int_env("HI3D_VAST_DISK_GB", 80))
            port = vast._int_env("HI3D_VAST_PORT", 8080)
            ssh_port = vast._int_env("HI3D_VAST_SSH_PORT", 2222)
            token = secrets.token_urlsafe(32)
            env = vast._vast_env(
                vast._env("HI3D_VAST_ENV", ""), port, ssh_port=ssh_port, token=token, publish_api=True
            )
            label = vast._env("HI3D_VAST_LABEL", "modefy-hi3d")
            onstart = vast._env("HI3D_VAST_ONSTART_CMD", "") or vast._default_onstart_cmd(ssh_port)
            self._log("step", f"Renting {vast.gpu_label(gpu)}", f"offer={offer_id} dph={dph} image={image}")
            created = client.create_instance(
                id=offer_id,
                image=image,
                disk=disk,
                label=label,
                env=env,
                onstart_cmd=onstart,
                runtype="args",
            )
            if isinstance(created, dict):
                instance_id = created.get("new_contract", created.get("id", created.get("instance_id")))
            else:
                instance_id = created
            if instance_id is None:
                raise RuntimeError(f"Vast create_instance returned no id: {created!r}")
            with self._cv:
                with self.manager.connection(write=True) as conn:
                    conn.execute("DELETE FROM gpu_instances WHERE instance_id=?", (placeholder,))
                    conn.execute(
                        "INSERT INTO gpu_instances(instance_id, gpu, status, api_token, offer_id, dph, image, created_at, last_seen) "
                        "VALUES(?, ?, 'starting', ?, ?, ?, ?, ?, ?)",
                        (str(instance_id), gpu, token, str(offer_id), dph, image, time.time(), time.time()),
                    )
                self._cv.notify_all()
            record_action("rent", via="pool", instance_id=instance_id, detail=f"offer={offer_id} image={image}")
            url = self._wait_url(client, str(instance_id), settings.start_timeout_seconds)
            with self._cv:
                with self.manager.connection(write=True) as conn:
                    conn.execute(
                        "UPDATE gpu_instances SET status='running', public_url=?, last_seen=?, last_used_at=? WHERE instance_id=?",
                        (url, time.time(), time.time(), str(instance_id)),
                    )
                self._tick_locked()
        except Exception as exc:
            record_action("rent", via="pool", instance_id=instance_id, status="error", detail=str(exc)[:300])
            with self._cv:
                with self.manager.connection(write=True) as conn:
                    conn.execute("DELETE FROM gpu_instances WHERE instance_id=?", (placeholder,))
                self._cv.notify_all()
            self._log("warn", f"GPU rental for {vast.gpu_label(gpu)} failed", str(exc))

    def _stop_worker(self, instance_id: str) -> None:
        try:
            client = self._client()
            with self._cv:
                with self.manager.connection(write=True) as conn:
                    conn.execute("UPDATE gpu_instances SET status='stopping' WHERE instance_id=?", (instance_id,))
            client.set_instance_state(id=instance_id, new_state="stopped")
            with self._cv:
                with self.manager.connection(write=True) as conn:
                    conn.execute(
                        "UPDATE gpu_instances SET status='stopped', public_url=NULL, stopped_at=?, last_seen=? WHERE instance_id=?",
                        (time.time(), time.time(), instance_id),
                    )
                self._cv.notify_all()
            record_action("stop", via="pool", instance_id=instance_id)
        except Exception as exc:
            record_action("stop", via="pool", instance_id=instance_id, status="error", detail=str(exc)[:300])
            with self._cv:
                with self.manager.connection(write=True) as conn:
                    conn.execute("UPDATE gpu_instances SET last_error=? WHERE instance_id=?", (str(exc)[:500], instance_id))
                self._cv.notify_all()

    def _destroy_worker(self, instance_id: str) -> None:
        with self._cv:
            busy = instance_id in {str(a.instance_id) for a in self.assignments("active") if a.instance_id}
            if busy:
                return
        already_gone = False
        try:
            client = self._client()
            client.destroy_instance(id=instance_id)
        except Exception as exc:
            if "no_such_instance" not in str(exc) and "not found" not in str(exc).lower():
                record_action("destroy", via="pool", instance_id=instance_id, status="error", detail=str(exc)[:300])
                with self._cv:
                    with self.manager.connection(write=True) as conn:
                        conn.execute("UPDATE gpu_instances SET last_error=? WHERE instance_id=?", (str(exc)[:500], instance_id))
                return
            already_gone = True
        record_action("destroy", via="pool", instance_id=instance_id, detail="already gone" if already_gone else "")
        with self._cv:
            with self.manager.connection(write=True) as conn:
                conn.execute("DELETE FROM gpu_instances WHERE instance_id=?", (instance_id,))
            self._cv.notify_all()

    def pool_action(self, action: str) -> dict[str, Any]:
        with self._cv:
            instances = self.instances()
            busy = {str(a.instance_id) for a in self.assignments("active") if a.instance_id}
            acted: list[str] = []
            for inst in instances:
                if action == "stop-idle" and inst.status == "running" and inst.instance_id not in busy:
                    self._spawn_locked(f"stop:{inst.instance_id}", self._stop_worker, inst.instance_id)
                    acted.append(inst.instance_id)
                elif action == "start-all" and inst.status == "stopped":
                    self._spawn_locked(f"start:{inst.instance_id}", self._start_worker, inst.instance_id)
                    acted.append(inst.instance_id)
                elif action == "destroy-all" and inst.instance_id not in busy:
                    self._spawn_locked(f"destroy:{inst.instance_id}", self._destroy_worker, inst.instance_id)
                    acted.append(inst.instance_id)
            return {"action": action, "instances": acted}

    def instance_action(self, instance_id: str, action: str) -> dict[str, Any]:
        with self._cv:
            if self.instance(instance_id) is None:
                return {"ok": False, "error": "instance not found"}
            if action == "stop":
                self._spawn_locked(f"stop:{instance_id}", self._stop_worker, instance_id)
            elif action == "start":
                self._spawn_locked(f"start:{instance_id}", self._start_worker, instance_id)
            elif action == "destroy":
                self._spawn_locked(f"destroy:{instance_id}", self._destroy_worker, instance_id)
            else:
                return {"ok": False, "error": f"unknown action {action!r}"}
            return {"ok": True, "instanceId": instance_id, "action": action}

    def status(self) -> dict[str, Any]:
        settings = self.settings()
        instances = self.instances()
        assignments = self.assignments()
        return {
            "settings": settings.as_dict(),
            "instances": [i.as_dict() for i in instances],
            "assignments": [a.as_dict() for a in assignments if a.status in {"waiting", "active"}],
            "queue": self.queue(),
            "hourlySpend": self.spend(instances),
            "available": {
                gpu: len([
                    i for i in instances
                    if i.gpu == gpu and i.status == "running" and i.instance_id not in {
                        str(a.instance_id) for a in assignments if a.status == "active" and a.instance_id
                    }
                ])
                for gpu in vast.GPU_CHOICES
            },
        }

    def serve_forever(self, stop: threading.Event | None = None) -> None:
        stop = stop or self._stop
        while not stop.is_set():
            try:
                settings = self.settings()
                self.tick(reconcile=True)
            except Exception as exc:
                self._log("warn", "GPU pool tick failed", str(exc))
                settings = self.settings()
            stop.wait(max(10.0, settings.sweep_seconds))


def _pool_status(status: str) -> str:
    if status in vast._PAUSED_STATUSES:
        return "stopped"
    if status == "running":
        return "running"
    if status in vast._DEAD_STATUSES:
        return "error"
    if status in {"loading", "creating", "scheduling"}:
        return "starting"
    return status or "unknown"


def _row_gpu(row: dict[str, Any]) -> str:
    if vast._gpu_name_matches(row, "5090d"):
        return "5090d"
    if vast._gpu_name_matches(row, "gb10"):
        return "gb10"
    image = vast._image_ref(vast._instance_image(row))
    for choice in vast.GPU_CHOICES:
        if vast._image_ref(vast.vast_image(choice)) == image:
            return choice
    return "gb10"
