import { afterAll, beforeAll, expect, test } from "bun:test";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { maskVastOutput, maskVastSecrets } from "../vast_secrets";

// Everything here runs against a fake daemon: the proxy merges the daemon's
// status with the server's own active/queued ids, and the boot/sweep gate is
// proved by pointing the legacy sweeper at a stub that writes a marker file.
const work = mkdtempSync(join(tmpdir(), "modefy-gpu-proxy-"));
const data = join(work, "data");
const jobs = join(data, "jobs");
const stub = join(work, "stub_pipeline.py");
const fakeCli = join(work, "fake_vast_cli.sh");
const sweepStub = join(work, "sweep_stub.py");
const port = 27000 + Math.floor(Math.random() * 3000);

const runningJob = "jobactive1";
const queuedJob = "jobqueued1";

const settings = {
  idle_stop_seconds: 300,
  stopped_keep_seconds: 86400,
  max_instances: 2,
  max_per_card: 1,
  max_parallel_jobs: 1,
  max_hourly_dph: 1,
  sweep_seconds: 60,
  acquire_timeout_seconds: 1800,
  start_timeout_seconds: 1800,
  heartbeat_ttl_seconds: 180,
};
const instances = new Set(["gb10-stopped", "5090-running"]);

function statusBody() {
  return {
    settings,
    instances: [
      {
        instance_id: "gb10-stopped",
        gpu: "gb10",
        status: "stopped",
        public_url: null,
        api_token: "••••",
        dph: 0,
        created_at: 1,
      },
      {
        instance_id: "5090-running",
        gpu: "5090d",
        status: "running",
        public_url: "http://127.0.0.1:18188",
        api_token: "raw-secret-token",
        dph: 0.5,
        created_at: 2,
      },
    ],
    assignments: [{ job_id: runningJob, instance_id: "5090-running", gpu: "5090d", status: "active" }],
    queue: [{ job_id: queuedJob, gpu: "gb10", requested_at: 3 }],
    hourlySpend: 0.5,
    available: { gb10: 0, "5090d": 0 },
  };
}

const daemonHits: string[] = [];
let daemon: ReturnType<typeof createServer>;
let daemonUrl = "";
let server: ReturnType<typeof Bun.spawn>;
let base = "";

async function fakeDaemon() {
  const srv = createServer(async (req, res) => {
    const url = new URL(req.url || "/", "http://daemon");
    daemonHits.push(`${req.method} ${url.pathname}${url.search}`);
    const send = (status: number, payload: unknown) => {
      res.writeHead(status, { "content-type": "application/json" });
      res.end(JSON.stringify(payload));
    };
    if (req.method === "GET" && url.pathname === "/health") return send(200, { ok: true });
    if (req.method === "GET" && url.pathname === "/status") return send(200, statusBody());
    if (url.pathname === "/settings" && req.method === "GET") return send(200, settings);
    if (url.pathname === "/settings" && req.method === "PUT") {
      const chunks: Buffer[] = [];
      for await (const chunk of req) chunks.push(Buffer.from(chunk as Uint8Array));
      const patch = JSON.parse(Buffer.concat(chunks).toString("utf8") || "{}") as Record<string, unknown>;
      if (patch.max_instances === 9) return send(400, { error: "max_instances must be between 1 and 8" });
      if (patch.max_parallel_jobs === 4) {
        return send(400, { error: "max_parallel_jobs cannot exceed max_instances" });
      }
      Object.assign(settings, patch);
      return send(200, settings);
    }
    if (url.pathname === "/actions" && req.method === "GET") {
      return send(200, [
        { action: "rent", via: "pool", instance_id: "5090-running", created_at: 2 },
        { action: "start", via: "pool", instance_id: "gb10-stopped", created_at: 1 },
      ]);
    }
    if (req.method === "POST" && url.pathname.startsWith("/pool/")) {
      return send(200, { action: url.pathname.slice("/pool/".length), instances: ["gb10-stopped"] });
    }
    if (req.method === "POST" && url.pathname.startsWith("/instances/")) {
      const parts = url.pathname.split("/").filter(Boolean);
      if (!instances.has(parts[1])) return send(200, { ok: false, error: "instance not found" });
      if (!["start", "stop", "destroy"].includes(parts[2])) {
        return send(200, { ok: false, error: `unknown action ${parts[2]}` });
      }
      return send(200, { ok: true, instanceId: parts[1], action: parts[2] });
    }
    send(404, { error: "not found" });
  });
  const p = 31000 + Math.floor(Math.random() * 3000);
  await new Promise<void>((resolve) => srv.listen(p, "127.0.0.1", resolve));
  return { srv, url: "http://127.0.0.1:" + p };
}

