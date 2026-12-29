import { afterAll, beforeAll, expect, test } from "bun:test";
import { mkdtempSync, mkdirSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const work = mkdtempSync(join(tmpdir(), "modefy-resume-"));
const data = join(work, "data");
const jobs = join(data, "jobs");
const port = 17000 + Math.floor(Math.random() * 4000);
const finished = "jobaaaaaaa";
const interrupted = "jobbbbbbbb";
const clean = "jobccccccc";
const base = "http://127.0.0.1:" + port + "/Modefy";
let server: ReturnType<typeof Bun.spawn>;

beforeAll(async () => {
  for (const id of [finished, interrupted, clean]) mkdirSync(join(jobs, id), { recursive: true });
  writeFileSync(
    join(jobs, finished, "job.json"),
    JSON.stringify({ id: finished, createdAt: "2026-12-07T10:00:00Z", status: "failed", stage: "Interrupted", progress: 90, name: "a", engine: "Hi3D v1.0", options: {}, resumable: true, error: "stopped" }),
  );
  writeFileSync(join(jobs, finished, "hi3d_refined.glb"), Buffer.alloc(2048, 7));
  writeFileSync(join(jobs, finished, "model.stl"), Buffer.alloc(64, 1));
  writeFileSync(
    join(jobs, interrupted, "job.json"),
    JSON.stringify({ id: interrupted, createdAt: "2026-12-07T09:00:00Z", status: "failed", stage: "Interrupted", progress: 12, name: "b", engine: "Hi3D v1.0", options: {}, resumable: true, error: "no artifacts" }),
  );
  writeFileSync(
    join(jobs, clean, "job.json"),
    JSON.stringify({ id: clean, createdAt: "2026-12-07T08:00:00Z", status: "failed", stage: "Failed", progress: 5, name: "c", engine: "Hi3D v1.0", options: {}, error: "plain failure" }),
  );

  server = Bun.spawn([process.execPath, "run", join(import.meta.dir, "..", "server.ts")], {
    env: { ...process.env, PORT: String(port), MODEFY_DATA: data },
    stdout: "ignore",
    stderr: "ignore",
  });
  for (let i = 0; i < 200; i++) {
    try {
      const res = await fetch(base + "/healthz");
      if (res.ok) return;
    } catch {}
    await Bun.sleep(100);
  }
  throw new Error("server did not start");
}, 40_000);

afterAll(() => server?.kill());

test("an interrupted job exposes the artifacts already on disk", async () => {
  const res = await fetch(base + "/api/jobs/" + finished);
  const { job } = await res.json();
  expect(job.resumable).toBe(true);
  expect(job.files["hi3d_refined.glb"]).toBe("hi3d_refined.glb");
  expect(job.files["model.stl"]).toBe("model.stl");

  const dl = await fetch(base + "/api/jobs/" + finished + "/files/hi3d_refined.glb");
  expect(dl.status).toBe(200);
  expect((await dl.arrayBuffer()).byteLength).toBe(2048);
});

test("resume is refused for a plain failure", async () => {
  const res = await fetch(base + "/api/jobs/" + clean + "/resume", { method: "POST" });
  expect(res.status).toBe(409);
});

test("resume queues the job marked resumable", async () => {
  const res = await fetch(base + "/api/jobs/" + finished + "/resume", { method: "POST" });
  expect(res.status).toBe(200);
  const { job } = await res.json();
  expect(job.resumable).toBeUndefined();
  expect(job.status === "queued" || job.status === "running").toBe(true);
});
