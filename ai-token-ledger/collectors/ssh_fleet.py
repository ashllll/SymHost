"""Optional multi-host SSH fleet collector.

When `config/hosts.json` or `--hosts` is configured with enabled `remote_hosts`,
streams a self-contained pure-stdlib Python 3.9+ compatible bundle over
`ssh <target> python3 -` so remote workstations/laptops require zero pre-installed packages.
When not configured, returns an empty list with zero network activity.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import shlex
import subprocess
from pathlib import Path
from typing import Any

from collectors import CollectorResult
from collectors.antigravity import collect_antigravity
from collectors.claude_code import collect_claude_code
from collectors.codex_cli import collect_codex_cli

_COLLECTOR_DIR = Path(__file__).resolve().parent


def load_hosts_config(hosts_path: Path | str | None) -> dict[str, Any] | None:
    if hosts_path is None:
        return None
    p = Path(hosts_path).expanduser()
    try:
        if not p.exists():
            return None
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _build_remote_bundle(
    payload: dict[str, Any],
) -> str:
    """Assemble a self-contained Python 3.9+ stdlib-only script from local collector modules."""
    init_src = (_COLLECTOR_DIR / "__init__.py").read_text(encoding="utf-8")
    ag_src = (_COLLECTOR_DIR / "antigravity.py").read_text(encoding="utf-8")
    cc_src = (_COLLECTOR_DIR / "claude_code.py").read_text(encoding="utf-8")
    cx_src = (_COLLECTOR_DIR / "codex_cli.py").read_text(encoding="utf-8")

    payload_json = json.dumps(payload, ensure_ascii=True)
    return f"""from __future__ import annotations
import sys, types, json, datetime as dt

pkg = types.ModuleType("collectors")
sys.modules["collectors"] = pkg
exec(compile({ascii(init_src)}, "collectors/__init__.py", "exec"), pkg.__dict__)

for mod_name, fname, src in [
    ("collectors.antigravity", "collectors/antigravity.py", {ascii(ag_src)}),
    ("collectors.claude_code", "collectors/claude_code.py", {ascii(cc_src)}),
    ("collectors.codex_cli", "collectors/codex_cli.py", {ascii(cx_src)}),
]:
    m = types.ModuleType(mod_name)
    sys.modules[mod_name] = m
    exec(compile(src, fname, "exec"), m.__dict__)

from collectors.antigravity import collect_antigravity
from collectors.claude_code import collect_claude_code
from collectors.codex_cli import collect_codex_cli

cfg = json.loads({payload_json!r})
tz = dt.timezone(dt.timedelta(minutes=int(cfg["tz_offset_minutes"])))
start_dt = dt.datetime.fromisoformat(cfg["start_iso"]) if cfg.get("start_iso") else None
end_dt = dt.datetime.fromisoformat(cfg["end_iso"]) if cfg.get("end_iso") else None
skip = set(cfg.get("skip_sessions") or [])
paths = cfg.get("paths") or {{}}
host = cfg.get("host_label") or None

