import * as THREE from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";
import { GLTFLoader } from "three/addons/loaders/GLTFLoader.js";
import { RoomEnvironment } from "three/addons/environments/RoomEnvironment.js";

const BASE = new URL("./", location.href).pathname;
const $ = (id) => document.getElementById(id);

const state = {
  file: null,
  job: null,
  jobs: [],
  poll: null,
  view: "solid",
  model: null,
  hunyuanReady: false,
  hi3dReady: false,
  hi3dOnDemand: false,
  fluxReady: false,
  flux: null,
  chatOpen: false,
  reviewKey: "",
  gpuOpen: false,
  gpuSettingsDirty: false,
  gpuConfirm: null,
  gpuStatus: null,
};

const gpuActionBusy = new Set();
let gpuStatusBusy = false;
let gpuSettingsBusy = false;

const detailMap = [
  { label: "Draft", quality: "draft", detail: 0.35 },
  { label: "Balanced", quality: "balanced", detail: 0.6 },
  { label: "Fine", quality: "fine", detail: 1 },
  { label: "High", quality: "high", detail: 1.4 },
];

// Output face budget slider steps -> triangle target (0 = Hi3D's own per-resolution target).
const hi3dFaceMap = [0, 100000, 300000, 600000, 1000000, 1500000, 2000000];
function hi3dFaceLabel(index) {
  const faces = hi3dFaceMap[Number(index)] ?? 0;
  if (!faces) return "Model default";
  return faces >= 1000000 ? `${faces / 1000000}M` : `${Math.round(faces / 1000)}k`;
}
function hi3dFaceIndex(faces) {
  const value = Number(faces) || 0;
  let best = 0;
  hi3dFaceMap.forEach((candidate, index) => {
    if (Math.abs(candidate - value) < Math.abs(hi3dFaceMap[best] - value)) best = index;
  });
  return best;
}
function randomSeed() {
  return Math.floor(Math.random() * 2147483647);
}

bind();
const jsStatus = $("js-status");
if (jsStatus) jsStatus.textContent = "tailnet · JS ready";

let viewer = null;
try {
  viewer = createViewer();
} catch (err) {
  console.warn("WebGL preview unavailable", err);
  markViewerUnavailable();
}

function createViewer() {
  const canvas = $("canvas");
  const renderer = new THREE.WebGLRenderer({ canvas, antialias: true, alpha: true, preserveDrawingBuffer: true, stencil: false });
  renderer.setPixelRatio(Math.min(devicePixelRatio, 2));
  renderer.shadowMap.enabled = true;
  renderer.shadowMap.type = THREE.PCFSoftShadowMap;
  renderer.toneMapping = THREE.ACESFilmicToneMapping;
  renderer.toneMappingExposure = 1.05;

  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(34, 1, 0.01, 200);
  camera.position.set(0.42, 0.28, 0.62);

  const controls = new OrbitControls(camera, canvas);
  controls.enableDamping = true;
  controls.dampingFactor = 0.07;
  controls.minDistance = 0.05;
  controls.maxDistance = 4;
  controls.maxPolarAngle = Math.PI * 0.52;
  controls.target.set(0, 0.1, 0);

  const pmrem = new THREE.PMREMGenerator(renderer);
  scene.environment = pmrem.fromScene(new RoomEnvironment(), 0.04).texture;

  const key = new THREE.DirectionalLight(0xffffff, 2.4);
  key.position.set(1.6, 2.4, 1.8);
  key.castShadow = true;
  key.shadow.mapSize.set(2048, 2048);
  key.shadow.camera.near = 0.1;
  key.shadow.camera.far = 12;
  key.shadow.camera.left = -1.4;
  key.shadow.camera.right = 1.4;
  key.shadow.camera.top = 1.4;
  key.shadow.camera.bottom = -1.4;
  key.shadow.bias = -0.0004;
  scene.add(key);

  const rim = new THREE.DirectionalLight(0x9fe9ff, 1.1);
  rim.position.set(-1.8, 1.1, -1.4);
  scene.add(rim);

  const fill = new THREE.DirectionalLight(0x7cf7a6, 0.45);
  fill.position.set(-0.6, 0.6, 1.8);
  scene.add(fill);

  const ground = new THREE.Mesh(
    new THREE.CircleGeometry(1.1, 96),
    new THREE.ShadowMaterial({ color: 0x000000, opacity: 0.38 }),
  );
  ground.rotation.x = -Math.PI / 2;
  ground.receiveShadow = true;
  scene.add(ground);

  const disc = new THREE.Mesh(
    new THREE.CircleGeometry(1.1, 96),
    new THREE.MeshStandardMaterial({ color: 0x0d1014, roughness: 0.9, metalness: 0.05, transparent: true, opacity: 0.72 }),
  );
  disc.rotation.x = -Math.PI / 2;
  disc.position.y = -0.0006;
  scene.add(disc);

  const grid = new THREE.GridHelper(2.2, 22, 0x3a424d, 0x1e242b);
  grid.position.y = 0.0008;
  grid.material.opacity = 0.5;
  grid.material.transparent = true;
  scene.add(grid);

  const ring = new THREE.Mesh(
    new THREE.RingGeometry(0.285, 0.29, 128),
    new THREE.MeshBasicMaterial({ color: 0x7cf7a6, transparent: true, opacity: 0.18, side: THREE.DoubleSide }),
  );
  ring.rotation.x = -Math.PI / 2;
  ring.position.y = 0.001;
  scene.add(ring);

  const group = new THREE.Group();
  scene.add(group);

  const resize = () => {
    const wrap = $("canvas-wrap");
    const { clientWidth: w, clientHeight: h } = wrap;
    if (!w || !h) return;
    renderer.setSize(w, h, false);
    camera.aspect = w / h;
    camera.updateProjectionMatrix();
  };
  new ResizeObserver(resize).observe($("canvas-wrap"));
  resize();

  renderer.setAnimationLoop(() => {
    controls.update();
    renderer.render(scene, camera);
  });

  return { renderer, scene, camera, controls, group, grid, ring, resize };
}

function markViewerUnavailable() {
  const empty = $("stage-empty");
  if (empty) {
    empty.hidden = false;
    const heading = empty.querySelector("h2");
    const copy = empty.querySelector("p");
    if (heading) heading.textContent = "3D preview unavailable";
    if (copy) copy.textContent = "This browser could not start WebGL. You can still upload, generate and download the mesh.";
  }
  const top = document.querySelector(".stage-top");
  if (top) top.hidden = true;
  const loading = $("loading");
  if (loading) loading.hidden = true;
}

function frameModel(object, size = 1) {
  if (!viewer) return;
  const box = new THREE.Box3().setFromObject(object);
  const center = box.getCenter(new THREE.Vector3());
  object.position.sub(center);
  const b = new THREE.Box3().setFromObject(object);
  object.position.y -= b.min.y;
  const sphere = new THREE.Sphere();
  new THREE.Box3().setFromObject(object).getBoundingSphere(sphere);
  const dist = sphere.radius / Math.sin(THREE.MathUtils.degToRad(viewer.camera.fov * 0.5)) * 0.92;
  viewer.camera.position.set(dist * 0.58, sphere.radius * 1.22, dist * 0.85);
  viewer.controls.target.set(0, sphere.radius * 0.92, 0);
  viewer.controls.minDistance = sphere.radius * 0.7;
  viewer.controls.maxDistance = sphere.radius * 8;
  viewer.controls.update();
  viewer.grid.scale.setScalar(Math.max(1, sphere.radius * 2.6));
  viewer.ring.scale.setScalar(Math.max(1, sphere.radius * 2.6));
  viewer.renderer.shadowMap.needsUpdate = true;
}

const gltfLoader = new GLTFLoader();

function loadModel(url) {
  if (!viewer) return Promise.reject(new Error("WebGL preview unavailable"));
  return new Promise((resolve, reject) => {
    $("loading").hidden = false;
    $("loading-text").textContent = "Loading model…";
    gltfLoader.load(
      url,
      (gltf) => {
        clearModel();
        state.model = gltf.scene;
        state.model.traverse((o) => {
          if (o.isMesh) {
            o.castShadow = true;
            o.receiveShadow = true;
            if (o.material) {
              o.material.side = THREE.FrontSide;
              o.material.needsUpdate = true;
            }
          }
        });
        const wrapper = new THREE.Group();
        wrapper.add(state.model);
        viewer.group.add(wrapper);
        wrapper.updateMatrixWorld(true);
        frameModel(wrapper);
        applyView(state.view);
        $("stage-empty").hidden = true;
        $("viewer-label").hidden = false;
        $("viewer-label").textContent = "mm-accurate preview · drag to orbit";
        $("loading").hidden = true;
        resolve(gltf);
      },
      (ev) => {
        if (ev.total) $("loading-text").textContent = `Loading model ${Math.round((ev.loaded / ev.total) * 100)}%`;
      },
      (err) => {
        $("loading").hidden = true;
        reject(err);
      },
    );
  });
}

function clearModel() {
  if (!viewer || !viewer.group.children.length) return;
  for (const child of [...viewer.group.children]) {
    viewer.group.remove(child);
    child.traverse((o) => {
      if (o.isMesh) {
        o.geometry?.dispose();
        if (Array.isArray(o.material)) o.material.forEach((m) => m.dispose());
        else o.material?.dispose();
      }
    });
  }
  state.model = null;
}

const plainMaterial = new THREE.MeshStandardMaterial({ color: 0xc6cad1, roughness: 0.86, metalness: 0.02, side: THREE.FrontSide });

