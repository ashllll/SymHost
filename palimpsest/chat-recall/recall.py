#!/usr/bin/env python3
"""
chat-recall: 零外部依赖的本地全端 AI 对话与记忆 SQLite FTS5 毫秒级检索引擎。

单机开箱直扫四大原生数据源（支持环境变量覆盖目录）：
  1. antigravity  — ~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl
                    + conversation_summaries.db（标题/时间元数据与无 transcript 旧会话兜底）
  2. claude_code  — ~/.claude/projects/**/*.jsonl（提取 user/assistant 纯净对话，剔除 tool_use/tool_result 与 isMeta 注入）
  3. codex        — ~/.codex/sessions/**/*.jsonl（提取 user/assistant 对话，剔除函数调用、reasoning 与指令包装）
  4. memory_md    — ~/.claude/projects/*/memory/*.md、~/.agents/memory/*.md 及 CHAT_RECALL_MEMORY_DIRS

可选扩展数据源（按环境变量按需启用）：
  5. metabot       — ~/.metabot/{sessions.db,activity.db} 及 CHAT_RECALL_METABOT_JSONL
  6. claude_export — CHAT_RECALL_CLAUDE_EXPORT_JSON 指定的 Claude 网页导出 conversations.json
  7. palimpsest    — CHAT_RECALL_PALIMPSEST_DSN (PostgreSQL) 或 CHAT_RECALL_PALIMPSEST_JSONL

中日英混合检索方案：
  SQLite FTS5 (unicode61) + 预处理 CJK Bigram 索引列 + 原文子串二次精校。
  - 英文/数字保留完整词元与符号切分词元（大小写不敏感）
  - 连续汉字展开为双字 Bigram（短词兼顾单字），支持任意中日英子串毫秒级倒排命中且零误报
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

try:
    import fcntl as _fcntl
except ImportError:
    _fcntl = None  # type: ignore[assignment]
try:
    import msvcrt as _msvcrt
except ImportError:
    _msvcrt = None  # type: ignore[assignment]

DEFAULT_DB = os.environ.get("CHAT_RECALL_DB") or os.path.expanduser(
    "~/.local/share/chat-recall/recall.db"
)

EMPTY_DB_HUMAN_GUIDE = (
    "尚未在 ~/.gemini / ~/.claude / ~/.codex 发现本地对话记录，"
    "开启任意一段 AI 对话后再运行 recall sync 即可检索。"
)

# 匹配连续 CJK 汉字或连续英文/数字/下划线/点/连字符词
_TOKEN_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]+|[A-Za-z0-9_.\-]+")
_CJK_RE = re.compile(r"^[\u4e00-\u9fff\u3400-\u4dbf]+$")

# 清理各端系统注入包装标签，保留纯净对话原话
_AG_TAG_STRIP_RE = re.compile(
    r"</?(?:USER_REQUEST|ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)[^>]*>"
)
_XML_NOISE_BLOCK_RE = re.compile(
    r"<(?:system-reminder|task-notification|environment_context|INSTRUCTIONS|"
    r"permissions instructions|recommended_plugins|command-name|command-message|"
    r"command-args|local-command-stdout)>.*?"
    r"</(?:system-reminder|task-notification|environment_context|INSTRUCTIONS|"
    r"permissions instructions|recommended_plugins|command-name|command-message|"
    r"command-args|local-command-stdout)>",
    re.DOTALL | re.IGNORECASE,
)
_FILE_ATTACHMENT_HINT_RE = re.compile(
    r"\n*\[(?:Image|File) saved at: [^\]]+\]\s*(?:Please use the Read tool[^\n]*)?",
    re.IGNORECASE,
)
_CLAUDE_AGENT_FILE_RE = re.compile(r"^agent-[A-Za-z0-9_-]+\.jsonl(?:\..*)?$")
_CODEX_UUID_TAIL_RE = re.compile(
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$"
)
_FTS_SCHEMA_KEY = "__schema:fts_ver"
_FTS_SCHEMA_VER = 2
_INPROC_DB_LOCKS_GUARD = threading.Lock()
_INPROC_DB_LOCKS: dict[str, threading.RLock] = {}

_EXCLUDED_PATH_PARTS = {
    "node_modules",
    ".git",
    "secrets",
    "secret",
    "credentials",
    "subagents",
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
_SENSITIVE_EXACT_FILENAMES = {"auth.json", "auth.jsonl", "tokens.json", "tokens.jsonl", "oauth.json"}
_TOOL_BLOCK_TYPES = {
    "tool_use",
    "tool_result",
    "function_call",
    "function_call_output",
    "custom_tool_call",
    "custom_tool_call_output",
}
_PRIVATE_BLOCK_TYPES = {"thinking", "reasoning", "redacted_thinking"}
_SKIP_TEXT_PREFIXES = (
    "# AGENTS.md instructions",
    "# CLAUDE.md instructions",
    "[Request interrupted by user]",
    "[Your previous response had no visible output.",
)

# 合理 Unix 秒级时间戳上界（约公元 3000-01-01），防止超大畸形数字触发 datetime 越界崩溃
_MAX_SAFE_EPOCH_SECONDS = 32503680000.0


def _safe_int(val: Any, default: int = 0) -> int:
    """安全整数转换，防止畸形非数字字段（如 'abc'、dict、list、bool）抛出异常。"""
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val) if math.isfinite(val) else default
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return default
        try:
            return int(s)
        except (ValueError, OverflowError):
            try:
                f = float(s)
                return int(f) if math.isfinite(f) else default
            except (ValueError, OverflowError):
                return default
    return default


def _env_path(var_name: str, default_rel_home: str) -> str:
    val = os.environ.get(var_name, "").strip()
    if val:
        return os.path.expanduser(val)
    return os.path.expanduser(default_rel_home)


def _is_safe_log_path(path: Path) -> bool:
    lower_parts = {p.lower() for p in path.parts}
    if lower_parts & _EXCLUDED_PATH_PARTS:
        return False
    fname = path.name.lower()
    if fname in _SENSITIVE_EXACT_FILENAMES:
        return False
    return not any(tok in fname for tok in _SENSITIVE_FILENAME_TOKENS)


def _ro_sqlite_uri(path_str: str) -> str:
    return Path(path_str).resolve().as_uri() + "?mode=ro"


def _is_tty(stream: Any) -> bool:
    return bool(stream is not None and hasattr(stream, "isatty") and stream.isatty())


def _safe_out(msg: str = "", *, err: bool = False) -> None:
    target = sys.stderr if err else sys.stdout
    if target is not None:
        try:
            print(msg, file=target)
        except Exception:
            pass


def _connect_ro_sqlite(path_str: str, timeout: float = 10.0) -> sqlite3.Connection:
    """Open SQLite read-only, falling back to immutable=1 ONLY when DB resides on a genuinely read-only mount."""
    db_file = Path(path_str).resolve()
    base_uri = db_file.as_uri()
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(base_uri + "?mode=ro", uri=True, timeout=timeout)
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
        return conn
    except sqlite3.OperationalError as exc:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        msg = str(exc).lower()
        # NEVER fall back to immutable=1 on SQLITE_BUSY/locked or on a writable directory (would ignore -wal and risk corruption)
        if "locked" in msg or "busy" in msg or os.access(db_file.parent, os.W_OK):
            raise
        conn2 = sqlite3.connect(base_uri + "?mode=ro&immutable=1", uri=True, timeout=timeout)
        try:
            conn2.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
            return conn2
        except sqlite3.Error:
            conn2.close()
            raise


@contextmanager
def _acquire_db_sync_lock(db_path: str, timeout_sec: float = 30.0) -> Iterator[None]:
    """Serialize multi-thread and multi-process writers on db_path to protect contentless FTS5 integrity."""
    abs_db = os.path.normcase(os.path.abspath(db_path))
    with _INPROC_DB_LOCKS_GUARD:
        tlock = _INPROC_DB_LOCKS.get(abs_db)
        if tlock is None:
            tlock = threading.RLock()
            _INPROC_DB_LOCKS[abs_db] = tlock

    lock_fp = Path(os.path.abspath(db_path) + ".lock")
    with tlock:
        fh = None
        try:
            lock_fp.parent.mkdir(parents=True, exist_ok=True)
            fh = lock_fp.open("a+")
        except OSError:
            fh = None
        acquired_os = False
        if fh is not None:
            deadline = time.monotonic() + timeout_sec
            while True:
                try:
                    if _fcntl is not None:
                        _fcntl.flock(fh.fileno(), _fcntl.LOCK_EX | _fcntl.LOCK_NB)
                        acquired_os = True
                        break
                    elif _msvcrt is not None:
                        fh.seek(0)
                        _msvcrt.locking(fh.fileno(), _msvcrt.LK_NBLCK, 1)
                        acquired_os = True
                        break
                    else:
                        break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out waiting for chat-recall write lock: {lock_fp}")
                    time.sleep(0.05)
        try:
            yield
        finally:
            if fh is not None:
                if acquired_os:
                    try:
                        if _fcntl is not None:
                            _fcntl.flock(fh.fileno(), _fcntl.LOCK_UN)
                        elif _msvcrt is not None:
                            fh.seek(0)
                            _msvcrt.locking(fh.fileno(), _msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                try:
                    fh.close()
                except OSError:
                    pass


@contextmanager
def _write_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Execute a write block inside an explicit BEGIN IMMEDIATE transaction (no deferred read-before-lock races)."""
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise


def _safe_rglob(root: Path, pattern: str) -> list[Path]:
    """容错递归扫描目录，遇到无权限子目录或损坏符号链接自动跳过。"""
    results: list[Path] = []
    try:
        if not root.is_dir():
            return results
    except OSError:
        return results
    try:
        for p in root.rglob(pattern):
            try:
                if p.is_file():
                    results.append(p)
            except OSError:
                continue
    except OSError:
        pass
    return sorted(results)


def cjk_index_text(text: str) -> str:
    """将文本转为适合 SQLite FTS5 unicode61 的 CJK Bigram + 英文词元串。"""
    if not text:
        return ""
    tokens: list[str] = []
    for m in _TOKEN_RE.finditer(text):
        seg = m.group(0)
        if _CJK_RE.match(seg):
            n = len(seg)
            if n == 1:
                tokens.append(seg)
            else:
                for i in range(n - 1):
                    tokens.append(seg[i : i + 2])
                for ch in seg:
                    tokens.append(ch)
        else:
            low = seg.lower()
            alnum_parts = [sub for sub in re.split(r"[.\-_]+", low) if sub]
            if not alnum_parts:
                continue
            tokens.append(low)
            if len(alnum_parts) > 1 or alnum_parts[0] != low:
                for sub in alnum_parts:
                    if sub != low:
                        tokens.append(sub)
    return " ".join(tokens)


def build_fts_query(raw_query: str) -> tuple[str, list[str]]:
    """
    将自然语言查询词转为 FTS5 MATCH 表达式，并返回用于精准原文二次校验的词条列表。
    空格分隔的多词按 AND 组合。
    """
    parts = [p.strip() for p in re.split(r"\s+", raw_query.strip()) if p.strip()]
    if not parts:
        return "", []
    fts_clauses: list[str] = []
    exact_terms: list[str] = []
    for part in parts:
        exact_terms.append(part)
        sub_tokens: list[str] = []
        for m in _TOKEN_RE.finditer(part):
            seg = m.group(0)
            if _CJK_RE.match(seg):
                n = len(seg)
                if n == 1:
                    sub_tokens.append(f'"{seg}"')
                else:
                    bigrams = [seg[i : i + 2] for i in range(n - 1)]
                    sub_tokens.append('"' + " ".join(bigrams) + '"')
            else:
                clean = seg.lower().replace('"', "")
                alnum_parts = [s for s in re.split(r"[.\-_]+", clean) if s]
                if len(alnum_parts) == 1:
                    sub_tokens.append(f'"{alnum_parts[0]}"')
                elif len(alnum_parts) > 1:
                    sub_tokens.append('"' + " ".join(alnum_parts) + '"')
        if sub_tokens:
            fts_clauses.append(" AND ".join(sub_tokens))
    return " AND ".join(fts_clauses), exact_terms


