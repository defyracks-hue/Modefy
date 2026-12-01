import { Database } from "bun:sqlite";
import { existsSync, mkdirSync, readFileSync, renameSync, rmSync, statSync, writeFileSync } from "node:fs";
import { basename, extname, join, normalize, resolve } from "node:path";

const ROOT = import.meta.dir;
const DATA = process.env.MODEFY_DATA || join(ROOT, "data");
const JOBS = join(DATA, "jobs");
const PUBLIC = join(ROOT, "public");
const PORT = Number(process.env.PORT || 7690);
const BASE = "/Modefy";
const MAX_UPLOAD = 20 * 1024 * 1024;
const PY = join(ROOT, ".venv", "bin", "python");
const KAGGLE = process.env.KAGGLE_BIN || "/opt/modefy/.venv-kaggle/bin/kaggle";

mkdirSync(JOBS, { recursive: true });

const db = new Database(join(DATA, "modefy.db"), { create: true });
db.run(`CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  created_at TEXT NOT NULL,
  status TEXT NOT NULL,
  name TEXT NOT NULL,
  engine TEXT NOT NULL,
  options TEXT NOT NULL,
  stats TEXT
)`);
db.run(`UPDATE jobs SET status='failed' WHERE status IN ('queued','running')`);
for (const rel of new Bun.Glob("*/job.json").scanSync({ cwd: JOBS })) {
  const file = join(JOBS, rel);
  try {
    const stale = JSON.parse(readFileSync(file, "utf8")) as Job;
    if (stale.status === "queued" || stale.status === "running") {
      stale.status = "failed";
      stale.stage = "Interrupted";
      stale.error = "The server restarted before this job finished. Try again.";
      writeFileSync(file, JSON.stringify(stale, null, 2));
    }
  } catch {}
}

type Job = {
  id: string;
  createdAt: string;
  status: "queued" | "running" | "done" | "failed" | "cancelled";
  progress: number;
  stage: string;
  name: string;
  engine: string;
  options: Record<string, unknown>;
  stats?: Record<string, unknown>;
  error?: string;
  files?: Record<string, string>;
  durationMs?: number;
};

const queue: string[] = [];
const cancelled = new Set<string>();
let active: { id: string; proc: ReturnType<typeof Bun.spawn> } | null = null;

function jobDir(id: string) {
  return join(JOBS, id);
}

function readJob(id: string): Job | null {
  const file = join(jobDir(id), "job.json");
  if (!existsSync(file)) return null;
  try {
    return JSON.parse(readFileSync(file, "utf8")) as Job;
  } catch {
    return null;
  }
}

function writeJob(job: Job) {
  const target = join(jobDir(job.id), "job.json");
  writeFileSync(target + ".tmp", JSON.stringify(job, null, 2));
  renameSync(target + ".tmp", target);
  db.run(
    `INSERT INTO jobs (id, created_at, status, name, engine, options, stats)
     VALUES (?, ?, ?, ?, ?, ?, ?)
     ON CONFLICT(id) DO UPDATE SET status=excluded.status, stats=excluded.stats`,
    [job.id, job.createdAt, job.status, job.name, job.engine, JSON.stringify(job.options), job.stats ? JSON.stringify(job.stats) : null],
  );
}

function listJobs(): Job[] {
  const files = existsSync(JOBS) ? Array.from(new Bun.Glob("*/job.json").scanSync({ cwd: JOBS })) : [];
  return files
    .map((f) => {
      try {
        return JSON.parse(readFileSync(join(JOBS, f), "utf8")) as Job;
      } catch {
        return null;
      }
    })
    .filter((j): j is Job => Boolean(j))
    .sort((a, b) => b.createdAt.localeCompare(a.createdAt))
    .slice(0, 60);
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
  let html = readFileSync(join(PUBLIC, "index.html"), "utf8");
  try {
    const css = readFileSync(join(PUBLIC, "styles.css"), "utf8");
    html = html.replace('<link rel="stylesheet" href="./styles.css" />', `<style>\n${css}\n</style>`);
  } catch {}
  return new Response(html, {
    headers: { "content-type": "text/html; charset=utf-8", "cache-control": "no-cache" },
  });
}

function serveFile(path: string, download?: string) {
  if (!existsSync(path) || !statSync(path).isFile()) return json({ error: "Not found" }, 404);
  const headers: Record<string, string> = { "content-type": contentType(path) };
  if (/\.(html|js|css)$/i.test(path)) headers["cache-control"] = "no-cache";
  if (download) headers["content-disposition"] = `attachment; filename="${download.replace(/["\\]/g, "")}"`;
  return new Response(Bun.file(path), { headers });
}

