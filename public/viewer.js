const wantWebGpu = new URLSearchParams(location.search).get("webgpu") === "1";
const THREE = wantWebGpu ? await import("three/webgpu") : await import("three");
const { OrbitControls } = await import("three/addons/controls/OrbitControls.js");
const { GLTFLoader } = await import("three/addons/loaders/GLTFLoader.js");
const { RoomEnvironment } = await import("three/addons/environments/RoomEnvironment.js");
const { MeshoptSimplifier } = await import("meshoptimizer/meshopt_simplifier.module.js");
const { MeshoptEncoder } = await import("meshoptimizer/meshopt_encoder.module.js");

const $ = (id) => document.getElementById(id);
const isMobile = matchMedia("(pointer: coarse)").matches;
const PREVIEW_TRIANGLES = isMobile ? 90000 : 150000;
const VIEW_DPR = Math.min(devicePixelRatio || 1, isMobile ? 1 : 2);

const diagSent = new Set();
function postDiag(payload) {
  fetch(new URL("api/client-error", document.baseURI), { method: "POST", body: JSON.stringify({ ...payload, ua: navigator.userAgent }) }).catch(() => {});
}
function reportError(type, err) {
  postDiag({ type, message: String((err && err.stack) || err).slice(0, 500) });
}
function reportDiag(stage) {
  if (!viewer || diagSent.has(stage)) return;
  diagSent.add(stage);
  const renderer = viewer.renderer;
  const info = (renderer.info && renderer.info.render) || {};
  const sphere = new THREE.Sphere();
  new THREE.Box3().setFromObject(viewer.group).getBoundingSphere(sphere);
  const round = (n) => Math.round(n * 100) / 100;
  postDiag({
    type: "viewer-diag",
    stage,
    backend: renderer.backend ? (renderer.backend.isWebGPUBackend ? "webgpu" : "webgl2-backend") : "classic-webgl",
    calls: info.calls ?? info.drawCalls ?? null,
    triangles: info.triangles ?? null,
    children: viewer.group.children.length,
    canvas: `${renderer.domElement.width}x${renderer.domElement.height}`,
    dpr: window.devicePixelRatio,
    radius: round(sphere.radius),
    center: sphere.center.toArray().map(round),
    camera: viewer.camera.position.toArray().map(round),
    target: viewer.controls.target.toArray().map(round),
    near: viewer.camera.near,
    far: viewer.camera.far,
  });
}



let viewer = null;
let viewerInit = null;

let consoleForwarded = false;
function forwardGpuConsole() {
  if (consoleForwarded) return;
  consoleForwarded = true;
  let sent = 0;
  for (const level of ["error", "warn"]) {
    const orig = console[level].bind(console);
    console[level] = (...args) => {
      orig(...args);
      try {
        const text = args.map((a) => (typeof a === "string" ? a : (a && (a.message || a.reason)) || String(a))).join(" ");
        if (sent < 6 && /webgpu|gpu|validation|pipeline|shader|adapter|device/i.test(text)) {
          sent += 1;
          postDiag({ type: "console", level, message: text.slice(0, 400) });
        }
      } catch {}
    };
  }
}

async function ensureViewer() {
  if (viewer) return viewer;
  if (!viewerInit) {
    viewerInit = (async () => {
      const configs = [
        { antialias: VIEW_DPR <= 1, alpha: true },
        { antialias: false, alpha: true },
        { antialias: false, alpha: false },
      ];
      const failures = [];
      for (const cfg of configs) {
        try {
          viewer = await createViewer(cfg);
          return viewer;
        } catch (err) {
          failures.push(`${JSON.stringify(cfg)}: ${err && err.message ? err.message : err}`);
          console.warn("WebGL config failed", cfg, err);
        }
      }
      viewerInit = null;
      throw new Error(`WebGL unavailable (${failures.join(" | ")})`);
    })();
  }
  if (wantWebGpu) forwardGpuConsole();
  return viewerInit;
}

async function makeRenderer(canvas, cfg) {
  const powerPreference = isMobile ? "default" : "high-performance";
  if (wantWebGpu) {
    let renderer = null;
    try {
      renderer = new THREE.WebGPURenderer({
        canvas,
        antialias: cfg.antialias ?? false,
        alpha: false,
        powerPreference,
      });
      await renderer.init();
      return { renderer, canvas };
    } catch (err) {
      try {
        renderer?.dispose();
      } catch {}
      const stale = $("canvas");
      if (stale && stale.parentNode) {
        const fresh = stale.cloneNode(false);
        stale.parentNode.replaceChild(fresh, stale);
        canvas = fresh;
      }
      throw err;
    }
  }
  const renderer = new THREE.WebGLRenderer({
    canvas,
    antialias: cfg.antialias ?? false,
    alpha: cfg.alpha ?? true,
    preserveDrawingBuffer: false,
    stencil: false,
    powerPreference,
  });
  return { renderer, canvas };
}