function applyView(mode) {
  if (!viewer) return;
  state.view = mode;
  document.querySelectorAll(".seg").forEach((b) => b.classList.toggle("active", b.dataset.view === mode));
  viewer.group.traverse((o) => {
    if (!o.isMesh) return;
    if (mode === "solid") {
      if (o.userData.originalMaterial) o.material = o.userData.originalMaterial;
      if (o.material) o.material.wireframe = false;
    } else if (mode === "plain") {
      if (!o.material) return;
      if (!o.userData.originalMaterial) o.userData.originalMaterial = o.material;
      o.material = plainMaterial;
      o.material.wireframe = false;
    } else if (mode === "wire") {
      if (!o.userData.originalMaterial) o.userData.originalMaterial = o.material;
      if (o.material) {
        o.material = o.material.clone();
        o.material.wireframe = true;
        o.material.transparent = true;
        o.material.opacity = 0.9;
      }
    } else {
      if (!o.userData.originalMaterial) o.userData.originalMaterial = o.material;
      if (!o.userData.normalMaterial) o.userData.normalMaterial = new THREE.MeshNormalMaterial();
      o.material = o.userData.normalMaterial;
    }
  });
}

function setPreview(file, note = "") {
  state.file = file;
  const url = URL.createObjectURL(file);
  const img = $("preview");
  img.onload = () => {
    img.hidden = false;
    $("drop-empty").hidden = true;
  };
  img.onerror = () => {
    img.hidden = true;
    $("drop-empty").hidden = false;
  };
  img.src = url;
  $("replace").hidden = false;
  $("generate").disabled = false;
  $("file-note").hidden = false;
  $("file-note").textContent = note || `Selected: ${file.name || "photo"} · ${(file.size / 1024 / 1024).toFixed(1)} MB`;
}

function resetUpload() {
  state.file = null;
  $("preview").hidden = true;
  $("preview").removeAttribute("src");
  $("drop-empty").hidden = false;
  $("replace").hidden = true;
  $("file-note").hidden = true;
  $("generate").disabled = true;
  $("file").value = "";
}

function toast(message) {
  const el = $("toast");
  el.textContent = message;
  el.classList.add("show");
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => el.classList.remove("show"), 2800);
}

function setProgress(job) {
  $("job-card").hidden = Boolean(job.resumable) && job.status === "failed" && !job.files;
  $("job-stage").textContent = job.stage || "Working";
  $("job-pct").textContent = `${Math.round(job.progress || 0)}%`;
  $("job-bar").style.width = `${job.progress || 0}%`;
  $("job-time").textContent = job.status === "done" ? formatDuration(job.durationMs) : job.status === "running" ? (String(job.engine || "").startsWith("Hunyuan") ? "Kaggle GPU · one job at a time" : "Local CPU · one job at a time") : "";
  $("cancel").hidden = job.status !== "running" && job.status !== "queued";
  $("resume").hidden = !job.resumable || job.status === "running" || job.status === "queued";
  $("job-error").hidden = !job.error;
  $("job-error").textContent = job.error || "";
  $("loading").hidden = job.status !== "running" || Boolean(state.model);
  if (job.status === "running") $("loading-text").textContent = job.stage || "Building geometry…";
}

function formatDuration(ms) {
  if (!ms) return "";
  const s = Math.round(ms / 1000);
  return s < 60 ? `${s}s` : `${Math.floor(s / 60)}m ${s % 60}s`;
}

function statsFor(job) {
  const s = job.stats || {};
  const items = [];
  if (s.flux && s.flux !== "off") items.push(["Views", s.flux]);
  if (s.widthMm) items.push(["Size", `${s.widthMm} × ${s.depthMm} × ${s.heightMm} mm`]);
  if (s.triangles) items.push(["Triangles", Number(s.triangles).toLocaleString()]);
  if (s.watertight !== undefined) items.push(["Mesh", s.watertight ? "Watertight" : "Needs repair"]);
  if (s.volumeCm3) items.push(["Volume", `${s.volumeCm3} cm³`]);
  if (s.rig) items.push(["Rig", s.rig]);
  if (s.texture !== undefined) items.push(["Texture", s.texture ? "PBR" : "Geometry only"]);
  if (s.likeness) items.push(["Likeness", `${s.likeness.best.cosine.toFixed(2)} ${s.likeness.passed ? "pass" : "below bar"}`]);
  if (s.hollow) items.push(["Shell", "2 mm hollow"]);
  $("stats").innerHTML = items.map(([k, v]) => `<div class="stat"><small>${escapeHtml(k)}</small><strong>${escapeHtml(String(v))}</strong></div>`).join("");
  const views = ["view-front.png", "view-left.png", "view-right.png", "view-back.png"].filter((name) => job.files?.[name]);
  $("views").hidden = !views.length;
  $("views").innerHTML = views
    .map((name) => {
      const label = name.replace(/^view-|\.png$/g, "");
      return `<button type="button" class="view-thumb" data-view="${name}" title="Open all generated views" aria-label="View ${escapeHtml(label)} image"><img src="${BASE}api/jobs/${job.id}/files/${name}" alt="${escapeHtml(label)} view" loading="lazy" /></button>`;
    })
    .join("");
}

function openLightbox(job) {
  const names = ["view-front.png", "view-left.png", "view-right.png", "view-back.png"].filter((name) => job?.files?.[name]);
  if (!names.length) return;
  $("lightbox-grid").innerHTML = names
    .map((name) => {
      const label = name.replace(/^view-|\.png$/g, "");
      return `<figure><img src="${BASE}api/jobs/${job.id}/files/${name}" alt="${escapeHtml(label)} view" loading="lazy" /><figcaption>${escapeHtml(label)}</figcaption></figure>`;
    })
    .join("");
  $("lightbox").hidden = false;
  document.body.style.overflow = "hidden";
  $("lightbox-close").focus();
}

function closeLightbox() {
  $("lightbox").hidden = true;
  document.body.style.overflow = "";
}

function downloadsFor(job) {
  const files = job.files || {};
  const order = [
    ["model.stl", "STL", true],
    ["model-rigged.glb", "Rigged GLB", true],
    ["model.glb", "GLB", false],
    ["model.obj", "OBJ", false],
    ["hi3d_refined.glb", "Raw refined GLB", false],
  ];
  const icon = `<svg viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M8 2v8m0 0 3-3m-3 3L5 7M3 13h10" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
  $("downloads").innerHTML = order
    .filter(([name]) => files[name])
    .map(([name, label, strong]) => `<a class="dl ${strong ? "strong" : ""}" href="${BASE}api/jobs/${job.id}/files/${name}" download>${icon}${label}</a>`)
    .join("");
}

async function showJob(job, scroll = false) {
  state.job = job;
  setProgress(job);
  renderHistory();
  renderChat(job);
  if (job.status === "review") {
    showReview(job, scroll);
    return;
  }
  hideReview();
  const salvaged = job.status !== "done" && Object.keys(job.files || {}).length > 0;
  if (job.status !== "done") clearModel();
  if (job.status === "done") {
    if (job.files?.["model.glb"] && viewer) {
      try {
        await loadModel(`${BASE}api/jobs/${job.id}/files/model.glb`);
      } catch {
        toast("Could not load the generated preview.");
      }
    }
    statsFor(job);
    downloadsFor(job);
    $("result").hidden = false;
  } else if (salvaged) {
    $("downloads").innerHTML = `<p class="hint">This job stopped before finishing, but these files were already written and can be downloaded.</p>`;
    downloadsFor(job);
    $("result").hidden = false;
  } else {
    $("result").hidden = true;
  }
  if (scroll) $("job-card").scrollIntoView({ behavior: "smooth", block: "nearest" });
}

function escapeHtml(s) {
  return s.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function renderHistory() {
  const el = $("history");
  const done = state.jobs.filter((j) => j.status === "done" || j.status === "review" || j.status === "failed" || j.status === "running" || j.status === "queued");
  $("history-count").textContent = done.length ? `${done.length} model${done.length === 1 ? "" : "s"}` : "";
  if (!done.length) {
    el.innerHTML = `<p class="empty-note">Your generated models appear here.</p>`;
    return;
  }
  const trashIcon = `<svg viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M3 5h10M6 5V3h4v2m-6 0 1 9h6l1-9" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
  el.innerHTML = done
    .slice(0, 60)
    .map((j) => {
      const removable = j.status === "done" || j.status === "review" || j.status === "failed" || j.status === "cancelled";
      return `<div class="history-row">
        <button type="button" class="history-item ${state.job?.id === j.id ? "active" : ""}" data-id="${j.id}">
          <img src="${BASE}api/jobs/${j.id}/thumbnail/image?w=160&h=120&format=webp&q=70" alt="" loading="lazy" decoding="async" width="34" height="34" />
          <span class="history-meta"><strong>${escapeHtml(j.name || "Untitled")}</strong><span>${escapeHtml(j.status)} · ${escapeHtml((j.options?.heightMm ?? 100) + " mm")}</span></span>
        </button>
        ${removable ? `<button type="button" class="history-remove" data-remove="${j.id}" title="Remove model" aria-label="Remove ${escapeHtml(j.name || "model")}">${trashIcon}</button>` : ""}
      </div>`;
    })
    .join("");
  el.querySelectorAll(".history-item").forEach((btn) =>
    btn.addEventListener("click", () => {
      const job = state.jobs.find((j) => j.id === btn.dataset.id);
      if (job) showJob(job);
    }),
  );
  el.querySelectorAll(".history-remove").forEach((btn) =>
    btn.addEventListener("click", async () => {
      const job = state.jobs.find((j) => j.id === btn.dataset.remove);
      if (!job) return;
      const label = job.name || "this model";
      if (!confirm(`Remove "${label}"?\n\nThis deletes its saved files and its Kaggle kernel. This cannot be undone.`)) return;
      btn.disabled = true;
      try {
        const res = await fetch(`${BASE}api/jobs/${job.id}`, { method: "DELETE" });
        if (!res.ok && res.status !== 404) throw new Error("delete failed");
        if (state.job?.id === job.id) {
          state.job = null;
          clearModel();
          $("result").hidden = true;
          $("review").hidden = true;
          $("job-card").hidden = true;
          $("downloads").innerHTML = "";
          $("job-error").hidden = true;
          $("cancel").hidden = true;
          $("loading").hidden = true;
        }
        await refreshJobs();
        toast("Model removed.");
      } catch {
        btn.disabled = false;
        toast("Could not remove the model.");
      }
    }),
  );
}

