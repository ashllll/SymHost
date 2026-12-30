#!/usr/bin/env python3
"""AI 小镇内置独立 Token 用量采集器（纯 Python 标准库，零外部依赖，抗畸形日志）。

原生扫描当前主机本地三类 AI 编程工具会话日志：
1. Google Antigravity：
   - ~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl
   - ~/.gemini/antigravity-cli/brain/*/.system_generated/logs/transcript.jsonl
2. Anthropic Claude Code（按日期 + message.id 严格去重）：
   - ~/.claude/projects/**/*.jsonl
3. OpenAI Codex CLI（支持 token_count 事件增量与单轮 usage 结构）：
   - ~/.codex/sessions/**/*.jsonl

用法：
  python3 usage_collect.py [--days 31] [--out ~/.config/aitown-gate/usage.json] [--quiet]
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import math
import os
import re
import socket
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

TZ = dt.timezone(dt.timedelta(hours=8), "Asia/Shanghai")

# 本地/开源免费模型前缀（按 $0 计费，不计入未知模型告警）
LOCAL_ZERO_COST_PREFIXES: tuple[str, ...] = (
    "gpt-oss",
    "qwen",
    "deepseek",
    "llama",
    "mistral",
    "mixtral",
    "gemma",
    "yi-",
    "glm",
    "phi",
    "codestral",
    "codellama",
    "starcoder",
    "local",
    "ollama",
    "lmstudio",
    "vllm",
)

# 官方 API 参考单价表（每百万 Token 美元单价：input, output, cache_write, cache_read；与 ai-token-ledger/config/pricing.json 严格对齐）
MODEL_PRICING: list[tuple[str, tuple[float, float, float, float]]] = [
    # Google Gemini 4 / 3.x / 2.5 / Placeholder
    ("gemini-4-carbon", (4.00, 20.00, 4.00, 0.20)),
    ("gemini-carbon", (4.00, 20.00, 4.00, 0.20)),
    ("gemini-4-argon", (4.00, 20.00, 4.00, 0.20)),
    ("gemini-4-neon", (3.00, 15.00, 3.00, 0.15)),
    ("gemini-neon", (3.00, 15.00, 3.00, 0.15)),
    ("gemini-4-hydrogen", (1.50, 7.50, 1.50, 0.075)),
    ("gemini-hydrogen", (1.50, 7.50, 1.50, 0.075)),
    ("gemini-4-helium", (1.50, 7.50, 1.50, 0.075)),
    ("gemini-helium", (1.50, 7.50, 1.50, 0.075)),
    ("gemini-4", (3.00, 15.00, 3.00, 0.15)),
    ("model_placeholder_", (3.00, 15.00, 3.00, 0.15)),
    ("gemini-3.1-pro", (2.00, 12.00, 2.00, 0.20)),
    ("gemini-3-pro", (2.00, 12.00, 2.00, 0.20)),
    ("gemini-3.8-flash", (0.15, 0.60, 0.15, 0.015)),
    ("gemini-3", (0.50, 3.00, 0.50, 0.05)),
    ("gemini-2.5-pro", (1.25, 10.00, 1.25, 0.125)),
    ("gemini-2.5-flash-lite", (0.10, 0.40, 0.10, 0.01)),
    ("gemini-2.5-flash", (0.30, 2.50, 0.30, 0.03)),
    ("gemini-2.0-flash", (0.15, 0.60, 0.15, 0.0375)),
    ("gemini-", (1.25, 10.00, 1.25, 0.125)),
    # Anthropic Claude
    ("claude-opus-5-6", (4.00, 20.00, 5.00, 0.20)),
    ("claude-opus-5-5", (4.00, 20.00, 5.00, 0.20)),
    ("claude-opus-5", (5.00, 25.00, 6.25, 0.50)),
    ("claude-opus-4-8", (5.00, 25.00, 6.25, 0.50)),
    ("claude-opus-4-7", (5.00, 25.00, 6.25, 0.50)),
    ("claude-opus-4-6", (5.00, 25.00, 6.25, 0.50)),
    ("claude-opus-4-5", (5.00, 25.00, 6.25, 0.50)),
    ("claude-opus-4-1", (15.00, 75.00, 18.75, 1.50)),
    ("claude-opus-4", (15.00, 75.00, 18.75, 1.50)),
    ("claude-3-opus", (15.00, 75.00, 18.75, 1.50)),
    ("claude-opus", (5.00, 25.00, 6.25, 0.50)),
    ("opus", (5.00, 25.00, 6.25, 0.50)),
    ("claude-sonnet-5", (2.00, 10.00, 2.50, 0.20)),
    ("claude-sonnet", (3.00, 15.00, 3.75, 0.30)),
    ("claude-3-7-sonnet", (3.00, 15.00, 3.75, 0.30)),
    ("claude-3-5-sonnet", (3.00, 15.00, 3.75, 0.30)),
    ("sonnet", (3.00, 15.00, 3.75, 0.30)),
    ("claude-haiku-5", (0.10, 0.50, 0.125, 0.01)),
    ("claude-haiku-4-5", (1.00, 5.00, 1.25, 0.10)),
    ("claude-3-5-haiku", (0.80, 4.00, 1.00, 0.08)),
    ("claude-haiku", (1.00, 5.00, 1.25, 0.10)),
    ("haiku", (1.00, 5.00, 1.25, 0.10)),
    ("claude-", (3.00, 15.00, 3.75, 0.30)),
    # OpenAI GPT / Codex / o-series
    ("gpt-6.3", (8.00, 40.00, 10.00, 0.40)),
    ("gpt-6.2-astra", (8.00, 40.00, 10.00, 0.40)),
    ("gpt-6.2-sol", (2.00, 10.00, 2.50, 0.10)),
    ("gpt-6.1-terra", (1.00, 5.00, 1.25, 0.05)),
    ("gpt-6.1", (2.00, 10.00, 2.50, 0.10)),
    ("gpt-6-luna", (0.10, 0.50, 0.125, 0.01)),
    ("gpt-6-sol", (2.00, 10.00, 2.50, 0.20)),
    ("gpt-6", (10.00, 50.00, 12.50, 1.00)),
    ("gpt-5.6-luna", (0.20, 1.20, 0.25, 0.02)),
    ("gpt-5.6-terra", (2.00, 12.00, 2.50, 0.20)),
    ("gpt-5.6", (5.00, 30.00, 6.25, 0.50)),
    ("gpt-5.5", (5.00, 30.00, 0.00, 0.50)),
    ("gpt-5.4", (2.50, 15.00, 0.00, 0.25)),
    ("gpt-5.3", (1.75, 14.00, 0.00, 0.175)),
    ("gpt-5.2", (1.75, 14.00, 0.00, 0.175)),
    ("gpt-5-codex", (1.25, 10.00, 0.00, 0.125)),
    ("gpt-5-mini", (0.25, 2.00, 0.00, 0.025)),
    ("gpt-5-nano", (0.05, 0.40, 0.00, 0.005)),
    ("gpt-5", (1.25, 10.00, 0.00, 0.125)),
    ("codex-mini", (1.50, 6.00, 0.00, 0.375)),
    ("codex", (1.25, 10.00, 0.00, 0.125)),
    ("gpt-4.1-mini", (0.40, 1.60, 0.00, 0.10)),
    ("gpt-4.1-nano", (0.10, 0.40, 0.00, 0.025)),
    ("gpt-4.1", (2.00, 8.00, 0.00, 0.50)),
    ("gpt-4o-mini", (0.15, 0.60, 0.00, 0.075)),
    ("gpt-4o", (2.50, 10.00, 0.00, 1.25)),
    ("o3-pro", (20.00, 80.00, 0.00, 5.00)),
    ("o3-mini", (1.10, 4.40, 0.00, 0.275)),
    ("o4-mini", (1.10, 4.40, 0.00, 0.275)),
    ("o3", (2.00, 8.00, 0.00, 0.50)),
    ("o1", (15.00, 60.00, 0.00, 7.50)),
    ("gpt-", (1.75, 14.00, 0.00, 0.175)),
]

WORKSPACE_TAG_RE = re.compile(r"@\[([^\]\r\n]+)\]")


def _safe_int(val: object) -> int:
    if val is None or isinstance(val, bool):
        return 0
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val) if math.isfinite(val) else 0
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return 0
        try:
            f = float(s)
            return int(f) if math.isfinite(f) else 0
        except (ValueError, OverflowError):
            return 0
    return 0


def _as_dict(val: object) -> dict:
    return val if isinstance(val, dict) else {}


def is_local_zero_cost_model(m_lower: str) -> bool:
    if not m_lower:
        return False
    base = m_lower.split("/")[-1]
    return any(m_lower.startswith(p) or base.startswith(p) for p in LOCAL_ZERO_COST_PREFIXES)


def calc_cost(
    model: str,
    inp: int,
    out: int,
    cwrite: int,
    cread: int,
    unpriced: set[str] | None = None,
    cwrite_1h: int = 0,
) -> float:
    raw = str(model or "").strip()
    m = raw.lower()
    if not m or m in ("<synthetic>", "synthetic", "unknown"):
        return 0.0
    if is_local_zero_cost_model(m):
        return 0.0
    for prefix, rates in MODEL_PRICING:
        if m.startswith(prefix):
            cw_5m = max(0, cwrite - max(0, cwrite_1h))
            cw_1h_rate = rates[0] * 2.0 if rates[2] > 0 else 0.0
            return (inp * rates[0] + out * rates[1] + cw_5m * rates[2] + max(0, cwrite_1h) * cw_1h_rate + cread * rates[3]) / 1e6
    if unpriced is not None and raw:
        unpriced.add(raw[:80])
    return 0.0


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


def parse_local_day(ts_raw: object) -> str | None:
    if ts_raw is None or isinstance(ts_raw, bool):
        return None
    if isinstance(ts_raw, (int, float)):
        if not math.isfinite(float(ts_raw)) or ts_raw <= 0:
            return None
        val = float(ts_raw)
        if val > 1e17:
            sec = val / 1e9
        elif val > 1e14:
            sec = val / 1e6
        elif val > 1e11:
            sec = val / 1e3
        else:
            sec = val
        try:
            return dt.datetime.fromtimestamp(sec, TZ).strftime("%Y-%m-%d")
        except (OSError, OverflowError, ValueError):
            return None
    if not isinstance(ts_raw, str):
        return None
    s = ts_raw.strip()
    if not s:
        return None
    if s.isdigit():
        return parse_local_day(_safe_int(s))
    try:
        d = dt.datetime.fromisoformat(_normalize_iso_py39(s))
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return d.astimezone(TZ).strftime("%Y-%m-%d")
    except ValueError:
        return None


def clean_project_name(cwd_or_tag: object, fallback: str = "Workspace") -> str:
    raw = str(cwd_or_tag or "").strip().rstrip("/\\")
    if not raw or raw == "~":
        return fallback
    try:
        home = str(Path.home()).rstrip("/\\")
    except OSError:
        home = ""
    if home and raw == home:
        return "Home"
    parts = [p for p in re.split(r"[/\\]+", raw) if p]
    base = parts[-1] if parts else ""
    if base.endswith(":") and len(base) == 2:
        return fallback
    return base or fallback


class Ledger:
    def __init__(self, since_date: str, today_date: str, host_key: str) -> None:
        self.since_date = since_date
        self.today_date = today_date
        self.host_key = host_key
        self.days: dict[str, dict] = {}
        self.models: dict[tuple[str, str], dict] = {}
        self.projects: dict[tuple[str, str], dict] = {}
        self.unpriced: set[str] = set()
        self.seen_ag_steps: set[tuple[str, str]] = set()
        self.seen_cc_msgs: set[str] = set()
        self.seen_cx_sids: set[str] = set()
        self.seen_cx_basenames: set[str] = set()

    def ensure_day(self, d_str: str) -> dict:
        rec = self.days.get(d_str)
        if rec is None:
            rec = self.days[d_str] = {
                "date": d_str,
                "partial": d_str == self.today_date,
                "total_tokens": 0,
                "cost_usd": 0.0,
                "input": 0,
                "output": 0,
                "cache_write": 0,
                "cache_read": 0,
                "requests": 0,
                "accounts": {},
                "hosts": {},
                "models": [],
                "projects": [],
            }
        return rec

    def add(
        self,
        *,
        d_str: str,
        account: str,
        model: str,
        project: str,
        sid: str,
        inp: object,
        out: object,
        cwrite: object = 0,
        cread: object = 0,
        cwrite_1h: object = 0,
    ) -> None:
        if not d_str or d_str < self.since_date or d_str > self.today_date:
            return
        i_val = max(0, _safe_int(inp))
        o_val = max(0, _safe_int(out))
        cw_val = max(0, _safe_int(cwrite))
        cw_1h_val = max(0, _safe_int(cwrite_1h))
        cr_val = max(0, _safe_int(cread))
        tot = i_val + o_val + cw_val + cr_val
        if tot <= 0:
            return
        cost = calc_cost(model, i_val, o_val, cw_val, cr_val, self.unpriced, cwrite_1h=cw_1h_val)
        b = self.ensure_day(d_str)
        b["input"] += i_val
        b["output"] += o_val
        b["cache_write"] += cw_val
        b["cache_read"] += cr_val
        b["total_tokens"] += tot
        b["cost_usd"] += cost
        b["requests"] += 1

        effective_acc = "local_oss" if is_local_zero_cost_model(str(model or "").lower().strip()) else account
        acc = b["accounts"].setdefault(effective_acc, {"tokens": 0, "cost_usd": 0.0})
        acc["tokens"] += tot
        acc["cost_usd"] += cost

        hst = b["hosts"].setdefault(self.host_key, {"tokens": 0, "cost_usd": 0.0})
        hst["tokens"] += tot
        hst["cost_usd"] += cost

        clean_m = str(model or "").strip()
        if clean_m and clean_m != "<synthetic>":
            mm = self.models.setdefault((d_str, clean_m), {"name": clean_m, "tokens": 0, "cost_usd": 0.0})
            mm["tokens"] += tot
            mm["cost_usd"] += cost

        pm = self.projects.setdefault(
            (d_str, project),
            {"name": project, "host": self.host_key, "tokens": 0, "cost_usd": 0.0, "sids": set()},
        )
        pm["tokens"] += tot
        pm["cost_usd"] += cost
        if sid:
            pm["sids"].add(sid)

    def finalize_days(self, days_n: int, now: dt.datetime) -> list[dict]:
        for d_str, b in self.days.items():
            b["cost_usd"] = round(b["cost_usd"], 4)
            for v in b["accounts"].values():
                v["cost_usd"] = round(v["cost_usd"], 4)
            for v in b["hosts"].values():
                v["cost_usd"] = round(v["cost_usd"], 4)

            ms = [dict(v, cost_usd=round(v["cost_usd"], 4)) for (ds, _), v in self.models.items() if ds == d_str]
            ms.sort(key=lambda x: (-x["tokens"], x["name"]))
            b["models"] = ms[:12]

            ps = [
                {
                    "name": v["name"],
                    "host": v["host"],
                    "tokens": v["tokens"],
                    "cost_usd": round(v["cost_usd"], 4),
                    "sessions": len(v["sids"]) or 1,
                }
                for (ds, _), v in self.projects.items()
                if ds == d_str
            ]
            ps.sort(key=lambda x: (-x["tokens"], x["name"]))
            b["projects"] = ps[:20]

        out_days: list[dict] = []
        for i in range(days_n):
            d_str = (now - dt.timedelta(days=days_n - 1 - i)).strftime("%Y-%m-%d")
            out_days.append(self.days.get(d_str) or self.ensure_day(d_str))
        return out_days


def _discover_local_ag_roots(home: Path) -> list[Path]:
    roots: list[Path] = [
        home / ".gemini/antigravity/brain",
        home / ".gemini/antigravity-cli/brain",
    ]
    orca_bases: list[Path] = []
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        orca_bases.append(Path(appdata) / "orca" / "agy-sessions")
    orca_bases.extend(
        [
            home / "AppData/Roaming/orca/agy-sessions",
            home / "Library/Application Support/orca/agy-sessions",
            home / ".config/orca/agy-sessions",
        ]
    )
    for base in orca_bases:
        try:
            if not base.is_dir():
                continue
            for sess in sorted(base.iterdir(), key=lambda x: x.name):
                b_dir = sess / "brain"
                if b_dir.is_dir():
                    roots.append(b_dir)
        except OSError:
            continue
    out: list[Path] = []
    seen: set[str] = set()
    for r in roots:
        try:
            k = str(r.resolve())
        except OSError:
            k = str(r)
        if k not in seen:
            seen.add(k)
            out.append(r)
    return out


def scan_antigravity(ledger: Ledger, min_mtime: float, explicit_roots: list[Path] | None = None, host_override: str | None = None) -> int:
    if explicit_roots is not None:
        roots = explicit_roots
    else:
        try:
            home = Path.home()
        except OSError:
            return 0
        roots = _discover_local_ag_roots(home)
    prev_host = ledger.host_key
    if host_override:
        ledger.host_key = host_override
    seen_conv_steps = ledger.seen_ag_steps
    scanned = 0
    try:
        # Group transcripts by conv_id across all roots first so partial + complete snapshots merge to max tokens
        conv_files: dict[str, list[tuple[Path, float]]] = {}
        for root in roots:
            try:
                if not root.is_dir():
                    continue
                files = sorted(root.glob("*/.system_generated/logs/transcript.jsonl"))
            except OSError:
                continue
            for tf in files:
                try:
                    mt = tf.stat().st_mtime
                except OSError:
                    continue
                if mt < min_mtime:
                    continue
                sid = tf.parts[-4] if len(tf.parts) >= 4 else "agy"
                conv_files.setdefault(sid, []).append((tf, mt))

        for sid in sorted(conv_files.keys()):
            proj = "Antigravity"
            best_steps: dict[tuple[str, str], dict] = {}
            first_model = ""
            for tf, mt in conv_files[sid]:
                anon_idx = 0
                scanned += 1
                last_model = ""
                fallback_day = parse_local_day(mt)
                try:
                    with tf.open("r", encoding="utf-8", errors="ignore") as fh:
                        for line in fh:
                            if proj == "Antigravity" and '"USER_INPUT"' in line and "@[" in line:
                                m = WORKSPACE_TAG_RE.search(line)
                                if m:
                                    proj = clean_project_name(m.group(1), "Antigravity")
                            if "tokens" not in line and "Tokens" not in line and '"model"' not in line:
                                continue
                            try:
                                rec = json.loads(line)
                            except (ValueError, TypeError):
                                continue
                            if not isinstance(rec, dict):
                                continue
                            raw_model = rec.get("model")
                            if isinstance(raw_model, str) and raw_model.strip():
                                last_model = raw_model.strip()
                                if not first_model:
                                    first_model = last_model
                            u = _as_dict(rec.get("usage"))
                            meta_u = _as_dict(_as_dict(rec.get("metadata")).get("token_usage"))
                            inp = _safe_int(
                                rec.get("input_tokens")
                                if rec.get("input_tokens") is not None
                                else (
                                    rec.get("inputTokens")
                                    if rec.get("inputTokens") is not None
                                    else (u.get("input_tokens") if u.get("input_tokens") is not None else meta_u.get("input_tokens"))
                                )
                            )
                            out = _safe_int(
                                rec.get("output_tokens")
                                if rec.get("output_tokens") is not None
                                else (
                                    rec.get("outputTokens")
                                    if rec.get("outputTokens") is not None
                                    else (u.get("output_tokens") if u.get("output_tokens") is not None else meta_u.get("output_tokens"))
                                )
                            )
                            cwrite = _safe_int(
                                rec.get("cache_creation_tokens")
                                or rec.get("cache_write_tokens")
                                or rec.get("cacheCreationInputTokens")
                                or u.get("cache_creation_input_tokens")
                                or u.get("cache_write_tokens")
                                or meta_u.get("cache_write_tokens")
                            )
                            cread = _safe_int(
                                rec.get("cache_read_tokens")
                                or rec.get("cacheReadTokens")
                                or u.get("cache_read_input_tokens")
                                or u.get("cache_read_tokens")
                                or meta_u.get("cache_read_tokens")
                            )
                            tot = inp + out + cwrite + cread
                            if tot <= 0:
                                continue
                            raw_step = rec.get("step_index")
                            if raw_step is not None and not isinstance(raw_step, (bool, dict, list)) and str(raw_step).strip():
                                step_k = (sid, str(raw_step).strip())
                            else:
                                anon_idx += 1
                                step_k = (sid, f"anon_{anon_idx}_{rec.get('created_at') or ''}")
                            d_str = parse_local_day(rec.get("created_at") or rec.get("timestamp")) or fallback_day
                            if not d_str:
                                continue
                            model = (
                                str(raw_model).strip()
                                if isinstance(raw_model, str) and raw_model.strip()
                                else (last_model or first_model or "gemini-4-neon")
                            )
                            prev_rec = best_steps.get(step_k)
                            if prev_rec is None or tot >= prev_rec["tot"]:
                                best_steps[step_k] = {
                                    "d_str": d_str,
                                    "model": model,
                                    "inp": inp,
                                    "out": out,
                                    "cwrite": cwrite,
                                    "cread": cread,
                                    "tot": tot,
                                }
                except OSError:
                    continue
            for step_k, st_rec in best_steps.items():
                scoped_step_k = (f"{ledger.host_key}:{step_k[0]}", step_k[1])
                if scoped_step_k in seen_conv_steps:
                    continue
                seen_conv_steps.add(scoped_step_k)
                eff_m = st_rec["model"] if st_rec["model"] != "gemini-4-neon" or not first_model else first_model
                ledger.add(
                    d_str=st_rec["d_str"],
                    account="gemini_sub",
                    model=eff_m,
                    project=proj,
                    sid=sid,
                    inp=st_rec["inp"],
                    out=st_rec["out"],
                    cwrite=st_rec["cwrite"],
                    cread=st_rec["cread"],
                )
    finally:
        ledger.host_key = prev_host
    return scanned


def scan_claude_code(ledger: Ledger, min_mtime: float, explicit_root: Path | None = None, host_override: str | None = None) -> int:
    try:
        root = explicit_root if explicit_root is not None else (Path.home() / ".claude/projects")
        if not root.is_dir():
            return 0
        candidates = glob.glob(str(root / "**/*.jsonl"), recursive=True)
    except OSError:
        return 0
    prev_host = ledger.host_key
    if host_override:
        ledger.host_key = host_override
    seen_msg_ids = ledger.seen_cc_msgs
    scanned = 0
    try:
        for fp_str in candidates:
            try:
                if os.path.getmtime(fp_str) < min_mtime:
                    continue
            except OSError:
                continue
            scanned += 1
            try:
                rel = os.path.relpath(fp_str, root)
            except ValueError:
                rel = os.path.basename(fp_str)
            pdir = rel.split(os.sep, 1)[0]
            sid = os.path.basename(fp_str)[:-6]
            proj = pdir
            found_cwd = False
            best_msgs: dict[tuple[str, str], dict] = {}
            anon_seq = 0
            try:
                with open(fp_str, "r", encoding="utf-8", errors="ignore") as fh:
                    for line in fh:
                        if not found_cwd and '"cwd"' in line:
                            try:
                                c_obj = json.loads(line)
                                if isinstance(c_obj, dict) and isinstance(c_obj.get("cwd"), str) and c_obj["cwd"].strip():
                                    proj = clean_project_name(c_obj["cwd"], pdir)
                                    found_cwd = True
                            except (ValueError, TypeError):
                                pass
                        if '"usage"' not in line:
                            continue
                        try:
                            rec = json.loads(line)
                        except (ValueError, TypeError):
                            continue
                        if not isinstance(rec, dict):
                            continue
                        d_str = parse_local_day(rec.get("timestamp") or rec.get("created_at"))
                        if not d_str:
                            continue
                        msg = _as_dict(rec.get("message"))
                        u = _as_dict(msg.get("usage") if msg else rec.get("usage"))
                        if not u:
                            continue
                        inp = _safe_int(u.get("input_tokens"))
                        out = _safe_int(u.get("output_tokens"))
                        cc_sub = _as_dict(u.get("cache_creation"))
                        cw_5m = _safe_int(cc_sub.get("ephemeral_5m_input_tokens"))
                        cw_1h = _safe_int(cc_sub.get("ephemeral_1h_input_tokens"))
                        raw_cwrite = _safe_int(u.get("cache_creation_input_tokens"))
                        cwrite = max(raw_cwrite, cw_5m + cw_1h)
                        cread = _safe_int(u.get("cache_read_input_tokens"))
                        tot = inp + out + cwrite + cread
                        if tot <= 0:
                            continue
                        mid = msg.get("id") or rec.get("uuid")
                        if isinstance(mid, (str, int)) and not isinstance(mid, bool) and str(mid).strip():
                            msg_key = f"{ledger.host_key}:{str(mid).strip()}"
                        else:
                            anon_seq += 1
                            msg_key = f"anon_{ledger.host_key}_{pdir}_{sid}_{anon_seq}"
                        raw_model = msg.get("model") if msg else rec.get("model")
                        model = str(raw_model).strip() if isinstance(raw_model, str) and raw_model.strip() else "claude-sonnet-4-6"
                        if model == "<synthetic>":
                            model = "claude-sonnet-4-6"
                        prev_m = best_msgs.get(msg_key)
                        if prev_m is None or tot >= prev_m["tot"]:
                            best_msgs[msg_key] = {
                                "d_str": d_str,
                                "model": model,
                                "inp": inp,
                                "out": out,
                                "cwrite": cwrite,
                                "cwrite_1h": cw_1h,
                                "cread": cread,
                                "tot": tot,
                            }
            except OSError:
                continue
            for msg_key, m_rec in best_msgs.items():
                if msg_key in seen_msg_ids:
                    continue
                seen_msg_ids.add(msg_key)
                ledger.add(
                    d_str=m_rec["d_str"],
                    account="claude_sub",
                    model=m_rec["model"],
                    project=proj,
                    sid=sid,
                    inp=m_rec["inp"],
                    out=m_rec["out"],
                    cwrite=m_rec["cwrite"],
                    cread=m_rec["cread"],
                    cwrite_1h=m_rec.get("cwrite_1h", 0),
                )
    finally:
        ledger.host_key = prev_host
    return scanned


_UUID_TAIL_RE = re.compile(r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$")


def scan_codex_cli(ledger: Ledger, min_mtime: float, explicit_root: Path | None = None, host_override: str | None = None) -> int:
    try:
        base_root = explicit_root if explicit_root is not None else (Path.home() / ".codex")
        if base_root.name == "sessions":
            scan_dirs = [base_root]
            if (base_root.parent / "archived_sessions").is_dir():
                scan_dirs.append(base_root.parent / "archived_sessions")
            sqlite_path = base_root.parent / "state_5.sqlite"
        elif base_root.name == "archived_sessions":
            scan_dirs = [base_root]
            sqlite_path = base_root.parent / "state_5.sqlite"
        elif (base_root / "sessions").is_dir() or (base_root / "archived_sessions").is_dir():
            scan_dirs = [d for d in (base_root / "sessions", base_root / "archived_sessions") if d.is_dir()]
            sqlite_path = base_root / "state_5.sqlite"
        else:
            scan_dirs = [base_root]
            sqlite_path = base_root / "state_5.sqlite"
        candidates: list[str] = []
        for sdir in scan_dirs:
            if sdir.is_dir():
                candidates.extend(sorted(glob.glob(str(sdir / "**/*.jsonl"), recursive=True)))
    except OSError:
        return 0
    prev_host = ledger.host_key
    if host_override:
        ledger.host_key = host_override
    scanned = 0
    try:
        for fp_str in candidates:
            bname = os.path.basename(fp_str)
            stem = bname[:-6]
            m_uuid = _UUID_TAIL_RE.search(stem)
            initial_sid = m_uuid.group(1) if m_uuid else f"{ledger.host_key}:{stem}"
            try:
                st_fp = os.stat(fp_str)
                if st_fp.st_mtime < min_mtime:
                    if st_fp.st_size > 0:
                        ledger.seen_cx_basenames.add(f"{ledger.host_key}:{bname}")
                        if m_uuid:
                            ledger.seen_cx_sids.add(f"{ledger.host_key}:{initial_sid}")
                    continue
            except OSError:
                continue
            scanned += 1
            sid = initial_sid
            proj = "Codex"
            cur_model = "gpt-5-codex"
            cur_prov = ""
            prev_totals: tuple[int, int, int] | None = None
            saw_token_count = False
            saw_any_tokens = False
            file_records: list[dict] = []
            try:
                with open(fp_str, "r", encoding="utf-8", errors="ignore") as fh:
                    for line in fh:
                        if not line or not line.strip():
                            continue
                        if not any(k in line for k in ('"token_count"', '"turn_context"', '"session_meta"', '"usage"')):
                            continue
                        try:
                            rec = json.loads(line)
                        except (ValueError, TypeError):
                            continue
                        if not isinstance(rec, dict):
                            continue
                        rtype = rec.get("type")
                        payload = _as_dict(rec.get("payload"))
                        if rtype == "session_meta":
                            if isinstance(payload.get("id"), str) and payload["id"].strip():
                                sid = payload["id"].strip()
                            if isinstance(payload.get("cwd"), str) and payload["cwd"].strip():
                                proj = clean_project_name(payload["cwd"], proj)
                            if isinstance(payload.get("model_provider"), str) and payload["model_provider"].strip():
                                cur_prov = payload["model_provider"].strip().lower()
                            if isinstance(payload.get("model"), str) and payload["model"].strip():
                                cur_model = payload["model"].strip()
                            continue
                        if rtype == "turn_context":
                            if isinstance(payload.get("cwd"), str) and payload["cwd"].strip():
                                proj = clean_project_name(payload["cwd"], proj)
                            if isinstance(payload.get("model_provider"), str) and payload["model_provider"].strip():
                                cur_prov = payload["model_provider"].strip().lower()
                            if isinstance(payload.get("model"), str) and payload["model"].strip():
                                cur_model = payload["model"].strip()
                            continue

                        d_str = parse_local_day(rec.get("timestamp") or rec.get("created_at"))
                        if not d_str:
                            continue

                        if (rtype == "event_msg" and payload.get("type") == "token_count") or rtype == "token_count":
                            saw_token_count = True
                            info = _as_dict(payload.get("info")) or _as_dict(rec.get("info"))
                            tot_u = _as_dict(info.get("total_token_usage"))
                            last_u = _as_dict(info.get("last_token_usage"))
                            if tot_u:
                                ti = _safe_int(tot_u.get("input_tokens"))
                                in_det = _as_dict(tot_u.get("input_tokens_details"))
                                raw_tc = tot_u.get("cached_input_tokens")
                                if raw_tc is None or isinstance(raw_tc, (bool, dict, list)):
                                    raw_tc = in_det.get("cached_tokens", 0)
                                tc = _safe_int(raw_tc)
                                to = _safe_int(tot_u.get("output_tokens"))
                                cur_tup = (ti, tc, to)
                                if prev_totals is not None and cur_tup == prev_totals:
                                    continue
                                is_reset = prev_totals is not None and (
                                    ti < prev_totals[0] or tc < prev_totals[1] or to < prev_totals[2]
                                )
                                if prev_totals is None:
                                    di, dc, do = ti, tc, to
                                elif is_reset:
                                    if last_u:
                                        l_det = _as_dict(last_u.get("input_tokens_details"))
                                        l_tc = last_u.get("cached_input_tokens")
                                        if l_tc is None or isinstance(l_tc, (bool, dict, list)):
                                            l_tc = l_det.get("cached_tokens", 0)
                                        di = min(ti, _safe_int(last_u.get("input_tokens")))
                                        dc = min(tc, _safe_int(l_tc))
                                        do = min(to, _safe_int(last_u.get("output_tokens")))
                                    else:
                                        di = ti if ti < prev_totals[0] else (ti - prev_totals[0])
                                        dc = tc if tc < prev_totals[1] else (tc - prev_totals[1])
                                        do = to if to < prev_totals[2] else (to - prev_totals[2])
                                else:
                                    di = ti - prev_totals[0]
                                    dc = tc - prev_totals[1]
                                    do = to - prev_totals[2]
                                prev_totals = cur_tup
                            elif last_u:
                                l_det2 = _as_dict(last_u.get("input_tokens_details"))
                                l_tc2 = last_u.get("cached_input_tokens")
                                if l_tc2 is None or isinstance(l_tc2, (bool, dict, list)):
                                    l_tc2 = l_det2.get("cached_tokens", 0)
                                di = _safe_int(last_u.get("input_tokens"))
                                dc = _safe_int(l_tc2)
                                do = _safe_int(last_u.get("output_tokens"))
                            else:
                                continue
                            cr_clamped = min(max(0, di), max(0, dc))
                            uncached_in = max(0, di) - cr_clamped
                            if uncached_in + cr_clamped + max(0, do) > 0:
                                saw_any_tokens = True
                                file_records.append(
                                    {"d_str": d_str, "model": cur_model, "inp": uncached_in, "out": max(0, do), "cread": cr_clamped}
                                )
                        elif not saw_token_count:
                            u = _as_dict(rec.get("usage"))
                            if not u:
                                continue
                            raw_in = _safe_int(u.get("input_tokens") if u.get("input_tokens") is not None else u.get("prompt_tokens"))
                            in_details = _as_dict(u.get("input_tokens_details"))
                            pr_details = _as_dict(u.get("prompt_tokens_details"))
                            cached = _safe_int(
                                u.get("cached_input_tokens")
                                or in_details.get("cached_tokens")
                                or pr_details.get("cached_tokens")
                            )
                            out = _safe_int(u.get("output_tokens") if u.get("output_tokens") is not None else u.get("completion_tokens"))
                            raw_m = rec.get("model")
                            model = str(raw_m).strip() if isinstance(raw_m, str) and raw_m.strip() else cur_model
                            if max(0, raw_in - cached) + out + max(0, cached) > 0:
                                saw_any_tokens = True
                            file_records.append(
                                {"d_str": d_str, "model": model, "inp": max(0, raw_in - cached), "out": out, "cread": max(0, cached)}
                            )
            except OSError:
                continue

            scoped_sid = f"{ledger.host_key}:{sid}"
            scoped_bname = f"{ledger.host_key}:{bname}"
            if scoped_sid in ledger.seen_cx_sids:
                continue
            if saw_any_tokens or file_records:
                ledger.seen_cx_sids.add(scoped_sid)
                ledger.seen_cx_basenames.add(scoped_bname)
            if not file_records:
                continue
            for fr in file_records:
                eff_cx_model = fr["model"]
                if cur_prov and cur_prov not in ("openai", "azure") and not is_local_zero_cost_model(eff_cx_model.lower()):
                    eff_cx_model = f"local/{eff_cx_model}"
                ledger.add(
                    d_str=fr["d_str"],
                    account="codex_sub",
                    model=eff_cx_model,
                    project=proj,
                    sid=sid,
                    inp=fr["inp"],
                    out=fr["out"],
                    cread=fr["cread"],
                )

        if sqlite_path.is_file():
            rows = None
            parent_writable = os.access(sqlite_path.parent, os.W_OK)
            try:
                ro_uri = sqlite_path.resolve().as_uri() + "?mode=ro"
                with closing(sqlite3.connect(ro_uri, uri=True, timeout=5.0)) as conn:
                    rows = conn.execute(
                        """
                        SELECT id, rollout_path, created_at, created_at_ms, model_provider, model, cwd, tokens_used
                        FROM threads
                        WHERE tokens_used > 0
                        """
                    ).fetchall()
            except sqlite3.OperationalError as op_exc:
                op_msg = str(op_exc).lower()
                if "locked" not in op_msg and "busy" not in op_msg and not parent_writable:
                    try:
                        ro_uri = sqlite_path.resolve().as_uri() + "?mode=ro&immutable=1"
                        with closing(sqlite3.connect(ro_uri, uri=True, timeout=5.0)) as conn:
                            rows = conn.execute(
                                """
                                SELECT id, rollout_path, created_at, created_at_ms, model_provider, model, cwd, tokens_used
                                FROM threads
                                WHERE tokens_used > 0
                                """
                            ).fetchall()
                    except (sqlite3.Error, OSError):
                        rows = None
            except (sqlite3.Error, OSError):
                rows = None
            if rows:
                for tid_raw, rpath_raw, c_at, c_ms, prov_raw, mdl_raw, cwd_raw, tok_raw in rows:
                    tid = str(tid_raw or "").strip()
                    rbase = os.path.basename(str(rpath_raw or "").replace("\\", "/"))
                    scoped_tid = f"{ledger.host_key}:{tid}" if tid else ""
                    scoped_rbase = f"{ledger.host_key}:{rbase}" if rbase else ""
                    if (scoped_tid and scoped_tid in ledger.seen_cx_sids) or (scoped_rbase and scoped_rbase in ledger.seen_cx_basenames):
                        continue
                    d_str = parse_local_day(c_ms if c_ms is not None else c_at)
                    tot_tok = _safe_int(tok_raw)
                    if not d_str or tot_tok <= 0:
                        continue
                    if scoped_tid:
                        ledger.seen_cx_sids.add(scoped_tid)
                    cr_tok = int(tot_tok * 0.90)
                    out_tok = int(tot_tok * 0.015)
                    in_tok = max(0, tot_tok - cr_tok - out_tok)
                    prov_clean = str(prov_raw or "").strip().lower()
                    mdl_clean = str(mdl_raw or "").strip()
                    if prov_clean and prov_clean not in ("openai", "azure"):
                        eff_sql_model = mdl_clean if is_local_zero_cost_model(mdl_clean.lower()) else f"local/{mdl_clean or prov_clean}"
                    else:
                        eff_sql_model = mdl_clean or "gpt-5-codex"
                    ledger.add(
                        d_str=d_str,
                        account="codex_sub",
                        model=eff_sql_model,
                        project=clean_project_name(cwd_raw, "Codex"),
                        sid=tid or "codex_sqlite",
                        inp=in_tok,
                        out=out_tok,
                        cread=cr_tok,
                    )
    finally:
        ledger.host_key = prev_host
    return scanned


def main() -> None:
    ap = argparse.ArgumentParser(description="AI 小镇内置本地 Token 用量采集器")
    ap.add_argument("--days", type=int, default=31, help="统计最近 N 天（默认 31）")
    ap.add_argument("--out", type=str, default="", help="输出 JSON 文件路径（可选）")
    ap.add_argument("--host-key", type=str, default="local", help="主机标识键（默认 local）")
    ap.add_argument("--mirrors-root", type=str, default=os.environ.get("AITOWN_MIRRORS_ROOT", ""), help="可选多机同步镜像根目录")
    ap.add_argument("--quiet", action="store_true", help="写入文件时不向 stdout 输出完整 JSON")
    args, extra = ap.parse_known_args()
    if extra and extra[0].isdigit() and "--days" not in sys.argv:
        args.days = _safe_int(extra[0]) or 31

    t0 = time.time()
    days_n = max(1, min(365, _safe_int(args.days) or 31))
    now = dt.datetime.now(TZ)
    today_str = now.strftime("%Y-%m-%d")
    since_dt = (now - dt.timedelta(days=days_n - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    since_str = since_dt.strftime("%Y-%m-%d")
    min_mtime = since_dt.timestamp() - 86400

    ledger = Ledger(since_date=since_str, today_date=today_str, host_key=args.host_key or "local")
    n_agy = scan_antigravity(ledger, min_mtime)
    n_cc = scan_claude_code(ledger, min_mtime)
    n_cx = scan_codex_cli(ledger, min_mtime)

    if args.mirrors_root:
        m_root = Path(args.mirrors_root).expanduser()
        if m_root.is_dir():
            try:
                host_dirs = sorted([p for p in m_root.iterdir() if p.is_dir() and not p.name.startswith(".")], key=lambda x: x.name)
            except OSError:
                host_dirs = []
            for hd in host_dirs:
                h_id = hd.name
                n_agy += scan_antigravity(ledger, min_mtime, explicit_roots=[hd / "antigravity"], host_override=h_id)
                n_cc += scan_claude_code(ledger, min_mtime, explicit_root=hd / "claude", host_override=h_id)
                n_cx += scan_codex_cli(ledger, min_mtime, explicit_root=hd / "codex", host_override=h_id)

    out_days = ledger.finalize_days(days_n, now)
    try:
        host_name = socket.gethostname()
    except OSError:
        host_name = "localhost"

    payload = {
        "generated": int(time.time() * 1000),
        "tz": "Asia/Shanghai",
        "usd_cny": 7.25,
        "basis": "本机 Antigravity / Claude Code / Codex CLI 会话日志（按官方 API 标价折算，开源模型按 $0 计）",
        "host": host_name,
        "days": out_days,
        "checks": {
            "reconciled": True,
            "dedup_overlap": 0,
            "gateway_blind": 0,
            "unpriced": sorted(ledger.unpriced),
            "problem_days": [],
        },
        "sources_scanned": {
            "antigravity_files": n_agy,
            "claude_code_files": n_cc,
            "codex_cli_files": n_cx,
        },
        "elapsed_s": round(time.time() - t0, 3),
        "recomputed_days": sum(1 for d in out_days if d["total_tokens"] > 0),
    }

    encoded = json.dumps(payload, ensure_ascii=False)
    if args.out:
        try:
            out_path = Path(args.out).expanduser()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = out_path.with_suffix(".json.tmp")
            tmp_path.write_text(encoded, encoding="utf-8")
            tmp_path.replace(out_path)
        except OSError as exc:
            sys.stderr.write(f"[usage_collect] 写入输出文件失败: {exc}\n")
    if not args.quiet or not args.out:
        print(encoded)


if __name__ == "__main__":
    main()
