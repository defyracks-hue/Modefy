import { afterAll, expect, test } from "bun:test";
import { existsSync, mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const ROOT = join(import.meta.dir, "..");
const work = mkdtempSync(join(tmpdir(), "modefy-modal-settings-"));
const stubPipeline = join(work, "stub_pipeline.js");

writeFileSync(stubPipeline, "await Bun.sleep(20);\nprocess.exit(0);\n");

const MODAL_ID = "ak-test-1234";
const MODAL_SECRET = "as-test-9876";
const MASKED_ID = "••••1234";
const MASKED_SECRET = "••••9876";

const TINY_PNG = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Y9Z9ZkAAAAASUVORK5CYII=",
  "base64",
);

const CLEAN_ENV_KEYS = [
  "HI3D_GPU_BACKEND",
  "HI3D_API_URL",
  "HI3D_API_TOKEN",
  "VAST_API_KEY",
  "HI3D_VAST_IMAGE",
  "HI3D_VAST_IMAGE_5090D",
  "HI3D_VAST_IDLE_SECONDS",
  "MODEFY_VAST_COMFY_URL",
  "HI3D_GPU_POOL",
  "HI3D_GPU_DAEMON_URL",
  "HI3D_GPU_DAEMON_PORT",
  "HI3D_GPU_DAEMON_AUTOSTART",
  "MODAL_TOKEN_ID",
  "MODAL_TOKEN_SECRET",
  "MODAL_APP_NAME",
  "MODAL_IMAGE_NAME",
  "MODAL_VOLUME_NAME",
  "MODAL_MAX_CONCURRENT_JOBS",
  "MODAL_SANDBOX_TIMEOUT",
  "MODAL_GPU",
  "MODAL_B300_IMAGE",
  "MODAL_PY",
  "MODAL_POLL_SECONDS",
  "MODEFY_MODAL_KEEPALIVE_SECONDS",
  "MODEFY_STALL_INTERVAL_MS",
  "MODEFY_STALL_CHECK_MS",
  "MODEFY_PIPELINE_SCRIPT",
  "MODEFY_PYTHON",
  "CLOUDFLARE_ACCOUNT_ID",
  "CLOUDFLARE_API_TOKEN",
  "BFL_API_KEY",
  "BFL_FLUX_MODEL",
  "CF_FLUX_MODEL",
  "KAGGLE_API_TOKEN",
  "KAGGLE_USERNAME",
  "KAGGLE_WEIGHTS_DATASET",
  "HY3D_WEIGHTS_DIR",
  "HUNYUAN_WEIGHTS_DIR",
  "COMFY_URL",
  "NOTIFY_SOCKET",
];

type ServerCtx = {
  proc: ReturnType<typeof Bun.spawn>;
  base: string;
  data: string;
  port: number;
  stdout: Promise<string>;
  stderr: Promise<string>;
};

function cleanEnv(extra: Record<string, string> = {}) {
  const env: Record<string, string | undefined> = { ...process.env };
  for (const key of CLEAN_ENV_KEYS) delete env[key];
  return {
    ...env,
    MODEFY_PYTHON: process.execPath,
    MODEFY_PIPELINE_SCRIPT: stubPipeline,
    HI3D_GPU_DAEMON_URL: "http://127.0.0.1:1",
    ...extra,
  };
}

async function startServer(extra: Record<string, string> = {}, dataDir?: string): Promise<ServerCtx> {
  const data = dataDir || mkdtempSync(join(work, "data-"));
  const port = 33000 + Math.floor(Math.random() * 6000);
  const env = cleanEnv({ PORT: String(port), MODEFY_DATA: data, ...extra });
  const proc = Bun.spawn([process.execPath, "run", join(ROOT, "server.ts")], {
    cwd: ROOT,
    env,
    stdout: "pipe",
    stderr: "pipe",
  });
  const stdout = new Response(proc.stdout as ReadableStream<Uint8Array>).text();
  const stderr = new Response(proc.stderr as ReadableStream<Uint8Array>).text();
  const base = `http://127.0.0.1:${port}/Modefy`;
  for (let i = 0; i < 200; i++) {
    try {
      if ((await fetch(base + "/healthz")).ok) return { proc, base, data, port, stdout, stderr };
    } catch {}
    await Bun.sleep(50);
  }
  proc.kill();
  const [out, err] = await Promise.all([stdout, stderr]);
  throw new Error(`server did not start on ${port}\nstdout: ${out.slice(-500)}\nstderr: ${err.slice(-1000)}`);
}

