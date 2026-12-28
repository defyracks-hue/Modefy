import { afterAll, beforeAll, expect, test } from "bun:test";
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";

// Server-side Modal lifecycle tests. A fake MODAL_PY helper stands in for
// pipeline/modal_hi3d.py, a stub pipeline stands in for a parked worker, and
// the Vast box and GPU daemon are local HTTP recorders that must stay untouched.

const ROOT = join(import.meta.dir, "..");
const PYTHON = process.env.MODEFY_TEST_PYTHON || "/opt/modefy/.venv/bin/python";
const work = mkdtempSync(join(tmpdir(), "modefy-modal-cancel-"));
const fixtureGlb = join(work, "fixture.glb");
const fixturePng = join(work, "input.png");
const fakeHelper = join(work, "fake-modal-py");
const stubPipeline = join(work, "stub_pipeline.py");
const preSidecarPipeline = join(work, "pre_sidecar_pipeline.py");

let daemonUrl = "";
let daemonHits: string[] = [];
let daemonServer: ReturnType<typeof createServer>;
let boxUrl = "";
let boxHits: string[] = [];
let boxServer: ReturnType<typeof createServer>;

const FAKE_HELPER_SOURCE = `#!/usr/bin/env python3
import json, os, shutil, sys, time

argv = sys.argv[1:]
def arg(name, default=""):
    return argv[argv.index(name) + 1] if name in argv else default

cmd = argv[1] if len(argv) > 1 else ""
job_id = arg("--job-id")
job_dir = arg("--job-dir")
log = os.environ.get("FAKE_MODAL_LOG", "")
if log:
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"cmd": cmd, "jobId": job_id, "jobDir": job_dir}) + "\\n")

def safe_print(line):
    try:
        print(line, flush=True)
    except Exception:
        pass

if cmd == "terminate":
    fail_file = os.environ.get("FAKE_MODAL_TERMINATE_FAIL_FILE", "")
    cleanup_fail_file = os.environ.get("FAKE_MODAL_CLEANUP_FAIL_FILE", "")
    if fail_file and os.path.exists(fail_file):
        print("simulated Modal terminate failure", file=sys.stderr, flush=True)
        sys.exit(1)
    sidecar_path = os.path.join(job_dir, "modal-sandbox.json")
    sidecar = None
    try:
        with open(sidecar_path, encoding="utf-8") as fh:
            sidecar = json.load(fh)
    except Exception:
        sidecar = None
    cleanup = {"ok": True, "path": "hi3d-jobs/" + job_id}
    if cleanup_fail_file and os.path.exists(cleanup_fail_file):
        cleanup = {"ok": False, "path": "hi3d-jobs/" + job_id, "error": "simulated remote cleanup failure"}
    else:
        remote_root = os.environ.get("FAKE_MODAL_REMOTE_ROOT", "")
        if remote_root:
            shutil.rmtree(os.path.join(remote_root, "hi3d-jobs", job_id), ignore_errors=True)
    state = (sidecar or {}).get("state") or ""
    sandbox_id = (sidecar or {}).get("sandboxId")
    if sidecar is not None and state == "terminated":
        sidecar["cleanup"] = cleanup
        try:
            with open(sidecar_path, "w", encoding="utf-8") as fh:
                json.dump(sidecar, fh)
        except Exception:
            pass
        reason = "already-terminated"
        terminated = False
    elif sidecar is not None and sandbox_id:
        sidecar["state"] = "terminated"
        sidecar["cleanup"] = cleanup
        try:
            with open(sidecar_path, "w", encoding="utf-8") as fh:
                json.dump(sidecar, fh)
        except Exception:
            pass
        reason = "terminated"
        terminated = True
    else:
        try:
            os.makedirs(job_dir, exist_ok=True)
            with open(os.path.join(job_dir, "modal-cancel"), "w", encoding="utf-8") as fh:
                json.dump({"jobId": job_id, "reason": "terminate", "time": time.time()}, fh)
        except Exception:
            pass
        reason = "no-sidecar" if sidecar is None else "cancel-marker-written"
        terminated = False
    print(json.dumps({"jobId": job_id, "terminated": terminated, "reason": reason, "cleanup": cleanup}))
    sys.exit(1 if cleanup["ok"] is False else 0)

if cmd != "run":
    sys.exit(2)

mode = os.environ.get("FAKE_MODAL_MODE", "ok")
os.makedirs(job_dir, exist_ok=True)
sidecar_path = os.path.join(job_dir, "modal-sandbox.json")

if mode == "creating":
    with open(sidecar_path, "w", encoding="utf-8") as fh:
        json.dump({"jobId": job_id, "state": "creating", "sandboxId": None}, fh)
    cancel_log = os.environ.get("FAKE_MODAL_CANCEL_LOG", "")
    deadline = time.time() + 20
    while time.time() < deadline:
        if os.path.exists(os.path.join(job_dir, "modal-cancel")):
            if cancel_log:
                with open(cancel_log, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"event": "cancel-observed", "jobId": job_id}) + "\\n")
            with open(sidecar_path, "w", encoding="utf-8") as fh:
                json.dump({"jobId": job_id, "state": "terminated", "sandboxId": None}, fh)
            safe_print("@@ERROR Modal job cancelled before start")
            sys.exit(1)
        time.sleep(0.02)
    if cancel_log:
        with open(cancel_log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"event": "cancel-timeout", "jobId": job_id}) + "\\n")
    sys.exit(1)

sandbox_id = os.environ.get("FAKE_MODAL_SANDBOX_ID", "sb-fake-1")
with open(sidecar_path, "w", encoding="utf-8") as fh:
    json.dump({"jobId": job_id, "state": "running", "sandboxId": sandbox_id}, fh)
if mode == "slow":
    time.sleep(float(os.environ.get("FAKE_MODAL_SLEEP_SECONDS", "1.2")))
glb_dest = os.path.join(job_dir, "hi3d_refined.glb")
try:
    shutil.copyfile(os.environ["FAKE_MODAL_GLB"], glb_dest)
except Exception:
    pass
payload = {
    "glb": glb_dest,
    "id": job_id,
    "url": "modal://modefy-hi3d/sandboxes/" + sandbox_id,
    "prepare": {"watertight": True, "printReady": True, "hostClean": False},
    "scheduler": "euler",
    "sandboxId": sandbox_id,
    "reused": False,
}
safe_print("@@PROGRESS 20 Starting the Modal H200 Sandbox")
safe_print("@@PROGRESS 100 Done")
safe_print("@@RESULT " + json.dumps(payload))
with open(sidecar_path, "w", encoding="utf-8") as fh:
    json.dump({"jobId": job_id, "state": "terminated", "sandboxId": sandbox_id}, fh)
sys.exit(0)
`;

const STUB_PIPELINE_SOURCE = `import json, os, sys, time

argv = sys.argv[1:]
def arg(name, default=""):
    return argv[argv.index(name) + 1] if name in argv else default

job_dir = arg("--dir")
job_id = arg("--job-id") or os.path.basename(job_dir)
sandbox_id = os.environ.get("FAKE_PIPELINE_SANDBOX_ID", "sb-pipeline-1")
with open(os.path.join(job_dir, "stub.pid"), "w") as fh:
    fh.write(str(os.getpid()))
with open(os.path.join(job_dir, "modal-sandbox.json"), "w", encoding="utf-8") as fh:
    json.dump({"jobId": job_id, "state": "running", "sandboxId": sandbox_id}, fh)
print("@@PROGRESS 5 Stub Modal pipeline running", flush=True)
deadline = time.time() + 60
while time.time() < deadline:
    if os.path.exists(os.path.join(job_dir, "stub.finish")):
        print('@@RESULT {"stats":{"stub":true},"files":{"model.stl":"model.stl"},"engine":"Stub"}', flush=True)
        sys.exit(0)
    time.sleep(0.05)
sys.exit(0)
`;

const PRE_SIDECAR_PIPELINE_SOURCE = `import json, os, subprocess, sys, time

argv = sys.argv[1:]
def arg(name, default=""):
    return argv[argv.index(name) + 1] if name in argv else default

job_dir = arg("--dir")
job_id = arg("--job-id") or os.path.basename(job_dir)
child_code = '''
import json, os, sys, time
job_dir, job_id = sys.argv[1], sys.argv[2]
with open(os.path.join(job_dir, "pre-child.pid"), "w") as fh:
    fh.write(str(os.getpid()))
deadline = time.time() + 30
while time.time() < deadline and not os.path.exists(os.path.join(job_dir, "pre.release")):
    time.sleep(0.02)
if not os.path.exists(os.path.join(job_dir, "modal-cancel")):
    with open(os.path.join(job_dir, "modal-sandbox.json"), "w", encoding="utf-8") as fh:
        json.dump({"jobId": job_id, "state": "running", "sandboxId": "sb-leaked"}, fh)
    with open(os.path.join(job_dir, "pre-leaked"), "w") as fh:
        fh.write("leaked")
sys.exit(0)
'''
subprocess.Popen(
    [sys.executable, "-c", child_code, job_dir, job_id],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    start_new_session=True,
)
with open(os.path.join(job_dir, "pre.pid"), "w") as fh:
    fh.write(str(os.getpid()))
print("@@PROGRESS 5 Pre-sidecar runner started", flush=True)
deadline = time.time() + 60
while time.time() < deadline:
    time.sleep(0.05)
sys.exit(0)
`;