function writeStub() {
  writeFileSync(
    stub,
    [
      "import os, sys, time",
      "argv = sys.argv[1:]",
      "job_dir = argv[argv.index('--dir') + 1] if '--dir' in argv else '.'",
      "with open(os.path.join(job_dir, 'stub.pid'), 'w') as fh:",
      "    fh.write(str(os.getpid()))",
      "deadline = time.time() + float(os.environ.get('MODEFY_STUB_SECONDS', '30'))",
      "while time.time() < deadline:",
      "    time.sleep(0.05)",
      "sys.exit(0)",
      "",
    ].join("\n"),
  );
  writeFileSync(
    fakeCli,
    [
      "#!/bin/sh",
      "case \"$2\" in",
      "  --stop) printf '%s\\n' '{\"instance_id\":\"12345678\",\"public_url\":\"http://127.0.0.1:18188\",\"api_token\":\"ROUTE-RAW-STOP-TOKEN\",\"in_use\":false,\"image\":\"ghcr.io/example/hi3d:latest\",\"nested\":{\"api_token\":\"ROUTE-NESTED-RAW\"}}' ;;",
      "  --start) printf '%s\\n' 'http://203.0.113.5:18188' ;;",
      "  --destroy) printf '%s\\n' 'api_token=ROUTE-STDERR-TOKEN' >&2; exit 1 ;;",
      "  *) printf '%s\\n' '{}' ;;",
      "esac",
      "",
    ].join("\n"),
    { mode: 0o755 },
  );
  writeFileSync(
    sweepStub,
    [
      "import os, sys",
      "with open(os.environ['MODEFY_SWEEP_MARKER'], 'a') as fh:",
      "    fh.write(' '.join(sys.argv[1:]) + '\\n')",
      "",
    ].join("\n"),
  );
}

function writeJob(id: string) {
  mkdirSync(join(jobs, id), { recursive: true });
  writeFileSync(join(jobs, id, "input.png"), Buffer.alloc(128, 9));
  writeFileSync(
    join(jobs, id, "job.json"),
    JSON.stringify({
      id,
      createdAt: new Date().toISOString(),
      status: "review",
      phase: "review",
      progress: 0,
      stage: "Review source",
      name: id,
      engine: "Hi3D v1.0",
      options: { path: "direct" },
      source: "input.png",
      files: {},
    }),
  );
}

async function seedLegacyVastState(dbPath: string) {
  const script = [
    "import sys",
    "sys.path.insert(0, " + JSON.stringify(join(import.meta.dir, "..", "pipeline")) + ")",
    "from gpu_manager import VastState, save_state",
    "save_state(VastState(instance_id='12345678', public_url='http://127.0.0.1:18188', " +
      "api_token='LEGACY-RAW-TOKEN-LEAK', in_use=True, image='ghcr.io/example/hi3d:latest', last_activity=1.0))",
  ].join("\n");
  const proc = Bun.spawn(["/usr/bin/python3", "-c", script], {
    env: { ...process.env, HI3D_VAST_STATE_PATH: dbPath },
    stdout: "pipe",
    stderr: "pipe",
  });
  const [code, , err] = await Promise.all([
    proc.exited,
    new Response(proc.stdout).text(),
    new Response(proc.stderr).text(),
  ]);
  if (code !== 0) throw new Error("legacy state seed failed: " + err);
}

async function boot(env: Record<string, string>, dataDir: string) {
  const listenPort = 27000 + Math.floor(Math.random() * 3000);
  const proc = Bun.spawn([process.execPath, "run", join(import.meta.dir, "..", "server.ts")], {
    env: {
      ...process.env,
      PORT: String(listenPort),
      MODEFY_DATA: dataDir,
      MODEFY_PYTHON: "/usr/bin/python3",
      MODEFY_PIPELINE_SCRIPT: stub,
      MODEFY_STUB_SECONDS: "30",
      ...env,
    },
    stdout: "ignore",
    stderr: "pipe",
  });
  const url = "http://127.0.0.1:" + listenPort;
  for (let i = 0; i < 200; i++) {
    try {
      if ((await fetch(url + "/healthz")).ok) return { proc, url };
    } catch {}
    await Bun.sleep(50);
  }
  proc.kill();
  throw new Error("server did not start on " + listenPort);
}

