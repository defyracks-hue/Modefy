import { Database } from "bun:sqlite";
import { appendFileSync, chmodSync, existsSync, mkdirSync, readdirSync, readFileSync, renameSync, rmSync, statSync, writeFileSync } from "node:fs";
import { basename, extname, join, normalize, resolve } from "node:path";

const ROOT = import.meta.dir;
const DATA = process.env.MODEFY_DATA || join(ROOT, "data");
const JOBS = join(DATA, "jobs");
const ARTIFACTS = ["model.stl", "model.obj", "model.glb", "model-rigged.glb", "hi3d_refined.glb"];
const PUBLIC = process.env.MODEFY_PUBLIC || join(ROOT, "public");
const PORT = Number(process.env.PORT || 7690);
const BASE = "/Modefy";
const MAX_UPLOAD = 20 * 1024 * 1024;
const PY = process.env.MODEFY_PYTHON || join(ROOT, ".venv", "bin", "python");
const KAGGLE = process.env.KAGGLE_BIN || "/opt/modefy/.venv-kaggle/bin/kaggle";

type Hi3dGpuBackend = "static" | "vast" | "modal";
function hi3dGpuBackend(env: Record<string, string | undefined> = process.env): Hi3dGpuBackend {
  const raw = env.HI3D_GPU_BACKEND;
  const explicit = (raw || "").trim().toLowerCase();
  if (explicit) {
    if (explicit === "static" || explicit === "vast" || explicit === "modal") return explicit;
    throw new Error(`Invalid HI3D_GPU_BACKEND=${JSON.stringify(raw)}; expected static, vast or modal.`);
  }
  return env.HI3D_API_URL ? "static" : "vast";
}

mkdirSync(JOBS, { recursive: true });

// Vast / Hi3D settings saved from the UI. Kept out of modefy.env so the
// service does not need a root edit plus restart; a saved value overrides the
// one the unit file loaded at boot.
const SETTINGS_FILE = join(DATA, "settings.json");
const SETTING_KEYS = [
  "VAST_API_KEY",
  "HI3D_API_URL",
  "HI3D_GPU_BACKEND",
  "MODEFY_VAST_COMFY_URL",
  "HI3D_VAST_IMAGE",
  "HI3D_VAST_IMAGE_5090D",
  "CLOUDFLARE_ACCOUNT_ID",
  "CLOUDFLARE_API_TOKEN",
  "BFL_API_KEY",
  "MODAL_TOKEN_ID",
  "MODAL_TOKEN_SECRET",
  "MODAL_GPU",
] as const;
type SettingKey = (typeof SETTING_KEYS)[number];
type SettingSource = "settings" | "env" | null;

const bootEnv: Record<SettingKey, string | undefined> = {
  VAST_API_KEY: process.env.VAST_API_KEY,
  HI3D_API_URL: process.env.HI3D_API_URL,
  HI3D_GPU_BACKEND: process.env.HI3D_GPU_BACKEND,
  MODEFY_VAST_COMFY_URL: process.env.MODEFY_VAST_COMFY_URL,
  HI3D_VAST_IMAGE: process.env.HI3D_VAST_IMAGE,
  HI3D_VAST_IMAGE_5090D: process.env.HI3D_VAST_IMAGE_5090D,
  CLOUDFLARE_ACCOUNT_ID: process.env.CLOUDFLARE_ACCOUNT_ID,
  CLOUDFLARE_API_TOKEN: process.env.CLOUDFLARE_API_TOKEN,
  BFL_API_KEY: process.env.BFL_API_KEY,
  MODAL_TOKEN_ID: process.env.MODAL_TOKEN_ID,
  MODAL_TOKEN_SECRET: process.env.MODAL_TOKEN_SECRET,
  MODAL_GPU: process.env.MODAL_GPU,
};
const settingSource: Record<SettingKey, SettingSource> = {
  VAST_API_KEY: null,
  HI3D_API_URL: null,
  HI3D_GPU_BACKEND: null,
  MODEFY_VAST_COMFY_URL: null,
  HI3D_VAST_IMAGE: null,
  HI3D_VAST_IMAGE_5090D: null,
  CLOUDFLARE_ACCOUNT_ID: null,
  CLOUDFLARE_API_TOKEN: null,
  BFL_API_KEY: null,
  MODAL_TOKEN_ID: null,
  MODAL_TOKEN_SECRET: null,
  MODAL_GPU: null,
};

function readSettings(): Partial<Record<SettingKey, string>> {
  try {
    const raw = JSON.parse(readFileSync(SETTINGS_FILE, "utf8")) as Record<string, unknown>;
    const out: Partial<Record<SettingKey, string>> = {};
    for (const key of SETTING_KEYS) {
      const value = raw[key];
      if (typeof value === "string" && value.trim()) out[key] = value.trim();
    }
    return out;
  } catch {
    return {};
  }
}

// A value saved here wins; otherwise the one modefy.env loaded at boot applies.
function applySettings() {
  const stored = readSettings();
  for (const key of SETTING_KEYS) {
    const value = stored[key] || bootEnv[key];
    if (value) {
      process.env[key] = value;
      settingSource[key] = stored[key] ? "settings" : "env";
    } else {
      delete process.env[key];
      settingSource[key] = null;
    }
  }
}

function writeSettings(patch: Partial<Record<SettingKey, string | null>>) {
  const stored = readSettings();
  for (const key of SETTING_KEYS) {
    const value = patch[key];
    if (value === undefined) continue;
    if (value) stored[key] = value;
    else delete stored[key];
  }
  const tmp = SETTINGS_FILE + ".tmp";
  writeFileSync(tmp, JSON.stringify(stored, null, 2));
  chmodSync(tmp, 0o600);
  renameSync(tmp, SETTINGS_FILE);
  applySettings();
}

applySettings();
hi3dGpuBackend();

// --- Modal lifecycle -------------------------------------------------------
// A one-shot Modal Sandbox is tracked by modal-sandbox.json in the job dir.
// Cancelling must terminate the Sandbox (or leave a cancel marker before it was
// created) and must never depend on the Vast path.
const MODAL_SIDECAR = "modal-sandbox.json";
const MODAL_CANCEL = "modal-cancel";
const MODAL_MAX_PARALLEL_LIMIT = 8;
type ModalTerminateStatus =
  | "terminated"
  | "cancel-marker"
  | "already-terminated"
  | "no-sidecar"
  | "cleanup-failed"
  | "error";
type ModalTerminateResult = {
  jobId: string;
  ok: boolean;
  status: ModalTerminateStatus;
  sandboxId?: string | null;
  error?: string;
};
const modalTerminating = new Map<string, Promise<ModalTerminateResult>>();
const modalTerminated = new Set<string>();

function modalPython() {
  return (process.env.MODAL_PY || "").trim() || join(ROOT, ".venv-modal", "bin", "python");
}

function modalMaxParallel(): number {
  const raw = Number(process.env.MODAL_MAX_CONCURRENT_JOBS);
  if (!Number.isFinite(raw) || raw < 1) return 1;
  return Math.max(1, Math.min(MODAL_MAX_PARALLEL_LIMIT, Math.floor(raw)));
}

const MODAL_DEFAULT_APP = "modefy-hi3d";
const MODAL_DEFAULT_IMAGE = "modefy-hi3d-runtime";
const MODAL_DEFAULT_VOLUME = "modefy-hi3d-data";
const MODAL_DEFAULT_TIMEOUT_SECONDS = 1800;
const MODAL_DEFAULT_GPU = "H200";
const MODAL_DEFAULT_B300_IMAGE = "ghcr.io/defyracks-hue/modefy-hi3d:b300";

function modalName(raw: string | undefined, fallback: string) {
  return (raw || "").trim() || fallback;
}

function modalGpu(raw: string | undefined = process.env.MODAL_GPU): "H200" | "B300" {
  return (raw || "").trim().toUpperCase() === "B300" ? "B300" : "H200";
}

function modalSandboxTimeout() {
  const raw = (process.env.MODAL_SANDBOX_TIMEOUT || "").trim();
  if (!raw) return MODAL_DEFAULT_TIMEOUT_SECONDS;
  const value = Number(raw);
  if (!Number.isFinite(value) || value <= 0) return MODAL_DEFAULT_TIMEOUT_SECONDS;
  return Math.max(1, Math.floor(value));
}

function writeModalCancel(jobId: string, dir: string) {
  const marker = join(dir, MODAL_CANCEL);
  if (existsSync(marker)) return;
  mkdirSync(dir, { recursive: true });
  const tmp = marker + ".tmp";
  writeFileSync(tmp, JSON.stringify({ jobId, reason: "terminate", time: Date.now() / 1000 }, null, 2) + "\n");
  renameSync(tmp, marker);
}

type ModalTerminateOutcome = {
  ok: boolean;
  error?: string;
  cleanupFailed?: boolean;
};

function parseModalTerminateReport(out: string): Record<string, unknown> | null {
  const text = (out || "").trim();
  if (!text) return null;
  const candidates = [text];
  const start = text.indexOf("{");
  const end = text.lastIndexOf("}");
  if (start >= 0 && end > start) candidates.push(text.slice(start, end + 1));
  for (const candidate of candidates) {
    try {
      const parsed = JSON.parse(candidate);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        return parsed as Record<string, unknown>;
      }
    } catch {}
  }
  return null;
}

function modalCleanupError(report: Record<string, unknown> | null): string {
  const cleanup = report?.cleanup;
  if (!cleanup || typeof cleanup !== "object" || Array.isArray(cleanup)) return "";
  const record = cleanup as Record<string, unknown>;
  if (record.ok !== false) return "";
  return String(record.error || "remote job folder cleanup failed").slice(0, 500);
}

function sidecarCleanupOk(sidecar: Record<string, unknown>): boolean {
  const cleanup = sidecar.cleanup;
  if (!cleanup || typeof cleanup !== "object" || Array.isArray(cleanup)) return false;
  return (cleanup as Record<string, unknown>).ok === true;
}

async function runModalTerminate(jobId: string, dir: string): Promise<ModalTerminateOutcome> {
  const helper = join(ROOT, "pipeline", "modal_hi3d.py");
  if (!existsSync(helper)) {
    const error = `Modal helper not found at ${helper}`;
    console.error(`[modal] cannot terminate job ${jobId}: ${error}`);
    return { ok: false, error };
  }
  const python = modalPython();
  try {
    const proc = Bun.spawn([python, helper, "terminate", "--job-id", jobId, "--job-dir", dir], {
      cwd: ROOT,
      env: { ...process.env },
      stdout: "pipe",
      stderr: "pipe",
    });
    const [out, err, code] = await Promise.all([
      new Response(proc.stdout).text(),
      new Response(proc.stderr).text(),
      proc.exited,
    ]);
    const report = parseModalTerminateReport(out);
    const cleanupError = modalCleanupError(report);
    const reportError = report && typeof report.error === "string" ? report.error.trim() : "";
    const reason = report && typeof report.reason === "string" ? report.reason : "";
    if (code !== 0) {
      const detail = (reportError || cleanupError || err || out).trim().slice(-500) || `helper exited ${code}`;
      const error = `Modal terminate helper failed: ${detail}`;
      console.error(`[modal] terminate for job ${jobId} failed: ${error}`);
      return { ok: false, error, cleanupFailed: Boolean(cleanupError) && !reportError && reason !== "error" };
    }
    if (cleanupError) {
      const error = `Modal remote job folder cleanup failed: ${cleanupError}`;
      console.error(`[modal] terminate for job ${jobId} cleanup failed: ${error}`);
      return { ok: false, error, cleanupFailed: true };
    }
    return { ok: true };
  } catch (err) {
    const detail = err instanceof Error ? err.message : String(err);
    const error = `Could not start Modal terminate with MODAL_PY ${python}: ${detail}`;
    console.error(`[modal] terminate for job ${jobId} failed: ${error}`);
    return { ok: false, error };
  }
}

function corruptSidecar(jobId: string, sidecarPath: string, detail: string): ModalTerminateResult {
  const error = `Modal sidecar ${sidecarPath} is unreadable or corrupt: ${detail}`;
  console.error(`[modal] job ${jobId}: ${error}`);
  return { jobId, ok: false, status: "error", error };
}

async function terminateModalJobImpl(jobId: string): Promise<ModalTerminateResult> {
  const dir = jobDir(jobId);
  const sidecarPath = join(dir, MODAL_SIDECAR);
  if (!existsSync(sidecarPath)) {
    // The runner may not have written its sidecar yet. Write the cancel marker
    // before calling the helper so an orphaned helper stops before creating a
    // Sandbox, and ask the helper to remove any leftover remote job folder.
    writeModalCancel(jobId, dir);
    const outcome = await runModalTerminate(jobId, dir);
    if (!outcome.ok) {
      return {
        jobId,
        ok: false,
        status: outcome.cleanupFailed ? "cleanup-failed" : "error",
        sandboxId: null,
        error: outcome.error,
      };
    }
    return { jobId, ok: true, status: "no-sidecar", sandboxId: null };
  }
  let sidecar: Record<string, unknown>;
  try {
    const parsed = JSON.parse(readFileSync(sidecarPath, "utf8"));
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      return corruptSidecar(jobId, sidecarPath, "the sidecar is not a JSON object");
    }
    sidecar = parsed as Record<string, unknown>;
  } catch (err) {
    return corruptSidecar(jobId, sidecarPath, err instanceof Error ? err.message : String(err));
  }
  const state = String(sidecar.state || "");
  const rawSandbox = sidecar.sandboxId;
  if (rawSandbox !== undefined && rawSandbox !== null && typeof rawSandbox !== "string") {
    return corruptSidecar(jobId, sidecarPath, "sandboxId is not a string");
  }
  const sandboxId = typeof rawSandbox === "string" ? rawSandbox.trim() : "";
  if (typeof rawSandbox === "string" && !sandboxId) {
    return corruptSidecar(jobId, sidecarPath, "sandboxId is empty");
  }
  const cleanupVerified = sidecarCleanupOk(sidecar);
  if (state === "terminated" && cleanupVerified) {
    return { jobId, ok: true, status: "already-terminated", sandboxId: sandboxId || null };
  }
  if (!sandboxId && state !== "terminated") {
    // No Sandbox was recorded yet (still creating): write the marker and ask
    // the helper to clean any remote job folder even if the runner is gone.
    writeModalCancel(jobId, dir);
    const outcome = await runModalTerminate(jobId, dir);
    if (!outcome.ok) {
      return {
        jobId,
        ok: false,
        status: outcome.cleanupFailed ? "cleanup-failed" : "error",
        sandboxId: null,
        error: outcome.error,
      };
    }
    return { jobId, ok: true, status: "cancel-marker", sandboxId: null };
  }
  const key = sandboxId ? `${jobId}:${sandboxId}` : "";
  if (key && state !== "terminated" && modalTerminated.has(key)) {
    return { jobId, ok: true, status: "already-terminated", sandboxId };
  }
  const outcome = await runModalTerminate(jobId, dir);
  if (!outcome.ok) {
    return {
      jobId,
      ok: false,
      status: outcome.cleanupFailed ? "cleanup-failed" : "error",
      sandboxId: sandboxId || null,
      error: outcome.error,
    };
  }
  if (key) modalTerminated.add(key);
  return {
    jobId,
    ok: true,
    status: state === "terminated" ? "already-terminated" : "terminated",
    sandboxId: sandboxId || null,
  };
}

