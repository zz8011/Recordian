#!/usr/bin/env bash
# Idempotent macOS installer for /Applications/Recordian.app + LaunchAgent.
#
# Usage:
#   bash scripts/macos/install_app.sh [--identity "<cert>"] [--allow-adhoc] [--skip-load]
#
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
VENV_PYTHON="${REPO_ROOT}/.venv/bin/python"
INSTALL_PATH="/Applications/Recordian.app"
STAGING_APP="${REPO_ROOT}/build/macos/Recordian.app"
LAUNCHAGENT_LABEL="com.recordian.macos"
LAUNCHAGENT_PLIST="${HOME}/Library/LaunchAgents/${LAUNCHAGENT_LABEL}.plist"
CONFIG_DIR="${HOME}/.config/recordian"
LOG_FILE="${HOME}/Library/Logs/recordian-macos.log"
LOCK_FILE="${CONFIG_DIR}/hotkey-dictate.lock"
SIGN_IDENTITY="${RECORDIAN_SIGN_IDENTITY:-}"
ALLOW_ADHOC=0
SKIP_LOAD=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --repo-root)
      REPO_ROOT="$2"
      VENV_PYTHON="${REPO_ROOT}/.venv/bin/python"
      STAGING_APP="${REPO_ROOT}/build/macos/Recordian.app"
      shift 2
      ;;
    --venv-python)
      VENV_PYTHON="$2"
      shift 2
      ;;
    --install-path)
      INSTALL_PATH="$2"
      shift 2
      ;;
    --identity)
      SIGN_IDENTITY="$2"
      shift 2
      ;;
    --allow-adhoc)
      ALLOW_ADHOC=1
      shift
      ;;
    --skip-load)
      SKIP_LOAD=1
      shift
      ;;
    -h|--help)
      echo "Usage: bash scripts/macos/install_app.sh [--venv-python PATH] [--install-path PATH] [--identity NAME] [--allow-adhoc] [--skip-load]"
      exit 0
      ;;
    *)
      echo "[ERROR] Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "[ERROR] scripts/macos/install_app.sh must run on macOS (Darwin)." >&2
  exit 1
fi

for tool in clang codesign sips iconutil security launchctl; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    echo "[ERROR] Required macOS tool not found: $tool" >&2
    exit 1
  fi
done

if [[ ! -x "${VENV_PYTHON}" ]]; then
  echo "[ERROR] venv Python not found or not executable: ${VENV_PYTHON}" >&2
  exit 1
fi

# Fail closed: the menu-bar app hard-requires PyObjC AppKit (status item) AND AVFoundation
# (AVCaptureDevice.requestAccessForMediaType microphone prompt). A venv missing AVFoundation
# would silently deadlock the app in permission_needed after install.
if ! "${VENV_PYTHON}" -c 'import AppKit, AVFoundation' >/dev/null 2>&1; then
  echo "[ERROR] venv 缺少 macOS PyObjC 依赖（需要 AppKit + AVFoundation）：请先运行 uv pip install -e '.[macos]'" >&2
  exit 1
fi

# 1. Build and sign into staging directory (fail-closed if no stable signing cert).
BUILD_CMD=(
  "${VENV_PYTHON}" "${REPO_ROOT}/scripts/macos/build_app.py"
  --output "${STAGING_APP}"
  --venv-python "${VENV_PYTHON}"
  --working-dir "${REPO_ROOT}"
)
if [[ -n "${SIGN_IDENTITY}" ]]; then
  BUILD_CMD+=(--identity "${SIGN_IDENTITY}")
fi
if [[ "${ALLOW_ADHOC}" -eq 1 ]]; then
  BUILD_CMD+=(--allow-adhoc)
fi
echo "[STEP 1/6] Building and signing ${STAGING_APP}"
"${BUILD_CMD[@]}"

# 2. Backup existing LaunchAgent plist and ~/.config/recordian with 0700 permissions.
TIMESTAMP="$(date +%Y%m%d_%H%M%S)"
BACKUP_DIR="${HOME}/.local/state/recordian/backups/${TIMESTAMP}"
echo "[STEP 2/6] Backing up existing plist/config to ${BACKUP_DIR} (0700)"
mkdir -p "${BACKUP_DIR}"
chmod 700 "${BACKUP_DIR}"
if [[ -f "${LAUNCHAGENT_PLIST}" ]]; then
  cp -p "${LAUNCHAGENT_PLIST}" "${BACKUP_DIR}/${LAUNCHAGENT_LABEL}.plist"
  chmod 600 "${BACKUP_DIR}/${LAUNCHAGENT_LABEL}.plist"
fi
if [[ -d "${CONFIG_DIR}" ]]; then
  cp -Rp "${CONFIG_DIR}" "${BACKUP_DIR}/config_recordian"
  chmod -R go-rwx "${BACKUP_DIR}/config_recordian"
fi

# 3. Stop old LaunchAgent and any lingering exact-match instances to avoid lock contention.
echo "[STEP 3/6] Stopping previous ${LAUNCHAGENT_LABEL} service"
UID_NUM="$(id -u)"
launchctl bootout "gui/${UID_NUM}/${LAUNCHAGENT_LABEL}" >/dev/null 2>&1 || true