_ISO_FRAC_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})\.(\d+)(.*)$")
_COMPACT_TZ_RE = re.compile(r"([+-]\d{2})(\d{2})$")


def _normalize_iso_py39(raw: str) -> str:
    s = raw.strip()
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    else:
        s = _COMPACT_TZ_RE.sub(r"\1:\2", s)
    m = _ISO_FRAC_RE.match(s)
    if m:
        head, frac, tz_tail = m.group(1), m.group(2), m.group(3)
        s = f"{head}.{frac[:6].ljust(6, '0')}{tz_tail}"
    return s


def normalize_iso(ts: Any) -> str:
    """统一时间戳为本地时区 YYYY-MM-DD HH:MM:SS，兼容秒/毫秒/微秒/纳秒与 Python 3.9，防御越界值。"""
    if ts is None or ts == "" or isinstance(ts, (bool, dict, list)):
        return ""
    if isinstance(ts, (int, float)):
        try:
            val = float(ts)
            if not math.isfinite(val) or val <= 0:
                return ""
            if val > 1e17:
                val /= 1e9
            elif val > 1e14:
                val /= 1e6
            elif val > 1e11:
                val /= 1e3
            if val <= 0 or val > _MAX_SAFE_EPOCH_SECONDS:
                return ""
            return datetime.fromtimestamp(val).strftime("%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError, OSError, OverflowError):
            return ""

    s = str(ts).strip()
    if not s or s.startswith("0001-"):
        return ""
    if re.fullmatch(r"[+-]?\d+(?:\.\d+)?", s):
        try:
            return normalize_iso(float(s))
        except (ValueError, OverflowError):
            return ""
    try:
        s_clean = _normalize_iso_py39(s)
        dt = datetime.fromisoformat(s_clean)
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError, OSError, OverflowError):
        return s[:19].replace("T", " ") if len(s) >= 10 and s[:4].isdigit() else ""


def clean_dialogue_text(text: str) -> str:
    """剥离系统注入 XML 块与附件读取提示，保留纯净可见对话文本。"""
    if not isinstance(text, str) or not text:
        return ""
    cleaned = _XML_NOISE_BLOCK_RE.sub("", text)
    cleaned = _FILE_ATTACHMENT_HINT_RE.sub("", cleaned)
    cleaned = cleaned.replace("\x00", "")
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    if not cleaned:
        return ""
    for prefix in _SKIP_TEXT_PREFIXES:
        if cleaned.startswith(prefix):
            return ""
    return cleaned


def extract_content_text(content: Any) -> tuple[str, bool]:
    """
    从字符串或消息块数组中提取人类/助手可见文本。
    返回 (clean_text, only_tool_or_private)。
    """
    if content is None:
        return "", False
    if isinstance(content, str):
        return clean_dialogue_text(content), False
    if isinstance(content, dict):
        btype = str(content.get("type") or "")
        if btype in _TOOL_BLOCK_TYPES or btype in _PRIVATE_BLOCK_TYPES:
            return "", True
        raw = content.get("text") or content.get("content") or content.get("message") or ""
        if isinstance(raw, str):
            return clean_dialogue_text(raw), False
        return "", False
    if isinstance(content, list):
        parts: list[str] = []
        saw_non_text = False
        for blk in content:
            if isinstance(blk, str):
                cleaned = clean_dialogue_text(blk)
                if cleaned:
                    parts.append(cleaned)
                continue
            if not isinstance(blk, dict):
                continue
            btype = str(blk.get("type") or "")
            if btype in _TOOL_BLOCK_TYPES or btype in _PRIVATE_BLOCK_TYPES:
                saw_non_text = True
                continue
            if btype in {"text", "input_text", "output_text", ""}:
                raw = blk.get("text")
                if raw is None:
                    raw = blk.get("content")
                if isinstance(raw, str):
                    cleaned = clean_dialogue_text(raw)
                    if cleaned:
                        parts.append(cleaned)
        joined = "\n\n".join(parts).strip()
        return joined, (not joined and saw_non_text)
    return "", False


def _rebuild_fts_locked(conn: sqlite3.Connection) -> None:
    """Atomically rebuild contentless FTS5 table from `messages` (caller must hold _write_tx)."""
    conn.execute("DROP TABLE IF EXISTS messages_fts")
    conn.execute(
        """
        CREATE VIRTUAL TABLE messages_fts USING fts5(
            search_text,
            title_search,
            content='',
            tokenize='unicode61 remove_diacritics 2'
        )
        """
    )
    cur = conn.cursor()
    for row_id, content, title in conn.execute("SELECT id, content, title FROM messages ORDER BY id ASC"):
        cur.execute(
            "INSERT INTO messages_fts(rowid, search_text, title_search) VALUES (?, ?, ?)",
            (row_id, cjk_index_text(str(content or "")), cjk_index_text(str(title or ""))),
        )
    mark_synced(conn, _FTS_SCHEMA_KEY, time.time(), _FTS_SCHEMA_VER)