function terminateModalJob(jobId: string): Promise<ModalTerminateResult> {
  // Idempotent: one shared termination per job, and a recorded Sandbox is never
  // sent to the helper twice by this process.
  const inFlight = modalTerminating.get(jobId);
  if (inFlight) return inFlight;
  const task = terminateModalJobImpl(jobId)
    .then((result) => {
      if (!result.ok) console.error(`[modal] termination for job ${jobId} failed: ${result.error || result.status}`);
      return result;
    })
    .catch((err): ModalTerminateResult => {
      const error = err instanceof Error ? err.message : String(err);
      console.error(`[modal] terminate for job ${jobId} failed: ${error}`);
      return { jobId, ok: false, status: "error", error };
    })
    .finally(() => {
      if (modalTerminating.get(jobId) === task) modalTerminating.delete(jobId);
    });
  modalTerminating.set(jobId, task);
  return task;
}

function jobIsHi3d(job: Job | null): boolean {
  return String(job?.options?.engine || "").toLowerCase() === "hi3d";
}

// Resolve and freeze the backend a Hi3D render is about to launch with. It is
// written to the job before run_job.py spawns, so a later settings change cannot
// reclassify the job while its Modal helper is still starting.
function hi3dBackendForJob(job: Job | null | undefined): Hi3dGpuBackend {
  const override = String(job?.options?.hi3dBackend || "").toLowerCase();
  if (override === "static" || override === "vast" || override === "modal") return override;
  return hi3dGpuBackend();
}

function resolveHi3dLaunchBackend(job: Job, phase: string): Hi3dGpuBackend | undefined {
  if (phase !== "render" || !jobIsHi3d(job)) return undefined;
  try {
    return hi3dBackendForJob(job);
  } catch {
    return undefined;
  }
}

function jobUsesModal(id: string, job: Job | null): boolean {
  const dir = jobDir(id);
  if (existsSync(join(dir, MODAL_SIDECAR))) return true;
  // Only Hi3D jobs take part in the Modal lifecycle. A sidecar is definitive
  // evidence of a Sandbox; everything else needs a Hi3D job with Modal evidence.
  if (!jobIsHi3d(job)) return false;
  if (existsSync(join(dir, MODAL_CANCEL))) return true;
  const hi3d = String(((job?.stats as Record<string, unknown> | undefined) || {}).hi3d || "");
  if (hi3d.startsWith("modal://")) return true;
  return job?.hi3dBackend === "modal";
}

function vastComfyHost() {
  const url = process.env.MODEFY_VAST_COMFY_URL || "";
  try {
    return url ? new URL(url).host : "";
  } catch {
    return url;
  }
}

function secretSetting(key: SettingKey) {
  const value = process.env[key] || "";
  return {
    set: Boolean(value),
    hint: value ? "••••" + value.slice(-4) : null,
    source: settingSource[key],
  };
}

function settingsView() {
  const backend = (process.env.HI3D_GPU_BACKEND || "").trim().toLowerCase();
  return {
    vastApiKey: secretSetting("VAST_API_KEY"),
    hi3dApiUrl: { value: process.env.HI3D_API_URL || null, source: settingSource.HI3D_API_URL },
    vastComfyUrl: { value: process.env.MODEFY_VAST_COMFY_URL || null, source: settingSource.MODEFY_VAST_COMFY_URL },
    vastImage: { value: process.env.HI3D_VAST_IMAGE || null, source: settingSource.HI3D_VAST_IMAGE },
    vastImage5090d: { value: process.env.HI3D_VAST_IMAGE_5090D || null, source: settingSource.HI3D_VAST_IMAGE_5090D },
    hi3dOnDemand: { imageSet: Boolean(process.env.HI3D_VAST_IMAGE) },
    hi3dBackend: {
      value: backend || null,
      resolved: hi3dGpuBackend(),
      source: settingSource.HI3D_GPU_BACKEND,
    },
    cloudflare: {
      accountId: { value: process.env.CLOUDFLARE_ACCOUNT_ID || null, source: settingSource.CLOUDFLARE_ACCOUNT_ID },
      apiToken: secretSetting("CLOUDFLARE_API_TOKEN"),
    },
    bfl: {
      apiKey: secretSetting("BFL_API_KEY"),
    },
    modal: {
      tokenId: secretSetting("MODAL_TOKEN_ID"),
      tokenSecret: secretSetting("MODAL_TOKEN_SECRET"),
      gpu: modalGpu(),
    },
  };
}

const db = new Database(join(DATA, "modefy.db"), { create: true });
db.run(`CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  created_at TEXT NOT NULL,
  status TEXT NOT NULL,
  name TEXT NOT NULL,
  engine TEXT NOT NULL,
  options TEXT NOT NULL,
  stats TEXT,
  progress INTEGER NOT NULL DEFAULT 0,
  stage TEXT NOT NULL DEFAULT '',
  phase TEXT,
  views TEXT,
  files TEXT,
  chat TEXT,
  source TEXT,
  error TEXT,
  updated_at TEXT,
  resumable INTEGER NOT NULL DEFAULT 0,
  restyled TEXT,
  restyle_error TEXT,
  view_provider TEXT,
  hi3d_backend TEXT
)`);

// Migration: add missing columns if upgrading from old schema
const cols = db.query(`PRAGMA table_info(jobs)`).all() as { name: string }[];
const colNames = new Set(cols.map((c) => c.name));
const migrations = [
  ["progress", "INTEGER NOT NULL DEFAULT 0"],
  ["stage", "TEXT NOT NULL DEFAULT ''"],
  ["phase", "TEXT"],
  ["views", "TEXT"],
  ["files", "TEXT"],
  ["chat", "TEXT"],
  ["source", "TEXT"],
  ["error", "TEXT"],
  ["updated_at", "TEXT"],
  ["resumable", "INTEGER NOT NULL DEFAULT 0"],
  ["restyled", "TEXT"],
  ["restyle_error", "TEXT"],
  ["view_provider", "TEXT"],
  ["hi3d_backend", "TEXT"],
] as const;
for (const [name, def] of migrations) {
  if (!colNames.has(name)) {
    db.run(`ALTER TABLE jobs ADD COLUMN ${name} ${def}`);
  }
}

// Backfill from existing job.json files for rows with NULL/empty new columns
const needBackfill = db.query(`SELECT id FROM jobs WHERE progress IS NULL OR stage IS NULL OR stage = ''`).all() as { id: string }[];
for (const { id } of needBackfill) {
  const file = join(JOBS, id, "job.json");
  if (!existsSync(file)) continue;
  try {
    const job = JSON.parse(readFileSync(file, "utf8")) as Job;
    const chat = readChat(id);
    db.run(
      `UPDATE jobs SET
        progress = ?,
        stage = ?,
        phase = ?,
        views = ?,
        files = ?,
        chat = ?,
        source = ?,
        error = ?,
        updated_at = ?
       WHERE id = ?`,
      [
        job.progress ?? 0,
        job.stage ?? "",
        job.phase ?? null,
        job.views ? JSON.stringify(job.views) : null,
        job.files ? JSON.stringify(job.files) : null,
        chat.length ? JSON.stringify(chat.slice(-80)) : null,
        job.source ?? null,
        job.error ?? null,
        job.updatedAt ?? null,
        id,
      ],
    );
  } catch {}
}

// Checkpoints table: one row per stage per job
// key enables resume matching; digest validates file integrity; meta_json stores URL, prepare report, etc.
db.run(`CREATE TABLE IF NOT EXISTS checkpoints (
  job_id TEXT NOT NULL,
  stage TEXT NOT NULL,
  key TEXT NOT NULL,
  file_path TEXT NOT NULL,
  digest TEXT NOT NULL,
  meta_json TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (job_id, stage, key),
  FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE
)`);
db.run(`CREATE INDEX IF NOT EXISTS idx_checkpoints_job_id ON checkpoints(job_id)`);
db.run(`CREATE INDEX IF NOT EXISTS idx_checkpoints_stage ON checkpoints(stage)`);

// Artifacts table: queryable index of output files
// stage links artifact to pipeline phase; files JSON in jobs table stays for API backward compat
db.run(`CREATE TABLE IF NOT EXISTS artifacts (
  job_id TEXT NOT NULL,
  filename TEXT NOT NULL,
  rel_path TEXT NOT NULL,
  size_bytes INTEGER NOT NULL,
  mime TEXT NOT NULL,
  stage TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (job_id, filename),
  FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE
)`);
db.run(`CREATE INDEX IF NOT EXISTS idx_artifacts_job_id ON artifacts(job_id)`);
db.run(`CREATE INDEX IF NOT EXISTS idx_artifacts_stage ON artifacts(stage)`);

// Migration for checkpoints/artifacts tables (auto-runs on startup if tables missing)
const checkpointCols = db.query(`PRAGMA table_info(checkpoints)`).all() as { name: string }[];
if (checkpointCols.length === 0) {
  // Table didn't exist, already created above
}
const artifactCols = db.query(`PRAGMA table_info(artifacts)`).all() as { name: string }[];
if (artifactCols.length === 0) {
  // Table didn't exist, already created above
}

const RESTART_ERROR = "The server restarted before this job finished. Resume to pick up where it stopped.";
// Mark stale queued/running jobs as failed (resumable)
const staleRunningIds = (db.query(`SELECT id FROM jobs WHERE status IN ('queued','running')`).all() as { id: string }[]).map((row) => row.id);
db.run(`UPDATE jobs SET status='failed', stage='Interrupted', resumable=1, error=? WHERE status IN ('queued','running')`, [RESTART_ERROR]);
// Also update the on-disk job.json for any stale jobs so the pipeline sees the failed status
for (const { id } of db.query(`SELECT id FROM jobs WHERE status='failed' AND stage='Interrupted'`).all() as { id: string }[]) {
  const file = join(JOBS, id, "job.json");
  if (!existsSync(file)) continue;
  try {
    const stale = JSON.parse(readFileSync(file, "utf8")) as Job;
    stale.status = "failed";
    stale.stage = "Interrupted";
    stale.resumable = true;
    stale.error = RESTART_ERROR;
    writeFileSync(file, JSON.stringify(stale, null, 2));
  } catch {}
}
// Jobs that only exist on disk (written before the SQL migration, or by a job
// directory seeded externally) need the same interruption marker on restart.
try {
  for (const entry of readdirSync(JOBS, { withFileTypes: true })) {
    if (!entry.isDirectory()) continue;
    const file = join(JOBS, entry.name, "job.json");
    if (!existsSync(file)) continue;
    try {
      const stale = JSON.parse(readFileSync(file, "utf8")) as Job;
      if (stale.status !== "queued" && stale.status !== "running") continue;
      stale.status = "failed";
      stale.stage = "Interrupted";
      stale.resumable = true;
      stale.error = RESTART_ERROR;
      const tmp = file + ".tmp";
      writeFileSync(tmp, JSON.stringify(stale, null, 2));
      renameSync(tmp, file);
    } catch {}
  }
} catch {}
// No Modal Sandbox may outlive the server process that started it. The sidecar
// scan also covers jobs whose SQL row is missing or already failed.
for (const id of staleRunningIds) {
  try {
    if (jobUsesModal(id, readJob(id))) void terminateModalJob(id);
  } catch (err) {
    console.error(`[modal] cannot classify stale job ${id}: ${err instanceof Error ? err.message : String(err)}`);
    if (existsSync(join(JOBS, id, MODAL_SIDECAR))) void terminateModalJob(id);
  }
}
try {
  for (const entry of readdirSync(JOBS, { withFileTypes: true })) {
    if (!entry.isDirectory()) continue;
    if (existsSync(join(JOBS, entry.name, MODAL_SIDECAR))) void terminateModalJob(entry.name);
  }
} catch {}

type ChatMessage = { role: "assistant" | "user"; text: string; at: string };

type Job = {
  id: string;
  createdAt: string;
  status: "queued" | "running" | "review" | "done" | "failed" | "cancelled";
  progress: number;
  stage: string;
  name: string;
  engine: string;
  options: Record<string, unknown>;
  stats?: Record<string, unknown>;
  error?: string;
  files?: Record<string, string>;
  durationMs?: number;
  updatedAt?: string;
  phase?: "views" | "render" | "review" | "restyle";
  views?: Record<string, string>;
  source?: string;
  requestedViews?: string[];
  viewProvider?: string;
  hi3dBackend?: Hi3dGpuBackend;
  restyled?: { image: string; provider: string };
  restyleError?: string;
  resumable?: boolean;
  chat?: ChatMessage[];
};

const queue: string[] = [];
const cancelled = new Set<string>();
const resuming = new Set<string>();
type ActiveJob = { id: string; proc: ReturnType<typeof Bun.spawn> | null; startedAt: number; lastProgressAt: number };
// One entry per pipeline process, so the queue can run several jobs side by
// side and a cancel kills only the job it names.
const active = new Map<string, ActiveJob>();
const stalledJobs = new Set<string>();
function envMs(name: string, fallback: number, low: number): number {
  const raw = Number(process.env[name]);
  if (!Number.isFinite(raw) || raw < low) return fallback;
  return Math.floor(raw);
}
// Test-only overrides shorten the no-progress window and its check period so the
// stall path can be exercised without waiting five minutes.
const STALL_MS = envMs("MODEFY_STALL_INTERVAL_MS", 5 * 60_000, 50);
const STALL_CHECK_MS = envMs("MODEFY_STALL_CHECK_MS", Math.min(60_000, Math.max(10, Math.floor(STALL_MS / 4))), 10);
let gpuOptionsCache: { at: number; data: unknown } | null = null;
let vastStatusCache: { at: number; data: Record<string, unknown> } | null = null;
const VAST_STATUS_TTL_MS = Number(process.env.VAST_STATUS_TTL_MS || "15000");
const GPU_OPTIONS_TTL_MS = 5 * 60_000;

// How many pipelines may run at once. The GPU daemon owns the number; the short
// cache keeps a drain from asking on every job, and an unreachable daemon falls
// back to the old one-at-a-time behaviour instead of stalling the queue.
const MAX_PARALLEL_TTL_MS = 10_000;

