import { afterAll, expect, test } from "bun:test";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { basename, join } from "node:path";

const ROOT = join(import.meta.dir, "..");
const work = mkdtempSync(join(tmpdir(), "modefy-restyle-fallback-"));
const data = join(work, "data");
const jobId = "restylefallback";
const logFile = join(work, "spawn.log");
const stubPipeline = join(work, "stub_pipeline.js");
const TINY_PNG = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Y9Z9ZkAAAAASUVORK5CYII=",
  "base64",
);

writeFileSync(
  stubPipeline,
  `import { appendFileSync } from "node:fs";
const args = process.argv.slice(2);
const value = (flag) => args[args.indexOf(flag) + 1];
const stage = value("--stage");
appendFileSync(process.env.TEST_SPAWN_LOG, JSON.stringify({ stage, image: value("--image") }) + "\\n");
if (stage === "restyle") {
  console.error("content moderated");
  process.exit(1);
}
console.log('@@RESULT {"files":{"stl":"model.stl"},"engine":"Hi3D v1.0"}');
process.exit(0);
`,
);

mkdirSync(join(data, "jobs", jobId), { recursive: true });
writeFileSync(join(data, "jobs", jobId, "input.png"), TINY_PNG);
writeFileSync(join(data, "jobs", jobId, "restyled.png"), TINY_PNG);
writeFileSync(
  join(data, "jobs", jobId, "job.json"),
  JSON.stringify({
    id: jobId,
    createdAt: "2026-12-29T10:25:00.000Z",
    name: "restyle fallback",
    status: "review",
    stage: "Review restyled image",
    progress: 0,
    phase: "review",
    engine: "Hi3D v1.0",
    source: "input.png",
    options: {
      engine: "hi3d",
      path: "direct",
      heightMm: 120,
      restylePrompt: "Remove background",
      restyleStrength: 0.5,
    },
    restyled: { image: "restyled.png", provider: "Cloudflare FLUX 2" },
    chat: [],
  }),
);

const port = 35000 + Math.floor(Math.random() * 5000);
const base = `http://127.0.0.1:${port}/Modefy`;
const proc = Bun.spawn([process.execPath, "run", join(ROOT, "server.ts")], {
  cwd: ROOT,
  env: {
    ...process.env,
    PORT: String(port),
    MODEFY_DATA: data,
    MODEFY_PYTHON: process.execPath,
    MODEFY_PIPELINE_SCRIPT: stubPipeline,
    TEST_SPAWN_LOG: logFile,
    CLOUDFLARE_ACCOUNT_ID: "test-account",
    CLOUDFLARE_API_TOKEN: "test-token",
    HI3D_GPU_BACKEND: "modal",
    MODAL_TOKEN_ID: "ak-test-1234",
    MODAL_TOKEN_SECRET: "as-test-9876",
  },
  stdout: "ignore",
  stderr: "ignore",
});

async function waitFor<T>(read: () => T | Promise<T | undefined | false>, timeoutMs = 15_000): Promise<T> {
  for (let i = 0; i < timeoutMs / 50; i++) {
    const value = await read();
    if (value) return value;
    await Bun.sleep(50);
  }
  throw new Error("timed out waiting for condition");
}

async function job(): Promise<Record<string, any>> {
  const body = (await (await fetch(`${base}/api/jobs/${jobId}`)).json()) as { job?: Record<string, any> };
  return body.job || {};
}

function spawns(): Array<{ stage: string; image: string }> {
  if (!existsSync(logFile)) return [];
  return readFileSync(logFile, "utf8")
    .split("\n")
    .filter(Boolean)
    .map((line) => JSON.parse(line));
}

afterAll(async () => {
  try {
    proc.kill();
  } catch {}
  await Promise.race([proc.exited, Bun.sleep(2_000)]);
  rmSync(work, { recursive: true, force: true });
});

test("a failed restyle clears the old restyled image so confirm sends the original photo", async () => {
  await waitFor(async () => {
    try {
      return (await fetch(`${base}/healthz`)).ok;
    } catch {
      return false;
    }
  });

  const started = await fetch(`${base}/api/jobs/${jobId}/restyle`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ prompt: "Change the background", changeStrength: 0.5 }),
  });
  expect(started.status).toBe(200);

  const failed = await waitFor(async () => {
    const current = await job();
    if (current.status === "review" && !current.restyled && String(current.restyleError || "").includes("content moderated")) {
      return current;
    }
    return false;
  });
  expect(failed.restyled).toBeUndefined();
  expect(failed.stage).toBe("Review source");

  const confirmed = await fetch(`${base}/api/jobs/${jobId}/confirm`, { method: "POST" });
  expect(confirmed.status).toBe(200);
  const body = (await confirmed.json()) as { job: { chat?: Array<{ text: string }> } };
  const confirmText = (body.job.chat || []).map((m) => m.text).join("\n");
  expect(confirmText).toContain("original photo");

  const render = await waitFor(() => spawns().find((entry) => entry.stage === "render"));
  expect(basename(render.image)).toBe("input.png");
}, 30_000);