async function stopServer(srv: ServerCtx) {
  try {
    srv.proc.kill();
  } catch {}
  const exited = await Promise.race([
    srv.proc.exited.then(() => true),
    Bun.sleep(2_000).then(() => false),
  ]);
  if (!exited) {
    try {
      srv.proc.kill("SIGKILL");
    } catch {}
    await Promise.race([srv.proc.exited, Bun.sleep(1_000)]);
  }
  const [stdout, stderr] = await Promise.all([srv.stdout, srv.stderr]);
  return { stdout, stderr };
}

async function readJson(res: Response) {
  const text = await res.text();
  return { res, text, body: text ? JSON.parse(text) : null };
}

async function getJson(url: string, init?: RequestInit) {
  return readJson(await fetch(url, init));
}

async function putSettings(base: string, payload: unknown) {
  return readJson(
    await fetch(base + "/api/settings", {
      method: "PUT",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    }),
  );
}

function expectNoSecrets(text: string, secrets: string[]) {
  for (const secret of secrets) expect(text).not.toContain(secret);
}

async function createJob(base: string, fields: Record<string, string> = {}) {
  const form = new FormData();
  form.append("image", new Blob([TINY_PNG], { type: "image/png" }), "tiny.png");
  for (const [key, value] of Object.entries(fields)) form.append(key, value);
  const res = await fetch(base + "/api/jobs", { method: "POST", body: form });
  const text = await res.text();
  expect(res.status).toBe(201);
  return JSON.parse(text).job;
}

async function chat(base: string, id: string, message: string) {
  const out = await readJson(
    await fetch(base + `/api/jobs/${id}/chat`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ message }),
    }),
  );
  expect(out.res.status).toBe(200);
  return out.body;
}

function chatText(job: { chat?: Array<{ text: string }> }) {
  return (job.chat || []).map((message) => message.text).join("\n");
}

afterAll(() => {
  rmSync(work, { recursive: true, force: true });
});

test("GET /api/config keeps legacy Hi3D fields and reports Modal defaults without tokens", async () => {
  const srv = await startServer({ HI3D_GPU_BACKEND: "modal" });
  try {
    const cfg = await getJson(srv.base + "/api/config");
    expect(cfg.res.status).toBe(200);
    const hi3d = cfg.body.hi3d;
    expect(hi3d.apiUrl).toBeNull();
    expect(hi3d.licenseNote).toBe(
      'Hi3D v1.0 is geometry-only; commercial integrations must display "Powered by Hi3D 1.0".',
    );
    expect(hi3d.vast).toEqual({
      configured: false,
      apiKeySet: false,
      imageSet: false,
      idleSeconds: 300,
    });
    expect(hi3d.backend).toBe("modal");
    expect(hi3d.configured).toBe(false);
    expect(hi3d.modal).toMatchObject({
      configured: false,
      gpu: "H200",
      app: "modefy-hi3d",
      image: "modefy-hi3d-runtime",
      volume: "modefy-hi3d-data",
      maxConcurrent: 1,
      timeoutSeconds: 1800,
    });
    expect(hi3d.modal.tokenId).toEqual({ set: false, hint: null, source: null });
    expect(hi3d.modal.tokenSecret).toEqual({ set: false, hint: null, source: null });

    const settings = await getJson(srv.base + "/api/settings");
    expect(settings.res.status).toBe(200);
    expect(settings.body.hi3dBackend).toEqual({ value: "modal", resolved: "modal", source: "env" });
    expect(settings.body.modal).toEqual({
      tokenId: { set: false, hint: null, source: null },
      tokenSecret: { set: false, hint: null, source: null },
      gpu: "H200",
    });
  } finally {
    await stopServer(srv);
  }
}, 15_000);