function daemonUrl() {
  const explicit = (process.env.HI3D_GPU_DAEMON_URL || "").trim();
  return explicit
    ? explicit.replace(/\/+$/, "")
    : `http://127.0.0.1:${process.env.HI3D_GPU_DAEMON_PORT || "7691"}`;
}

let maxParallelCache: { at: number; value: number } | null = null;
let maxParallelPending: Promise<number> | null = null;

async function fetchMaxParallel(): Promise<number> {
  const url = daemonUrl();
  try {
    const res = await fetch(`${url}/settings`, { signal: AbortSignal.timeout(3_000) });
    if (!res.ok) throw new Error(`/settings answered ${res.status}`);
    const body = (await res.json()) as { max_parallel_jobs?: unknown };
    const n = Number(body.max_parallel_jobs);
    if (!Number.isFinite(n) || n < 1) throw new Error("max_parallel_jobs missing from /settings");
    return Math.max(1, Math.min(8, Math.floor(n)));
  } catch (err) {
    console.error(
      `GPU manager settings unreachable at ${url}; running 1 job at a time (${err instanceof Error ? err.message : String(err)})`,
    );
    return 1;
  }
}

function maxParallel(): Promise<number> {
  if (hi3dGpuBackend() === "modal") {
    // Modal concurrency is its own cap: Vast pool capacity never multiplies
    // H200 spend, and the Vast daemon is not consulted at all.
    return Promise.resolve(modalMaxParallel());
  }
  if (maxParallelCache && Date.now() - maxParallelCache.at < MAX_PARALLEL_TTL_MS) {
    return Promise.resolve(maxParallelCache.value);
  }
  maxParallelPending ??= fetchMaxParallel()
    .then((value) => {
      maxParallelCache = { at: Date.now(), value };
      return value;
    })
    .finally(() => {
      maxParallelPending = null;
    });
  return maxParallelPending;
}

// --- GPU manager proxy ----------------------------------------------------
// The pool daemon owns rentals and state. The browser never talks to it
// directly: every call goes through these allow-listed paths, and instance
// tokens stay masked on the way out.
const GPU_MANAGER_DOWN = "GPU manager unreachable";
const GPU_INSTANCE_ID = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/;
const INSTANCE_ACTIONS = new Set(["start", "stop", "destroy"]);
const GPU_SETTING_RANGES: Record<string, [number, number]> = {
  idle_stop_seconds: [30, Number.POSITIVE_INFINITY],
  stopped_keep_seconds: [0, Number.POSITIVE_INFINITY],
  max_instances: [1, 8],
  max_per_card: [1, 4],
  max_parallel_jobs: [1, 8],
  max_hourly_dph: [0, Number.POSITIVE_INFINITY],
  sweep_seconds: [10, 3600],
  acquire_timeout_seconds: [60, 7200],
  start_timeout_seconds: [60, 3600],
  heartbeat_ttl_seconds: [30, 3600],
};

// Mirrors GpuSettings.validate; the daemon still has the final say on a merged
// value (for example max_parallel_jobs against the saved max_instances).
function validateGpuSettings(body: Record<string, unknown>): string | null {
  for (const [key, value] of Object.entries(body)) {
    const range = GPU_SETTING_RANGES[key];
    if (!range) return `Unknown GPU setting: ${key}`;
    if (typeof value !== "number" || !Number.isFinite(value)) return `${key} must be a number.`;
    if (value < range[0] || value > range[1]) return `${key} must be between ${range[0]} and ${range[1]}.`;
  }
  if (typeof body.max_instances === "number" && typeof body.max_parallel_jobs === "number") {
    if (body.max_parallel_jobs > body.max_instances) return "max_parallel_jobs cannot exceed max_instances.";
  }
  return null;
}

type DaemonAnswer = { ok: true; status: number; body: unknown } | { ok: false; response: Response };

// Fixed paths only: callers build them from validated ids and allow-listed
// actions, so the daemon never sees a caller-supplied path or token.
async function daemonJson(path: string, init: RequestInit = {}, timeoutMs = 10_000): Promise<DaemonAnswer> {
  let res: Response;
  try {
    res = await fetch(daemonUrl() + path, { ...init, signal: AbortSignal.timeout(timeoutMs) });
  } catch (err) {
    const detail = err instanceof Error ? err.message : String(err);
    return {
      ok: false,
      response: json({ error: GPU_MANAGER_DOWN, detail: `No answer from ${daemonUrl()}: ${detail}` }, 503),
    };
  }
  const text = await res.text();
  let body: unknown = {};
  if (text) {
    try {
      body = JSON.parse(text);
    } catch {
      body = { error: text.trim().slice(0, 500) };
    }
  }
  return { ok: true, status: res.status, body };
}

function daemonError(body: unknown, fallback: string): string {
  if (body && typeof body === "object" && !Array.isArray(body)) {
    const value = (body as { error?: unknown }).error;
    if (typeof value === "string" && value.trim()) return value.trim().slice(0, 500);
  }
  return fallback;
}

// The daemon already masks tokens; this keeps a stale or older daemon from
// leaking one through the proxy response.
function maskGpuTokens(status: Record<string, unknown>): Record<string, unknown> {
  const rows = status.instances;
  if (!Array.isArray(rows)) return status;
  return {
    ...status,
    instances: rows.map((row) => {
      if (!row || typeof row !== "object" || Array.isArray(row)) return row;
      const copy = { ...(row as Record<string, unknown>) };
      if (copy.api_token) copy.api_token = "••••";
      return copy;
    }),
  };
}

function actionRows(body: unknown): unknown[] {
  if (Array.isArray(body)) return body;
  if (body && typeof body === "object" && Array.isArray((body as { actions?: unknown }).actions)) {
    return (body as { actions: unknown[] }).actions;
  }
  return [];
}

function daemonFailure(status: number, body: unknown): Response {
  const message = daemonError(body, `GPU manager answered ${status}`);
  // 400/409 are the daemon refusing the input; anything else means the two
  // processes disagree, which the caller should see as a bad gateway.
  return json({ error: message }, status === 400 || status === 409 ? status : 502);
}

function jobDir(id: string) {
  return join(JOBS, id);
}

function readJob(id: string): Job | null {
  // Read authoritative metadata from SQLite
  const row = db.query(
    `SELECT id, created_at, status, name, engine, options, stats,
            progress, stage, phase, views, files, chat, source, error, updated_at, resumable,
            restyled, restyle_error, view_provider, hi3d_backend
     FROM jobs WHERE id = ?`,
  ).get(id) as
    | {
        id: string;
        created_at: string;
        status: string;
        name: string;
        engine: string;
        options: string;
        stats: string | null;
        progress: number;
        stage: string;
        phase: string | null;
        views: string | null;
        files: string | null;
        chat: string | null;
        source: string | null;
        error: string | null;
        updated_at: string | null;
        resumable: number;
        restyled: string | null;
        restyle_error: string | null;
        view_provider: string | null;
        hi3d_backend: string | null;
      }
    | undefined;
  if (!row) {
    // Fallback to disk for jobs not yet in DB (e.g., created before migration)
    const file = join(jobDir(id), "job.json");
    if (!existsSync(file)) return null;
    try {
      const job = JSON.parse(readFileSync(file, "utf8")) as Job;
      job.chat = readChat(id);
      if (job.status !== "done") {
        const salvaged = artifactsOnDisk(id);
        if (Object.keys(salvaged).length) job.files = { ...(job.files || {}), ...salvaged };
      }
      return job;
    } catch {
      return null;
    }
  }
  const job: Job = {
    id: row.id,
    createdAt: row.created_at,
    status: row.status as Job["status"],
    name: row.name,
    engine: row.engine,
    options: JSON.parse(row.options),
    stats: row.stats ? JSON.parse(row.stats) : undefined,
    progress: row.progress,
    stage: row.stage,
    phase: row.phase as Job["phase"],
    views: row.views ? JSON.parse(row.views) : undefined,
    files: row.files ? JSON.parse(row.files) : undefined,
    chat: row.chat ? JSON.parse(row.chat) : [],
    source: row.source ?? undefined,
    error: row.error ?? undefined,
    updatedAt: row.updated_at ?? undefined,
    resumable: row.resumable === 1,
    restyled: row.restyled ? JSON.parse(row.restyled) : undefined,
    restyleError: row.restyle_error ?? undefined,
    viewProvider: row.view_provider ?? undefined,
    hi3dBackend: (row.hi3d_backend as Hi3dGpuBackend | null) ?? undefined,
  };
  // Ensure chat is loaded (SQL may have truncated; disk has full history)
  if (!row.chat || row.chat === "[]") {
    job.chat = readChat(id);
  }
  // Salvage artifacts on disk for non-done jobs
  if (job.status !== "done") {
    const salvaged = artifactsOnDisk(id);
    if (Object.keys(salvaged).length) job.files = { ...(job.files || {}), ...salvaged };
  }
  return job;
}

function artifactsOnDisk(id: string): Record<string, string> {
  // Query SQL artifacts table first
  const rows = db.query(
    `SELECT filename FROM artifacts WHERE job_id = ?`,
  ).all(id) as Array<{ filename: string }>;
  const out: Record<string, string> = {};
  for (const row of rows) {
    out[row.filename] = row.filename;
  }
  // Fallback to disk scan for any artifacts not yet in SQL
  for (const name of ARTIFACTS) {
    if (!out[name]) {
      const p = join(jobDir(id), name);
      if (existsSync(p) && statSync(p).isFile() && statSync(p).size > 0) out[name] = name;
    }
  }
  return out;
}

function chatFile(id: string) {
  return join(jobDir(id), "chat.json");
}

function readChat(id: string): ChatMessage[] {
  try {
    const data = JSON.parse(readFileSync(chatFile(id), "utf8"));
    return Array.isArray(data) ? (data as ChatMessage[]) : [];
  } catch {
    return [];
  }
}

function writeChat(id: string, chat: ChatMessage[]) {
  const target = chatFile(id);
  try {
    writeFileSync(target + ".tmp", JSON.stringify(chat.slice(-80), null, 2));
    renameSync(target + ".tmp", target);
  } catch {}
}

function writeJob(job: Job) {
  job.updatedAt = new Date().toISOString();
  // Persist to SQLite as authoritative metadata
  db.run(
    `INSERT INTO jobs (
       id, created_at, status, name, engine, options, stats,
       progress, stage, phase, views, files, chat, source, error, updated_at, resumable,
       restyled, restyle_error, view_provider, hi3d_backend
     )
     VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
     ON CONFLICT(id) DO UPDATE SET
       status=excluded.status,
       options=excluded.options,
       stats=excluded.stats,
       progress=excluded.progress,
       stage=excluded.stage,
       phase=excluded.phase,
       views=excluded.views,
       files=excluded.files,
       chat=excluded.chat,
       source=excluded.source,
       error=excluded.error,
       updated_at=excluded.updated_at,
       resumable=excluded.resumable,
       restyled=excluded.restyled,
       restyle_error=excluded.restyle_error,
       view_provider=excluded.view_provider,
       hi3d_backend=excluded.hi3d_backend`,
    [
      job.id,
      job.createdAt,
      job.status,
      job.name,
      job.engine,
      JSON.stringify(job.options),
      job.stats ? JSON.stringify(job.stats) : null,
      job.progress ?? 0,
      job.stage ?? "",
      job.phase ?? null,
      job.views ? JSON.stringify(job.views) : null,
      job.files ? JSON.stringify(job.files) : null,
      job.chat ? JSON.stringify(job.chat.slice(-80)) : null,
      job.source ?? null,
      job.error ?? null,
      job.updatedAt,
      job.resumable ? 1 : 0,
      job.restyled ? JSON.stringify(job.restyled) : null,
      job.restyleError ?? null,
      job.viewProvider ?? null,
      job.hi3dBackend ?? null,
    ],
  );
  // Also write job.json on disk for pipeline compatibility (readJob fallback, checkpoint sidecar)
  const target = join(jobDir(job.id), "job.json");
  writeFileSync(target + ".tmp", JSON.stringify(job, null, 2));
  renameSync(target + ".tmp", target);
}

function listJobs(): Job[] {
  const rows = db.query(
    `SELECT id, created_at, status, name, engine, options, stats,
            progress, stage, phase, views, files, chat, source, error, updated_at, resumable,
            restyled, restyle_error, view_provider, hi3d_backend
     FROM jobs
     ORDER BY created_at DESC
     LIMIT 60`,
  ).all() as Array<{
    id: string;
    created_at: string;
    status: string;
    name: string;
    engine: string;
    options: string;
    stats: string | null;
    progress: number;
    stage: string;
    phase: string | null;
    views: string | null;
    files: string | null;
    chat: string | null;
    source: string | null;
    error: string | null;
    updated_at: string | null;
    resumable: number;
    restyled: string | null;
    restyle_error: string | null;
    view_provider: string | null;
    hi3d_backend: string | null;
  }>;
  return rows.map((row) => ({
    id: row.id,
    createdAt: row.created_at,
    status: row.status as Job["status"],
    name: row.name,
    engine: row.engine,
    options: JSON.parse(row.options),
    stats: row.stats ? JSON.parse(row.stats) : undefined,
    progress: row.progress,
    stage: row.stage,
    phase: row.phase as Job["phase"],
    views: row.views ? JSON.parse(row.views) : undefined,
    files: row.files ? JSON.parse(row.files) : undefined,
    chat: row.chat ? JSON.parse(row.chat) : [],
    source: row.source ?? undefined,
    error: row.error ?? undefined,
    updatedAt: row.updated_at ?? undefined,
    resumable: row.resumable === 1,
    restyled: row.restyled ? JSON.parse(row.restyled) : undefined,
    restyleError: row.restyle_error ?? undefined,
    viewProvider: row.view_provider ?? undefined,
    hi3dBackend: (row.hi3d_backend as Hi3dGpuBackend | null) ?? undefined,
  }));
}

function json(data: unknown, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "content-type": "application/json; charset=utf-8", "cache-control": "no-store" },
  });
}

function safeId(id: string) {
  return /^[a-z0-9]{6,40}$/i.test(id);
}

function hasHi3dCheckpoint(job: Job): boolean {
  // Check SQL checkpoints table first
  const row = db.query(
    `SELECT 1 FROM checkpoints WHERE job_id = ? AND stage = 'hi3d-refine' LIMIT 1`,
  ).get(job.id);
  if (row) return true;
  // Fallback to disk check for backward compat
  for (const name of ["checkpoint.json", "hi3d_refined.glb"]) {
    const file = join(jobDir(job.id), name);
    try {
      if (existsSync(file) && statSync(file).size > 0) return true;
    } catch {}
  }
  return false;
}