async function refreshJobs() {
  try {
    const res = await fetch(`${BASE}api/jobs`, { cache: "no-store" });
    if (!res.ok) return;
    const data = await res.json();
    state.jobs = data.jobs || [];
    renderHistory();
  } catch {}
}

function pollJob(id) {
  clearInterval(state.poll);
  state.poll = setInterval(async () => {
    try {
      const res = await fetch(`${BASE}api/jobs/${id}`, { cache: "no-store" });
      if (!res.ok) return;
      const { job } = await res.json();
      state.job = job;
      const prev = state.jobs.findIndex((j) => j.id === job.id);
      if (prev >= 0) state.jobs[prev] = job;
      else state.jobs.unshift(job);
      setProgress(job);
      if (job.status === "done" || job.status === "failed" || job.status === "cancelled" || job.status === "review") {
        clearInterval(state.poll);
        state.poll = null;
        $("generate").disabled = !state.file;
        await refreshJobs();
        await showJob(job);
        if (job.status === "review") toast("Review the images and prompt, then confirm to send.");
        if (job.status === "done") toast("Model ready — STL, OBJ and rigged GLB exported.");
        if (job.status === "failed") {
          toast(job.resumable ? "Job interrupted — press Resume to continue." : "Generation failed. See the message in the job card.");
        }
      }
    } catch {}
  }, 1200);
}

async function generate() {
  if (!state.file) return;
  const d = detailMap[Number($("detail").value)];
  const path = currentPath();
  const fd = new FormData();
  fd.append("image", state.file);
  fd.append("name", state.file.name.replace(/\.[^.]+$/, ""));
  fd.append("heightMm", $("height").value);
  fd.append("quality", d.quality);
  fd.append("detail", String(d.detail));
  fd.append("rig", $("rig").value);
  fd.append("base", $("base").value);
  fd.append("stylePrompt", $("style-prompt").value.trim());
  fd.append("changeStrength", String(Number($("strength").value) / 100));
  fd.append("texture", $("texture").value);
  fd.append("portrait", $("portrait").value);
  fd.append("comfy", $("comfy").value);
  fd.append("path", path);
  fd.append("engine", path === "multiview" ? "hunyuan" : $("engine").value);
  if (path !== "multiview" && $("engine").value === "hi3d") {
    fd.append("hi3dSteps", $("hi3d-steps").value);
    fd.append("hi3dScheduler", $("hi3d-scheduler").value);
    fd.append("hi3dUpAxis", $("hi3d-upaxis").value);
    fd.append("hi3dPrepare", $("hi3d-prepare").value);
    fd.append("hi3dGpu", document.querySelector('input[name="hi3d-gpu"]:checked')?.value || "gb10");
    fd.append("hi3dCoarseSteps", $("hi3d-coarse-steps").value);
    fd.append("hi3dCoarseOctree", $("hi3d-coarse-octree").value);
    fd.append("hi3dTargetFaces", String(hi3dFaceMap[Number($("hi3d-faces").value)] ?? 0));
    fd.append("hi3dRemoveBg", $("hi3d-removebg").value);
    const seed = $("hi3d-seed").value.trim();
    if (seed !== "") fd.append("hi3dSeed", seed);
  }

  $("generate").disabled = true;
  $("result").hidden = true;
  clearModel();
  $("stage-empty").hidden = false;
  $("job-error").hidden = true;
  try {
    const res = await fetch(`${BASE}api/jobs`, { method: "POST", body: fd });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Upload failed");
    state.jobs.unshift(data.job);
    await showJob(data.job, true);
    if (data.job.status === "review") $("generate").disabled = !state.file;
    else pollJob(data.job.id);
  } catch (err) {
    toast(err.message || "Could not start generation.");
    $("generate").disabled = !state.file;
  }
}

function currentPath() {
  const input = document.querySelector('input[name="path"]:checked');
  return input?.value === "multiview" ? "multiview" : "direct";
}

function strengthLabel(value) {
  const v = Math.max(0, Math.min(100, Number(value) || 0));
  return v <= 25 ? `Faithful · ${v}%` : v >= 75 ? `Bold · ${v}%` : `Balanced · ${v}%`;
}

function setRangeFill(input) {
  const min = Number(input.min);
  const max = Number(input.max);
  const pct = ((Number(input.value) - min) / (max - min)) * 100;
  input.style.setProperty("--fill", `${pct}%`);
}

function updatePathUI() {
  const multi = currentPath() === "multiview";
  $("flux-options").hidden = !multi;
  if (multi) $("engine").value = "hunyuan";
  $("path-note").textContent = multi
    ? "FLUX generates left, right and back views. Nothing is sent to Kaggle until you review and confirm."
    : "No FLUX pass: the uploaded photo goes to the engine after you review it.";
  updateEngineUI();
}

function reviewImageUrl(job, name) {
  return `${BASE}api/jobs/${job.id}/views/${name}?v=${encodeURIComponent(job.updatedAt || job.createdAt || "")}`;
}

function showReview(job, scroll = false) {
  const multi = String(job.options?.path || "direct") === "multiview";
  const strength = Math.round(Number(job.options?.changeStrength ?? 0.5) * 100);
  const height = Number(job.options?.heightMm ?? 100);
  const pathRadio = document.querySelector(`input[name="path"][value="${multi ? "multiview" : "direct"}"]`);
  if (pathRadio && !pathRadio.disabled) pathRadio.checked = true;
  $("style-prompt").value = String(job.options?.stylePrompt || "");
  $("texture").value = job.options?.texture === false ? "off" : "on";
  $("portrait").value = job.options?.portrait ? "on" : "off";
  $("comfy").value = job.options?.comfyServer && job.options.comfyServer !== "off"
    ? job.options.comfyServer
    : (job.options?.comfy ? "local" : "off");
  $("strength").value = String(strength);
  $("strength-out").textContent = strengthLabel(strength);
  setRangeFill($("strength"));
  $("height").value = String(height);
  $("height-out").textContent = `${height} mm`;
  setRangeFill($("height"));
  const jobEngine = String(job.options?.engine || "triposr");
  if (jobEngine === "hi3d" && state.hi3dReady) $("engine").value = "hi3d";
  else if (state.hunyuanReady) $("engine").value = jobEngine === "hunyuan" ? "hunyuan" : "triposr";
  updatePathUI();
  const isHi3d = jobEngine === "hi3d";
  $("review").hidden = false;
  $("stage-empty").hidden = true;
  $("loading").hidden = true;
  $("result").hidden = true;
  $("review-title").textContent = multi ? "Review the three FLUX views" : isHi3d ? "Review the source image for Hi3D" : "Review the source image";
  $("review-sub").textContent = multi
    ? "Check every angle and the prompt. Regenerate anything that drifted, then confirm to send the reviewed views to Hunyuan multiview."
    : isHi3d
      ? "Confirm to send the reviewed photo to Hi3D on Kaggle for high-resolution geometry refinement."
      : "Check the photo and settings. Confirm to send the single image straight to the engine — no FLUX pass.";
  const textureControl = $("review-texture")?.closest(".review-inline");
  if (textureControl) textureControl.hidden = isHi3d;
  $("review-path").textContent = multi ? "FLUX multiview" : "Single image";
  const views = job.views || {};
  const names = multi ? ["front", "left", "right", "back"] : ["front"];
  const restyled = job.restyled?.image || "";
  $("review-grid").innerHTML = names
    .map((name) => {
      const has = Boolean(views[name]);
      const isSource = name === "front" && views.front === job.source;
      const src = !multi && restyled ? `${BASE}api/jobs/${job.id}/restyled?v=${encodeURIComponent(job.updatedAt || "")}` : reviewImageUrl(job, name);
      const thumbSrc = `${BASE}api/jobs/${job.id}/thumbnail/${name}?w=320&h=240&format=webp&q=75`;
      const image = (has || (!multi && restyled))
        ? `<img src="${thumbSrc}" alt="${escapeHtml(name)} view" loading="lazy" decoding="async" width="320" height="240" data-full="${src}" />`
        : `<div class="review-empty">No ${escapeHtml(name)} view yet</div>`;
      const regen = multi && !isSource ? `<button type="button" class="tile-regen" data-regen="${name}">Regenerate</button>` : "";
      const tag = !multi && restyled ? ' <span class="tile-tag">· restyled</span>' : isSource ? ' <span class="tile-tag">· source</span>' : "";
      return `<figure class="review-tile">${image}<figcaption><span>${escapeHtml(name)}${tag}</span>${regen}</figcaption></figure>`;
    })
    .join("");
  const restyle = $("restyle");
  if (restyle) {
    restyle.hidden = multi;
    $("restyle-prompt").value = String(job.options?.restylePrompt || "");
    $("restyle-revert").hidden = !restyled;
    const cf = state.cloudflare || {};
    const missingCfAccount = cf.tokenSet && !cf.accountId;
    $("restyle-status").textContent = restyled
      ? `${job.viewProvider || "FLUX"} · restyled image in use`
      : job.restyleError
        ? "Last attempt failed — see the assistant"
        : state.flux?.bfl
          ? "FLUX 3.1 via Black Forest Labs."
          : state.fluxReady
            ? "Cloudflare FLUX.2 (free fallback) — add a BFL key in Settings for FLUX 3.1."
            : missingCfAccount
              ? "Cloudflare token is saved — add the Account ID in the Cloudflare FLUX section below."
              : "No FLUX provider configured. Add a BFL key for FLUX 3.1, or a free Cloudflare account as fallback.";
    $("restyle-run").disabled = !state.fluxReady || job.status !== "review";
  }
  $("review-controls").hidden = !multi && !isHi3d;
  $("review-prompt-field").hidden = !multi;
  $("review-strength-field").hidden = !multi;
  $("review-regenerate").hidden = !multi;
  $("review-texture").value = job.options?.texture === false ? "off" : "on";
  const likeness = job.stats?.likeness;
  $("review-likeness").hidden = !likeness;
  if (likeness) $("review-likeness").textContent = `Likeness ${likeness.best.cosine.toFixed(2)}`;
  const hi3dField = $("review-hi3d-field");
  if (hi3dField) hi3dField.hidden = !isHi3d;
  if (isHi3d) {
    const steps = Number(job.options?.hi3dSteps ?? 25);
    $("review-hi3d-steps").value = String(Math.max(10, Math.min(50, steps)));
    $("review-hi3d-steps-out").textContent = String($("review-hi3d-steps").value);
    setRangeFill($("review-hi3d-steps"));
    $("review-hi3d-scheduler").value = job.options?.hi3dScheduler === "euler" ? "euler" : "heun";
    $("review-hi3d-gpu").value = job.options?.hi3dGpu === "5090d" ? "5090d" : "gb10";
    $("review-hi3d-upaxis").value = job.options?.hi3dUpAxis === "y" ? "y" : "z";
    $("review-hi3d-prepare").value = job.options?.hi3dPrepare === false ? "off" : "on";
  }
  $("review-switch").textContent = multi ? "Use single image instead" : "Use three FLUX views";
  $("review-prompt").value = String(job.options?.stylePrompt || "");
  $("review-strength").value = String(strength);
  $("review-strength-out").textContent = strengthLabel(strength);
  setRangeFill($("review-strength"));
  $("review-confirm").innerHTML = `<span>${multi ? "Confirm &amp; run multiview" : `Confirm &amp; send to ${escapeHtml(job.engine || "engine")}`}</span>`;
  $("review-confirm").disabled = false;
  $("review-hint").textContent = multi
    ? "The prompt and change strength only affect the FLUX views. Geometry only skips Hunyuan's paint stage; textured bakes PBR on the second GPU."
    : isHi3d
      ? "Hi3D refines geometry from the reviewed image: geometry only, no texture. The Kaggle workspace generates its coarse mesh internally."
      : "No FLUX: the reviewed photo is exactly what the engine receives. Geometry only skips Hunyuan's paint stage; textured bakes PBR on the second GPU.";
  if (state.reviewKey !== job.id) {
    state.reviewKey = job.id;
    openChat();
  }
  if (scroll) $("review").scrollIntoView({ behavior: "smooth", block: "nearest" });
}