type ServerCtx = {
  proc: ReturnType<typeof Bun.spawn>;
  port: number;
  base: string;
  data: string;
  jobs: string;
  stdout: Promise<string>;
  stderr: Promise<string>;
  live: { stdout: { text: string }; stderr: { text: string } };
  logs?: { stdout: string; stderr: string };
};

function pumpStream(stream: ReadableStream<Uint8Array> | undefined, live: { text: string }): Promise<string> {
  return (async () => {
    if (!stream) return "";
    const reader = stream.getReader();
    const decoder = new TextDecoder();
    let text = "";
    try {
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        text += decoder.decode(value, { stream: true });
        live.text = text;
      }
    } catch {}
    text += decoder.decode();
    live.text = text;
    return text;
  })();
}

function cleanEnv(): Record<string, string | undefined> {
  const env: Record<string, string | undefined> = { ...process.env };
  for (const key of [
    "HI3D_GPU_BACKEND",
    "HI3D_API_URL",
    "HI3D_API_TOKEN",
    "VAST_API_KEY",
    "HI3D_VAST_IMAGE",
    "HI3D_VAST_IMAGE_5090D",
    "HI3D_GPU_POOL",
    "HI3D_GPU_DAEMON_URL",
    "HI3D_GPU_DAEMON_AUTOSTART",
    "MODAL_PY",
    "MODAL_MAX_CONCURRENT_JOBS",
    "MODAL_GPU",
    "MODAL_B300_IMAGE",
    "MODEFY_PIPELINE_SCRIPT",
    "MODEFY_STALL_INTERVAL_MS",
    "MODEFY_STALL_CHECK_MS",
    "FAKE_MODAL_LOG",
    "FAKE_MODAL_GLB",
    "FAKE_MODAL_MODE",
    "FAKE_MODAL_SANDBOX_ID",
    "FAKE_MODAL_CANCEL_LOG",
    "FAKE_PIPELINE_SANDBOX_ID",
    "FAKE_MODAL_SLEEP_SECONDS",
    "FAKE_MODAL_TERMINATE_FAIL_FILE",
    "FAKE_MODAL_CLEANUP_FAIL_FILE",
    "FAKE_MODAL_REMOTE_ROOT",
    "MODEFY_MODAL_KEEPALIVE_SECONDS",
  ]) {
    delete env[key];
  }
  return env;
}

async function startServer(dataDir: string, extra: Record<string, string> = {}): Promise<ServerCtx> {
  const port = 42000 + Math.floor(Math.random() * 5000);
  const env = {
    ...cleanEnv(),
    PORT: String(port),
    MODEFY_DATA: dataDir,
    MODEFY_PYTHON: PYTHON,
    HI3D_GPU_BACKEND: "modal",
    MODAL_PY: fakeHelper,
    FAKE_MODAL_GLB: fixtureGlb,
    ...extra,
  };
  const proc = Bun.spawn([process.execPath, "run", join(ROOT, "server.ts")], {
    env,
    stdout: "pipe",
    stderr: "pipe",
  });
  const live = { stdout: { text: "" }, stderr: { text: "" } };
  const stdout = pumpStream(proc.stdout, live.stdout);
  const stderr = pumpStream(proc.stderr, live.stderr);
  const base = `http://127.0.0.1:${port}/Modefy`;
  for (let i = 0; i < 200; i++) {
    try {
      if ((await fetch(base + "/healthz")).ok) {
        return {
          proc,
          port,
          base,
          data: dataDir,
          jobs: join(dataDir, "jobs"),
          stdout,
          stderr,
          live,
        };
      }
    } catch {}
    await Bun.sleep(50);
  }
  proc.kill();
  throw new Error("server did not start on " + port);
}

async function stopServer(srv: ServerCtx) {
  try {
    srv.proc.kill();
  } catch {}
  const done = await Promise.race([
    srv.proc.exited.then(() => true),
    Bun.sleep(2_000).then(() => false),
  ]);
  if (!done) {
    try {
      srv.proc.kill("SIGKILL");
    } catch {}
  }
  if (!srv.logs) {
    const [stdout, stderr] = await Promise.all([srv.stdout, srv.stderr]);
    srv.logs = { stdout, stderr };
  }
}

async function waitFor<T>(
  label: string,
  fn: () => Promise<T> | T,
  timeoutMs = 15_000,
): Promise<T> {
  const deadline = Date.now() + timeoutMs;
  let last: unknown = null;
  while (Date.now() < deadline) {
    try {
      const value = await fn();
      if (value) return value;
      last = value;
    } catch (err) {
      last = err;
    }
    await Bun.sleep(25);
  }
  throw new Error(`timed out waiting for ${label} (last: ${String(last)})`);
}

function readLines(path: string): any[] {
  if (!path || !existsSync(path)) return [];
  try {
    return readFileSync(path, "utf8")
      .split("\n")
      .filter((line) => line.trim())
      .map((line) => JSON.parse(line));
  } catch {
    return [];
  }
}

function callsWith(log: string, cmd: string): any[] {
  return readLines(log).filter((entry) => entry.cmd === cmd);
}

function alive(pid: number): boolean {
  try {
    process.kill(pid, 0);
    return true;
  } catch {
    return false;
  }
}

function killPid(pid: number) {
  if (!Number.isInteger(pid) || pid <= 0) return;
  try {
    process.kill(pid, "SIGKILL");
  } catch {}
}

function killStubPids(jobsDir: string) {
  if (!existsSync(jobsDir)) return;
  for (const entry of readdirSync(jobsDir)) {
    const file = join(jobsDir, entry, "stub.pid");
    if (!existsSync(file)) continue;
    try {
      killPid(Number(readFileSync(file, "utf8").trim()));
    } catch {}
  }
}

function killJobPids(jobsDir: string, id: string, names: string[]) {
  for (const name of names) {
    const file = join(jobsDir, id, name);
    if (!existsSync(file)) continue;
    try {
      killPid(Number(readFileSync(file, "utf8").trim()));
    } catch {}
  }
}

async function stubPid(jobsDir: string, id: string): Promise<number> {
  return waitFor(`stub pid for ${id}`, () => {
    const file = join(jobsDir, id, "stub.pid");
    if (!existsSync(file)) return null;
    const pid = Number(readFileSync(file, "utf8").trim());
    return Number.isInteger(pid) && pid > 0 && alive(pid) ? pid : null;
  });
}

async function uploadJob(base: string, fields: Record<string, string>) {
  const form = new FormData();
  form.append("image", new File([new Uint8Array(readFileSync(fixturePng))], "input.png", { type: "image/png" }));
  for (const [key, value] of Object.entries(fields)) form.append(key, value);
  const res = await fetch(base + "/api/jobs", { method: "POST", body: form });
  if (res.status !== 201) throw new Error(`upload answered ${res.status}: ${await res.text()}`);
  const body = (await res.json()) as { job: { id: string; status: string } };
  return body.job;
}

async function confirmJob(base: string, id: string) {
  const res = await fetch(`${base}/api/jobs/${id}/confirm`, { method: "POST" });
  if (res.status !== 200) throw new Error(`confirm ${id} answered ${res.status}: ${await res.text()}`);
}

async function jobOf(base: string, id: string) {
  const res = await fetch(`${base}/api/jobs/${id}`);
  if (!res.ok) return null;
  return ((await res.json()) as { job: any }).job;
}

const HI3D_FIELDS = {
  engine: "hi3d",
  path: "direct",
  quality: "draft",
  texture: "off",
  base: "off",
  rig: "none",
  heightMm: "60",
};

function seedJob(dataDir: string, id: string, job: Record<string, unknown> = {}) {
  const dir = join(dataDir, "jobs", id);
  mkdirSync(dir, { recursive: true });
  writeFileSync(join(dir, "input.png"), readFileSync(fixturePng));
  writeFileSync(
    join(dir, "job.json"),
    JSON.stringify({
      id,
      createdAt: new Date().toISOString(),
      status: "review",
      phase: "review",
      progress: 0,
      stage: "Review source",
      name: id,
      engine: "Hi3D v1.0",
      options: { engine: "hi3d", path: "direct", quality: "draft", heightMm: 60, texture: false, base: false, rig: "none" },
      source: "input.png",
      files: {},
      ...job,
    }),
  );
}