async function cancelRemoteHi3dJob(id: string): Promise<void> {
  // The GPU box keeps working on a job after Modefy stops listening, and its
  // worker is a single thread: one orphaned POST blocks every later job until it
  // finishes. Tell the box to stop it, using the id the box reported back.
  const box = String((readJob(id)?.stats as Record<string, unknown> | undefined)?.hi3dBoxJob || "").trim();
  const base = String(process.env.HI3D_API_URL || "").trim().replace(/\/$/, "");
  if (!box || !base) return;
  try {
    const res = await fetch(`${base}/jobs/${box}/cancel`, {
      method: "POST",
      signal: AbortSignal.timeout(15_000),
    });
    if (!res.ok) console.error(`Hi3D cancel for ${box} answered ${res.status}`);
  } catch (exc) {
    console.error(`Hi3D cancel for ${box} failed: ${exc}`);
  }
}

async function deleteKaggleKernel(id: string) {
  const meta = join(jobDir(id), "kaggle", "kernel", "kernel-metadata.json");
  if (!existsSync(meta)) return;
  let ref = "";
  try {
    ref = String(JSON.parse(readFileSync(meta, "utf8")).id || "");
  } catch {
    return;
  }
  if (!ref) return;
  try {
    const proc = Bun.spawn([KAGGLE, "kernels", "delete", ref, "-y"], {
      env: { ...process.env, KAGGLE_CONFIG_DIR: process.env.KAGGLE_CONFIG_DIR || "/var/lib/modefy/.kaggle" },
      stdout: "pipe",
      stderr: "pipe",
    });
    const [code, , stderr] = await Promise.all([
      proc.exited,
      new Response(proc.stdout).text(),
      new Response(proc.stderr).text(),
    ]);
    if (code !== 0) console.error(`Kaggle kernel delete failed for ${ref}: ${stderr.slice(-500)}`);
  } catch (exc) {
    console.error(`Kaggle kernel delete failed for ${ref}: ${exc}`);
  }
}

function contentType(path: string) {
  const ext = extname(path).toLowerCase();
  return (
    {
      ".html": "text/html; charset=utf-8",
      ".js": "text/javascript; charset=utf-8",
      ".css": "text/css; charset=utf-8",
      ".glb": "model/gltf-binary",
      ".gltf": "model/gltf+json",
      ".stl": "model/stl",
      ".obj": "text/plain; charset=utf-8",
      ".png": "image/png",
      ".jpg": "image/jpeg",
      ".jpeg": "image/jpeg",
      ".webp": "image/webp",
      ".heic": "image/heic",
      ".heif": "image/heif",
      ".avif": "image/avif",
      ".gif": "image/gif",
      ".bmp": "image/bmp",
      ".tif": "image/tiff",
      ".tiff": "image/tiff",
      ".svg": "image/svg+xml",
      ".json": "application/json",
    } as Record<string, string>
  )[ext] ?? "application/octet-stream";
}

function renderIndex() {
  const html = readFileSync(join(PUBLIC, "index.html"), "utf8");
  return new Response(html, {
    headers: { "content-type": "text/html; charset=utf-8", "cache-control": "no-cache" },
  });
}

function serveFile(path: string, download?: string) {
  if (!existsSync(path) || !statSync(path).isFile()) return json({ error: "Not found" }, 404);
  
  const ext = extname(path).toLowerCase();
  const headers: Record<string, string> = { "content-type": contentType(path) };
  
  // Cache strategy by file type
  if (/\.(html|js|css)$/i.test(path)) {
    // Versioned bundles and HTML: no-cache (must revalidate)
    headers["cache-control"] = "no-cache";
  } else if (/\.(png|jpg|jpeg|webp|avif|gif|ico)$/i.test(path)) {
    // Images: long-term cache with revalidation
    headers["cache-control"] = "public, max-age=31536000, immutable";
  } else if (/\.(glb|gltf|stl|obj|mtl)$/i.test(path)) {
    // 3D models: long-term cache (immutable content-addressable)
    headers["cache-control"] = "public, max-age=31536000, immutable";
  } else {
    // Other static assets
    headers["cache-control"] = "public, max-age=31536000, immutable";
  }
  
  if (download) headers["content-disposition"] = `attachment; filename="${download.replace(/["\\]/g, "")}"`;
  
  // Add ETag for conditional requests (based on file size + mtime)
  try {
    const st = statSync(path);
    const etag = `"${st.size}-${st.mtimeMs}"`;
    headers["etag"] = etag;
    headers["last-modified"] = st.mtime.toUTCString();
  } catch {}
  
  return new Response(Bun.file(path), { headers });
}

async function runJob(job: Job, resume = false) {
  // Registered before the first await so a running drain counts this slot.
  const now = Date.now();
  active.set(job.id, { id: job.id, proc: null, startedAt: now, lastProgressAt: now });
  const dir = jobDir(job.id);
  const phase = job.phase === "views" || job.phase === "restyle" ? job.phase : "render";
  const original = job.source || (await Array.fromAsync(new Bun.Glob("input.*").scan({ cwd: dir })))[0];
  // A restyle always starts from the original photo; a render sends the restyled one when present.
  const restyledPath = job.restyled?.image && existsSync(join(dir, job.restyled.image)) ? job.restyled.image : "";
  const source = phase === "restyle" ? original : restyledPath || original;
  if (!source || !existsSync(join(dir, source))) {
    job.status = "failed";
    job.error = "Uploaded image missing";
    writeJob(job);
    active.delete(job.id);
    void drain();
    return;
  }
  if (cancelled.has(job.id)) {
    cancelled.delete(job.id);
    job.status = "cancelled";
    job.stage = "Cancelled";
    job.resumable = phase === "render" && hasHi3dCheckpoint(job);
    writeJob(job);
    active.delete(job.id);
    void drain();
    return;
  }
  job.status = "running";
  job.progress = 3;
  job.stage = phase === "views" ? "Generating FLUX views" : phase === "restyle" ? "Restyling the source image" : "Loading model";
  // Freeze the resolved provider before the worker (and its Modal helper) start.
  job.hi3dBackend = resolveHi3dLaunchBackend(job, phase);
  writeJob(job);

  const scriptArgs = [
    PY,
    // Test seam: point the worker at a stub instead of the real pipeline.
    process.env.MODEFY_PIPELINE_SCRIPT || join(ROOT, "pipeline", "run_job.py"),
    "--dir",
    dir,
    "--image",
    join(dir, source),
    "--stage",
    phase,
    "--server-url",
    `http://127.0.0.1:${PORT}${BASE}`,
    "--job-id",
    job.id,
  ];
  if (phase === "views") scriptArgs.push("--views", (job.requestedViews || ["left", "right", "back"]).join(","));
  if (resume) scriptArgs.push("--resume");

  // Prepare job metadata for stdin
  const jobMetadata = {
    id: job.id,
    createdAt: job.createdAt,
    status: job.status,
    name: job.name,
    engine: job.engine,
    options: job.options,
    views: job.views || {},
    source: job.source,
    phase: job.phase,
    requestedViews: job.requestedViews,
    viewProvider: job.viewProvider,
    restyled: job.restyled,
    restyleError: job.restyleError,
    resumable: job.resumable,
  };
  const stdinData = JSON.stringify(jobMetadata);

  const baseUrl = `http://127.0.0.1:${PORT}${BASE}`;
  const spawnEnv: Record<string, string | undefined> = {
    ...process.env,
    PYTHONUNBUFFERED: "1",
    OMP_NUM_THREADS: "4",
    MODEFY_API_URL: baseUrl,
    MODEFY_JOB_ID: job.id,
  };
  if (job.hi3dBackend) spawnEnv.HI3D_GPU_BACKEND = job.hi3dBackend;

  const started = Date.now();
  let proc: ReturnType<typeof Bun.spawn>;
  try {
    proc = Bun.spawn(scriptArgs, {
      cwd: ROOT,
      stdin: new Blob([stdinData]),
      stdout: "pipe",
      stderr: "pipe",
      env: spawnEnv,
    });
  } catch (err) {
    job.status = "failed";
    job.stage = "Failed";
    // No worker started, so this job never became a Modal launch worth cleaning.
    job.hi3dBackend = undefined;
    job.error = `Could not start the pipeline: ${String(err)}`;
    writeJob(job);
    active.delete(job.id);
    void drain();
    return;
  }
  const cur = active.get(job.id);
  active.set(job.id, { id: job.id, proc, startedAt: cur?.startedAt ?? Date.now(), lastProgressAt: cur?.lastProgressAt ?? Date.now() });

  let stderr = "";
  const errDrain = (async () => {
    for await (const chunk of proc.stderr as ReadableStream<Uint8Array>) {
      stderr += new TextDecoder().decode(chunk);
      if (stderr.length > 200_000) stderr = stderr.slice(-100_000);
    }
  })();

  try {
    let pending = "";
    for await (const chunk of proc.stdout as ReadableStream<Uint8Array>) {
      pending += new TextDecoder().decode(chunk);
      const lines = pending.split("\n");
      pending = lines.pop() || "";
      for (const line of lines) {
        if (!line.trim()) continue;
        if (line.startsWith("@@PROGRESS ")) {
          const m = line.match(/^@@PROGRESS (\d+) (.*)$/);
          if (m) {
            job.progress = Math.max(job.progress, Math.min(99, Number(m[1])));
            job.stage = m[2] || job.stage;
            writeJob(job);
            const activeEntry = active.get(job.id);
            if (activeEntry) activeEntry.lastProgressAt = Date.now();
          }
        } else if (line.startsWith("@@VIEWS ")) {
          const payload = JSON.parse(line.slice(8));
          job.views = payload.views || {};
          job.viewProvider = payload.provider || "";
        } else if (line.startsWith("@@RESTYLE ")) {
          const payload = JSON.parse(line.slice(10));
          job.restyled = { image: payload.image, provider: payload.provider || "" };
          job.viewProvider = payload.provider || job.viewProvider;
        } else if (line.startsWith("@@RESULT ")) {
          const result = JSON.parse(line.slice(9));
          job.stats = result.stats;
          job.files = result.files;
          job.engine = result.engine ?? job.engine;
        } else if (line.startsWith("@@ERROR ")) {
          job.error = line.slice(8);
        }
      }
    }
    const code = await proc.exited;
    await errDrain;
    writeFileSync(join(dir, "pipeline.log"), stderr);
    if (cancelled.has(job.id)) {
      job.status = "cancelled";
      job.stage = "Cancelled";
      cancelled.delete(job.id);
    } else if (code === 0 && phase === "restyle") {
      job.status = "review";
      job.phase = "review";
      job.progress = 0;
      job.error = undefined;
      job.stage = job.restyled?.image ? "Review restyled image" : "Review source";
      appendChat(
        job,
        "assistant",
        job.restyled?.image
          ? "The restyled image is ready. Regenerate it with a different prompt, revert to the original photo, or confirm to send the restyled image to the engine."
          : "The restyle finished but returned no image. Try again or confirm with the original photo.",
      );
    } else if (phase === "restyle" && job.status !== "cancelled") {
      // A restyle is an optional edit: on failure stay in review with the original photo.
      const reason = job.error || stderr.trim().split("\n").slice(-6).join("\n") || `Pipeline exited ${code}`;
      job.status = "review";
      job.phase = "review";
      job.progress = 0;
      job.stage = "Review source";
      job.restyled = undefined;
      job.viewProvider = undefined;
      job.error = undefined;
      writeFileSync(join(dir, "restyle.log"), reason);
      appendChat(job, "assistant", `Restyle failed: ${reason.slice(0, 400)}. You can change the prompt and try again, or confirm to send the original photo.`);
      job.restyleError = reason.slice(0, 600);
    } else if (code === 0 && phase === "views" && job.views && Object.keys(job.views).length) {
      job.status = "review";
      job.phase = "review";
      job.progress = 0;
      job.stage = "Review views";
      job.requestedViews = undefined;
      appendChat(
        job,
        "assistant",
        "Your three angled views are ready. Check the front, left, right and back images, edit the prompt or change strength, regenerate any view that looks wrong, then confirm to run Hunyuan multiview.",
      );
    } else if (code === 0 && phase === "render" && job.files && Object.keys(job.files).length) {
      job.status = "done";
      job.progress = 100;
      job.stage = "Ready";
      job.resumable = undefined;
      appendChat(job, "assistant", "Reconstruction finished. Your STL, OBJ and GLB exports are ready to download.");
    } else if (job.status !== "cancelled") {
      const wasStalled = stalledJobs.delete(job.id);
      job.status = "failed";
      job.error = wasStalled
        ? `Pipeline stalled (no progress for ${Math.round(STALL_MS / 60000)} min)`
        : (job.error || stderr.trim().split("\n").slice(-6).join("\n") || `Pipeline exited ${code}`);
      job.stage = wasStalled ? "Stalled" : "Failed";
      // Keep finished stage artifacts reachable: a failed render can be resumed.
      job.resumable = phase === "render";
    }
  } catch (err) {
    if (phase === "restyle") {
      job.status = "review";
      job.phase = "review";
      job.progress = 0;
      job.stage = "Review source";
      job.restyled = undefined;
      job.viewProvider = undefined;
      job.restyleError = String(err).slice(0, 600);
      appendChat(job, "assistant", `Restyle failed: ${String(err).slice(0, 400)}. You can try again or confirm with the original photo.`);
    } else {
      job.status = "failed";
      job.error = String(err);
      job.stage = "Failed";
    }
    try {
      proc.kill();
    } catch {}
  }
  job.durationMs = Date.now() - started;
  writeJob(job);
  active.delete(job.id);
  void drain();
}

// Drains run one at a time: two of them must never both claim the last free
// slot. A job that fails before it settles chains another pump through its own
// drain() call, so a queue is never left waiting on a slot that already freed.
let drainChain: Promise<void> = Promise.resolve();

function drain(): Promise<void> {
  drainChain = drainChain.then(pump).catch((err) => console.error("drain failed:", err));
  return drainChain;
}

async function pump() {
  if (!queue.length) return;
  const activeJobs = [...active.keys()].map((id) => readJob(id));
  const queuedJobs = queue.map((id) => readJob(id));
  let modalPending = false;
  try {
    modalPending = [...activeJobs, ...queuedJobs].some((job) => jobIsHi3d(job) && hi3dBackendForJob(job) === "modal");
  } catch {
    modalPending = false;
  }
  const limit = modalPending ? modalMaxParallel() : await maxParallel();
  while (active.size < limit && queue.length) {
    const id = queue.shift() as string;
    const job = readJob(id);
    if (!job) continue; // the job dir vanished between queueing and now
    const resume = resuming.has(id);
    resuming.delete(id);
    runJob(job, resume).catch((e) => console.error(e));
  }
}

