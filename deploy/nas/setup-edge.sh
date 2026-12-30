#!/usr/bin/env bash
set -euo pipefail

HUB_URL="${1:-${SYMHOST_HUB_URL:-}}"
if [[ -z "$HUB_URL" ]]; then
  echo "Usage: $0 <HUB_URL> [HOST_ID] [HOST_NAME] (or set SYMHOST_HUB_URL, e.g. http://192.0.2.10:8880)" >&2
  exit 1
fi
RAW_HOST_ID="${2:-mac}"
HOST_NAME="${3:-Mac Workstation}"
EDGE_TOKEN="${SYMHOST_EDGE_TOKEN:-}"
INSTALL_DAEMON="${INSTALL_DAEMON:-1}"

HOST_ID="$(printf '%s' "$RAW_HOST_ID" | tr '[:upper:]' '[:lower:]')"
if [[ ! "$HOST_ID" =~ ^[a-z0-9._-]{1,48}$ ]]; then
  echo "Invalid HOST_ID '${RAW_HOST_ID}': must match ^[A-Za-z0-9._-]{1,48}$" >&2
  exit 1
fi

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
RUNTIME_ROOT="$HOME/.local/share/symhost/runtime"
mkdir -p "$RUNTIME_ROOT/ai-town/fleet" "$RUNTIME_ROOT/palimpsest/chat-recall" "$HOME/.local/bin"
cp -f "$REPO_ROOT/ai-town/fleet/edge_sync.py" "$RUNTIME_ROOT/ai-town/fleet/edge_sync.py"
cp -f "$REPO_ROOT/ai-town/fleet/fleet_agent.py" "$RUNTIME_ROOT/ai-town/fleet/fleet_agent.py"
cp -f "$REPO_ROOT/palimpsest/chat-recall/recall.py" "$RUNTIME_ROOT/palimpsest/chat-recall/recall.py"
chmod 755 "$RUNTIME_ROOT/ai-town/fleet/edge_sync.py" "$RUNTIME_ROOT/palimpsest/chat-recall/recall.py"
ln -sf "$RUNTIME_ROOT/palimpsest/chat-recall/recall.py" "$HOME/.local/bin/recall"
EDGE_SYNC="$RUNTIME_ROOT/ai-town/fleet/edge_sync.py"
PY_BIN=""
for cand in "$HOME/.local/bin/python3" "/opt/homebrew/bin/python3" "/usr/local/bin/python3" "$(command -v python3 || true)" "/usr/bin/python3"; do
  if [[ -n "$cand" && -x "$cand" ]]; then
    PY_BIN="$cand"
    break
  fi
done
if [[ -z "$PY_BIN" ]]; then
  echo "python3 not found" >&2
  exit 1
fi

# Persist ~/.config/symhost/edge.json (mode 0600) so manual CLI `recall` in bash/zsh/fish/IDE subprocesses
# always uses the exact same host_id, hub_url, and optional token without self-echo or 403 errors.
"$PY_BIN" - "$HOME" "$HUB_URL" "$HOST_ID" "$HOST_NAME" "$EDGE_TOKEN" <<'PY'
import json, os, sys
from pathlib import Path

home, hub, hid, hname, tok = sys.argv[1:6]
cfg_dir = Path(home) / ".config" / "symhost"
cfg_dir.mkdir(parents=True, exist_ok=True)
try:
    os.chmod(cfg_dir, 0o700)
except OSError:
    pass
cfg_file = cfg_dir / "edge.json"
payload = {"hub_url": hub, "host_id": hid, "host_name": hname}
if tok:
    payload["token"] = tok