beforeAll(async () => {
  const script = [
    "import sys",
    "import trimesh",
    "from PIL import Image",
    "trimesh.creation.icosphere(subdivisions=2, radius=0.6).export(sys.argv[1])",
    "Image.new('RGB', (48, 48), (30, 90, 160)).save(sys.argv[2])",
  ].join("\n");
  const proc = Bun.spawn([PYTHON, "-c", script, fixtureGlb, fixturePng], { stdout: "pipe", stderr: "pipe" });
  const [code, err] = await Promise.all([proc.exited, new Response(proc.stderr).text()]);
  if (code !== 0) throw new Error("fixture generation failed: " + err);
  writeFileSync(fakeHelper, FAKE_HELPER_SOURCE);
  chmodSync(fakeHelper, 0o755);
  writeFileSync(stubPipeline, STUB_PIPELINE_SOURCE);
  writeFileSync(preSidecarPipeline, PRE_SIDECAR_PIPELINE_SOURCE);

  const dp = 40000 + Math.floor(Math.random() * 1000);
  daemonServer = createServer((req, res) => {
    daemonHits.push(req.method + " " + req.url);
    if (req.method === "GET" && req.url === "/settings") {
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify({ max_parallel_jobs: 8, max_instances: 8 }));
      return;
    }
    res.writeHead(404, { "content-type": "application/json" });
    res.end("{}");
  });
  await new Promise<void>((resolve) => daemonServer.listen(dp, "127.0.0.1", resolve));
  daemonUrl = "http://127.0.0.1:" + dp;

  const bp = 41000 + Math.floor(Math.random() * 1000);
  boxServer = createServer((req, res) => {
    boxHits.push(req.method + " " + req.url);
    res.writeHead(200, { "content-type": "application/json" });
    res.end(JSON.stringify({ ok: true }));
  });
  await new Promise<void>((resolve) => boxServer.listen(bp, "127.0.0.1", resolve));
  boxUrl = "http://127.0.0.1:" + bp;
}, 60_000);

afterAll(async () => {
  await new Promise<void>((resolve) => daemonServer.close(() => resolve()));
  await new Promise<void>((resolve) => boxServer.close(() => resolve()));
  try {
    rmSync(work, { recursive: true, force: true });
  } catch {}
});

test(
  "a review Hi3D job starts no Sandbox; confirm runs exactly one and finishes with a prepare report",
  async () => {
    const data = mkdtempSync(join(work, "happy-"));
    const log = join(work, "happy.log");
    const daemonBefore = daemonHits.length;
    const boxBefore = boxHits.length;
    const srv = await startServer(data, {
      FAKE_MODAL_LOG: log,
      FAKE_MODAL_MODE: "ok",
      FAKE_MODAL_SANDBOX_ID: "sb-happy-1",
      HI3D_GPU_DAEMON_URL: daemonUrl,
      HI3D_API_URL: boxUrl,
    });
    try {
      const created = await uploadJob(srv.base, HI3D_FIELDS);
      expect(created.status).toBe("review");
      await Bun.sleep(300);
      expect(callsWith(log, "run").length).toBe(0);
      expect(existsSync(join(srv.jobs, created.id, "modal-sandbox.json"))).toBe(false);

      await confirmJob(srv.base, created.id);
      const done = await waitFor(
        "job done",
        async () => {
          const job = await jobOf(srv.base, created.id);
          return job && job.status === "done" ? job : null;
        },
        30_000,
      );
      expect(done.stats?.gpuPrepare?.printReady).toBe(true);
      expect(done.stats?.gpuPrepare?.watertight).toBe(true);
      expect(String(done.stats?.hi3d)).toStartWith("modal://");
      expect(done.files?.["model.glb"]).toBe("model.glb");
      expect(done.files?.["model.stl"]).toBe("model.stl");
      expect(callsWith(log, "run").length).toBe(1);
      expect(callsWith(log, "run")[0].jobId).toBe(created.id);
      expect(daemonHits.length).toBe(daemonBefore);
      expect(boxHits.length).toBe(boxBefore);
      const modelRes = await fetch(`${srv.base}/api/jobs/${created.id}/files/model.glb`);
      expect(modelRes.status).toBe(200);
      expect((await modelRes.arrayBuffer()).byteLength).toBeGreaterThan(0);
    } finally {
      await stopServer(srv);
      killStubPids(srv.jobs);
    }
  },
  60_000,
);

test(
  "a Modal job fails actionably when MODAL_PY is missing and never calls Vast",
  async () => {
    const data = mkdtempSync(join(work, "missing-py-"));
    const log = join(work, "missing-py.log");
    const daemonBefore = daemonHits.length;
    const boxBefore = boxHits.length;
    const srv = await startServer(data, {
      MODAL_PY: join(work, "no-such-modal-python"),
      FAKE_MODAL_LOG: log,
      FAKE_MODAL_GLB: fixtureGlb,
      HI3D_GPU_DAEMON_URL: daemonUrl,
      HI3D_API_URL: boxUrl,
    });
    try {
      const created = await uploadJob(srv.base, HI3D_FIELDS);
      await confirmJob(srv.base, created.id);
      const failed = await waitFor(
        "job failed",
        async () => {
          const job = await jobOf(srv.base, created.id);
          return job && job.status === "failed" ? job : null;
        },
        20_000,
      );
      expect(String(failed.error)).toContain("MODAL_PY");
      expect(String(failed.error)).toContain("install.sh");
      expect(existsSync(join(srv.jobs, created.id, "model.stl"))).toBe(false);
      expect(existsSync(join(srv.jobs, created.id, "modal-sandbox.json"))).toBe(false);
      expect(callsWith(log, "run").length).toBe(0);
      expect(daemonHits.length).toBe(daemonBefore);
      expect(boxHits.length).toBe(boxBefore);
    } finally {
      await stopServer(srv);
      killStubPids(srv.jobs);
    }
  },
  40_000,
);

test(
  "DELETE terminates a running Modal Sandbox exactly once and skips the legacy Vast cancel path",
  async () => {
    const data = mkdtempSync(join(work, "delete-"));
    const id = "modaldel1";
    seedJob(data, id, { stats: { hi3dBoxJob: "legacybox42" } });
    const log = join(work, "delete.log");
    const remoteRoot = join(work, "delete-remote");
    const remoteDir = join(remoteRoot, "hi3d-jobs", id);
    mkdirSync(remoteDir, { recursive: true });
    writeFileSync(join(remoteDir, "result.json"), "{}");
    const srv = await startServer(data, {
      MODEFY_PIPELINE_SCRIPT: stubPipeline,
      FAKE_MODAL_LOG: log,
      FAKE_MODAL_REMOTE_ROOT: remoteRoot,
      FAKE_PIPELINE_SANDBOX_ID: "sb-delete-1",
      HI3D_GPU_DAEMON_URL: daemonUrl,
      HI3D_API_URL: boxUrl,
    });
    let pid = 0;
    try {
      await confirmJob(srv.base, id);
      pid = await stubPid(srv.jobs, id);
      await waitFor("job running", async () => (await jobOf(srv.base, id))?.status === "running");
      await waitFor("sidecar", () => existsSync(join(srv.jobs, id, "modal-sandbox.json")));
      const boxBefore = boxHits.length;

      const res = await fetch(`${srv.base}/api/jobs/${id}`, { method: "DELETE" });
      expect(res.status).toBe(200);
      const body = (await res.json()) as { job?: { status?: string } };
      expect(body.job?.status).toBe("cancelled");
      await waitFor("terminate call", () => callsWith(log, "terminate").length === 1);
      expect(callsWith(log, "terminate").length).toBe(1);
      expect(callsWith(log, "terminate")[0].jobId).toBe(id);
      const sidecar = JSON.parse(readFileSync(join(srv.jobs, id, "modal-sandbox.json"), "utf8"));
      expect(sidecar.state).toBe("terminated");
      expect(sidecar.cleanup?.ok).toBe(true);
      expect(existsSync(remoteDir)).toBe(false);
      expect(boxHits.length).toBe(boxBefore);

      const again = await fetch(`${srv.base}/api/jobs/${id}`, { method: "DELETE" });
      expect(again.status).toBe(200);
      await Bun.sleep(250);
      expect(callsWith(log, "terminate").length).toBe(1);
      expect(alive(pid)).toBe(false);
    } finally {
      await stopServer(srv);
      if (pid) killPid(pid);
      killStubPids(srv.jobs);
    }
  },
  40_000,
);