async function createViewer(cfg = {}) {
  let canvas = $("canvas");
  const made = await makeRenderer(canvas, cfg);
  canvas = made.canvas;
  const renderer = made.renderer;
  renderer.setPixelRatio(VIEW_DPR);
  renderer.shadowMap.enabled = true;
  if (THREE.PCFShadowMap !== undefined) renderer.shadowMap.type = THREE.PCFShadowMap;
  renderer.shadowMap.autoUpdate = false;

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

  if (!renderer.backend) {
    try {
      const pmrem = new THREE.PMREMGenerator(renderer);
      scene.environment = pmrem.fromScene(new RoomEnvironment(), 0.04).texture;
    } catch (err) {
      console.warn("Environment map skipped", err);
    }
  } else {
    scene.add(new THREE.HemisphereLight(0xf4f4f4, 0x2a2a2a, 1.1));
  }

  const key = new THREE.DirectionalLight(0xffffff, 2.4);
  key.position.set(1.6, 2.4, 1.8);
  key.castShadow = true;
  key.shadow.mapSize.set(1024, 1024);
  key.shadow.camera.near = 0.1;
  key.shadow.camera.far = 12;
  key.shadow.camera.left = -1.4;
  key.shadow.camera.right = 1.4;
  key.shadow.camera.top = 1.4;
  key.shadow.camera.bottom = -1.4;
  key.shadow.bias = -0.0004;
  scene.add(key);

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

  let needsRender = true;
  const requestRender = () => {
    needsRender = true;
  };
  controls.addEventListener("change", requestRender);

  const resize = () => {
    const wrap = $("canvas-wrap");
    const { clientWidth: w, clientHeight: h } = wrap;
    if (!w || !h) return;
    renderer.setSize(w, h, false);
    camera.aspect = w / h;
    camera.updateProjectionMatrix();
    requestRender();
  };
  new ResizeObserver(resize).observe($("canvas-wrap"));
  resize();

  let frames = 0;
  const dprSteps = [...new Set([VIEW_DPR, 1.25, 1].filter((n) => n > 0 && n <= VIEW_DPR))].sort((a, b) => b - a);
  let dprIndex = 0;
  let frameSamples = [];
  let lastFrameAt = 0;
  let fpsReported = false;
  renderer.setAnimationLoop(() => {
    controls.update();
    if (!needsRender) return;
    needsRender = false;
    try {
      renderer.render(scene, camera);
      frames += 1;
      if (frames === 3) reportDiag("boot");

      const now = performance.now();
      const dt = lastFrameAt ? now - lastFrameAt : 0;
      lastFrameAt = now;
      if (dt > 0 && dt < 100) {
        frameSamples.push(dt);
        if (frameSamples.length >= 30) {
          const avg = frameSamples.reduce((a, b) => a + b, 0) / frameSamples.length;
          const fps = Math.round(1000 / avg);
          if (!fpsReported) {
            fpsReported = true;
            const info = renderer.info?.render || {};
            postDiag({ type: "viewer-fps", fps, calls: info.calls ?? info.drawCalls ?? null, triangles: info.triangles ?? null, dpr: dprSteps[dprIndex] });
          }
          if (avg > 20 && dprIndex < dprSteps.length - 1) {
            dprIndex += 1;
            renderer.setPixelRatio(dprSteps[dprIndex]);
            resize();
          }
          frameSamples = [];
        }
      } else {
        frameSamples = [];
      }
    } catch (err) {
      reportError("viewer-render", err);
      return;
    }
  });

  return { renderer, scene, camera, controls, group, grid, ring, resize, requestRender };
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
  viewer.requestRender();
}

const gltfLoader = new GLTFLoader();
let loadToken = 0;

async function simplifyScene(root, keepFull = true) {
  await Promise.race([
    Promise.all([MeshoptSimplifier.ready, MeshoptEncoder.ready]),
    new Promise((_, reject) => setTimeout(() => reject(new Error("simplifier init timeout")), 5000)),
  ]);
  root.traverse((o) => {
    if (!o.isMesh || !o.geometry) return;
    const geometry = o.geometry;
    if (geometry.groups && geometry.groups.length > 1) return;
    const pos = geometry.attributes.position;
    if (!pos) return;
    optimizeGeometry(geometry);
    const sourceIndex = geometry.index?.array;
    const triCount = (sourceIndex ? sourceIndex.length : pos.count) / 3;
    if (triCount <= PREVIEW_TRIANGLES * 1.15) return;
    const indices = sourceIndex ? new Uint32Array(sourceIndex) : Uint32Array.from({ length: pos.count }, (_, i) => i);
    const positions = pos.array instanceof Float32Array ? pos.array : new Float32Array(pos.array);
    const [simplified] = MeshoptSimplifier.simplify(indices, positions, 3, PREVIEW_TRIANGLES * 3, 0.01);
    if (simplified.length) {
      geometry.userData.indexFull = keepFull ? indices.slice() : null;
      geometry.userData.indexSimple = simplified;
      applyPreviewGeometry(geometry);
    }
  });
}