test("saving Modal tokens returns masked hints, updates config, and never leaks to responses or logs", async () => {
  const data = mkdtempSync(join(work, "persist-"));
  const srv = await startServer({}, data);
  let logs: { stdout: string; stderr: string };
  try {
    const saved = await putSettings(srv.base, {
      modalTokenId: MODAL_ID,
      modalTokenSecret: MODAL_SECRET,
      hi3dBackend: "modal",
    });
    expect(saved.res.status).toBe(200);
    expect(saved.body.modal.tokenId).toEqual({ set: true, hint: MASKED_ID, source: "settings" });
    expect(saved.body.modal.tokenSecret).toEqual({ set: true, hint: MASKED_SECRET, source: "settings" });
    expect(saved.body.hi3dBackend).toEqual({ value: "modal", resolved: "modal", source: "settings" });
    expectNoSecrets(saved.text, [MODAL_ID, MODAL_SECRET]);

    const settings = await getJson(srv.base + "/api/settings");
    expect(settings.res.status).toBe(200);
    expect(settings.body.modal.tokenId.hint).toBe(MASKED_ID);
    expect(settings.body.modal.tokenSecret.hint).toBe(MASKED_SECRET);
    expectNoSecrets(settings.text, [MODAL_ID, MODAL_SECRET]);

    const cfg = await getJson(srv.base + "/api/config");
    expect(cfg.res.status).toBe(200);
    expect(cfg.body.hi3d.backend).toBe("modal");
    expect(cfg.body.hi3d.configured).toBe(true);
    expect(cfg.body.hi3d.modal.configured).toBe(true);
    expect(cfg.body.hi3d.modal.tokenId.hint).toBe(MASKED_ID);
    expect(cfg.body.hi3d.modal.tokenSecret.hint).toBe(MASKED_SECRET);
    expectNoSecrets(cfg.text, [MODAL_ID, MODAL_SECRET]);

    const settingsFile = join(data, "settings.json");
    expect(JSON.parse(readFileSync(settingsFile, "utf8"))).toMatchObject({
      MODAL_TOKEN_ID: MODAL_ID,
      MODAL_TOKEN_SECRET: MODAL_SECRET,
      HI3D_GPU_BACKEND: "modal",
    });
    expect(statSync(settingsFile).mode & 0o777).toBe(0o600);
  } finally {
    logs = await stopServer(srv);
  }
  expectNoSecrets(logs.stdout + "\n" + logs.stderr, [MODAL_ID, MODAL_SECRET]);

  const restarted = await startServer({}, data);
  let logs2: { stdout: string; stderr: string };
  try {
    const cfg = await getJson(restarted.base + "/api/config");
    expect(cfg.body.hi3d.backend).toBe("modal");
    expect(cfg.body.hi3d.modal.configured).toBe(true);
    expect(cfg.body.hi3d.modal.tokenId.hint).toBe(MASKED_ID);
    expect(cfg.body.hi3d.modal.tokenSecret.hint).toBe(MASKED_SECRET);
    expectNoSecrets(cfg.text, [MODAL_ID, MODAL_SECRET]);
  } finally {
    logs2 = await stopServer(restarted);
  }
  expectNoSecrets(logs2.stdout + "\n" + logs2.stderr, [MODAL_ID, MODAL_SECRET]);
}, 20_000);