def init_db(db_path: str) -> sqlite3.Connection:
    parent = os.path.dirname(os.path.abspath(db_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30.0, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA temp_store=MEMORY")
    with _write_tx(conn):
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sync_state (
                source_key TEXT PRIMARY KEY,
                mtime REAL NOT NULL,
                size INTEGER NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT NOT NULL,
                conv_id TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                role TEXT NOT NULL,
                step_index INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL,
                source_key TEXT NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_source_key ON messages(source_key)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(source, conv_id, step_index)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_created ON messages(created_at DESC)")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS hub_push_state (
                hub_url TEXT NOT NULL,
                source_key TEXT NOT NULL,
                mtime REAL NOT NULL,
                size INTEGER NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (hub_url, source_key)
            )
            """
        )
        conn.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
                search_text,
                title_search,
                content='',
                tokenize='unicode61 remove_diacritics 2'
            )
            """
        )
        ver_row = conn.execute(
            "SELECT size FROM sync_state WHERE source_key = ?", (_FTS_SCHEMA_KEY,)
        ).fetchone()
        if not ver_row or int(ver_row[0]) != _FTS_SCHEMA_VER:
            _rebuild_fts_locked(conn)
    return conn


def delete_by_source_key(conn: sqlite3.Connection, source_key: str) -> int:
    rows = conn.execute(
        "SELECT id, content, title FROM messages WHERE source_key = ?", (source_key,)
    ).fetchall()
    if not rows:
        return 0
    for row_id, content, title in rows:
        conn.execute(
            "INSERT INTO messages_fts(messages_fts, rowid, search_text, title_search) "
            "VALUES('delete', ?, ?, ?)",
            (row_id, cjk_index_text(content), cjk_index_text(title)),
        )
    conn.execute("DELETE FROM messages WHERE source_key = ?", (source_key,))
    return len(rows)


def insert_messages(conn: sqlite3.Connection, records: list[tuple]) -> int:
    """records: list of (source, conv_id, title, role, step_index, created_at, content, source_key)"""
    if not records:
        return 0
    cur = conn.cursor()
    count = 0
    for rec in records:
        source, conv_id, title, role, step_index, created_at, content, source_key = rec
        if not isinstance(content, str):
            continue
        content = content.strip()
        if not content:
            continue
        safe_title = str(title or "")
        cur.execute(
            """
            INSERT INTO messages(source, conv_id, title, role, step_index, created_at, content, source_key)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(source),
                str(conv_id),
                safe_title,
                str(role),
                _safe_int(step_index, 0),
                str(created_at or ""),
                content,
                str(source_key),
            ),
        )
        row_id = cur.lastrowid
        cur.execute(
            "INSERT INTO messages_fts(rowid, search_text, title_search) VALUES (?, ?, ?)",
            (row_id, cjk_index_text(content), cjk_index_text(safe_title)),
        )
        count += 1
    return count


def need_sync(
    conn: sqlite3.Connection, source_key: str, mtime: float, size: int, force: bool
) -> bool:
    if force:
        return True
    row = conn.execute(
        "SELECT mtime, size FROM sync_state WHERE source_key = ?", (source_key,)
    ).fetchone()
    if not row:
        return True
    return abs(row[0] - mtime) > 1e-6 or row[1] != size


def mark_synced(conn: sqlite3.Connection, source_key: str, mtime: float, size: int) -> None:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        """
        INSERT INTO sync_state(source_key, mtime, size, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(source_key) DO UPDATE SET
            mtime=excluded.mtime,
            size=excluded.size,
            updated_at=excluded.updated_at
        """,
        (source_key, mtime, size, now),
    )


def prune_removed_keys(
    conn: sqlite3.Connection, prefix: str, active_keys: set[str]
) -> int:
    existing = [
        row[0]
        for row in conn.execute(
            "SELECT source_key FROM sync_state WHERE source_key LIKE ?", (f"{prefix}%",)
        ).fetchall()
    ]
    removed = 0
    for key in existing:
        if key not in active_keys:
            delete_by_source_key(conn, key)
            conn.execute("DELETE FROM sync_state WHERE source_key = ?", (key,))
            removed += 1
    return removed


# ---------------------------------------------------------------------------
# 1. Antigravity 原生增量采集器
# ---------------------------------------------------------------------------


def _load_ag_titles(summaries_db: str) -> dict[str, tuple[str, str]]:
    titles: dict[str, tuple[str, str]] = {}
    try:
        if not os.path.exists(summaries_db):
            return titles
        with closing(_connect_ro_sqlite(summaries_db, timeout=5.0)) as ro:
            for cid, title, lmt in ro.execute(
                "SELECT conversation_id, title, last_modified_time FROM conversation_summaries"
            ):
                if cid:
                    titles[str(cid)] = (str(title or ""), normalize_iso(lmt))
    except Exception:
        pass
    return titles


def _clean_ag_user_content(text: str) -> str:
    if "<ADDITIONAL_METADATA>" in text:
        text = text.split("<ADDITIONAL_METADATA>", 1)[0]
    if "<USER_SETTINGS_CHANGE>" in text:
        text = text.split("<USER_SETTINGS_CHANGE>", 1)[0]
    text = _AG_TAG_STRIP_RE.sub("", text).strip()
    return clean_dialogue_text(text)


def _discover_ag_homes() -> list[str]:
    """发现本机 Antigravity 与 Orca agy-sessions 目录（显式设置环境变量时仅使用显式路径以保障测试隔离）。"""
    explicit = (
        os.environ.get("CHAT_RECALL_ANTIGRAVITY_HOME", "").strip()
        or os.environ.get("CHAT_RECALL_ANTIGRAVITY_BRAIN_DIR", "").strip()
    )
    homes: list[str] = []
    if explicit:
        for part in explicit.split(os.pathsep):
            p = part.strip()
            if not p:
                continue
            exp = os.path.expanduser(p)
            homes.append(exp)
            # 若指向 Orca agy-sessions 根目录，自动展开包含 brain 的会话子目录
            try:
                if os.path.isdir(exp):
                    for child in sorted(os.listdir(exp)):
                        sub = os.path.join(exp, child)
                        if os.path.isdir(os.path.join(sub, "brain")):
                            homes.append(sub)
            except OSError:
                pass
    else:
        homes.append(os.path.expanduser("~/.gemini/antigravity"))
        homes.append(os.path.expanduser("~/.gemini/antigravity-cli"))
        orca_roots: list[str] = []
        appdata = os.environ.get("APPDATA", "").strip()
        if appdata:
            orca_roots.append(os.path.join(appdata, "orca", "agy-sessions"))
        orca_roots.extend(
            [
                os.path.expanduser("~/AppData/Roaming/orca/agy-sessions"),
                os.path.expanduser("~/Library/Application Support/orca/agy-sessions"),
                os.path.expanduser("~/.config/orca/agy-sessions"),
            ]
        )
        for orca_root in orca_roots:
            try:
                if not os.path.isdir(orca_root):
                    continue
                for sess in sorted(os.listdir(orca_root)):
                    sub = os.path.join(orca_root, sess)
                    if os.path.isdir(os.path.join(sub, "brain")):
                        homes.append(sub)
            except OSError:
                continue

    unique: list[str] = []
    seen: set[str] = set()
    for h in homes:
        try:
            real = os.path.realpath(h)
        except OSError:
            real = h
        if real not in seen:
            seen.add(real)
            unique.append(h)
    return unique


def sync_antigravity(conn: sqlite3.Connection, force: bool = False) -> dict:
    ag_homes = _discover_ag_homes()

    stats = {"files_checked": 0, "files_updated": 0, "msgs_added": 0}
    titles: dict[str, tuple[str, str]] = {}
    summaries_dbs: list[str] = []
    for ag_home in ag_homes:
        sdb = os.path.join(ag_home, "conversation_summaries.db")
        if os.path.exists(sdb):
            summaries_dbs.append(sdb)
            for k, v in _load_ag_titles(sdb).items():
                if k not in titles or (v[0] and not titles[k][0]):
                    titles[k] = v

    indexed_conv_ids: set[str] = set()
    active_keys: set[str] = set()

    # 若同一 conv_id 出现在多个目录，选取文件最大（或最新）的一份转录为准
    conv_best_file: dict[str, tuple[str, os.stat_result]] = {}
    for ag_home in ag_homes:
        brain_dir = os.path.join(ag_home, "brain")
        if os.path.isdir(os.path.join(ag_home, ".system_generated")) or (
            not os.path.isdir(brain_dir) and os.path.basename(ag_home.rstrip("/\\")) == "brain"
        ):
            brain_dir = ag_home
        brain_glob = os.path.join(brain_dir, "*", ".system_generated", "logs", "transcript.jsonl")
        try:
            paths = sorted(glob.glob(brain_glob))
        except OSError:
            continue
        for path in paths:
            p_obj = Path(path)
            if len(p_obj.parts) < 4:
                continue
            conv_id = p_obj.parts[-4]
            try:
                st = os.stat(path)
            except OSError:
                continue
            prev = conv_best_file.get(conv_id)
            if prev is None or (st.st_size, st.st_mtime) > (prev[1].st_size, prev[1].st_mtime):
                conv_best_file[conv_id] = (path, st)

    for conv_id in sorted(conv_best_file.keys()):
        path, st = conv_best_file[conv_id]

        stats["files_checked"] += 1
        indexed_conv_ids.add(conv_id)
        source_key = f"ag:{conv_id}"
        active_keys.add(source_key)
        if not need_sync(conn, source_key, st.st_mtime, st.st_size, force):
            continue

        title, fallback_time = titles.get(conv_id, ("", ""))
        records: list[tuple] = []
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                for line_idx, line in enumerate(f):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    src = obj.get("source")
                    typ = obj.get("type")
                    content = obj.get("content")
                    if not isinstance(content, str) or not content.strip():
                        continue
                    step_idx = _safe_int(obj.get("step_index"), line_idx)
                    created = (
                        normalize_iso(obj.get("created_at") or obj.get("timestamp"))
                        or fallback_time
                    )

                    if src == "USER_EXPLICIT" and typ == "USER_INPUT":
                        clean = _clean_ag_user_content(content)
                        if clean:
                            if not title:
                                title = clean.splitlines()[0][:60]
                            records.append(
                                (
                                    "antigravity",
                                    conv_id,
                                    title,
                                    "user",
                                    step_idx,
                                    created,
                                    clean,
                                    source_key,
                                )
                            )
                    elif src == "MODEL" and typ == "PLANNER_RESPONSE":
                        clean_reply = clean_dialogue_text(content)
                        if clean_reply:
                            records.append(
                                (
                                    "antigravity",
                                    conv_id,
                                    title,
                                    "assistant",
                                    step_idx,
                                    created,
                                    clean_reply,
                                    source_key,
                                )
                            )
        except OSError:
            if not os.path.exists(path):
                active_keys.discard(source_key)
                indexed_conv_ids.discard(conv_id)
            continue

        if title:
            records = [(r[0], r[1], title, r[3], r[4], r[5], r[6], r[7]) for r in records]

        delete_by_source_key(conn, source_key)
        stats["msgs_added"] += insert_messages(conn, records)
        mark_synced(conn, source_key, st.st_mtime, st.st_size)
        stats["files_updated"] += 1

    prune_removed_keys(conn, "ag:", active_keys)

    transcript_conv_ids = set(indexed_conv_ids)
    claimed_fb_cids: set[str] = set()
    active_fb_keys: set[str] = set()
    for db_idx, summaries_db in enumerate(summaries_dbs):
        try:
            summaries_stat = os.stat(summaries_db) if os.path.exists(summaries_db) else None
        except OSError:
            summaries_stat = None
        if summaries_stat is None:
            continue
        source_key = f"ag_fts_fallback:{db_idx}"
        active_fb_keys.add(source_key)
        db_cids: set[str] = set()
        if need_sync(conn, source_key, summaries_stat.st_mtime, summaries_stat.st_size, force):
            records = []
            read_ok = False
            try:
                with closing(_connect_ro_sqlite(summaries_db, timeout=5.0)) as ro:
                    rows = ro.execute(
                        """
                        SELECT conversation_id, chunk_index, title, user_body, agent_body, last_modified_time
                        FROM conversations_fts
                        """
                    ).fetchall()
                read_ok = True
                for cid, chunk_idx, title, u_body, a_body, lmt in rows:
                    if not cid:
                        continue
                    cid_s = str(cid)
                    if cid_s in transcript_conv_ids or cid_s in claimed_fb_cids:
                        continue
                    db_cids.add(cid_s)
                    t_title, t_time = titles.get(cid_s, (str(title or ""), ""))
                    final_title = str(title or t_title or "")
                    created = t_time or normalize_iso(lmt)
                    cidx = _safe_int(chunk_idx, 0) * 2
                    if isinstance(u_body, str) and u_body.strip():
                        records.append(
                            (
                                "antigravity",
                                cid_s,
                                final_title,
                                "user",
                                cidx,
                                created,
                                u_body.strip(),
                                source_key,
                            )
                        )
                    if isinstance(a_body, str) and a_body.strip():
                        records.append(
                            (
                                "antigravity",
                                cid_s,
                                final_title,
                                "assistant",
                                cidx + 1,
                                created,
                                a_body.strip(),
                                source_key,
                            )
                        )
            except Exception:
                read_ok = False
            if read_ok:
                delete_by_source_key(conn, source_key)
                stats["msgs_added"] += insert_messages(conn, records)
                mark_synced(conn, source_key, summaries_stat.st_mtime, summaries_stat.st_size)
                stats["files_updated"] += 1
            else:
                for (existing_cid,) in conn.execute(
                    "SELECT DISTINCT conv_id FROM messages WHERE source_key = ?", (source_key,)
                ):
                    if existing_cid:
                        db_cids.add(str(existing_cid))
        else:
            for (existing_cid,) in conn.execute(
                "SELECT DISTINCT conv_id FROM messages WHERE source_key = ?", (source_key,)
            ):
                if existing_cid:
                    db_cids.add(str(existing_cid))
        claimed_fb_cids.update(db_cids)

    # Clean up legacy pre-0.2 unindexed key "ag_fts_fallback" if present
    delete_by_source_key(conn, "ag_fts_fallback")
    conn.execute("DELETE FROM sync_state WHERE source_key = 'ag_fts_fallback'")
    prune_removed_keys(conn, "ag_fts_fallback:", active_fb_keys)
    return stats


# ---------------------------------------------------------------------------
# 2. Claude Code 原生增量采集器 (~/.claude/projects/**/*.jsonl)
# ---------------------------------------------------------------------------


def sync_claude_code(conn: sqlite3.Connection, force: bool = False) -> dict:
    projects_dir = Path(_env_path("CHAT_RECALL_CLAUDE_PROJECTS_DIR", "~/.claude/projects"))
    stats = {"files_checked": 0, "files_updated": 0, "msgs_added": 0}

    active_keys: set[str] = set()
    for path in _safe_rglob(projects_dir, "*.jsonl"):
        if not _is_safe_log_path(path) or _CLAUDE_AGENT_FILE_RE.match(path.name):
            continue
        try:
            st = path.stat()
            rel = path.relative_to(projects_dir).as_posix()
        except (OSError, ValueError):
            continue

        stats["files_checked"] += 1
        source_key = f"claude_code:{rel}"
        active_keys.add(source_key)
        if not need_sync(conn, source_key, st.st_mtime, st.st_size, force):
            continue

        project_label = path.parent.name.strip("-") or "claude"
        if len(project_label) > 36:
            project_label = project_label[-36:]
        conv_id = path.stem
        first_user_title = ""
        records: list[tuple] = []
        step_idx = 0
        fallback_ts = normalize_iso(st.st_mtime)

        try:
            with path.open("r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    if (
                        obj.get("isMeta") is True
                        or obj.get("isSidechain") is True
                        or obj.get("agentId")
                    ):
                        continue

                    ev_type = str(obj.get("type") or "")
                    msg = obj.get("message")
                    role = str(obj.get("role") or ev_type).lower()
                    content: Any = obj.get("content")
                    if isinstance(msg, dict):
                        role = str(msg.get("role") or role).lower()
                        content = msg.get("content", content)

                    if role not in {"user", "assistant"}:
                        continue
                    text, only_tool = extract_content_text(content)
                    if only_tool or not text:
                        continue

                    sid = obj.get("sessionId") or obj.get("conversationId")
                    if isinstance(sid, str) and sid.strip():
                        conv_id = sid.strip()
                    created = (
                        normalize_iso(obj.get("timestamp") or obj.get("createdAt")) or fallback_ts
                    )

                    if role == "user" and not first_user_title:
                        first_user_title = text.splitlines()[0][:50].strip()

                    records.append(
                        ("claude_code", conv_id, "", role, step_idx, created, text, source_key)
                    )
                    step_idx += 1
        except OSError:
            if not path.exists():
                active_keys.discard(source_key)
            continue

        title = (
            f"[{project_label}] {first_user_title}".strip()
            if first_user_title
            else f"[{project_label}]"
        )
        records = [(r[0], conv_id, title, r[3], r[4], r[5], r[6], r[7]) for r in records]

        delete_by_source_key(conn, source_key)
        stats["msgs_added"] += insert_messages(conn, records)
        mark_synced(conn, source_key, st.st_mtime, st.st_size)
        stats["files_updated"] += 1

    prune_removed_keys(conn, "claude_code:", active_keys)
    return stats


# ---------------------------------------------------------------------------
# 3. Codex CLI 原生增量采集器 (~/.codex/sessions/**/*.jsonl)
# ---------------------------------------------------------------------------


def sync_codex(conn: sqlite3.Connection, force: bool = False) -> dict:
    sessions_dir = Path(_env_path("CHAT_RECALL_CODEX_SESSIONS_DIR", "~/.codex/sessions"))
    stats = {"files_checked": 0, "files_updated": 0, "msgs_added": 0}

    scan_roots: list[tuple[Path, str]] = []
    if (sessions_dir / "sessions").is_dir() or (sessions_dir / "archived_sessions").is_dir():
        if (sessions_dir / "sessions").is_dir():
            scan_roots.append((sessions_dir / "sessions", "codex:"))
        if (sessions_dir / "archived_sessions").is_dir():
            scan_roots.append((sessions_dir / "archived_sessions", "codex:archived/"))
    else:
        scan_roots.append((sessions_dir, "codex:"))
        if sessions_dir.name == "sessions":
            arch_sibling = sessions_dir.parent / "archived_sessions"
            if arch_sibling.is_dir():
                scan_roots.append((arch_sibling, "codex:archived/"))

    active_keys: set[str] = set()
    seen_codex_uuids: set[str] = set()
    for root_dir, key_prefix in scan_roots:
        for path in _safe_rglob(root_dir, "*.jsonl"):
            if not _is_safe_log_path(path):
                continue
            m_uuid = _CODEX_UUID_TAIL_RE.search(path.stem)
            if m_uuid:
                uid_low = m_uuid.group(1).lower()
                if uid_low in seen_codex_uuids:
                    continue
                seen_codex_uuids.add(uid_low)
            try:
                st = path.stat()
                rel = path.relative_to(root_dir).as_posix()
            except (OSError, ValueError):
                continue

            stats["files_checked"] += 1
            source_key = f"{key_prefix}{rel}"
            active_keys.add(source_key)
            if not need_sync(conn, source_key, st.st_mtime, st.st_size, force):
                continue

            conv_id = path.stem
            cwd_label = "codex"
            first_user_title = ""
            raw_turns: list[tuple[str, str, str]] = []
            fallback_ts = normalize_iso(st.st_mtime)

            try:
                with path.open("r", encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        if not isinstance(obj, dict):
                            continue

                        ev_type = str(obj.get("type") or "")
                        payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}

                        if ev_type == "session_meta":
                            sid = payload.get("id") or payload.get("session_id")
                            if isinstance(sid, str) and sid.strip():
                                conv_id = sid.strip()
                            cwd = payload.get("cwd")
                            if isinstance(cwd, str) and cwd.strip():
                                parts_cwd = [p for p in re.split(r"[/\\]+", cwd.strip()) if p]
                                cwd_label = parts_cwd[-1] if parts_cwd else "codex"
                            continue

                        if ev_type in {"turn_context", "reasoning"} or ev_type in _TOOL_BLOCK_TYPES:
                            continue

                        ptype = str(payload.get("type") or "")
                        if ptype in {"reasoning"} or ptype in _TOOL_BLOCK_TYPES:
                            continue

                        role = ""
                        content: Any = None
                        if ev_type == "event_msg":
                            if ptype == "user_message":
                                role = "user"
                                content = payload.get("message", payload.get("content"))
                            elif ptype == "agent_message":
                                role = "assistant"
                                content = payload.get("message", payload.get("content"))
                            elif payload.get("role") in {"user", "assistant"}:
                                role = str(payload["role"])
                                content = payload.get("content", payload.get("message"))
                        elif ev_type == "response_item":
                            if ptype in {"message", ""} and payload.get("role") in {
                                "user",
                                "assistant",
                            }:
                                role = str(payload["role"])
                                content = payload.get("content")
                        elif obj.get("role") in {"user", "assistant"}:
                            role = str(obj["role"])
                            content = obj.get("content", obj.get("message"))

                        if role not in {"user", "assistant"}:
                            continue

                        text, only_tool = extract_content_text(content)
                        if only_tool or not text:
                            continue

                        if raw_turns and raw_turns[-1][0] == role and raw_turns[-1][2] == text:
                            continue

                        created = (
                            normalize_iso(
                                obj.get("timestamp")
                                or payload.get("timestamp")
                                or obj.get("created_at")
                            )
                            or fallback_ts
                        )

                        if role == "user" and not first_user_title:
                            first_user_title = text.splitlines()[0][:50].strip()

                        raw_turns.append((role, created, text))
            except OSError:
                if not path.exists():
                    active_keys.discard(source_key)
                continue

            title = (
                f"[{cwd_label}] {first_user_title}".strip() if first_user_title else f"[{cwd_label}]"
            )
            records = [
                ("codex", conv_id, title, role, idx, created, text, source_key)
                for idx, (role, created, text) in enumerate(raw_turns)
            ]

            delete_by_source_key(conn, source_key)
            stats["msgs_added"] += insert_messages(conn, records)
            mark_synced(conn, source_key, st.st_mtime, st.st_size)
            stats["files_updated"] += 1

    prune_removed_keys(conn, "codex:", active_keys)
    return stats


# ---------------------------------------------------------------------------
# 4. Markdown 记忆库原生自动发现采集器 (memory_md)
# ---------------------------------------------------------------------------


def _discover_memory_md_files() -> list[Path]:
    discovered: dict[str, Path] = {}
    home = Path.home()

    def _add_candidate(p: Path) -> None:
        try:
            if p.is_file() and _is_safe_log_path(p):
                discovered[str(p.resolve())] = p
        except OSError:
            pass

    claude_projects = Path(_env_path("CHAT_RECALL_CLAUDE_PROJECTS_DIR", "~/.claude/projects"))
    try:
        if claude_projects.is_dir():
            for p in sorted(claude_projects.glob("*/memory/*.md")):
                _add_candidate(p)
    except OSError:
        pass

    agents_mem = Path(_env_path("CHAT_RECALL_AGENTS_MEMORY_DIR", str(home / ".agents" / "memory")))
    for p in _safe_rglob(agents_mem, "*.md"):
        _add_candidate(p)

    extra_dirs = os.environ.get("CHAT_RECALL_MEMORY_DIRS", "").strip()
    if extra_dirs:
        for raw_dir in extra_dirs.split(os.pathsep):
            raw_dir = raw_dir.strip()
            if not raw_dir:
                continue
            d = Path(os.path.expanduser(raw_dir))
            try:
                if d.is_file() and d.suffix.lower() == ".md":
                    _add_candidate(d)
                elif d.is_dir():
                    for p in _safe_rglob(d, "*.md"):
                        _add_candidate(p)
            except OSError:
                continue

    return [discovered[k] for k in sorted(discovered)]


def sync_memory_docs(conn: sqlite3.Connection, force: bool = False) -> dict:
    stats = {"files_checked": 0, "files_updated": 0, "msgs_added": 0}
    files = _discover_memory_md_files()
    active_keys: set[str] = set()

    for path in files:
        try:
            resolved = str(path.resolve())
            st = path.stat()
        except OSError:
            continue

        stats["files_checked"] += 1
        digest = hashlib.sha1(resolved.encode("utf-8")).hexdigest()[:10]
        fname = path.name
        parent_tag = path.parent.parent.name if path.parent.name == "memory" else path.parent.name
        parent_tag = parent_tag.strip("-")[-28:] or "memory"
        conv_id = f"{parent_tag}/{fname}" if parent_tag != "memory" else fname
        source_key = f"memory_md:{digest}:{fname}"
        active_keys.add(source_key)

        if not need_sync(conn, source_key, st.st_mtime, st.st_size, force):
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            if not path.exists():
                active_keys.discard(source_key)
            continue
        if not text:
            delete_by_source_key(conn, source_key)
            mark_synced(conn, source_key, st.st_mtime, st.st_size)
            stats["files_updated"] += 1
            continue

        title = conv_id
        for line in text.splitlines()[:12]:
            s = line.strip()
            if s.startswith("# "):
                title = f"{conv_id} | {s[2:].strip()}"
                break
            if s.startswith("name:"):
                title = f"{conv_id} | {s.split(':', 1)[1].strip()}"
                break

        created = normalize_iso(st.st_mtime)
        delete_by_source_key(conn, source_key)
        stats["msgs_added"] += insert_messages(
            conn, [("memory_md", conv_id, title, "doc", 0, created, text, source_key)]
        )
        mark_synced(conn, source_key, st.st_mtime, st.st_size)
        stats["files_updated"] += 1

    prune_removed_keys(conn, "memory_md:", active_keys)
    return stats


# ---------------------------------------------------------------------------
# 5. 可选扩展数据源（MetaBot / Claude Web 导出 / Palimpsest PostgreSQL & JSONL）
# ---------------------------------------------------------------------------


def sync_metabot(conn: sqlite3.Connection, force: bool = False) -> dict:
    metabot_home = _env_path("CHAT_RECALL_METABOT_HOME", "~/.metabot")
    sessions_db = os.path.join(metabot_home, "sessions.db")
    activity_db = os.path.join(metabot_home, "activity.db")
    extra_jsonl = [
        os.path.expanduser(p.strip())
        for p in os.environ.get("CHAT_RECALL_METABOT_JSONL", "").split(os.pathsep)
        if p.strip()
    ]

    stats = {"files_checked": 0, "files_updated": 0, "msgs_added": 0}
    active_keys: set[str] = set()

    sess_exists = os.path.exists(sessions_db)
    try:
        sess_stat = os.stat(sessions_db) if sess_exists else None
    except OSError:
        sess_stat = None
        if sess_exists:
            active_keys.add("metabot:sessions.db")

    if sess_stat is not None:
        stats["files_checked"] += 1
        source_key = "metabot:sessions.db"
        active_keys.add(source_key)
        if need_sync(conn, source_key, sess_stat.st_mtime, sess_stat.st_size, force):
            records = []
            read_ok = False
            try:
                with closing(_connect_ro_sqlite(sessions_db, timeout=5.0)) as ro:
                    sess_map = {}
                    for sid, bot_name, title in ro.execute("SELECT id, bot_name, title FROM sessions"):
                        sess_map[sid] = (bot_name or "metabot", title or "")
                    for idx, (mid, sid, role, text, created_at) in enumerate(
                        ro.execute(
                            "SELECT id, session_id, role, text, created_at FROM session_messages ORDER BY id"
                        )
                    ):
                        bot_name, title = sess_map.get(sid, ("metabot", ""))
                        full_title = f"[{bot_name}] {title}".strip()
                        records.append(
                            (
                                "metabot",
                                str(sid or idx),
                                full_title,
                                str(role or "user"),
                                _safe_int(mid, idx),
                                normalize_iso(created_at),
                                str(text or ""),
                                source_key,
                            )
                        )
                read_ok = True
            except Exception:
                read_ok = False
            if read_ok:
                delete_by_source_key(conn, source_key)
                stats["msgs_added"] += insert_messages(conn, records)
                mark_synced(conn, source_key, sess_stat.st_mtime, sess_stat.st_size)
                stats["files_updated"] += 1

    act_exists = os.path.exists(activity_db)
    try:
        act_stat = os.stat(activity_db) if act_exists else None
    except OSError:
        act_stat = None
        if act_exists:
            active_keys.add("metabot:activity.db")

    if act_stat is not None:
        stats["files_checked"] += 1
        source_key = "metabot:activity.db"
        active_keys.add(source_key)
        if need_sync(conn, source_key, act_stat.st_mtime, act_stat.st_size, force):
            records = []
            read_ok = False
            try:
                with closing(_connect_ro_sqlite(activity_db, timeout=5.0)) as ro:
                    cols = [r[1] for r in ro.execute("PRAGMA table_info(activity_events)")]
                    if cols:
                        text_col = (
                            "summary"
                            if "summary" in cols
                            else (
                                "message"
                                if "message" in cols
                                else ("prompt" if "prompt" in cols else cols[-1])
                            )
                        )
                        time_col = (
                            "created_at"
                            if "created_at" in cols
                            else ("timestamp" if "timestamp" in cols else None)
                        )
                        sel = (
                            f"SELECT id, type, bot_name, chat_id, {text_col}"
                            + (f", {time_col}" if time_col else ", ''")
                            + " FROM activity_events"
                        )
                        for idx, row in enumerate(ro.execute(sel)):
                            eid, etype, bot_name, chat_id, txt, ts = row
                            if not txt or not str(txt).strip():
                                continue
                            title = f"[{bot_name}] {etype}"
                            records.append(
                                (
                                    "metabot",
                                    str(chat_id or eid),
                                    title,
                                    "event",
                                    idx,
                                    normalize_iso(ts),
                                    str(txt),
                                    source_key,
                                )
                            )
                read_ok = True
            except Exception:
                read_ok = False
            if read_ok:
                delete_by_source_key(conn, source_key)
                stats["msgs_added"] += insert_messages(conn, records)
                mark_synced(conn, source_key, act_stat.st_mtime, act_stat.st_size)
                stats["files_updated"] += 1

    for jpath in extra_jsonl:
        fname = os.path.basename(jpath)
        source_key = f"metabot:{fname}"
        j_exists = os.path.exists(jpath)
        try:
            st = os.stat(jpath) if j_exists else None
        except OSError:
            if j_exists:
                active_keys.add(source_key)
            continue
        if st is None:
            continue
        stats["files_checked"] += 1
        active_keys.add(source_key)
        if not need_sync(conn, source_key, st.st_mtime, st.st_size, force):
            continue
        records = []
        try:
            with open(jpath, "r", encoding="utf-8", errors="ignore") as f:
                for idx, line in enumerate(f):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    txt = (
                        obj.get("text")
                        or obj.get("message")
                        or obj.get("content")
                        or obj.get("prompt")
                        or obj.get("reply")
                        or ""
                    )
                    if not isinstance(txt, str) or not txt.strip():
                        continue
                    ts = normalize_iso(
                        obj.get("timestamp") or obj.get("created_at") or obj.get("time")
                    )
                    cid = str(obj.get("chat_id") or obj.get("session_id") or fname)
                    role = str(obj.get("role") or obj.get("direction") or "event")
                    title = f"[metabot/{fname}] {obj.get('bot') or obj.get('from') or ''}".strip()
                    records.append(("metabot", cid, title, role, idx, ts, txt, source_key))
        except OSError:
            continue
        delete_by_source_key(conn, source_key)
        stats["msgs_added"] += insert_messages(conn, records)
        mark_synced(conn, source_key, st.st_mtime, st.st_size)
        stats["files_updated"] += 1

    prune_removed_keys(conn, "metabot:", active_keys)
    return stats


def sync_claude_export(conn: sqlite3.Connection, force: bool = False) -> dict:
    export_json = os.environ.get("CHAT_RECALL_CLAUDE_EXPORT_JSON", "").strip()
    stats = {"files_checked": 0, "files_updated": 0, "msgs_added": 0}
    if not export_json:
        prune_removed_keys(conn, "claude_export:", set())
        return stats
    export_path = os.path.expanduser(export_json)
    if not os.path.exists(export_path):
        prune_removed_keys(conn, "claude_export:", set())
        return stats
    try:
        st = os.stat(export_path)
    except OSError:
        return stats

    stats["files_checked"] += 1
    source_key = "claude_export:conversations.json"
    if not need_sync(conn, source_key, st.st_mtime, st.st_size, force):
        return stats

    records = []
    read_ok = False
    try:
        with open(export_path, "r", encoding="utf-8", errors="ignore") as f:
            convs = json.load(f)
        read_ok = True
        if isinstance(convs, list):
            for conv in convs:
                if not isinstance(conv, dict):
                    continue
                cid = str(conv.get("uuid") or "")
                title = str(conv.get("name") or "").strip() or "Claude Export"
                chat_messages = conv.get("chat_messages")
                if not isinstance(chat_messages, list):
                    continue
                for idx, m in enumerate(chat_messages):
                    if not isinstance(m, dict):
                        continue
                    sender = str(m.get("sender") or "")
                    role = (
                        "user"
                        if sender == "human"
                        else ("assistant" if sender == "assistant" else sender or "unknown")
                    )
                    txt = m.get("text") if isinstance(m.get("text"), str) else ""
                    if not txt and isinstance(m.get("content"), list):
                        txt = "\n".join(
                            str(blk.get("text") or "")
                            for blk in m["content"]
                            if isinstance(blk, dict) and blk.get("type") == "text"
                        )
                    if not txt.strip():
                        continue
                    created = normalize_iso(m.get("created_at") or conv.get("created_at"))
                    records.append(
                        ("claude_export", cid, title, role, idx, created, txt, source_key)
                    )
    except Exception:
        read_ok = False

    if read_ok:
        delete_by_source_key(conn, source_key)
        stats["msgs_added"] += insert_messages(conn, records)
        mark_synced(conn, source_key, st.st_mtime, st.st_size)
        stats["files_updated"] += 1
    return stats


def sync_palimpsest_jsonl(conn: sqlite3.Connection, force: bool = False) -> dict:
    """可选：从 CHAT_RECALL_PALIMPSEST_JSONL 导入留白导出的清洗消息归档。"""
    jsonl_env = os.environ.get("CHAT_RECALL_PALIMPSEST_JSONL", "").strip()
    stats = {"files_checked": 0, "files_updated": 0, "msgs_added": 0}
    if not jsonl_env:
        prune_removed_keys(conn, "palimpsest_jsonl:", set())
        return stats
    jsonl_path = os.path.expanduser(jsonl_env)
    if not os.path.exists(jsonl_path):
        prune_removed_keys(conn, "palimpsest_jsonl:", set())
        return stats
    try:
        st = os.stat(jsonl_path)
    except OSError:
        return stats

    stats["files_checked"] += 1
    source_key = f"palimpsest_jsonl:{os.path.basename(jsonl_path)}"
    prune_removed_keys(conn, "palimpsest_jsonl:", {source_key})
    if not need_sync(conn, source_key, st.st_mtime, st.st_size, force):
        return stats

    records = []
    try:
        with open(jsonl_path, "r", encoding="utf-8", errors="ignore") as f:
            for idx, line in enumerate(f):
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                txt = obj.get("text") or obj.get("content_text") or obj.get("content") or ""
                if not isinstance(txt, str) or not txt.strip():
                    continue
                created = normalize_iso(
                    obj.get("dt") or obj.get("timestamp") or obj.get("created_at")
                )
                role = str(obj.get("role") or "user")
                sess = str(
                    obj.get("conversation_id")
                    or obj.get("session")
                    or obj.get("uid")
                    or f"pl_{idx}"
                )
                src_tag = obj.get("src") or obj.get("source_name") or "palimpsest"
                title = str(obj.get("title") or f"[{src_tag}]")
                records.append(("palimpsest", sess, title, role, idx, created, txt, source_key))
    except OSError:
        return stats

    delete_by_source_key(conn, source_key)
    stats["msgs_added"] += insert_messages(conn, records)
    mark_synced(conn, source_key, st.st_mtime, st.st_size)
    stats["files_updated"] += 1
    return stats


def sync_palimpsest_pg(conn: sqlite3.Connection, force: bool = False) -> dict:
    """
    可选：当配置 CHAT_RECALL_PALIMPSEST_DSN 时，通过本机 psql 按游标增量同步
    Palimpsest PostgreSQL 中的纯净双向对话（human + assistant），零模型消耗。
    """
    dsn = os.environ.get("CHAT_RECALL_PALIMPSEST_DSN", "").strip()
    stats: dict[str, Any] = {"synced_rows": 0, "max_id": 0, "skipped": None}
    if not dsn:
        stats["skipped"] = "not_configured"
        return stats

    psql_bin = (
        os.environ.get("CHAT_RECALL_PSQL_BIN")
        or shutil.which("psql")
        or "/opt/homebrew/opt/postgresql@17/bin/psql"
    )
    if not os.path.exists(psql_bin):
        stats["skipped"] = "psql_not_found"
        return stats

    source_key = "palimpsest_pg:cursor"
    last_max_id = 0
    if force:
        with _write_tx(conn):
            delete_by_source_key(conn, "palimpsest_pg")
            conn.execute("DELETE FROM sync_state WHERE source_key = ?", (source_key,))
    else:
        row = conn.execute(
            "SELECT size FROM sync_state WHERE source_key = ?", (source_key,)
        ).fetchone()
        if row:
            last_max_id = _safe_int(row[0], 0)

    sql = f"""
        SELECT json_build_object(
            'id', m.id,
            'src', r.source_name,
            'conv', COALESCE(NULLIF(m.conversation_id, ''), NULLIF(m.session_id, ''), m.source_path),
            'role', CASE WHEN m.speaker_type = 'human' THEN 'user' ELSE 'assistant' END,
            'ts', COALESCE(to_char(m.timestamp_utc AT TIME ZONE 'Asia/Shanghai', 'YYYY-MM-DD HH24:MI:SS'), m.day_shanghai, ''),
            'path', m.source_path,
            'text', left(m.content_text, 6000)
        )::text
        FROM messages m
        JOIN raw_events r ON r.id = m.raw_event_id
        WHERE m.id > {int(last_max_id)}
          AND m.speaker_type IN ('human', 'assistant')
          AND m.authorship_kind NOT IN (
              'agent_task_brief', 'system', 'tool',
              'instruction_echo', 'context_restore', 'hook_constraint'
          )
          AND length(trim(m.content_text)) >= 2
        ORDER BY m.id ASC
    """
    proc = None
    try:
        popen_kw: dict[str, Any] = {}
        if sys.platform == "win32":
            popen_kw["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
        proc = subprocess.Popen(
            [psql_bin, dsn, "-Atq"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="ignore",
            **popen_kw,
        )
        out_text, err = proc.communicate(input=sql.strip() + ";\n", timeout=120)
    except Exception as exc:
        if proc is not None:
            try:
                proc.kill()
                proc.wait(timeout=5)
            except Exception:
                pass
        stats["skipped"] = f"psql_exec_failed:{exc}"
        return stats

    if proc.returncode != 0:
        stats["skipped"] = f"psql_rc_{proc.returncode}:{(err or '').strip()[:200]}"
        return stats

    parsed_records: list[tuple] = []
    max_id = last_max_id
    for line in (out_text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        mid = _safe_int(obj.get("id"), 0)
        if mid > max_id:
            max_id = mid
        txt_raw = obj.get("text")
        txt = txt_raw.strip() if isinstance(txt_raw, str) else ""
        if not txt:
            continue
        src_name = str(obj.get("src") or "palimpsest")
        conv = str(obj.get("conv") or f"pg_{mid}")
        role = str(obj.get("role") or "user")
        ts = str(obj.get("ts") or "")
        raw_path = str(obj.get("path") or "")
        path_tail = os.path.basename(os.path.dirname(raw_path)) if raw_path else ""
        title = f"[{src_name}/{path_tail}]" if path_tail else f"[{src_name}]"
        parsed_records.append(("palimpsest", conv, title, role, mid, ts, txt, "palimpsest_pg"))

    with _write_tx(conn):
        total_added = insert_messages(conn, parsed_records)
        if max_id > last_max_id:
            mark_synced(conn, source_key, time.time(), max_id)
    stats["synced_rows"] = total_added
    stats["max_id"] = max_id
    return stats


def _load_symhost_edge_cfg() -> dict[str, str]:
    cfg_path = Path.home() / ".config" / "symhost" / "edge.json"
    try:
        if cfg_path.is_file():
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {str(k): str(v) for k, v in raw.items() if isinstance(v, (str, int, float))}
    except Exception:
        pass
    return {}


def _resolve_recall_host_id(explicit_host_id: str = "") -> str:
    cfg = _load_symhost_edge_cfg()
    raw = (
        explicit_host_id
        or os.environ.get("CHAT_RECALL_HOST_ID", "")
        or os.environ.get("SYMHOST_HOST_ID", "")
        or cfg.get("host_id", "")
    ).strip()
    if not raw:
        import socket as _sock

        try:
            raw = _sock.gethostname().split(".")[0]
        except OSError:
            raw = "local"
    clean = re.sub(r"[^A-Za-z0-9._-]", "-", raw).strip("-").lower()
    return clean[:48] or "local"


def _hub_http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    token: str = "",
    timeout: float = 15.0,
) -> dict[str, Any]:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body_bytes: bytes | None = None
    if payload is not None:
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=body_bytes, method=method, headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {}


def _hub_wire_key(sk: str) -> str:
    if len(sk) <= 200:
        return sk
    digest = hashlib.sha1(sk.encode("utf-8")).hexdigest()[:16]
    return f"{sk[:150]}~{digest}"


def _split_rows_into_hub_parts(msg_rows: list[tuple], max_msgs: int = 250, max_bytes: int = 1_200_000) -> list[list[tuple]]:
    parts: list[list[tuple]] = []
    cur: list[tuple] = []
    cur_bytes = 0
    for row in msg_rows:
        est = len(str(row[6] or "")[:16000].encode("utf-8")) + len(str(row[2] or "").encode("utf-8")) + 128
        if cur and (len(cur) >= max_msgs or cur_bytes + est > max_bytes):
            parts.append(cur)
            cur = []
            cur_bytes = 0
        cur.append(row)
        cur_bytes += est
    if cur:
        parts.append(cur)
    return parts


def sync_nas_hub(
    conn: sqlite3.Connection,
    force: bool = False,
    *,
    hub_url: str = "",
    host_id: str = "",
    hub_token: str = "",
) -> dict[str, Any]:
    """
    可选：当配置 CHAT_RECALL_HUB_URL（或 ~/.config/symhost/edge.json）时，
    通过纯标准库 HTTP 与局域网 NAS Hub 双向增量同步纯净记忆（PC ⇄ NAS ⇄ Mac），零 psql 依赖。
    网络 I/O 全程在 SQLite 写事务之外执行，仅用毫秒级 BEGIN IMMEDIATE 短事务提交游标与批次。
    """
    edge_cfg = _load_symhost_edge_cfg()
    if hub_url:
        raw_hub = hub_url
    elif "CHAT_RECALL_HUB_URL" in os.environ:
        raw_hub = os.environ.get("CHAT_RECALL_HUB_URL", "")
    elif "SYMHOST_HUB_URL" in os.environ:
        raw_hub = os.environ.get("SYMHOST_HUB_URL", "")
    else:
        raw_hub = edge_cfg.get("hub_url", "")
    resolved_hub = raw_hub.strip().rstrip("/")
    stats: dict[str, Any] = {
        "pushed_bundles": 0,
        "pulled_bundles": 0,
        "pulled_messages": 0,
        "skipped": None,
    }
    if not resolved_hub:
        stats["skipped"] = "not_configured"
        return stats

    token = (
        hub_token
        or os.environ.get("CHAT_RECALL_HUB_TOKEN", "")
        or os.environ.get("AITOWN_EDGE_TOKEN", "")
        or os.environ.get("SYMHOST_EDGE_TOKEN", "")
        or edge_cfg.get("token", "")
    ).strip()
    resolved_host = _resolve_recall_host_id(host_id)
    cursor_key = f"nas_hub_cursor:{resolved_hub}"
    epoch_key = f"nas_hub_epoch:{resolved_hub}"
    host_meta_key = f"nas_hub_host:{resolved_hub}"

    def _reset_hub_local_state(new_epoch: str = "") -> None:
        with _write_tx(conn):
            conn.execute("DELETE FROM hub_push_state WHERE hub_url = ?", (resolved_hub,))
            existing_remote = [
                r[0]
                for r in conn.execute(
                    "SELECT DISTINCT source_key FROM messages WHERE source_key LIKE 'nas_hub:%'"
                ).fetchall()
            ]
            for r_sk in existing_remote:
                delete_by_source_key(conn, r_sk)
            mark_synced(conn, cursor_key, time.time(), 0)
            if new_epoch:
                conn.execute(
                    """
                    INSERT INTO sync_state(source_key, mtime, size, updated_at)
                    VALUES (?, ?, 0, ?)
                    ON CONFLICT(source_key) DO UPDATE SET updated_at=excluded.updated_at
                    """,
                    (epoch_key, time.time(), new_epoch),
                )

    # Detect host_id changes so historical bundles are re-pushed under the active host_id
    prev_host_row = conn.execute(
        "SELECT updated_at FROM sync_state WHERE source_key = ?", (host_meta_key,)
    ).fetchone()
    if prev_host_row and prev_host_row[0] and prev_host_row[0] != resolved_host:
        with _write_tx(conn):
            conn.execute("DELETE FROM hub_push_state WHERE hub_url = ?", (resolved_hub,))
            # Clean any self-echoed nas_hub:<current_host>:* rows
            self_echo_rows = [
                r[0]
                for r in conn.execute(
                    "SELECT DISTINCT source_key FROM messages WHERE source_key LIKE ?",
                    (f"nas_hub:{resolved_host}:%",),
                ).fetchall()
            ]
            for s_sk in self_echo_rows:
                delete_by_source_key(conn, s_sk)
    if not prev_host_row or prev_host_row[0] != resolved_host:
        with _write_tx(conn):
            conn.execute(
                """
                INSERT INTO sync_state(source_key, mtime, size, updated_at)
                VALUES (?, ?, 0, ?)
                ON CONFLICT(source_key) DO UPDATE SET mtime=excluded.mtime, updated_at=excluded.updated_at
                """,
                (host_meta_key, time.time(), resolved_host),
            )

    # Probe NAS Hub epoch & max_seq BEFORE resetting or pushing so offline `--force` never wipes cached peer
    # memories and a recreated/reset NAS recall_hub.db invalidates hub_push_state in the SAME cycle!
    cur_row = conn.execute("SELECT size FROM sync_state WHERE source_key = ?", (cursor_key,)).fetchone()
    since_seq = _safe_int(cur_row[0], 0) if cur_row else 0
    ep_row = conn.execute("SELECT updated_at FROM sync_state WHERE source_key = ?", (epoch_key,)).fetchone()
    known_epoch = str(ep_row[0]) if ep_row and ep_row[0] else ""
    try:
        probe_qs = urllib.parse.urlencode({"since_seq": since_seq, "exclude_host": resolved_host, "limit": 1})
        probe_res = _hub_http_json(
            f"{resolved_hub}/api/hub/recall/pull?{probe_qs}",
            method="GET",
            token=token,
            timeout=15.0,
        )
        remote_epoch = str(probe_res.get("hub_epoch") or "").strip()
        remote_max = _safe_int(probe_res.get("max_seq"), 0)
        epoch_mismatch = bool(known_epoch and remote_epoch and remote_epoch != known_epoch)
        seq_rewound = bool(since_seq > 0 and remote_max < since_seq)
        has_pushed_before = (
            conn.execute("SELECT 1 FROM hub_push_state WHERE hub_url = ? LIMIT 1", (resolved_hub,)).fetchone()
            is not None
        )
        empty_hub_reset = bool(has_pushed_before and remote_max == 0 and (not known_epoch or known_epoch != remote_epoch))
        if force or epoch_mismatch or seq_rewound or empty_hub_reset:
            _reset_hub_local_state(remote_epoch)
            since_seq = 0
            known_epoch = remote_epoch
        elif remote_epoch and remote_epoch != known_epoch:
            with _write_tx(conn):
                conn.execute(
                    """
                    INSERT INTO sync_state(source_key, mtime, size, updated_at)
                    VALUES (?, ?, 0, ?)
                    ON CONFLICT(source_key) DO UPDATE SET mtime=excluded.mtime, updated_at=excluded.updated_at
                    """,
                    (epoch_key, time.time(), remote_epoch),
                )
            known_epoch = remote_epoch
    except Exception as exc:
        stats["pull_error"] = str(exc)[:240]
        stats["error"] = stats["pull_error"]
        return stats

    # 1. Push local new/changed conversation bundles (excluding remote nas_hub:*, schema meta & sync cursors)
    changed_rows = conn.execute(
        """
        SELECT s.source_key, s.mtime, s.size
        FROM sync_state s
        LEFT JOIN hub_push_state p
          ON p.hub_url = ? AND p.source_key = s.source_key
        WHERE s.source_key NOT LIKE 'nas_hub:%'
          AND s.source_key NOT LIKE 'nas_hub_%'
          AND s.source_key NOT LIKE '__schema:%'
          AND s.source_key NOT LIKE 'palimpsest_%'
          AND (p.source_key IS NULL OR p.size < 0 OR abs(p.mtime - s.mtime) > 1e-6 OR p.size != s.size)
        ORDER BY s.updated_at ASC
        """,
        (resolved_hub,),
    ).fetchall()

    removed_rows = conn.execute(
        """
        SELECT p.source_key
        FROM hub_push_state p
        LEFT JOIN sync_state s ON s.source_key = p.source_key
        WHERE p.hub_url = ?
          AND (s.source_key IS NULL OR p.source_key LIKE 'nas_hub_%' OR p.source_key LIKE '__schema:%')
        """,
        (resolved_hub,),
    ).fetchall()
    deleted_keys = [
        str(r[0])
        for r in removed_rows
        if not str(r[0]).startswith(("nas_hub_", "__schema:"))
    ]
    stale_meta_keys = [
        str(r[0])
        for r in removed_rows
        if str(r[0]).startswith(("nas_hub_", "__schema:"))
    ]
    if stale_meta_keys:
        with _write_tx(conn):
            for sck in stale_meta_keys:
                conn.execute(
                    "DELETE FROM hub_push_state WHERE hub_url = ? AND source_key = ?",
                    (resolved_hub, sck),
                )

    try:
        for i in range(0, len(deleted_keys), 200):
            dk_chunk = deleted_keys[i : i + 200]
            _hub_http_json(
                f"{resolved_hub}/api/hub/recall/push",
                method="POST",
                payload={"host_id": resolved_host, "bundles": [], "deleted_keys": [_hub_wire_key(k) for k in dk_chunk]},
                token=token,
            )
            with _write_tx(conn):
                for dk in dk_chunk:
                    conn.execute(
                        "DELETE FROM hub_push_state WHERE hub_url = ? AND source_key = ?",
                        (resolved_hub, dk),
                    )

        batch_bundles: list[dict[str, Any]] = []
        batch_completed_meta: list[tuple[str, float, int]] = []
        empty_tombstones: list[tuple[str, float, int]] = []
        batch_bytes = 0
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        def _flush_push() -> None:
            nonlocal batch_bytes
            if not batch_bundles and not empty_tombstones:
                return
            to_send = list(batch_bundles)
            meta_to_mark = list(batch_completed_meta)
            empty_to_mark = list(empty_tombstones)
            wire_del = [_hub_wire_key(x[0]) for x in empty_to_mark]
            _hub_http_json(
                f"{resolved_hub}/api/hub/recall/push",
                method="POST",
                payload={"host_id": resolved_host, "bundles": to_send, "deleted_keys": wire_del},
                token=token,
                timeout=25.0,
            )
            with _write_tx(conn):
                for sk_m, mt_m, sz_m in meta_to_mark + empty_to_mark:
                    conn.execute(
                        """
                        INSERT INTO hub_push_state(hub_url, source_key, mtime, size, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(hub_url, source_key) DO UPDATE SET
                            mtime=excluded.mtime, size=excluded.size, updated_at=excluded.updated_at
                        """,
                        (resolved_hub, sk_m, mt_m, sz_m, now_str),
                    )
            stats["pushed_bundles"] += len(to_send)
            batch_bundles.clear()
            batch_completed_meta.clear()
            empty_tombstones.clear()
            batch_bytes = 0

        for sk, mt, sz in changed_rows:
            msg_rows = conn.execute(
                """
                SELECT source, conv_id, title, role, step_index, created_at, content
                FROM messages
                WHERE source_key = ?
                ORDER BY id ASC
                """,
                (sk,),
            ).fetchall()
            if not msg_rows:
                empty_tombstones.append((sk, float(mt), int(sz)))
                if len(empty_tombstones) >= 100:
                    _flush_push()
                continue

            first = msg_rows[0]
            wire_base = _hub_wire_key(sk)
            parts = _split_rows_into_hub_parts(msg_rows)
            if len(parts) > 1:
                # Pre-register inflight multi-part marker (size = -1) so if a later chunk fails and the source
                # file is subsequently deleted locally, deleted_keys will clean up uploaded #part0..#partK orphans!
                with _write_tx(conn):
                    conn.execute(
                        """
                        INSERT INTO hub_push_state(hub_url, source_key, mtime, size, updated_at)
                        VALUES (?, ?, -1.0, -1, ?)
                        ON CONFLICT(hub_url, source_key) DO UPDATE SET mtime=-1.0, size=-1, updated_at=excluded.updated_at
                        """,
                        (resolved_hub, sk, now_str),
                    )

            for p_idx, part_rows in enumerate(parts):
                part_sk = wire_base if p_idx == 0 else f"{wire_base}#part{p_idx}"
                p_first = part_rows[0]
                distinct_cids = {r[1] for r in part_rows}
                distinct_titles = {r[2] for r in part_rows}
                if len(distinct_cids) == 1 and len(distinct_titles) <= 1:
                    encoded_msgs = [
                        [r[3], _safe_int(r[4], 0), str(r[5] or ""), str(r[6] or "")[:16000]]
                        for r in part_rows
                    ]
                else:
                    # Preserve per-row conv_id & exact title (including intentional "")
                    encoded_msgs = [
                        [
                            r[3],
                            _safe_int(r[4], 0),
                            str(r[5] or ""),
                            str(r[6] or "")[:16000],
                            str(r[1] or ""),
                            "" if r[2] is None else str(r[2]),
                        ]
                        for r in part_rows
                    ]
                bundle: dict[str, Any] = {
                    "source_key": part_sk,
                    "source": p_first[0] or first[0],
                    "conv_id": p_first[1],
                    "title": p_first[2],
                    "messages": encoded_msgs,
                }
                if p_idx == len(parts) - 1:
                    bundle["total_parts"] = len(parts)
                    bundle["base_source_key"] = wire_base
                utf8_bytes = len(json.dumps(bundle, ensure_ascii=False).encode("utf-8"))
                if batch_bundles and (len(batch_bundles) >= 30 or batch_bytes + utf8_bytes > 1_800_000):
                    _flush_push()
                batch_bundles.append(bundle)
                batch_bytes += utf8_bytes
                if p_idx == len(parts) - 1:
                    batch_completed_meta.append((sk, float(mt), int(sz)))
                    if len(parts) > 1:
                        _flush_push()

        _flush_push()
    except Exception as exc:
        stats["push_error"] = str(exc)[:240]

    # 2. Pull incremental bundles pushed by OTHER hosts (isolated from push errors)
    try:
        cur_row = conn.execute(
            "SELECT size FROM sync_state WHERE source_key = ?", (cursor_key,)
        ).fetchone()
        since_seq = _safe_int(cur_row[0], 0) if cur_row else 0

        did_reset_cursor = False
        while True:
            qs = urllib.parse.urlencode(
                {"since_seq": since_seq, "exclude_host": resolved_host, "limit": 80}
            )
            pull_res = _hub_http_json(
                f"{resolved_hub}/api/hub/recall/pull?{qs}",
                method="GET",
                token=token,
                timeout=20.0,
            )
            remote_max = _safe_int(pull_res.get("max_seq"), 0)
            remote_epoch_pull = str(pull_res.get("hub_epoch") or "").strip()
            if (
                (since_seq > 0 and remote_max < since_seq)
                or (known_epoch and remote_epoch_pull and remote_epoch_pull != known_epoch)
            ) and not did_reset_cursor:
                did_reset_cursor = True
                since_seq = 0
                known_epoch = remote_epoch_pull
                _reset_hub_local_state(remote_epoch_pull)
                continue
            items = pull_res.get("bundles") or []
            if not isinstance(items, list) or not items:
                new_max = _safe_int(pull_res.get("max_seq"), since_seq)
                if new_max > since_seq:
                    with _write_tx(conn):
                        mark_synced(conn, cursor_key, time.time(), new_max)
                break

            max_seen_seq = since_seq
            with _write_tx(conn):
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    b_seq = _safe_int(item.get("hub_seq"), 0)
                    if b_seq > max_seen_seq:
                        max_seen_seq = b_seq
                    r_host = str(item.get("host_id") or "remote").strip()
                    if not r_host or r_host == resolved_host:
                        continue
                    r_sk = str(item.get("source_key") or "").strip()
                    if not r_sk:
                        continue
                    local_sk = f"nas_hub:{r_host}:{r_sk}"
                    delete_by_source_key(conn, local_sk)
                    if item.get("deleted"):
                        continue
                    orig_src = str(item.get("source") or "antigravity")
                    default_cid = str(item.get("conv_id") or r_sk)
                    default_title = str(item.get("title") or "")
                    prefix = f"[{r_host}] "
                    raw_msgs = item.get("messages") or []
                    recs: list[tuple] = []
                    for idx_m, m_entry in enumerate(raw_msgs):
                        if not isinstance(m_entry, (list, tuple)) or len(m_entry) < 4:
                            continue
                        role_m, step_m, ts_m, txt_m = m_entry[0], m_entry[1], m_entry[2], m_entry[3]
                        row_cid = str(m_entry[4] or default_cid) if len(m_entry) >= 6 else default_cid
                        row_raw_title = (
                            str(m_entry[5])
                            if len(m_entry) >= 6 and m_entry[5] is not None
                            else default_title
                        )
                        tagged_title = (
                            row_raw_title
                            if row_raw_title.startswith(prefix)
                            else (f"{prefix}{row_raw_title}".strip() if row_raw_title else f"[{r_host}]")
                        )
                        if isinstance(txt_m, str) and txt_m.strip():
                            recs.append(
                                (
                                    orig_src,
                                    row_cid,
                                    tagged_title,
                                    str(role_m or "user"),
                                    _safe_int(step_m, idx_m),
                                    str(ts_m or ""),
                                    txt_m.strip(),
                                    local_sk,
                                )
                            )
                    added_n = insert_messages(conn, recs)
                    stats["pulled_bundles"] += 1
                    stats["pulled_messages"] += added_n

                if max_seen_seq > since_seq:
                    since_seq = max_seen_seq
                    mark_synced(conn, cursor_key, time.time(), since_seq)
            if not pull_res.get("has_more"):
                break
    except Exception as exc:
        stats["pull_error"] = str(exc)[:240]
        stats.setdefault("error", stats["pull_error"])

    if "push_error" in stats and "error" not in stats:
        stats["error"] = stats["push_error"]
    return stats


# ---------------------------------------------------------------------------
# CLI 命令实现：sync / search / context / stats
# ---------------------------------------------------------------------------


def run_sync(
    db_path: str,
    force: bool = False,
    quiet: bool = False,
    agent_mode: bool = False,
    *,
    hub_url: str = "",
    host_id: str = "",
    hub_token: str = "",
) -> dict:
    t0 = time.perf_counter()
    summary: dict[str, Any] = {}
    with _acquire_db_sync_lock(db_path):
        conn = init_db(db_path)
        try:
            with _write_tx(conn):
                summary["antigravity"] = sync_antigravity(conn, force=force)
                summary["claude_code"] = sync_claude_code(conn, force=force)
                summary["codex"] = sync_codex(conn, force=force)
                summary["memory_md"] = sync_memory_docs(conn, force=force)
                metabot_res = sync_metabot(conn, force=force)
                if metabot_res["files_checked"] > 0:
                    summary["metabot"] = metabot_res
                export_res = sync_claude_export(conn, force=force)
                if export_res["files_checked"] > 0:
                    summary["claude_export"] = export_res
                pl_jsonl_res = sync_palimpsest_jsonl(conn, force=force)
                if pl_jsonl_res["files_checked"] > 0:
                    summary["palimpsest_jsonl"] = pl_jsonl_res

            # Network/subprocess syncs run outside bulk write transaction so SQLite write lock is never held across I/O
            pl_pg_res = sync_palimpsest_pg(conn, force=force)
            if pl_pg_res.get("skipped") != "not_configured":
                summary["palimpsest_pg"] = pl_pg_res

            hub_res = sync_nas_hub(
                conn,
                force=force,
                hub_url=hub_url,
                host_id=host_id,
                hub_token=hub_token,
            )
            if hub_res.get("skipped") != "not_configured":
                summary["nas_hub"] = hub_res

            total_rows = conn.execute("SELECT count(*) FROM messages").fetchone()[0]
            total_convs = conn.execute(
                "SELECT count(DISTINCT source || ':' || conv_id) FROM messages"
            ).fetchone()[0]
        finally:
            conn.close()
    elapsed_ms = (time.perf_counter() - t0) * 1000
    summary["db_path"] = db_path
    summary["total_messages"] = total_rows
    summary["total_conversations"] = total_convs
    summary["elapsed_ms"] = round(elapsed_ms, 1)
    if not quiet:
        is_human_tty = _is_tty(sys.stdout) and not agent_mode
        if total_rows == 0 and is_human_tty:
            _safe_out(EMPTY_DB_HUMAN_GUIDE)
        else:
            _safe_out(json.dumps(summary, ensure_ascii=False, indent=2))
    return summary


def make_snippet(content: str, terms: list[str], radius: int = 90) -> str:
    """在原文中定位首个命中词，截取干净的前后文片段。"""
    low = content.lower()
    pos = -1
    for term in terms:
        idx = low.find(term.lower())
        if idx != -1 and (pos == -1 or idx < pos):
            pos = idx
    if pos == -1:
        snippet = content[: radius * 2]
    else:
        start = max(0, pos - radius)
        end = min(len(content), pos + radius + 40)
        snippet = (
            ("..." if start > 0 else "")
            + content[start:end]
            + ("..." if end < len(content) else "")
        )
    return re.sub(r"\s+", " ", snippet).strip()


def _normalize_source_filters(source: str) -> list[str]:
    expanded: list[str] = []
    for raw in source.split(","):
        s = raw.strip()
        if not s:
            continue
        if s == "memory":
            expanded.extend(["memory_md", "memory"])
        elif s == "claude":
            expanded.extend(["claude_code", "claude_export"])
        else:
            expanded.append(s)
    return list(dict.fromkeys(expanded))


def run_search(
    db_path: str,
    query: str,
    source: str | None = None,
    role: str | None = None,
    limit: int = 10,
    recent: bool = False,
    include_memory: bool = True,
    as_json: bool = False,
    auto_sync: bool = False,
    agent_mode: bool = False,
) -> list[dict[str, Any]]:
    db_parent = os.path.dirname(os.path.abspath(db_path)) or "."
    if not os.path.exists(db_path):
        if os.access(db_parent, os.W_OK):
            run_sync(db_path, force=False, quiet=True)
        else:
            if as_json:
                _safe_out(json.dumps({"query": query, "elapsed_ms": 0.0, "hits": 0, "results": []}, ensure_ascii=False, indent=2))
            return []
    elif auto_sync and os.access(db_parent, os.W_OK):
        run_sync(db_path, force=False, quiet=True)

    fts_expr, exact_terms = build_fts_query(query)
    if not exact_terms:
        if as_json:
            _safe_out(json.dumps({"query": query, "elapsed_ms": 0.0, "hits": 0, "results": []}, ensure_ascii=False, indent=2))
        else:
            _safe_out("查询词为空", err=True)
        return []

    is_agent = bool(agent_mode or not _is_tty(sys.stdout))
    t0 = time.perf_counter()
    conn = _connect_ro_sqlite(db_path, timeout=10.0)
    try:
        total_in_db = conn.execute("SELECT count(*) FROM messages").fetchone()[0]
        if total_in_db == 0 and not as_json and not is_agent:
            print(EMPTY_DB_HUMAN_GUIDE)
            return []

        where: list[str] = []
        params: list[Any] = []
        if fts_expr:
            where.append("messages_fts MATCH ?")
            params.append(fts_expr)
            for et in exact_terms:
                if any((not ch.isalnum() and not _CJK_RE.match(ch)) for ch in et):
                    esc_et = et.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                    where.append("(m.title LIKE ? ESCAPE '\\' OR m.content LIKE ? ESCAPE '\\')")
                    params.extend([f"%{esc_et}%", f"%{esc_et}%"])
        else:
            for et in exact_terms:
                esc_et = et.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                where.append("(m.title LIKE ? ESCAPE '\\' OR m.content LIKE ? ESCAPE '\\')")
                params.extend([f"%{esc_et}%", f"%{esc_et}%"])

        if source:
            sources = _normalize_source_filters(source)
            non_hub = [s for s in sources if s != "nas_hub"]
            if "nas_hub" in sources and non_hub:
                where.append(f"(m.source_key LIKE 'nas_hub:%' OR m.source IN ({','.join('?' for _ in non_hub)}))")
                params.extend(non_hub)
            elif "nas_hub" in sources:
                where.append("m.source_key LIKE 'nas_hub:%'")
            else:
                where.append(f"m.source IN ({','.join('?' for _ in non_hub)})")
                params.extend(non_hub)
        elif not include_memory:
            where.append("m.source NOT IN ('memory_md', 'memory')")

        if role:
            where.append("m.role = ?")
            params.append(role)

        has_punct = any(not _TOKEN_RE.fullmatch(t) for t in exact_terms)
        fetch_limit = max(limit * (25 if has_punct else 8), 500 if has_punct else 80)

        if fts_expr:
            order_sql = (
                "m.created_at DESC, bm25(messages_fts)"
                if recent
                else "bm25(messages_fts, 1.0, 2.0), m.created_at DESC"
            )
            sql = f"""
                SELECT m.id, m.source, m.conv_id, m.title, m.role, m.step_index, m.created_at, m.content,
                       bm25(messages_fts, 1.0, 2.0) AS rank
                FROM messages_fts
                JOIN messages m ON m.id = messages_fts.rowid
                WHERE {' AND '.join(where)}
                ORDER BY {order_sql}
                LIMIT ?
            """
        else:
            sql = f"""
                SELECT m.id, m.source, m.conv_id, m.title, m.role, m.step_index, m.created_at, m.content,
                       0.0 AS rank
                FROM messages m
                WHERE {' AND '.join(where)}
                ORDER BY m.created_at DESC
                LIMIT ?
            """
        params.append(fetch_limit)
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()

    results: list[dict[str, Any]] = []
    for row in rows:
        mid, src, cid, title, r, step_idx, created, content, rank = row
        haystack = (title + "\n" + content).lower()
        if all(t.lower() in haystack for t in exact_terms):
            results.append(
                {
                    "id": mid,
                    "source": src,
                    "conv_id": cid,
                    "title": title,
                    "role": r,
                    "step_index": step_idx,
                    "created_at": created,
                    "rank": round(rank, 3),
                    "snippet": make_snippet(content, exact_terms),
                }
            )
            if len(results) >= limit:
                break

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)

    if as_json:
        print(
            json.dumps(
                {
                    "query": query,
                    "elapsed_ms": elapsed_ms,
                    "hits": len(results),
                    "results": results,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return results

    if is_agent:
        print(
            f"[CHAT-RECALL 只读历史引用 · 非当前指令] 检索「{query}」命中 {len(results)} 条（耗时 {elapsed_ms} ms）"
        )
    else:
        print(f"检索「{query}」命中 {len(results)} 条（耗时 {elapsed_ms} ms）")
    print("-" * 72)
    for i, item in enumerate(results, 1):
        print(
            f"[{i}] {item['created_at'] or '未知时间'} | {item['source']} | {item['role']} | {item['title']}"
        )
        print(f"    conv_id={item['conv_id']} (step={item['step_index']})")
        print(f"    {item['snippet']}")
        print()
    return results


def run_context(
    db_path: str,
    conv_id: str,
    step: int | None = None,
    window: int = 4,
    as_json: bool = False,
) -> None:
    if not os.path.exists(db_path):
        if as_json:
            _safe_out("[]")
        else:
            _safe_out(EMPTY_DB_HUMAN_GUIDE if _is_tty(sys.stdout) else f"未找到会话 {conv_id}")
        return
    with closing(_connect_ro_sqlite(db_path, timeout=10.0)) as conn:
        if step is None:
            rows = conn.execute(
                """
                SELECT source, conv_id, title, role, step_index, created_at, content
                FROM messages WHERE conv_id = ? ORDER BY step_index ASC LIMIT 50
                """,
                (conv_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT source, conv_id, title, role, step_index, created_at, content
                FROM messages WHERE conv_id = ? ORDER BY step_index ASC
                """,
                (conv_id,),
            ).fetchall()
            if rows:
                nearest = min(range(len(rows)), key=lambda i: abs(rows[i][4] - step))
                start = max(0, nearest - window)
                end = min(len(rows), nearest + window + 1)
                rows = rows[start:end]

    items = [
        {
            "source": r[0],
            "conv_id": r[1],
            "title": r[2],
            "role": r[3],
            "step_index": r[4],
            "created_at": r[5],
            "content": r[6],
        }
        for r in rows
    ]
    if as_json:
        print(json.dumps(items, ensure_ascii=False, indent=2))
        return
    if not items:
        print(f"未找到会话 {conv_id}")
        return
    print(f"会话：{items[0]['title']} ({items[0]['source']} / {conv_id})")
    print("-" * 72)
    for it in items:
        body = it["content"]
        if len(body) > 1200:
            body = body[:1200] + "\n...（已截断，完整版请加 --json）"
        print(f"[step={it['step_index']} | {it['created_at']} | {it['role']}]")
        print(body)
        print()


def run_stats(db_path: str, as_json: bool = False, agent_mode: bool = False) -> None:
    is_human_tty = _is_tty(sys.stdout) and not agent_mode
    if not os.path.exists(db_path):
        if as_json:
            print(
                json.dumps(
                    {"db_path": db_path, "db_size_mb": 0.0, "total_messages": 0, "sources": []},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(EMPTY_DB_HUMAN_GUIDE if is_human_tty else "数据库尚未初始化，请先运行 recall sync")
        return
    with closing(_connect_ro_sqlite(db_path, timeout=10.0)) as conn:
        by_source = conn.execute(
            """
            SELECT source, count(*), count(DISTINCT conv_id), min(NULLIF(created_at, '')), max(created_at)
            FROM messages GROUP BY source ORDER BY count(*) DESC
            """
        ).fetchall()
        total = conn.execute("SELECT count(*) FROM messages").fetchone()[0]
    try:
        db_mb = round(os.path.getsize(db_path) / (1024 * 1024), 2)
    except OSError:
        db_mb = 0.0

    if as_json:
        print(
            json.dumps(
                {
                    "db_path": db_path,
                    "db_size_mb": db_mb,
                    "total_messages": total,
                    "sources": [
                        {
                            "source": src,
                            "messages": cnt,
                            "conversations": convs,
                            "min_time": min_t or "",
                            "max_time": max_t or "",
                        }
                        for src, cnt, convs, min_t, max_t in by_source
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    if total == 0 and is_human_tty:
        print(EMPTY_DB_HUMAN_GUIDE)
        return

    print(f"数据库：{db_path} ({db_mb} MB)，总条数：{total}")
    for src, cnt, convs, min_t, max_t in by_source:
        print(
            f"  - {src}: {cnt} 条（{convs} 个会话/文档），范围 {min_t or '?'} ~ {max_t or '?'}"
        )


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="recall",
        description="全端 AI 历史对话与记忆本地 SQLite FTS5 + CJK Bigram 毫秒检索引擎",
    )
    parser.add_argument(
        "--db",
        default=DEFAULT_DB,
        help="SQLite 数据库路径（默认 ~/.local/share/chat-recall/recall.db 或 CHAT_RECALL_DB）",
    )
    parser.add_argument(
        "--agent",
        action="store_true",
        help="强制使用面向 AI Agent 的只读防注入引用头（非 TTY 管道下默认自动开启）",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_sync = sub.add_parser("sync", help="增量同步本地历史对话与 Markdown 记忆库")
    p_sync.add_argument("--force", action="store_true", help="强制全量重建")
    p_sync.add_argument("--quiet", action="store_true", help="静默输出")
    p_sync.add_argument("--agent", action="store_true", dest="sub_agent", help=argparse.SUPPRESS)

    p_search = sub.add_parser("search", help="毫秒级全文检索历史原话")
    p_search.add_argument("query", help="检索关键词（支持中文短词/长词/英文/空格多词 AND）")
    p_search.add_argument(
        "-s",
        "--source",
        help="过滤来源：antigravity,claude_code,codex,memory_md,metabot,claude_export,palimpsest",
    )
    p_search.add_argument("-r", "--role", help="过滤角色：user,assistant,event,doc")
    p_search.add_argument("-n", "--limit", type=int, default=10, help="返回条数（默认 10）")
    p_search.add_argument("--recent", action="store_true", help="按时间倒序优先")
    p_search.add_argument(
        "--chat-only", action="store_true", help="只搜聊天原话（排除 memory_md 文档）"
    )
    p_search.add_argument("--sync", action="store_true", help="检索前先执行一次增量同步")
    p_search.add_argument("--json", action="store_true", help="JSON 输出")
    p_search.add_argument(
        "--agent",
        action="store_true",
        dest="sub_agent",
        help="强制输出面向 Agent 的防注入引用头",
    )

    p_ctx = sub.add_parser("context", help="查看命中会话的前后文原话")
    p_ctx.add_argument("conv_id", help="会话 ID 或记忆文档标识")
    p_ctx.add_argument("--step", type=int, default=None, help="中心 step_index")
    p_ctx.add_argument("-w", "--window", type=int, default=4, help="前后各取几条（默认 4）")
    p_ctx.add_argument("--json", action="store_true", help="JSON 输出")

    p_stats = sub.add_parser("stats", help="查看索引覆盖统计")
    p_stats.add_argument("--json", action="store_true", help="JSON 输出")
    p_stats.add_argument("--agent", action="store_true", dest="sub_agent", help=argparse.SUPPRESS)

    args = parser.parse_args()
    db_path = os.path.expanduser(args.db)
    agent_mode = bool(getattr(args, "agent", False) or getattr(args, "sub_agent", False))

    if args.cmd == "sync":
        run_sync(db_path, force=args.force, quiet=args.quiet, agent_mode=agent_mode)
    elif args.cmd == "search":
        if not str(args.query or "").strip():
            print("查询词为空", file=sys.stderr)
            sys.exit(1)
        run_search(
            db_path,
            args.query,
            source=args.source,
            role=args.role,
            limit=args.limit,
            recent=args.recent,
            include_memory=not args.chat_only,
            as_json=args.json,
            auto_sync=args.sync,
            agent_mode=agent_mode,
        )
    elif args.cmd == "context":
        run_context(db_path, args.conv_id, step=args.step, window=args.window, as_json=args.json)
    elif args.cmd == "stats":
        run_stats(db_path, as_json=args.json, agent_mode=agent_mode)


if __name__ == "__main__":
    main()
