#!/usr/bin/env python3
"""AI 小镇桌面日光亮色总控台 v4 后端服务（默认监听 :8880）。

零私人拓扑硬编码：
- 默认无需任何外部配置，启动即自动探测并展示当前本机 Mac 的 CPU / 统一内存 / GPU / 磁盘分区、
  用户级 LaunchAgents 守护进程、本机 Antigravity 实时会话与本地项目工作区；
- 多机用户复制 ../config/hosts.example.json 为 ../config/hosts.json 即可扩展 2~N 台 Mac / Windows GPU / Linux / NAS 集群！

用法：
  python3 server.py [端口，默认 8880]
"""
from __future__ import annotations

import glob
import hmac
import json
import os
import platform
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATIC = HERE / "static"
FLEET_DIR = HERE.parent / "fleet"
if str(FLEET_DIR) not in sys.path:
    sys.path.insert(0, str(FLEET_DIR))

import crew as C  # noqa: E402
import edge_hub  # noqa: E402
import watch  # noqa: E402
import zones as Z  # noqa: E402
try:
    import fleet_agent  # noqa: E402
except Exception:
    fleet_agent = None

PORT = (
    int(sys.argv[1])
    if (__name__ == "__main__" and len(sys.argv) > 1 and sys.argv[1].isdigit())
    else int(os.environ.get("TOWN_PORT", os.environ.get("PORT", "8880")))
)
CACHE_DIR = Path(os.environ.get("AITOWN_CONSOLE_CACHE", str(Path.home() / ".cache" / "aitown-web-console")))
MIRRORS_ROOT = Path(os.environ.get("AITOWN_MIRRORS_ROOT", str(CACHE_DIR / "mirrors"))).expanduser()
RECALL_HUB_DB = Path(os.environ.get("AITOWN_RECALL_HUB_DB", str(CACHE_DIR / "recall_hub.db"))).expanduser()
EDGE_TOKEN = os.environ.get("AITOWN_EDGE_TOKEN", "").strip()
EDGE_HEARTBEATS = edge_hub.EdgeHeartbeatStore(CACHE_DIR / "edge_heartbeats.json")
EDGE_MIRRORS = edge_hub.EdgeMirrorStore(MIRRORS_ROOT)
RECALL_HUB = edge_hub.RecallHubStore(RECALL_HUB_DB)
WATCH_URL = os.getenv("AITOWN_PORTAL_URL", "").strip()
VIEWERS = watch.Viewers(os.getenv("AITOWN_VIEW_KEY_SHA256", ""), CACHE_DIR / "viewer-sessions")
BOARD = watch.Board(CACHE_DIR / "watch-history.json")
LAST_SEEN = CACHE_DIR / "last_seen.json"
CATALOG = HERE / "catalog.json" if (HERE / "catalog.json").is_file() else (HERE / "catalog.example.json")
NOPROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))

CONFIG_CANDIDATES = [
    Path(os.environ["AITOWN_HOSTS_CONFIG"]) if os.environ.get("AITOWN_HOSTS_CONFIG") else None,
    HERE.parent / "config" / "hosts.json",
    HERE / "hosts.json",
]

REMOTE_PY = 'for p in /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do [ -x "$p" ] && exec "$p" -; done'
SKILL_CALL_RE = re.compile(r'(?:Path"?:\s*"[^"]*?/skills/|python3?\s+[^\n"]*?/skills/)([a-zA-Z0-9_-]+)/')