test("PUT /api/settings preserves Vast and FLUX fields while saving Modal settings", async () => {
  const srv = await startServer();
  try {
    const vastKey = "vast-test-key-123456";
    const cfToken = "cf-test-token-1234567890";
    const bflKey = "bfl-test-key-12345678";
    const saved = await putSettings(srv.base, {
      vastApiKey: vastKey,
      hi3dApiUrl: "https://hi3d.example.test",
      vastComfyUrl: "https://comfy.example.test/",
      vastImage: "ghcr.io/example/modefy-hi3d:latest",
      vastImage5090d: "ghcr.io/example/modefy-hi3d:sm120",
      cloudflareAccountId: "0123456789abcdef0123456789abcdef",
      cloudflareApiToken: cfToken,
      bflApiKey: bflKey,
      modalTokenId: MODAL_ID,
      modalTokenSecret: MODAL_SECRET,
      hi3dBackend: "modal",
    });
    expect(saved.res.status).toBe(200);
    expect(saved.body.vastApiKey).toEqual({ set: true, hint: "••••3456", source: "settings" });
    expect(saved.body.hi3dApiUrl.value).toBe("https://hi3d.example.test");
    expect(saved.body.vastComfyUrl.value).toBe("https://comfy.example.test");
    expect(saved.body.vastImage.value).toBe("ghcr.io/example/modefy-hi3d:latest");
    expect(saved.body.vastImage5090d.value).toBe("ghcr.io/example/modefy-hi3d:sm120");
    expect(saved.body.cloudflare.accountId.value).toBe("0123456789abcdef0123456789abcdef");
    expect(saved.body.cloudflare.apiToken).toEqual({ set: true, hint: "••••7890", source: "settings" });
    expect(saved.body.bfl.apiKey).toEqual({ set: true, hint: "••••5678", source: "settings" });
    expect(saved.body.modal.tokenId.hint).toBe(MASKED_ID);
    expect(saved.body.modal.tokenSecret.hint).toBe(MASKED_SECRET);
    expectNoSecrets(saved.text, [vastKey, cfToken, bflKey, MODAL_ID, MODAL_SECRET]);

    const cfg = await getJson(srv.base + "/api/config");
    expect(cfg.body.hi3d.apiUrl).toBe("https://hi3d.example.test");
    expect(cfg.body.hi3d.vast.configured).toBe(true);
    expect(cfg.body.hi3d.vast.apiKeySet).toBe(true);
    expect(cfg.body.hi3d.vast.imageSet).toBe(true);
    expect(cfg.body.hi3d.backend).toBe("modal");
    expect(cfg.body.hi3d.modal.configured).toBe(true);
    expect(cfg.body.hi3d.licenseNote).toContain("Powered by Hi3D 1.0");
    expect(cfg.body.flux.configured).toBe(true);
    expect(cfg.body.flux.bfl).toBe(true);
    expect(cfg.body.flux.cloudflare).toBe(true);
    expectNoSecrets(cfg.text, [vastKey, cfToken, bflKey, MODAL_ID, MODAL_SECRET]);
  } finally {
    await stopServer(srv);
  }
}, 20_000);