function hideReview() {
  $("review").hidden = true;
}

async function saveReview(patch) {
  if (!state.job || state.job.status !== "review") return null;
  try {
    const res = await fetch(`${BASE}api/jobs/${state.job.id}/review`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(patch),
    });
    const data = await res.json();
    if (res.ok && data.job) {
      state.job = data.job;
      const index = state.jobs.findIndex((j) => j.id === data.job.id);
      if (index >= 0) state.jobs[index] = data.job;
      renderHistory();
      return data.job;
    }
  } catch {}
  return null;
}

async function runRestyle(override) {
  if (!state.job) return;
  const btn = $("restyle-run");
  btn.disabled = true;
  $("restyle-status").textContent = override?.revert ? "Reverting…" : "Generating restyled image…";
  try {
    const body = override || {
      prompt: $("restyle-prompt").value.trim(),
      changeStrength: Number($("review-strength").value) / 100,
    };
    const res = await fetch(`${BASE}api/jobs/${state.job.id}/restyle`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Could not start the restyle.");
    await showJob(data.job);
    if (!override || !override.revert) {
      setProgress(data.job);
      pollJob(data.job.id);
      toast("Restyling with FLUX — the review screen updates when it finishes.");
    } else {
      toast("Back to the original photo.");
    }
  } catch (err) {
    $("restyle-status").textContent = "";
    toast(err.message || "Could not restyle the image.");
    btn.disabled = false;
  }
}

async function confirmReview() {
  if (!state.job) return;
  const multi = String(state.job.options?.path) === "multiview";
  const isHi3d = String(state.job.options?.engine) === "hi3d";
  $("review-confirm").disabled = true;
  const patch = {
    stylePrompt: $("review-prompt").value.trim(),
    changeStrength: Number($("review-strength").value) / 100,
    texture: $("review-texture").value === "on",
  };
  if (isHi3d) {
    patch.hi3dSteps = Number($("review-hi3d-steps").value);
    patch.hi3dScheduler = $("review-hi3d-scheduler").value;
    patch.hi3dUpAxis = $("review-hi3d-upaxis").value;
    patch.hi3dPrepare = $("review-hi3d-prepare").value === "on";
    patch.hi3dGpu = $("review-hi3d-gpu").value;
  }
  await saveReview(patch);
  try {
    const res = await fetch(`${BASE}api/jobs/${state.job.id}/confirm`, { method: "POST" });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Could not confirm this job.");
    await showJob(data.job);
    pollJob(data.job.id);
    toast(multi ? "Confirmed — running Hunyuan multiview." : "Confirmed — sending to the engine.");
  } catch (err) {
    toast(err.message || "Could not confirm this job.");
    $("review-confirm").disabled = false;
  }
}

async function regenerateViews(views) {
  if (!state.job) return;
  const list = views && views.length ? views : ["left", "right", "back"];
  try {
    const res = await fetch(`${BASE}api/jobs/${state.job.id}/regenerate`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        views: list,
        stylePrompt: $("review-prompt").value.trim(),
        changeStrength: Number($("review-strength").value) / 100,
      }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Could not regenerate the views.");
    await showJob(data.job);
    pollJob(data.job.id);
    toast(`Regenerating ${list.join(", ")}…`);
  } catch (err) {
    toast(err.message || "Could not regenerate the views.");
  }
}

async function switchPath() {
  if (!state.job) return;
  const multi = String(state.job.options?.path || "direct") === "multiview";
  if (multi) {
    const job = await saveReview({ path: "direct" });
    if (job) showJob(job);
    toast("Switched to the single-image path.");
  } else {
    await regenerateViews();
  }
}

function chatChips(job) {
  if (!job) return ["What's next?", "How does this work?"];
  if (job.status === "review") {
    return String(job.options?.path) === "multiview"
      ? ["What's next?", "Regenerate back", "Closer to photo", "Geometry only", "Send it"]
      : ["What's next?", "Use multiview", "Geometry only", "Send it"];
  }
  if (job.status === "running" || job.status === "queued") return ["Status"];
  return ["Status", "What's next?"];
}

function renderChat(job = state.job) {
  const log = $("chat-log");
  if (!log) return;
  const messages = job?.chat || [];
  if (!job) {
    log.innerHTML = `<div class="chat-msg assistant">Upload a photo to start. I can guide the stages, change the prompt, regenerate views or confirm the build.</div>`;
  } else if (!messages.length) {
    log.innerHTML = `<div class="chat-msg assistant">I'll guide this job through its stages. Ask “what's next” at any time.</div>`;
  } else {
    log.innerHTML = messages
      .map((m) => `<div class="chat-msg ${m.role === "user" ? "user" : "assistant"}">${escapeHtml(m.text)}</div>`)
      .join("");
  }
  log.scrollTop = log.scrollHeight;
  $("chat-quick").innerHTML = chatChips(job)
    .map((text) => `<button type="button" data-chip="${escapeHtml(text)}">${escapeHtml(text)}</button>`)
    .join("");
  $("chat-input").disabled = !job;
  $("chat-input").placeholder = job ? "e.g. regenerate the back view" : "Upload a photo first";
}

function openChat() {
  state.chatOpen = true;
  $("chat").hidden = false;
  document.querySelector(".stage")?.classList.add("chat-open");
  renderChat(state.job);
}

function closeChat() {
  state.chatOpen = false;
  $("chat").hidden = true;
  document.querySelector(".stage")?.classList.remove("chat-open");
}

async function sendChat(text) {
  const message = String(text || "").trim();
  if (!message) return;
  if (!state.job) {
    toast("Upload a photo first — the assistant works on a job.");
    return;
  }
  $("chat-input").value = "";
  try {
    const res = await fetch(`${BASE}api/jobs/${state.job.id}/chat`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ message }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "The assistant could not answer.");
    await showJob(data.job);
    if (data.job.status === "queued" || data.job.status === "running") pollJob(data.job.id);
  } catch (err) {
    toast(err.message || "The assistant could not answer.");
  }
}