test(
  "DELETE reports a Modal termination failure and keeps the job cancelled",
  async () => {
    const data = mkdtempSync(join(work, "delete-fail-"));
    const id = "modaldelfail1";
    seedJob(data, id);
    const log = join(work, "delete-fail.log");
    const failFlag = join(work, "delete-fail-flag");
    writeFileSync(failFlag, "fail");
    const srv = await startServer(data, {
      MODEFY_PIPELINE_SCRIPT: stubPipeline,
      FAKE_MODAL_LOG: log,
      FAKE_MODAL_TERMINATE_FAIL_FILE: failFlag,
      FAKE_PIPELINE_SANDBOX_ID: "sb-delete-fail",
      HI3D_GPU_DAEMON_URL: daemonUrl,
      HI3D_API_URL: boxUrl,
    });
    let pid = 0;
    try {
      await confirmJob(srv.base, id);
      pid = await stubPid(srv.jobs, id);
      await waitFor("job running", async () => (await jobOf(srv.base, id))?.status === "running");
      await waitFor("running sidecar", () => {
        try {
          return JSON.parse(readFileSync(join(srv.jobs, id, "modal-sandbox.json"), "utf8")).state === "running";
        } catch {
          return false;
        }
      });

      const res = await fetch(`${srv.base}/api/jobs/${id}`, { method: "DELETE" });
      expect(res.status).toBe(502);
      const body = (await res.json()) as {
        error?: string;
        job?: { status?: string };
        modalTermination?: { ok?: boolean; status?: string };
      };
      expect(String(body.error)).toContain("Modal Sandbox could not be terminated");
      expect(String(body.error)).toContain("simulated Modal terminate failure");
      expect(body.job?.status).toBe("cancelled");
      expect(body.modalTermination?.ok).toBe(false);
      expect((await jobOf(srv.base, id))?.status).toBe("cancelled");
      const sidecar = JSON.parse(readFileSync(join(srv.jobs, id, "modal-sandbox.json"), "utf8"));
      expect(sidecar.state).toBe("running");
      expect(callsWith(log, "terminate").length).toBe(1);

      rmSync(failFlag, { force: true });
      const retry = await fetch(`${srv.base}/api/jobs/${id}`, { method: "DELETE" });
      expect(retry.status).toBe(200);
      await waitFor("second terminate", () => callsWith(log, "terminate").length === 2);
      const retryBody = (await retry.json()) as { ok?: boolean; job?: { status?: string } };
      expect(retryBody.ok === true || retryBody.job?.status === "cancelled").toBe(true);
    } finally {
      await stopServer(srv);
      if (pid) killPid(pid);
      killStubPids(srv.jobs);
    }
  },
  40_000,
);

test(
  "DELETE surfaces a Modal remote cleanup failure and retries after it clears",
  async () => {
    const data = mkdtempSync(join(work, "cleanup-fail-"));
    const id = "modalcleanfail1";
    seedJob(data, id);
    const log = join(work, "cleanup-fail.log");
    const cleanupFlag = join(work, "cleanup-fail-flag");
    writeFileSync(cleanupFlag, "fail");
    const remoteRoot = join(work, "cleanup-fail-remote");
    const remoteDir = join(remoteRoot, "hi3d-jobs", id);
    mkdirSync(remoteDir, { recursive: true });
    writeFileSync(join(remoteDir, "result.json"), "{}");
    const srv = await startServer(data, {
      MODEFY_PIPELINE_SCRIPT: stubPipeline,
      FAKE_MODAL_LOG: log,
      FAKE_MODAL_CLEANUP_FAIL_FILE: cleanupFlag,
      FAKE_MODAL_REMOTE_ROOT: remoteRoot,
      FAKE_PIPELINE_SANDBOX_ID: "sb-cleanup-fail",
      HI3D_GPU_DAEMON_URL: daemonUrl,
      HI3D_API_URL: boxUrl,
    });
    let pid = 0;
    try {
      await confirmJob(srv.base, id);
      pid = await stubPid(srv.jobs, id);
      await waitFor("job running", async () => (await jobOf(srv.base, id))?.status === "running");
      await waitFor("running sidecar", () => {
        try {
          return JSON.parse(readFileSync(join(srv.jobs, id, "modal-sandbox.json"), "utf8")).state === "running";
        } catch {
          return false;
        }
      });

      const res = await fetch(`${srv.base}/api/jobs/${id}`, { method: "DELETE" });
      expect(res.status).toBe(502);
      const body = (await res.json()) as {
        error?: string;
        job?: { status?: string };
        modalTermination?: { ok?: boolean; status?: string; error?: string };
      };
      expect(String(body.error)).toContain("remote job folder could not be cleaned up");
      expect(String(body.error)).toContain("simulated remote cleanup failure");
      expect(body.job?.status).toBe("cancelled");
      expect(body.modalTermination?.ok).toBe(false);
      expect(body.modalTermination?.status).toBe("cleanup-failed");
      expect(existsSync(remoteDir)).toBe(true);
      const sidecar = JSON.parse(readFileSync(join(srv.jobs, id, "modal-sandbox.json"), "utf8"));
      expect(sidecar.state).toBe("terminated");
      expect(sidecar.cleanup?.ok).toBe(false);
      expect(callsWith(log, "terminate").length).toBe(1);
      expect(existsSync(join(srv.jobs, id, "modal-sandbox.json"))).toBe(true);

      await waitFor("stub stopped", () => !alive(pid), 3_000);
      await waitFor("active slot freed", async () => {
        const health = (await (await fetch(srv.base + "/healthz")).json()) as { activeIds?: string[] };
        return !(health.activeIds || []).includes(id);
      });
      rmSync(cleanupFlag, { force: true });
      const retry = await fetch(`${srv.base}/api/jobs/${id}`, { method: "DELETE" });
      expect(retry.status).toBe(200);
      expect(existsSync(remoteDir)).toBe(false);
      expect(callsWith(log, "terminate").length).toBe(2);
      expect(existsSync(join(srv.jobs, id, "modal-sandbox.json"))).toBe(false);
    } finally {
      await stopServer(srv);
      if (pid) killPid(pid);
      killStubPids(srv.jobs);
    }
  },
  40_000,
);

test(
  "DELETE refuses to delete a job when MODAL_PY cannot terminate its Modal Sandbox",
  async () => {
    const data = mkdtempSync(join(work, "delete-badpy-"));
    const id = "modaldelbadpy";
    seedJob(data, id);
    const log = join(work, "delete-badpy.log");
    const srv = await startServer(data, {
      MODEFY_PIPELINE_SCRIPT: stubPipeline,
      MODAL_PY: join(work, "missing-modal-python-for-terminate"),
      FAKE_MODAL_LOG: log,
      FAKE_PIPELINE_SANDBOX_ID: "sb-delete-badpy",
    });
    let pid = 0;
    try {
      await confirmJob(srv.base, id);
      pid = await stubPid(srv.jobs, id);
      await waitFor("job running", async () => (await jobOf(srv.base, id))?.status === "running");
      await waitFor("sidecar", () => existsSync(join(srv.jobs, id, "modal-sandbox.json")));

      const res = await fetch(`${srv.base}/api/jobs/${id}`, { method: "DELETE" });
      expect(res.status).toBe(502);
      const body = (await res.json()) as {
        error?: string;
        job?: { status?: string };
        modalTermination?: { ok?: boolean; error?: string };
      };
      expect(String(body.error)).toContain("Modal Sandbox could not be terminated");
      expect(String(body.error)).toContain("Could not start Modal terminate");
      expect(body.job?.status).toBe("cancelled");
      expect(body.modalTermination?.ok).toBe(false);
      expect((await jobOf(srv.base, id))?.status).toBe("cancelled");
      const sidecar = JSON.parse(readFileSync(join(srv.jobs, id, "modal-sandbox.json"), "utf8"));
      expect(sidecar.state).toBe("running");

      const retry = await fetch(`${srv.base}/api/jobs/${id}`, { method: "DELETE" });
      expect(retry.status).toBe(502);
      expect(existsSync(join(srv.jobs, id, "modal-sandbox.json"))).toBe(true);
    } finally {
      await stopServer(srv);
      if (pid) killPid(pid);
      killStubPids(srv.jobs);
    }
  },
  40_000,
);

