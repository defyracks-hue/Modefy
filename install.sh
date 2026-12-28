#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

INSTALL_DIR=${MODEFY_INSTALL_DIR:-/opt/modefy}
DATA_DIR=${MODEFY_DATA_DIR:-/var/lib/modefy}
ENV_FILE=${MODEFY_ENV_FILE:-/etc/modefy/modefy.env}
UNIT_DIR=${MODEFY_UNIT_DIR:-/etc/systemd/system}
PORT=${MODEFY_PORT:-7690}
GPU_PORT=${MODEFY_GPU_PORT:-7691}
SOURCE=${MODEFY_SOURCE:-$SCRIPT_DIR}
REPO_URL=${MODEFY_REPO_URL:-}
REF=${MODEFY_REF:-main}
PYTHON_BIN=${MODEFY_PYTHON_BIN:-}
MODAL_PYTHON_BIN=${MODEFY_MODAL_PYTHON_BIN:-}
MODAL_PYTHON_VERSION=
BUN_BIN=${MODEFY_BUN_BIN:-}
EDGE_BIND=${MODEFY_EDGE_BIND:-}
EDGE_HOSTS=${MODEFY_EDGE_HOSTS:-8gb.defyracks.com}
BUN_DEST=/usr/local/bin/bun-modefy

WITH_TRIPOSR=0
SKIP_WEIGHTS=0
WITH_KAGGLE=0
WITH_PYMESHLAB=0
WITH_WEIGHTS_SERVER=0
WITH_EDGE=0
TAILSCALE_SERVE=0
SKIP_PACKAGES=0
SKIP_PYTHON=0
SKIP_MODAL=0
SKIP_BUILD=0
SKIP_MODELS=0
NO_SERVICE=0
CHECK_ONLY=0
DRY_RUN=0
FORCE=0
ASSUME_YES=0

CHECK_FAILED=0

say()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
info() { printf '    %s\n' "$*"; }
warn() { printf '\033[1;33m!!\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

run() {
  if (( DRY_RUN )); then
    printf '    [dry-run] %s\n' "$*"
    return 0
  fi
  "$@"
}

write_file() {
  local path=$1 mode=$2 tmp
  if (( DRY_RUN )); then
    printf '    [dry-run] write %s (mode %s)\n' "$path" "$mode"
    cat >/dev/null
    return 0
  fi
  install -d -m 0755 "$(dirname "$path")"
  tmp=$(mktemp "${path}.tmp.XXXXXX")
  cat >"$tmp"
  chmod "$mode" "$tmp"
  mv -f "$tmp" "$path"
}

need_value() {
  [ "$2" -ge 2 ] || die "option $1 needs a value"
}

# Append key=value to an existing env file only when the key is absent. The
# file keeps its inode and mode, and an existing value is never rewritten.
ensure_env_key() {
  local key=$1 value=$2
  grep -q "^[[:space:]]*$key=" "$ENV_FILE" && return 0
  if (( DRY_RUN )); then
    info "[dry-run] append $key=$value to $ENV_FILE"
    return 0
  fi
  [ -n "$(tail -c 1 "$ENV_FILE")" ] && printf '\n' >>"$ENV_FILE"
  printf '%s=%s\n' "$key" "$value" >>"$ENV_FILE"
  info "added $key=$value to $ENV_FILE"
}

usage() {
  cat <<'EOF'
Usage: sudo ./install.sh [options]

Install Modefy from this checkout (or another source tree) into /opt/modefy and
run it with systemd.

Core options
  --dir PATH              install directory (default /opt/modefy)
  --data-dir PATH         job data directory (default /var/lib/modefy)
  --env-file PATH         runtime env file (default /etc/modefy/modefy.env)
  --unit-dir PATH         systemd unit directory (default /etc/systemd/system)
  --port N                app port (default 7690)
  --source PATH           source tree to copy (default: this script's directory)
  --repo URL              clone URL when --dir does not exist yet
  --ref REF               git ref for --repo (default main)
  --python PATH           Python 3.9-3.11 interpreter to use
  --bun PATH              Bun binary to use (installed if absent)
  --skip-python           keep the existing .venv and do not install Python deps
  --skip-modal            do not create .venv-modal or install the Modal SDK
  --skip-build            do not run bun install / bun run build
  --skip-packages         never install OS packages
  --skip-models           do not download u2netp.onnx or TripoSR weights
  --no-service            write files and units, but do not enable/start them

Optional engines and services
  --with-triposr          clone TripoSR and place weights/config.yaml
  --skip-weights          with --with-triposr, skip model.ckpt (~1.4 GB)
  --with-kaggle           create .venv-kaggle with the Kaggle CLI
  --with-pymeshlab        install pymeshlab for the face-cap step
  --with-weights-server   install/enable modefy-weights.service
  --with-edge             install/enable modefy-edge.service on port 80
  --edge-bind ADDR        bind address for the edge router (default: tailnet IPv4)
  --edge-hosts HOSTS      comma-separated Host header(s) for the edge router
                          (default 8gb.defyracks.com)
  --tailscale-serve       add https://<tailnet>/Modefy -> 127.0.0.1:PORT

Other
  --check                 report prerequisites and what would change, then exit
  --dry-run               print every action without changing anything
  --force                 allow a restart while a pipeline job is running, and
                          allow --repo to hard-reset an existing checkout
  --yes                   non-interactive
  -h, --help              show this help

Examples
  sudo ./install.sh --check
  sudo ./install.sh
  sudo ./install.sh --with-triposr --with-kaggle --skip-weights
  sudo ./install.sh --dir /tmp/modefy-test --no-service --skip-python --skip-models
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --dir) need_value "$1" $#; INSTALL_DIR=$2; shift 2 ;;
    --data-dir) need_value "$1" $#; DATA_DIR=$2; shift 2 ;;
    --env-file) need_value "$1" $#; ENV_FILE=$2; shift 2 ;;
    --unit-dir) need_value "$1" $#; UNIT_DIR=$2; shift 2 ;;
    --port) need_value "$1" $#; PORT=$2; shift 2 ;;
    --source) need_value "$1" $#; SOURCE=$2; shift 2 ;;
    --repo) need_value "$1" $#; REPO_URL=$2; shift 2 ;;
    --ref) need_value "$1" $#; REF=$2; shift 2 ;;
    --python) need_value "$1" $#; PYTHON_BIN=$2; shift 2 ;;
    --bun) need_value "$1" $#; BUN_BIN=$2; shift 2 ;;
    --with-triposr) WITH_TRIPOSR=1; shift ;;
    --skip-weights) SKIP_WEIGHTS=1; shift ;;
    --with-kaggle) WITH_KAGGLE=1; shift ;;
    --with-pymeshlab) WITH_PYMESHLAB=1; shift ;;
    --with-weights-server) WITH_WEIGHTS_SERVER=1; shift ;;
    --with-edge) WITH_EDGE=1; shift ;;
    --edge-bind) need_value "$1" $#; EDGE_BIND=$2; shift 2 ;;
    --edge-hosts) need_value "$1" $#; EDGE_HOSTS=$2; shift 2 ;;
    --tailscale-serve) TAILSCALE_SERVE=1; shift ;;
    --skip-packages) SKIP_PACKAGES=1; shift ;;
    --skip-python) SKIP_PYTHON=1; shift ;;
    --skip-modal) SKIP_MODAL=1; shift ;;
    --skip-build) SKIP_BUILD=1; shift ;;
    --skip-models) SKIP_MODELS=1; shift ;;
    --no-service) NO_SERVICE=1; shift ;;
    --check) CHECK_ONLY=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    --force) FORCE=1; shift ;;
    --yes) ASSUME_YES=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown option: $1 (try --help)" ;;
  esac