function bind() {
  const drop = $("drop");
  const fileInput = $("file");

  const openPicker = () => {
    fileInput.value = "";
    fileInput.click();
  };
  drop.addEventListener("click", (e) => {
    if (e.target.closest("#replace")) return;
    openPicker();
  });
  drop.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      openPicker();
    }
  });
  $("replace").addEventListener("click", (e) => {
    e.preventDefault();
    e.stopPropagation();
    openPicker();
  });
  drop.addEventListener("dragover", (e) => {
    e.preventDefault();
    drop.classList.add("drag");
  });
  drop.addEventListener("dragleave", () => drop.classList.remove("drag"));
  drop.addEventListener("drop", (e) => {
    e.preventDefault();
    drop.classList.remove("drag");
    const file = e.dataTransfer.files?.[0];
    if (file) validateAndSet(file);
  });
  fileInput.addEventListener("change", () => {
    const file = fileInput.files?.[0];
    if (file) validateAndSet(file);
  });

  async function validateAndSet(file) {
    $("generate").disabled = true;
    try {
      const prepared = await prepareImage(file);
      setPreview(prepared.file, prepared.note);
    } catch (err) {
      toast(err.message === "size" ? "That photo is too large. Try a smaller one." : "That file is not a readable image. Try a JPEG, PNG, WebP or HEIC photo.");
      resetUpload();
    }
  }

  function decodeImage(file) {
    return new Promise((resolve, reject) => {
      const url = URL.createObjectURL(file);
      const img = new Image();
      img.onload = () => {
        URL.revokeObjectURL(url);
        resolve(img);
      };
      img.onerror = () => {
        URL.revokeObjectURL(url);
        reject(new Error("decode"));
      };
      img.src = url;
    });
  }

  async function prepareImage(file) {
    const name = (file.name || "photo").toLowerCase();
    const ext = name.match(/\.([a-z0-9]+)$/)?.[1] || "";
    const looksImage = /^image\//.test(file.type || "") || /^(png|jpe?g|webp|heic|heif|avif|gif|bmp|tiff?)$/.test(ext);
    if (!looksImage) throw new Error("type");
    if (file.size > 60 * 1024 * 1024) throw new Error("size");

    try {
      const img = await decodeImage(file);
      const width = img.naturalWidth || img.width;
      const height = img.naturalHeight || img.height;
      if (!width || !height) throw new Error("decode");
      const supported = /^image\/(png|jpeg|webp)$/.test(file.type || "");
      if (supported && file.size <= 18 * 1024 * 1024 && Math.max(width, height) <= 2000) return { file, note: "" };

      const scale = Math.min(1, 1600 / Math.max(width, height));
      const canvas = document.createElement("canvas");
      canvas.width = Math.max(1, Math.round(width * scale));
      canvas.height = Math.max(1, Math.round(height * scale));
      const ctx = canvas.getContext("2d");
      ctx.fillStyle = "#ffffff";
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
      const blob = await new Promise((resolve) => canvas.toBlob(resolve, "image/jpeg", 0.92));
      if (!blob) throw new Error("decode");
      const base = (file.name || "photo").replace(/\.[^.]+$/, "").replace(/[^a-z0-9_-]+/gi, "-").slice(0, 60) || "photo";
      const converted = new File([blob], `${base}.jpg`, { type: "image/jpeg" });
      return { file: converted, note: "Photo resized and converted for upload." };
    } catch {
      if (file.size > 19 * 1024 * 1024) throw new Error("size");
      return { file, note: "Photo selected. This format will be converted on the server." };
    }
  }

  $("height").addEventListener("input", () => {
    $("height-out").textContent = `${$("height").value} mm`;
    updateRange($("height"));
  });
  $("detail").addEventListener("input", () => {
    const choice = detailMap[Number($("detail").value)];
    $("detail-out").textContent = choice.label;
    updateEngineUI();
    updateRange($("detail"));
  });
  $("engine").addEventListener("change", () => {
    updateEngineUI();
  });
  $("hi3d-steps").addEventListener("input", () => {
    $("hi3d-steps-out").textContent = $("hi3d-steps").value;
    setRangeFill($("hi3d-steps"));
  });
  $("hi3d-coarse-steps").addEventListener("input", () => {
    $("hi3d-coarse-steps-out").textContent = $("hi3d-coarse-steps").value;
    setRangeFill($("hi3d-coarse-steps"));
  });
  $("hi3d-coarse-octree").addEventListener("input", () => {
    $("hi3d-coarse-octree-out").textContent = $("hi3d-coarse-octree").value;
    setRangeFill($("hi3d-coarse-octree"));
  });
  $("hi3d-faces").addEventListener("input", () => {
    $("hi3d-faces-out").textContent = hi3dFaceLabel($("hi3d-faces").value);
    setRangeFill($("hi3d-faces"));
  });
  $("hi3d-seed-dice").addEventListener("click", () => {
    $("hi3d-seed").value = String(randomSeed());
  });
  $("review-hi3d-steps").addEventListener("input", () => {
    $("review-hi3d-steps-out").textContent = $("review-hi3d-steps").value;
    setRangeFill($("review-hi3d-steps"));
    saveReview({
      hi3dScheduler: $("review-hi3d-scheduler").value,
      hi3dUpAxis: $("review-hi3d-upaxis").value,
      hi3dPrepare: $("review-hi3d-prepare").value === "on",
      hi3dGpu: $("review-hi3d-gpu").value,
    });
  });
  for (const id of ["review-hi3d-scheduler", "review-hi3d-upaxis", "review-hi3d-prepare", "review-hi3d-gpu"]) {
    $(id).addEventListener("change", () =>
      saveReview({
        hi3dScheduler: $("review-hi3d-scheduler").value,
        hi3dUpAxis: $("review-hi3d-upaxis").value,
        hi3dPrepare: $("review-hi3d-prepare").value === "on",
        hi3dGpu: $("review-hi3d-gpu").value,
      }),
    );
  }
  $("review-hi3d-steps").addEventListener("change", () =>
    saveReview({ hi3dSteps: Number($("review-hi3d-steps").value) }),
  );
  document.querySelectorAll('input[name="path"]').forEach((radio) => radio.addEventListener("change", updatePathUI));
  $("strength").addEventListener("input", () => {
    $("strength-out").textContent = strengthLabel(Number($("strength").value));
    setRangeFill($("strength"));
  });
  $("review-confirm").addEventListener("click", confirmReview);
  $("review-regenerate").addEventListener("click", () => regenerateViews());
  $("review-switch").addEventListener("click", switchPath);
  $("review-grid").addEventListener("click", (event) => {
    const button = event.target.closest("[data-regen]");
    if (button) regenerateViews([button.dataset.regen]);
  });
  $("review-prompt").addEventListener("change", () => saveReview({ stylePrompt: $("review-prompt").value.trim() }));
  $("review-strength").addEventListener("input", () => {
    const value = Number($("review-strength").value);
    $("review-strength-out").textContent = strengthLabel(value);
    setRangeFill($("review-strength"));
  });
  $("review-strength").addEventListener("change", () =>
    saveReview({ changeStrength: Number($("review-strength").value) / 100 }),
  );
  $("review-texture").addEventListener("change", () => saveReview({ texture: $("review-texture").value === "on" }));
  $("texture").addEventListener("change", () => {
    updateEngineUI();
    if (state.job?.status === "review") saveReview({ texture: $("texture").value === "on" });
  });
  $("chat-toggle").addEventListener("click", () => (state.chatOpen ? closeChat() : openChat()));
  $("chat-close").addEventListener("click", closeChat);
  $("chat-form").addEventListener("submit", (event) => {
    event.preventDefault();
    sendChat($("chat-input").value);
  });
  $("chat-quick").addEventListener("click", (event) => {
    const button = event.target.closest("[data-chip]");
    if (button) sendChat(button.dataset.chip);
  });
  $("vast-form").addEventListener("submit", (event) => {
    event.preventDefault();
    saveVastSettings();
  });
  $("vast-clear").addEventListener("click", () => saveVastSettings({ vastApiKey: null }));
  loadVastSettings();
  loadVastActions();
  $("vast-actions-refresh").addEventListener("click", () => loadVastActions());
  setInterval(() => {
    if (document.visibilityState === "visible") loadVastActions();
  }, 15000);
  $("gpu-open").addEventListener("click", openGpu);
  $("gpu-close").addEventListener("click", closeGpu);
  $("gpu-modal").addEventListener("click", (event) => {
    if (event.target === $("gpu-modal")) closeGpu();
  });
  $("gpu-refresh").addEventListener("click", () => {
    loadGpuSettings();
    loadGpuStatus();
  });
  $("gpu-settings-form").addEventListener("submit", (event) => {
    event.preventDefault();
    saveGpuSettings();
  });
  $("gpu-settings-form").addEventListener("input", () => {
    state.gpuSettingsDirty = true;
    gpuSettingsMessage("");
  });
  $("gpu-instances").addEventListener("click", (event) => {
    const confirmButton = event.target.closest("[data-gpu-confirm]");
    if (confirmButton) {
      runGpuAction(confirmButton.dataset.gpuId, confirmButton.dataset.gpuConfirm);
      return;
    }
    const cancelButton = event.target.closest("[data-gpu-cancel]");
    if (cancelButton) {
      state.gpuConfirm = null;
      renderGpuInstances(state.gpuStatus?.instances || [], state.gpuStatus?.assignments || []);
      return;
    }
    const actionButton = event.target.closest("[data-gpu-action]");
    if (!actionButton) return;
    const id = actionButton.dataset.gpuId;
    const action = actionButton.dataset.gpuAction;
    if (action === "destroy" && state.gpuConfirm !== id) {
      state.gpuConfirm = id;
      renderGpuInstances(state.gpuStatus?.instances || [], state.gpuStatus?.assignments || []);
      return;
    }
    runGpuAction(id, action);
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && state.gpuOpen) closeGpu();
  });
  setInterval(() => {
    if (state.gpuOpen && document.visibilityState === "visible") loadGpuStatus();
  }, 3000);
  $("restyle-run").addEventListener("click", () => runRestyle());
  $("restyle-revert").addEventListener("click", () => runRestyle({ revert: true }));
  $("cf-form").addEventListener("submit", (event) => {
    event.preventDefault();
    saveCloudflareSettings();
  });
  $("cf-clear").addEventListener("click", () => saveCloudflareSettings({ cloudflareApiToken: null }));
  $("bfl-form").addEventListener("submit", (event) => {
    event.preventDefault();
    saveBflSettings();
  });
  $("bfl-clear").addEventListener("click", () => saveBflSettings({ bflApiKey: null }));
  $("generate").addEventListener("click", generate);
  $("resume").addEventListener("click", async () => {
    if (!state.job) return;
    const btn = $("resume");
    btn.disabled = true;
    try {
      const res = await fetch(`${BASE}api/jobs/${state.job.id}/resume`, { method: "POST" });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "resume failed");
      btn.hidden = true;
      toast("Resuming from the last finished stage…");
      await refreshJobs();
      if (data.job) {
        showJob(data.job);
        pollJob(data.job.id);
      }
    } catch (err) {
      btn.disabled = false;
      toast(String(err.message || err));
    }
  });
  $("cancel").addEventListener("click", async () => {
    if (!state.job) return;
    await fetch(`${BASE}api/jobs/${state.job.id}`, { method: "DELETE" });
    clearInterval(state.poll);
    state.poll = null;
    toast("Generation cancelled.");
    refreshJobs();
    $("cancel").hidden = true;
    $("loading").hidden = true;
    $("generate").disabled = !state.file;
  });
  $("reset-view").addEventListener("click", () => {
    if (viewer && viewer.group.children.length) frameModel(viewer.group.children[0]);
  });
  $("screenshot").addEventListener("click", () => {
    if (!viewer) return toast("Preview is unavailable in this browser.");
    viewer.renderer.render(viewer.scene, viewer.camera);
    const a = document.createElement("a");
    a.download = `modefy-${Date.now()}.png`;
    a.href = viewer.renderer.domElement.toDataURL("image/png");
    a.click();
    toast("Snapshot saved.");
  });
  document.querySelectorAll(".seg").forEach((b) => b.addEventListener("click", () => applyView(b.dataset.view)));
  $("views").addEventListener("click", (event) => {
    const button = event.target.closest("[data-view]");
    if (button) openLightbox(state.job);
  });
  $("lightbox-close").addEventListener("click", closeLightbox);
  $("lightbox").addEventListener("click", (event) => {
    if (event.target.id === "lightbox") closeLightbox();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !$("lightbox").hidden) closeLightbox();
  });

  function updateRange(input) {
    const min = Number(input.min);
    const max = Number(input.max);
    const pct = ((Number(input.value) - min) / (max - min)) * 100;
    input.style.setProperty("--fill", `${pct}%`);
  }
  updateRange($("height"));
  updateRange($("detail"));
  for (const id of ["hi3d-steps", "hi3d-coarse-steps", "hi3d-coarse-octree", "hi3d-faces"]) setRangeFill($(id));
  $("hi3d-steps-out").textContent = $("hi3d-steps").value;
  $("hi3d-coarse-steps-out").textContent = $("hi3d-coarse-steps").value;
  $("hi3d-coarse-octree-out").textContent = $("hi3d-coarse-octree").value;
  $("hi3d-faces-out").textContent = hi3dFaceLabel($("hi3d-faces").value);
  $("strength-out").textContent = strengthLabel(Number($("strength").value));
  setRangeFill($("strength"));
  updatePathUI();
  updateEngineUI();
}