async function waitFor<T>(label: string, fn: () => Promise<T> | T, timeoutMs = 10_000): Promise<T> {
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
    await Bun.sleep(50);
  }
  throw new Error(`timed out waiting for ${label} (last: ${String(last)})`);
}

async function jsonBody(res: Response): Promise<Record<string, any>> {
  return (await res.json()) as Record<string, any>;
}

beforeAll(async () => {
  writeStub();
  for (const id of [runningJob, queuedJob]) writeJob(id);
  const fake = await fakeDaemon();
  daemon = fake.srv;
  daemonUrl = fake.url;

  base = "http://127.0.0.1:" + port;
  server = Bun.spawn([process.execPath, "run", join(import.meta.dir, "..", "server.ts")], {
    env: {
      ...process.env,
      PORT: String(port),
      MODEFY_DATA: data,
      MODEFY_PYTHON: "/usr/bin/python3",
      MODEFY_PIPELINE_SCRIPT: stub,
      MODEFY_STUB_SECONDS: "30",
      HI3D_GPU_DAEMON_URL: daemonUrl,
    },
    stdout: "ignore",
    stderr: "pipe",
  });
  for (let i = 0; i < 200; i++) {
    try {
      if ((await fetch(base + "/healthz")).ok) break;
    } catch {}
    await Bun.sleep(50);
  }
  for (const id of [runningJob, queuedJob]) {
    const res = await fetch(`${base}/api/jobs/${id}/confirm`, { method: "POST" });
    if (res.status !== 200) throw new Error(`confirm ${id} answered ${res.status}: ${await res.text()}`);
  }
  await waitFor("one active and one queued job", async () => {
    const body = await jsonBody(await fetch(base + "/healthz"));
    return body.activeIds?.length === 1 && body.queued === 1;
  });
}, 40_000);

afterAll(async () => {
  for (const id of [runningJob, queuedJob]) {
    const pidFile = join(jobs, id, "stub.pid");
    if (!existsSync(pidFile)) continue;
    const pid = Number(readFileSync(pidFile, "utf8").trim());
    if (Number.isInteger(pid) && pid > 0) {
      try {
        process.kill(pid);
      } catch {}
    }
  }
  server?.kill();
  daemon?.close();
});

test("status merges the server's active/queued ids with the daemon status", async () => {
  const res = await fetch(base + "/api/gpu/status");
  expect(res.status).toBe(200);
  const body = await jsonBody(res);

  expect(Array.isArray(body.instances)).toBe(true);
  expect(body.instances.map((i: any) => i.instance_id)).toEqual(["gb10-stopped", "5090-running"]);
  expect(body.instances[0].api_token).toBe("••••");
  expect(body.instances[1].api_token).toBe("••••");
  expect(JSON.stringify(body)).not.toContain("raw-secret-token");
  expect(body.queue[0].job_id).toBe(queuedJob);
  expect(body.actions.map((row: any) => row.action)).toEqual(["rent", "start"]);
  expect(body.settings.max_parallel_jobs).toBe(1);
  expect(body.hourlySpend).toBe(0.5);

  expect(body.activeIds).toEqual([runningJob]);
  expect(body.queuedIds).toEqual([queuedJob]);
  expect(body.activeCount).toBe(1);
  expect(body.queuedCount).toBe(1);
});