APP_EXECUTABLE="${INSTALL_PATH}/Contents/MacOS/Recordian"
list_recordian_pids() {
  ps -eo pid=,comm=,args= | "${VENV_PYTHON}" -c '
import os, sys
from pathlib import Path
from recordian.macos.launchagent import find_matching_recordian_pids

app_exec = sys.argv[1]
lock_path = Path(sys.argv[2])
self_pid = int(sys.argv[3])
parent_pid = int(sys.argv[4])
lock_pid = None
if lock_path.is_file():
    raw = lock_path.read_text(encoding="utf-8", errors="ignore").strip()
    if raw.isdigit():
        lock_pid = int(raw)
pids = find_matching_recordian_pids(
    sys.stdin.read(),
    app_executable=app_exec,
    lock_pid=lock_pid,
    self_pid=self_pid,
    parent_pid=parent_pid,
)
for pid in pids:
    if pid != os.getpid():
        print(pid)
' "${APP_EXECUTABLE}" "${LOCK_FILE}" "$$" "${PPID}"
}

MATCHED_PIDS="$(list_recordian_pids)"
if [[ -n "${MATCHED_PIDS}" ]]; then
  while IFS= read -r pid; do
    [[ -n "${pid}" ]] && kill -TERM "${pid}" >/dev/null 2>&1 || true
  done <<< "${MATCHED_PIDS}"
fi

for _ in 1 2 3 4 5 6 7 8 9 10; do
  MATCHED_PIDS="$(list_recordian_pids)"
  if [[ -z "${MATCHED_PIDS}" ]]; then
    break
  fi
  sleep 0.5
done

# Re-verify PIDs literally before sending SIGKILL to guard against PID reuse.
MATCHED_PIDS="$(list_recordian_pids)"
if [[ -n "${MATCHED_PIDS}" ]]; then
  echo "[WARN] Force-stopping remaining Recordian daemon process" >&2
  while IFS= read -r pid; do
    [[ -n "${pid}" ]] && kill -KILL "${pid}" >/dev/null 2>&1 || true
  done <<< "${MATCHED_PIDS}"
  sleep 0.5
fi

if [[ -f "${LOCK_FILE}" ]]; then
  echo "[INFO] Lock file present at ${LOCK_FILE} (flock released on process exit)"
fi

# 4. Atomically replace /Applications/Recordian.app with rollback on failure.
echo "[STEP 4/6] Atomically installing ${INSTALL_PATH}"
INSTALL_PARENT="$(dirname "${INSTALL_PATH}")"
NEW_APP="${INSTALL_PARENT}/.Recordian.app.new.$$"
OLD_APP="${INSTALL_PARENT}/.Recordian.app.bak.$$"
mkdir -p "${INSTALL_PARENT}"
rm -rf "${NEW_APP}" "${OLD_APP}"
ditto "${STAGING_APP}" "${NEW_APP}"

if [[ -e "${INSTALL_PATH}" ]]; then
  mv "${INSTALL_PATH}" "${OLD_APP}"
fi
if mv "${NEW_APP}" "${INSTALL_PATH}"; then
  rm -rf "${OLD_APP}"
else
  echo "[ERROR] Failed to move new app into place; rolling back" >&2
  if [[ -e "${OLD_APP}" ]]; then
    mv "${OLD_APP}" "${INSTALL_PATH}"
  fi
  rm -rf "${NEW_APP}"
  exit 1
fi

# 5. Write and load updated LaunchAgent plist pointing to the signed Mach-O binary.
echo "[STEP 5/6] Writing LaunchAgent plist (${LAUNCHAGENT_PLIST})"
mkdir -p "$(dirname "${LAUNCHAGENT_PLIST}")" "$(dirname "${LOG_FILE}")"
APP_EXECUTABLE="${INSTALL_PATH}/Contents/MacOS/Recordian"
VENV_BIN="$(dirname "${VENV_PYTHON}")"
"${VENV_PYTHON}" -c '
import plistlib, sys
from pathlib import Path
from recordian.macos import launchagent
plist_path = Path(sys.argv[1])
app_exec = Path(sys.argv[2])
venv_bin = Path(sys.argv[3])
data = launchagent.build_launchagent_plist(["app"], app_executable=app_exec, venv_bin=venv_bin)
with plist_path.open("wb") as fh:
    plistlib.dump(data, fh)
' "${LAUNCHAGENT_PLIST}" "${APP_EXECUTABLE}" "${VENV_BIN}"

if [[ "${SKIP_LOAD}" -eq 0 ]]; then
  launchctl bootstrap "gui/${UID_NUM}" "${LAUNCHAGENT_PLIST}"
  kick_rc=0
  launchctl kickstart -k "gui/${UID_NUM}/${LAUNCHAGENT_LABEL}" >/dev/null 2>&1 || kick_rc=$?
  if [[ "${kick_rc}" -ne 0 ]]; then
    echo "[WARN] launchctl kickstart -k returned exit code ${kick_rc} for ${LAUNCHAGENT_LABEL}" >&2
  fi
fi

# 6. Verify code signature metadata and strict deep integrity.
echo "[STEP 6/6] Verifying code signature"
codesign -dv --verbose=4 "${INSTALL_PATH}"
codesign --verify --deep --strict "${INSTALL_PATH}"

echo "[OK] Installed ${INSTALL_PATH} and updated ${LAUNCHAGENT_PLIST}"
echo "[INFO] Backup saved at ${BACKUP_DIR}"
echo "[INFO] Check logs at ${LOG_FILE}"