function parseOptions(form: FormData) {
  const num = (v: FormDataEntryValue | null, fallback: number, min: number, max: number) => {
    const n = v === null || v === "" ? NaN : Number(v);
    return Number.isFinite(n) ? Math.max(min, Math.min(max, n)) : fallback;
  };
  return {
    heightMm: num(form.get("heightMm"), 100, 20, 300),
    quality: String(form.get("quality") || "balanced"),
    rig: String(form.get("rig") || "auto"),
    base: String(form.get("base") || "on") === "on",
    stylePrompt: String(form.get("stylePrompt") || "").slice(0, 800),
    changeStrength: num(form.get("changeStrength"), 0.5, 0, 1),
    texture: String(form.get("texture") || "on") !== "off",
    portrait: String(form.get("portrait") || "off") === "on",
    comfy: (() => { const v = String(form.get("comfy") || "off"); return v !== "off"; })(),
    comfyServer: (() => { const v = String(form.get("comfy") || "off"); return v === "vast" ? "vast" : v === "local" || v === "on" ? "local" : "off"; })(),
    // Empty when the Vast URL is unset; the /api/jobs handler refuses that case.
    comfyUrl: (() => {
      const v = String(form.get("comfy") || "off");
      return v === "vast" ? (process.env.MODEFY_VAST_COMFY_URL || "").trim() : (process.env.COMFY_URL || "");
    })(),
    path: String(form.get("path") || "direct") === "multiview" ? "multiview" : "direct",
    useFlux: String(form.get("path") || "direct") === "multiview",
    detail: num(form.get("detail"), 0.6, 0.2, 2),
    engine: (() => {
      const v = String(form.get("engine") || "triposr");
      return v === "hunyuan" ? "hunyuan" : v === "hi3d" || v === "hi3d-modal" ? "hi3d" : "triposr";
    })(),
    // Per-job override: the "Hi3D v1.0 · Modal H200" engine option routes this
    // job through Modal even when the default backend is Vast or static.
    hi3dBackend: String(form.get("engine") || "") === "hi3d-modal" ? "modal" : null,
    // Hi3D-only tuning. Kept on every job so the review panel can adjust them;
    // the run_job.py Hi3D branch is the only reader.
    hi3dSteps: num(form.get("hi3dSteps"), 25, 1, 80),
    hi3dSeed: (() => {
      const raw = form.get("hi3dSeed");
      if (raw === null || raw === "") return null;
      const n = Number(raw);
      return Number.isInteger(n) ? n : null;
    })(),
    hi3dCoarseSteps: num(form.get("hi3dCoarseSteps"), 30, 1, 80),
    hi3dCoarseOctree: num(form.get("hi3dCoarseOctree"), 256, 64, 512),
    hi3dRemoveBg: String(form.get("hi3dRemoveBg") || "on") !== "off",
    hi3dTargetFaces: num(form.get("hi3dTargetFaces"), 0, 0, 5_000_000),
    hi3dScheduler: (() => { const v = String(form.get("hi3dScheduler") || "heun"); return v === "euler" ? "euler" : "heun"; })(),
    hi3dPrepare: String(form.get("hi3dPrepare") || "on") !== "off",
    hi3dFastStart: String(form.get("hi3dFastStart") || "off") === "on",
    hi3dGpu: String(form.get("hi3dGpu") || "gb10") === "5090d" ? "5090d" : "gb10",
    hi3dUpAxis: (() => { const v = String(form.get("hi3dUpAxis") || "z"); return v === "y" ? "y" : "z"; })(),
  };
}

const VIEW_NAMES = ["front", "left", "right", "back"] as const;

function appendChat(job: Job, role: ChatMessage["role"], text: string) {
  if (!job.chat) job.chat = readChat(job.id);
  job.chat.push({ role, text, at: new Date().toISOString() });
  job.chat = job.chat.slice(-80);
  writeChat(job.id, job.chat);
}

function sourceName(job: Job) {
  return job.source || "input.png";
}

function queueJob(job: Job, resume = false) {
  job.status = "queued";
  job.progress = 0;
  if (resume) resuming.add(job.id);
  // Persist before exposing the id to drain() so a concurrent pump() never reads a stale row.
  writeJob(job);
  queue.push(job.id);
  void drain();
}

function startViews(job: Job, views: string[], reason = "Queued for FLUX views") {
  job.phase = "views";
  job.requestedViews = views;
  job.stage = reason;
  job.error = undefined;
  queueJob(job);
}

function confirmJob(job: Job) {
  job.resumable = undefined;
  if (job.options.portrait) {
    job.options.engine = "hunyuan";
    job.options.useFlux = true;
    job.options.quality = "portrait";
  }
  const pathMode = String(job.options.path || "direct");
  if (pathMode === "multiview") {
    const views = job.views || {};
    const missing = ["left", "right", "back"].filter((name) => !views[name]);
    if (missing.length) throw new Error(`Regenerate the missing views first: ${missing.join(", ")}`);
    job.options.useFlux = true;
    job.options.engine = "hunyuan";
    job.engine = "Hunyuan3D 2.1";
  }
  job.phase = "render";
  job.stage = "Queued for reconstruction";
  job.error = undefined;
  queueJob(job);
}

function startResume(job: Job) {
  job.error = undefined;
  job.stage = "Queued to resume";
  job.resumable = undefined;
  queueJob(job, true);
  appendChat(job, "assistant", "Resuming from the last finished stage.");
}

function jobProviderLabel(job: Job) {
  const engine = String(job.options.engine || "").toLowerCase();
  const path = String(job.options.path || "direct");
  if (engine === "hunyuan" || job.options.portrait || path === "multiview") return "Kaggle";
  if (engine === "hi3d") {
    const backend = hi3dBackendForJob(job);
    if (backend === "modal") return `Modal ${modalGpu()}`;
    if (backend === "static") return "the configured Hi3D API";
    return "Vast GPU";
  }
  return "this host";
}

function confirmQueuedText(job: Job) {
  const provider = jobProviderLabel(job);
  if (provider === "Kaggle") {
    return "Confirmed. Queued for reconstruction - Kaggle can take 15-30 minutes. I will post the result here when it lands.";
  }
  const source = job.restyled?.image ? "using the restyled image" : "using the original photo";
  return `Confirmed. Queued for reconstruction on ${provider}, ${source}. I will post the result here when it lands.`;
}

function stageStatus(job: Job) {
  const views = job.views || {};
  const prompt = String(job.options.stylePrompt || "").trim();
  const strength = Number(job.options.changeStrength ?? 0.5);
  const output = job.options.texture === false ? "geometry only" : "textured PBR";
  if (job.status === "review") {
    if (String(job.options.path) === "multiview") {
      const names = VIEW_NAMES.filter((n) => views[n]).join(", ");
      return `You are reviewing the FLUX views (${names || "none yet"}).\nPrompt: ${prompt || "(none - the photo's own look is kept)"}\nChange strength: ${strength.toFixed(2)}. Output: ${output}.\nAsk me to regenerate a view, change the prompt or strength, switch to geometry only, or say "send it" to run Hunyuan multiview.`;
    }
    const provider = jobProviderLabel(job);
    const action =
      provider === "Kaggle"
        ? "start Kaggle"
        : provider === "this host"
          ? "run it locally"
          : `run on ${provider}`;
    return `The uploaded photo is ready for the single-image path (no FLUX). Engine: ${job.engine}. Output: ${output}.\nSay "send it" to ${action}, or ask me to switch to the three-view multiview path.`;
  }
  if (job.status === "running" || job.status === "queued") {
    return `The job is ${job.status}: ${job.stage} (${Math.round(job.progress || 0)}%). I can change the plan once it pauses for review.`;
  }
  if (job.status === "failed") {
    const why = (job.error || "unknown error").slice(0, 500);
    return job.resumable
      ? `This job stopped: ${why}. Resume it to continue from the last finished stage; the GPU work already done is kept.`
      : `This job failed: ${why}. Start a new job after adjusting the prompt or source.`;
  }
  if (job.status === "done") return "This model is finished. Download the STL, OBJ or GLB from the result bar; new jobs start from the upload panel.";
  return `Status: ${job.status} - ${job.stage}.`;
}

function commandsHelp() {
  return [
    "I can drive the creation stages. Try:",
    "- \"what's next\" / \"status\"",
    "- \"make the surface matte black\" (sets the style prompt)",
    "- \"more stylized\" / \"closer to the photo\" / \"strength 0.7\"",
    "- \"regenerate the back view\" / \"regenerate all views\"",
    "- \"use the single image instead\" / \"use multiview\"",
    "- \"make it 150 mm tall\"",
    "- \"send it\" / \"confirm\" once the images look right",
  ].join("\n");
}