test("invalid backend and token inputs return 400 without echoing or saving values", async () => {
  const srv = await startServer();
  let logs: { stdout: string; stderr: string };
  const attempts: Array<{ label: string; body: unknown; secrets: string[] }> = [
    {
      label: "invalid backend",
      body: { hi3dBackend: "bogus-backend-XYZ" },
      secrets: ["bogus-backend-XYZ"],
    },
    {
      label: "token secret with whitespace",
      body: { modalTokenSecret: "as-test 9876" },
      secrets: ["as-test 9876", "as-test"],
    },
    {
      label: "token id with whitespace",
      body: { modalTokenId: "ak-test 1234" },
      secrets: ["ak-test 1234", "ak-test"],
    },
    { label: "short token", body: { modalTokenId: "ak-1" }, secrets: ["ak-1"] },
    { label: "numeric token", body: { modalTokenSecret: 987654321 }, secrets: ["987654321"] },
    { label: "object token", body: { modalTokenId: { value: MODAL_ID } }, secrets: [MODAL_ID] },
    { label: "array token", body: { modalTokenSecret: [MODAL_SECRET] }, secrets: [MODAL_SECRET] },
    { label: "numeric backend", body: { hi3dBackend: 987654321 }, secrets: ["987654321"] },
    { label: "comma backend", body: { hi3dBackend: "modal,static" }, secrets: ["modal,static"] },
    {
      label: "valid tokens with invalid backend",
      body: { modalTokenId: MODAL_ID, modalTokenSecret: MODAL_SECRET, hi3dBackend: "nope-XYZ" },
      secrets: [MODAL_ID, MODAL_SECRET, "nope-XYZ"],
    },
    { label: "empty object", body: {}, secrets: [] },
  ];
  try {
    for (const attempt of attempts) {
      const out = await putSettings(srv.base, attempt.body);
      expect(out.res.status, attempt.label).toBe(400);
      expectNoSecrets(out.text, attempt.secrets);
    }

    const malformed = await readJson(
      await fetch(srv.base + "/api/settings", {
        method: "PUT",
        headers: { "content-type": "application/json" },
        body: "{not-json",
      }),
    );
    expect(malformed.res.status).toBe(400);
    expect(malformed.text).not.toContain("not-json");

    const arrayBody = await readJson(
      await fetch(srv.base + "/api/settings", {
        method: "PUT",
        headers: { "content-type": "application/json" },
        body: "[]",
      }),
    );
    expect(arrayBody.res.status).toBe(400);

    expect(existsSync(join(srv.data, "settings.json"))).toBe(false);
    const settings = await getJson(srv.base + "/api/settings");
    expect(settings.body.modal.tokenId).toEqual({ set: false, hint: null, source: null });
    expect(settings.body.modal.tokenSecret).toEqual({ set: false, hint: null, source: null });
    expect(settings.body.hi3dBackend).toEqual({ value: null, resolved: "vast", source: null });
    const cfg = await getJson(srv.base + "/api/config");
    expect(cfg.body.hi3d.modal.configured).toBe(false);
    expect(cfg.body.hi3d.backend).toBe("vast");
  } finally {
    logs = await stopServer(srv);
  }
  expectNoSecrets(logs.stdout + "\n" + logs.stderr, [
    MODAL_ID,
    MODAL_SECRET,
    "as-test 9876",
    "ak-test 1234",
    "bogus-backend-XYZ",
    "nope-XYZ",
  ]);
}, 20_000);

test("clearing Modal settings removes saved values and restores defaults", async () => {
  const srv = await startServer();
  try {
    const saved = await putSettings(srv.base, {
      modalTokenId: MODAL_ID,
      modalTokenSecret: MODAL_SECRET,
      hi3dBackend: " Modal ",
    });
    expect(saved.res.status).toBe(200);
    expect(saved.body.hi3dBackend).toEqual({ value: "modal", resolved: "modal", source: "settings" });

    const partial = await putSettings(srv.base, { modalTokenSecret: null });
    expect(partial.res.status).toBe(200);
    expect(partial.body.modal.tokenId.set).toBe(true);
    expect(partial.body.modal.tokenSecret.set).toBe(false);
    const cfgPartial = await getJson(srv.base + "/api/config");
    expect(cfgPartial.body.hi3d.modal.configured).toBe(false);

    const cleared = await putSettings(srv.base, {
      modalTokenId: null,
      modalTokenSecret: "",
      hi3dBackend: null,
    });
    expect(cleared.res.status).toBe(200);
    expect(cleared.body.modal.tokenId).toEqual({ set: false, hint: null, source: null });
    expect(cleared.body.modal.tokenSecret).toEqual({ set: false, hint: null, source: null });
    expect(cleared.body.hi3dBackend).toEqual({ value: null, resolved: "vast", source: null });
    expectNoSecrets(cleared.text, [MODAL_ID, MODAL_SECRET]);

    const cfg = await getJson(srv.base + "/api/config");
    expect(cfg.body.hi3d.backend).toBe("vast");
    expect(cfg.body.hi3d.modal.configured).toBe(false);
    expect(cfg.body.hi3d.configured).toBe(false);

    const backendOnly = await putSettings(srv.base, { hi3dBackend: "modal" });
    expect(backendOnly.res.status).toBe(200);
    const cfgBackendOnly = await getJson(srv.base + "/api/config");
    expect(cfgBackendOnly.body.hi3d.backend).toBe("modal");
    expect(cfgBackendOnly.body.hi3d.modal.configured).toBe(false);
  } finally {
    await stopServer(srv);
  }
}, 15_000);