test("GET/PUT settings round-trip and invalid limits are refused", async () => {
  const first = await fetch(base + "/api/gpu/settings");
  expect(first.status).toBe(200);
  expect((await jsonBody(first)).max_parallel_jobs).toBe(1);

  const put = await fetch(base + "/api/gpu/settings", {
    method: "PUT",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ max_parallel_jobs: 2 }),
  });
  expect(put.status).toBe(200);
  expect((await jsonBody(put)).max_parallel_jobs).toBe(2);

  const second = await jsonBody(await fetch(base + "/api/gpu/settings"));
  expect(second.max_parallel_jobs).toBe(2);

  const tooBig = await fetch(base + "/api/gpu/settings", {
    method: "PUT",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ max_instances: 9 }),
  });
  expect(tooBig.status).toBe(400);

  const unknown = await fetch(base + "/api/gpu/settings", {
    method: "PUT",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ rent_more: 1 }),
  });
  expect(unknown.status).toBe(400);

  const crossField = await fetch(base + "/api/gpu/settings", {
    method: "PUT",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ max_instances: 2, max_parallel_jobs: 4 }),
  });
  expect(crossField.status).toBe(400);

  const notNumber = await fetch(base + "/api/gpu/settings", {
    method: "PUT",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ max_parallel_jobs: "2" }),
  });
  expect(notNumber.status).toBe(400);
});

test("actions are proxied and the limit is validated", async () => {
  const res = await fetch(base + "/api/gpu/actions?limit=2");
  expect(res.status).toBe(200);
  const body = await jsonBody(res);
  expect(body.actions.map((row: any) => row.action)).toEqual(["rent", "start"]);

  expect((await fetch(base + "/api/gpu/actions?limit=abc")).status).toBe(400);
  expect((await fetch(base + "/api/gpu/actions?limit=1000")).status).toBe(400);
});

test("a valid instance action is proxied; bad ids and actions are 400", async () => {
  const hitsBefore = daemonHits.length;
  const ok = await fetch(base + "/api/gpu/instances/gb10-stopped/start", { method: "POST" });
  expect(ok.status).toBe(200);
  expect(await jsonBody(ok)).toMatchObject({ ok: true, instanceId: "gb10-stopped", action: "start" });
  expect(daemonHits.slice(hitsBefore)).toContain("POST /instances/gb10-stopped/start");

  const afterValid = daemonHits.length;
  const badAction = await fetch(base + "/api/gpu/instances/gb10-stopped/reboot", { method: "POST" });
  expect(badAction.status).toBe(400);

  const badId = await fetch(base + "/api/gpu/instances/" + "a".repeat(80) + "/start", { method: "POST" });
  expect(badId.status).toBe(400);

  const spacedId = await fetch(base + "/api/gpu/instances/bad%20id/start", { method: "POST" });
  expect(spacedId.status).toBe(400);

  // A traversal attempt must not match a route at all.
  const traversal = await fetch(base + "/api/gpu/instances/..%2F..%2Fsecret/start", { method: "POST" });
  expect(traversal.status).toBe(404);
  expect(daemonHits).not.toContain("POST /instances/../../secret/start");

  const wrongMethod = await fetch(base + "/api/gpu/instances/gb10-stopped/start");
  expect(wrongMethod.status).toBe(405);

  // Malformed input is rejected here, before the daemon sees a request.
  expect(daemonHits.length).toBe(afterValid);

  const missing = await fetch(base + "/api/gpu/instances/unknown1/start", { method: "POST" });
  expect(missing.status).toBe(404);
  expect(daemonHits[daemonHits.length - 1]).toBe("POST /instances/unknown1/start");
});

test("pool actions are allow-listed and proxied", async () => {
  const ok = await fetch(base + "/api/gpu/pool/stop-idle", { method: "POST" });
  expect(ok.status).toBe(200);
  expect(await jsonBody(ok)).toEqual({ action: "stop-idle", instances: ["gb10-stopped"] });

  expect((await fetch(base + "/api/gpu/pool/reboot", { method: "POST" })).status).toBe(400);
  expect((await fetch(base + "/api/gpu/pool/stop-idle")).status).toBe(405);
});

test("an unreachable daemon returns 503 with the clear message", async () => {
  const dir = mkdtempSync(join(tmpdir(), "modefy-gpu-proxy-down-"));
  const ctx = await boot({ HI3D_GPU_DAEMON_URL: "http://127.0.0.1:1" }, dir);
  try {
    for (const [method, path] of [
      ["GET", "/api/gpu/status"],
      ["GET", "/api/gpu/settings"],
      ["GET", "/api/gpu/actions"],
      ["POST", "/api/gpu/instances/gb10-stopped/start"],
      ["POST", "/api/gpu/pool/stop-idle"],
    ] as const) {
      const res = await fetch(ctx.url + path, { method });
      expect(res.status).toBe(503);
      expect(await jsonBody(res)).toMatchObject({ error: "GPU manager unreachable" });
    }
    const health = await jsonBody(await fetch(ctx.url + "/healthz"));
    expect(health.gpu).toMatchObject({ enabled: true, reachable: false });
  } finally {
    ctx.proc.kill();
  }
}, 30_000);