test(
  "DELETE before the sidecar exists writes modal-cancel, invokes the helper and prevents a leaked Sandbox",
  async () => {
    const data = mkdtempSync(join(work, "pre-sidecar-"));
    const log = join(work, "pre-sidecar.log");
    const remoteRoot = join(work, "pre-sidecar-remote");
    const srv = await startServer(data, {
      MODEFY_PIPELINE_SCRIPT: preSidecarPipeline,
      FAKE_MODAL_LOG: log,
      FAKE_MODAL_REMOTE_ROOT: remoteRoot,
      HI3D_GPU_DAEMON_URL: daemonUrl,
      HI3D_API_URL: boxUrl,
    });
    let childPid = 0;
    let id = "";
    try {
      const created = await uploadJob(srv.base, HI3D_FIELDS);
      id = created.id;
      await confirmJob(srv.base, id);
      await waitFor("job running", async () => (await jobOf(srv.base, id))?.status === "running");
      childPid = await waitFor("pre-sidecar child pid", () => {
        const file = join(srv.jobs, id, "pre-child.pid");
        if (!existsSync(file)) return null;
        const pid = Number(readFileSync(file, "utf8").trim());
        return Number.isInteger(pid) && pid > 0 && alive(pid) ? pid : null;
      });
      expect(existsSync(join(srv.jobs, id, "modal-sandbox.json"))).toBe(false);
      const remoteDir = join(remoteRoot, "hi3d-jobs", id);
      mkdirSync(remoteDir, { recursive: true });
      writeFileSync(join(remoteDir, "input.png"), "stale-input");

      const res = await fetch(`${srv.base}/api/jobs/${id}`, { method: "DELETE" });
      expect(res.status).toBe(200);
      const body = (await res.json()) as { job?: { status?: string } };
      expect(body.job?.status).toBe("cancelled");
      expect(existsSync(join(srv.jobs, id, "modal-cancel"))).toBe(true);
      expect(callsWith(log, "terminate").length).toBe(1);
      expect(callsWith(log, "terminate")[0].jobId).toBe(id);
      expect(existsSync(remoteDir)).toBe(false);
      expect(existsSync(join(srv.jobs, id, "modal-sandbox.json"))).toBe(false);

      writeFileSync(join(srv.jobs, id, "pre.release"), "go");
      await waitFor("pre-sidecar child exited", () => !alive(childPid), 5_000);
      expect(existsSync(join(srv.jobs, id, "modal-sandbox.json"))).toBe(false);
      expect(existsSync(join(srv.jobs, id, "pre-leaked"))).toBe(false);
    } finally {
      await stopServer(srv);
      if (childPid) killPid(childPid);
      if (id) killJobPids(srv.jobs, id, ["pre.pid", "pre-child.pid"]);
      killStubPids(srv.jobs);
    }
  },
  40_000,
);

test(
  "DELETE before the sidecar exists fails closed when helper cleanup fails",
  async () => {
    const data = mkdtempSync(join(work, "pre-sidecar-cleanup-fail-"));
    const id = "modalpreclean1";
    // A launched Modal job records its provider before the helper writes a sidecar.
    seedJob(data, id, { hi3dBackend: "modal" });
    const log = join(work, "pre-sidecar-cleanup-fail.log");
    const cleanupFlag = join(work, "pre-sidecar-cleanup-fail-flag");
    writeFileSync(cleanupFlag, "fail");
    const srv = await startServer(data, {
      FAKE_MODAL_LOG: log,
      FAKE_MODAL_CLEANUP_FAIL_FILE: cleanupFlag,
      HI3D_GPU_DAEMON_URL: daemonUrl,
      HI3D_API_URL: boxUrl,
    });
    try {
      const res = await fetch(`${srv.base}/api/jobs/${id}`, { method: "DELETE" });
      expect(res.status).toBe(502);
      const body = (await res.json()) as {
        error?: string;
        modalTermination?: { ok?: boolean; status?: string; error?: string };
      };
      expect(String(body.error)).toContain("Modal remote job folder could not be cleaned up");
      expect(String(body.error)).toContain("simulated remote cleanup failure");
      expect(body.modalTermination?.ok).toBe(false);
      expect(body.modalTermination?.status).toBe("cleanup-failed");
      expect(existsSync(join(srv.jobs, id, "modal-cancel"))).toBe(true);
      expect(callsWith(log, "terminate").length).toBe(1);
      expect((await jobOf(srv.base, id))?.status).toBe("review");
    } finally {
      await stopServer(srv);
      killStubPids(srv.jobs);
    }
  },
  30_000,
);

test(
  "cancel during create writes modal-cancel, invokes the helper and the runner terminates once",
  async () => {
    const data = mkdtempSync(join(work, "creating-"));
    const log = join(work, "creating.log");
    const cancelLog = join(work, "creating-cancel.log");
    const srv = await startServer(data, {
      FAKE_MODAL_LOG: log,
      FAKE_MODAL_MODE: "creating",
      FAKE_MODAL_CANCEL_LOG: cancelLog,
      HI3D_GPU_DAEMON_URL: daemonUrl,
      HI3D_API_URL: boxUrl,
    });
    try {
      const created = await uploadJob(srv.base, HI3D_FIELDS);
      await confirmJob(srv.base, created.id);
      await waitFor(
        "creating sidecar",
        () => {
          try {
            const sidecar = JSON.parse(readFileSync(join(srv.jobs, created.id, "modal-sandbox.json"), "utf8"));
            return sidecar.state === "creating" ? sidecar : null;
          } catch {
            return null;
          }
        },
        20_000,
      );
      const res = await fetch(`${srv.base}/api/jobs/${created.id}`, { method: "DELETE" });
      expect(res.status).toBe(200);
      const body = (await res.json()) as { job?: { status?: string } };
      expect(body.job?.status).toBe("cancelled");
      await waitFor("cancel marker", () => existsSync(join(srv.jobs, created.id, "modal-cancel")));
      await waitFor(
        "runner observed cancel",
        () => readLines(cancelLog).filter((entry) => entry.event === "cancel-observed").length === 1,
      );
      await waitFor("sidecar terminated", () => {
        try {
          return JSON.parse(readFileSync(join(srv.jobs, created.id, "modal-sandbox.json"), "utf8")).state === "terminated";
        } catch {
          return false;
        }
      });
      const events = readLines(cancelLog);
      expect(events).toEqual([{ event: "cancel-observed", jobId: created.id }]);
      expect(callsWith(log, "run").length).toBe(1);
      expect(callsWith(log, "terminate").length).toBe(1);
      expect(callsWith(log, "terminate")[0].jobId).toBe(created.id);
    } finally {
      await stopServer(srv);
      killStubPids(srv.jobs);
    }
  },
  40_000,
);

test(
  "the stall handler kills a quiet Modal job and terminates its Sandbox once",
  async () => {
    const data = mkdtempSync(join(work, "stall-"));
    const id = "modalstall1";
    seedJob(data, id);
    const log = join(work, "stall.log");
    const srv = await startServer(data, {
      MODEFY_PIPELINE_SCRIPT: stubPipeline,
      MODEFY_STALL_INTERVAL_MS: "300",
      MODEFY_STALL_CHECK_MS: "50",
      FAKE_MODAL_LOG: log,
      FAKE_PIPELINE_SANDBOX_ID: "sb-stall-1",
    });
    let pid = 0;
    try {
      await confirmJob(srv.base, id);
      pid = await stubPid(srv.jobs, id);
      await waitFor("job running", async () => (await jobOf(srv.base, id))?.status === "running");
      const failed = await waitFor(
        "stalled job failed",
        async () => {
          const job = await jobOf(srv.base, id);
          return job && job.status === "failed" && job.stage === "Stalled" ? job : null;
        },
        10_000,
      );
      expect(String(failed.error)).toContain("stalled");
      await waitFor("terminate call", () => callsWith(log, "terminate").length === 1);
      expect(callsWith(log, "terminate").length).toBe(1);
      expect(callsWith(log, "terminate")[0].jobId).toBe(id);
      await waitFor("stub killed", () => !alive(pid), 3_000);
      const sidecar = JSON.parse(readFileSync(join(srv.jobs, id, "modal-sandbox.json"), "utf8"));
      expect(sidecar.state).toBe("terminated");
    } finally {
      await stopServer(srv);
      if (pid) killPid(pid);
      killStubPids(srv.jobs);
    }
  },
  30_000,
);

test(
  "a stall cleanup failure is logged and keeps the remote folder",
  async () => {
    const data = mkdtempSync(join(work, "stall-cleanup-fail-"));
    const id = "modalstallcleanfail1";
    seedJob(data, id);
    const log = join(work, "stall-cleanup-fail.log");
    const cleanupFlag = join(work, "stall-cleanup-fail-flag");
    writeFileSync(cleanupFlag, "fail");
    const remoteRoot = join(work, "stall-cleanup-fail-remote");
    const remoteDir = join(remoteRoot, "hi3d-jobs", id);
    mkdirSync(remoteDir, { recursive: true });
    writeFileSync(join(remoteDir, "input.png"), "stale-input");
    const srv = await startServer(data, {
      MODEFY_PIPELINE_SCRIPT: stubPipeline,
      MODEFY_STALL_INTERVAL_MS: "300",
      MODEFY_STALL_CHECK_MS: "50",
      FAKE_MODAL_LOG: log,
      FAKE_MODAL_CLEANUP_FAIL_FILE: cleanupFlag,
      FAKE_MODAL_REMOTE_ROOT: remoteRoot,
      FAKE_PIPELINE_SANDBOX_ID: "sb-stall-clean-fail",
    });
    let pid = 0;
    try {
      await confirmJob(srv.base, id);
      pid = await stubPid(srv.jobs, id);
      await waitFor("job running", async () => (await jobOf(srv.base, id))?.status === "running");
      await waitFor(
        "stalled job failed",
        async () => {
          const job = await jobOf(srv.base, id);
          return job && job.status === "failed" && job.stage === "Stalled" ? job : null;
        },
        10_000,
      );
      await waitFor("sidecar cleanup recorded", () => {
        try {
          const sidecar = JSON.parse(readFileSync(join(srv.jobs, id, "modal-sandbox.json"), "utf8"));
          return sidecar.cleanup?.ok === false ? sidecar : null;
        } catch {
          return null;
        }
      });
      expect(callsWith(log, "terminate").length).toBe(1);
      expect(existsSync(remoteDir)).toBe(true);
      await waitFor("stall cleanup error logged", () => srv.live.stderr.text.includes(`termination for job ${id} failed`));
      expect(srv.live.stderr.text).toContain("simulated remote cleanup failure");
    } finally {
      await stopServer(srv);
      if (pid) killPid(pid);
      killStubPids(srv.jobs);
    }
    expect(srv.logs?.stderr || "").toContain(`termination for job ${id} failed`);
    expect(srv.logs?.stderr || "").toContain("simulated remote cleanup failure");
  },
  30_000,
);