function updateEngineUI() {
  const pathMulti = currentPath() === "multiview";
  const hunyuan = pathMulti || $("engine").value === "hunyuan";
  const isHi3d = !pathMulti && $("engine").value === "hi3d";
  const pill = $("engine-pill");
  if (pill) pill.innerHTML = `<i></i> ${isHi3d ? "Hi3D · Kaggle API" : hunyuan ? "Hunyuan3D · Kaggle" : "TripoSR · local"}`;
  for (const id of ["hi3d-fields", "hi3d-coarse-steps-field", "hi3d-coarse-octree-field", "hi3d-faces-field", "hi3d-gpu-field", "hi3d-seed-field", "hi3d-removebg-field", "hi3d-sampler-field"]) {
    const el = $(id);
    if (el) el.hidden = !isHi3d;
  }
  if ($("hi3d-gpu-field")) $("hi3d-gpu-field").hidden = !isHi3d || !state.hi3dOnDemand;
  $("texture-note").textContent = isHi3d
    ? "Hi3D v1.0 outputs geometry only — no texture pass is run."
    : hunyuan
      ? "Geometry only skips Hunyuan's paint stage — faster, and returns an untextured mesh."
      : "TripoSR always outputs geometry; High mode bakes view colours when texture is on.";
  if (pathMulti) {
    $("estimate").textContent =
      "FLUX views first, then Hunyuan3D multiview on Kaggle: roughly 15–30 min plus 1–3 min for the views. Nothing runs until you confirm the review.";
  } else if (isHi3d) {
    const choice = detailMap[Number($("detail").value)];
    $("estimate").textContent =
      `Hi3D v1.0 on Kaggle refines high-resolution geometry from the reviewed photo (${choice.quality} → resolution ${choice.quality === "draft" ? 512 : choice.quality === "balanced" ? 1024 : 1536}). Expect several minutes on a GPU; geometry only. Nothing runs until you confirm the review.`;
  } else if (hunyuan) {
    $("estimate").textContent =
      "Single image to Hunyuan3D 2.1 on Kaggle: roughly 15–30 min, textured PBR output. The licence excludes the UK, EU and South Korea. Nothing runs until you confirm the review.";
  } else {
    const choice = detailMap[Number($("detail").value)];
    $("estimate").textContent =
      choice.quality === "high"
        ? "High: 256-resolution extraction with colour bake. Expect 5–8 min on this CPU after you confirm the review."
        : "About 3 min on this CPU after you confirm the review. Exports are watertight, millimetre-scaled and sit flat on the bed.";
  }
}

function vastMessage(text, kind) {
  const el = $("vast-msg");
  el.textContent = text || "";
  el.classList.toggle("ok", kind === "ok");
  el.classList.toggle("err", kind === "err");
}

let vastActionsBusy = false;

async function loadVastActions() {
  if (vastActionsBusy) return;
  vastActionsBusy = true;
  try {
    const res = await fetch(`${BASE}api/vast`, { cache: "no-store" });
    if (!res.ok) return;
    const data = await res.json();
    renderVastActions(Array.isArray(data.actions) ? data.actions : []);
  } catch {
  } finally {
    vastActionsBusy = false;
  }
}

function renderVastActions(actions) {
  const list = $("vast-actions");
  if (!list) return;
  if (!actions.length) {
    list.innerHTML = `<li class="hint">No GPU actions yet.</li>`;
    return;
  }
  list.innerHTML = actions
    .map((row) => {
      const managed = Number(row.managed) !== 0;
      const when = new Date(Number(row.at) * 1000).toLocaleTimeString([], {
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
      });
      const detail = [row.instance_id ? `#${row.instance_id}` : "", row.status, row.detail]
        .filter(Boolean)
        .join(" · ");
      return `<li class="gpu-action" data-managed="${managed ? "true" : "false"}">
        <span class="when">${escapeHtml(String(when))}</span>
        <strong>${escapeHtml(String(row.action || ""))}</strong>
        <span class="badge">${managed ? escapeHtml(String(row.via || "manager")) : "job API"}</span>
        <span class="detail">${escapeHtml(String(detail))}</span>
      </li>`;
    })
    .join("");
}

// --- GPU manager ---------------------------------------------------------
// The daemon is the source of record; this page only renders its status and
// forwards allow-listed actions through the server proxy. Tokens stay masked.

const GPU_LABELS = { gb10: "GB10", "5090d": "RTX 5090D" };
const GPU_SETTING_FIELDS = [
  ["gpu-max-instances", "max_instances"],
  ["gpu-max-per-card", "max_per_card"],
  ["gpu-max-parallel", "max_parallel_jobs"],
  ["gpu-idle-stop", "idle_stop_seconds"],
  ["gpu-stopped-keep", "stopped_keep_seconds"],
  ["gpu-max-dph", "max_hourly_dph"],
  ["gpu-heartbeat", "heartbeat_ttl_seconds"],
];

function gpuLabel(gpu) {
  const key = String(gpu || "").toLowerCase();
  return GPU_LABELS[key] || String(gpu || "GPU").toUpperCase();
}

function maskGpuToken(token) {
  const value = token == null ? "" : String(token);
  if (!value) return "—";
  const chars = [...value];
  return chars.length >= 12 ? `••••${chars.slice(-4).join("")}` : "••••";
}

