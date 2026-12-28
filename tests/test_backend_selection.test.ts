import { expect, test } from "bun:test";
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const serverEntry = join(import.meta.dir, "..", "server.ts");

function cleanEnv(extra: Record<string, string> = {}) {
  const env: Record<string, string | undefined> = { ...process.env };
  for (const key of [
    "HI3D_GPU_BACKEND",
    "HI3D_API_URL",
    "VAST_API_KEY",
    "HI3D_VAST_IMAGE",
    "HI3D_VAST_IMAGE_5090D",
    "MODEFY_VAST_COMFY_URL",
  ]) {
    delete env[key];
  }
  env.MODEFY_DATA = mkdtempSync(join(tmpdir(), "modefy-backend-"));
  env.PORT = String(28000 + Math.floor(Math.random() * 4000));
  return { ...env, ...extra };
}

async function resolvedBackend(extra: Record<string, string>) {
  const env = cleanEnv(extra);
  const proc = Bun.spawn([process.execPath, "run", serverEntry], {
    env,
    stdout: "ignore",
    stderr: "ignore",
  });
  const base = `http://127.0.0.1:${env.PORT}/Modefy`;
  try {
    for (let i = 0; i < 100; i++) {
      try {
        if ((await fetch(base + "/healthz")).ok) break;
      } catch {}
      await Bun.sleep(100);
    }
    const res = await fetch(base + "/api/config");
    expect(res.status).toBe(200);
    const body = (await res.json()) as { hi3d?: { backend?: string } };
    return body.hi3d?.backend;
  } finally {
    proc.kill();
    await proc.exited;
  }
}

const matrix: Array<{ name: string; env: Record<string, string>; expected: string }> = [
  { name: "unset without HI3D_API_URL resolves vast", env: {}, expected: "vast" },
  {
    name: "unset with HI3D_API_URL resolves static",
    env: { HI3D_API_URL: "http://127.0.0.1:18188" },
    expected: "static",
  },
  {
    name: "explicit static wins over HI3D_API_URL",
    env: { HI3D_GPU_BACKEND: "static", HI3D_API_URL: "http://127.0.0.1:18188" },
    expected: "static",
  },
  {
    name: "explicit static wins without HI3D_API_URL",
    env: { HI3D_GPU_BACKEND: "static" },
    expected: "static",
  },
  {
    name: "explicit vast ignores HI3D_API_URL",
    env: { HI3D_GPU_BACKEND: "vast", HI3D_API_URL: "http://127.0.0.1:18188" },
    expected: "vast",
  },
  {
    name: "explicit modal wins over HI3D_API_URL",
    env: { HI3D_GPU_BACKEND: "modal", HI3D_API_URL: "http://127.0.0.1:18188" },
    expected: "modal",
  },
];

for (const row of matrix) {
  test(row.name, async () => {
    expect(await resolvedBackend(row.env)).toBe(row.expected);
  });
}

for (const value of ["bogus", "moda", "modal,static"]) {
  test(`invalid HI3D_GPU_BACKEND=${value} fails clearly`, async () => {
    const env = cleanEnv({ HI3D_GPU_BACKEND: value });
    const proc = Bun.spawn([process.execPath, "run", serverEntry], {
      env,
      stdout: "ignore",
      stderr: "pipe",
    });
    const result = await Promise.race([
      proc.exited.then(async (code) => ({ code, stderr: await new Response(proc.stderr).text() })),
      Bun.sleep(10_000).then(() => null),
    ]);
    if (!result) proc.kill();
    expect(result).not.toBeNull();
    expect(result!.code).not.toBe(0);
    expect(result!.stderr).toContain("Invalid HI3D_GPU_BACKEND");
    expect(result!.stderr).toContain("expected static, vast or modal");
  }, 15_000);
}