done

if [ "$(id -u)" -ne 0 ] && (( ! CHECK_ONLY )); then
  die "install.sh must run as root (use sudo). Use --check to inspect without root."
fi

case "$PORT" in ''|*[!0-9]*) die "--port must be a number" ;; esac
[ "$PORT" -ge 1 ] && [ "$PORT" -le 65535 ] || die "--port must be between 1 and 65535"
case "$GPU_PORT" in ''|*[!0-9]*) die "HI3D_GPU_DAEMON_PORT must be a number" ;; esac
[ "$GPU_PORT" -ge 1 ] && [ "$GPU_PORT" -le 65535 ] || die "HI3D_GPU_DAEMON_PORT must be between 1 and 65535"
for path in "$INSTALL_DIR" "$DATA_DIR" "$ENV_FILE" "$UNIT_DIR"; do
  case "$path" in /*) ;; *) die "paths must be absolute: $path" ;; esac
done

say "Modefy installer"
info "install dir: $INSTALL_DIR"
info "data dir:    $DATA_DIR"
info "env file:    $ENV_FILE"
info "units:       $UNIT_DIR"
info "port:        $PORT"

# ---------------------------------------------------------------------------
# Prerequisites
# ---------------------------------------------------------------------------

if [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1; then
  HAVE_SYSTEMD=1
else
  HAVE_SYSTEMD=0
  warn "systemd is not running; services cannot be installed here"
fi

PM=
if command -v dnf >/dev/null 2>&1; then PM=dnf
elif command -v apt-get >/dev/null 2>&1; then PM=apt-get
fi

check_tool() {
  if command -v "$1" >/dev/null 2>&1; then
    info "found: $1"
    return 0
  fi
  info "missing: $1"
  return 1
}

missing_tools=()
for tool in git curl tar gzip unzip; do
  check_tool "$tool" || missing_tools+=("$tool")
done

if command -v restorecon >/dev/null 2>&1; then
  info "found: restorecon"
else
  info "missing: restorecon (optional; needed for SELinux labels)"
fi

find_python() {
  if [ -n "$PYTHON_BIN" ]; then
    [ -x "$PYTHON_BIN" ] || die "--python is not executable: $PYTHON_BIN"
    local version
    version=$("$PYTHON_BIN" -c 'import sys; print("%d.%d" % sys.version_info[:2])')
    case "$version" in
      3.9|3.10|3.11) [ "$version" = "3.9" ] || warn "using Python $version; Modefy is tested on 3.9" ;;
      *) die "Python $version is not supported; use 3.9-3.11" ;;
    esac
    info "python: $PYTHON_BIN ($version)"
    return 0
  fi
  local candidate version
  for candidate in python3.9 python3; do
    command -v "$candidate" >/dev/null 2>&1 || continue
    version=$("$candidate" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || true)
    case "$version" in
      3.9|3.10|3.11)
        PYTHON_BIN=$(command -v "$candidate")
        [ "$version" = "3.9" ] || warn "found Python $version; Modefy is tested on 3.9"
        info "python: $PYTHON_BIN ($version)"
        return 0
        ;;
    esac
  done
  info "missing: Python 3.9-3.11"
  return 1
}

find_modal_python() {
  if [ -n "$MODAL_PYTHON_BIN" ]; then
    [ -x "$MODAL_PYTHON_BIN" ] || die "MODEFY_MODAL_PYTHON_BIN is not executable: $MODAL_PYTHON_BIN"
    MODAL_PYTHON_VERSION=$("$MODAL_PYTHON_BIN" -c 'import sys; print("%d.%d" % sys.version_info[:2])')
    case "$MODAL_PYTHON_VERSION" in
      3.11|3.12|3.13) ;;
      *) die "Modal needs Python 3.11-3.13; $MODAL_PYTHON_BIN is Python $MODAL_PYTHON_VERSION" ;;
    esac
    info "modal python: $MODAL_PYTHON_BIN (Python $MODAL_PYTHON_VERSION; 3.11 or newer)"
    return 0
  fi
  local candidate version
  for candidate in python3.13 python3.12 python3.11; do
    command -v "$candidate" >/dev/null 2>&1 || continue
    version=$("$candidate" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || true)
    case "$version" in
      3.11|3.12|3.13)
        MODAL_PYTHON_BIN=$(command -v "$candidate")
        MODAL_PYTHON_VERSION=$version
        info "modal python: $MODAL_PYTHON_BIN (Python $MODAL_PYTHON_VERSION; 3.11 or newer)"
        return 0
        ;;
    esac
  done
  info "missing: Python 3.11 or newer for the Modal SDK (tried python3.13, python3.12, python3.11)"
  return 1
}

find_bun() {
  if [ -n "$BUN_BIN" ]; then
    [ -x "$BUN_BIN" ] || die "--bun is not executable: $BUN_BIN"
    info "bun: $BUN_BIN"
    return 0
  fi
  local candidate
  for candidate in "$(command -v bun 2>/dev/null || true)" "$HOME/.bun/bin/bun" /root/.bun/bin/bun; do
    [ -n "$candidate" ] && [ -x "$candidate" ] || continue
    BUN_BIN=$candidate
    info "bun: $BUN_BIN ($("$BUN_BIN" --version 2>/dev/null || echo unknown))"
    return 0
  done
  info "missing: bun (will install)"
  return 1
}

find_python || true
if (( SKIP_MODAL )); then
  info "modal python: skipped (--skip-modal)"
else
  find_modal_python || true
fi
find_bun || true

if (( CHECK_ONLY )); then
  if [ "$PM" = "" ] && [ ${#missing_tools[@]} -gt 0 ]; then
    warn "no dnf/apt-get; install manually: ${missing_tools[*]}"
    CHECK_FAILED=1
  fi
  if [ "$HAVE_SYSTEMD" = 0 ]; then
    warn "systemd not available; use --no-service"
  fi
  if [ "$(uname -m)" != "x86_64" ]; then
    warn "non-x86_64 host: the pinned CPU torch wheel may not be available"
  fi
  avail_kb=$(df -Pk "$(dirname "$INSTALL_DIR")" 2>/dev/null | awk 'NR==2 {print $4}')
  if [ -n "${avail_kb:-}" ] && [ "$avail_kb" -lt 6000000 ]; then
    warn "less than 6 GB free under $(dirname "$INSTALL_DIR")"
  fi
  if [ -f "$ENV_FILE" ]; then
    info "env file exists; it will be preserved"
  fi
  [ -d "$INSTALL_DIR" ] && info "install dir exists; runtime dirs and weights will be preserved"
  if (( SKIP_MODAL )); then
    info "modal:    skipped (--skip-modal)"
  elif [ -n "$MODAL_PYTHON_BIN" ]; then
    info "modal:    $INSTALL_DIR/.venv-modal using $MODAL_PYTHON_BIN (Python $MODAL_PYTHON_VERSION)"
    if [ -x "$INSTALL_DIR/.venv-modal/bin/python" ]; then
      info "modal venv exists; it will be checked/reinstalled from pipeline/requirements-modal.txt"
    else
      info "modal venv missing; it will be created"
    fi
  else
    warn "missing Python 3.11-3.13 for the Modal SDK; install python3.11 (or newer) or pass --skip-modal"
    CHECK_FAILED=1
  fi
  if (( CHECK_FAILED )); then
    exit 1
  fi
  say "check complete"
  exit 0
fi

if (( ! ASSUME_YES )) && [ -t 0 ]; then
  printf 'Install Modefy to %s? [y/N] ' "$INSTALL_DIR"
  read -r answer
  case "$answer" in y|Y|yes|YES) ;; *) die "aborted" ;; esac
fi

install_packages() {
  local packages=("$@")
  [ ${#packages[@]} -gt 0 ] || return 0
  if (( SKIP_PACKAGES )); then
    warn "skipping OS packages: ${packages[*]}"
    return 0
  fi
  case "$PM" in
    dnf)
      say "Installing OS packages (dnf)"
      run dnf install -y "${packages[@]}"
      ;;
    apt-get)
      say "Installing OS packages (apt-get)"
      run apt-get update
      run env DEBIAN_FRONTEND=noninteractive apt-get install -y "${packages[@]}"
      ;;
    *)
      die "no supported package manager; install manually: ${packages[*]}"
      ;;
  esac
}

if [ ${#missing_tools[@]} -gt 0 ]; then
  install_packages "${missing_tools[@]}"
fi

if [ -z "$PYTHON_BIN" ]; then
  if ! command -v python3.9 >/dev/null 2>&1; then
    if [ "$PM" = "dnf" ]; then
      install_packages python3.9 python3.9-devel gcc gcc-c++ make
    elif [ "$PM" = "apt-get" ]; then
      install_packages python3.9 python3.9-venv python3.9-dev build-essential
    fi
  fi
  if ! find_python; then
    if (( DRY_RUN )); then
      PYTHON_BIN=python3.9
    else
      die "Python 3.9-3.11 is required; install it and re-run"
    fi
  fi
fi

# PyMCubes builds a C extension; make sure a compiler is present when we can.
if [ "$(uname -m)" = "x86_64" ] && { ! command -v cc >/dev/null 2>&1 || ! command -v c++ >/dev/null 2>&1; }; then
  if [ "$PM" = "dnf" ]; then install_packages gcc gcc-c++ make
  elif [ "$PM" = "apt-get" ]; then install_packages build-essential
  fi
fi

if [ -z "$BUN_BIN" ] && ! find_bun; then
  say "Installing Bun"
  if (( DRY_RUN )); then
    info "[dry-run] curl -fsSL https://bun.sh/install | bash"
    BUN_BIN=$HOME/.bun/bin/bun
  else
    command -v curl >/dev/null 2>&1 || die "curl is required to install Bun"
    curl -fsSL https://bun.sh/install | bash
    BUN_BIN=$HOME/.bun/bin/bun
    [ -x "$BUN_BIN" ] || die "Bun installer did not create $BUN_BIN"
  fi
fi

# ---------------------------------------------------------------------------
# Source tree
# ---------------------------------------------------------------------------

if [ -n "$REPO_URL" ]; then
  if [ -d "$INSTALL_DIR/.git" ]; then
    if (( FORCE )); then
      say "Updating $INSTALL_DIR from $REPO_URL ($REF)"
      run git -C "$INSTALL_DIR" fetch --depth=1 origin "$REF"
      run git -C "$INSTALL_DIR" reset --hard FETCH_HEAD
    else
      warn "$INSTALL_DIR is already a checkout; using it (pass --force to update)"
    fi
  else
    say "Cloning $REPO_URL ($REF) into $INSTALL_DIR"
    run install -d -m 0755 "$(dirname "$INSTALL_DIR")"
    run git clone --depth=1 --branch "$REF" "$REPO_URL" "$INSTALL_DIR"
  fi
  SOURCE=$INSTALL_DIR
fi

[ -f "$SOURCE/server.ts" ] || die "source tree not found: $SOURCE/server.ts"
[ -d "$SOURCE/public" ] || die "source tree is missing public/: $SOURCE"

if [ "$SOURCE" = "$INSTALL_DIR" ]; then
  info "source is the install directory; skipping copy"
else
  case "$INSTALL_DIR" in
    /root/*) warn "the app should not live under /root for system services (SELinux admin_home_t)" ;;
  esac
  say "Copying $SOURCE -> $INSTALL_DIR"
  run install -d -m 0755 "$INSTALL_DIR"
  if (( DRY_RUN )); then
    info "[dry-run] tar copy excluding .git, node_modules, .venv*, weights*, TripoSR, data"
  else
    tar -C "$SOURCE" \
      --exclude=.git \
      --exclude=node_modules \
      --exclude=.venv \
      --exclude=.venv-modal \
      --exclude=.venv-kaggle \
      --exclude=weights \
      --exclude=weights-hunyuan \
      --exclude=TripoSR \
      --exclude=data \
      -cf - . | tar -C "$INSTALL_DIR" -xf -
  fi
fi

# ---------------------------------------------------------------------------
# Bun dependencies and bundle
# ---------------------------------------------------------------------------

if (( ! SKIP_BUILD )); then
  say "Installing Bun dependencies"
  if [ -f "$INSTALL_DIR/bun.lock" ]; then
    run "$BUN_BIN" install --frozen-lockfile
  else
    run "$BUN_BIN" install
  fi
  say "Building the browser bundle"
  run "$BUN_BIN" run build
fi

if ! cmp -s "$BUN_BIN" "$BUN_DEST" 2>/dev/null; then
  say "Installing $BUN_DEST"
  run install -m 0755 "$BUN_BIN" "$BUN_DEST"
fi

# ---------------------------------------------------------------------------
# Python environment
# ---------------------------------------------------------------------------

VENV=$INSTALL_DIR/.venv
KVENV=$INSTALL_DIR/.venv-kaggle
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
CONSTRAINTS=$WORK/constraints.txt
printf 'numpy==1.26.4\nonnxruntime==1.19.2\n' >"$CONSTRAINTS"

if (( ! SKIP_PYTHON )); then
  if [ ! -x "$VENV/bin/python" ]; then
    say "Creating Python venv ($PYTHON_BIN)"
    run "$PYTHON_BIN" -m venv "$VENV"
  fi
  VPY=$VENV/bin/python
  say "Installing the CPU PyTorch stack"
  if [ "$(uname -m)" = "x86_64" ]; then
    run "$VPY" -m pip install --upgrade pip setuptools wheel
    run "$VPY" -m pip install --index-url https://download.pytorch.org/whl/cpu \
      "torch==2.1.2" "torchvision==0.16.2"
  else
    warn "non-x86_64 host: installing torch from PyPI without the CPU index"
    run "$VPY" -m pip install --upgrade pip setuptools wheel
    run "$VPY" -m pip install "torch==2.1.2" "torchvision==0.16.2"
  fi

  say "Installing Modefy Python dependencies"
  py_packages=(
    "numpy==1.26.4"
    "Pillow==11.3.0"
    "pillow-heif==1.1.1"
    "trimesh==4.12.0"
    "rembg==2.0.61"
    "onnxruntime==1.19.2"
    "PyMCubes==0.1.6"
    "manifold3d==3.5.5"
    "pygltflib==1.16.5"
    "fast_simplification==0.1.9"
    "omegaconf==2.3.0"
    "einops==0.8.0"
    "huggingface_hub==0.36.2"
    "imageio==2.37.2"
    "scikit-image==0.24.0"
    "scipy==1.13.1"
  )
  if (( WITH_PYMESHLAB )); then
    py_packages+=("pymeshlab==2023.12.post3")
  fi
  run "$VPY" -m pip install -c "$CONSTRAINTS" "${py_packages[@]}"

  if (( ! DRY_RUN )); then
    "$VPY" - "$INSTALL_DIR" <<'PY'
import sys
sys.path.insert(0, sys.argv[1] + "/pipeline/shim")
import numpy, torch, torchvision, trimesh, rembg, pygltflib, manifold3d, mcubes, omegaconf, einops, imageio, fast_simplification
print("python deps ok: torch %s, numpy %s" % (torch.__version__, numpy.__version__))
PY
  fi
fi

VPY=$VENV/bin/python

# ---------------------------------------------------------------------------
# Modal client environment (separate Python >=3.11 venv)
# ---------------------------------------------------------------------------

MVENV=$INSTALL_DIR/.venv-modal
if (( SKIP_MODAL )); then
  say "Skipping the Modal runtime (--skip-modal)"
  info "modal: skipped"
else
  if [ -z "$MODAL_PYTHON_BIN" ]; then
    if (( DRY_RUN )); then
      MODAL_PYTHON_BIN=python3.11
      warn "Python 3.11 or newer was not found; dry-run assumes python3.11"
    else
      die "Python 3.11 or newer is required for the Modal SDK (tried python3.13, python3.12, python3.11). Install one or re-run with --skip-modal."
    fi
  fi
  say "Creating Modal venv (Python 3.11 or newer) at $MVENV"
  if [ ! -x "$MVENV/bin/python" ]; then
    run "$MODAL_PYTHON_BIN" -m venv "$MVENV"
  fi
  MODAL_REQ=$INSTALL_DIR/pipeline/requirements-modal.txt
  if (( DRY_RUN )) && [ ! -f "$MODAL_REQ" ]; then
    MODAL_REQ=$SOURCE/pipeline/requirements-modal.txt
  fi
  [ -f "$MODAL_REQ" ] || die "missing $MODAL_REQ"
  run "$MVENV/bin/python" -m pip install --upgrade pip
  run "$MVENV/bin/python" -m pip install -r "$MODAL_REQ"
  if (( ! DRY_RUN )); then
    "$MVENV/bin/python" - <<'PY'
import modal
assert modal.__version__ == "1.7.1", "modal %s != 1.7.1" % modal.__version__
print("modal deps ok: modal %s" % modal.__version__)
PY
  fi
fi

# ---------------------------------------------------------------------------
# Optional: TripoSR local engine
# ---------------------------------------------------------------------------

if (( WITH_TRIPOSR )); then
  if [ ! -d "$INSTALL_DIR/TripoSR/.git" ]; then
    say "Cloning TripoSR"
    run git clone --depth=1 https://github.com/VAST-AI-Research/TripoSR.git "$INSTALL_DIR/TripoSR"
  fi
  run install -d -m 0755 "$INSTALL_DIR/weights"
  if [ -f "$INSTALL_DIR/TripoSR/config.yaml" ]; then
    run cp -f "$INSTALL_DIR/TripoSR/config.yaml" "$INSTALL_DIR/weights/config.yaml"
  else
    warn "TripoSR/config.yaml not found; the local engine needs weights/config.yaml"
  fi
  if (( ! SKIP_WEIGHTS && ! SKIP_MODELS )); then
    if [ ! -s "$INSTALL_DIR/weights/model.ckpt" ]; then
      say "Downloading TripoSR model.ckpt (~1.4 GB)"
      run curl -fL --retry 3 --progress-bar \
        -o "$INSTALL_DIR/weights/model.ckpt.part" \
        https://huggingface.co/stabilityai/TripoSR/resolve/main/model.ckpt
      run mv -f "$INSTALL_DIR/weights/model.ckpt.part" "$INSTALL_DIR/weights/model.ckpt"
    fi
  else
    warn "--skip-weights: the TripoSR engine will fail until weights/model.ckpt exists"
  fi
  if (( ! DRY_RUN )) && [ -x "$VPY" ]; then
    "$VPY" - "$INSTALL_DIR" <<'PY'
import sys
root = sys.argv[1]
sys.path.insert(0, root + "/TripoSR")
sys.path.insert(0, root + "/pipeline/shim")
import tsr.system  # noqa: F401
print("TripoSR import ok")
PY
  fi
fi

# ---------------------------------------------------------------------------
# Optional: Kaggle CLI
# ---------------------------------------------------------------------------

if (( WITH_KAGGLE )); then
  if [ ! -x "$KVENV/bin/python" ]; then
    say "Creating Kaggle venv"
    run "$PYTHON_BIN" -m venv "$KVENV"
  fi
  run "$KVENV/bin/python" -m pip install --upgrade pip
  run "$KVENV/bin/python" -m pip install kaggle
fi

# ---------------------------------------------------------------------------
# Data directories and model files
# ---------------------------------------------------------------------------

say "Creating data directories"
run install -d -m 0755 "$DATA_DIR" "$DATA_DIR/jobs" "$DATA_DIR/.u2net" "$DATA_DIR/.kaggle" "$DATA_DIR/.cache"

if (( ! SKIP_MODELS )); then
  if [ ! -s "$DATA_DIR/.u2net/u2netp.onnx" ]; then
    say "Downloading rembg u2netp.onnx"
    run curl -fL --retry 3 -o "$DATA_DIR/.u2net/u2netp.onnx.part" \
      https://github.com/danielgatis/rembg/releases/download/v0.0.0/u2netp.onnx
    run mv -f "$DATA_DIR/.u2net/u2netp.onnx.part" "$DATA_DIR/.u2net/u2netp.onnx"
  fi
  if (( ! DRY_RUN )) && [ -s "$DATA_DIR/.u2net/u2netp.onnx" ] && command -v md5sum >/dev/null 2>&1; then
    printf '8e83ca70e441ab06c318d82300c84806  %s\n' "$DATA_DIR/.u2net/u2netp.onnx" | md5sum -c - >/dev/null \
      || warn "u2netp.onnx checksum does not match; delete it and re-run"
  fi
fi

# ---------------------------------------------------------------------------
# Environment file
# ---------------------------------------------------------------------------

if [ -f "$ENV_FILE" ]; then
  info "keeping existing $ENV_FILE"
  env_port=$(sed -n 's/^PORT=//p' "$ENV_FILE" | tail -n 1 | tr -d '"' | tr -d "'")
  if [ -n "$env_port" ]; then
    PORT=$env_port
    info "effective port from env file: $PORT"
  fi
  env_gpu_port=$(sed -n 's/^HI3D_GPU_DAEMON_PORT=//p' "$ENV_FILE" | tail -n 1 | tr -d '"' | tr -d "'")
  if [ -n "$env_gpu_port" ]; then
    GPU_PORT=$env_gpu_port
    case "$GPU_PORT" in ''|*[!0-9]*) die "HI3D_GPU_DAEMON_PORT in $ENV_FILE must be a number" ;; esac
    [ "$GPU_PORT" -ge 1 ] && [ "$GPU_PORT" -le 65535 ] || die "HI3D_GPU_DAEMON_PORT in $ENV_FILE must be between 1 and 65535"
    info "effective GPU daemon port from env file: $GPU_PORT"
  fi
  # A pre-existing env file must not let modefy.service jobs auto-spawn a second
  # unmanaged daemon; add the missing keys without touching existing values.
  ensure_env_key HI3D_GPU_DAEMON_AUTOSTART 0
  ensure_env_key HI3D_GPU_DAEMON_PORT "$GPU_PORT"
else
  say "Writing $ENV_FILE"
  {
    cat <<EOF
# Modefy runtime configuration (mode 0600).
# Edit this file, then: systemctl restart modefy
PORT=$PORT
MODEFY_DATA=$DATA_DIR
MODEFY_PYTHON=$INSTALL_DIR/.venv/bin/python
MODAL_PY=$INSTALL_DIR/.venv-modal/bin/python
KAGGLE_BIN=$INSTALL_DIR/.venv-kaggle/bin/kaggle
U2NET_HOME=$DATA_DIR/.u2net
HF_HOME=$DATA_DIR/.cache/huggingface
# HY3D_WEIGHTS_DIR=$INSTALL_DIR/weights-hunyuan

# FLUX image generation (optional)
# BFL_API_KEY=
# BFL_FLUX_MODEL=flux-3.1-image
# CLOUDFLARE_ACCOUNT_ID=
# CLOUDFLARE_API_TOKEN=
# CF_FLUX_MODEL=@cf/black-forest-labs/flux-2-klein-9b
# FLUX_PROVIDER=auto

# Hunyuan3D 2.1 on Kaggle (optional)
# KAGGLE_USERNAME=
# KAGGLE_API_TOKEN=
# KAGGLE_ACCELERATOR=NvidiaTeslaT4
# KAGGLE_WEIGHTS_DATASET=owner/dataset

# Hi3D workspace API (optional)
# HI3D_API_URL=
# HI3D_API_TOKEN=

# Hi3D GPU backend: static, vast or modal (unset keeps static when HI3D_API_URL is set, else vast)
# HI3D_GPU_BACKEND=modal
# MODAL_TOKEN_ID=
# MODAL_TOKEN_SECRET=
# Modal app/image/volume names used by the H200 backend
MODAL_APP_NAME=modefy-hi3d
MODAL_IMAGE_NAME=modefy-hi3d-runtime
MODAL_VOLUME_NAME=modefy-hi3d-data
MODAL_MAX_CONCURRENT_JOBS=1

# Vast.ai GPU pool daemon (modefy-gpu.service, loopback only)
# VAST_API_KEY=
HI3D_GPU_DAEMON_PORT=$GPU_PORT
HI3D_GPU_DAEMON_AUTOSTART=0

# ComfyUI portrait post (optional)
# COMFY_URL=http://127.0.0.1:8188
# MODEFY_VAST_COMFY_URL=
EOF
    for key in CLOUDFLARE_ACCOUNT_ID CLOUDFLARE_API_TOKEN BFL_API_KEY KAGGLE_USERNAME KAGGLE_API_TOKEN HI3D_API_URL HI3D_API_TOKEN; do
      value=${!key:-}
      if [ -n "$value" ]; then printf '%s=%s\n' "$key" "$value"; fi
    done
  } | write_file "$ENV_FILE" 0600
fi

# ---------------------------------------------------------------------------
# systemd units
# ---------------------------------------------------------------------------

if (( ! HAVE_SYSTEMD )) && (( ! NO_SERVICE )); then
  warn "systemd unavailable; writing units but not starting them"
  NO_SERVICE=1
fi

write_modefy_unit() {
  write_file "$UNIT_DIR/modefy.service" 0644 <<EOF
[Unit]
Description=Modefy image-to-3D print studio
Documentation=file://$INSTALL_DIR/README.md
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory=$INSTALL_DIR
Environment=HOME=/root
Environment=PYTHONUNBUFFERED=1
Environment=OMP_NUM_THREADS=4
Environment=PORT=$PORT
Environment=MODEFY_DATA=$DATA_DIR
Environment=MODEFY_PYTHON=$INSTALL_DIR/.venv/bin/python
Environment=MODAL_PY=$INSTALL_DIR/.venv-modal/bin/python
Environment=KAGGLE_BIN=$INSTALL_DIR/.venv-kaggle/bin/kaggle
Environment=U2NET_HOME=$DATA_DIR/.u2net
Environment=HF_HOME=$DATA_DIR/.cache/huggingface
Environment=HY3D_WEIGHTS_DIR=$INSTALL_DIR/weights-hunyuan
EnvironmentFile=-$ENV_FILE
ExecStart=$BUN_DEST run $INSTALL_DIR/server.ts
Restart=on-failure
RestartSec=2
KillMode=mixed
TimeoutStopSec=20
LimitNOFILE=65535

[Install]
WantedBy=multi-user.target
EOF
}

write_edge_unit() {
  local pre=""
  if command -v tailscale >/dev/null 2>&1; then
    pre="ExecStartPre=-$(command -v tailscale) serve --http=80 off"
  fi
  write_file "$UNIT_DIR/modefy-edge.service" 0644 <<EOF
[Unit]
Description=Modefy custom-host edge router
After=network-online.target modefy.service
Wants=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory=$INSTALL_DIR
Environment=MODEFY_TARGET=http://127.0.0.1:$PORT
Environment=MODEFY_BIND=$EDGE_BIND
Environment=MODEFY_HOSTS=$EDGE_HOSTS
$pre
ExecStart=$BUN_DEST run $INSTALL_DIR/edge.ts
Restart=on-failure
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF
}

write_gpu_unit() {
  # deploy/modefy-gpu.service is written for /opt/modefy; substitute the paths
  # so --dir/--env-file keep working for test installs.
  sed -e "s|/opt/modefy|$INSTALL_DIR|g" \
    -e "s|/etc/modefy/modefy.env|$ENV_FILE|g" \
    "$SOURCE/deploy/modefy-gpu.service" | write_file "$UNIT_DIR/modefy-gpu.service" 0644
}

write_weights_unit() {
  write_file "$UNIT_DIR/modefy-weights.service" 0644 <<EOF
[Unit]
Description=Modefy Hunyuan weight file server
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory=$INSTALL_DIR
Environment=PYTHONUNBUFFERED=1
Environment=HY3D_WEIGHTS_DIR=${HY3D_WEIGHTS_DIR:-$INSTALL_DIR/weights-hunyuan}
Environment=HY3D_WEIGHTS_TOKEN_FILE=${HY3D_TOKEN_FILE:-/etc/modefy/hy3d-weights.token}
Environment=HY3D_WEIGHTS_HOST=127.0.0.1
Environment=HY3D_WEIGHTS_PORT=8111
ExecStart=$INSTALL_DIR/.venv/bin/python $INSTALL_DIR/pipeline/weights_server.py
Restart=on-failure
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF
}

say "Writing Modefy units"
write_modefy_unit
write_gpu_unit

if (( WITH_EDGE )); then
  if [ -z "$EDGE_BIND" ] && command -v tailscale >/dev/null 2>&1; then
    EDGE_BIND=$(tailscale ip -4 2>/dev/null | head -n 1 || true)
  fi
  [ -n "$EDGE_BIND" ] || die "--with-edge needs --edge-bind or a Tailscale IPv4 address"
  info "edge bind: $EDGE_BIND:80, hosts: $EDGE_HOSTS"
  warn "modefy-edge binds $EDGE_BIND:80 and turns off Tailscale Serve on port 80"
  write_edge_unit
fi

if (( WITH_WEIGHTS_SERVER )); then
  HY3D_TOKEN_FILE=${HY3D_TOKEN_FILE:-/etc/modefy/hy3d-weights.token}
  if [ ! -s "$HY3D_TOKEN_FILE" ]; then
    say "Generating $HY3D_TOKEN_FILE"
    if (( DRY_RUN )); then
      info "[dry-run] write $HY3D_TOKEN_FILE (mode 0600)"
    else
      install -d -m 0755 "$(dirname "$HY3D_TOKEN_FILE")"
      umask 077
      head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' >"$HY3D_TOKEN_FILE"
      chmod 0600 "$HY3D_TOKEN_FILE"
    fi
  fi
  if [ ! -d "${HY3D_WEIGHTS_DIR:-$INSTALL_DIR/weights-hunyuan}" ]; then
    warn "weights directory ${HY3D_WEIGHTS_DIR:-$INSTALL_DIR/weights-hunyuan} is missing; the service will exit until it exists"
  fi
  write_weights_unit
fi

# ---------------------------------------------------------------------------
# SELinux, daemon-reload, start
# ---------------------------------------------------------------------------

if command -v restorecon >/dev/null 2>&1; then
  say "Restoring SELinux labels"
  run restorecon -R "$INSTALL_DIR" "$DATA_DIR" "$BUN_DEST" 2>/dev/null || true
fi

if (( ! NO_SERVICE )); then
  say "Reloading systemd"
  run systemctl daemon-reload

  if systemctl is-active --quiet modefy.service 2>/dev/null; then
    health=$(curl -fsS --max-time 3 "http://127.0.0.1:$PORT/Modefy/healthz" 2>/dev/null || true)
    if printf '%s' "$health" | grep -q '"active":"'; then
      if (( ! FORCE )); then
        die "Modefy has a running job ($health). Wait for it to finish, or pass --force."
      fi
      warn "restarting while a pipeline job is active"
    fi
  fi

  say "Enabling and starting modefy-gpu.service"
  run systemctl enable modefy-gpu.service
  run systemctl restart modefy-gpu.service

  say "Enabling and starting modefy.service"
  run systemctl enable modefy.service
  run systemctl restart modefy.service

  if (( WITH_EDGE )); then
    run systemctl enable --now modefy-edge.service
  fi
  if (( WITH_WEIGHTS_SERVER )); then
    run systemctl enable --now modefy-weights.service
  fi

  if (( ! DRY_RUN )); then
    say "Waiting for Modefy health"
    healthy=0
    for _ in $(seq 1 30); do
      if curl -fsS --max-time 2 "http://127.0.0.1:$PORT/Modefy/healthz" >/dev/null 2>&1; then
        healthy=1
        break
      fi
      sleep 1
    done
    if (( healthy )); then
      info "healthz: $(curl -fsS "http://127.0.0.1:$PORT/Modefy/healthz" 2>/dev/null || true)"
    else
      warn "Modefy did not become healthy; inspect: journalctl -u modefy -n 100 --no-pager"
    fi

    gpu_healthy=0
    for _ in $(seq 1 10); do
      if curl -fsS --max-time 2 "http://127.0.0.1:$GPU_PORT/health" >/dev/null 2>&1; then
        gpu_healthy=1
        break
      fi
      sleep 1
    done
    if (( gpu_healthy )); then
      info "gpu-daemon: $(curl -fsS "http://127.0.0.1:$GPU_PORT/health" 2>/dev/null || true)"
    else
      warn "modefy-gpu did not become healthy; inspect: journalctl -u modefy-gpu -n 100 --no-pager"
    fi
  fi
else
  info "skipping service enable/start (--no-service)"
fi

if (( TAILSCALE_SERVE )); then
  if command -v tailscale >/dev/null 2>&1; then
    say "Adding Tailscale Serve route /Modefy"
    run tailscale serve --bg --https=443 --set-path /Modefy "http://127.0.0.1:$PORT" --yes
  else
    warn "--tailscale-serve requested but tailscale is not installed"
  fi
fi

# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------

say "Modefy install complete"
info "app:      $INSTALL_DIR"
info "data:     $DATA_DIR"
info "env:      $ENV_FILE"
if (( SKIP_MODAL )); then
  info "modal:    skipped (--skip-modal)"
else
  info "modal:    $MVENV (Python $MODAL_PYTHON_VERSION or newer, modal 1.7.1)"
fi
info "health:   http://127.0.0.1:$PORT/Modefy/healthz"
info "logs:     journalctl -u modefy -f"
if (( ! NO_SERVICE )); then
  info "status:   systemctl status modefy modefy-gpu --no-pager"
  info "gpu:      http://127.0.0.1:$GPU_PORT/health (modefy-gpu.service, loopback only)"
fi
if (( ! WITH_TRIPOSR )); then
  warn "TripoSR is not installed; run with --with-triposr to enable the local CPU engine"
fi
if (( WITH_TRIPOSR )) && (( SKIP_WEIGHTS )); then
  warn "TripoSR weights were skipped; place model.ckpt and config.yaml in $INSTALL_DIR/weights"
fi
if (( WITH_EDGE )); then
  info "edge:     http://$EDGE_HOSTS/Modefy/ (bind $EDGE_BIND:80)"
fi
if (( ! TAILSCALE_SERVE )); then
  info "Tailscale Serve route (optional): tailscale serve --bg --https=443 --set-path /Modefy http://127.0.0.1:$PORT"
fi