test("clearing saved Modal settings restores boot environment values", async () => {
  const envId = "ak-env-token-1111";
  const envSecret = "as-env-token-2222";
  const srv = await startServer({
    HI3D_GPU_BACKEND: "modal",
    MODAL_TOKEN_ID: envId,
    MODAL_TOKEN_SECRET: envSecret,
  });
  try {
    const before = await getJson(srv.base + "/api/settings");
    expect(before.body.hi3dBackend).toEqual({ value: "modal", resolved: "modal", source: "env" });
    expect(before.body.modal.tokenId).toEqual({ set: true, hint: "••••1111", source: "env" });
    expect(before.body.modal.tokenSecret).toEqual({ set: true, hint: "••••2222", source: "env" });
    expectNoSecrets(before.text, [envId, envSecret]);

    const saved = await putSettings(srv.base, {
      hi3dBackend: "vast",
      modalTokenId: MODAL_ID,
      modalTokenSecret: MODAL_SECRET,
    });
    expect(saved.res.status).toBe(200);
    expect(saved.body.hi3dBackend).toEqual({ value: "vast", resolved: "vast", source: "settings" });
    expect(saved.body.modal.tokenId.hint).toBe(MASKED_ID);
    expectNoSecrets(saved.text, [envId, envSecret, MODAL_ID, MODAL_SECRET]);

    const cleared = await putSettings(srv.base, {
      hi3dBackend: null,
      modalTokenId: null,
      modalTokenSecret: null,
    });
    expect(cleared.res.status).toBe(200);
    expect(cleared.body.hi3dBackend).toEqual({ value: "modal", resolved: "modal", source: "env" });
    expect(cleared.body.modal.tokenId).toEqual({ set: true, hint: "••••1111", source: "env" });
    expect(cleared.body.modal.tokenSecret).toEqual({ set: true, hint: "••••2222", source: "env" });
    expectNoSecrets(cleared.text, [envId, envSecret, MODAL_ID, MODAL_SECRET]);
  } finally {
    await stopServer(srv);
  }
}, 15_000);

test("config reports Modal names, concurrency and timeout from the environment", async () => {
  const srv = await startServer({
    HI3D_GPU_BACKEND: "modal",
    MODAL_APP_NAME: "modefy-hi3d-custom",
    MODAL_IMAGE_NAME: "modefy-hi3d-image-custom",
    MODAL_VOLUME_NAME: "modefy-hi3d-data-custom",
    MODAL_MAX_CONCURRENT_JOBS: "4",
    MODAL_SANDBOX_TIMEOUT: "1200",
  });
  try {
    const cfg = await getJson(srv.base + "/api/config");
    expect(cfg.res.status).toBe(200);
    expect(cfg.body.hi3d.backend).toBe("modal");
    expect(cfg.body.hi3d.modal).toMatchObject({
      configured: false,
      gpu: "H200",
      app: "modefy-hi3d-custom",
      image: "modefy-hi3d-image-custom",
      volume: "modefy-hi3d-data-custom",
      maxConcurrent: 4,
      timeoutSeconds: 1200,
    });
  } finally {
    await stopServer(srv);
  }
}, 15_000);

