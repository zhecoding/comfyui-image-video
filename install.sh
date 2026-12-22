#!/usr/bin/env bash
# Install profiles on a running Vast.ai ComfyUI instance, then restart ComfyUI.
# Usage: bash install.sh PROFILE [PROFILE ...]
set -Eeuo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROVISIONING_FLAG="${PROVISIONING_FLAG:-/.provisioning}"

# Load the instance variables (WORKSPACE, HF_TOKEN, ...) in case this shell lacks them.
if [[ -r /etc/environment ]]; then
  set +u -a
  # shellcheck disable=SC1091
  . /etc/environment || true
  set -u +a
fi
export PYTHONUTF8=1
COMFY_PORT="${COMFY_PORT:-18188}"
COMFY_READY_TIMEOUT="${COMFY_READY_TIMEOUT:-300}"

# If the connection dropped, the previous run may still be working on the same files.
exec 9>/tmp/comfy-install.lock
if ! flock -n 9; then
  echo "Another installation is still running. Waiting for it to finish..."
  flock 9
fi

uv run --no-project --script "$ROOT_DIR/install.py" "$@"

if [[ -f "$PROVISIONING_FLAG" ]]; then
  echo "The instance is still starting. ComfyUI will start by itself when that finishes."
  exit 0
fi

# Vast.ai runs ComfyUI under supervisor. Killing or launching main.py by hand
# would race with supervisor's autorestart and leave two processes on one port.
echo "Restarting ComfyUI..."
# "restart" reports an error when the service was stopped, even if the start succeeds,
# so readiness is checked below instead of trusting this exit code.
supervisorctl restart comfyui || true

deadline=$((SECONDS + COMFY_READY_TIMEOUT))
while (( SECONDS < deadline )); do
  if curl -fsS -o /dev/null --max-time 5 "http://127.0.0.1:${COMFY_PORT}/system_stats" 2>/dev/null; then
    echo "ComfyUI is ready."
    exit 0
  fi
  sleep 3
done

echo "ComfyUI did not answer on port $COMFY_PORT within ${COMFY_READY_TIMEOUT}s. Service status:" >&2
supervisorctl status comfyui >&2 || true
exit 4