test(
  "a healthy Modal helper silent longer than the stall interval keeps the job alive",
  async () => {
    const data = mkdtempSync(join(work, "keepalive-"));
    const log = join(work, "keepalive.log");
    const srv = await startServer(data, {
      FAKE_MODAL_LOG: log,
      FAKE_MODAL_MODE: "slow",
      FAKE_MODAL_SLEEP_SECONDS: "6.5",
      FAKE_MODAL_SANDBOX_ID: "sb-keepalive-1",
      MODEFY_STALL_INTERVAL_MS: "5000",
      MODEFY_STALL_CHECK_MS: "100",
      MODEFY_MODAL_KEEPALIVE_SECONDS: "0.25",
      HI3D_GPU_DAEMON_URL: daemonUrl,
      HI3D_API_URL: boxUrl,
    });
    try {
      const created = await uploadJob(srv.base, HI3D_FIELDS);
      await confirmJob(srv.base, created.id);
      const done = await waitFor(
        "job done despite a silent helper",
        async () => {
          const job = await jobOf(srv.base, created.id);
          return job && job.status === "done" ? job : null;
        },
        30_000,
      );
      expect(done.error).toBeUndefined();
      expect(done.stage).toBe("Ready");
      expect(done.stats?.gpuPrepare?.printReady).toBe(true);
      expect(done.files?.["model.glb"]).toBe("model.glb");
      expect(callsWith(log, "run").length).toBe(1);
      expect(callsWith(log, "terminate").length).toBe(0);
      const sidecar = JSON.parse(readFileSync(join(srv.jobs, created.id, "modal-sandbox.json"), "utf8"));
      expect(sidecar.state).toBe("terminated");
    } finally {
      await stopServer(srv);
      killStubPids(srv.jobs);
    }
  },
  40_000,
);

test(
  "boot reconciliation marks a stale job failed and terminates its pending Sandbox once",
  async () => {
    const data = mkdtempSync(join(work, "boot-"));
    const id = "modalboot1";
    seedJob(data, id);
    const log = join(work, "boot.log");
    const common = {
      MODEFY_PIPELINE_SCRIPT: stubPipeline,
      FAKE_MODAL_LOG: log,
      FAKE_PIPELINE_SANDBOX_ID: "sb-boot-1",
      HI3D_GPU_DAEMON_URL: daemonUrl,
      HI3D_API_URL: boxUrl,
    };
    const first = await startServer(data, common);
    let pid = 0;
    try {
      await confirmJob(first.base, id);
      pid = await stubPid(first.jobs, id);
      await waitFor("job running", async () => (await jobOf(first.base, id))?.status === "running");
      await waitFor("running sidecar", () => {
        try {
          return JSON.parse(readFileSync(join(first.jobs, id, "modal-sandbox.json"), "utf8")).state === "running";
        } catch {
          return false;
        }
      });
    } finally {
      await stopServer(first);
      if (pid) killPid(pid);
      killStubPids(first.jobs);
    }
    expect(callsWith(log, "terminate").length).toBe(0);
    const boxBefore = boxHits.length;

    const second = await startServer(data, common);
    try {
      const failed = await waitFor(
        "job reconciled",
        async () => {
          const job = await jobOf(second.base, id);
          return job && job.status === "failed" && job.stage === "Interrupted" ? job : null;
        },
        10_000,
      );
      expect(failed.resumable).toBe(true);
      expect(String(failed.error)).toContain("restarted");
      await waitFor("terminate call", () => callsWith(log, "terminate").length === 1);
      expect(callsWith(log, "terminate").length).toBe(1);
      expect(callsWith(log, "terminate")[0].jobId).toBe(id);
      const sidecar = JSON.parse(readFileSync(join(second.jobs, id, "modal-sandbox.json"), "utf8"));
      expect(sidecar.state).toBe("terminated");
      expect(boxHits.length).toBe(boxBefore);
    } finally {
      await stopServer(second);
      killStubPids(second.jobs);
    }
  },
  40_000,
);

test(
  "boot reconciliation of a creating sidecar writes modal-cancel and cleans the remote folder",
  async () => {
    const data = mkdtempSync(join(work, "boot-creating-"));
    const id = "modalbootcreate1";
    seedJob(data, id);
    writeFileSync(
      join(data, "jobs", id, "modal-sandbox.json"),
      JSON.stringify({ jobId: id, state: "creating", sandboxId: null }),
    );
    const log = join(work, "boot-creating.log");
    const remoteRoot = join(work, "boot-creating-remote");
    const remoteDir = join(remoteRoot, "hi3d-jobs", id);
    mkdirSync(remoteDir, { recursive: true });
    writeFileSync(join(remoteDir, "input.png"), "stale-input");
    const srv = await startServer(data, { FAKE_MODAL_LOG: log, FAKE_MODAL_REMOTE_ROOT: remoteRoot });
    try {
      await waitFor("boot terminate call", () => callsWith(log, "terminate").length === 1);
      expect(callsWith(log, "terminate")[0].jobId).toBe(id);
      expect(existsSync(join(srv.jobs, id, "modal-cancel"))).toBe(true);
      await waitFor("remote folder removed", () => !existsSync(remoteDir));
    } finally {
      await stopServer(srv);
      killStubPids(srv.jobs);
    }
  },
  30_000,
);

test(
  "boot reconciliation of a stale Modal job with no sidecar writes modal-cancel and cleans the remote folder",
  async () => {
    const data = mkdtempSync(join(work, "boot-no-sidecar-"));
    const log = join(work, "boot-no-sidecar.log");
    const first = await startServer(data, {
      MODEFY_PIPELINE_SCRIPT: preSidecarPipeline,
      FAKE_MODAL_LOG: log,
    });
    let id = "";
    try {
      const created = await uploadJob(first.base, HI3D_FIELDS);
      id = created.id;
      await confirmJob(first.base, id);
      await waitFor("job running", async () => (await jobOf(first.base, id))?.status === "running");
      await waitFor("pre-sidecar child pid", () => existsSync(join(first.jobs, id, "pre-child.pid")));
      expect(existsSync(join(first.jobs, id, "modal-sandbox.json"))).toBe(false);
    } finally {
      await stopServer(first);
      if (id) killJobPids(first.jobs, id, ["pre.pid", "pre-child.pid"]);
      killStubPids(first.jobs);
    }
    const remoteRoot = join(work, "boot-no-sidecar-remote");
    const remoteDir = join(remoteRoot, "hi3d-jobs", id);
    mkdirSync(remoteDir, { recursive: true });
    writeFileSync(join(remoteDir, "input.png"), "stale-input");
    const srv = await startServer(data, { FAKE_MODAL_LOG: log, FAKE_MODAL_REMOTE_ROOT: remoteRoot });
    try {
      await waitFor("boot terminate call", () => callsWith(log, "terminate").length === 1);
      expect(callsWith(log, "terminate")[0].jobId).toBe(id);
      expect(existsSync(join(srv.jobs, id, "modal-cancel"))).toBe(true);
      await waitFor("remote folder removed", () => !existsSync(remoteDir));
      const job = await jobOf(srv.base, id);
      expect(job?.status).toBe("failed");
      expect(job?.resumable).toBe(true);
    } finally {
      await stopServer(srv);
      killStubPids(srv.jobs);
    }
  },
  40_000,
);

