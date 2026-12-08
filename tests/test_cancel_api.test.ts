import { afterAll, beforeAll, expect, test } from "bun:test";
import { mkdtempSync, mkdirSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";

const work = mkdtempSync(join(tmpdir(), "modefy-cancel-"));
const data = join(work, "data");
const jobs = join(data, "jobs");
const port = 21000 + Math.floor(Math.random() * 4000);
const boxPort = 25000 + Math.floor(Math.random() * 4000);
const base = "http://127.0.0.1:" + port + "/Modefy";

const withCheckpoint = "jobdddd";
const withoutCheckpoint = "jobeeee";
const stale = "jobffff";

const boxHits: string[] = [];
let box: ReturnType<typeof createServer>;
let server: ReturnType<typeof Bun.spawn>;

function jobFile(id: string, job: Record<string, unknown>) {
  writeFileSync(join(jobs, id, "job.json"), JSON.stringify({ id, createdAt: "2026-12-08T10:00:00Z", name: id, engine: "Hi3D v1.0", options: {}, ...job }));
}

beforeAll(async () => {
  for (const id of [withCheckpoint, withoutCheckpoint, stale]) mkdirSync(join(jobs, id), { recursive: true });
  jobFile(withCheckpoint, {
    status: "failed", stage: "Interrupted", progress: 90, phase: "render", resumable: true,
    stats: { hi3dBoxJob: "aaaa1111bbbb" },
  });
  writeFileSync(join(jobs, withCheckpoint, "hi3d_refined.glb"), Buffer.alloc(2048, 7));
  jobFile(withoutCheckpoint, { status: "failed", stage: "Failed", progress: 32, phase: "render" });
  jobFile(stale, { status: "running", stage: "Hi3D refinement 40%", progress: 40, phase: "render" });

  box = createServer((req, res) => {
    boxHits.push(req.method + " " + req.url);
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ ok: true }));
  });
  await new Promise<void>((resolve) => box.listen(boxPort, "127.0.0.1", resolve));

  server = Bun.spawn([process.execPath, "run", join(import.meta.dir, "..", "server.ts")], {
    env: {
      ...process.env,
      PORT: String(port),
      MODEFY_DATA: data,
      HI3D_API_URL: "http://127.0.0.1:" + boxPort,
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
  box?.close();
});

test("a cancelled job stays resumable when a checkpoint exists", async () => {
  jobFile(withCheckpoint, {
    status: "running", stage: "Hi3D refinement 90%", progress: 90, phase: "render",
    stats: { hi3dBoxJob: "aaaa1111bbbb" },
  });
  const res = await fetch(base + "/api/jobs/" + withCheckpoint, { method: "DELETE" });
  expect(res.status).toBe(200);
  const { job } = await res.json();
  expect(job.status).toBe("cancelled");
  expect(job.resumable).toBe(true);
});

test("a cancel kills the GPU box job so the queue is not blocked", async () => {
  await Bun.sleep(200);
  expect(boxHits).toContain("POST /jobs/aaaa1111bbbb/cancel");
});

test("cancelling a job with no checkpoint is not resumable", async () => {
  jobFile(withoutCheckpoint, { status: "running", stage: "Loading model", progress: 3, phase: "render" });
  const res = await fetch(base + "/api/jobs/" + withoutCheckpoint, { method: "DELETE" });
  const { job } = await res.json();
  expect(job.status).toBe("cancelled");
  expect(job.resumable).toBe(false);
});

test("a job left running by a restart is marked interrupted and resumable", async () => {
  const { job } = await (await fetch(base + "/api/jobs/" + stale)).json();
  expect(job.status).toBe("failed");
  expect(job.resumable).toBe(true);
  expect(String(job.error)).toContain("restarted");
});