function optimizeGeometry(geometry) {
  if (!geometry.index) return;
  for (const name in geometry.attributes) {
    if (geometry.attributes[name].isInterleavedBufferAttribute) return;
  }
  try {
    const indices = geometry.index.array instanceof Uint32Array ? geometry.index.array : new Uint32Array(geometry.index.array);
    const [optimized, remap] = MeshoptEncoder.reorderMesh(indices, true, true);
    for (const name in geometry.attributes) {
      const attr = geometry.attributes[name];
      const arr = attr.array;
      const itemSize = attr.itemSize;
      const out = new arr.constructor(remap.length * itemSize);
      for (let i = 0; i < remap.length; i++) {
        const src = remap[i] * itemSize;
        for (let k = 0; k < itemSize; k++) out[i * itemSize + k] = arr[src + k];
      }
      geometry.setAttribute(name, new THREE.BufferAttribute(out, itemSize, attr.normalized));
    }
    geometry.setIndex(new THREE.BufferAttribute(optimized, 1));
  } catch (err) {
    console.warn("Geometry optimization skipped", err);
  }
}

function applyPreviewGeometry(geometry) {
  const mode = $("preview-geometry")?.value === "original" ? "original" : "simple";
  const { indexFull, indexSimple } = geometry.userData;
  if (!indexSimple) return;
  if (mode === "original") {
    geometry.setIndex(indexFull ? new THREE.BufferAttribute(indexFull.slice(), 1) : null);
  } else {
    geometry.setIndex(new THREE.BufferAttribute(indexSimple.slice(), 1));
  }
}

function setPreviewGeometry(mode, state) {
  if (!viewer) return;
  let hasFull = false;
  viewer.group.traverse((o) => {
    if (o.isMesh && o.geometry?.userData.indexFull) hasFull = true;
  });
  if (mode === "original" && !hasFull && state?.lastModelUrl) {
    loadModel(state.lastModelUrl, state).catch(() => {});
    return;
  }
  viewer.group.traverse((o) => {
    if (o.isMesh && o.geometry?.userData.indexSimple) applyPreviewGeometry(o.geometry);
  });
  viewer.requestRender();
}

function loadModel(url, state) {
  state.lastModelUrl = url;
  const previewUrl = url.replace(/\/files\/model\.glb$/, "/preview.glb");
  const wantOriginal = $("preview-geometry")?.value === "original";
  const primary = wantOriginal || previewUrl === url ? url : previewUrl;
  const run = (u) => loadModelInner(u, state, u === url);
  return run(primary).catch((err) => (primary === url ? Promise.reject(err) : run(url)));
}

