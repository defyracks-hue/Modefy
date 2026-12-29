import { afterAll, beforeAll, expect, test } from "bun:test";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";

// The queue's parallel limit comes from the GPU daemon and the pipeline is a
// separate process, so both are replaced here: a fake /settings and a stub that
// parks in the job dir reporting its pid, which makes "two jobs running" mean
// two distinct live processes.
const work = mkdtempSync(join(tmpdir(), "modefy-parallel-"));
const data = join(work, "data");
const jobs = join(data, "jobs");
const stub = join(work, "stub_pipeline.py");
const port = 26000 + Math.floor(Math.random() * 3000);
const base = "http://127.0.0.1:" + port + "/Modefy";

const a = "jobpaaaaaa";
const b = "jobpbbbbbb";
const c = "jobpcccccc";
const d = "jobpdddddd";

let daemon: { url: string; close: () => void };
let server: ReturnType<typeof Bun.spawn>;

function writeStub() {
  writeFileSync(
    stub,
    [
      "import os, sys, time",
      "argv = sys.argv[1:]",
      "job_dir = argv[argv.index('--dir') + 1] if '--dir' in argv else '.'",
      "with open(os.path.join(job_dir, 'stub.pid'), 'w') as fh:",
      "    fh.write(str(os.getpid()))",
      "print('@@PROGRESS 5 Stub pipeline running', flush=True)",
      "deadline = time.time() + float(os.environ.get('MODEFY_STUB_SECONDS', '120'))",
      "while time.time() < deadline:",
      "    if os.path.exists(os.path.join(job_dir, 'stub.finish')):",
      "        print('@@RESULT {\"stats\":{\"stub\":true},\"files\":{\"model.stl\":\"model.stl\"},\"engine\":\"Stub\"}', flush=True)",
      "        sys.exit(0)",
      "    time.sleep(0.05)",
      "sys.exit(0)",
      "",
    ].join("\n"),
  );
}

function writeJob(id: string) {
  mkdirSync(join(jobs, id), { recursive: true });
  writeFileSync(join(jobs, id, "input.png"), Buffer.alloc(128, 3));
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
      options: { path: "direct", heightMm: 100 },
      source: "input.png",
      files: {},
    }),
  );
}

async function boot(env: Record<string, string>, dataDir: string) {
  const listenPort = 26000 + Math.floor(Math.random() * 3000);
  const proc = Bun.spawn([process.execPath, "run", join(import.meta.dir, "..", "server.ts")], {
    env: {
      ...process.env,
      PORT: String(listenPort),
      MODEFY_DATA: dataDir,
      MODEFY_PYTHON: "/usr/bin/python3",
      MODEFY_PIPELINE_SCRIPT: stub,
      MODEFY_STUB_SECONDS: "120",
      ...env,
    },
    stdout: "ignore",
    stderr: "pipe",
  });
  const url = "http://127.0.0.1:" + listenPort + "/Modefy";
  for (let i = 0; i < 200; i++) {
    try {
      if ((await fetch(url + "/healthz")).ok) return { proc, url };
    } catch {}
    await Bun.sleep(100);
  }
  proc.kill();
  throw new Error("server did not start on " + listenPort);
}

async function fakeDaemon(maxParallel: number) {
  const hits: string[] = [];
  const srv = createServer((req, res) => {
    hits.push(req.method + " " + req.url);
    if (req.method === "GET" && req.url === "/settings") {
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify({ max_parallel_jobs: maxParallel, max_instances: 2 }));
      return;
    }
    res.writeHead(404, { "content-type": "application/json" });
    res.end("{}");
  });
  const p = 30000 + Math.floor(Math.random() * 3000);
  await new Promise<void>((resolve) => srv.listen(p, "127.0.0.1", resolve));
  return { url: "http://127.0.0.1:" + p, hits, close: () => srv.close() };
}