test(
  "a boot reconciliation cleanup failure is logged and keeps the remote folder",
  async () => {
    const data = mkdtempSync(join(work, "boot-cleanup-fail-"));
    const id = "modalbootcleanfail1";
    seedJob(data, id);
    writeFileSync(
      join(data, "jobs", id, "modal-sandbox.json"),
      JSON.stringify({ jobId: id, state: "running", sandboxId: "sb-boot-clean-fail" }),
    );
    const log = join(work, "boot-cleanup-fail.log");
    const cleanupFlag = join(work, "boot-cleanup-fail-flag");
    writeFileSync(cleanupFlag, "fail");
    const remoteRoot = join(work, "boot-cleanup-fail-remote");
    const remoteDir = join(remoteRoot, "hi3d-jobs", id);
    mkdirSync(remoteDir, { recursive: true });
    writeFileSync(join(remoteDir, "input.png"), "stale-input");
    const srv = await startServer(data, {
      FAKE_MODAL_LOG: log,
      FAKE_MODAL_CLEANUP_FAIL_FILE: cleanupFlag,
      FAKE_MODAL_REMOTE_ROOT: remoteRoot,
    });
    try {
      await waitFor("boot terminate call", () => callsWith(log, "terminate").length === 1);
      await waitFor("sidecar cleanup recorded", () => {
        try {
          const sidecar = JSON.parse(readFileSync(join(srv.jobs, id, "modal-sandbox.json"), "utf8"));
          return sidecar.state === "terminated" && sidecar.cleanup?.ok === false ? sidecar : null;
        } catch {
          return null;
        }
      });
      await waitFor("boot cleanup error logged", () => srv.live.stderr.text.includes(`termination for job ${id} failed`));
      expect(srv.live.stderr.text).toContain("simulated remote cleanup failure");
      expect(existsSync(remoteDir)).toBe(true);
    } finally {
      await stopServer(srv);
      killStubPids(srv.jobs);
    }
  },
  30_000,
);

test(
  "stale and malformed Modal sidecars are reported, not silently ignored",
  async () => {
    const data = mkdtempSync(join(work, "stale-"));
    const log = join(work, "stale.log");
    const remoteRoot = join(work, "stale-remote");
    const terminatedId = "modalstale1";
    const malformedId = "modalstale2";
    const terminatedRemote = join(remoteRoot, "hi3d-jobs", terminatedId);
    const malformedRemote = join(remoteRoot, "hi3d-jobs", malformedId);
    mkdirSync(terminatedRemote, { recursive: true });
    mkdirSync(malformedRemote, { recursive: true });
    writeFileSync(join(terminatedRemote, "result.json"), "{}");
    writeFileSync(join(malformedRemote, "result.json"), "{}");
    const srv = await startServer(data, { FAKE_MODAL_LOG: log, FAKE_MODAL_REMOTE_ROOT: remoteRoot });
    try {
      seedJob(data, terminatedId);
      writeFileSync(
        join(srv.jobs, terminatedId, "modal-sandbox.json"),
        JSON.stringify({ jobId: terminatedId, state: "terminated", sandboxId: "sb-old" }),
      );
      seedJob(data, malformedId);
      const malformedPath = join(srv.jobs, malformedId, "modal-sandbox.json");
      writeFileSync(malformedPath, "{not json");

      const res1 = await fetch(`${srv.base}/api/jobs/${terminatedId}`, { method: "DELETE" });
      expect(res1.status).toBe(200);
      expect(existsSync(join(srv.jobs, terminatedId, "modal-sandbox.json"))).toBe(false);
      expect(existsSync(terminatedRemote)).toBe(false);

      const res2 = await fetch(`${srv.base}/api/jobs/${malformedId}`, { method: "DELETE" });
      expect(res2.status).toBe(502);
      const body2 = (await res2.json()) as {
        error?: string;
        modalTermination?: { ok?: boolean; status?: string };
      };
      expect(String(body2.error)).toContain("unreadable or corrupt");
      expect(body2.modalTermination?.ok).toBe(false);
      expect(body2.modalTermination?.status).toBe("error");
      expect(existsSync(malformedPath)).toBe(true);
      await Bun.sleep(150);
      expect(callsWith(log, "terminate").length).toBe(1);
      expect(callsWith(log, "terminate")[0].jobId).toBe(terminatedId);
      expect(existsSync(malformedRemote)).toBe(true);
      expect((await fetch(srv.base + "/healthz")).ok).toBe(true);

      writeFileSync(
        malformedPath,
        JSON.stringify({ jobId: malformedId, state: "terminated", sandboxId: "sb-old" }),
      );
      const res3 = await fetch(`${srv.base}/api/jobs/${malformedId}`, { method: "DELETE" });
      expect(res3.status).toBe(200);
      expect(existsSync(malformedPath)).toBe(false);
      expect(existsSync(malformedRemote)).toBe(false);
      expect(callsWith(log, "terminate").length).toBe(2);
      expect(callsWith(log, "terminate")[1].jobId).toBe(malformedId);
    } finally {
      await stopServer(srv);
      killStubPids(srv.jobs);
    }
  },
  30_000,
);

test(
  "Modal concurrency is 1 with a Vast daemon advertising 8 and does not consult it",
  async () => {
    const data = mkdtempSync(join(work, "conc-default-"));
    const ids = ["modalconca", "modalconcb"];
    for (const id of ids) seedJob(data, id);
    const srv = await startServer(data, {
      MODEFY_PIPELINE_SCRIPT: stubPipeline,
      HI3D_GPU_DAEMON_URL: daemonUrl,
    });
    const pids: number[] = [];
    try {
      const daemonBefore = daemonHits.length;
      await confirmJob(srv.base, ids[0]);
      await confirmJob(srv.base, ids[1]);
      pids.push(await stubPid(srv.jobs, ids[0]));
      await waitFor("first job running", async () => (await jobOf(srv.base, ids[0]))?.status === "running");
      await Bun.sleep(300);
      expect((await jobOf(srv.base, ids[1]))?.status).toBe("queued");
      expect(existsSync(join(srv.jobs, ids[1], "stub.pid"))).toBe(false);
      expect(daemonHits.length).toBe(daemonBefore);
      const health = (await (await fetch(srv.base + "/healthz")).json()) as { activeIds?: string[] };
      expect(health.activeIds).toEqual([ids[0]]);
    } finally {
      await stopServer(srv);
      for (const pid of pids) killPid(pid);
      killStubPids(srv.jobs);
    }
  },
  30_000,
);

test(
  "MODAL_MAX_CONCURRENT_JOBS controls Modal parallelism and clamps below 1",
  async () => {
    const runTwo = async (modalMax: string) => {
      const data = mkdtempSync(join(work, `conc-${modalMax}-`));
      const ids = ["modalconcx", "modalconcy"];
      for (const id of ids) seedJob(data, id);
      const srv = await startServer(data, {
        MODEFY_PIPELINE_SCRIPT: stubPipeline,
        MODAL_MAX_CONCURRENT_JOBS: modalMax,
        HI3D_GPU_DAEMON_URL: daemonUrl,
      });
      const pids: number[] = [];
      try {
        const daemonBefore = daemonHits.length;
        await confirmJob(srv.base, ids[0]);
        await confirmJob(srv.base, ids[1]);
        pids.push(await stubPid(srv.jobs, ids[0]));
        await waitFor("first job running", async () => (await jobOf(srv.base, ids[0]))?.status === "running");
        await Bun.sleep(300);
        const secondStatus = (await jobOf(srv.base, ids[1]))?.status;
        if (secondStatus === "running") pids.push(await stubPid(srv.jobs, ids[1]));
        expect(daemonHits.length).toBe(daemonBefore);
        return { secondStatus, secondHasPid: existsSync(join(srv.jobs, ids[1], "stub.pid")) };
      } finally {
        await stopServer(srv);
        for (const pid of pids) killPid(pid);
        killStubPids(srv.jobs);
      }
    };

    const two = await runTwo("2");
    expect(two.secondStatus).toBe("running");
    expect(two.secondHasPid).toBe(true);

    const zero = await runTwo("0");
    expect(zero.secondStatus).toBe("queued");
    expect(zero.secondHasPid).toBe(false);

    const bogus = await runTwo("8x");
    expect(bogus.secondStatus).toBe("queued");
    expect(bogus.secondHasPid).toBe(false);
  },
  60_000,
);

