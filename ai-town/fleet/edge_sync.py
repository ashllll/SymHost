#!/usr/bin/env python3
"""SymHost 跨平台边缘同步器（Windows PC / macOS / Linux -> 局域网 NAS Hub）。

纯 Python 标准库实现（零 pip 依赖），无需在 Windows / Mac 开启 OpenSSH Server (sshd) 或暴露入站防火墙端口。
单条命令完成三端协同三件事：
  1. 硬件与服务实时心跳上报（CPU / 内存 / NVIDIA GPU / Apple Silicon / 全盘容量 / 本地 agy-web 状态 -> NAS :8880）
  2. 会话原档字节级增量镜像（Antigravity + Orca agy-sessions + Claude Code + Codex CLI -> NAS 镜像仓，全文件 SHA-256 校验 + 防误删熔断）
  3. 长期记忆双向同步（自动触发 chat-recall 将本机新记忆推上 NAS，并将另一台电脑的新记忆拉回本地 SQLite FTS5）

用法：
  python edge_sync.py --hub http://192.0.2.10:8880 --host-id pc --once
  python edge_sync.py --hub http://192.0.2.10:8880 --host-id mac --daemon --interval 60
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import platform
import re
import secrets
import shutil
import signal
import socket
import subprocess
from datetime import datetime
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]
try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
RECALL_DIR = REPO_ROOT / "palimpsest" / "chat-recall"

if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import fleet_agent  # noqa: E402

_EXCLUDED_PARTS = {
    "node_modules",
    ".git",
    "secrets",
    "secret",
    "credentials",
}
_SENSITIVE_FILENAME_TOKENS = (
    "auth_token",
    "access_token",
    "refresh_token",
    "id_token",
    "api_key",
    "credential",
    "secret",
)
_SENSITIVE_EXACT_FILENAMES = {"auth.jsonl", "tokens.jsonl", "oauth.jsonl"}
_HOST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,48}$")
_MAX_CHUNK_BYTES = 768 * 1024  # 768 KB per HTTP chunk for smooth LAN streaming
_MAX_LOG_BYTES = 2 * 1024 * 1024  # 2 MB bounded rotating log
_STOP_EVENT = threading.Event()


def _install_signal_handlers() -> None:
    def _handle_stop(_signum: int, _frame: Any) -> None:
        _STOP_EVENT.set()

    for sig_name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle_stop)
            except (OSError, ValueError):
                pass


def load_edge_config() -> dict[str, str]:
    cfg_path = Path.home() / ".config" / "symhost" / "edge.json"
    try:
        if cfg_path.is_file():
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {str(k): str(v) for k, v in raw.items() if isinstance(v, (str, int, float))}
    except Exception:
        pass
    return {}


def _append_bounded_log(log_file: str, line: str) -> None:
    if not log_file:
        return
    p = Path(log_file).expanduser()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.is_file() and p.stat().st_size >= _MAX_LOG_BYTES:
            bak = p.with_name(p.name + ".1")
            try:
                os.replace(p, bak)
            except OSError:
                pass
        with p.open("a", encoding="utf-8") as fh:
            fh.write(line.rstrip("\n") + "\n")
    except OSError:
        pass


@contextmanager
def single_instance_lock(lock_file: Path | None = None, host_id: str = "edge") -> Iterator[bool]:
    candidates = (
        [lock_file]
        if lock_file is not None
        else [
            Path.home() / ".cache" / f"symhost-edge-sync-{host_id}.lock",
            Path(tempfile.gettempdir()) / f"symhost-edge-sync-{host_id}.lock",
        ]
    )
    fh = None
    for target in candidates:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            flags = (
                os.O_CREAT
                | os.O_RDWR
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0)
            )
            fd = os.open(str(target), flags, 0o600)
            fh = os.fdopen(fd, "a+")
            break
        except OSError:
            fh = None
    if fh is None:
        # Fail closed when neither ~/.cache nor tempdir can open a lock file
        yield False
        return
    acquired = False
    try:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        elif msvcrt is not None:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            acquired = True
        else:
            acquired = True
    except OSError:
        acquired = False
    try:
        yield acquired
    finally:
        if acquired:
            try:
                if fcntl is not None:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                elif msvcrt is not None:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        try:
            fh.close()
        except OSError:
            pass


def sanitize_host_id(raw: str | None = None) -> str:
    cfg = load_edge_config()
    val = (
        raw
        or os.environ.get("SYMHOST_HOST_ID")
        or os.environ.get("CHAT_RECALL_HOST_ID")
        or cfg.get("host_id")
        or ""
    ).strip()
    if not val:
        try:
            val = socket.gethostname().split(".")[0]
        except OSError:
            val = "edge"
    clean = re.sub(r"[^A-Za-z0-9._-]", "-", val).strip("-").lower()
    return clean[:48] or "edge"


def is_safe_transcript_file(p: Path) -> bool:
    try:
        if p.is_symlink():
            return False
    except OSError:
        return False
    lower_parts = {part.lower() for part in p.parts}
    if lower_parts & _EXCLUDED_PARTS:
        return False
    fname = p.name.lower()
    if not fname.endswith(".jsonl") or fname in _SENSITIVE_EXACT_FILENAMES:
        return False
    return not any(tok in fname for tok in _SENSITIVE_FILENAME_TOKENS)


def detect_local_lan_ip(hub_url: str) -> str:
    parsed = urllib.parse.urlsplit(hub_url)
    target_host = parsed.hostname or "192.0.2.1"
    target_port = parsed.port or 80
    for fam in (socket.AF_INET, socket.AF_INET6):
        try:
            infos = socket.getaddrinfo(target_host, target_port, fam, socket.SOCK_DGRAM)
            if not infos:
                continue
            af, socktype, proto, _, sockaddr = infos[0]
            with socket.socket(af, socktype, proto) as s:
                s.connect(sockaddr)
                ip = str(s.getsockname()[0]).split("%", 1)[0]
                if ip:
                    return ip
        except OSError:
            continue
    return "127.0.0.1"


def hub_request(
    hub_url: str,
    api_path: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    token: str = "",
    timeout: float = 20.0,
) -> dict[str, Any]:
    url = hub_url.rstrip("/") + api_path
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data: bytes | None = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {}


def _discover_local_transcripts_with_health(
    *,
    ag_dirs: list[Path] | None = None,
    claude_dir: Path | None = None,
    codex_dir: Path | None = None,
) -> tuple[dict[str, Path], set[str]]:
    """Return (rel_posix -> local Path, degraded_prefixes).

    Any prefix ('antigravity/', 'claude/', 'codex/') that hits an unexpected OSError/PermissionError during
    directory traversal or stat() is marked degraded so `mirror-prune` will NEVER wipe remote transcripts
    due to a transient mount/permission hiccup.
    """
    home = Path.home()
    candidates: dict[str, tuple[Path, int, float]] = {}
    degraded: set[str] = set()

    def _mark_degraded(rel_or_prefix: str) -> None:
        for pfx in ("antigravity/", "claude/", "codex/"):
            if rel_or_prefix.startswith(pfx):
                degraded.add(pfx)
                return

    def _register(rel_posix: str, fp: Path) -> None:
        if len(rel_posix) > 512 or not is_safe_transcript_file(fp):
            return
        try:
            st = fp.stat()
        except OSError:
            _mark_degraded(rel_posix)
            return
        if st.st_size <= 0:
            return
        prev = candidates.get(rel_posix)
        if prev is None or (st.st_size, st.st_mtime) > (prev[1], prev[2]):
            candidates[rel_posix] = (fp, st.st_size, st.st_mtime)

    def _walk_jsonl(root_dir: Path, prefix: str) -> list[Path]:
        found: list[Path] = []

        def _on_err(_err: OSError) -> None:
            _mark_degraded(prefix)

        try:
            for dirpath, dirnames, filenames in os.walk(root_dir, onerror=_on_err, followlinks=False):
                dirnames[:] = sorted(d for d in dirnames if d.lower() not in _EXCLUDED_PARTS)
                for fn in sorted(filenames):
                    if fn.lower().endswith(".jsonl"):
                        found.append(Path(dirpath) / fn)
        except OSError:
            _mark_degraded(prefix)
        return found

    # 1. Antigravity + Orca agy-sessions (deduplicated by resolved real path)
    raw_brain_roots: list[Path] = []
    if ag_dirs is not None:
        for p in ag_dirs:
            raw_brain_roots.append(p)
            try:
                if p.exists() and p.is_dir():
                    for child in sorted(p.iterdir(), key=lambda x: x.name):
                        b_sub = child / "brain"
                        if b_sub.is_dir():
                            raw_brain_roots.append(b_sub)
            except OSError:
                degraded.add("antigravity/")
    else:
        raw_brain_roots.extend(
            [
                home / ".gemini" / "antigravity" / "brain",
                home / ".gemini" / "antigravity-cli" / "brain",
            ]
        )
        orca_bases: list[Path] = []
        appdata = os.environ.get("APPDATA", "").strip()
        if appdata:
            orca_bases.append(Path(appdata) / "orca" / "agy-sessions")
        orca_bases.extend(
            [
                home / "AppData" / "Roaming" / "orca" / "agy-sessions",
                home / "Library" / "Application Support" / "orca" / "agy-sessions",
                home / ".config" / "orca" / "agy-sessions",
            ]
        )
        seen_orca: set[str] = set()
        for ob in orca_bases:
            try:
                if not ob.exists():
                    continue
                ob_key = os.path.normcase(str(ob.resolve()))
                if ob_key in seen_orca:
                    continue
                seen_orca.add(ob_key)
                if ob.is_dir():
                    for sess in sorted(ob.iterdir(), key=lambda x: x.name):
                        b_sub = sess / "brain"
                        if b_sub.is_dir():
                            raw_brain_roots.append(b_sub)
            except OSError:
                degraded.add("antigravity/")

    seen_brains: set[str] = set()
    for b_root in raw_brain_roots:
        try:
            if not b_root.exists():
                continue
            b_key = os.path.normcase(str(b_root.resolve()))
            if b_key in seen_brains:
                continue
            seen_brains.add(b_key)
            if not b_root.is_dir():
                continue
            for conv_dir in sorted(b_root.iterdir(), key=lambda x: x.name):
                if not conv_dir.is_dir():
                    continue
                tf = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
                if tf.exists():
                    rel = f"antigravity/{conv_dir.name}/.system_generated/logs/transcript.jsonl"
                    _register(rel, tf)
        except OSError:
            degraded.add("antigravity/")

    # 2. Claude Code
    cc_root = claude_dir if claude_dir is not None else (home / ".claude" / "projects")
    try:
        cc_exists = cc_root.exists()
    except OSError:
        degraded.add("claude/")
        cc_exists = False
    if cc_exists and cc_root.is_dir():
        for fp in _walk_jsonl(cc_root, "claude/"):
            try:
                rel_sub = fp.relative_to(cc_root).as_posix()
                _register(f"claude/{rel_sub}", fp)
            except ValueError:
                continue

    # 3. Codex CLI (active sessions + archived_sessions + state_5.sqlite)
    cx_root = codex_dir if codex_dir is not None else (home / ".codex" / "sessions")
    cx_scan_dirs: list[tuple[str, Path]] = []
    try:
        if cx_root.name == "sessions":
            cx_scan_dirs.append(("codex/sessions", cx_root))
            arch_dir = cx_root.parent / "archived_sessions"
            if arch_dir.exists() and arch_dir.is_dir():
                cx_scan_dirs.append(("codex/archived_sessions", arch_dir))
        elif (cx_root / "sessions").exists() or (cx_root / "archived_sessions").exists():
            if (cx_root / "sessions").is_dir():
                cx_scan_dirs.append(("codex/sessions", cx_root / "sessions"))
            if (cx_root / "archived_sessions").is_dir():
                cx_scan_dirs.append(("codex/archived_sessions", cx_root / "archived_sessions"))
        else:
            cx_scan_dirs.append(("codex/sessions", cx_root))
    except OSError:
        degraded.add("codex/")

    for rel_prefix, sdir in cx_scan_dirs:
        try:
            s_exists = sdir.exists()
        except OSError:
            degraded.add("codex/")
            s_exists = False
        if s_exists and sdir.is_dir():
            for fp in _walk_jsonl(sdir, "codex/"):
                try:
                    rel_sub = fp.relative_to(sdir).as_posix()
                    _register(f"{rel_prefix}/{rel_sub}", fp)
                except ValueError:
                    continue

    try:
        cx_state_db = (
            (cx_root / "state_5.sqlite")
            if (cx_root / "state_5.sqlite").is_file()
            else ((cx_root.parent / "state_5.sqlite") if cx_root.name == "sessions" else None)
        )
        if cx_state_db is not None and cx_state_db.is_file():
            st_cx = cx_state_db.stat()
            candidates["codex/state_5.sqlite"] = (cx_state_db, st_cx.st_size, st_cx.st_mtime)
    except OSError:
        degraded.add("codex/")

    return ({rel: info[0] for rel, info in sorted(candidates.items())}, degraded)


def discover_local_transcript_files(
    *,
    ag_dirs: list[Path] | None = None,
    claude_dir: Path | None = None,
    codex_dir: Path | None = None,
) -> dict[str, Path]:
    """Return mapping of normalized NAS relative mirror path -> best local Path."""
    files, _ = _discover_local_transcripts_with_health(
        ag_dirs=ag_dirs,
        claude_dir=claude_dir,
        codex_dir=codex_dir,
    )
    return files


def _export_codex_threads_snapshot(src_db: Path) -> tuple[bool, bytes]:
    """Create a compact, transactionally consistent DELETE-journal SQLite snapshot containing billing columns of `threads`.

    Returns (ok, snapshot_bytes):
      - (True, b"") when database was read cleanly and has 0 billable threads
      - (True, <sqlite_bytes>) when billable threads were exported cleanly
      - (False, b"") when database read failed due to lock/corruption (caller must NOT mark unchanged)
    """
    rows: list[tuple[Any, ...]] | None = None
    has_wal = src_db.with_name(src_db.name + "-wal").is_file()
    parent_writable = os.access(src_db.parent, os.W_OK)

    # 1. Primary path: WAL-consistent read-only connection (acquires proper SQLite shared read snapshot, zero torn copies)
    try:
        ro = sqlite3.connect(src_db.resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0)
        try:
            ro.execute("BEGIN")
            has_threads = ro.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='threads'"
            ).fetchone()
            if not has_threads:
                ro.rollback()
                return True, b""
            rows = ro.execute(
                """
                SELECT id, rollout_path, created_at, created_at_ms,
                       model_provider, model, cwd, tokens_used
                FROM threads
                WHERE tokens_used > 0
                """
            ).fetchall()
            ro.rollback()
        finally:
            ro.close()
    except sqlite3.OperationalError as exc:
        msg = str(exc).lower()
        is_busy = "locked" in msg or "busy" in msg
        # NEVER use immutable=1 when -wal exists on a writable directory or on SQLITE_BUSY (would silently drop WAL frames)
        if not is_busy and not parent_writable:
            try:
                ro_imm = sqlite3.connect(src_db.resolve().as_uri() + "?mode=ro&immutable=1", uri=True, timeout=5.0)
                try:
                    has_threads = ro_imm.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='threads'"
                    ).fetchone()
                    if not has_threads:
                        return True, b""
                    rows = ro_imm.execute(
                        """
                        SELECT id, rollout_path, created_at, created_at_ms,
                               model_provider, model, cwd, tokens_used
                        FROM threads
                        WHERE tokens_used > 0
                        """
                    ).fetchall()
                finally:
                    ro_imm.close()
            except sqlite3.Error:
                rows = None
        elif not is_busy and not has_wal:
            # Non-WAL file-sharing fallback via temp copy
            with tempfile.TemporaryDirectory() as snap_tmp:
                copied_db = Path(snap_tmp) / src_db.name
                try:
                    shutil.copyfile(src_db, copied_db)
                    conn_cp = sqlite3.connect(str(copied_db), timeout=5.0)
                    try:
                        has_threads = conn_cp.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='threads'"
                        ).fetchone()
                        if not has_threads:
                            return True, b""
                        rows = conn_cp.execute(
                            """
                            SELECT id, rollout_path, created_at, created_at_ms,
                                   model_provider, model, cwd, tokens_used
                            FROM threads
                            WHERE tokens_used > 0
                            """
                        ).fetchall()
                    finally:
                        conn_cp.close()
                except (OSError, sqlite3.Error):
                    rows = None
    except sqlite3.Error:
        rows = None

    if rows is None:
        return False, b""
    if not rows:
        return True, b""

    with tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False) as tf:
        tmp_path = Path(tf.name)
    try:
        out_conn = sqlite3.connect(str(tmp_path))
        try:
            out_conn.execute("PRAGMA journal_mode=DELETE")
            out_conn.execute(
                """
                CREATE TABLE threads (
                    id TEXT PRIMARY KEY,
                    rollout_path TEXT,
                    created_at INTEGER,
                    created_at_ms INTEGER,
                    model_provider TEXT,
                    model TEXT,
                    cwd TEXT,
                    tokens_used INTEGER
                )
                """
            )
            out_conn.executemany(
                "INSERT OR REPLACE INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            out_conn.commit()
        finally:
            out_conn.close()
        return True, tmp_path.read_bytes()
    finally:
        try:
            tmp_path.unlink()
        except OSError:
            pass


_SQLITE_MEMO_CACHE: dict[str, tuple[float, int, str]] = {}


def _load_sqlite_memo_disk(cache_key: str) -> tuple[float, int, str] | None:
    if cache_key in _SQLITE_MEMO_CACHE:
        return _SQLITE_MEMO_CACHE[cache_key]
    memo_fp = Path.home() / ".cache" / "symhost-sqlite-memo.json"
    try:
        if memo_fp.is_file():
            data = json.loads(memo_fp.read_text(encoding="utf-8"))
            item = data.get(cache_key) if isinstance(data, dict) else None
            if isinstance(item, list) and len(item) == 3:
                tup = (float(item[0]), int(item[1]), str(item[2]))
                _SQLITE_MEMO_CACHE[cache_key] = tup
                return tup
    except Exception:
        pass
    return None


def _save_sqlite_memo_disk(cache_key: str, mtime: float, snap_size: int, snap_sha: str) -> None:
    tup = (mtime, snap_size, snap_sha)
    _SQLITE_MEMO_CACHE[cache_key] = tup
    memo_fp = Path.home() / ".cache" / "symhost-sqlite-memo.json"
    try:
        memo_fp.parent.mkdir(parents=True, exist_ok=True)
        data: dict[str, Any] = {}
        if memo_fp.is_file():
            try:
                raw = json.loads(memo_fp.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    data = raw
            except Exception:
                data = {}
        data[cache_key] = [round(mtime, 6), snap_size, snap_sha]
        tmp = memo_fp.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, memo_fp)
    except OSError:
        pass


_watch = {}


def renewal_snapshot(path: Path) -> dict:
    """Never forward the signing configuration, target hash, device IDs or raw errors."""
    try:
        state = json.loads(path.read_bytes())
        if not isinstance(state, dict) or not isinstance(state.get("history"), dict):
            return {"fault": True}
        report = {k: state[k] for k in ("checked", "interval", "lead") if type(state.get(k)) is int}
        report["fault"] = path.with_name("check-failed").exists()
        history = report["history"] = {}
        for label in ("iPhone", "iPad"):
            row = state["history"].get(label)
            if isinstance(row, dict) and row.get("result") in ("ok", "sign", "install"):
                history[label] = {k:row[k] for k in ("at", "expires") if type(row.get(k)) is int}
                history[label]["result"] = row["result"]
        return report
    except (OSError, ValueError):
        return {"fault": True}


def watch_snapshot() -> dict:
    """Project only aggregate counts. A missing CLI is distinct from an empty schedule."""
    result = {"sample": int(time.time())}
    status_path = os.getenv("SYMHOST_RENEW_STATUS")
    if status_path:
        result["renewal"] = renewal_snapshot(Path(status_path))
    root = Path.home() / ".agents"

    def run(*args):
        return subprocess.check_output(args, stderr=subprocess.DEVNULL, timeout=5,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    try:
        health = json.loads((root / ".local-sync-state.json").read_bytes())["lastSyncHealth"]
        if not isinstance(health["ts"], str) or type(health["ok"]) is not bool:
            raise ValueError("invalid sync receipt")
        result["synced"] = int(datetime.fromisoformat(health["ts"].replace("Z", "+00:00")).timestamp())
        result["sync"] = health["ok"] is True
        result["revision"] = run("git", "-C", str(root), "rev-parse", "--short=8", "HEAD").decode().strip()
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        pass
    try:
        profile = Path.home() / ".dsh" / "profiles" / "desktop" / "package.json"
        bundles = json.loads(profile.read_bytes())["dsh"]["profile"]["bundles"]
        result["go"] = "dsh-opencode-go" in bundles
        result["subscription"] = "dsh-codex-subscription" in bundles
    except (OSError, KeyError, ValueError, TypeError):
        pass
    cli = shutil.which("orca.exe" if os.name == "nt" else "orca")
    if not cli:
        return result
    for key, command in (("agents", ["agent", "installed"]), ("live", ["agent", "list"]),
                         ("bots", ["bot", "list"]), ("automations", ["automations", "list"]),
                         ("runs", ["automations", "runs", "--limit", "20"])):
        try:
            data = json.loads(run(cli, *command, "--environment", "local", "--json"))["result"]
            rows = data["agents" if key == "live" else key]
            if not isinstance(rows, list) or not all(isinstance(a, dict) for a in rows):
                continue
            if key == "agents":
                result["agents"] = [a["id"] for a in rows if a.get("id") in ("codex", "dsh", "claude")]
            elif key == "live":
                result["active"] = sum(a["state"] in ("busy", "running", "working") for a in rows)
            elif key == "bots":
                result["bots"] = sum(not a.get("server") for a in rows)
            elif key == "automations":
                result["automation"] = len(rows)
                result["enabled"] = sum(a.get("enabled") is True for a in rows)
            else:
                result["runs"] = len(rows)
                result["failed"] = sum(a.get("status") in ("failed", "dispatch_failed", "error", "timed_out") for a in rows)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            continue
    return result


def _sample_watch():
    global _watch
    try:
        _watch = watch_snapshot()
    except Exception:
        # Monitoring failures must never interrupt transcript or recall sync.
        _watch = {}


def _watch_loop():
    while not _STOP_EVENT.is_set():
        _sample_watch()
        _STOP_EVENT.wait(60)


def push_heartbeat(
    hub_url: str,
    host_id: str,
    *,
    host_name: str = "",
    token: str = "",
    transcript_map: dict[str, Path] | None = None,
) -> dict[str, Any]:
    snap = fleet_agent.collect_local_snapshot(
        host_id,
        [{"name": "AGY Web", "port": 8889}, {"name": "Fleet Agent", "port": 18801}],
        use_macmon=False,
    )
    sys_name = platform.system()
    if sys_name == "Darwin":
        spec, img = fleet_agent.detect_mac_spec()
        kind = "mac"
    elif sys_name == "Windows":
        gpu = snap.get("gpu")
        cpu_name = platform.processor() or platform.machine() or "Windows PC"
        mem_gb = round((snap.get("mem_total") or 0) / (1024 ** 3))
        if isinstance(gpu, dict) and gpu.get("name"):
            g_short = re.sub(r"^NVIDIA\s+GeForce\s+", "", str(gpu["name"]).strip(), flags=re.IGNORECASE)
            spec = f"{g_short} · {mem_gb} GB" if mem_gb else g_short
            kind = "gpu"
            img = "rtx5090.webp"
        else:
            spec = f"Windows ({platform.machine()}) · {mem_gb} GB" if mem_gb else cpu_name
            kind = "windows"
            img = "mac-mini.webp"
    else:
        mem_gb = round((snap.get("mem_total") or 0) / (1024 ** 3))
        gpu = snap.get("gpu")
        kind = "gpu" if isinstance(gpu, dict) else "linux"
        spec = f"{gpu['name']} · {mem_gb} GB" if isinstance(gpu, dict) and gpu.get("name") else f"Linux · {mem_gb} GB"
        img = "rtx5090.webp" if kind == "gpu" else "mac-mini.webp"

    now = time.time()
    busy_count = 0
    sess_24h = 0
    seen_hb_sids: set[str] = set()
    if transcript_map:
        for rel_k, fp in transcript_map.items():
            if not rel_k.endswith(".jsonl"):
                continue
            if rel_k.startswith("claude/") and ("/subagents/" in rel_k or fp.name.startswith("agent-")):
                continue
            if rel_k.startswith("codex/"):
                m_u = re.search(r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$", fp.stem)
                hb_sid = f"cx:{m_u.group(1).lower()}" if m_u else f"cx:{fp.stem}"
                if hb_sid in seen_hb_sids:
                    continue
                seen_hb_sids.add(hb_sid)
            try:
                mt = fp.stat().st_mtime
                if now - mt <= 86400:
                    sess_24h += 1
                if now - mt <= 90:
                    busy_count += 1
            except OSError:
                continue

    if _watch:
        snap["watch"] = _watch
    payload = {
        "host_id": host_id,
        "name": host_name or snap.get("host") or host_id,
        "kind": kind,
        "spec": spec,
        "image": img,
        "lan_ip": detect_local_lan_ip(hub_url),
        "agy_web_port": 8889 if snap.get("agy_web_up") else 0,
        "busy_sessions": busy_count,
        "sessions_24h": sess_24h,
        "snapshot": snap,
    }
    return hub_request(hub_url, "/api/edge/heartbeat", method="POST", payload=payload, token=token)


def _file_prefix_full_sha(fp: Path, size: int) -> str:
    """Compute exact 32-hex-char SHA-256 over [0..size) of fp."""
    if size <= 0:
        return ""
    h = hashlib.sha256()
    remaining = size
    with fp.open("rb") as fh:
        while remaining > 0:
            blk = fh.read(min(262144, remaining))
            if not blk:
                return ""
            h.update(blk)
            remaining -= len(blk)
    return h.hexdigest()[:32]


def sync_transcripts_to_hub(
    hub_url: str,
    host_id: str,
    *,
    token: str = "",
    transcript_map: dict[str, Path] | None = None,
    degraded_prefixes: set[str] | None = None,
) -> dict[str, Any]:
    if transcript_map is not None:
        local_files = transcript_map
        bad_prefixes = set(degraded_prefixes or ())
    else:
        local_files, bad_prefixes = _discover_local_transcripts_with_health()

    qs = urllib.parse.urlencode({"host": host_id})
    manifest_res = hub_request(hub_url, f"/api/edge/mirror-manifest?{qs}", method="GET", token=token)
    remote_manifest: dict[str, list[Any]] = manifest_res.get("files") or {}

    checked = 0
    uploaded_files = 0
    uploaded_bytes = 0
    unchanged = 0
    failed_files = 0
    empty_sqlite_prune: set[str] = set()

    for rel_path, fp in local_files.items():
        if _STOP_EVENT.is_set():
            break
        if len(rel_path) > 512:
            continue
        checked += 1
        try:
            st = fp.stat()
            cur_size = int(st.st_size)
            cur_mtime = float(st.st_mtime)
            if rel_path == "codex/state_5.sqlite":
                wal_fp = fp.with_name(fp.name + "-wal")
                if wal_fp.is_file():
                    try:
                        ws = wal_fp.stat()
                        cur_mtime = max(cur_mtime, float(ws.st_mtime))
                    except OSError:
                        pass

            rem = remote_manifest.get(rel_path)
            rem_size = int(rem[0]) if isinstance(rem, list) and len(rem) >= 2 else -1
            rem_mtime = float(rem[1]) if isinstance(rem, list) and len(rem) >= 2 else 0.0
            rem_sig = str(rem[2]) if isinstance(rem, list) and len(rem) >= 3 else ""

            if rel_path == "codex/state_5.sqlite":
                memo_key = f"{hub_url}|{host_id}|{fp}"
                if rem_size > 0 and len(rem_sig) == 32 and abs(rem_mtime - cur_mtime) < 0.002:
                    unchanged += 1
                    continue
                memo = _load_sqlite_memo_disk(memo_key)
                if memo and abs(memo[0] - cur_mtime) < 0.002:
                    if rem_size > 0 and len(rem_sig) == 32 and memo[1] == rem_size and memo[2] == rem_sig:
                        unchanged += 1
                        continue
                    if rem_size < 0 and memo[1] == 0 and memo[2] == "__EMPTY__":
                        unchanged += 1
                        continue

                snap_ok, snap_bytes = _export_codex_threads_snapshot(fp)
                if not snap_ok:
                    failed_files += 1
                    continue
                if not snap_bytes:
                    _save_sqlite_memo_disk(memo_key, cur_mtime, 0, "__EMPTY__")
                    if rem_size >= 0:
                        empty_sqlite_prune.add(rel_path)
                    unchanged += 1
                    continue
                snap_sha = hashlib.sha256(snap_bytes).hexdigest()[:32]
                if rem_size == len(snap_bytes) and rem_sig and snap_sha == rem_sig:
                    _save_sqlite_memo_disk(memo_key, cur_mtime, len(snap_bytes), snap_sha)
                    unchanged += 1
                    continue

                upload_id = secrets.token_hex(6)
                pos = 0
                cur_mode = "replace"
                total_len = len(snap_bytes)
                while pos < total_len:
                    end_pos = min(pos + _MAX_CHUNK_BYTES, total_len)
                    chunk = snap_bytes[pos:end_pos]
                    res = hub_request(
                        hub_url,
                        "/api/edge/mirror-sync",
                        method="POST",
                        payload={
                            "host_id": host_id,
                            "rel_path": rel_path,
                            "upload_id": upload_id,
                            "mode": cur_mode,
                            "offset": pos,
                            "mtime": cur_mtime,
                            "is_final": end_pos >= total_len,
                            "data_b64": base64.b64encode(chunk).decode("ascii"),
                        },
                        token=token,
                        timeout=30.0,
                    )
                    if not res.get("ok"):
                        raise RuntimeError(f"sqlite chunk upload rejected: {res}")
                    uploaded_bytes += len(chunk)
                    pos = end_pos
                    cur_mode = "replace_cont"
                _save_sqlite_memo_disk(memo_key, cur_mtime, len(snap_bytes), snap_sha)
                uploaded_files += 1
                continue

            if rem_size == cur_size and abs(rem_mtime - cur_mtime) < 0.002 and len(rem_sig) == 32:
                unchanged += 1
                continue
            if rem_size == cur_size and len(rem_sig) == 32 and _file_prefix_full_sha(fp, cur_size) == rem_sig:
                unchanged += 1
                continue

            start_offset = 0
            initial_mode = "replace"
            if 0 < rem_size < cur_size and len(rem_sig) == 32 and _file_prefix_full_sha(fp, rem_size) == rem_sig:
                start_offset = rem_size
                initial_mode = "append"

            def _stream_file_from(offset_pos: int, first_mode: str) -> tuple[bool, bool]:
                nonlocal uploaded_bytes
                upload_id = secrets.token_hex(6)
                with fp.open("rb") as fh:
                    st_open = os.fstat(fh.fileno())
                    raw_len = int(st_open.st_size)
                    open_mtime = float(st_open.st_mtime)
                    total_len = raw_len
                    # Avoid publishing a half-flushed trailing JSONL line (of any length, including line 1 or >64KB)
                    if rel_path.endswith(".jsonl") and raw_len > 0 and (time.time() - open_mtime) < 5.0:
                        fh.seek(raw_len - 1)
                        if fh.read(1) != b"\n":
                            scan_end = raw_len
                            found_nl = -1
                            while scan_end > 0:
                                step = min(65536, scan_end)
                                scan_start = scan_end - step
                                fh.seek(scan_start)
                                buf = fh.read(step)
                                idx = buf.rfind(b"\n")
                                if idx >= 0:
                                    found_nl = scan_start + idx
                                    break
                                scan_end = scan_start
                            total_len = (found_nl + 1) if found_nl >= 0 else 0
                            open_mtime = max(0.0, open_mtime - 1.0)
                    if offset_pos > total_len:
                        return False, False
                    if offset_pos == total_len:
                        return True, False
                    fh.seek(offset_pos)
                    pos = offset_pos
                    cur_mode = first_mode
                    while pos < total_len:
                        chunk = fh.read(min(_MAX_CHUNK_BYTES, total_len - pos))
                        if not chunk:
                            break
                        end_pos = pos + len(chunk)
                        res = hub_request(
                            hub_url,
                            "/api/edge/mirror-sync",
                            method="POST",
                            payload={
                                "host_id": host_id,
                                "rel_path": rel_path,
                                "upload_id": upload_id,
                                "mode": cur_mode,
                                "offset": pos,
                                "mtime": open_mtime,
                                "is_final": end_pos >= total_len,
                                "data_b64": base64.b64encode(chunk).decode("ascii"),
                            },
                            token=token,
                            timeout=30.0,
                        )
                        if res.get("need_full"):
                            return False, False
                        if not res.get("ok"):
                            raise RuntimeError(f"mirror-sync failed: {res}")
                        uploaded_bytes += len(chunk)
                        pos = end_pos
                        cur_mode = "replace_cont"
                    return pos >= total_len, True

            ok, did_send = _stream_file_from(start_offset, initial_mode)
            if not ok and initial_mode == "append":
                ok, did_send = _stream_file_from(0, "replace")
            if ok:
                if did_send:
                    uploaded_files += 1
                else:
                    unchanged += 1
            else:
                failed_files += 1
        except Exception:
            failed_files += 1

    pruned_files = 0
    blocked_prefixes: set[str] = set()
    if not _STOP_EVENT.is_set():
        effective_local_keys = set(local_files.keys()) - empty_sqlite_prune
        raw_stale = sorted(set(remote_manifest.keys()) - effective_local_keys)
        # Per-tool-prefix circuit breaker: never mass-wipe >=5 mirrored transcripts of a tool if 0 local transcripts were found for it
        for pfx in ("antigravity/", "claude/", "codex/"):
            rem_pfx_n = sum(1 for k in remote_manifest if k.startswith(pfx) and k.endswith(".jsonl"))
            loc_pfx_n = sum(1 for k in effective_local_keys if k.startswith(pfx) and k.endswith(".jsonl"))
            if rem_pfx_n >= 5 and loc_pfx_n == 0:
                blocked_prefixes.add(pfx)
        rem_jsonl_total = sum(1 for k in remote_manifest if k.endswith(".jsonl"))
        loc_jsonl_total = sum(1 for k in effective_local_keys if k.endswith(".jsonl"))
        mass_wipe_blocked = rem_jsonl_total >= 5 and loc_jsonl_total == 0
        all_skip_prefixes = bad_prefixes | blocked_prefixes
        safe_stale = [
            r
            for r in raw_stale
            if (r in empty_sqlite_prune and not any(r.startswith(bp) for bp in bad_prefixes))
            or (not mass_wipe_blocked and not any(r.startswith(bp) for bp in all_skip_prefixes))
        ]
        if safe_stale:
            try:
                prune_res = hub_request(
                    hub_url,
                    "/api/edge/mirror-prune",
                    method="POST",
                    payload={"host_id": host_id, "rel_paths": safe_stale},
                    token=token,
                    timeout=20.0,
                )
                pruned_files = int(prune_res.get("pruned") or 0)
            except Exception:
                pass

    out_stats: dict[str, Any] = {
        "files_checked": checked,
        "files_uploaded": uploaded_files,
        "unchanged": unchanged,
        "bytes_uploaded": uploaded_bytes,
    }
    if bad_prefixes:
        out_stats["degraded_prefixes"] = sorted(bad_prefixes)
    if blocked_prefixes:
        out_stats["mass_wipe_blocked_prefixes"] = sorted(blocked_prefixes)
    if pruned_files:
        out_stats["files_pruned"] = pruned_files
    if failed_files:
        out_stats["failed_files"] = failed_files
    return out_stats


def sync_local_recall_with_hub(
    hub_url: str,
    host_id: str,
    *,
    token: str = "",
    recall_db: str = "",
) -> dict[str, Any]:
    recall_py = RECALL_DIR / "recall.py"
    if not recall_py.is_file():
        return {"skipped": "recall_py_not_found"}

    if str(RECALL_DIR) not in sys.path:
        sys.path.insert(0, str(RECALL_DIR))
    import recall  # type: ignore

    target_db = os.path.expanduser(recall_db or recall.DEFAULT_DB)
    res = recall.run_sync(
        target_db,
        force=False,
        quiet=True,
        agent_mode=True,
        hub_url=hub_url,
        host_id=host_id,
        hub_token=token,
    )
    return {
        "db_path": target_db,
        "total_messages": res.get("total_messages", 0),
        "total_conversations": res.get("total_conversations", 0),
        "nas_hub": res.get("nas_hub", {}),
    }


def run_edge_cycle(
    hub_url: str,
    host_id: str,
    *,
    host_name: str = "",
    token: str = "",
    recall_db: str = "",
    skip_recall: bool = False,
    ag_dirs: list[Path] | None = None,
    claude_dir: Path | None = None,
    codex_dir: Path | None = None,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    t_map, bad_prefixes = _discover_local_transcripts_with_health(
        ag_dirs=ag_dirs,
        claude_dir=claude_dir,
        codex_dir=codex_dir,
    )
    try:
        hb: dict[str, Any] = push_heartbeat(hub_url, host_id, host_name=host_name, token=token, transcript_map=t_map)
    except Exception as exc:
        hb = {"ok": False, "error": str(exc)[:240]}
    try:
        mirror: dict[str, Any] = sync_transcripts_to_hub(
            hub_url,
            host_id,
            token=token,
            transcript_map=t_map,
            degraded_prefixes=bad_prefixes,
        )
    except Exception as exc:
        mirror = {
            "ok": False,
            "error": str(exc)[:240],
            "files_checked": len(t_map),
            "files_uploaded": 0,
            "unchanged": 0,
            "bytes_uploaded": 0,
        }
    try:
        recall_res: dict[str, Any] = (
            {"skipped": "disabled"}
            if skip_recall
            else sync_local_recall_with_hub(hub_url, host_id, token=token, recall_db=recall_db)
        )
    except Exception as exc:
        recall_res = {"ok": False, "error": str(exc)[:240]}
    nas_hub_info = recall_res.get("nas_hub") if isinstance(recall_res.get("nas_hub"), dict) else {}
    cycle_ok = (
        bool(hb.get("ok", True))
        and ("error" not in mirror)
        and int(mirror.get("failed_files") or 0) == 0
        and ("error" not in recall_res)
        and ("error" not in nas_hub_info)
    )
    return {
        "ok": cycle_ok,
        "host_id": host_id,
        "hub_url": hub_url,
        "heartbeat": hb,
        "mirror": mirror,
        "recall": recall_res,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
    }


def main() -> int:
    _install_signal_handlers()
    cfg = load_edge_config()
    ap = argparse.ArgumentParser(description="SymHost 跨平台边缘节点同步守护（PC / Mac -> NAS Hub）")
    ap.add_argument(
        "--hub",
        default=os.environ.get("SYMHOST_HUB_URL") or cfg.get("hub_url") or "http://127.0.0.1:8880",
        help="NAS Hub 地址（通过 --hub、环境变量 SYMHOST_HUB_URL 或 ~/.config/symhost/edge.json 配置，默认 http://127.0.0.1:8880）",
    )
    ap.add_argument("--host-id", default="", help="当前节点唯一标识（如 pc / mac，默认取配置或本机主机名）")
    ap.add_argument("--name", default=cfg.get("host_name", ""), help="在总控台显示的节点名称（可选）")
    ap.add_argument(
        "--token",
        default=os.environ.get("SYMHOST_EDGE_TOKEN") or os.environ.get("AITOWN_EDGE_TOKEN") or cfg.get("token", ""),
        help="可选局域网鉴权令牌",
    )
    ap.add_argument("--recall-db", default="", help="自定义本地 recall.db 路径（可选）")
    ap.add_argument("--log-file", default="", help="可选轮转日志文件路径（单文件上限 2MB）")
    ap.add_argument("--no-recall", action="store_true", help="仅同步硬件心跳与会话原档，跳过 chat-recall 同步")
    ap.add_argument("--once", action="store_true", help="单次执行完即退出（默认若未加 --daemon 则执行单次）")
    ap.add_argument("--daemon", action="store_true", help="后台循环持续同步")
    ap.add_argument("--interval", type=int, default=30, help="守护模式同步间隔秒数（默认 30s）")
    args = ap.parse_args()

    def _safe_write(text: str, *, err: bool = False) -> None:
        target_stream = sys.stderr if err else sys.stdout
        if target_stream is not None:
            try:
                target_stream.write(text + ("\n" if not text.endswith("\n") else ""))
                target_stream.flush()
            except Exception:
                pass

    host_id = sanitize_host_id(args.host_id)
    if not _HOST_ID_RE.match(host_id):
        _append_bounded_log(args.log_file, f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] 非法 host-id: {host_id}")
        _safe_write(f"非法 host-id: {host_id}", err=True)
        return 1

    if not args.daemon:
        with single_instance_lock(host_id=host_id) as got_lock:
            if not got_lock:
                msg = json.dumps({"ok": True, "skipped": "another_edge_sync_running"}, ensure_ascii=False)
                _safe_write(msg)
                _append_bounded_log(args.log_file, f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}")
                return 0
            _sample_watch()
            res = run_edge_cycle(
                args.hub,
                host_id,
                host_name=args.name,
                token=args.token,
                recall_db=args.recall_db,
                skip_recall=args.no_recall,
            )
            m = res["mirror"]
            summary_line = (
                f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] ok={res['ok']} ({res['elapsed_ms']}ms) "
                f"uploaded={m.get('files_uploaded', 0)}/{m.get('files_checked', 0)} ({m.get('bytes_uploaded', 0)}B)"
            )
            if not res["ok"]:
                summary_line += f" detail={json.dumps({'hb': res['heartbeat'], 'mirror': m, 'recall': res['recall']}, ensure_ascii=False)}"
            _append_bounded_log(args.log_file, summary_line)
            _safe_write(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1

    with single_instance_lock(host_id=host_id) as got_lock:
        if not got_lock:
            _safe_write("[edge_sync] 已有另一个守护实例在运行，退出当前重复进程。", err=True)
            return 0
        threading.Thread(target=_watch_loop, daemon=True).start()
        interval = max(5, int(args.interval))
        start_msg = f"[edge_sync] 已启动守护同步: host_id={host_id} -> {args.hub} (每 {interval}s)"
        _safe_write(start_msg)
        _append_bounded_log(args.log_file, f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {start_msg}")
        while not _STOP_EVENT.is_set():
            try:
                res = run_edge_cycle(
                    args.hub,
                    host_id,
                    host_name=args.name,
                    token=args.token,
                    recall_db=args.recall_db,
                    skip_recall=args.no_recall,
                )
                m = res["mirror"]
                line = (
                    f"[{time.strftime('%H:%M:%S')}] ok={res['ok']} ({res['elapsed_ms']}ms) "
                    f"uploaded={m.get('files_uploaded', 0)}/{m.get('files_checked', 0)} ({m.get('bytes_uploaded', 0)}B)"
                )
                _safe_write(line)
                _append_bounded_log(args.log_file, f"[{time.strftime('%Y-%m-%d')} {line[1:]}")
            except KeyboardInterrupt:
                break
            except Exception as exc:
                err_line = f"[{time.strftime('%H:%M:%S')}] sync warning: {exc}"
                _append_bounded_log(args.log_file, f"[{time.strftime('%Y-%m-%d')} {err_line[1:]}")
                _safe_write(err_line, err=True)
            if _STOP_EVENT.wait(timeout=interval):
                break
    return 0


if __name__ == "__main__":
    sys.exit(main())