test("stage and confirm text names the active provider instead of always saying Kaggle", async () => {
  const srv = await startServer({
    HI3D_GPU_BACKEND: "modal",
    MODAL_TOKEN_ID: MODAL_ID,
    MODAL_TOKEN_SECRET: MODAL_SECRET,
  });
  let logs: { stdout: string; stderr: string };
  try {
    const hi3d = await createJob(srv.base, { engine: "hi3d", path: "direct" });
    expect(hi3d.status).toBe("review");
    expect(hi3d.engine).toBe("Hi3D v1.0");
    const uploadText = chatText(hi3d);
    expect(uploadText).toContain("Hi3D v1.0");
    expect(uploadText).not.toContain("Hunyuan");

    const stage = await chat(srv.base, hi3d.id, "what's next");
    expect(stage.reply).toContain("Modal H200");
    expect(stage.reply).not.toContain("Kaggle");

    const confirmed = await getJson(srv.base + `/api/jobs/${hi3d.id}/confirm`, { method: "POST" });
    expect(confirmed.res.status).toBe(200);
    const confirmText = chatText(confirmed.body.job);
    expect(confirmText).toContain("Modal H200");
    expect(confirmText).not.toContain("Kaggle");

    const hi3dFromChat = await createJob(srv.base, { engine: "hi3d", path: "direct" });
    const chatConfirm = await chat(srv.base, hi3dFromChat.id, "send it");
    expect(chatConfirm.reply).toContain("Modal H200");
    expect(chatConfirm.reply).not.toContain("Kaggle");

    const hunyuan = await createJob(srv.base, { engine: "hunyuan", path: "direct" });
    const hunyuanStage = await chat(srv.base, hunyuan.id, "status");
    expect(hunyuanStage.reply).toContain("Kaggle");
    const hunyuanConfirm = await getJson(srv.base + `/api/jobs/${hunyuan.id}/confirm`, { method: "POST" });
    expect(hunyuanConfirm.res.status).toBe(200);
    expect(chatText(hunyuanConfirm.body.job)).toContain("Kaggle");

    const toVast = await putSettings(srv.base, { hi3dBackend: "vast" });
    expect(toVast.res.status).toBe(200);
    const vastJob = await createJob(srv.base, { engine: "hi3d", path: "direct" });
    const vastStage = await chat(srv.base, vastJob.id, "status");
    expect(vastStage.reply).toContain("Vast GPU");
    expect(vastStage.reply).not.toContain("Kaggle");
    expect(vastStage.reply).not.toContain("Modal H200");
    const vastConfirm = await getJson(srv.base + `/api/jobs/${vastJob.id}/confirm`, { method: "POST" });
    expect(vastConfirm.res.status).toBe(200);
    expect(chatText(vastConfirm.body.job)).toContain("Vast GPU");

    const toStatic = await putSettings(srv.base, { hi3dBackend: "static" });
    expect(toStatic.res.status).toBe(200);
    const staticJob = await createJob(srv.base, { engine: "hi3d", path: "direct" });
    const staticStage = await chat(srv.base, staticJob.id, "status");
    expect(staticStage.reply).toContain("Hi3D API");
    expect(staticStage.reply).not.toContain("Kaggle");
    const staticConfirm = await getJson(srv.base + `/api/jobs/${staticJob.id}/confirm`, { method: "POST" });
    expect(staticConfirm.res.status).toBe(200);
    expect(chatText(staticConfirm.body.job)).toContain("Hi3D API");

    for (const payload of [stage, confirmed.body, chatConfirm, hunyuanConfirm.body, vastConfirm.body, staticConfirm.body]) {
      expectNoSecrets(JSON.stringify(payload), [MODAL_ID, MODAL_SECRET]);
    }
  } finally {
    logs = await stopServer(srv);
  }
  expectNoSecrets(logs.stdout + "\n" + logs.stderr, [MODAL_ID, MODAL_SECRET]);
}, 30_000);


test("the hi3d-modal engine option routes one job through Modal while the default backend stays Vast", async () => {
  const envOut = join(work, "spawn-env.txt");
  const envStub = join(work, "env-stub.js");
  writeFileSync(
    envStub,
    `import { writeFileSync } from "node:fs";\nwriteFileSync(${JSON.stringify(envOut)}, String(process.env.HI3D_GPU_BACKEND || ""));\nprocess.exit(1);\n`,
  );
  const srv = await startServer({
    HI3D_GPU_BACKEND: "vast",
    VAST_API_KEY: "vast-key-12345",
    HI3D_VAST_IMAGE: "ghcr.io/example/modefy-hi3d:latest",
    MODAL_TOKEN_ID: MODAL_ID,
    MODAL_TOKEN_SECRET: MODAL_SECRET,
    MODEFY_PIPELINE_SCRIPT: envStub,
  });
  try {
    const cfg = await getJson(srv.base + "/api/config");
    expect(cfg.body.hi3d.backend).toBe("vast");

    const job = await createJob(srv.base, { engine: "hi3d-modal", path: "direct" });
    expect(job.engine).toBe("Hi3D v1.0");
    expect(job.options.engine).toBe("hi3d");
    expect(job.options.hi3dBackend).toBe("modal");
    const stage = await chat(srv.base, job.id, "status");
    expect(stage.reply).toContain("Modal H200");
    expect(stage.reply).not.toContain("Vast GPU");
    const confirmed = await getJson(srv.base + `/api/jobs/${job.id}/confirm`, { method: "POST" });
    expect(confirmed.res.status).toBe(200);
    expect(chatText(confirmed.body.job)).toContain("Modal H200");

    let spawned = "";
    for (let i = 0; i < 100 && !spawned; i++) {
      if (existsSync(envOut)) spawned = readFileSync(envOut, "utf8").trim();
      else await Bun.sleep(50);
    }
    expect(spawned).toBe("modal");

    const normal = await createJob(srv.base, { engine: "hi3d", path: "direct" });
    expect(normal.options.hi3dBackend).toBeNull();
    const normalStage = await chat(srv.base, normal.id, "status");
    expect(normalStage.reply).toContain("Vast GPU");
  } finally {
    await stopServer(srv);
  }
}, 30_000);