test("legacy /api/vast masks the state token and keeps the other fields", async () => {
  const dir = mkdtempSync(join(tmpdir(), "modefy-gpu-proxy-vast-"));
  const db = join(dir, "vast-state.db");
  await seedLegacyVastState(db);
  const ctx = await boot({ HI3D_GPU_DAEMON_URL: "http://127.0.0.1:1", HI3D_VAST_STATE_PATH: db }, dir);
  try {
    const res = await fetch(ctx.url + "/api/vast");
    expect(res.status).toBe(200);
    const body = await jsonBody(res);
    expect(JSON.stringify(body)).not.toContain("LEGACY-RAW-TOKEN-LEAK");
    expect(body.state.api_token).toBe("••••");
    expect(body.state.instance_id).toBe("12345678");
    expect(body.state.public_url).toBe("http://127.0.0.1:18188");
    expect(body.state.in_use).toBe(true);
    expect(body.state.image).toBe("ghcr.io/example/hi3d:latest");
    expect(Array.isArray(body.leases)).toBe(true);
    expect(typeof body.gpu).toBe("string");
  } finally {
    ctx.proc.kill();
  }
}, 30_000);

test("maskVastOutput masks tokens of any type and keeps the other CLI fields", () => {
  const sample = {
    instance_id: "12345678",
    public_url: "http://127.0.0.1:18188",
    api_token: "SAMPLE-RAW-TOKEN-42",
    in_use: false,
    image: "ghcr.io/example/hi3d:latest",
    last_error: null,
    nested: { api_token: "NESTED-RAW-TOKEN-7", token: 987654 },
  };
  const masked = maskVastOutput(JSON.stringify(sample));
  expect(masked).not.toContain("SAMPLE-RAW-TOKEN-42");
  expect(masked).not.toContain("NESTED-RAW-TOKEN-7");
  expect(masked).not.toContain("987654");
  expect(JSON.parse(masked)).toEqual({
    instance_id: "12345678",
    public_url: "http://127.0.0.1:18188",
    api_token: "••••",
    in_use: false,
    image: "ghcr.io/example/hi3d:latest",
    last_error: null,
    nested: { api_token: "••••", token: "••••" },
  });
  expect((maskVastSecrets(sample) as typeof sample).api_token).toBe("••••");
  expect(sample.api_token).toBe("SAMPLE-RAW-TOKEN-42");
});

test("maskVastOutput survives a missing token, a plain URL and malformed JSON", () => {
  const noToken = '{"instance_id":"12345678","public_url":null}';
  expect(JSON.parse(maskVastOutput(noToken))).toEqual({ instance_id: "12345678", public_url: null });

  const url = "http://203.0.113.5:18188";
  expect(maskVastOutput(url)).toBe(url);

  const malformed = '{"instance_id": "12345678", "api_token": "MALFORMED-RAW-TOKEN"';
  const redacted = maskVastOutput(malformed);
  expect(redacted).not.toContain("MALFORMED-RAW-TOKEN");
  expect(redacted).toContain("12345678");

  expect(maskVastOutput("api_token=FORM-RAW-TOKEN")).not.toContain("FORM-RAW-TOKEN");
});

