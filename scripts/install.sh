#!/usr/bin/env bash
set -euo pipefail

REPO_URL="${HOPLYRA_REPO:-https://github.com/Linchevatel/Hoplyra.git}"
BRANCH="${HOPLYRA_BRANCH:-main}"
if [[ "$(id -u)" -eq 0 ]]; then
  DEFAULT_DIR="/root/Hoplyra"
else
  DEFAULT_DIR="${HOME}/Hoplyra"
fi
INSTALL_DIR="${HOPLYRA_DIR:-$DEFAULT_DIR}"

log() {
  printf '\n==> %s\n' "$*"
}

err() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}

run_root() {
  if [[ "$(id -u)" -eq 0 ]]; then
    "$@"
  elif command -v sudo >/dev/null 2>&1; then
    sudo "$@"
  else
    err "Root privileges or sudo are required to install system packages."
  fi
}

install_deps() {
  local need_venv=0
  if ! command -v python3 >/dev/null 2>&1 || \
     ! python3 -m venv --help >/dev/null 2>&1 || \
     ! python3 -c "import ensurepip" >/dev/null 2>&1; then
    need_venv=1
  fi

  local need_runtime=0
  if [[ "${HOPLYRA_SKIP_RUNTIME:-0}" != "1" ]] && \
     ! command -v podman >/dev/null 2>&1 && \
     ! command -v docker >/dev/null 2>&1; then
    need_runtime=1
  fi

  local missing=0
  for cmd in git make curl openssl python3; do
    if ! command -v "$cmd" >/dev/null 2>&1; then
      missing=1
    fi
  done

  if [[ "$missing" -eq 0 && "$need_venv" -eq 0 && "$need_runtime" -eq 0 ]]; then
    log "All required system dependencies are already installed."
    return 0
  fi

  if [[ -r /etc/os-release ]]; then
    # shellcheck disable=SC1091
    . /etc/os-release
    case "${ID:-}" in
      debian|ubuntu) ;;
      *)
        case " ${ID_LIKE:-} " in
          *" debian "*|*" ubuntu "*) ;;
          *) err "Unsupported OS (${ID:-unknown}). Hoplyra supports only Debian and Ubuntu." ;;
        esac
        ;;
    esac
  fi

  if ! command -v apt-get >/dev/null 2>&1; then
    err "apt-get not found. Hoplyra supports only Debian and Ubuntu."
  fi

  local pkgs=(git make curl openssl python3)
  [[ "$need_venv" -eq 1 ]] && pkgs+=(python3-venv)
  [[ "$need_runtime" -eq 1 ]] && pkgs+=(podman)

  log "Installing dependencies via apt-get: ${pkgs[*]}"
  run_root apt-get update -qq
  run_root env DEBIAN_FRONTEND=noninteractive apt-get install -y "${pkgs[@]}"
}

main() {
  log "Checking system dependencies..."
  install_deps

  if [[ -e "$INSTALL_DIR" ]]; then
    if [[ -d "$INSTALL_DIR/.git" ]]; then
      err "Hoplyra already exists at ${INSTALL_DIR}. Update via Settings -> System Update in the Web UI, or run: cd ${INSTALL_DIR} && git pull && make install"
    elif [[ -n "$(ls -A "$INSTALL_DIR" 2>/dev/null || true)" ]]; then
      err "Target directory ${INSTALL_DIR} already exists and is not empty."
    fi
  fi

  log "Cloning Hoplyra (${BRANCH}) into ${INSTALL_DIR}..."
  mkdir -p "$(dirname "$INSTALL_DIR")"
  git clone --branch "$BRANCH" --depth 1 "$REPO_URL" "$INSTALL_DIR"

  log "Running make install in ${INSTALL_DIR}..."
  cd "$INSTALL_DIR"
  make install
}

main "$@"