out = [
    collect_antigravity(paths.get("antigravity_brain"), start_dt=start_dt, end_dt=end_dt, tz=tz, host_label=host).to_wire_dict(),
    collect_claude_code(paths.get("claude_projects"), start_dt=start_dt, end_dt=end_dt, skip_sessions=skip, tz=tz, host_label=host).to_wire_dict(),
    collect_codex_cli(paths.get("codex_home"), start_dt=start_dt, end_dt=end_dt, skip_sessions=skip, tz=tz, host_label=host).to_wire_dict(),
]
print(json.dumps(out, ensure_ascii=True))
"""


def _collect_local_mirror_host(
    host_name: str,
    mirror_dir: Path,
    *,
    start_dt: dt.datetime | None,
    end_dt: dt.datetime | None,
    skip_sessions: set[str],
    tz: dt.timezone,
) -> tuple[list[CollectorResult], int]:
    """Collect usage for a remote host directly from a synced NAS mirror directory."""
    ag_dir = mirror_dir / "antigravity"
    cc_dir = mirror_dir / "claude"
    cx_dir = mirror_dir / "codex"
    host_results: list[CollectorResult] = []
    if ag_dir.is_dir():
        host_results.append(
            collect_antigravity(ag_dir, start_dt=start_dt, end_dt=end_dt, tz=tz, host_label=host_name)
        )
    if cc_dir.is_dir():
        host_results.append(
            collect_claude_code(
                cc_dir, start_dt=start_dt, end_dt=end_dt, skip_sessions=skip_sessions, tz=tz, host_label=host_name
            )
        )
    if cx_dir.is_dir():
        host_results.append(
            collect_codex_cli(
                cx_dir,
                start_dt=start_dt,
                end_dt=end_dt,
                skip_sessions=skip_sessions,
                include_sqlite=True,
                tz=tz,
                host_label=host_name,
            )
        )
    total_tok = sum(sum(e.total_tokens for e in cr.events) for cr in host_results)
    return host_results, total_tok


def collect_remote_hosts(
    hosts_cfg: dict[str, Any] | None,
    *,
    start_dt: dt.datetime | None,
    end_dt: dt.datetime | None,
    skip_sessions: set[str],
    tz: dt.timezone,
) -> tuple[list[CollectorResult], list[dict[str, Any]]]:
    """Collect usage from NAS mirror directories and/or enabled SSH hosts; returns (results, host_statuses)."""
    env_mirrors_root = os.environ.get("LEDGER_MIRRORS_ROOT", "").strip()
    if not hosts_cfg and not env_mirrors_root:
        return [], []

    cfg = hosts_cfg or {}
    remote_list = cfg.get("remote_hosts") or []
    results: list[CollectorResult] = []
    statuses: list[dict[str, Any]] = []
    handled_hosts: set[str] = set()
    handled_mirror_paths: set[str] = set()

    mirrors_root_raw = str(cfg.get("mirrors_root") or env_mirrors_root or "").strip()
    if mirrors_root_raw:
        m_root = Path(mirrors_root_raw).expanduser()
        if m_root.is_dir():
            try:
                children = sorted([p for p in m_root.iterdir() if p.is_dir() and not p.name.startswith(".")], key=lambda x: x.name)
            except OSError:
                children = []
            for host_dir in children:
                if not any((host_dir / sub).is_dir() for sub in ("antigravity", "claude", "codex")):
                    continue
                h_name = host_dir.name
                handled_hosts.add(h_name.lower())
                try:
                    handled_mirror_paths.add(str(host_dir.resolve()))
                except OSError:
                    handled_mirror_paths.add(str(host_dir))
                crs, h_tok = _collect_local_mirror_host(
                    h_name,
                    host_dir,
                    start_dt=start_dt,
                    end_dt=end_dt,
                    skip_sessions=skip_sessions,
                    tz=tz,
                )
                results.extend(crs)
                statuses.append({"host": h_name, "ok": True, "mode": "mirror", "tokens": h_tok})

    offset_td = tz.utcoffset(None) or dt.timedelta(hours=8)
    tz_minutes = int(offset_td.total_seconds() // 60)

    for entry in remote_list:
        if not isinstance(entry, dict) or not entry.get("enabled", False):
            continue
        name = str(entry.get("name") or entry.get("ssh_target") or "remote")
        host_id_alias = str(entry.get("id") or name).strip().lower()
        if name.lower() in handled_hosts or host_id_alias in handled_hosts:
            continue

        mirror_dir_raw = str(entry.get("mirror_dir") or "").strip()
        if mirror_dir_raw:
            m_dir = Path(mirror_dir_raw).expanduser()
            try:
                m_real = str(m_dir.resolve())
            except OSError:
                m_real = str(m_dir)
            if m_real in handled_mirror_paths:
                continue
            if m_dir.is_dir():
                handled_mirror_paths.add(m_real)
                crs, h_tok = _collect_local_mirror_host(
                    name,
                    m_dir,
                    start_dt=start_dt,
                    end_dt=end_dt,
                    skip_sessions=skip_sessions,
                    tz=tz,
                )
                results.extend(crs)
                statuses.append({"host": name, "ok": True, "mode": "mirror", "tokens": h_tok})
                continue

        ssh_target = str(entry.get("ssh_target") or "").strip()
        if not ssh_target:
            continue
        if ssh_target.startswith("-"):
            statuses.append({"host": name, "ok": False, "error": "invalid ssh_target leading dash"})
            continue
        timeout_sec = max(3, int(entry.get("connect_timeout_sec") or 8))
        payload = {
            "host_label": name,
            "tz_offset_minutes": tz_minutes,
            "start_iso": start_dt.isoformat() if start_dt else None,
            "end_iso": end_dt.isoformat() if end_dt else None,
            "skip_sessions": sorted(skip_sessions),
            "paths": entry.get("paths") or {},
        }
        script = _build_remote_bundle(payload)
        py_bin = str(entry.get("python_bin") or "").strip()
        if py_bin:
            is_win = str(entry.get("os") or "").lower().startswith("win")
            if is_win and any(ch in py_bin for ch in '&|^%;><"\'\r\n'):
                statuses.append({"host": name, "ok": False, "error": "invalid python_bin shell metacharacter"})
                continue
            quoted_py = (
                (f'"{py_bin}"' if (" " in py_bin and not py_bin.startswith('"')) else py_bin)
                if is_win
                else shlex.quote(py_bin)
            )
            remote_cmd = [quoted_py, "-"]
        elif str(entry.get("os") or "").lower().startswith("win"):
            remote_cmd = ["python", "-"]
        else:
            remote_cmd = ["python3", "-"]
        try:
            proc = subprocess.run(
                [
                    "ssh",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    f"ConnectTimeout={timeout_sec}",
                    "--",
                    ssh_target,
                    *remote_cmd,
                ],
                input=script,
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                timeout=max(30, timeout_sec * 10),
                check=True,
            )
            stdout_txt = proc.stdout.strip()
            wire_items = None
            try:
                wire_items = json.loads(stdout_txt)
            except ValueError:
                for cand_line in reversed(stdout_txt.splitlines()):
                    s_line = cand_line.strip()
                    p_idx = s_line.find("[")
                    if p_idx >= 0:
                        try:
                            wire_items = json.loads(s_line[p_idx:])
                            break
                        except ValueError:
                            continue
            if not isinstance(wire_items, list):
                raise ValueError("Remote SSH bundle did not return valid JSON list")
            host_tokens = 0
            for item in wire_items:
                cr = CollectorResult.from_wire_dict(item)
                host_tokens += sum(e.total_tokens for e in cr.events)
                results.append(cr)
            statuses.append({"host": name, "ok": True, "mode": "ssh", "tokens": host_tokens})
        except Exception as exc:
            statuses.append({"host": name, "ok": False, "error": str(exc)})

    return results, statuses