function handleChat(job: Job, message: string): string {
  const text = message.trim().slice(0, 600);
  const low = text.toLowerCase();
  const review = job.status === "review";
  const currentStrength = Number(job.options.changeStrength ?? 0.5);

  if (/^(\/help|help|commands|what can you do)/.test(low)) return commandsHelp();
  if (/^(status|what'?s next|what next|where am i|what do i do|next step)\b/.test(low)) return stageStatus(job);

  if (/(\bresume\b|continue (the |this )?job|pick up where|carry on|finish (the |this )?job)/.test(low) && !review) {
    if (!job.resumable) {
      return job.status === "done"
        ? "This model is already finished; its downloads are in the result bar."
        : "This job cannot be resumed: it failed before any reusable stage finished. Start a new job.";
    }
    startResume(job);
    return "Resuming from the last finished stage. The GPU result is kept, so this skips straight to the export.";
  }

  if (!review) return stageStatus(job);

  const viewMentions = (["front", "left", "right", "back"] as const).filter((v) =>
    new RegExp(`\\b${v}\\b`).test(low),
  );
  const confirmIntent =
    /(send it|send to|confirm|approve|go ahead|looks good|looks right|start (the )?(hunyuan|kaggle|generation|reconstruction)|generate (it|the model))/.test(low) &&
    !/(regenerate|redo|retry|again)/.test(low);

  if (confirmIntent) {
    try {
      confirmJob(job);
      return confirmQueuedText(job);
    } catch (err) {
      return `I could not confirm yet: ${String(err)}`;
    }
  }

  if (/(regenerate|redo|retry|try again)/.test(low)) {
    const views = viewMentions.length ? [...viewMentions] : ["left", "right", "back"];
    job.options.path = "multiview";
    job.options.useFlux = true;
    job.options.engine = "hunyuan";
    job.engine = "Hunyuan3D 2.1";
    startViews(job, views, `Queued FLUX regeneration: ${views.join(", ")}`);
    return `Regenerating ${views.join(", ")} with FLUX. I will pause for review again when they finish.`;
  }

  const strengthMatch = low.match(/(?:strength|change|diffusion|restyle|stylize|stylise)\D{0,20}(\d{1,3})\s*%?/);
  let strength: number | null = null;
  if (strengthMatch) {
    const raw = Number(strengthMatch[1]);
    strength = raw > 1 ? raw / 100 : raw;
  } else if (/(closer to (the )?(photo|original)|less change|more faithful|minimal change|keep it like)/.test(low)) {
    strength = currentStrength - 0.15;
  } else if (/(more styl|more creative|bolder|bigger change|more different)/.test(low)) {
    strength = currentStrength + 0.15;
  }
  if (strength !== null) {
    const clamped = Math.round(Math.max(0, Math.min(1, strength)) * 100) / 100;
    job.options.changeStrength = clamped;
    return `Change strength is now ${clamped.toFixed(2)}. Regenerate the views to apply it.`;
  }

  if (/(geometry[- ]only|no texture|without texture|untextured|skip (the )?texture|no paint)/.test(low)) {
    job.options.texture = false;
    return "Output set to geometry only. Hunyuan will skip the paint stage and return the untextured mesh; the STL/OBJ are unchanged.";
  }

  if (/(textured|texture on|with texture|pbr|full texture)/.test(low)) {
    job.options.texture = true;
    return "Output set to textured PBR. The paint stage will run on the second GPU.";
  }

  const heightMatch = low.match(/(?:height|size|tall|scale)\D{0,20}(\d{2,3})\s*mm/) || low.match(/\b(\d{2,3})\s*mm\b/);
  if (heightMatch) {
    job.options.heightMm = Math.max(20, Math.min(300, Number(heightMatch[1])));
    return `Target height set to ${String(job.options.heightMm)} mm. This is applied when you confirm.`;
  }

  if (/(bypass|direct|single[- ]image|no flux|without flux|skip flux)/.test(low)) {
    job.options.path = "direct";
    job.options.useFlux = false;
    job.views = { front: sourceName(job) };
    return "Switched to the single-image path. No FLUX views will be generated; confirm to send the uploaded photo straight to the engine.";
  }

  if (/(multiview|multi[- ]view|three (angled )?views|use flux|with flux)/.test(low)) {
    job.options.path = "multiview";
    job.options.useFlux = true;
    job.options.engine = "hunyuan";
    job.engine = "Hunyuan3D 2.1";
    const missing = (["left", "right", "back"] as const).filter((v) => !job.views?.[v]);
    if (missing.length) {
      startViews(job, [...missing], "Queued for FLUX views");
      return `Switched to multiview. Generating the missing ${missing.join(", ")} view(s) now.`;
    }
    return "Switched to the three-view multiview path. The existing views will be sent after you confirm.";
  }

  const promptMatch = text.match(/^(?:prompt|style)\s*[:=-]\s*(.+)$/i);
  if (promptMatch) {
    job.options.stylePrompt = promptMatch[1].slice(0, 800);
    return `Style prompt updated. Regenerate the views to apply it, or confirm if you are happy with the current images.`;
  }

  if (/\?$/.test(text) || /^(what|why|how|when|where|who|should|can|could|do|does|is)\b/.test(low)) {
    return stageStatus(job);
  }

  job.options.stylePrompt = text.slice(0, 800);
  return `Style prompt set to \"${text.slice(0, 200)}\". Ask me to regenerate the views to apply it, or confirm to send the current images.`;
}

const server = Bun.serve({
  compression: true,
  port: PORT,
  hostname: "127.0.0.1",
  maxRequestBodySize: MAX_UPLOAD + 2 * 1024 * 1024,
  async fetch(req) {
    const res = await handleFetch(req);
    return gzipResponse(req, res);
  },
});

async function gzipResponse(req: Request, res: Response): Response {
  try {
    const ifNoneMatch = req.headers.get("if-none-match");
    const etag = res.headers.get("etag");
    if (ifNoneMatch && etag && ifNoneMatch === etag && res.status === 200) {
      return new Response(null, {
        status: 304,
        headers: { etag, "cache-control": res.headers.get("cache-control") || "no-cache" },
      });
    }
    if (!res.body || res.status !== 200) return res;
    const ct = (res.headers.get("content-type") || "").toLowerCase();
    const compressible = /text\/|javascript|json|css|svg|xml/.test(ct) && !ct.includes("image/");
    const acceptsGzip = /\bgzip\b/.test(req.headers.get("accept-encoding") || "");
    if (!compressible || !acceptsGzip || res.headers.get("content-encoding")) return res;
    const buf = await res.arrayBuffer();
    if (buf.byteLength < 1024) {
      return new Response(buf, { status: res.status, statusText: res.statusText, headers: res.headers });
    }
    const gz = Bun.gzipSync(new Uint8Array(buf));
    const out = new Headers(res.headers);
    out.set("content-encoding", "gzip");
    out.set("content-length", String(gz.byteLength));
    out.set("vary", "Accept-Encoding");
    return new Response(gz, { status: res.status, statusText: res.statusText, headers: out });
  } catch {
    return res;
  }
}

async function handleFetch(req: Request): Promise<Response> {
    const url = new URL(req.url);
    let path = decodeURIComponent(url.pathname);
    if (path === BASE) return Response.redirect(BASE + "/", 302);
    if (path.startsWith(BASE + "/")) path = path.slice(BASE.length);
    if (path === "/" || path === "") {
      if (!url.searchParams.has("v")) {
        return new Response(null, { status: 302, headers: { location: `${BASE}/?v=49`, "cache-control": "no-cache" } });
      }
      path = "/index.html";
    }

    try {
      if (path === "/healthz")
        return json({
          ok: true,
          // `active` keeps its old single-id shape for older callers and is never
          // null while a job runs; activeIds carries the full set.
          active: active.size ? (active.keys().next().value ?? null) : null,
          activeIds: [...active.keys()],
          activeCount: active.size,
          queued: queue.length,
          vast: lastSweep.at ? lastSweep : null,
        });
      if (path === "/api/vast") {
        const now = Date.now();
        if (!vastStatusCache || now - vastStatusCache.at > VAST_STATUS_TTL_MS) {
        const proc = Bun.spawn([PY, join(ROOT, "pipeline", "vast_hi3d.py"), "--status"], {
          cwd: ROOT,
          env: { ...process.env },
          stdout: "pipe",
          stderr: "pipe",
        });
        const [out] = await Promise.all([new Response(proc.stdout).text(), new Response(proc.stderr).text()]);
        await proc.exited;
        let status: Record<string, unknown> = {};
        try {
          status = JSON.parse(out);
        } catch {}
        vastStatusCache = { at: now, data: {
          configured: Boolean(status.vast_configured),
          active: active.size ? (active.keys().next().value ?? null) : null,
          activeIds: [...active.keys()],
          queued: queue.length,
          gpu: status.gpu ?? null,
          gpuLabel: status.gpu_label ?? null,
          leases: status.leases ?? [],
          state: status.state ?? {},
          actions: status.actions ?? [],
          sweep: lastSweep.at ? lastSweep : null,
        } };
        }
        return json(vastStatusCache.data);
      }
      if (path === "/api/vast/gpu-options" && req.method === "GET") {
        const now = Date.now();
        if (!gpuOptionsCache || now - gpuOptionsCache.at > GPU_OPTIONS_TTL_MS) {
          const proc = Bun.spawn([PY, join(ROOT, "pipeline", "vast_hi3d.py"), "--gpu-options"], {
            cwd: ROOT,
            env: { ...process.env },
            stdout: "pipe",
            stderr: "pipe",
          });
          const [out, err] = await Promise.all([new Response(proc.stdout).text(), new Response(proc.stderr).text()]);
          const code = await proc.exited;
          if (code !== 0) return json({ error: "Could not estimate GPU costs.", detail: (err || out).trim().slice(0, 1000) }, 500);
          try {
            gpuOptionsCache = { at: now, data: JSON.parse(out) };
          } catch {
            return json({ error: "Could not parse the GPU estimates.", detail: out.trim().slice(0, 500) }, 500);
          }
        }
        return json(gpuOptionsCache.data);
      }
      if (path === "/api/vast/stop" || path === "/api/vast/start" || path === "/api/vast/destroy") {
        if (req.method !== "POST") return json({ error: "POST required" }, 405);
        const flag = path.slice("/api/vast/".length);
        const proc = Bun.spawn([PY, join(ROOT, "pipeline", "vast_hi3d.py"), `--${flag}`], { cwd: ROOT, env: { ...process.env }, stdout: "pipe", stderr: "pipe" });
        const [out, err] = await Promise.all([new Response(proc.stdout).text(), new Response(proc.stderr).text()]);
        const code = await proc.exited;
        return json({ ok: code === 0, action: flag, output: out.trim().slice(0, 2000), error: err.trim().slice(0, 2000) }, code === 0 ? 200 : 500);
      }
      if (path === "/api/gpu/status" && req.method === "GET") {
        const [answer, actionsAnswer] = await Promise.all([
          daemonJson("/status"),
          daemonJson("/actions?limit=50"),
        ]);
        if (!answer.ok) return answer.response;
        if (answer.status >= 400) return daemonFailure(answer.status, answer.body);
        const status =
          answer.body && typeof answer.body === "object" && !Array.isArray(answer.body)
            ? (answer.body as Record<string, unknown>)
            : {};
        const actions = actionsAnswer.ok && actionsAnswer.status < 400 ? actionRows(actionsAnswer.body) : [];
        return json({
          ...maskGpuTokens(status),
          actions,
          activeIds: [...active.keys()],
          queuedIds: [...queue],
          activeCount: active.size,
          queuedCount: queue.length,
        });
      }
      if (path === "/api/gpu/settings" && req.method === "GET") {
        const answer = await daemonJson("/settings");
        if (!answer.ok) return answer.response;
        if (answer.status >= 400) return daemonFailure(answer.status, answer.body);
        return json(answer.body);
      }
      if (path === "/api/gpu/settings" && req.method === "PUT") {
        const body = (await req.json().catch(() => null)) as Record<string, unknown> | null;
        if (!body || typeof body !== "object" || Array.isArray(body)) {
          return json({ error: "Send a JSON object of GPU settings." }, 400);
        }
        const invalid = validateGpuSettings(body);
        if (invalid) return json({ error: invalid }, 400);
        const answer = await daemonJson("/settings", {
          method: "PUT",
          headers: { "content-type": "application/json" },
          body: JSON.stringify(body),
        });
        if (!answer.ok) return answer.response;
        if (answer.status >= 400) return daemonFailure(answer.status, answer.body);
        return json(answer.body);
      }
      const gpuInstanceMatch = path.match(/^\/api\/gpu\/instances\/([^/]+)\/([^/]+)$/);
      if (gpuInstanceMatch) {
        if (req.method !== "POST") return json({ error: "POST required" }, 405);
        const [, id, action] = gpuInstanceMatch;
        if (!GPU_INSTANCE_ID.test(id)) return json({ error: "Invalid GPU instance id." }, 400);
        if (!INSTANCE_ACTIONS.has(action)) return json({ error: `Unknown GPU instance action: ${action}` }, 400);
        const answer = await daemonJson(`/instances/${encodeURIComponent(id)}/${action}`, { method: "POST" });
        if (!answer.ok) return answer.response;
        if (answer.status >= 400) return daemonFailure(answer.status, answer.body);
        const payload =
          answer.body && typeof answer.body === "object" && !Array.isArray(answer.body)
            ? (answer.body as Record<string, unknown>)
            : {};
        if (payload.ok === false) {
          const message = daemonError(payload, "The GPU manager refused the action.");
          return json({ error: message }, /not found/i.test(message) ? 404 : 400);
        }
        return json(payload);
      }
      if (path === "/api/config") {
        const cf = Boolean(process.env.CLOUDFLARE_ACCOUNT_ID && process.env.CLOUDFLARE_API_TOKEN);
        const bfl = Boolean(process.env.BFL_API_KEY);
        const kaggle = Boolean(process.env.KAGGLE_API_TOKEN && process.env.KAGGLE_USERNAME);
        const weightsDir = process.env.HY3D_WEIGHTS_DIR || process.env.HUNYUAN_WEIGHTS_DIR || join(ROOT, "weights-hunyuan");
        const weightsLocal = [
          "tencent/Hunyuan3D-2.1/hunyuan3d-dit-v2-1/model.fp16.ckpt",
          "tencent/Hunyuan3D-2.1/hunyuan3d-paintpbr-v2-1/unet/diffusion_pytorch_model.bin",
          "facebook/dinov2-giant/model.safetensors",
        ].every((rel) => existsSync(join(weightsDir, rel)));
        const modalConfigured = Boolean(process.env.MODAL_TOKEN_ID && process.env.MODAL_TOKEN_SECRET);
        return json({
          flux: {
            configured: cf || bfl,
            cloudflare: cf,
            bfl,
            // FLUX 3.1 (BFL) is tried first; Cloudflare FLUX.2 is the free fallback.
            preferred: bfl ? "bfl" : cf ? "cloudflare" : null,
            model: bfl
              ? process.env.BFL_FLUX_MODEL || "flux-3.1-image"
              : cf
                ? process.env.CF_FLUX_MODEL || "@cf/black-forest-labs/flux-2-klein-9b"
                : null,
          },
          hunyuan: {
            configured: kaggle,
            user: process.env.KAGGLE_USERNAME || null,
            weightsDataset: process.env.KAGGLE_WEIGHTS_DATASET || null,
            weightsLocal,
            licenseNote: "Hunyuan3D 2.1 excludes the UK, EU and South Korea.",
          },
          hi3d: {
            configured:
              Boolean(process.env.HI3D_API_URL) ||
              (Boolean(process.env.VAST_API_KEY) && Boolean(process.env.HI3D_VAST_IMAGE)) ||
              modalConfigured,
            backend: hi3dGpuBackend(),
            apiUrl: process.env.HI3D_API_URL || null,
            vast: {
              configured: Boolean(process.env.VAST_API_KEY) && Boolean(process.env.HI3D_VAST_IMAGE),
              apiKeySet: Boolean(process.env.VAST_API_KEY),
              imageSet: Boolean(process.env.HI3D_VAST_IMAGE),
              idleSeconds: Math.max(30, Number(process.env.HI3D_VAST_IDLE_SECONDS || "300")),
            },
            modal: {
              configured: modalConfigured,
              tokenId: secretSetting("MODAL_TOKEN_ID"),
              tokenSecret: secretSetting("MODAL_TOKEN_SECRET"),
              gpu: modalGpu(),
              b300Image: modalName(process.env.MODAL_B300_IMAGE, MODAL_DEFAULT_B300_IMAGE),
              app: modalName(process.env.MODAL_APP_NAME, MODAL_DEFAULT_APP),
              image: modalName(process.env.MODAL_IMAGE_NAME, MODAL_DEFAULT_IMAGE),
              volume: modalName(process.env.MODAL_VOLUME_NAME, MODAL_DEFAULT_VOLUME),
              maxConcurrent: modalMaxParallel(),
              timeoutSeconds: modalSandboxTimeout(),
            },
            licenseNote: 'Hi3D v1.0 is geometry-only; commercial integrations must display "Powered by Hi3D 1.0".',
          },
          comfy: {
            defaultUrl: process.env.COMFY_URL || "http://127.0.0.1:8188",
            vastUrl: process.env.MODEFY_VAST_COMFY_URL || null,
            servers: [
              { id: "off", label: "Off" },
              { id: "local", label: "Local (127.0.0.1:8188)" },
              {
                id: "vast",
                label: vastComfyHost() ? `Vast.ai GPU (${vastComfyHost()})` : "Vast.ai GPU · not configured",
                configured: Boolean(process.env.MODEFY_VAST_COMFY_URL),
              },
            ],
          },
        });
      }

      if (path === "/api/settings" && req.method === "GET") return json(settingsView());

      if (path === "/api/settings" && req.method === "PUT") {
        const body = (await req.json().catch(() => null)) as Record<string, unknown> | null;
        if (!body || typeof body !== "object" || Array.isArray(body)) return json({ error: "Send a JSON object." }, 400);
        const patch: Partial<Record<SettingKey, string | null>> = {};
        const readText = (name: string): string | null | undefined => {
          if (!(name in body)) return undefined;
          const value = body[name];
          if (value === null) return null;
          if (typeof value !== "string") throw new Error(`${name} must be a string or null.`);
          return value.trim();
        };
        const setUrl = (name: string, key: SettingKey) => {
          const raw = readText(name);
          if (raw === undefined) return;
          if (!raw) {
            patch[key] = null;
            return;
          }
          let parsed: URL;
          try {
            parsed = new URL(raw);
          } catch {
            throw new Error("Enter a full URL, e.g. https://host:8080.");
          }
          if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
            throw new Error("The URL must start with http:// or https://.");
          }
          patch[key] = raw.replace(/\/+$/, "");
        };
        try {
          const apiKey = readText("vastApiKey");
          if (apiKey !== undefined) {
            if (apiKey && !/^\S{8,}$/.test(apiKey)) throw new Error("That does not look like a Vast API key.");
            patch.VAST_API_KEY = apiKey || null;
          }
          setUrl("vastComfyUrl", "MODEFY_VAST_COMFY_URL");
          setUrl("hi3dApiUrl", "HI3D_API_URL");
          const accountId = readText("cloudflareAccountId");
          if (accountId !== undefined) {
            if (!accountId) patch.CLOUDFLARE_ACCOUNT_ID = null;
            else if (!/^[0-9a-f]{32}$/i.test(accountId)) throw new Error("A Cloudflare account ID is 32 hex characters.");
            else patch.CLOUDFLARE_ACCOUNT_ID = accountId.toLowerCase();
          }
          const cfToken = readText("cloudflareApiToken");
          if (cfToken !== undefined) {
            if (!cfToken) patch.CLOUDFLARE_API_TOKEN = null;
            else if (/\s/.test(cfToken)) throw new Error("A Cloudflare API token has no spaces.");
            else if (cfToken.length < 20) throw new Error("That does not look like a Cloudflare API token.");
            else patch.CLOUDFLARE_API_TOKEN = cfToken;
          }
          const bflKey = readText("bflApiKey");
          if (bflKey !== undefined) {
            if (!bflKey) patch.BFL_API_KEY = null;
            else if (/\s/.test(bflKey)) throw new Error("A BFL API key has no spaces.");
            else if (bflKey.length < 16) throw new Error("That does not look like a BFL API key.");
            else patch.BFL_API_KEY = bflKey;
          }
          const image = readText("vastImage");
          if (image !== undefined) {
            if (!image) patch.HI3D_VAST_IMAGE = null;
            else if (/\s/.test(image)) throw new Error("An image reference cannot contain spaces.");
            else if (image.includes("://")) throw new Error("Use an image reference like ghcr.io/you/modefy-hi3d:latest, not a URL.");
            else if (image.length > 255) throw new Error("That image reference is too long.");
            else patch.HI3D_VAST_IMAGE = image;
          }
          const image5090d = readText("vastImage5090d");
          if (image5090d !== undefined) {
            if (!image5090d) patch.HI3D_VAST_IMAGE_5090D = null;
            else if (/\s/.test(image5090d)) throw new Error("An image reference cannot contain spaces.");
            else if (image5090d.includes("://")) throw new Error("Use an image reference like ghcr.io/you/modefy-hi3d:sm120, not a URL.");
            else if (image5090d.length > 255) throw new Error("That image reference is too long.");
            else patch.HI3D_VAST_IMAGE_5090D = image5090d;
          }
          const modalTokenId = readText("modalTokenId");
          if (modalTokenId !== undefined) {
            if (!modalTokenId) patch.MODAL_TOKEN_ID = null;
            else if (!/^[\x21-\x7e]{8,256}$/.test(modalTokenId)) {
              throw new Error("A Modal token ID must be 8-256 visible characters with no spaces.");
            } else patch.MODAL_TOKEN_ID = modalTokenId;
          }
          const modalTokenSecret = readText("modalTokenSecret");
          if (modalTokenSecret !== undefined) {
            if (!modalTokenSecret) patch.MODAL_TOKEN_SECRET = null;
            else if (!/^[\x21-\x7e]{8,256}$/.test(modalTokenSecret)) {
              throw new Error("A Modal token secret must be 8-256 visible characters with no spaces.");
            } else patch.MODAL_TOKEN_SECRET = modalTokenSecret;
          }
          const modalGpuRaw = readText("modalGpu");
          if (modalGpuRaw !== undefined) {
            if (!modalGpuRaw) patch.MODAL_GPU = null;
            else {
              const normalizedGpu = modalGpuRaw.toUpperCase();
              if (normalizedGpu !== "H200" && normalizedGpu !== "B300") {
                throw new Error("Modal GPU must be H200 or B300.");
              }
              patch.MODAL_GPU = normalizedGpu;
            }
          }
          const backend = readText("hi3dBackend");
          if (backend !== undefined) {
            if (!backend) patch.HI3D_GPU_BACKEND = null;
            else {
              const normalized = backend.toLowerCase();
              if (normalized !== "static" && normalized !== "vast" && normalized !== "modal") {
                throw new Error("Hi3D GPU backend must be static, vast or modal.");
              }
              patch.HI3D_GPU_BACKEND = normalized;
            }
          }
        } catch (err) {
          return json({ error: err instanceof Error ? err.message : String(err) }, 400);
        }
        if (!Object.keys(patch).length) return json({ error: "Nothing to save." }, 400);
        writeSettings(patch);
        return json(settingsView());
      }

      if (path === "/api/jobs" && req.method === "GET") return json({ jobs: listJobs() });

      if (path === "/api/jobs" && req.method === "POST") {
        const form = await req.formData();
        const file = form.get("image");
        if (!(file instanceof File) || file.size === 0) return json({ error: "Choose an image first." }, 400);
        if (file.size > MAX_UPLOAD) return json({ error: "Image must be under 20 MB." }, 413);
        const rawType = (file.type || "").toLowerCase().replace("image/jpg", "image/jpeg");
        const nameExt = (file.name || "").toLowerCase().match(/\.(png|jpe?g|webp|heic|heif|avif|gif|bmp|tiff?)$/)?.[1];
        const validType = /^image\/(png|jpeg|webp|heic|heif|avif|gif|bmp|tiff)$/.test(rawType);
        if (!validType && !((!rawType || rawType === "application/octet-stream") && nameExt)) {
          return json({ error: "Use a PNG, JPG, WebP or HEIC image." }, 415);
        }

        // Refuse before touching the disk so a rejected request leaves no job dir behind.
        const options = parseOptions(form);
        if (options.comfyServer === "vast" && !options.comfyUrl) {
          return json({ error: "The Vast ComfyUI URL is not set. Add it in Settings, or choose Off." }, 409);
        }

        const id = Date.now().toString(36) + Math.random().toString(36).slice(2, 7);
        const dir = jobDir(id);
        mkdirSync(dir, { recursive: true });
        const ext = validType
          ? rawType.includes("png")
            ? ".png"
            : rawType.includes("webp")
              ? ".webp"
              : rawType.includes("heic")
                ? ".heic"
                : rawType.includes("heif")
                  ? ".heif"
                  : rawType.includes("avif")
                    ? ".avif"
                    : rawType.includes("gif")
                      ? ".gif"
                      : rawType.includes("bmp")
                        ? ".bmp"
                        : rawType.includes("tiff")
                          ? ".tiff"
                          : ".jpg"
          : `.${nameExt}`;
        const inputRel = "input" + ext;
        await Bun.write(join(dir, inputRel), file);

        const pathMode = String(options.path);
        if (pathMode === "multiview") options.engine = "hunyuan";
        const job: Job = {
          id,
          createdAt: new Date().toISOString(),
          status: pathMode === "multiview" ? "queued" : "review",
          phase: pathMode === "multiview" ? "views" : "review",
          progress: 0,
          stage: pathMode === "multiview" ? "Queued for FLUX views" : "Review source",
          name: (form.get("name") as string) || file.name.replace(/\.[^.]+$/, "") || "Untitled",
          engine:
            options.engine === "hunyuan" ? "Hunyuan3D 2.1" : options.engine === "hi3d" ? "Hi3D v1.0" : "TripoSR",
          options,
          files: {},
          source: inputRel,
          views: pathMode === "direct" ? { front: inputRel } : {},
          chat: [],
        };
        appendChat(
          job,
          "assistant",
          pathMode === "multiview"
            ? "Generating three angled views with FLUX (left, right, back). I will pause here when they are ready so you can check the images and prompt before anything is sent to Kaggle."
            : `Photo uploaded for the single-image path - no FLUX. Review the source and settings, then confirm to send it straight to ${job.engine}. Ask me to switch to the three-view multiview path if you want a FLUX pass first.`,
        );
        writeJob(job);
        if (pathMode === "multiview") {
          queue.push(id);
          void drain();
        }
        return json({ job }, 201);
      }

      const jobMatch = path.match(/^\/api\/jobs\/([a-z0-9]+)(?:\/(.*))?$/i);
      if (jobMatch) {
        const id = jobMatch[1];
        if (!safeId(id)) return json({ error: "Bad id" }, 400);
        const rest = jobMatch[2] || "";
        const job = readJob(id);
        if (!job) return json({ error: "Job not found" }, 404);

        if (!rest && req.method === "GET") return json({ job });
        if (!rest && req.method === "DELETE") {
          const modalJob = jobUsesModal(id, job);
          // A job between leaving the queue and its "running" write is still
          // ours to cancel; deleting its dir under the starting run would
          // strand the slot it holds in active.
          if (job.status === "running" || active.has(id)) {
            cancelled.add(id);
            active.get(id)?.proc?.kill();
            job.status = "cancelled";
            job.stage = "Cancelled";
            // What the run already checkpointed stays resumable; otherwise a
            // cancelled render throws away the GPU work it paid for.
            job.resumable = job.phase === "render" && hasHi3dCheckpoint(job);
            writeJob(job);
            await deleteKaggleKernel(id);
            if (modalJob) {
              const termination = await terminateModalJob(id);
              if (!termination.ok) {
                const failure =
                  termination.status === "cleanup-failed"
                    ? `its Modal remote job folder could not be cleaned up: ${termination.error || termination.status}`
                    : `its Modal Sandbox could not be terminated: ${termination.error || termination.status}`;
                return json(
                  {
                    error: `The job is cancelled, but ${failure}`,
                    job,
                    modalTermination: termination,
                  },
                  502,
                );
              }
            } else {
              await cancelRemoteHi3dJob(id);
            }
            return json({ job });
          }
          const queuedAt = queue.indexOf(id);
          if (queuedAt >= 0) queue.splice(queuedAt, 1);
          await deleteKaggleKernel(id);
          if (modalJob) {
            const termination = await terminateModalJob(id);
            if (!termination.ok) {
              const failure =
                termination.status === "cleanup-failed"
                  ? `its Modal remote job folder could not be cleaned up: ${termination.error || termination.status}`
                  : `its Modal Sandbox could not be terminated: ${termination.error || termination.status}`;
              return json(
                {
                  error: `Cannot delete the job because ${failure}`,
                  modalTermination: termination,
                },
                502,
              );
            }
          }
          rmSync(jobDir(id), { recursive: true, force: true });
          db.run("DELETE FROM jobs WHERE id = ?", [id]);
          return json({ ok: true });
        }
        if (rest === "image") {
          const dir = jobDir(id);
          const f = job.source || (await Array.fromAsync(new Bun.Glob("input.*").scan({ cwd: dir })))[0];
          return f && existsSync(join(dir, f)) ? serveFile(join(dir, f)) : json({ error: "No image" }, 404);
        }
        if (rest.startsWith("views/")) {
          const name = basename(rest.slice(6)).replace(/\.[^.]+$/, "");
          const rel = job.views?.[name] || (name === "front" ? job.source : undefined);
          if (!rel) return json({ error: "No view" }, 404);
          return serveFile(join(jobDir(id), basename(rel)));
        }
        // Thumbnail endpoint: /api/jobs/:id/thumbnail/:name?w=200&h=200
        const thumbnailMatch = rest.match(/^thumbnail\/([a-z0-9-]+)$/i);
        if (thumbnailMatch && req.method === "GET") {
          const name = thumbnailMatch[1];
          const rel = name === "image"
            ? (job.source || (await Array.fromAsync(new Bun.Glob("input.*").scan({ cwd: jobDir(id) })))[0])
            : (job.views?.[name] || (name === "front" ? job.source : undefined) || job.files?.[name]);
          if (!rel) return json({ error: "No image for thumbnail" }, 404);
          
          const srcPath = join(jobDir(id), basename(rel));
          if (!existsSync(srcPath)) return json({ error: "Source not found" }, 404);
          
          const url = new URL(req.url);
          const w = Math.min(parseInt(url.searchParams.get("w") || "200"), 800);
          const h = Math.min(parseInt(url.searchParams.get("h") || "200"), 800);
          const format = url.searchParams.get("format") || "webp";
          const quality = Math.min(parseInt(url.searchParams.get("q") || "75"), 95);
          
          // Check for cached thumbnail
          const thumbName = `thumb-${name}-${w}x${h}.${format}`;
          const thumbPath = join(jobDir(id), thumbName);
          
          if (existsSync(thumbPath)) {
            return serveFile(thumbPath);
          }
          
          // Generate thumbnail on-demand using Pillow via Python (argv, no stdin)
          try {
            const script =
              "import sys\n" +
              "from PIL import Image\n" +
              "img = Image.open(sys.argv[1]).convert('RGB')\n" +
              "img.thumbnail((int(sys.argv[3]), int(sys.argv[4])), Image.LANCZOS)\n" +
              "img.save(sys.argv[2], format=sys.argv[5].upper(), quality=int(sys.argv[6]), method=6)\n" +
              "print('OK')\n";
            const proc = Bun.spawn([PY, "-c", script, srcPath, thumbPath, String(w), String(h), format, String(quality)], {
              cwd: ROOT,
              env: { ...process.env },
              stdout: "pipe",
              stderr: "pipe",
            });
            const [out, err] = await Promise.all([
              new Response(proc.stdout).text(),
              new Response(proc.stderr).text(),
            ]);
            await proc.exited;
            if (out.includes("OK") && existsSync(thumbPath)) {
              return serveFile(thumbPath);
            }
            console.error("Thumbnail generation failed:", err.trim().slice(0, 300));
          } catch (e) {
            console.error("Thumbnail error:", String(e).slice(0, 300));
          }
          
          // Fallback to original image
          return serveFile(srcPath);
        }
        if (rest === "restyled") {
          const rel = job.restyled?.image;
          return rel && existsSync(join(jobDir(id), basename(rel))) ? serveFile(join(jobDir(id), basename(rel))) : json({ error: "No restyled image" }, 404);
        }
        if (rest === "restyle" && req.method === "POST") {
          if (job.status !== "review") return json({ error: "Wait until the job is in review." }, 409);
          const body = (await req.json().catch(() => ({}))) as Record<string, unknown>;
          if (body.revert) {
            job.restyled = undefined;
            job.stage = "Review source";
            job.viewProvider = undefined;
            writeJob(job);
            return json({ job });
          }
          if (typeof body.prompt === "string") job.options.restylePrompt = body.prompt.slice(0, 800);
          if (body.changeStrength !== undefined) {
            const n = Number(body.changeStrength);
            if (Number.isFinite(n)) job.options.restyleStrength = Math.max(0, Math.min(1, n));
          }
          if (!String(job.options.restylePrompt || "").trim()) {
            return json({ error: "Describe what to change, e.g. remove the background and any text." }, 400);
          }
          console.log(`[restyle] job=${job.id} strength=${job.options.restyleStrength ?? "default"} prompt=${JSON.stringify(String(job.options.restylePrompt).slice(0, 160))}`);
          const cfReady = Boolean(process.env.CLOUDFLARE_ACCOUNT_ID && process.env.CLOUDFLARE_API_TOKEN);
          const bflReady = Boolean(process.env.BFL_API_KEY);
          if (!cfReady && !bflReady) {
            const hint = process.env.CLOUDFLARE_API_TOKEN && !process.env.CLOUDFLARE_ACCOUNT_ID
              ? "Cloudflare API token is saved but the Account ID is missing. Add the Account ID in Settings."
              : "Image restyling needs a FLUX provider. Add a BFL key (FLUX 3.1) in Settings, or a free Cloudflare account ID + API token.";
            return json({ error: hint }, 409);
          }
          job.phase = "restyle";
          job.restyled = undefined;
          job.restyleError = undefined;
          job.viewProvider = undefined;
          queueJob(job);
          return json({ job });
        }
        if (rest === "review" && req.method === "POST") {
          if (job.status !== "review") return json({ error: "This job is not awaiting review." }, 409);
          const body = (await req.json().catch(() => ({}))) as Record<string, unknown>;
          if (typeof body.stylePrompt === "string") job.options.stylePrompt = body.stylePrompt.slice(0, 800);
          if (body.changeStrength !== undefined) {
            const n = Number(body.changeStrength);
            if (Number.isFinite(n)) job.options.changeStrength = Math.max(0, Math.min(1, n));
          }
          if (body.path === "direct" || body.path === "multiview") job.options.path = body.path;
          if (body.texture !== undefined) job.options.texture = Boolean(body.texture);
          if (body.heightMm !== undefined) {
            const n = Number(body.heightMm);
            if (Number.isFinite(n)) job.options.heightMm = Math.max(20, Math.min(300, n));
          }
          const clampOption = (key: string, low: number, high: number) => {
            if (body[key] === undefined) return;
            const n = Number(body[key]);
            if (Number.isFinite(n)) job.options[key] = Math.max(low, Math.min(high, n));
          };
          clampOption("hi3dSteps", 1, 80);
          clampOption("hi3dCoarseSteps", 1, 80);
          clampOption("hi3dCoarseOctree", 64, 512);
          clampOption("hi3dTargetFaces", 0, 5_000_000);
          if (body.hi3dScheduler !== undefined) {
            job.options.hi3dScheduler = body.hi3dScheduler === "euler" ? "euler" : "heun";
          }
          if (body.hi3dPrepare !== undefined) job.options.hi3dPrepare = Boolean(body.hi3dPrepare);
          if (body.hi3dFastStart !== undefined) job.options.hi3dFastStart = Boolean(body.hi3dFastStart);
          if (body.hi3dGpu !== undefined) job.options.hi3dGpu = body.hi3dGpu === "5090d" ? "5090d" : "gb10";
          if (body.hi3dUpAxis !== undefined) {
            job.options.hi3dUpAxis = body.hi3dUpAxis === "y" ? "y" : "z";
          }
          if (body.hi3dSeed !== undefined) {
            if (body.hi3dSeed === null || body.hi3dSeed === "") job.options.hi3dSeed = null;
            else if (Number.isInteger(Number(body.hi3dSeed))) job.options.hi3dSeed = Number(body.hi3dSeed);
          }
          if (body.hi3dRemoveBg !== undefined) job.options.hi3dRemoveBg = Boolean(body.hi3dRemoveBg);
          writeJob(job);
          return json({ job });
        }
        if (rest === "regenerate" && req.method === "POST") {
          if (job.status !== "review") return json({ error: "Wait until the job is in review." }, 409);
          const body = (await req.json().catch(() => ({}))) as Record<string, unknown>;
          if (typeof body.stylePrompt === "string") job.options.stylePrompt = body.stylePrompt.slice(0, 800);
          if (body.changeStrength !== undefined) {
            const n = Number(body.changeStrength);
            if (Number.isFinite(n)) job.options.changeStrength = Math.max(0, Math.min(1, n));
          }
          const requested = Array.isArray(body.views)
            ? body.views.filter((v): v is string => typeof v === "string" && VIEW_NAMES.includes(v as (typeof VIEW_NAMES)[number]))
            : [];
          job.options.path = "multiview";
          job.options.useFlux = true;
          job.options.engine = "hunyuan";
          job.engine = "Hunyuan3D 2.1";
          startViews(job, requested.length ? requested : ["left", "right", "back"]);
          return json({ job });
        }
        if (rest === "confirm" && req.method === "POST") {
          if (job.status !== "review") return json({ error: "Wait until the job is in review." }, 409);
          try {
            confirmJob(job);
          } catch (err) {
            return json({ error: String(err) }, 409);
          }
          appendChat(job, "assistant", confirmQueuedText(job));
          writeJob(job);
          return json({ job });
        }
        if (rest === "resume" && req.method === "POST") {
          if (job.status === "running" || job.status === "queued") {
            return json({ error: "This job is already running." }, 409);
          }
          if (!job.resumable) {
            return json({ error: "This job has nothing to resume from - start a new job." }, 409);
          }
          startResume(job);
          return json({ job: readJob(id) || job });
        }
        if (rest === "chat" && req.method === "POST") {
          const body = (await req.json().catch(() => ({}))) as { message?: unknown };
          const message = typeof body.message === "string" ? body.message : "";
          if (!message.trim()) return json({ error: "Type a message first." }, 400);
          appendChat(job, "user", message.trim().slice(0, 600));
          const reply = handleChat(job, message);
          appendChat(job, "assistant", reply);
          if (job.status === "queued") {
            // The handler already queued this job; the worker may have moved it to running.
            return json({ reply, job: readJob(id) || job });
          }
          writeJob(job);
          return json({ reply, job });
        }
        if (rest === "preview.glb") {
          const dir = jobDir(id);
          const source = join(dir, "model.glb");
          if (!existsSync(source)) return json({ error: "No model" }, 404);
          const previewPath = join(dir, "preview.glb");
          const sourceStat = statSync(source);
          const previewStat = existsSync(previewPath) ? statSync(previewPath) : null;
          if (!previewStat || previewStat.mtimeMs < sourceStat.mtimeMs) {
            const script =
              "import os, sys, warnings\n" +
              "warnings.filterwarnings('ignore')\n" +
              "import trimesh, fast_simplification\n" +
              "src, dst, target = sys.argv[1], sys.argv[2], int(sys.argv[3])\n" +
              "m = trimesh.load(src, force='mesh')\n" +
              "tris = len(m.faces)\n" +
              "if tris > target:\n" +
              "    ratio = 1.0 - target / tris\n" +
              "    v, f = fast_simplification.simplify(m.vertices, m.faces, ratio)\n" +
              "    m = trimesh.Trimesh(vertices=v, faces=f, process=False)\n" +
              "tmp = dst + '.tmp'\n" +
              "m.export(tmp, file_type='glb')\n" +
              "os.replace(tmp, dst)\n";
            const proc = Bun.spawn([PY, "-c", script, source, previewPath, "120000"], {
              cwd: ROOT,
              env: { ...process.env },
              stdout: "pipe",
              stderr: "pipe",
            });
            const [err] = await Promise.all([new Response(proc.stderr).text(), proc.exited]);
            if (!existsSync(previewPath)) return json({ error: "Could not build the preview.", detail: err.trim().slice(0, 500) }, 500);
          }
          const st = statSync(previewPath);
          return new Response(Bun.file(previewPath), {
            headers: { "content-type": "model/gltf-binary", "cache-control": "no-cache", etag: `"${st.size}-${st.mtimeMs}"` },
          });
        }
        if (rest.startsWith("files/")) {
          const name = basename(rest.slice(6));
          const file = job.files?.[name] || name;
          return serveFile(join(jobDir(id), file), file);
        }
        if (rest === "artifacts" && req.method === "GET") {
          return json({ files: artifactsOnDisk(id) });
        }
        if (rest === "progress" && req.method === "POST") {
          const body = (await req.json().catch(() => null)) as
            | { progress?: number; stage?: string; phase?: string; message?: string; error?: string }
            | null;
          if (!body || typeof body !== "object") return json({ error: "Send a JSON object." }, 400);
          const updates: string[] = [];
          const params: unknown[] = [];
          if (typeof body.progress === "number") {
            updates.push("progress = ?");
            params.push(Math.max(0, Math.min(100, Math.floor(body.progress))));
          }
          if (typeof body.stage === "string") {
            updates.push("stage = ?");
            params.push(body.stage.slice(0, 80));
          }
          if (typeof body.phase === "string") {
            updates.push("phase = ?");
            params.push(body.phase.slice(0, 40));
          }
          if (typeof body.error === "string") {
            updates.push("error = ?");
            params.push(body.error.slice(0, 500));
          }
          if (updates.length) {
            updates.push("updated_at = ?");
            params.push(new Date().toISOString());
            params.push(id);
            db.run(`UPDATE jobs SET ${updates.join(", ")} WHERE id = ?`, params);
          }
          const activeJob = active.get(id);
          if (activeJob) {
            activeJob.lastProgressAt = Date.now();
          }
          return json({ ok: true });
        }
        // Checkpoint endpoints: /api/jobs/:id/checkpoints/:stage
        const checkpointMatch = rest.match(/^checkpoints\/([a-z0-9-]+)$/i);
        if (checkpointMatch && (req.method === "GET" || req.method === "POST")) {
          const stage = checkpointMatch[1];
          if (req.method === "GET") {
            const row = db.query(
              `SELECT key, file_path, digest, meta_json, created_at, updated_at
               FROM checkpoints WHERE job_id = ? AND stage = ?`,
            ).get(id, stage) as
              | { key: string; file_path: string; digest: string; meta_json: string | null; created_at: string; updated_at: string }
              | undefined;
            if (!row) return json({ error: "Checkpoint not found" }, 404);
            return json({
              key: row.key,
              file_path: row.file_path,
              digest: row.digest,
              meta: row.meta_json ? JSON.parse(row.meta_json) : null,
              created_at: row.created_at,
              updated_at: row.updated_at,
            });
          }
          // POST
          const body = (await req.json().catch(() => null)) as
            | { key: string; file_path: string; digest: string; meta?: Record<string, unknown> }
            | null;
          if (!body || typeof body !== "object") return json({ error: "Send a JSON object." }, 400);
          if (!body.key || !body.file_path || !body.digest) {
            return json({ error: "key, file_path, and digest are required." }, 400);
          }
          const now = new Date().toISOString();
          db.run(
            `INSERT INTO checkpoints (job_id, stage, key, file_path, digest, meta_json, created_at, updated_at)
             VALUES (?, ?, ?, ?, ?, ?, ?, ?)
             ON CONFLICT(job_id, stage, key) DO UPDATE SET
               file_path=excluded.file_path,
               digest=excluded.digest,
               meta_json=excluded.meta_json,
               updated_at=excluded.updated_at`,
            [id, stage, body.key, body.file_path, body.digest, body.meta ? JSON.stringify(body.meta) : null, now, now],
          );
          return json({ ok: true });
        }
        // Artifact endpoints: /api/jobs/:id/artifacts
        if (rest === "artifacts" && (req.method === "GET" || req.method === "POST")) {
          if (req.method === "GET") {
            const rows = db.query(
              `SELECT filename, rel_path, size_bytes, mime, stage, created_at
               FROM artifacts WHERE job_id = ? ORDER BY created_at`,
            ).all(id) as Array<{ filename: string; rel_path: string; size_bytes: number; mime: string; stage: string; created_at: string }>;
            return json({ artifacts: rows });
          }
          // POST
          const body = (await req.json().catch(() => null)) as
            | { filename: string; rel_path: string; size_bytes: number; mime: string; stage: string }
            | null;
          if (!body || typeof body !== "object") return json({ error: "Send a JSON object." }, 400);
          if (!body.filename || !body.rel_path || typeof body.size_bytes !== "number" || !body.mime || !body.stage) {
            return json({ error: "filename, rel_path, size_bytes, mime, and stage are required." }, 400);
          }
          const now = new Date().toISOString();
          db.run(
            `INSERT INTO artifacts (job_id, filename, rel_path, size_bytes, mime, stage, created_at)
             VALUES (?, ?, ?, ?, ?, ?, ?)
             ON CONFLICT(job_id, filename) DO UPDATE SET
               rel_path=excluded.rel_path,
               size_bytes=excluded.size_bytes,
               mime=excluded.mime,
               stage=excluded.stage`,
            [id, body.filename, body.rel_path, body.size_bytes, body.mime, body.stage, now],
          );
          // Also update job's files JSON for backward compat
          const job = readJob(id);
          if (job) {
            const files = { ...(job.files || {}), [body.filename]: body.rel_path };
            db.run(`UPDATE jobs SET files = ?, updated_at = ? WHERE id = ?`, [JSON.stringify(files), now, id]);
          }
          return json({ ok: true });
        }
        return json({ error: "Not found" }, 404);
      }

      if (path === "/index.html") return renderIndex();
      if (path === "/api/client-error" && req.method === "POST") {
        const body = await req.text();
        console.error("CLIENT_ERROR " + body.slice(0, 4000));
        return json({ ok: true });
      }
      if (path.startsWith("/api/")) return json({ error: "Not found" }, 404);

      const rel = normalize(path).replace(/^(\.\.(\/|\\|$))+/, "");
      const file = resolve(PUBLIC, "." + rel);
      if (!file.startsWith(PUBLIC)) return json({ error: "Forbidden" }, 403);
      if (existsSync(file) && statSync(file).isFile()) return serveFile(file);
      return renderIndex();
    } catch (err) {
      console.error(err);
      return json({ error: "Server error" }, 500);
    }
  }

const hi3dVastSweepMs = Math.max(30_000, Number(process.env.HI3D_VAST_SWEEP_MS || "60000"));
// Reap idle Vast instances. Checked each tick rather than once at boot so a key
// saved from Settings takes effect without a restart.
//
// The sweep is told whether the queue is empty: it must never stop an instance
// that a queued job is about to use, and it must never destroy one that a running
// job holds a lease on (the lease lives in the Vast state file and dies with the
// job's process, so a crashed pipeline cannot pin the GPU).
let lastSweep: { at: number; result: string } = { at: 0, result: "" };
async function sweepVast() {
  if (!(process.env.VAST_API_KEY && process.env.HI3D_VAST_IMAGE)) return;
  const idle = active.size === 0 && queue.length === 0;
  try {
    const proc = Bun.spawn([PY, join(ROOT, "pipeline", "vast_hi3d.py"), "--sweep", ...(idle ? [] : ["--queue-busy"])], {
      cwd: ROOT,
      env: { ...process.env },
      stdout: "pipe",
      stderr: "pipe",
    });
    const [out, err] = await Promise.all([new Response(proc.stdout).text(), new Response(proc.stderr).text()]);
    lastSweep = { at: Date.now(), result: (out || err).trim().slice(0, 400) };
    // A silent sweeper is how a rented GPU once billed for hours unnoticed.
    if (err.trim()) appendFileSync(join(DATA, "vast-sweep.log"), `${new Date().toISOString()} ${err.trim()}\n`);
  } catch (e) {
    lastSweep = { at: Date.now(), result: `sweep failed: ${String(e)}` };
  }
}

setInterval(() => void sweepVast(), hi3dVastSweepMs);

setInterval(() => {
  const now = Date.now();
  for (const [id, entry] of active) {
    if (now - entry.lastProgressAt > STALL_MS) {
      console.error(`[stall] Job ${id} stalled (no progress for ${Math.round((now - entry.lastProgressAt) / 1000)}s), killing`);
      stalledJobs.add(id);
      try { entry.proc?.kill(); } catch {}
      let modalJob = false;
      try {
        modalJob = jobUsesModal(id, readJob(id));
      } catch (err) {
        console.error(`[modal] cannot classify stalled job ${id}: ${err instanceof Error ? err.message : String(err)}`);
        modalJob = existsSync(join(jobDir(id), MODAL_SIDECAR));
      }
      if (modalJob) void terminateModalJob(id);
    }
  }
}, STALL_CHECK_MS);

console.log(`Modefy listening on http://127.0.0.1:${server.port}${BASE}/`);

function sdNotify(msg: string) {
  if (!process.env.NOTIFY_SOCKET) return;
  try {
    const args = msg === 'READY=1' ? ['--ready'] : msg === 'WATCHDOG=1' ? ['WATCHDOG=1'] : [`--status=${msg}`];
    Bun.spawn(['systemd-notify', ...args], { env: process.env, stdout: 'ignore', stderr: 'ignore' });
  } catch {}
}
sdNotify('READY=1');
setInterval(() => sdNotify('WATCHDOG=1'), 10_000);