async function waitFor<T>(label: string, fn: () => Promise<T> | T, timeoutMs = 15_000): Promise<T> {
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

async function jobStatus(url: string, id: string): Promise<string> {
  const res = await fetch(`${url}/api/jobs/${id}`);
  const body = (await res.json()) as { job?: { status?: string } };
  return String(body.job?.status ?? "missing");
}

async function activeIds(url: string): Promise<string[]> {
  const body = (await (await fetch(url + "/healthz")).json()) as { activeIds?: string[] };
  return Array.isArray(body.activeIds) ? body.activeIds : [];
}

async function stubPid(dataDir: string, id: string): Promise<number | null> {
  const file = join(dataDir, "jobs", id, "stub.pid");
  if (!existsSync(file)) return null;
  const raw = readFileSync(file, "utf8").trim();
  const pid = Number(raw);
  return Number.isInteger(pid) && pid > 0 ? pid : null;
}

function alive(pid: number): boolean {
  try {
    process.kill(pid, 0);
    return true;
  } catch {
    return false;
  }
}

async function runningPid(dataDir: string, id: string): Promise<number> {
  return waitFor(`pid file for ${id}`, async () => {
    const pid = await stubPid(dataDir, id);
    return pid && alive(pid) ? pid : null;
  });
}

async function confirm(url: string, id: string) {
  const res = await fetch(`${url}/api/jobs/${id}/confirm`, { method: "POST" });
  if (res.status !== 200) throw new Error(`confirm ${id} answered ${res.status}: ${await res.text()}`);
}

beforeAll(async () => {
  writeStub();
  for (const id of [a, b, c, d]) writeJob(id);
  daemon = await fakeDaemon(2);

  server = Bun.spawn([process.execPath, "run", join(import.meta.dir, "..", "server.ts")], {
    env: {
      ...process.env,
      PORT: String(port),
      MODEFY_DATA: data,
      MODEFY_PYTHON: "/usr/bin/python3",
      MODEFY_PIPELINE_SCRIPT: stub,
      MODEFY_STUB_SECONDS: "120",
      HI3D_GPU_DAEMON_URL: daemon.url,
    },
    stdout: "ignore",
    stderr: "ignore",
  });
  for (let i = 0; i < 200; i++) {
    try {
      if ((await fetch(base + "/healthz")).ok) return;
    } catch {}
    await Bun.sleep(100);
  }
  throw new Error("server did not start");
}, 40_000);

afterAll(() => {
  server?.kill();
  daemon?.close();
});

test(
  "max_parallel_jobs=2 runs two jobs as two distinct live processes",
  async () => {
    await confirm(base, a);
    await confirm(base, b);
    const [pidA, pidB] = await Promise.all([runningPid(data, a), runningPid(data, b)]);
    expect(pidA).not.toBe(pidB);
    expect(alive(pidA)).toBe(true);
    expect(alive(pidB)).toBe(true);

    const ids = await activeIds(base);
    expect(ids.length).toBe(2);
    expect(new Set(ids)).toEqual(new Set([a, b]));
    expect(await jobStatus(base, a)).toBe("running");
    expect(await jobStatus(base, b)).toBe("running");

    await confirm(base, c);
    expect(await jobStatus(base, c)).toBe("queued");
    await Bun.sleep(300);
    expect(await stubPid(data, c)).toBeNull();
    expect((await activeIds(base)).length).toBe(2);
  },
  30_000,
);

test(
  "finishing a job starts the next queued job, in order",
  async () => {
    const pidB = await runningPid(data, b);
    writeFileSync(join(jobs, a, "stub.finish"), "done");
    expect(await waitFor("job a to finish", async () => (await jobStatus(base, a)) === "done")).toBe(true);
    expect(await waitFor("job c to start", async () => (await jobStatus(base, c)) === "running")).toBe(true);

    const pidC = await runningPid(data, c);
    expect(pidC).not.toBe(pidB);
    expect(alive(pidC)).toBe(true);
    expect(await runningPid(data, b)).toBe(pidB);
    expect(new Set(await activeIds(base))).toEqual(new Set([b, c]));
  },
  30_000,
);

test(
  "cancelling a running job frees exactly one slot",
  async () => {
    await confirm(base, d);
    expect(await jobStatus(base, d)).toBe("queued");
    const queuedPid = await stubPid(data, d);
    expect(queuedPid).toBeNull();

    const pidC = await runningPid(data, c);
    const pidB = await runningPid(data, b);
    const res = await fetch(`${base}/api/jobs/${c}`, { method: "DELETE" });
    expect(res.status).toBe(200);
    const { job } = (await res.json()) as { job: { status: string } };
    expect(job.status).toBe("cancelled");

    expect(await waitFor("cancelled pid to exit", () => !alive(pidC))).toBe(true);
    expect(alive(pidB)).toBe(true);
    expect(await waitFor("job d to start", async () => (await jobStatus(base, d)) === "running")).toBe(true);
    const pidD = await runningPid(data, d);
    expect(pidD).not.toBe(pidB);
    expect(pidD).not.toBe(pidC);

    const ids = await waitFor("two slots again", async () => {
      const list = await activeIds(base);
      return list.length === 2 ? list : null;
    });
    expect(new Set(ids)).toEqual(new Set([b, d]));
    expect(await jobStatus(base, c)).toBe("cancelled");
    expect(await jobStatus(base, a)).toBe("done");
  },
  30_000,
);

test(
  "max_parallel_jobs=1 keeps the second job queued until the first ends",
  async () => {
    const fake = await fakeDaemon(1);
    const dir = mkdtempSync(join(tmpdir(), "modefy-parallel-one-"));
    mkdirSync(join(dir, "jobs"), { recursive: true });
    const one = "jobpone1x";
    const two = "jobptwo2x";
    for (const id of [one, two]) {
      mkdirSync(join(dir, "jobs", id), { recursive: true });
      writeFileSync(join(dir, "jobs", id, "input.png"), Buffer.alloc(128, 4));
      writeFileSync(
        join(dir, "jobs", id, "job.json"),
        JSON.stringify({
          id,
          createdAt: new Date().toISOString(),
          status: "review",
          phase: "review",
          name: id,
          engine: "Hi3D v1.0",
          options: { path: "direct" },
          source: "input.png",
          files: {},
        }),
      );
    }
    const ctx = await boot({ HI3D_GPU_DAEMON_URL: fake.url }, dir);
    try {
      await confirm(ctx.url, one);
      await confirm(ctx.url, two);
      await runningPid(dir, one);
      expect(await jobStatus(ctx.url, two)).toBe("queued");
      await Bun.sleep(300);
      expect(await stubPid(dir, two)).toBeNull();
      expect(await activeIds(ctx.url)).toEqual([one]);
      expect(fake.hits).toContain("GET /settings");

      writeFileSync(join(dir, "jobs", one, "stub.finish"), "done");
      expect(await waitFor("second job to start", async () => (await jobStatus(ctx.url, two)) === "running")).toBe(true);
      await runningPid(dir, two);
    } finally {
      ctx.proc.kill();
      fake.close();
    }
  },
  40_000,
);

test(
  "an unreachable GPU manager falls back to one job at a time and says why",
  async () => {
    const dir = mkdtempSync(join(tmpdir(), "modefy-parallel-down-"));
    mkdirSync(join(dir, "jobs"), { recursive: true });
    for (const id of [a, b]) {
      mkdirSync(join(dir, "jobs", id), { recursive: true });
      writeFileSync(join(dir, "jobs", id, "input.png"), Buffer.alloc(128, 5));
      writeFileSync(
        join(dir, "jobs", id, "job.json"),
        JSON.stringify({
          id,
          createdAt: new Date().toISOString(),
          status: "review",
          phase: "review",
          name: id,
          engine: "Hi3D v1.0",
          options: { path: "direct" },
          source: "input.png",
          files: {},
        }),
      );
    }
    const ctx = await boot({ HI3D_GPU_DAEMON_URL: "http://127.0.0.1:1" }, dir);
    try {
      await confirm(ctx.url, a);
      await confirm(ctx.url, b);
      await runningPid(dir, a);
      expect(await jobStatus(ctx.url, b)).toBe("queued");
      expect(await activeIds(ctx.url)).toEqual([a]);
    } finally {
      ctx.proc.kill();
    }
    const stderr = await new Response(ctx.proc.stderr as ReadableStream<Uint8Array>).text();
    expect(stderr).toContain("unreachable");
    expect(stderr).toContain("running 1 job at a time");
  },
  40_000,
);