async function runJob(job: Job) {
  active = { id: job.id, proc: null as unknown as ReturnType<typeof Bun.spawn> };
  const dir = jobDir(job.id);
  const image = (await Array.fromAsync(new Bun.Glob("input.*").scan({ cwd: dir })))[0];
  if (!image) {
    job.status = "failed";
    job.error = "Uploaded image missing";
    writeJob(job);
    active = null;
    drain();
    return;
  }
  job.status = "running";
  job.progress = 3;
  job.stage = "Loading model";
  writeJob(job);

  const started = Date.now();
  const proc = Bun.spawn(
    [PY, join(ROOT, "pipeline", "run_job.py"), "--dir", dir, "--image", join(dir, image)],
    { cwd: ROOT, stdout: "pipe", stderr: "pipe", env: { ...process.env, PYTHONUNBUFFERED: "1", OMP_NUM_THREADS: "4" } },
  );
  active = { id: job.id, proc };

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
          }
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
    } else if (code === 0 && job.files) {
      job.status = "done";
      job.progress = 100;
      job.stage = "Ready";
    } else if (job.status !== "cancelled") {
      job.status = "failed";
      job.error = job.error || stderr.trim().split("\n").slice(-6).join("\n") || `Pipeline exited ${code}`;
      job.stage = "Failed";
    }
  } catch (err) {
    job.status = "failed";
    job.error = String(err);
    job.stage = "Failed";
    try {
      proc.kill();
    } catch {}
  }
  job.durationMs = Date.now() - started;
  writeJob(job);
  active = null;
  drain();
}

function drain() {
  if (active) return;
  const next = queue.shift();
  if (!next) return;
  const job = readJob(next);
  if (!job) return drain();
  runJob(job).catch((e) => console.error(e));
}

function parseOptions(form: FormData) {
  const num = (v: FormDataEntryValue | null, fallback: number, min: number, max: number) => {
    const n = Number(v);
    return Number.isFinite(n) ? Math.max(min, Math.min(max, n)) : fallback;
  };
  return {
    heightMm: num(form.get("heightMm"), 100, 20, 300),
    quality: String(form.get("quality") || "balanced"),
    rig: String(form.get("rig") || "auto"),
    base: String(form.get("base") || "on") === "on",
    stylePrompt: String(form.get("stylePrompt") || "").slice(0, 800),
    useFlux: String(form.get("useFlux") || "off") === "on",
    detail: num(form.get("detail"), 0.6, 0.2, 2),
    engine: String(form.get("engine") || "triposr") === "hunyuan" ? "hunyuan" : "triposr",
  };
}

const server = Bun.serve({
  port: PORT,
  hostname: "127.0.0.1",
  maxRequestBodySize: MAX_UPLOAD + 2 * 1024 * 1024,
  async fetch(req) {
    const url = new URL(req.url);
    let path = decodeURIComponent(url.pathname);
    if (path === BASE) return Response.redirect(BASE + "/", 302);
    if (path.startsWith(BASE + "/")) path = path.slice(BASE.length);
    if (path === "/" || path === "") {
      if (!url.searchParams.has("v")) {
        return new Response(null, { status: 302, headers: { location: `${BASE}/?v=11`, "cache-control": "no-cache" } });
      }
      path = "/index.html";
    }

    try {
      if (path === "/healthz") return json({ ok: true, active: active?.id ?? null, queued: queue.length });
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
        return json({
          flux: {
            configured: cf || bfl,
            cloudflare: cf,
            bfl,
            preferred: cf ? "cloudflare" : bfl ? "bfl" : null,
          },
          hunyuan: {
            configured: kaggle,
            user: process.env.KAGGLE_USERNAME || null,
            weightsDataset: process.env.KAGGLE_WEIGHTS_DATASET || null,
            weightsLocal,
            licenseNote: "Hunyuan3D 2.1 excludes the UK, EU and South Korea.",
          },
        });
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
        await Bun.write(join(dir, "input" + ext), file);

        const job: Job = {
          id,
          createdAt: new Date().toISOString(),
          status: "queued",
          progress: 0,
          stage: "Queued",
          name: (form.get("name") as string) || file.name.replace(/\.[^.]+$/, "") || "Untitled",
          engine: String(form.get("engine") || "triposr") === "hunyuan" ? "Hunyuan3D 2.1" : "TripoSR",
          options: parseOptions(form),
          files: {},
        };
        writeJob(job);
        queue.push(id);
        drain();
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
          if (job.status === "running") {
            cancelled.add(id);
            active?.proc?.kill();
            job.status = "cancelled";
            job.stage = "Cancelled";
            writeJob(job);
            await deleteKaggleKernel(id);
            return json({ job });
          }
          const queuedAt = queue.indexOf(id);
          if (queuedAt >= 0) queue.splice(queuedAt, 1);
          await deleteKaggleKernel(id);
          rmSync(jobDir(id), { recursive: true, force: true });
          db.run("DELETE FROM jobs WHERE id = ?", [id]);
          return json({ ok: true });
        }
        if (rest === "image") {
          const dir = jobDir(id);
          const f = (await Array.fromAsync(new Bun.Glob("input.*").scan({ cwd: dir })))[0];
          return f ? serveFile(join(dir, f)) : json({ error: "No image" }, 404);
        }
        if (rest.startsWith("files/")) {
          const name = basename(rest.slice(6));
          const file = job.files?.[name] || name;
          return serveFile(join(jobDir(id), file), file);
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
  },
});

console.log(`Modefy listening on http://127.0.0.1:${server.port}${BASE}/`);