test("the Modal GPU setting selects B300 in config, settings and provider labels", async () => {
  const srv = await startServer({
    HI3D_GPU_BACKEND: "modal",
    MODAL_TOKEN_ID: MODAL_ID,
    MODAL_TOKEN_SECRET: MODAL_SECRET,
  });
  try {
    const before = await getJson(srv.base + "/api/settings");
    expect(before.body.modal.gpu).toBe("H200");
    const cfgBefore = await getJson(srv.base + "/api/config");
    expect(cfgBefore.body.hi3d.modal.gpu).toBe("H200");

    const saved = await putSettings(srv.base, { hi3dBackend: "modal", modalGpu: "B300" });
    expect(saved.res.status).toBe(200);
    expect(saved.body.modal.gpu).toBe("B300");
    const cfg = await getJson(srv.base + "/api/config");
    expect(cfg.body.hi3d.backend).toBe("modal");
    expect(cfg.body.hi3d.modal.gpu).toBe("B300");
    expect(cfg.body.hi3d.modal.b300Image).toBe("ghcr.io/defyracks-hue/modefy-hi3d:b300");

    const job = await createJob(srv.base, { engine: "hi3d", path: "direct" });
    const stage = await chat(srv.base, job.id, "status");
    expect(stage.reply).toContain("Modal B300");
    expect(stage.reply).not.toContain("Modal H200");

    const perJob = await createJob(srv.base, { engine: "hi3d-modal", path: "direct" });
    const perJobStage = await chat(srv.base, perJob.id, "status");
    expect(perJobStage.reply).toContain("Modal B300");

    const bad = await putSettings(srv.base, { modalGpu: "H100" });
    expect(bad.res.status).toBe(400);
    expect(bad.text).toContain("Modal GPU must be H200 or B300");

    const back = await putSettings(srv.base, { modalGpu: "H200" });
    expect(back.res.status).toBe(200);
    expect(back.body.modal.gpu).toBe("H200");
  } finally {
    await stopServer(srv);
  }
}, 20_000);

test("hi3dFastStart is accepted on upload and review without changing other Hi3D fields", async () => {
  const srv = await startServer({ HI3D_GPU_BACKEND: "vast", VAST_API_KEY: "vast-key-12345", HI3D_VAST_IMAGE: "img" });
  try {
    const job = await createJob(srv.base, { engine: "hi3d", path: "direct", hi3dFastStart: "on", hi3dSteps: "20" });
    expect(job.options.hi3dFastStart).toBe(true);
    expect(job.options.hi3dSteps).toBe(20);
    const off = await createJob(srv.base, { engine: "hi3d", path: "direct" });
    expect(off.options.hi3dFastStart).toBe(false);
    const review = await getJson(srv.base + `/api/jobs/${off.id}/review`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ hi3dFastStart: true }),
    });
    expect(review.res.status).toBe(200);
    expect(review.body.job.options.hi3dFastStart).toBe(true);
  } finally {
    await stopServer(srv);
  }
}, 20_000);