function loadModelInner(url, state, keepFull) {
  if (!viewer) return Promise.reject(new Error("WebGL preview unavailable"));
  const token = ++loadToken;
  postDiag({ type: "viewer-load", stage: "start", url: url.replace(location.origin, "") });
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      if (token === loadToken) {
        $("loading").hidden = true;
        postDiag({ type: "viewer-load", stage: "timeout" });
        reject(new Error("Model load timed out"));
      }
    }, 30000);
    $("loading").hidden = false;
    $("loading-text").textContent = "Loading model…";
    gltfLoader.load(
      url,
      async (gltf) => {
        if (token !== loadToken) {
          clearTimeout(timer);
          resolve(gltf);
          return;
        }
        try {
          clearModel(state);
          postDiag({ type: "viewer-load", stage: "parsed" });
          $("loading-text").textContent = "Preparing view…";
          await new Promise((r) => setTimeout(r, 30));
          await simplifyScene(gltf.scene, keepFull).catch((err) => console.warn("Preview decimation skipped", err));
          postDiag({ type: "viewer-load", stage: "simplified" });
          gltf.scene.traverse((o) => {
            if (o.isMesh && o.geometry && !o.geometry.attributes.normal) o.geometry.computeVertexNormals();
          });
          state.model = gltf.scene;
          state.model.traverse((o) => {
            if (o.isMesh) {
              o.castShadow = true;
              o.receiveShadow = true;
              if (o.material) {
                if (viewer.renderer.backend) {
                  if ("roughness" in o.material) o.material.roughness = Math.max(o.material.roughness ?? 0.5, 0.9);
                  if ("metalness" in o.material) o.material.metalness = 0;
                  if ("envMapIntensity" in o.material) o.material.envMapIntensity = 0.4;
                  o.material.side = THREE.FrontSide;
                  o.material.needsUpdate = true;
                } else {
                  const source = Array.isArray(o.material) ? o.material[0] : o.material;
                  const lambert = new THREE.MeshLambertMaterial({
                    color: source.color ? source.color.clone() : 0xbfc3c8,
                    map: source.map || null,
                    side: THREE.FrontSide,
                  });
                  o.userData.originalMaterial = lambert;
                  o.material = lambert;
                }
              }
            }
          });
          let totalTris = 0;
          state.model.traverse((o) => {
            if (!o.isMesh || !o.geometry) return;
            const full = o.geometry.userData.indexFull;
            totalTris += (full ? full.length : o.geometry.index ? o.geometry.index.count : o.geometry.attributes.position?.count || 0) / 3;
          });
          viewer.renderer.shadowMap.enabled = totalTris <= 300000;
          const wrapper = new THREE.Group();
          wrapper.add(state.model);
          viewer.group.add(wrapper);
          wrapper.updateMatrixWorld(true);
          frameModel(wrapper);
          reportDiag("model");
          applyView(state.view, state);
          $("stage-empty").hidden = true;
          $("viewer-label").hidden = false;
          $("viewer-label").textContent = "mm-accurate preview · drag to orbit";
          $("loading").hidden = true;
          clearTimeout(timer);
          resolve(gltf);
        } catch (err) {
          $("loading").hidden = true;
          clearTimeout(timer);
          reject(err);
        }
      },
      (ev) => {
        if (token === loadToken && ev.total) $("loading-text").textContent = `Loading model ${Math.round((ev.loaded / ev.total) * 100)}%`;
      },
      (err) => {
        $("loading").hidden = true;
        clearTimeout(timer);
        reject(err);
      },
    );
  });
}

function reinitViewer() {
  const old = viewer;
  viewer = null;
  viewerInit = null;
  if (old) {
    try {
      old.renderer.setAnimationLoop(null);
      old.renderer.dispose();
      if (old.renderer.getContext().isContextLost()) old.renderer.forceContextLoss();
    } catch {}
  }
  const canvas = $("canvas");
  if (canvas && canvas.parentNode) {
    const fresh = canvas.cloneNode(false);
    canvas.parentNode.replaceChild(fresh, canvas);
  }
  return new Promise((r) => setTimeout(r, 300));
}

function clearModel(state) {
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
  viewer.requestRender();
}
const plainMaterial = new THREE.MeshLambertMaterial({ color: 0xbfc3c8, side: THREE.FrontSide });
function applyView(mode, state) {
  if (!viewer) return;
  if (state) state.view = mode;
  document.querySelectorAll(".seg").forEach((b) => b.classList.toggle("active", b.dataset.view === mode));
  viewer.requestRender();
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

function resetView() {
  if (viewer && viewer.group.children.length) frameModel(viewer.group.children[0]);
}

async function screenshot() {
  if (!viewer) return false;
  const { renderer, scene, camera } = viewer;
  if (renderer.backend) {
    const size = renderer.getSize(new THREE.Vector2());
    const w = Math.max(1, Math.floor(size.x));
    const h = Math.max(1, Math.floor(size.y));
    const target = new THREE.RenderTarget(w, h);
    renderer.setRenderTarget(target);
    renderer.render(scene, camera);
    const pixels = await renderer.readRenderTargetPixelsAsync(target, 0, 0, w, h);
    renderer.setRenderTarget(null);
    target.dispose();
    const canvas = document.createElement("canvas");
    canvas.width = w;
    canvas.height = h;
    const ctx = canvas.getContext("2d");
    const image = ctx.createImageData(w, h);
    for (let y = 0; y < h; y++) {
      const src = (h - 1 - y) * w * 4;
      image.data.set(pixels.subarray(src, src + w * 4), y * w * 4);
    }
    ctx.putImageData(image, 0, 0);
    const a = document.createElement("a");
    a.download = `modefy-${Date.now()}.png`;
    a.href = canvas.toDataURL("image/png");
    a.click();
    return true;
  }
  renderer.render(scene, camera);
  const a = document.createElement("a");
  a.download = `modefy-${Date.now()}.png`;
  a.href = renderer.domElement.toDataURL("image/png");
  a.click();
  return true;
}

export { ensureViewer, loadModel, clearModel, applyView, resetView, screenshot, reinitViewer, setPreviewGeometry };