for (const backend of ["vast", "static"] as const) {
  test(
    `DELETE after switching the backend to ${backend} during the pre-sidecar window still writes modal-cancel and terminates Modal`,
    async () => {
      const data = mkdtempSync(join(work, `pre-sidecar-switch-${backend}-`));
      const log = join(work, `pre-sidecar-switch-${backend}.log`);
      const remoteRoot = join(work, `pre-sidecar-switch-${backend}-remote`);
      const srv = await startServer(data, {
        MODEFY_PIPELINE_SCRIPT: preSidecarPipeline,
        FAKE_MODAL_LOG: log,
        FAKE_MODAL_REMOTE_ROOT: remoteRoot,
        HI3D_GPU_DAEMON_URL: daemonUrl,
        HI3D_API_URL: boxUrl,
      });
      let childPid = 0;
      let id = "";
      try {
        const created = await uploadJob(srv.base, HI3D_FIELDS);
        id = created.id;
        await confirmJob(srv.base, id);
        await waitFor("job running", async () => (await jobOf(srv.base, id))?.status === "running");
        childPid = await waitFor("pre-sidecar child pid", () => {
          const file = join(srv.jobs, id, "pre-child.pid");
          if (!existsSync(file)) return null;
          const pid = Number(readFileSync(file, "utf8").trim());
          return Number.isInteger(pid) && pid > 0 && alive(pid) ? pid : null;
        });
        expect(existsSync(join(srv.jobs, id, "modal-sandbox.json"))).toBe(false);
        const remoteDir = join(remoteRoot, "hi3d-jobs", id);
        mkdirSync(remoteDir, { recursive: true });
        writeFileSync(join(remoteDir, "input.png"), "stale-input");

        const switched = await fetch(srv.base + "/api/settings", {
          method: "PUT",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ hi3dBackend: backend }),
        });
        expect(switched.status).toBe(200);
        const cfg = (await (await fetch(srv.base + "/api/config")).json()) as { hi3d?: { backend?: string } };
        expect(cfg.hi3d?.backend).toBe(backend);

        const res = await fetch(`${srv.base}/api/jobs/${id}`, { method: "DELETE" });
        expect(res.status).toBe(200);
        const body = (await res.json()) as { job?: { status?: string; hi3dBackend?: string } };
        expect(body.job?.status).toBe("cancelled");
        expect(body.job?.hi3dBackend).toBe("modal");
        const listed = (await (await fetch(srv.base + "/api/jobs")).json()) as {
          jobs?: Array<{ id: string; hi3dBackend?: string }>;
        };
        expect(listed.jobs?.find((job) => job.id === id)?.hi3dBackend).toBe("modal");
        expect(existsSync(join(srv.jobs, id, "modal-cancel"))).toBe(true);
        expect(callsWith(log, "terminate").length).toBe(1);
        expect(callsWith(log, "terminate")[0].jobId).toBe(id);
        expect(existsSync(remoteDir)).toBe(false);
        expect(existsSync(join(srv.jobs, id, "modal-sandbox.json"))).toBe(false);

        writeFileSync(join(srv.jobs, id, "pre.release"), "go");
        await waitFor("pre-sidecar child exited", () => !alive(childPid), 5_000);
        expect(existsSync(join(srv.jobs, id, "modal-sandbox.json"))).toBe(false);
        expect(existsSync(join(srv.jobs, id, "pre-leaked"))).toBe(false);
        expect(callsWith(log, "run").length).toBe(0);
      } finally {
        await stopServer(srv);
        if (childPid) killPid(childPid);
        if (id) killJobPids(srv.jobs, id, ["pre.pid", "pre-child.pid"]);
        killStubPids(srv.jobs);
      }
    },
    40_000,
  );
}

test(
  "non-Hi3D jobs delete normally on a Modal backend even when MODAL_PY is missing",
  async () => {
    const data = mkdtempSync(join(work, "non-hi3d-delete-"));
    const log = join(work, "non-hi3d-delete.log");
    const srv = await startServer(data, {
      MODAL_PY: join(work, "missing-modal-python-for-non-hi3d"),
      FAKE_MODAL_LOG: log,
      HI3D_GPU_DAEMON_URL: daemonUrl,
      HI3D_API_URL: boxUrl,
    });
    try {
      const cases: Array<{ id: string; job: Record<string, unknown> }> = [
        {
          id: "triposrdel1",
          job: { engine: "TripoSR", options: { engine: "triposr", path: "direct" } },
        },
        {
          id: "hunyuanodel1",
          job: { engine: "Hunyuan3D 2.1", options: { engine: "hunyuan", path: "direct" } },
        },
        {
          id: "fluxviewdel1",
          job: {
            engine: "Hunyuan3D 2.1",
            phase: "views",
            options: { engine: "hunyuan", path: "multiview", useFlux: true },
          },
        },
        {
          id: "fluxstyledel1",
          job: {
            engine: "Hi3D v1.0",
            phase: "restyle",
            options: { engine: "hi3d", path: "direct" },
          },
        },
      ];
      for (const item of cases) {
        seedJob(data, item.id, item.job);
        const res = await fetch(`${srv.base}/api/jobs/${item.id}`, { method: "DELETE" });
        expect(res.status).toBe(200);
        expect(await res.json()).toEqual({ ok: true });
        expect(existsSync(join(srv.jobs, item.id))).toBe(false);
        expect(existsSync(join(srv.jobs, item.id, "modal-cancel"))).toBe(false);
        expect((await fetch(`${srv.base}/api/jobs/${item.id}`)).status).toBe(404);
      }
      expect(callsWith(log, "terminate").length).toBe(0);
      expect(callsWith(log, "run").length).toBe(0);
    } finally {
      await stopServer(srv);
      killStubPids(srv.jobs);
    }
  },
  30_000,
);

test(
  "boot reconciliation uses the recorded launch backend after the setting changed to vast",
  async () => {
    const data = mkdtempSync(join(work, "boot-switch-"));
    const log = join(work, "boot-switch.log");
    const first = await startServer(data, {
      MODEFY_PIPELINE_SCRIPT: preSidecarPipeline,
      FAKE_MODAL_LOG: log,
    });
    let id = "";
    let childPid = 0;
    try {
      const created = await uploadJob(first.base, HI3D_FIELDS);
      id = created.id;
      await confirmJob(first.base, id);
      await waitFor("job running", async () => (await jobOf(first.base, id))?.status === "running");
      childPid = await waitFor("pre-sidecar child pid", () => {
        const file = join(first.jobs, id, "pre-child.pid");
        if (!existsSync(file)) return null;
        const pid = Number(readFileSync(file, "utf8").trim());
        return Number.isInteger(pid) && pid > 0 && alive(pid) ? pid : null;
      });
      expect(existsSync(join(first.jobs, id, "modal-sandbox.json"))).toBe(false);
    } finally {
      await stopServer(first);
      if (childPid) killPid(childPid);
      if (id) killJobPids(first.jobs, id, ["pre.pid", "pre-child.pid"]);
    }

    const second = await startServer(data, {
      HI3D_GPU_BACKEND: "vast",
      FAKE_MODAL_LOG: log,
    });
    try {
      await waitFor("boot terminate call", () => callsWith(log, "terminate").length === 1, 5_000);
      expect(callsWith(log, "terminate")[0].jobId).toBe(id);
      expect(existsSync(join(second.jobs, id, "modal-cancel"))).toBe(true);
      const job = await jobOf(second.base, id);
      expect(job?.status).toBe("failed");
      expect(job?.resumable).toBe(true);
      expect(job?.hi3dBackend).toBe("modal");
    } finally {
      await stopServer(second);
      killStubPids(second.jobs);
    }
  },
  40_000,
);

test(
  "the stall handler uses the recorded launch backend after the setting changed to vast",
  async () => {
    const data = mkdtempSync(join(work, "stall-switch-"));
    const log = join(work, "stall-switch.log");
    const srv = await startServer(data, {
      MODEFY_PIPELINE_SCRIPT: preSidecarPipeline,
      MODEFY_STALL_INTERVAL_MS: "2000",
      MODEFY_STALL_CHECK_MS: "50",
      FAKE_MODAL_LOG: log,
    });
    let id = "";
    let childPid = 0;
    try {
      const created = await uploadJob(srv.base, HI3D_FIELDS);
      id = created.id;
      await confirmJob(srv.base, id);
      await waitFor("job running", async () => (await jobOf(srv.base, id))?.status === "running");
      childPid = await waitFor("pre-sidecar child pid", () => {
        const file = join(srv.jobs, id, "pre-child.pid");
        if (!existsSync(file)) return null;
        const pid = Number(readFileSync(file, "utf8").trim());
        return Number.isInteger(pid) && pid > 0 && alive(pid) ? pid : null;
      });
      const switched = await fetch(srv.base + "/api/settings", {
        method: "PUT",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ hi3dBackend: "vast" }),
      });
      expect(switched.status).toBe(200);
      const failed = await waitFor(
        "stalled job failed",
        async () => {
          const job = await jobOf(srv.base, id);
          return job && job.status === "failed" && job.stage === "Stalled" ? job : null;
        },
        10_000,
      );
      expect(String(failed.error)).toContain("stalled");
      await waitFor("terminate call", () => callsWith(log, "terminate").length === 1, 5_000);
      expect(callsWith(log, "terminate")[0].jobId).toBe(id);
      expect(existsSync(join(srv.jobs, id, "modal-cancel"))).toBe(true);
    } finally {
      await stopServer(srv);
      if (childPid) killPid(childPid);
      if (id) killJobPids(srv.jobs, id, ["pre.pid", "pre-child.pid"]);
      killStubPids(srv.jobs);
    }
  },
  40_000,
);