function gpuWhen(at) {
  const value = Number(at);
  if (!value) return "";
  return new Date(value * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function gpuShowError(message, detail) {
  const alert = $("gpu-alert");
  if (!alert) return;
  const dot = $("gpu-dot");
  if (!message) {
    alert.hidden = true;
    alert.innerHTML = "";
    if (dot) {
      dot.classList.remove("down");
      dot.classList.add("ok");
    }
    return;
  }
  alert.hidden = false;
  alert.innerHTML = `<strong>${escapeHtml(message)}</strong>${detail ? `<span>${escapeHtml(String(detail))}</span>` : ""}`;
  if (dot) {
    dot.classList.remove("ok");
    dot.classList.add("down");
  }
  const summary = $("gpu-summary");
  if (summary) summary.textContent = "GPU manager unreachable";
}

function renderGpuSettings(settings) {
  if (!settings || typeof settings !== "object") return;
  for (const [id, key] of GPU_SETTING_FIELDS) {
    const el = $(id);
    if (el && settings[key] != null) el.value = String(settings[key]);
  }
}

function renderGpuInstances(instances, assignments) {
  const list = $("gpu-instances");
  if (!list) return;
  instances = (Array.isArray(instances) ? instances : []).filter((row) => row && row.status !== "destroyed");
  const active = new Map();
  for (const row of Array.isArray(assignments) ? assignments : []) {
    if (row && row.status === "active" && row.instance_id) active.set(String(row.instance_id), row);
  }
  const count = $("gpu-instance-count");
  if (count) count.textContent = `${instances.length} card${instances.length === 1 ? "" : "s"}`;
  if (!instances.length) {
    list.innerHTML = `<p class="hint">No rented GPUs yet.</p>`;
    return;
  }
  list.innerHTML = instances
    .map((row) => {
      const id = String(row.instance_id ?? "");
      const status = String(row.status || "unknown");
      const job = active.get(id);
      const url = row.public_url
        ? `<a href="${escapeHtml(String(row.public_url))}" target="_blank" rel="noreferrer">${escapeHtml(String(row.public_url))}</a>`
        : "—";
      const busy = gpuActionBusy.has(id);
      const actions = [];
      if (status === "stopped" || status === "error") {
        actions.push(`<button type="button" data-gpu-action="start" data-gpu-id="${escapeHtml(id)}"${busy ? " disabled" : ""}>Start</button>`);
      }
      if (status === "running" || status === "starting" || status === "provisioning") {
        actions.push(`<button type="button" data-gpu-action="stop" data-gpu-id="${escapeHtml(id)}"${busy ? " disabled" : ""}>Stop</button>`);
      }
      actions.push(`<button type="button" class="danger" data-gpu-action="destroy" data-gpu-id="${escapeHtml(id)}"${busy ? " disabled" : ""}>Destroy</button>`);
      const confirm =
        state.gpuConfirm === id
          ? `<div class="gpu-confirm">
        <span>Destroy ${escapeHtml(gpuLabel(row.gpu))} #${escapeHtml(id)}? A stopped card still bills storage; a running one is terminated.</span>
        <button type="button" class="link danger" data-gpu-confirm="destroy" data-gpu-id="${escapeHtml(id)}">Destroy now</button>
        <button type="button" class="link" data-gpu-cancel="${escapeHtml(id)}">Cancel</button>
      </div>`
          : "";
      return `<article class="gpu-instance" data-gpu="${escapeHtml(String(row.gpu || ""))}" data-instance="${escapeHtml(id)}" data-status="${escapeHtml(status)}">
        <div class="gpu-instance-top">
          <span class="gpu-tag">${escapeHtml(gpuLabel(row.gpu))}</span>
          <span class="gpu-state" data-state="${escapeHtml(status)}">${escapeHtml(status)}</span>
          <span class="gpu-price">$${Number(row.dph || 0).toFixed(2)}/h</span>
        </div>
        <dl class="gpu-meta">
          <div><dt>Instance</dt><dd>#${escapeHtml(id)}</dd></div>
          <div><dt>URL</dt><dd>${url}</dd></div>
          <div><dt>Current job</dt><dd>${job ? escapeHtml(String(job.job_id || "—")) : "—"}</dd></div>
          <div><dt>Token</dt><dd><code>${escapeHtml(maskGpuToken(row.api_token))}</code></dd></div>
        </dl>
        ${row.last_error ? `<p class="error">${escapeHtml(String(row.last_error))}</p>` : ""}
        <div class="gpu-instance-actions">${actions.join("")}</div>
        ${confirm}
      </article>`;
    })
    .join("");
}

function renderGpuQueue(data) {
  const activeIds = Array.isArray(data.activeIds) ? data.activeIds : [];
  const queuedIds = Array.isArray(data.queuedIds) ? data.queuedIds : [];
  const waiting = Array.isArray(data.queue) ? data.queue : [];
  const assignments = Array.isArray(data.assignments) ? data.assignments : [];
  const chips = [
    ...activeIds.map((id) => `<span class="gpu-chip active">${escapeHtml(String(id))} · running</span>`),
    ...queuedIds.map((id) => `<span class="gpu-chip">${escapeHtml(String(id))} · waiting</span>`),
  ];
  $("gpu-server-jobs").innerHTML = chips.length ? chips.join("") : `<span class="hint">No server jobs.</span>`;
  $("gpu-server-count").textContent = `${activeIds.length} active · ${queuedIds.length} queued`;
  $("gpu-queue-count").textContent = `${activeIds.length + queuedIds.length} server · ${waiting.length} daemon waiting`;
  $("gpu-daemon-count").textContent = `${waiting.length} waiting`;
  $("gpu-daemon-queue").innerHTML = waiting.length
    ? waiting
        .map(
          (row) =>
            `<li><span class="gpu-queue-gpu">${escapeHtml(gpuLabel(row.gpu))}</span><span class="gpu-queue-job">${escapeHtml(String(row.job_id || "—"))}</span><span class="hint">since ${escapeHtml(gpuWhen(row.requested_at) || "—")}</span></li>`,
        )
        .join("")
    : `<li class="hint">Nothing waiting.</li>`;
  const shown = assignments.filter((row) => row && (row.status === "active" || row.status === "waiting"));
  $("gpu-assignment-count").textContent = `${shown.length}`;
  $("gpu-assignments").innerHTML = shown.length
    ? shown
        .map(
          (row) =>
            `<li><span class="gpu-queue-gpu">${escapeHtml(gpuLabel(row.gpu))}</span><span class="gpu-queue-job">${escapeHtml(String(row.job_id || "—"))}${row.instance_id ? ` · #${escapeHtml(String(row.instance_id))}` : ""}</span><span class="gpu-queue-state">${escapeHtml(String(row.status || ""))}</span></li>`,
        )
        .join("")
    : `<li class="hint">No assignments.</li>`;
}

function renderGpuActions(rows) {
  const list = $("gpu-actions-list");
  if (!list) return;
  if (!rows.length) {
    list.innerHTML = `<li class="hint">No GPU actions yet.</li>`;
    return;
  }
  list.innerHTML = rows
    .map((row) => {
      const managed = Number(row.managed) !== 0;
      const detail = [row.instance_id ? `#${row.instance_id}` : "", row.status, row.detail].filter(Boolean).join(" · ");
      return `<li class="gpu-action" data-managed="${managed ? "true" : "false"}">
        <span class="when">${escapeHtml(gpuWhen(row.at) || "")}</span>
        <strong>${escapeHtml(String(row.action || ""))}</strong>
        <span class="badge">${managed ? escapeHtml(String(row.via || "manager")) : "job API"}</span>
        <span class="detail">${escapeHtml(String(detail))}</span>
      </li>`;
    })
    .join("");
}

function renderGpuStatus(data) {
  state.gpuStatus = data;
  if (!state.gpuSettingsDirty) renderGpuSettings(data.settings);
  const rawInstances = Array.isArray(data.instances) ? data.instances : [];
  const instances = rawInstances.filter((row) => row && row.status !== "destroyed");
  const assignments = Array.isArray(data.assignments) ? data.assignments : [];
  const running = instances.filter((row) => row.status === "running").length;
  const waiting = (Array.isArray(data.queuedIds) ? data.queuedIds.length : 0) + (Array.isArray(data.queue) ? data.queue.length : 0);
  $("gpu-summary").textContent = `${instances.length} rented · ${running} running · $${Number(data.hourlySpend || 0).toFixed(2)}/h · ${waiting} queued`;
  renderGpuInstances(instances, assignments);
  renderGpuQueue(data);
  renderGpuActions(Array.isArray(data.actions) ? data.actions : []);
}

async function loadGpuStatus() {
  if (gpuStatusBusy) return;
  gpuStatusBusy = true;
  try {
    const res = await fetch(`${BASE}api/gpu/status`, { cache: "no-store" });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      gpuShowError(data.error || "GPU manager unreachable", data.detail || `Status ${res.status}`);
      return;
    }
    gpuShowError(null);
    renderGpuStatus(data);
  } catch (err) {
    gpuShowError("GPU manager unreachable", err && err.message ? err.message : String(err));
  } finally {
    gpuStatusBusy = false;
  }
}

async function loadGpuSettings() {
  if (gpuSettingsBusy) return;
  gpuSettingsBusy = true;
  try {
    const res = await fetch(`${BASE}api/gpu/settings`, { cache: "no-store" });
    if (!res.ok) return;
    const data = await res.json().catch(() => null);
    if (data && !state.gpuSettingsDirty) renderGpuSettings(data);
  } catch {
  } finally {
    gpuSettingsBusy = false;
  }
}

function openGpu() {
  state.gpuOpen = true;
  state.gpuConfirm = null;
  $("gpu-modal").hidden = false;
  $("gpu-close").focus();
  loadGpuSettings();
  loadGpuStatus();
}

function closeGpu() {
  state.gpuOpen = false;
  state.gpuConfirm = null;
  state.gpuSettingsDirty = false;
  $("gpu-modal").hidden = true;
}

function gpuSettingsMessage(text, kind) {
  const el = $("gpu-settings-msg");
  if (!el) return;
  el.textContent = text || "";
  el.classList.toggle("ok", kind === "ok");
  el.classList.toggle("err", kind === "err");
}

function gpuSettingsPayload() {
  const payload = {};
  for (const [id, key] of GPU_SETTING_FIELDS) {
    const raw = $(id).value.trim();
    const value = Number(raw);
    if (!raw || !Number.isFinite(value)) return { error: "Every GPU setting needs a number." };
    payload[key] = value;
  }
  return { payload };
}

async function saveGpuSettings() {
  const { payload, error } = gpuSettingsPayload();
  if (error) {
    gpuSettingsMessage(error, "err");
    return;
  }
  const button = $("gpu-settings-save");
  button.disabled = true;
  gpuSettingsMessage("Saving…");
  try {
    const res = await fetch(`${BASE}api/gpu/settings`, {
      method: "PUT",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      gpuSettingsMessage(data.error || "Could not save GPU settings.", "err");
      return;
    }
    state.gpuSettingsDirty = false;
    renderGpuSettings(data);
    gpuSettingsMessage("Saved", "ok");
    loadGpuStatus();
  } catch {
    gpuSettingsMessage("GPU manager unreachable", "err");
  } finally {
    button.disabled = false;
  }
}

async function runGpuAction(id, action) {
  if (!id || !action) return;
  gpuActionBusy.add(id);
  state.gpuConfirm = null;
  renderGpuInstances(state.gpuStatus?.instances || [], state.gpuStatus?.assignments || []);
  try {
    const res = await fetch(`${BASE}api/gpu/instances/${encodeURIComponent(id)}/${encodeURIComponent(action)}`, { method: "POST" });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      toast(data.error || `Could not ${action} #${id}.`);
      return;
    }
    toast(`${action[0].toUpperCase()}${action.slice(1)} requested for #${id}.`);
    await loadGpuStatus();
  } catch {
    toast("GPU manager unreachable");
  } finally {
    gpuActionBusy.delete(id);
    renderGpuInstances(state.gpuStatus?.instances || [], state.gpuStatus?.assignments || []);
  }
}

function renderVastSettings(data) {  const key = data.vastApiKey || {};
  const comfy = data.vastComfyUrl || {};
  const hi3d = data.hi3dApiUrl || {};
  const image = data.vastImage || {};
  const image5090d = data.vastImage5090d || {};
  $("vast-key").value = "";
  $("vast-key").placeholder = key.set
    ? `Saved ${key.hint || "••••"} — paste a new key to replace`
    : "Paste your Vast.ai API key";
  $("vast-key-note").textContent = key.set
    ? `${key.source === "env" ? "From modefy.env" : "Saved in settings"}. Clearing restores the env value, if any.`
    : "Used for on-demand Hi3D GPU instances. Stored on this host in the data folder, never in git.";
  $("vast-clear").hidden = key.source !== "settings";
  $("vast-comfy-url").value = comfy.value || "";
  $("vast-hi3d-url").value = hi3d.value || "";
  $("vast-image").value = image.value || "";
  $("vast-image-5090d").value = image5090d.value || "";
  const onDemand = key.set && Boolean(image.value);
  $("vast-status").textContent = onDemand ? "on-demand ready" : key.set ? "image needed" : "key needed";
  renderBflSettings(data);
  renderCloudflareSettings(data);
}

function renderBflSettings(data) {
  const bfl = data.bfl || {};
  const key = bfl.apiKey || {};
  $("bfl-key").value = "";
  $("bfl-key").placeholder = key.set
    ? `Saved ${key.hint || "••••"} — paste a new key to replace`
    : "Paste a BFL API key";
  $("bfl-key-note").textContent = key.set
    ? `${key.source === "env" ? "From modefy.env" : "Saved in settings"}. Runs FLUX 3.1 on api.bfl.ai and is tried first.`
    : "Runs FLUX 3.1 on api.bfl.ai and is tried first. Stored on this host in the data folder, never in git or chat.";
  $("bfl-clear").hidden = key.source !== "settings";
  $("bfl-status").textContent = key.set ? "ready (tried first)" : "key needed";
}

function bflMessage(text, kind) {
  const el = $("bfl-msg");
  el.textContent = text || "";
  el.classList.toggle("ok", kind === "ok");
  el.classList.toggle("err", kind === "err");
}

async function saveBflSettings(override) {
  let body = override;
  if (!body) {
    const typed = $("bfl-key").value.trim();
    // An empty field means "keep the saved key"; only a typed value replaces it.
    if (!typed) return bflMessage("Paste a key first, or Clear to remove the saved one.", "err");
    body = { bflApiKey: typed };
  }
  bflMessage("Saving…");
  try {
    const res = await fetch(`${BASE}api/settings`, {
      method: "PUT",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Could not save.");
    renderVastSettings(data);
    bflMessage("Saved.", "ok");
    await loadConfig();
  } catch (err) {
    bflMessage(err.message || "Could not save.", "err");
  }
}

function renderCloudflareSettings(data) {
  const cf = data.cloudflare || {};
  const account = cf.accountId || {};
  const token = cf.apiToken || {};
  state.cloudflare = { accountId: Boolean(account.value), tokenSet: Boolean(token.set) };
  $("cf-account").value = account.value || "";
  $("cf-token").value = "";
  $("cf-token").placeholder = token.set
    ? `Saved ${token.hint || "••••"} — paste a new token to replace`
    : "Paste a Cloudflare API token";
  $("cf-token-note").textContent = token.set
    ? `${token.source === "env" ? "From modefy.env" : "Saved in settings"}. Needs the Workers AI permission.`
    : "Needs the Workers AI permission. Stored on this host in the data folder, never in git or chat.";
  $("cf-clear").hidden = token.source !== "settings";
  $("cf-status").textContent = account.value && token.set ? "ready (fallback, free)" : token.set ? "account ID needed" : "token needed";
}

function cfMessage(text, kind) {
  const el = $("cf-msg");
  el.textContent = text || "";
  el.classList.toggle("ok", kind === "ok");
  el.classList.toggle("err", kind === "err");
}

async function saveCloudflareSettings(override) {
  let body = override;
  if (!body) {
    body = { cloudflareAccountId: $("cf-account").value.trim() };
    const typed = $("cf-token").value.trim();
    if (typed) body.cloudflareApiToken = typed;
  }
  cfMessage("Saving…");
  try {
    const res = await fetch(`${BASE}api/settings`, {
      method: "PUT",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Could not save.");
    renderVastSettings(data);
    cfMessage("Saved.", "ok");
    await loadConfig();
  } catch (err) {
    cfMessage(err.message || "Could not save.", "err");
  }
}

async function loadVastSettings() {
  try {
    const res = await fetch(`${BASE}api/settings`, { cache: "no-store" });
    if (!res.ok) throw new Error();
    renderVastSettings(await res.json());
  } catch {
    $("vast-status").textContent = "unavailable";
  }
}

async function saveVastSettings(override) {
  let body = override;
  if (!body) {
    body = { vastComfyUrl: $("vast-comfy-url").value.trim(), hi3dApiUrl: $("vast-hi3d-url").value.trim(), vastImage: $("vast-image").value.trim(), vastImage5090d: $("vast-image-5090d").value.trim() };
    // An empty key field means "keep the saved key"; only a typed value replaces it.
    const typedKey = $("vast-key").value.trim();
    if (typedKey) body.vastApiKey = typedKey;
  }
  vastMessage("Saving…");
  try {
    const res = await fetch(`${BASE}api/settings`, {
      method: "PUT",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Could not save.");
    renderVastSettings(data);
    vastMessage("Saved.", "ok");
    await loadConfig();
  } catch (err) {
    vastMessage(err.message || "Could not save.", "err");
  }
}

async function loadGpuOptions() {
  try {
    const res = await fetch(`${BASE}api/vast/gpu-options`, { cache: "no-store" });
    if (!res.ok) return;
    const data = await res.json();
    document.querySelectorAll("[data-gpu-cost]").forEach((el) => {
      const entry = data[el.dataset.gpuCost];
      if (!entry || typeof entry.dph !== "number") return;
      el.textContent = `$${entry.dph.toFixed(2)}/h${entry.live ? "" : " est."}`;
      el.title = entry.error
        ? `Live price unavailable: ${entry.error}`
        : `Cheapest usable ${entry.marketGpuName || entry.gpuName} offer`;
    });
  } catch {}
}

async function loadConfig() {
  try {
    const res = await fetch(`${BASE}api/config`, { cache: "no-store" });
    const data = await res.json();
    const ready = Boolean(data.flux?.configured);
    state.fluxReady = ready;
    state.flux = data.flux || null;
    const chain = data.flux?.bfl && data.flux?.cloudflare ? "BFL 3.1 → Cloudflare" : data.flux?.bfl ? `${data.flux.model || "BFL 3.1"}` : data.flux?.cloudflare ? "Cloudflare (free)" : "not configured";
    $("flux-status").textContent = ready ? `FLUX: ${chain}` : "FLUX: not configured";
    $("flux-status").title = ready
      ? "Black Forest Labs FLUX 3.1 is tried first; Cloudflare FLUX.2 is the free fallback if it fails."
      : "Add a BFL key in Settings to run FLUX 3.1, or a free Cloudflare account ID + API token as fallback.";

    const hy = data.hunyuan || {};
    state.hunyuanReady = Boolean(hy.configured);
    const option = document.querySelector('#engine option[value="hunyuan"]');
    if (option) {
      option.disabled = !state.hunyuanReady;
      option.textContent = state.hunyuanReady ? "Hunyuan3D 2.1 · Kaggle GPU" : "Hunyuan3D 2.1 · not configured";
    }
    if (!state.hunyuanReady && $("engine").value === "hunyuan") $("engine").value = "triposr";
    const hi = data.hi3d || {};
    state.hi3dReady = Boolean(hi.configured);
    state.hi3dOnDemand = Boolean(hi.vast?.configured);
    const hi3dOption = document.querySelector('#engine option[value="hi3d"]');
    if (hi3dOption) {
      hi3dOption.disabled = !state.hi3dReady;
      hi3dOption.textContent = state.hi3dReady ? "Hi3D v1.0 · Kaggle API" : "Hi3D v1.0 · not configured";
    }
    if (!state.hi3dReady && $("engine").value === "hi3d") $("engine").value = "triposr";
    const comfyServer = (data.comfy?.servers || []).find((s) => s.id === "vast");
    const comfyVastOption = document.querySelector('#comfy option[value="vast"]');
    if (comfyServer && comfyVastOption) {
      comfyVastOption.textContent = `On · ${comfyServer.label}`;
      comfyVastOption.disabled = comfyServer.configured === false;
      if (comfyVastOption.disabled && $("comfy").value === "vast") $("comfy").value = "off";
    }
    const comfyHost = data.comfy?.vastUrl || "";
    $("comfy-note").textContent = comfyHost
      ? `Runs the ComfyUI post workflow. Vast.ai uses the remote ComfyUI server at ${comfyHost} for generation/post-processing.`
      : "Runs the ComfyUI post workflow. Set the “Vast ComfyUI URL” in Vast.ai settings to enable the Vast.ai GPU option.";
    const multiRadio = document.querySelector('input[name="path"][value="multiview"]');
    if (multiRadio && (!ready || !state.hunyuanReady)) {
      multiRadio.disabled = true;
      multiRadio.closest(".path-card")?.classList.add("is-disabled");
      if (currentPath() === "multiview") {
        const direct = document.querySelector('input[name="path"][value="direct"]');
        if (direct) direct.checked = true;
      }
    }
    $("engine-note").textContent = state.hunyuanReady
      ? `Runs on Kaggle T4 GPUs${hy.weightsDataset ? " with the cached weights dataset" : hy.weightsLocal ? " — local weights cached, but the Kaggle dataset is not attached" : " — weights download once per job"}. ${hy.licenseNote || ""}`
      : "Add KAGGLE_API_TOKEN and KAGGLE_USERNAME in /etc/modefy/modefy.env to enable the Kaggle GPU engine.";
    updatePathUI();
  } catch {
    $("flux-status").textContent = "FLUX: unavailable";
    $("engine-note").textContent = "Engine configuration unavailable.";
  }
}

loadConfig();
loadGpuOptions();
loadGpuStatus();
refreshJobs().then(() => {
  const latest = state.jobs.find((j) => j.status === "review") || state.jobs.find((j) => j.status === "done");
  if (latest) showJob(latest);
  renderChat(state.job);
});