def detect_local_hardware() -> tuple[str, str, str]:
    """按 platform.system() 动态识别当前主机硬件规格，返回 (kind, spec_str, default_img)。"""
    sys_name = platform.system()
    if sys_name == "Darwin":
        if fleet_agent is not None:
            try:
                spec, img = fleet_agent.detect_mac_spec()
                return "mac", spec, img
            except Exception:
                pass
        return "mac", f"macOS ({platform.machine()})", "mac-studio.webp"

    if sys_name == "Linux":
        cpu_model = platform.processor() or platform.machine() or "Linux CPU"
        mem_gb = 0
        try:
            with open("/proc/cpuinfo", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    if line.lower().startswith("model name") and ":" in line:
                        cpu_model = line.split(":", 1)[1].strip()
                        break
        except OSError:
            pass
        try:
            with open("/proc/meminfo", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    if line.startswith("MemTotal:") and ":" in line:
                        kb = int(line.split(":", 1)[1].strip().split()[0])
                        mem_gb = round(kb / (1024 ** 2))
                        break
        except (OSError, ValueError):
            pass
        spec = f"{cpu_model} · {mem_gb} GB" if mem_gb else cpu_model
        has_nvidia = False
        if fleet_agent is not None:
            try:
                has_nvidia = fleet_agent.nvidia_sample() is not None
            except Exception:
                has_nvidia = False
        return ("gpu" if has_nvidia else "linux"), spec, ("rtx5090.webp" if has_nvidia else "mac-studio.webp")

    if sys_name == "Windows":
        cpu_model = platform.processor() or platform.machine() or "Windows PC"
        return "windows", cpu_model, "rtx5090.webp"

    return "local", f"{sys_name} ({platform.machine()})", "mac-studio.webp"


def load_topology_config() -> dict:
    for p in CONFIG_CANDIDATES:
        if p and p.is_file():
            try:
                cfg = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(cfg, dict) and cfg.get("hosts"):
                    return cfg
            except Exception:
                pass

    hostname = socket.gethostname().split(".")[0] or "LocalHost"
    hw_kind, spec, default_img = detect_local_hardware()

    mounts = ["C:\\"] if platform.system() == "Windows" else ["/"]
    if platform.system() == "Darwin":
        vols_root = Path("/Volumes")
        if vols_root.is_dir():
            try:
                for child in sorted(vols_root.iterdir()):
                    if child.is_dir() and not child.is_symlink() and not child.name.startswith("."):
                        mounts.append(str(child))
            except OSError:
                pass

    return {
        "projects_dir": os.environ.get("AITOWN_PROJECTS_DIR", "~/Projects"),
        "fleet_url": os.environ.get("AITOWN_FLEET_URL", ""),
        "hub_url": os.environ.get("AITOWN_HUB_URL", ""),
        "launchd_prefixes": [],
        "hosts": [
            {
                "id": "local",
                "name": hostname,
                "code": "LC",
                "shortRole": f"本机工作站 · {spec}",
                "role": f"本机工作站（{spec}）· 本地会话、守护服务与存储监控",
                "spec": spec,
                "kind": "mac" if hw_kind in ("mac", "linux", "windows", "local") else hw_kind,
                "os_kind": hw_kind,
                "local": True,
                "host": "127.0.0.1",
                "agent_port": 18801,
                "image": default_img,
                "mounts": mounts[:4],
            }
        ],
        "projects": [],
    }


CFG = load_topology_config()
PROJECTS_DIR = Path(os.path.expanduser(str(CFG.get("projects_dir") or "~/Projects")))
HOSTS: list[dict] = CFG.get("hosts") or []
HUB_BASE = str(CFG.get("hub_url") or "").rstrip("/")

lock = threading.Lock()
live_lock = threading.Lock()
session_idx_lock = threading.Lock()
usage_lock = threading.Lock()
cache: dict = {"world": None, "t": 0}
live: dict = {"data": None}
skill_cache: dict = {"data": None}


def sh(cmd: list[str], timeout: int = 20, stdin: str | None = None, env: dict | None = None) -> tuple[int, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, input=stdin, env=env)
        return r.returncode, r.stdout
    except Exception:
        return 1, ""


def ssh(target: str, cmd: str, timeout: int = 20, stdin: str | None = None) -> tuple[int, str]:
    return sh(["ssh", "-o", "ConnectTimeout=4", "-o", "BatchMode=yes", target, cmd], timeout, stdin)


def port_open(host: str, port: int, timeout: float = 1.2) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def resolve_host(h: dict) -> str:
    raw = str(h.get("host") or "127.0.0.1")
    try:
        return socket.gethostbyname(raw)
    except OSError:
        return str(h.get("fallback") or raw)


def host_reachable(h: dict) -> bool:
    if h.get("local"):
        return True
    hb = EDGE_HEARTBEATS.get(str(h.get("id") or ""))
    if EDGE_HEARTBEATS.is_online(hb):
        return True
    ip = resolve_host(h)
    return port_open(ip, 22, 1.0) or port_open(ip, int(h.get("agent_port") or 18801), 1.0)


def _sanitize_asset_img(raw: str, default_name: str) -> str:
    s = str(raw or "").strip()
    if s.startswith("/v3/assets/"):
        s = s[len("/v3/assets/"):]
    base = os.path.basename(s)
    if not base or not re.match(r"^[A-Za-z0-9._-]{1,64}$", base):
        base = default_name
    return f"/v3/assets/{base}"


def build_nodes_meta() -> list[dict]:
    nodes = []
    seen_ids: set[str] = set()
    for idx, h in enumerate(HOSTS):
        seen_ids.add(h["id"])
        kind = h.get("kind") or "mac"
        default_img = "rtx5090.webp" if kind == "gpu" else "mac-studio.webp"
        img = _sanitize_asset_img(h.get("image") or "", default_img)
        fans = []
        for f in h.get("fans") or []:
            if not isinstance(f, dict):
                continue
            raw_src = str(f.get("src") or "").strip()
            src = _sanitize_asset_img(raw_src, "fan.webp") if raw_src else ""
            fans.append({**f, "src": src})
        nodes.append({
            "id": h["id"],
            "name": h.get("name") or h["id"],
            "code": h.get("code") or f"N{idx + 1}",
            "shortRole": h.get("shortRole") or h.get("role") or "计算节点",
            "role": h.get("role") or h.get("shortRole") or "计算节点",
            "spec": h.get("spec") or "",
            "kind": kind,
            "local": bool(h.get("local")),
            "img": img,
            "nas": int(h["nas_slots"]) if h.get("nas_slots") else (4 if kind.startswith("nas") else 0),
            "fans": fans,
        })
    for extra_id in EDGE_HEARTBEATS.list_ids():
        if extra_id in seen_ids:
            continue
        meta = EDGE_HEARTBEATS.to_node_meta(extra_id, len(nodes) + 1)
        if meta:
            seen_ids.add(extra_id)
            nodes.append(meta)
    return nodes


def collect_inventory_for(h: dict) -> list[dict] | None:
    if h.get("kind") != "mac" or (h.get("local") and platform.system() != "Darwin"):
        return []
    prefixes = ",".join(CFG.get("launchd_prefixes") or [])
    if h.get("local"):
        env = dict(os.environ)
        if prefixes:
            env["AITOWN_LAUNCHD_PREFIXES"] = prefixes
        rc, out = sh([sys.executable, str(HERE / "inventory.py")], 20, env=env)
    else:
        if not host_reachable(h):
            return [] if h.get("standby_when_offline") else None
        script = (HERE / "inventory.py").read_text(encoding="utf-8")
        cmd = (f"AITOWN_LAUNCHD_PREFIXES='{prefixes}' " if prefixes else "") + REMOTE_PY
        rc, out = ssh(str(h.get("ssh") or h.get("host")), cmd, 25, script)
    try:
        return json.loads(out) if rc == 0 and out else []
    except ValueError:
        return None


def collect_windows_tasks(h: dict) -> dict | None:
    ip = resolve_host(h)
    if not port_open(ip, 22, 0.9):
        return None
    ps_script = (HERE / "win_inventory.ps1").read_text(encoding="utf-8").strip()
    rc, out = ssh(str(h.get("ssh") or ip), "powershell -NoProfile -NonInteractive -Command -", 30, ps_script)
    try:
        return json.loads(out[out.find("{"):]) if rc == 0 and "{" in out else None
    except ValueError:
        return None


def collect_nas_tasks(h: dict) -> dict | None:
    if h.get("local"):
        if not any(Path(p).is_file() for p in ("/bin/systemctl", "/usr/bin/systemctl")):
            return None
        rc, out = sh(
            [
                "sh",
                "-c",
                'for t in /etc/systemd/system/*.timer; do [ -e "$t" ] || continue; n=$(basename $t .timer); echo "@@T $n"; '
                "systemctl show $n.timer -p LastTriggerUSec -p TimersMonotonic -p ActiveState -p UnitFileState; "
                "systemctl show $n.service -p Result -p ExecStart; done",
            ],
            10,
        )
        return C.parse_fnos(out) if rc == 0 and out else None
    target = str(h.get("ssh") or h.get("host") or "")
    if not target or not host_reachable(h):
        return None
    if h.get("kind") == "nas-synology":
        rc, out = ssh(
            target,
            'cd /usr/syno/etc/synoschedule.d/root && for f in *.task; do echo "@@ $f"; cat "$f"; echo; done; echo @@CRON; cat /etc/crontab',
            20,
        )
        return C.parse_synology(out) if rc == 0 else None
    cmd = (
        'for t in /etc/systemd/system/*.timer; do [ -e "$t" ] || continue; n=$(basename $t .timer); echo "@@T $n"; '
        'systemctl show $n.timer -p LastTriggerUSec -p TimersMonotonic -p ActiveState -p UnitFileState; '
        'systemctl show $n.service -p Result -p ExecStart; done; echo @@C; '
        'ps -eo pid,lstart,cgroup:120,args --no-headers | grep -E "docker-[0-9a-f]{12}" | grep -v grep'
    )
    rc, out = ssh(target, cmd, 20)
    return C.parse_fnos(out) if out else None


def collect_nas_live(h: dict) -> dict | None:
    target = str(h.get("ssh") or h.get("host") or "")
    if not target or not host_reachable(h):
        return None
    rc, out = ssh(target, "PY=$(command -v python3 || echo /bin/python3); $PY -", 15, (HERE / "nas_live.py").read_text(encoding="utf-8"))
    try:
        return json.loads(out) if rc == 0 and out else None
    except ValueError:
        return None


def collect_win_live(h: dict) -> dict | None:
    hb_hw = EDGE_HEARTBEATS.to_hw_entry(str(h.get("id") or ""))
    if hb_hw is not None:
        return hb_hw
    ip = resolve_host(h)
    if not port_open(ip, 22, 0.8):
        return None
    ps_script = (HERE / "win_live.ps1").read_text(encoding="utf-8").strip()
    rc, out = ssh(str(h.get("ssh") or ip), "powershell -NoProfile -NonInteractive -Command -", 12, ps_script)
    try:
        d = json.loads(out[out.find("{"):])
    except Exception:
        return None
    g = [x.strip() for x in (d.get("gpu") or "").split(",")]
    if len(g) >= 6:
        d["gpu"] = {
            "name": g[0],
            "util": float(g[1]),
            "mem_used": float(g[2]) * (1024 ** 2),
            "mem_total": float(g[3]) * (1024 ** 2),
            "power": float(g[4]),
            "temp": float(g[5]),
        }
    d["mem_used"] = d.get("mem_total", 0) - d.pop("mem_free", 0)
    for v in d.get("vols") or []:
        v["used"] = v["total"] - v["avail"]
    d["time"] = int(time.time())
    return d


def local_host_fleet_entry(h: dict, sess_summary: dict | None = None) -> dict:
    if fleet_agent is None:
        return {"id": h["id"], "name": h.get("name", h["id"]), "online": True, "busy": False, "stats": []}
    snap = fleet_agent.collect_local_snapshot(h["id"], h.get("probe_ports") or [], use_macmon=False)
    mem_used_gb = round((snap.get("mem_used") or 0) / (1024 ** 3), 1)
    mem_tot_gb = max(1, round((snap.get("mem_total") or 1) / (1024 ** 3)))
    mem_pct = round(mem_used_gb / mem_tot_gb * 100, 1)
    cpu_val = snap.get("cpu") if snap.get("cpu") is not None else 0
    nv_gpu = snap.get("gpu") if isinstance(snap.get("gpu"), dict) else None
    gpu_val = nv_gpu.get("util") if nv_gpu else snap.get("gpu_util")
    is_mac = platform.system() == "Darwin"
    mem_note = "统一内存" if is_mac else "系统内存"
    local_cnt = (sess_summary or {}).get("local_counts") or (sess_summary or {}).get("counts") or {}
    busy_sess = int(local_cnt.get("busy") or 0)
    sess_24h = int(local_cnt.get("sessions24h") or 0)
    return {
        "id": h["id"],
        "name": h.get("name") or h["id"],
        "role": h.get("shortRole") or h.get("role") or "",
        "spec": h.get("spec") or "",
        "online": True,
        "busy": cpu_val >= 60 or busy_sess > 0,
        "assignment": f"{busy_sess} 个活跃会话" if busy_sess else "本机在线运行中",
        "stats": [
            {"label": "CPU", "value": cpu_val, "unit": "%", "note": "实时负载", "meter": cpu_val},
            {"label": "内存", "value": mem_used_gb, "unit": f"/ {mem_tot_gb} GB", "note": mem_note, "meter": mem_pct},
            {"label": "GPU", "value": gpu_val if gpu_val is not None else 0, "unit": "%", "note": nv_gpu.get("name", "图形核心") if nv_gpu else "图形核心", "meter": gpu_val or 0},
            {"label": "磁盘可用", "value": snap.get("disk_free_gb", "—"), "unit": "GB", "note": "系统卷", "meter": None},
            {"label": "活跃会话", "value": busy_sess, "unit": "", "note": f"24h 共 {sess_24h} 个会话", "meter": None},
        ],
        "ov": {
            "cpu": cpu_val,
            "mem": [mem_used_gb, mem_tot_gb],
            "gpu": gpu_val,
            "vram": [round(nv_gpu["mem_used"] / 1024, 1), round(nv_gpu["mem_total"] / 1024, 1)] if nv_gpu and nv_gpu.get("mem_total") else [mem_used_gb, mem_tot_gb],
            "vram_unified": is_mac and not nv_gpu,
        },
    }


def collect_fleet(sess_summary: dict | None = None) -> dict:
    out: dict = {}
    fleet_url = str(CFG.get("fleet_url") or "").strip()
    if fleet_url:
        try:
            with NOPROXY.open(fleet_url, timeout=2.0) as r:
                raw_ms = json.loads(r.read()).get("machines") or []
                out = {m["id"]: m for m in raw_ms if m.get("id")}
        except Exception:
            out = {}

    configured_ids: set[str] = set()
    for h in HOSTS:
        hid = h["id"]
        configured_ids.add(hid)
        if h.get("local") and (hid not in out or not out[hid].get("online")):
            out[hid] = local_host_fleet_entry(h, sess_summary)
        elif not h.get("local"):
            hb_entry = EDGE_HEARTBEATS.to_fleet_entry(hid, override_meta=h)
            if hb_entry is not None:
                out[hid] = hb_entry
            elif h.get("standby_when_offline") and hid in out and not host_reachable(h):
                out[hid]["online"] = False

    for extra_id in EDGE_HEARTBEATS.list_ids():
        if extra_id not in configured_ids:
            hb_entry = EDGE_HEARTBEATS.to_fleet_entry(extra_id)
            if hb_entry is not None:
                out[extra_id] = hb_entry
    return out


def _local_agy_brain_roots(home: Path) -> list[Path]:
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
    for ob in orca_bases:
        try:
            if ob.is_dir():
                for sess in sorted(ob.iterdir(), key=lambda x: x.name):
                    b_sub = sess / "brain"
                    if b_sub.is_dir():
                        roots.append(b_sub)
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


def _resolve_machine_display_name(host_id: str) -> str:
    for h in HOSTS:
        if h.get("id") == host_id:
            return str(h.get("name") or host_id)
    hb = EDGE_HEARTBEATS.get(host_id)
    if hb and hb.get("name"):
        return str(hb["name"])
    return host_id


_UI_UUID_TAIL_RE = re.compile(r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$")
_UI_CLAUDE_SUBAGENT_RE = re.compile(r"^agent-[A-Za-z0-9_-]+\.jsonl(?:\..*)?$")


def _is_claude_subagent_file(p: Path) -> bool:
    return "subagents" in {pt.lower() for pt in p.parts} or bool(_UI_CLAUDE_SUBAGENT_RE.match(p.name))


def _codex_ui_sid(p: Path) -> str:
    m = _UI_UUID_TAIL_RE.search(p.stem)
    return m.group(1) if m else p.stem


def scan_local_antigravity_sessions() -> dict:
    """零外部依赖扫描本机（含 Orca）及 NAS 镜像仓下 PC/Mac 的 Antigravity / Claude Code / Codex CLI 会话目录。"""
    home = Path.home()
    agy_roots = _local_agy_brain_roots(home)
    now = time.time()
    day_ago = now - 86400
    local_id = next((h["id"] for h in HOSTS if h.get("local")), "local")
    local_name = next((h.get("name") or h["id"] for h in HOSTS if h.get("local")), "LocalHost")
    candidates: list[tuple[float, str, str, Path, str, str]] = []

    for root in agy_roots:
        if not root.is_dir():
            continue
        for tf in root.glob("*/.system_generated/logs/transcript.jsonl"):
            try:
                candidates.append((tf.stat().st_mtime, "Antigravity", tf.parts[-4], tf, local_id, local_name))
            except OSError:
                continue

    cc_root = home / ".claude/projects"
    if cc_root.is_dir():
        for fp_s in glob.glob(str(cc_root / "**/*.jsonl"), recursive=True):
            try:
                p_obj = Path(fp_s)
                if _is_claude_subagent_file(p_obj):
                    continue
                candidates.append((p_obj.stat().st_mtime, "Claude Code", p_obj.stem, p_obj, local_id, local_name))
            except OSError:
                continue

    for cx_sub in (".codex/sessions", ".codex/archived_sessions"):
        cx_root = home / cx_sub
        if cx_root.is_dir():
            for fp_s in glob.glob(str(cx_root / "**/*.jsonl"), recursive=True):
                try:
                    p_obj = Path(fp_s)
                    candidates.append((p_obj.stat().st_mtime, "Codex CLI", _codex_ui_sid(p_obj), p_obj, local_id, local_name))
                except OSError:
                    continue

    if MIRRORS_ROOT.is_dir():
        try:
            mirror_hosts = sorted([p for p in MIRRORS_ROOT.iterdir() if p.is_dir() and not p.name.startswith(".")], key=lambda x: x.name)
        except OSError:
            mirror_hosts = []
        for mh in mirror_hosts:
            m_id = mh.name
            m_name = _resolve_machine_display_name(m_id)
            m_ag = mh / "antigravity"
            if m_ag.is_dir():
                for tf in m_ag.glob("*/.system_generated/logs/transcript.jsonl"):
                    try:
                        candidates.append((tf.stat().st_mtime, "Antigravity", tf.parts[-4], tf, m_id, m_name))
                    except OSError:
                        continue
            m_cc = mh / "claude"
            if m_cc.is_dir():
                for fp in m_cc.rglob("*.jsonl"):
                    try:
                        if _is_claude_subagent_file(fp):
                            continue
                        candidates.append((fp.stat().st_mtime, "Claude Code", fp.stem, fp, m_id, m_name))
                    except OSError:
                        continue
            m_cx = mh / "codex"
            if m_cx.is_dir():
                for fp in m_cx.rglob("*.jsonl"):
                    try:
                        candidates.append((fp.stat().st_mtime, "Codex CLI", _codex_ui_sid(fp), fp, m_id, m_name))
                    except OSError:
                        continue

    candidates.sort(key=lambda x: -x[0])
    seen_24h_keys: set[tuple[str, str, str]] = set()
    seen_busy_keys: set[tuple[str, str, str]] = set()
    seen_local_24h_keys: set[tuple[str, str, str]] = set()
    seen_local_busy_keys: set[tuple[str, str, str]] = set()
    seen_all_keys: set[tuple[str, str, str]] = set()
    for mt, ag_lbl_c, sid_c, _, m_id_c, _ in candidates:
        ck = (m_id_c, ag_lbl_c, sid_c)
        seen_all_keys.add(ck)
        is_local_node = m_id_c == local_id
        busy_win_c = 90 if is_local_node else 150
        if mt >= day_ago:
            seen_24h_keys.add(ck)
            if is_local_node:
                seen_local_24h_keys.add(ck)
        if (now - mt) <= busy_win_c and (is_local_node or EDGE_HEARTBEATS.is_online(EDGE_HEARTBEATS.get(m_id_c))):
            seen_busy_keys.add(ck)
            if is_local_node:
                seen_local_busy_keys.add(ck)
    sessions_24h = len(seen_24h_keys)
    busy_count = len(seen_busy_keys)
    items = []
    seen_item_keys: set[tuple[str, str, str]] = set()
    used_ui_sids: set[str] = set()

    for mt, agent_label, raw_sid, tf, m_id, m_name in candidates:
        item_k = (m_id, agent_label, raw_sid)
        if item_k in seen_item_keys:
            continue
        seen_item_keys.add(item_k)
        if len(items) >= 24:
            break
        sid = raw_sid if raw_sid not in used_ui_sids else f"{m_id}__{raw_sid}"
        used_ui_sids.add(sid)
        is_local_item = m_id == local_id
        busy_win = 90 if is_local_item else 150
        is_busy = (now - mt) <= busy_win and (is_local_item or EDGE_HEARTBEATS.is_online(EDGE_HEARTBEATS.get(m_id)))
        title = f"{agent_label} · {sid[:8]}"
        project = ""
        try:
            with tf.open("r", encoding="utf-8", errors="ignore") as fh:
                for idx, line in enumerate(fh):
                    if idx > 120:
                        break
                    if not line.startswith("{"):
                        continue
                    try:
                        d = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(d, dict):
                        continue
                    if not project:
                        cwd_v = d.get("cwd") or (d.get("payload") if isinstance(d.get("payload"), dict) else {}).get("cwd")
                        if isinstance(cwd_v, str) and cwd_v.strip():
                            parts_cwd = [p for p in re.split(r"[/\\]+", cwd_v.strip()) if p]
                            project = parts_cwd[-1] if parts_cwd else ""
                    raw_c = ""
                    rtype_d = d.get("type")
                    payload_d = d.get("payload") if isinstance(d.get("payload"), dict) else {}
                    if rtype_d in ("USER_INPUT", "user"):
                        msg_obj = d.get("message") if isinstance(d.get("message"), dict) else {}
                        msg_cnt = msg_obj.get("content")
                        if isinstance(msg_cnt, list):
                            msg_cnt = " ".join(x.get("text", "") for x in msg_cnt if isinstance(x, dict))
                        raw_c = str(d.get("content") or d.get("user_response") or msg_cnt or "").strip()
                    elif rtype_d == "event_msg" and payload_d.get("type") == "user_message":
                        raw_c = str(payload_d.get("message") or "").strip()
                    elif rtype_d == "response_item" and payload_d.get("type") == "message" and payload_d.get("role") == "user":
                        p_cnt = payload_d.get("content")
                        if isinstance(p_cnt, list):
                            p_cnt = " ".join(
                                x.get("text", "") for x in p_cnt if isinstance(x, dict) and x.get("type") in ("input_text", "text", "")
                            )
                        raw_c = str(p_cnt or "").strip()
                        if raw_c.startswith(("# AGENTS.md", "<environment_context", "<INSTRUCTIONS")):
                            raw_c = ""
                    if raw_c:
                        for meta_sep in ("<ADDITIONAL_METADATA>", "<USER_SETTINGS_CHANGE>", "<SYSTEM_MESSAGE>"):
                            if meta_sep in raw_c:
                                raw_c = raw_c.split(meta_sep, 1)[0]
                        m_tag = re.search(r"@\[([^\]\r\n]+)\]", raw_c)
                        if m_tag:
                            parts_tag = [p for p in re.split(r"[/\\]+", m_tag.group(1).strip()) if p]
                            if parts_tag:
                                project = parts_tag[-1]
                            raw_c = WORKSPACE_STRIP_RE.sub("", raw_c).strip()
                        raw_c = re.sub(r"<[^>]+>", " ", raw_c)
                        raw_c = re.sub(r"\s+", " ", raw_c).strip()
                        if raw_c:
                            title = raw_c[:42] + ("…" if len(raw_c) > 42 else "")
                            break
        except OSError:
            pass

        items.append({
            "sid": sid,
            "agent": agent_label,
            "title": title,
            "status": "busy" if is_busy else "idle",
            "machine": m_id,
            "machineName": m_name,
            "project": project,
            "lastActivity": int(mt * 1000),
            "_path": str(tf),
        })

    new_index = {
        it["sid"]: (it.pop("_path"), it["title"], it["agent"], it.get("project") or "")
        for it in items
    }
    with session_idx_lock:
        SESSION_PATH_INDEX.clear()
        SESSION_PATH_INDEX.update(new_index)

    return {
        "counts": {"busy": busy_count, "sessions24h": sessions_24h, "total": len(seen_all_keys)},
        "local_counts": {"busy": len(seen_local_busy_keys), "sessions24h": len(seen_local_24h_keys)},
        "updatedAt": int(now * 1000),
        "sessions": items,
    }


SESSION_PATH_INDEX: dict[str, tuple[str, str, str, str]] = {}
_LAST_PREVIEW_SCAN_TS = 0.0
SECRET_REDACT_RE = re.compile(
    r"(?:\bBearer\s+[A-Za-z0-9._~+/=-]{20,}|\b(?:AIza[0-9A-Za-z_-]{20,}|sk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{10,}|xox[baprs]-[0-9A-Za-z-]{15,})\b)"
)


def _iter_bounded_jsonl_lines(fp_str: str, max_tail_bytes: int = 2 * 1024 * 1024):
    """Yield JSONL lines without loading multi-100MB transcripts into memory."""
    try:
        sz = os.path.getsize(fp_str)
    except OSError:
        return
    if sz <= max_tail_bytes:
        with open(fp_str, "r", encoding="utf-8", errors="ignore") as fh:
            yield from fh
        return
    with open(fp_str, "rb") as bfh:
        head_chunk = bfh.read(131072)
        bfh.seek(max(0, sz - max_tail_bytes))
        tail_chunk = bfh.read(max_tail_bytes)
    nl_pos = tail_chunk.find(b"\n")
    if nl_pos >= 0:
        tail_chunk = tail_chunk[nl_pos + 1:]
    for raw_line in head_chunk.splitlines()[:-1]:
        yield raw_line.decode("utf-8", errors="ignore")
    for raw_line in tail_chunk.splitlines():
        yield raw_line.decode("utf-8", errors="ignore")


def read_session_preview(sid: str, limit: int = 16) -> dict:
    global _LAST_PREVIEW_SCAN_TS
    if not sid or sid in (".", "..") or not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$", sid):
        return {"ok": False, "sid": sid, "messages": []}
    raw_lookup_sid = sid.split("__", 1)[1] if "__" in sid else sid
    with session_idx_lock:
        entry = SESSION_PATH_INDEX.get(sid) or SESSION_PATH_INDEX.get(raw_lookup_sid)
    now_ts = time.time()
    if not entry and (now_ts - _LAST_PREVIEW_SCAN_TS) > 10.0:
        _LAST_PREVIEW_SCAN_TS = now_ts
        scan_local_antigravity_sessions()
        with session_idx_lock:
            entry = SESSION_PATH_INDEX.get(sid) or SESSION_PATH_INDEX.get(raw_lookup_sid)
    if not entry:
        search_roots = _local_agy_brain_roots(Path.home())
        if MIRRORS_ROOT.is_dir():
            for mh in MIRRORS_ROOT.iterdir():
                if mh.is_dir() and (mh / "antigravity").is_dir():
                    search_roots.append(mh / "antigravity")
        for b_root in search_roots:
            cand = b_root / raw_lookup_sid / ".system_generated/logs/transcript.jsonl"
            if cand.is_file():
                entry = (str(cand), f"会话 {raw_lookup_sid[:8]}", "Antigravity", "")
                break
    if not entry and MIRRORS_ROOT.is_dir():
        for mh in MIRRORS_ROOT.iterdir():
            if not mh.is_dir():
                continue
            for sub_kind, label in (("claude", "Claude Code"), ("codex", "Codex CLI")):
                sub_d = mh / sub_kind
                if sub_d.is_dir():
                    matches = list(sub_d.rglob(f"{raw_lookup_sid}.jsonl"))
                    if not matches and sub_kind == "codex":
                        matches = list(sub_d.rglob(f"*-{raw_lookup_sid}.jsonl"))
                    if matches:
                        entry = (str(matches[0]), f"{label} · {raw_lookup_sid[:8]}", label, "")
                        break
            if entry:
                break
    if not entry:
        return {"ok": False, "sid": sid, "messages": []}

    fp_str, title, agent, proj = entry
    msgs: list[dict] = []
    try:
        for line in _iter_bounded_jsonl_lines(fp_str):
            if not line.startswith("{"):
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if not isinstance(rec, dict):
                continue
            rtype = rec.get("type")
            ts_raw = rec.get("created_at") or rec.get("timestamp") or ""
            role = ""
            txt = ""
            if rtype in ("USER_INPUT", "user"):
                role = "user"
                m_obj = rec.get("message") if isinstance(rec.get("message"), dict) else {}
                mc = m_obj.get("content")
                if isinstance(mc, list):
                    mc = "\n".join(x.get("text", "") for x in mc if isinstance(x, dict) and x.get("text"))
                txt = str(rec.get("content") or rec.get("user_response") or mc or "")
                txt = WORKSPACE_STRIP_RE.sub("", txt)
                txt = re.sub(r"</?USER_REQUEST>", "", txt).strip()
            elif rtype in ("PLANNER_RESPONSE", "assistant"):
                role = "assistant"
                m_obj = rec.get("message") if isinstance(rec.get("message"), dict) else {}
                mc = m_obj.get("content")
                if isinstance(mc, list):
                    mc = "\n".join(x.get("text", "") for x in mc if isinstance(x, dict) and x.get("type") == "text")
                txt = str(rec.get("content") or mc or "").strip()
            elif rtype == "event_msg" and isinstance(rec.get("payload"), dict):
                pl = rec["payload"]
                if pl.get("type") == "user_message":
                    role = "user"
                    txt = str(pl.get("message") or "").strip()
                elif pl.get("type") == "agent_message":
                    role = "assistant"
                    txt = str(pl.get("message") or "").strip()
            elif rtype == "response_item" and isinstance(rec.get("payload"), dict):
                pl = rec["payload"]
                if pl.get("type") == "message" and pl.get("role") in ("user", "assistant"):
                    p_cnt = pl.get("content")
                    if isinstance(p_cnt, list):
                        p_cnt = "\n".join(
                            x.get("text", "")
                            for x in p_cnt
                            if isinstance(x, dict) and x.get("type") in ("input_text", "output_text", "text", "")
                        )
                    cand_txt = str(p_cnt or "").strip()
                    if cand_txt and not cand_txt.startswith(("# AGENTS.md", "<environment_context", "<INSTRUCTIONS")):
                        role = str(pl["role"])
                        txt = cand_txt
            if role and txt and not txt.startswith("<CONTEXT_SUMMARY>"):
                clean_txt = SECRET_REDACT_RE.sub("[REDACTED]", txt)
                if len(clean_txt) > 900:
                    clean_txt = clean_txt[:900] + "…"
                if msgs and msgs[-1]["role"] == role and msgs[-1]["text"] == clean_txt:
                    continue
                msgs.append({"role": role, "text": clean_txt, "time": str(ts_raw)[:19].replace("T", " ")})
    except OSError:
        pass

    return {
        "ok": True,
        "sid": sid,
        "title": title,
        "agent": agent,
        "project": proj,
        "totalTurns": len(msgs),
        "messages": msgs[-max(4, min(40, limit)):],
    }


usage_cache: dict = {"t": 0.0, "data": None, "refreshing": False}


def _run_usage_subprocess(days: int = 14) -> dict | None:
    script = HERE.parent / "gateway" / "usage" / "usage_collect.py"
    if not script.is_file():
        return None
    cmd = [sys.executable, str(script), "--days", str(days), "--host-key", "local"]
    if MIRRORS_ROOT.is_dir():
        cmd.extend(["--mirrors-root", str(MIRRORS_ROOT)])
    rc, out = sh(cmd, 25)
    if rc == 0 and out.strip():
        try:
            parsed = json.loads(out)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    return None


def _refresh_usage_bg(days: int = 14) -> None:
    try:
        parsed = _run_usage_subprocess(days)
        now = time.time()
        with usage_lock:
            if parsed is not None:
                usage_cache["data"] = parsed
                usage_cache["t"] = now
            elif usage_cache["data"] is None:
                usage_cache["data"] = {"generated": int(now * 1000), "days": [], "checks": {"reconciled": True, "unpriced": []}}
                usage_cache["t"] = now
    finally:
        with usage_lock:
            usage_cache["refreshing"] = False


def collect_local_usage(days: int = 14) -> dict:
    now = time.time()
    with usage_lock:
        cur_data = usage_cache["data"]
        is_fresh = cur_data is not None and (now - usage_cache["t"]) < 45
        if is_fresh:
            return cur_data
        if cur_data is not None:
            # Stale-while-revalidate: return cached snapshot immediately without blocking HTTP handler threads
            if not usage_cache["refreshing"]:
                usage_cache["refreshing"] = True
                threading.Thread(target=_refresh_usage_bg, args=(days,), daemon=True).start()
            return cur_data
        if usage_cache["refreshing"]:
            return {"generated": int(now * 1000), "days": [], "checks": {"reconciled": True, "unpriced": []}}
        usage_cache["refreshing"] = True

    _refresh_usage_bg(days)
    with usage_lock:
        return usage_cache["data"] or {"generated": int(now * 1000), "days": [], "checks": {"reconciled": True, "unpriced": []}}


WORKSPACE_STRIP_RE = re.compile(r"@\[[^\]\r\n]+\]\s*")


def agy_sessions() -> dict:
    return scan_local_antigravity_sessions()


def parse_df(text: str) -> list[dict]:
    vols = []
    for line in text.strip().splitlines()[1:]:
        p = line.split()
        if len(p) >= 6 and p[4].endswith("%"):
            mount = " ".join(p[5:]) if len(p) > 6 and p[5].startswith("/") else p[-1]
            try:
                vols.append({"mount": mount, "size": p[1], "used": p[2], "avail": p[3], "pct": int(p[4][:-1])})
            except ValueError:
                pass
    return vols


def collect_disks() -> dict:
    out: dict = {}
    configured_ids: set[str] = set()
    for h in HOSTS:
        hid = h["id"]
        configured_ids.add(hid)
        mounts = [m for m in (h.get("mounts") or ["/"]) if m]
        if h.get("local"):
            if platform.system() == "Windows" and fleet_agent is not None:
                snap = fleet_agent.collect_local_snapshot(hid, [], use_macmon=False)
                vols = snap.get("vols") or []
                out[hid] = [
                    {
                        "mount": v["mount"],
                        "size": v["size_str"],
                        "used": v["used_str"],
                        "avail": v["avail_str"],
                        "pct": v["pct"],
                    }
                    for v in vols
                ] or None
            else:
                placeholder_mounts: set[str] = set()
                try:
                    if Path("/proc/self/mountinfo").is_file():
                        for ml in Path("/proc/self/mountinfo").read_text(encoding="utf-8", errors="ignore").splitlines():
                            mp = ml.split()
                            if len(mp) >= 5 and mp[4] != "/" and mp[3] == mp[4]:
                                placeholder_mounts.add(mp[4])
                except OSError:
                    pass
                valid_mounts: list[str] = []
                seen_devs: set[int] = set()
                for m in mounts:
                    if m in placeholder_mounts:
                        continue
                    p_m = Path(m)
                    if not p_m.exists():
                        continue
                    try:
                        dev_id = p_m.stat().st_dev
                        if dev_id in seen_devs:
                            continue
                        seen_devs.add(dev_id)
                        valid_mounts.append(m)
                    except OSError:
                        continue
                if not valid_mounts:
                    valid_mounts = ["/"]
                rc, txt = sh(["df", "-h", *valid_mounts], 8)
                out[hid] = parse_df(txt) if rc == 0 else None
        else:
            try:
                hb_disks = EDGE_HEARTBEATS.to_disks_entry(hid)
            except Exception:
                hb_disks = None
            if hb_disks is not None:
                out[hid] = hb_disks
                continue
            if h.get("kind") in ("gpu", "windows") or not host_reachable(h):
                out[hid] = None
                continue
            target = str(h.get("ssh") or h.get("host"))
            quoted = " ".join(f"'{m}'" for m in mounts)
            rc, txt = ssh(target, f"df -h {quoted} 2>/dev/null || df -h /", 10)
            out[hid] = parse_df(txt) if rc == 0 else None

    for extra_id in EDGE_HEARTBEATS.list_ids():
        if extra_id not in configured_ids:
            try:
                out[extra_id] = EDGE_HEARTBEATS.to_disks_entry(extra_id)
            except Exception:
                out[extra_id] = None
    return out


def collect_gpu_ports() -> dict:
    out: dict = {}
    for h in HOSTS:
        if h.get("kind") != "gpu":
            continue
        ip = resolve_host(h)
        probes = h.get("probe_ports") or []
        out[h["id"]] = {
            "ip": ip,
            "ports": [{"name": p.get("name", f":{p['port']}"), "port": int(p["port"]), "up": port_open(ip, int(p["port"]), 0.8)} for p in probes if p.get("port")],
        }
    return out


def readme_line(d: Path) -> str:
    for name in ("README.md", "readme.md", "README.txt"):
        f = d / name
        if f.is_file():
            try:
                for line in f.read_text(encoding="utf-8", errors="ignore").splitlines()[:35]:
                    s = line.strip().lstrip("#>*- ").strip()
                    if len(s) >= 6 and not s.startswith(("```", "<", "!", "[")):
                        return s[:120]
            except OSError:
                pass
    return ""


def scan_workspace_projects() -> tuple[list[dict], list]:
    out = []
    if not PROJECTS_DIR.is_dir():
        return out, []
    now = time.time()
    try:
        entries = sorted(PROJECTS_DIR.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return out, []
    for d in entries:
        if not d.is_dir() or d.name.startswith((".", "_")):
            continue
        try:
            mt = d.stat().st_mtime
        except OSError:
            continue
        out.append({
            "name": d.name,
            "path": str(d).replace(str(Path.home()), "~"),
            "days": max(0, int((now - mt) // 86400)),
            "mtime": time.strftime("%Y-%m-%d", time.localtime(mt)),
            "readme": readme_line(d),
        })
    return out, []


def skill_scan() -> dict:
    cut = time.time() - 7 * 86400
    res: dict[str, dict] = {}
    brain_roots = _local_agy_brain_roots(Path.home())
    if MIRRORS_ROOT.is_dir():
        for mh in MIRRORS_ROOT.iterdir():
            if mh.is_dir() and (mh / "antigravity").is_dir():
                brain_roots.append(mh / "antigravity")
    conv_dirs: list[Path] = []
    for br in brain_roots:
        if br.is_dir():
            try:
                conv_dirs.extend([p for p in br.iterdir() if p.is_dir()])
            except OSError:
                continue
    for d in conv_dirs:
        tf = str(d / ".system_generated/logs/transcript.jsonl")
        try:
            mt = int(os.path.getmtime(tf))
        except OSError:
            continue
        if mt < cut:
            continue
        found_names: set[str] = set()
        try:
            with open(tf, encoding="utf-8", errors="ignore") as fh_sk:
                for line_sk in fh_sk:
                    if "SKILL.md" in line_sk or "skills" in line_sk:
                        found_names.update(SKILL_CALL_RE.findall(line_sk))
        except OSError:
            continue
        for name in found_names:
            r = res.setdefault(name, {"files": set(), "last": 0})
            r["files"].add(d.name)
            r["last"] = max(r["last"], mt)
    data: dict = {k: {"sessions": len(v["files"]), "last": v["last"] or None} for k, v in res.items()}
    data["_meta"] = {"time": int(time.time()), "basis": "近 7 天全端 Antigravity / Orca 会话真实调用技能统计"}
    return data


def build_crew(world: dict, issues: dict, catalog: dict) -> tuple[list[dict], dict]:
    now = time.time()
    raw = world.get("raw") or {}
    units: list[dict] = []
    machines: dict = {}

    for h in HOSTS:
        hid = h["id"]
        kind = h.get("kind") or "mac"
        if kind == "mac":
            units += C.from_launchd(hid, (world.get("inventory") or {}).get(hid), issues, now)
        elif kind == "gpu":
            units += C.from_windows(hid, raw.get(hid), catalog, now)
        elif kind == "nas-synology":
            for u in C.from_synology(raw.get(hid), now):
                u["machine"] = hid
                u["id"] = f"{hid}:{u['key']}"
                units.append(u)
        elif kind.startswith("nas"):
            for u in C.from_fnos(raw.get(hid), now):
                u["machine"] = hid
                u["id"] = f"{hid}:{u['key']}"
                units.append(u)

    stale = set(world.get("stale") or [])
    standby = set(world.get("standby") or [])
    for u in units:
        cat = catalog.get(u["key"]) or catalog.get(u["id"]) or {}
        u["name"] = cat.get("name") or u["key"]
        u["job"] = cat.get("job") or cat.get("name") or u["key"]
        u["desc"] = cat.get("desc") or ""
        u["family"] = cat.get("family") or "general"
        u["web"] = bool(cat.get("web"))
        if cat.get("retired"):
            u["state"], u["state_text"] = "off", "已退役"
        if u["machine"] in stale:
            u["state"], u["state_text"] = "off", "节点暂未连通，沿用上次快照"
        if u.get("issue_key") and u["issue_key"] in issues and u["state"] != "off":
            u["state"] = "sick"
            u["state_text"] = issues[u["issue_key"]].get("detail") or u["state_text"]

    fl = world.get("fleet") or {}
    all_node_ids = [n["id"] for n in (world.get("nodes") or build_nodes_meta())]
    local_ids = {h["id"] for h in HOSTS if h.get("local")}
    for hid in all_node_ids:
        mine = [u for u in units if u["machine"] == hid]
        is_sb = hid in standby
        is_on = (not is_sb) and (hid not in stale) and bool(
            (hid in local_ids) or mine or raw.get(hid) or (world.get("inventory") or {}).get(hid) or (fl.get(hid) or {}).get("online")
        )
        machines[hid] = {
            "count": len(mine),
            "on": sum(1 for u in mine if u["state"] == "on"),
            "sick": sum(1 for u in mine if u["state"] == "sick"),
            "stale": hid in stale,
            "standby": is_sb,
            "online": is_on,
        }
    return units, machines


def collect_live_once() -> None:
    sess = agy_sessions()
    fl = collect_fleet(sess)
    hw: dict = {}
    configured_ids: set[str] = set()
    with ThreadPoolExecutor(max(2, len(HOSTS))) as ex:
        futs = {}
        for h in HOSTS:
            configured_ids.add(h["id"])
            kind = h.get("kind") or "mac"
            if kind.startswith("nas"):
                if h.get("local") and Path("/proc/diskstats").is_file():
                    futs[h["id"]] = ex.submit(lambda: json.loads(sh([sys.executable, str(HERE / "nas_live.py")], 8)[1] or "null"))
                else:
                    futs[h["id"]] = ex.submit(collect_nas_live, h)
            elif kind in ("gpu", "windows") and not h.get("local"):
                futs[h["id"]] = ex.submit(collect_win_live, h)
        for hid, fut in futs.items():
            try:
                hw[hid] = fut.result()
            except Exception:
                hw[hid] = None
    for extra_id in EDGE_HEARTBEATS.list_ids():
        if extra_id not in configured_ids or hw.get(extra_id) is None:
            try:
                hb_hw = EDGE_HEARTBEATS.to_hw_entry(extra_id)
            except Exception:
                hb_hw = None
            if hb_hw is not None:
                hw[extra_id] = hb_hw
    with live_lock:
        live["data"] = {"hw": hw, "fleet": fl, "sessions": sess, "time": int(time.time())}


def collect_world_once() -> None:
    t0 = time.time()
    standby = [h["id"] for h in HOSTS if not h.get("local") and h.get("standby_when_offline") and not host_reachable(h)]
    with live_lock:
        cur_live = live.get("data")
    sess = (cur_live or {}).get("sessions") or agy_sessions()

    with ThreadPoolExecutor(max(4, len(HOSTS) + 2)) as ex:
        f_inv = {h["id"]: ex.submit(collect_inventory_for, h) for h in HOSTS if (h.get("kind") or "mac") == "mac"}
        f_raw = {}
        for h in HOSTS:
            kind = h.get("kind") or "mac"
            if kind == "gpu":
                f_raw[h["id"]] = ex.submit(collect_windows_tasks, h)
            elif kind.startswith("nas"):
                f_raw[h["id"]] = ex.submit(collect_nas_tasks, h)
        f_fleet = ex.submit(collect_fleet, sess)
        f_gpu = ex.submit(collect_gpu_ports)
        f_disk = ex.submit(collect_disks)
        f_proj = ex.submit(scan_workspace_projects)

        inv = {hid: f.result() for hid, f in f_inv.items()}
        raw = {hid: f.result() for hid, f in f_raw.items()}
        proj, loose = f_proj.result()

    world = {
        "nodes": build_nodes_meta(),
        "inventory": inv,
        "fleet": f_fleet.result(),
        "gpu": f_gpu.result(),
        "disks": f_disk.result(),
        "projects": proj,
        "hot_loose": loose,
        "metabot": [],
        "sessions": sess,
        "raw": raw,
        "bot_names": {},
        "extra": {},
        "standby": standby,
        "collected": time.strftime("%Y-%m-%d %H:%M:%S"),
        "collect_seconds": round(time.time() - t0, 2),
    }

    with lock:
        try:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            LAST_SEEN.write_text(json.dumps({"collected": world["collected"]}, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
        cache["world"] = world
        cache["t"] = time.time()


def live_loop() -> None:
    while True:
        time.sleep(5)
        try:
            collect_live_once()
        except Exception as e:
            print("live loop error:", e, flush=True)


def world_loop() -> None:
    while True:
        time.sleep(60)
        try:
            collect_world_once()
        except Exception as e:
            print("world loop error:", e, flush=True)


def skill_loop() -> None:
    while True:
        try:
            skill_cache["data"] = skill_scan()
        except Exception:
            pass
        time.sleep(900)


HUB_GET = re.compile(r"^/api/hub/(state|usage|public/status|reports/[\w.-]+)$")
HUB_POST = re.compile(r"^/api/hub/(pause|resume|drain|toggle|runs/[\w.-]+/stop|jobs/\d+/(approve|reject))$")


def hub_call(method: str, path: str, body: bytes | None = None) -> tuple[int, bytes]:
    if not HUB_BASE:
        if method == "GET":
            empty = {"paused": False, "hub_state": "standalone", "running": [], "jobs": [], "machines": [], "usage": {"accounts": [], "tokens": {"days": []}}}
            return 200, json.dumps(empty, ensure_ascii=False).encode("utf-8")
        return 503, json.dumps({"error": "未配置外部调度中枢 hub_url"}, ensure_ascii=False).encode("utf-8")
    url = HUB_BASE + "/api/" + path.split("/api/hub/", 1)[1]
    req = urllib.request.Request(url, data=body if method == "POST" else None, method=method, headers={"Content-Type": "application/json"})
    try:
        with NOPROXY.open(req, timeout=10) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except Exception as e:
        return 502, json.dumps({"error": f"调度中枢不可达：{e}"}, ensure_ascii=False).encode("utf-8")


class Handler(SimpleHTTPRequestHandler):
    timeout = 30

    def __init__(self, *a, **k) -> None:
        super().__init__(*a, directory=str(STATIC), **k)

    def log_message(self, *a) -> None:
        pass

    def end_headers(self) -> None:
        private = self.path.startswith("/api/") or self.path.split("?")[0] in ("/", "/index.html")
        self.send_header("Cache-Control", "no-store" if private else "no-cache")
        if os.getenv("AITOWN_VIEW_AUTO") == "1":
            self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "same-origin")
        super().end_headers()

    def send_raw(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8") -> None:
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            return

    def send_json(self, d: dict) -> None:
        self.send_raw(200, json.dumps(d, ensure_ascii=False).encode("utf-8"))

    def resolve_index_bytes(self) -> bytes:
        return (STATIC / "v4/index.html").read_bytes()

    def do_HEAD(self) -> None:
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            b = self.resolve_index_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            return
        super().do_HEAD()

    def _extract_cookie_token(self) -> str:
        raw_cookie = str(self.headers.get("Cookie") or "")
        for part in raw_cookie.split(";"):
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            if k.strip() == "symhost_edge_tok":
                return urllib.parse.unquote(v.strip())
        return ""

    def _check_host_header(self) -> bool:
        host_hdr = str(self.headers.get("Host") or "").strip()
        if not host_hdr or not edge_hub.is_allowed_lan_host(host_hdr):
            self.send_raw(403, json.dumps({"ok": False, "error": "forbidden_host_header"}, ensure_ascii=False).encode("utf-8"))
            return False
        return True

    def _viewer_source(self) -> bool:
        return bool(EDGE_TOKEN and WATCH_URL and VIEWERS.digest and
                    watch.trusted_source(self.headers, self.client_address[0], "AITOWN_VIEW"))

    def _viewer_origin(self) -> bool:
        return self._viewer_source() and edge_hub.is_same_origin_browser_write(self.headers)

    def _automatic_view(self):
        return os.getenv("AITOWN_VIEW_AUTO") == "1" and self._viewer_source()

    def _read_access(self, path):
        # The custom header prevents cross-origin simple requests. It is not a secret.
        if (path in VIEWERS.READS and self.headers.get("X-Town-Local") == "1"
                and self._automatic_view() and edge_hub.is_same_origin_browser_write(self.headers)):
            return True
        session = self.headers.get("X-Town-View", "")
        if session and self._viewer_origin() and VIEWERS.permits(session, path):
            return True
        return self._check_edge_auth(allow_cookie=True)

    def _check_edge_auth(self, *, is_mutation: bool = False, allow_cookie: bool = False) -> bool:
        if not self._check_host_header():
            return False
        client_ip = str(self.client_address[0]) if self.client_address else ""
        hdrs: Any = self.headers
        if EDGE_TOKEN and allow_cookie and not self.headers.get("Authorization") and not self.headers.get("X-SymHost-Token"):
            c_tok = self._extract_cookie_token()
            if c_tok and edge_hub.is_same_origin_browser_write(self.headers):
                hdrs = {**dict(self.headers), "X-SymHost-Token": c_tok}
        if not edge_hub.is_authorized_edge_request(hdrs, client_ip, EDGE_TOKEN, is_mutation=is_mutation):
            self.send_raw(403, json.dumps({"ok": False, "error": "forbidden_edge_request"}, ensure_ascii=False).encode("utf-8"))
            return False
        return True

    def _read_json_body(self, max_bytes: int = 6 * 1024 * 1024) -> dict | None:
        if "chunked" in str(self.headers.get("Transfer-Encoding") or "").lower():
            self.send_raw(411, json.dumps({"ok": False, "error": "chunked_transfer_not_supported"}, ensure_ascii=False).encode("utf-8"))
            return None
        ctype = str(self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            self.send_raw(415, json.dumps({"ok": False, "error": "content_type_must_be_application_json"}, ensure_ascii=False).encode("utf-8"))
            return None
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if n < 0 or n > max_bytes:
            self.send_raw(413, json.dumps({"ok": False, "error": "payload_too_large"}, ensure_ascii=False).encode("utf-8"))
            return None
        raw = self.rfile.read(n) if n else b"{}"
        try:
            obj = json.loads(raw.decode("utf-8"))
            if not isinstance(obj, dict):
                raise ValueError("json root must be object")
            return obj
        except Exception as exc:
            self.send_raw(400, json.dumps({"ok": False, "error": f"invalid_json:{exc}"}, ensure_ascii=False).encode("utf-8"))
            return None

    def do_POST(self) -> None:
        path = self.path.split("?")[0]
        if path in ("/api/view/login", "/api/view/logout"):
            if not self._check_host_header():
                return
            if not self._viewer_origin() or not self.headers.get("Origin"):
                return self.send_raw(403, b'{"ok":false}')
            payload = self._read_json_body(512)
            if payload is None:
                return
            try:
                if path == "/api/view/logout":
                    VIEWERS.logout(self.headers.get("X-Town-View", ""))
                    return self.send_json({"ok": True})
                session = VIEWERS.login(payload.get("key"))
            except OSError:
                return self.send_raw(503, b'{"ok":false}')
            if not session:
                return self.send_raw(403, b'{"ok":false}')
            return self.send_json({"session": session})
        if path in ("/api/edge/heartbeat", "/api/edge/mirror-sync", "/api/edge/mirror-prune", "/api/hub/recall/push"):
            if not self._check_edge_auth(is_mutation=True):
                return
            payload = self._read_json_body()
            if payload is None:
                return
            try:
                if path == "/api/edge/heartbeat":
                    client_ip = str(self.client_address[0]) if self.client_address else ""
                    res = EDGE_HEARTBEATS.record(payload, client_ip)
                    hid = str(res["host_id"])
                    host_cfg = next((h for h in HOSTS if h.get("id") == hid), None)
                    hb_fleet = EDGE_HEARTBEATS.to_fleet_entry(hid, override_meta=host_cfg)
                    hb_disks = EDGE_HEARTBEATS.to_disks_entry(hid)
                    hb_hw = EDGE_HEARTBEATS.to_hw_entry(hid)
                    new_nodes = build_nodes_meta()
                    # Copy-on-write snapshot updates with zero blocking subprocess/network I/O inside locks
                    with lock:
                        if cache.get("world") is not None:
                            old_w = cache["world"]
                            next_fleet = dict(old_w.get("fleet") or {})
                            if hb_fleet is not None:
                                next_fleet[hid] = hb_fleet
                            next_disks = dict(old_w.get("disks") or {})
                            if hb_disks is not None:
                                next_disks[hid] = hb_disks
                            cache["world"] = {
                                **old_w,
                                "nodes": new_nodes,
                                "fleet": next_fleet,
                                "disks": next_disks,
                            }
                    with live_lock:
                        if live.get("data") is not None:
                            old_l = live["data"]
                            next_lf = dict(old_l.get("fleet") or {})
                            if hb_fleet is not None:
                                next_lf[hid] = hb_fleet
                            next_hw = dict(old_l.get("hw") or {})
                            if hb_hw is not None:
                                next_hw[hid] = hb_hw
                            live["data"] = {**old_l, "fleet": next_lf, "hw": next_hw}
                    return self.send_json(res)
                if path == "/api/edge/mirror-sync":
                    res = EDGE_MIRRORS.write_chunk(payload)
                    if res.get("finalized"):
                        with usage_lock:
                            usage_cache["t"] = 0.0
                    return self.send_json(res)
                if path == "/api/edge/mirror-prune":
                    res = EDGE_MIRRORS.prune_files(payload)
                    if res.get("pruned"):
                        with usage_lock:
                            usage_cache["t"] = 0.0
                    return self.send_json(res)
                if path == "/api/hub/recall/push":
                    return self.send_json(RECALL_HUB.push_bundles(payload))
            except ValueError as exc:
                return self.send_raw(400, json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode("utf-8"))
            except Exception:
                return self.send_raw(500, json.dumps({"ok": False, "error": "internal_server_error"}, ensure_ascii=False).encode("utf-8"))

        if not self._check_edge_auth(is_mutation=True, allow_cookie=True):
            return
        if not HUB_POST.match(path):
            return self.send_raw(403, json.dumps({"error": "不支持该写入请求"}, ensure_ascii=False).encode("utf-8"))
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if n < 0 or n > 262144:
            return self.send_raw(413, json.dumps({"ok": False, "error": "payload_too_large"}, ensure_ascii=False).encode("utf-8"))
        body = self.rfile.read(n) if n else b"{}"
        self.send_raw(*hub_call("POST", path, body))

    def do_GET(self) -> None:
        if not self._check_host_header():
            return
        path = self.path.split("?")[0]
        if path in ("/api/watch", "/api/watch/summary") and WATCH_URL:
            if not (EDGE_TOKEN and watch.allowed(self.headers, self.client_address[0])) and not self._viewer_origin() and not self._read_access(path):
                return
            with live_lock:
                hardware = (live.get("data") or {}).get("hw") or {}
            nas = [watch.nas_summary(hardware.get(h["id"])) for h in HOSTS
                   if (h.get("kind") or "").startswith("nas")]
            entries = [EDGE_HEARTBEATS.get(key) for key in EDGE_HEARTBEATS.list_ids()]
            board = {
                **BOARD.public(), "nas": nas, "now": int(time.time()), "ttl": int(edge_hub.HEARTBEAT_TTL_SEC),
                "machines": [watch.machine(entry) for entry in entries
                             if entry and entry["kind"] in ("mac", "windows", "gpu")],
            }
            if path == "/api/watch/summary":
                return self.send_json(watch.summary(board))
            detailed = self.headers.get("X-Town-CI") == "1"
            if detailed and not self._read_access(path):
                return
            board["delivery"] = watch.delivery(CACHE_DIR / "cicd.json", board["now"], detailed)
            return self.send_json(board)
        if path in ("/api/edge/mirror-manifest", "/api/hub/recall/pull"):
            if not self._check_edge_auth():
                return
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            try:
                if path == "/api/edge/mirror-manifest":
                    host_id = (qs.get("host") or [""])[0].strip()
                    return self.send_json(EDGE_MIRRORS.get_manifest(host_id))
                since_seq = int((qs.get("since_seq") or ["0"])[0] or 0)
                excl = (qs.get("exclude_host") or [""])[0].strip()
                limit = int((qs.get("limit") or ["80"])[0] or 80)
                return self.send_json(RECALL_HUB.pull_bundles(since_seq=since_seq, exclude_host=excl, limit=limit))
            except ValueError as exc:
                return self.send_raw(400, json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode("utf-8"))
            except Exception:
                return self.send_raw(500, json.dumps({"ok": False, "error": "internal_server_error"}, ensure_ascii=False).encode("utf-8"))
        if path == "/version":
            files = [f for f in (STATIC / "v4").glob("*") if f.is_file()]
            v = max((int(f.stat().st_mtime * 1000) for f in files), default=1)
            return self.send_json({"v": v})
        if path in ("/", "/index.html"):
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            q_tok = (qs.get("token") or [""])[0].strip()
            body_html = self.resolve_index_bytes()
            if WATCH_URL:
                member = not EDGE_TOKEN or hmac.compare_digest(
                    self._extract_cookie_token().encode(), EDGE_TOKEN.encode())
                mode = b"member" if member else b"guest"
                if not member and self._automatic_view():
                    mode = b"viewer"
                login = b' data-login="enabled"' if self._viewer_source() else b""
                body_html = body_html.replace(b"<body>", b'<body data-watch="' + mode + b'"' + login + b'>', 1)
            if EDGE_TOKEN and q_tok and hmac.compare_digest(q_tok.encode("utf-8"), EDGE_TOKEN.encode("utf-8")):
                self.send_response(302)
                self.send_header("Set-Cookie", f"symhost_edge_tok={urllib.parse.quote(q_tok)}; Path=/; HttpOnly; SameSite=Strict")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Location", "/")
                self.end_headers()
                return
            return self.send_raw(200, body_html, "text/html; charset=utf-8")

        if HUB_GET.match(path):
            if not self._read_access(path):
                return
            return self.send_raw(*hub_call("GET", path))

        if path.startswith("/api/") and not self._read_access(path):
            return

        if path in ("/api/tickets", "/api/capabilities", "/api/projects", "/api/schedule"):
            with lock:
                w = cache["world"]
            if w is None:
                return self.send_json({"loading": True})
            try:
                cat = json.loads(CATALOG.read_text(encoding="utf-8"))
            except Exception:
                cat = {}
            units, _ = build_crew(w, {}, cat)
            now = time.time()
            host_map = {h["id"]: str(h.get("host") or "127.0.0.1") for h in HOSTS}
            if path == "/api/tickets":
                d = Z.tickets([], [], {}, now)
            elif path == "/api/capabilities":
                d = Z.capabilities(units, skill_cache["data"], now, CFG.get("capabilities"))
            elif path == "/api/projects":
                d = Z.projects(units, {}, cat, now, CFG.get("projects"), w.get("projects"), host_map)
            else:
                d = Z.schedule(units, None, now)
            d["generated"] = int(now)
            return self.send_json(d)

        if path == "/api/live":
            with live_lock:
                cur_l = dict(live["data"]) if live.get("data") else None
            return self.send_json(cur_l or {"loading": True})

        if path == "/api/fleet":
            with live_lock:
                fl_map = dict((live.get("data") or {}).get("fleet") or {})
            if not fl_map:
                with lock:
                    if cache.get("world"):
                        fl_map = dict(cache["world"].get("fleet") or {})
            return self.send_json({"machines": list(fl_map.values()), "t": time.time()})

        if path == "/api/usage":
            return self.send_json(collect_local_usage(14))

        if path == "/api/session-preview":
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            sid = (qs.get("sid") or qs.get("id") or [""])[0].strip()
            return self.send_json(read_session_preview(sid, 16))

        if path in ("/api/world", "/api/town"):
            with lock:
                w = dict(cache["world"]) if cache.get("world") is not None else None
            if w is None:
                return self.send_json({"loading": True})
            try:
                cat = json.loads(CATALOG.read_text(encoding="utf-8"))
            except Exception:
                cat = {}
            units, machines = build_crew(w, {}, cat)
            pub = {k: v for k, v in w.items() if k not in ("raw", "extra")}
            with live_lock:
                cur_sess = (live.get("data") or {}).get("sessions")
            pub["sessions"] = cur_sess or w.get("sessions")
            hl = {"issues": {}, "latest": None, "mtime": None}
            return self.send_json({**pub, "health": hl, "catalog": cat, "crew": units, "machines": machines})

        super().do_GET()


if __name__ == "__main__":
    # 启动前同步完成首轮本机轻量探测，耗时技能扫描与 14 日用量聚合放后台守护线程预热，确保端口毫秒级就绪
    try:
        collect_live_once()
        collect_world_once()
    except Exception as init_err:
        print("initial collect warning:", init_err, flush=True)
    if WATCH_URL:
        threading.Thread(target=BOARD.run, args=(WATCH_URL,), daemon=True).start()
    threading.Thread(target=skill_loop, daemon=True).start()
    threading.Thread(target=lambda: collect_local_usage(14), daemon=True).start()
    threading.Thread(target=world_loop, daemon=True).start()
    threading.Thread(target=live_loop, daemon=True).start()
    ThreadingHTTPServer.request_queue_size = 256
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