test("legacy action routes mask the CLI token and keep the other output fields", async () => {
  const dir = mkdtempSync(join(tmpdir(), "modefy-gpu-proxy-actions-"));
  const ctx = await boot({ HI3D_GPU_DAEMON_URL: "http://127.0.0.1:1", MODEFY_PYTHON: fakeCli }, dir);
  try {
    const stop = await fetch(ctx.url + "/api/vast/stop", { method: "POST" });
    expect(stop.status).toBe(200);
    const body = await jsonBody(stop);
    expect(body.ok).toBe(true);
    expect(body.action).toBe("stop");
    expect(JSON.stringify(body)).not.toContain("ROUTE-RAW-STOP-TOKEN");
    expect(JSON.stringify(body)).not.toContain("ROUTE-NESTED-RAW");
    const output = JSON.parse(body.output);
    expect(output.api_token).toBe("••••");
    expect(output.nested.api_token).toBe("••••");
    expect(output.instance_id).toBe("12345678");
    expect(output.public_url).toBe("http://127.0.0.1:18188");
    expect(output.in_use).toBe(false);
    expect(output.image).toBe("ghcr.io/example/hi3d:latest");

    const start = await jsonBody(await fetch(ctx.url + "/api/vast/start", { method: "POST" }));
    expect(start.output).toBe("http://203.0.113.5:18188");

    const destroy = await fetch(ctx.url + "/api/vast/destroy", { method: "POST" });
    expect(destroy.status).toBe(500);
    const failed = await jsonBody(destroy);
    expect(failed.ok).toBe(false);
    expect(JSON.stringify(failed)).not.toContain("ROUTE-STDERR-TOKEN");
    expect(failed.error).toContain("••••");
  } finally {
    ctx.proc.kill();
  }
}, 30_000);

test("the legacy sweep does not spawn while the pool is enabled by default", async () => {
  const dir = mkdtempSync(join(tmpdir(), "modefy-gpu-proxy-gate-"));
  const marker = join(dir, "sweep.marker");
  const fake = await fakeDaemon();
  const ctx = await boot(
    {
      HI3D_GPU_DAEMON_URL: fake.url,
      MODEFY_LEGACY_SWEEP_SCRIPT: sweepStub,
      MODEFY_SWEEP_MARKER: marker,
      HI3D_VAST_SWEEP_MS: "120",
      VAST_API_KEY: "dummy-key-123",
      HI3D_VAST_IMAGE: "ghcr.io/example/hi3d:latest",
    },
    dir,
  );
  try {
    await Bun.sleep(800);
    expect(existsSync(marker)).toBe(false);
    expect((await jsonBody(await fetch(ctx.url + "/healthz"))).gpu).toMatchObject({ enabled: true, reachable: true });
  } finally {
    ctx.proc.kill();
    fake.srv.close();
  }
}, 30_000);

test("the legacy sweep spawns only with HI3D_GPU_POOL=0", async () => {
  const dir = mkdtempSync(join(tmpdir(), "modefy-gpu-proxy-legacy-"));
  const marker = join(dir, "sweep.marker");
  const ctx = await boot(
    {
      HI3D_GPU_POOL: "0",
      MODEFY_LEGACY_SWEEP_SCRIPT: sweepStub,
      MODEFY_SWEEP_MARKER: marker,
      HI3D_VAST_SWEEP_MS: "120",
      VAST_API_KEY: "dummy-key-123",
      HI3D_VAST_IMAGE: "ghcr.io/example/hi3d:latest",
    },
    dir,
  );
  try {
    await waitFor("legacy sweep marker", () => existsSync(marker) && readFileSync(marker, "utf8").includes("--sweep"), 8_000);
    expect((await jsonBody(await fetch(ctx.url + "/healthz"))).gpu).toMatchObject({ enabled: false, reachable: false });
  } finally {
    ctx.proc.kill();
  }
}, 30_000);

test("a boot with an unreachable daemon reports it and starts no Vast sweep", async () => {
  const dir = mkdtempSync(join(tmpdir(), "modefy-gpu-proxy-norent-"));
  const marker = join(dir, "sweep.marker");
  const ctx = await boot(
    {
      HI3D_GPU_DAEMON_URL: "http://127.0.0.1:1",
      MODEFY_LEGACY_SWEEP_SCRIPT: sweepStub,
      MODEFY_SWEEP_MARKER: marker,
      HI3D_VAST_SWEEP_MS: "120",
      VAST_API_KEY: "dummy-key-123",
      HI3D_VAST_IMAGE: "ghcr.io/example/hi3d:latest",
    },
    dir,
  );
  try {
    await Bun.sleep(800);
    expect(existsSync(marker)).toBe(false);
  } finally {
    ctx.proc.kill();
  }
  const stderr = await new Response(ctx.proc.stderr as ReadableStream<Uint8Array>).text();
  expect(stderr).toContain("GPU manager unreachable");
  expect(stderr).toContain("Pool mode keeps the legacy renter/sweeper off");
}, 30_000);
