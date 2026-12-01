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
};

const detailMap = [
  { label: "Draft", quality: "draft", detail: 0.35 },
  { label: "Balanced", quality: "balanced", detail: 0.6 },
  { label: "Fine", quality: "fine", detail: 1 },
  { label: "High", quality: "high", detail: 1.4 },
];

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

function applyView(mode) {
  if (!viewer) return;
  state.view = mode;
  document.querySelectorAll(".seg").forEach((b) => b.classList.toggle("active", b.dataset.view === mode));
  viewer.group.traverse((o) => {
    if (!o.isMesh) return;
    if (mode === "solid") {
      if (o.userData.originalMaterial) o.material = o.userData.originalMaterial;
      if (o.material) o.material.wireframe = false;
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
  $("job-card").hidden = false;
  $("job-stage").textContent = job.stage || "Working";
  $("job-pct").textContent = `${Math.round(job.progress || 0)}%`;
  $("job-bar").style.width = `${job.progress || 0}%`;
  $("job-time").textContent = job.status === "done" ? formatDuration(job.durationMs) : job.status === "running" ? (String(job.engine || "").startsWith("Hunyuan") ? "Kaggle GPU · one job at a time" : "Local CPU · one job at a time") : "";
  $("cancel").hidden = job.status !== "running" && job.status !== "queued";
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
      return `<figure><img src="${BASE}api/jobs/${job.id}/files/${name}" alt="${escapeHtml(label)} view" /><figcaption>${escapeHtml(label)}</figcaption></figure>`;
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
  $("result").hidden = job.status !== "done";
  if (job.status !== "done") clearModel();
  if (job.status === "done" && job.files?.["model.glb"]) {
    if (viewer) {
      try {
        await loadModel(`${BASE}api/jobs/${job.id}/files/model.glb`);
      } catch {
        toast("Could not load the generated preview.");
      }
    }
    statsFor(job);
    downloadsFor(job);
    $("result").hidden = false;
  }
  if (scroll) $("job-card").scrollIntoView({ behavior: "smooth", block: "nearest" });
}

function escapeHtml(s) {
  return s.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function renderHistory() {
  const el = $("history");
  const done = state.jobs.filter((j) => j.status === "done" || j.status === "failed" || j.status === "running" || j.status === "queued");
  $("history-count").textContent = done.length ? `${done.length} model${done.length === 1 ? "" : "s"}` : "";
  if (!done.length) {
    el.innerHTML = `<p class="empty-note">Your generated models appear here.</p>`;
    return;
  }
  const trashIcon = `<svg viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M3 5h10M6 5V3h4v2m-6 0 1 9h6l1-9" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
  el.innerHTML = done
    .slice(0, 60)
    .map((j) => {
      const removable = j.status === "done" || j.status === "failed" || j.status === "cancelled";
      return `<div class="history-row">
        <button type="button" class="history-item ${state.job?.id === j.id ? "active" : ""}" data-id="${j.id}">
          <img src="${BASE}api/jobs/${j.id}/image" alt="" loading="lazy" />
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
      if (job.status === "done" || job.status === "failed" || job.status === "cancelled") {
        clearInterval(state.poll);
        state.poll = null;
        $("generate").disabled = !state.file;
        await refreshJobs();
        await showJob(job);
        if (job.status === "done") toast("Model ready — STL, OBJ and rigged GLB exported.");
        if (job.status === "failed") toast("Generation failed. See the message in the job card.");
      }
    } catch {}
  }, 1200);
}

async function generate() {
  if (!state.file) return;
  const d = detailMap[Number($("detail").value)];
  const fd = new FormData();
  fd.append("image", state.file);
  fd.append("name", state.file.name.replace(/\.[^.]+$/, ""));
  fd.append("heightMm", $("height").value);
  fd.append("quality", d.quality);
  fd.append("detail", String(d.detail));
  fd.append("rig", $("rig").value);
  fd.append("base", $("base").value);
  fd.append("stylePrompt", $("style-prompt").value.trim());
  fd.append("engine", $("engine").value);
  fd.append("useFlux", $("engine").value === "hunyuan" || $("use-flux").checked ? "on" : "off");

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
    pollJob(data.job.id);
  } catch (err) {
    toast(err.message || "Could not start generation.");
    $("generate").disabled = !state.file;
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
    if ($("engine").value === "hunyuan") $("use-flux").checked = true;
    updateEngineUI();
  });
  $("generate").addEventListener("click", generate);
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
}

function updateEngineUI() {
  const hunyuan = $("engine").value === "hunyuan";
  const pill = $("engine-pill");
  if (pill) pill.innerHTML = `<i></i> ${hunyuan ? "Hunyuan3D · Kaggle" : "TripoSR · local"}`;
  if (hunyuan) {
    $("estimate").textContent = "Hunyuan3D 2.1 via Kaggle: roughly 15–30 min, textured PBR output. The licence excludes the UK, EU and South Korea.";
  } else {
    const choice = detailMap[Number($("detail").value)];
    $("estimate").textContent = choice.quality === "high"
      ? "High: 256-resolution extraction with 4 views and colour bake. Expect 5–8 min on this CPU."
      : "Estimate: about 3 min on this CPU. Exports are watertight, millimetre-scaled and sit flat on the bed.";
  }
}

async function loadConfig() {
  try {
    const res = await fetch(`${BASE}api/config`, { cache: "no-store" });
    const data = await res.json();
    const ready = Boolean(data.flux?.configured);
    const chain = data.flux?.cloudflare && data.flux?.bfl ? "Cloudflare → BFL" : data.flux?.cloudflare ? "Cloudflare" : data.flux?.bfl ? "BFL" : "not configured";
    $("use-flux").disabled = !ready;
    $("flux-status").textContent = ready ? `FLUX: ${chain}` : "FLUX: not configured";
    $("flux-status").title = ready ? `FLUX provider chain: ${chain}` : "Add Cloudflare Workers AI or BFL credentials in /etc/modefy/modefy.env";

    const hy = data.hunyuan || {};
    state.hunyuanReady = Boolean(hy.configured);
    const option = document.querySelector('#engine option[value="hunyuan"]');
    if (option) {
      option.disabled = !state.hunyuanReady;
      option.textContent = state.hunyuanReady ? "Hunyuan3D 2.1 · Kaggle GPU" : "Hunyuan3D 2.1 · not configured";
    }
    if (!state.hunyuanReady && $("engine").value === "hunyuan") $("engine").value = "triposr";
    $("engine-note").textContent = state.hunyuanReady
      ? `Runs on Kaggle T4 GPUs${hy.weightsDataset ? " with the cached weights dataset" : hy.weightsLocal ? " — local weights cached, but the Kaggle dataset is not attached" : " — weights download once per job"}. ${hy.licenseNote || ""}`
      : "Add KAGGLE_API_TOKEN and KAGGLE_USERNAME in /etc/modefy/modefy.env to enable the Kaggle GPU engine.";
    updateEngineUI();
  } catch {
    $("flux-status").textContent = "FLUX: unavailable";
    $("engine-note").textContent = "Engine configuration unavailable.";
  }
}

loadConfig();
refreshJobs().then(() => {
  const latest = state.jobs.find((j) => j.status === "done");
  if (latest) showJob(latest);
});