tmp_file = cfg_file.with_suffix(".json.tmp")
fd = os.open(str(tmp_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as fh:
    json.dump(payload, fh, ensure_ascii=False, indent=2)
    fh.write("\n")
os.replace(tmp_file, cfg_file)
PY

echo "[1/2] Running initial one-shot sync (${HOST_ID} -> ${HUB_URL})..."
EXTRA_ARGS=()
if [[ -n "$EDGE_TOKEN" ]]; then
  EXTRA_ARGS+=(--token "$EDGE_TOKEN")
fi
"$PY_BIN" "$EDGE_SYNC" --hub "$HUB_URL" --host-id "$HOST_ID" --name "$HOST_NAME" "${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}" --once

if [[ "$INSTALL_DAEMON" == "1" && "$(uname -s)" == "Darwin" ]]; then
  PLIST="$HOME/Library/LaunchAgents/com.symhost.edgesync.plist"
  LOG_PATH="$HOME/Library/Logs/symhost-edgesync.log"
  ERR_LOG_PATH="$HOME/Library/Logs/symhost-edgesync.err.log"
  mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
  GUI_DOMAIN="gui/$(id -u)"
  SERVICE_TARGET="$GUI_DOMAIN/com.symhost.edgesync"

  # Gracefully stop any existing instance BEFORE overwriting plist to avoid macOS launchd async I/O error 5/37
  launchctl bootout "$SERVICE_TARGET" >/dev/null 2>&1 || launchctl bootout "$GUI_DOMAIN" "$PLIST" >/dev/null 2>&1 || true
  for _ in 1 2 3 4 5 6; do
    if ! launchctl print "$SERVICE_TARGET" >/dev/null 2>&1; then
      break
    fi
    sleep 0.4
  done

  "$PY_BIN" - "$PLIST" "$PY_BIN" "$EDGE_SYNC" "$HUB_URL" "$HOST_ID" "$HOST_NAME" "$EDGE_TOKEN" "$HOME" "$LOG_PATH" "$ERR_LOG_PATH" <<'PY'
import os, plistlib, sys
from pathlib import Path

plist_path, py_bin, script, hub, hid, hname, tok, home, log_path, err_path = sys.argv[1:11]
py_dir = os.path.dirname(os.path.abspath(py_bin))
path_parts = [f"{home}/.local/bin", py_dir, "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
dedup_path = ":".join(dict.fromkeys(p for p in path_parts if p))

# Keep token exclusively in EnvironmentVariables & ~/.config/symhost/edge.json, never in ProgramArguments.
# Route stdout through edge_sync.py --log-file for built-in 2MB log rotation instead of unbounded launchd append.
args = [py_bin, script, "--hub", hub, "--host-id", hid, "--name", hname, "--log-file", log_path, "--daemon", "--interval", "60"]
env = {
    "PATH": dedup_path,
    "SYMHOST_HUB_URL": hub,
    "CHAT_RECALL_HUB_URL": hub,
    "CHAT_RECALL_HOST_ID": hid,
}
if tok:
    env["SYMHOST_EDGE_TOKEN"] = tok
    env["CHAT_RECALL_HUB_TOKEN"] = tok
data = {
    "Label": "com.symhost.edgesync",
    "ProgramArguments": args,
    "EnvironmentVariables": env,
    "RunAtLoad": True,
    "KeepAlive": True,
    "ThrottleInterval": 30,
    "StandardOutPath": "/dev/null",
    "StandardErrorPath": err_path,
}
Path(plist_path).write_bytes(plistlib.dumps(data))
PY
  chmod 600 "$PLIST"
  launchctl enable "$SERVICE_TARGET" >/dev/null 2>&1 || true
  BOOT_OK=0
  for _ in 1 2 3 4; do
    if launchctl bootstrap "$GUI_DOMAIN" "$PLIST" >/dev/null 2>&1; then
      BOOT_OK=1
      break
    fi
    sleep 0.5
  done
  if [[ "$BOOT_OK" != "1" ]]; then
    launchctl load "$PLIST" >/dev/null 2>&1 || true
  fi

  # Safely quote shell exports in ~/.zshenv via shlex.quote (no unescaped double-quote injection)
  "$PY_BIN" - "$HOME/.zshenv" "$HUB_URL" "$HOST_ID" <<'PY'
import os, shlex, sys
from pathlib import Path

zf = Path(sys.argv[1])
hub, hid = sys.argv[2], sys.argv[3]
begin = "# >>> symhost-edge >>>"
end = "# <<< symhost-edge <<<"
lines = [
    begin,
    f"export SYMHOST_HUB_URL={shlex.quote(hub)}",
    f"export CHAT_RECALL_HUB_URL={shlex.quote(hub)}",
    f"export CHAT_RECALL_HOST_ID={shlex.quote(hid)}",
    end,
]
block = "\n".join(lines) + "\n"
old = zf.read_text(encoding="utf-8") if zf.is_file() else ""
if begin in old and end in old:
    pre = old.split(begin, 1)[0]
    post = old.split(end, 1)[1].lstrip("\n")
    new_txt = pre + block + post
else:
    new_txt = (old.rstrip("\n") + "\n\n" + block) if old.strip() else block
tmp_zf = zf.with_name(".zshenv.symhost.tmp")
fd = os.open(str(tmp_zf), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as fh:
    fh.write(new_txt)
os.replace(tmp_zf, zf)
PY
  echo "[2/2] Installed macOS LaunchAgent ($PLIST, mode 0600, rotating log) & synced ~/.config/symhost/edge.json."
else
  echo "[2/2] Sync succeeded & ~/.config/symhost/edge.json updated."
fi
