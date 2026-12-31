#!/usr/bin/env python3
"""Fleet 单机只读探针（默认监听 127.0.0.1:18801，提供 GET /api/agent）。

支持 macOS（纯标准库 + 系统自带 sysctl / top / vm_stat / ioreg / ps / macmon）、
Linux（/proc/stat + /proc/meminfo + nvidia-smi）与 Windows（Win32 ctypes 零子进程采样 + nvidia-smi）。
也可被 fleet_server.py、edge_sync.py 与 web-console/server.py 直接 import 调用 collect_local_snapshot() 采样本机。

用法：
  python3 fleet_agent.py [profile_id] [--host 127.0.0.1] [--port 18801]
"""
from __future__ import annotations

import argparse
import hmac
import ipaddress
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SYSTEM = platform.system()
WINDOWS = SYSTEM == "Windows"
MACOS = SYSTEM == "Darwin"
NO_WINDOW = 0x08000000 if WINDOWS else 0
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_MAC_STATIC_CACHE: dict[str, Any] = {}


def run_cmd(cmd: list[str], timeout: int = 8) -> str:
    try:
        env = None
        if not WINDOWS:
            cur_path = os.environ.get("PATH", "")
            parts = cur_path.split(":") if cur_path else []
            for extra_p in ("/usr/sbin", "/sbin", "/usr/bin", "/bin", "/opt/homebrew/bin", "/usr/local/bin"):
                if extra_p not in parts:
                    parts.append(extra_p)
            env = dict(os.environ, PATH=":".join(parts))
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=NO_WINDOW,
            env=env,
        ).stdout
    except Exception:
        return ""


def http_json(url: str, timeout: float = 2.5) -> dict:
    with _opener.open(url, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def _probe_local_ports(ports: set[int]) -> set[int]:
    up: set[int] = set()
    for p in sorted(ports):
        if p <= 0 or p > 65535:
            continue
        try:
            with socket.create_connection(("127.0.0.1", p), timeout=0.12):
                up.add(p)
        except OSError:
            continue
    return up


def detect_mac_spec() -> tuple[str, str]:
    """自动检测当前 Mac 的型号与芯片/内存规格（静态缓存避免每分钟重复 spawning sysctl）。"""
    cached = _MAC_STATIC_CACHE.get("spec_pair")
    if cached is not None:
        return cached
    brand = run_cmd(["sysctl", "-n", "machdep.cpu.brand_string"], 3).strip() or "Apple Silicon"
    hw_model = run_cmd(["sysctl", "-n", "hw.model"], 3).strip()
    mem_bytes = int(run_cmd(["sysctl", "-n", "hw.memsize"], 3).strip() or 0)
    _MAC_STATIC_CACHE["memsize"] = mem_bytes
    mem_gb = round(mem_bytes / (1024 ** 3)) if mem_bytes else 0
    model_name = socket.gethostname().split(".")[0] or "Mac"
    if "Mac16" in hw_model or "Studio" in model_name or mem_gb >= 64:
        default_img = "mac-studio.webp"
    else:
        default_img = "mac-mini.webp"
    spec = f"{brand} · {mem_gb} GB" if mem_gb else brand
    res = (spec, default_img)
    _MAC_STATIC_CACHE["spec_pair"] = res
    return res


def mac_cpu_fast() -> int:
    # Frame 1 of `top -l` is boot-average on macOS; frame 2 (`m[-1]`) captures true instantaneous CPU load
    out = run_cmd(["top", "-l", "2", "-n", "0", "-s", "1"], 5)
    m = re.findall(r"CPU usage:\s*([\d.]+)%\s*user,\s*([\d.]+)%\s*sys", out)
    if m:
        return min(100, max(0, round(float(m[-1][0]) + float(m[-1][1]))))
    try:
        cores = os.cpu_count() or 8
        return min(100, max(0, round(os.getloadavg()[0] / cores * 100)))
    except Exception:
        return 0


def mac_mem() -> tuple[int, int]:
    total = _MAC_STATIC_CACHE.get("memsize")
    if not total:
        total = int(run_cmd(["sysctl", "-n", "hw.memsize"], 3).strip() or 0)
        _MAC_STATIC_CACHE["memsize"] = total
    vm = run_cmd(["vm_stat"], 3)
    m_pg = re.search(r"page size of (\d+)", vm)
    page = int(m_pg.group(1)) if m_pg else 16384

    def pages(label: str) -> int:
        m = re.search(label + r":\s+(\d+)", vm)
        return int(m.group(1)) if m else 0

    used = (pages("Pages active") + pages("Pages wired down") + pages("Pages occupied by compressor")) * page
    return used, total


def mac_gpu() -> int | None:
    out = run_cmd(["ioreg", "-r", "-d", "1", "-w", "0", "-c", "IOAccelerator"], 3)
    m = re.search(r'"Device Utilization %"=(\d+)', out)
    return int(m.group(1)) if m else None


def mac_top_and_ai_count() -> tuple[list[dict], int]:
    rows = run_cmd(["ps", "-Aceo", "pcpu,comm", "-r"], 4).splitlines()[1:]
    out = []
    ai_count = 0
    for r in rows:
        parts = r.strip().split(None, 1)
        if len(parts) != 2:
            continue
        comm = parts[1].strip()
        if comm in ("claude", "codex", "agy"):
            ai_count += 1
        if len(out) < 3 and comm not in ("kernel_task", "WindowServer", "ps", "top"):
            try:
                out.append({"name": comm[:40], "cpu": round(float(parts[0]))})
            except ValueError:
                pass
    return out, ai_count


def macmon_sample() -> dict | None:
    for exe in ("/opt/homebrew/bin/macmon", os.path.expanduser("~/bin/macmon")):
        if os.path.exists(exe):
            out = run_cmd([exe, "pipe", "-s", "1", "-i", "500"], timeout=4).strip().splitlines()
            if out:
                try:
                    return json.loads(out[-1])
                except ValueError:
                    return None
    return None


def nvidia_sample() -> dict | None:
    out = run_cmd(
        [
            "nvidia-smi",
            "--query-gpu=name,memory.used,memory.total,utilization.gpu,power.draw,power.limit,temperature.gpu,fan.speed",
            "--format=csv,noheader,nounits",
        ],
        5,
    ).strip()
    if not out:
        return None
    try:
        n, used, total, util, pw, lim, temp, fan = [x.strip() for x in out.splitlines()[0].split(",")]

        def _num(s: str, default: float = 0.0) -> float:
            try:
                return float(s)
            except (ValueError, TypeError):
                return default

        used_f, total_f = _num(used), _num(total)
        if total_f <= 0:
            return None
        if not 0 <= used_f <= total_f * 1.05:
            used_f = min(max(0.0, used_f), total_f)
        return {
            "name": n,
            "mem_used": int(used_f),
            "mem_total": int(total_f),
            "util": int(_num(util)),
            "power": round(_num(pw)),
            "power_limit": round(_num(lim)),
            "temp": int(_num(temp)),
            "fan": int(_num(fan)) if fan.replace(".", "", 1).isdigit() else None,
        }
    except Exception:
        return None


def _win32_cpu_and_mem() -> tuple[int, int, int]:
    """Sample Windows physical RAM and real delta CPU % via Win32 kernel32 ctypes with zero subprocess spawns."""
    used, total, cpu = 0, 0, 0
    try:
        import ctypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        class FILETIME(ctypes.Structure):
            _fields_ = [("dwLowDateTime", ctypes.c_ulong), ("dwHighDateTime", ctypes.c_ulong)]

        def _ft_int(ft: FILETIME) -> int:
            return (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)

        k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        stat = MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(stat)
        if k32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            total = int(stat.ullTotalPhys)
            used = max(0, total - int(stat.ullAvailPhys))

        idle1, kern1, user1 = FILETIME(), FILETIME(), FILETIME()
        idle2, kern2, user2 = FILETIME(), FILETIME(), FILETIME()
        if k32.GetSystemTimes(ctypes.byref(idle1), ctypes.byref(kern1), ctypes.byref(user1)):
            time.sleep(0.25)
            if k32.GetSystemTimes(ctypes.byref(idle2), ctypes.byref(kern2), ctypes.byref(user2)):
                d_idle = _ft_int(idle2) - _ft_int(idle1)
                d_total = (_ft_int(kern2) - _ft_int(kern1)) + (_ft_int(user2) - _ft_int(user1))
                if d_total > 0:
                    cpu = min(100, max(0, round((1.0 - (d_idle / d_total)) * 100)))
    except Exception:
        pass
    return cpu, used, total


def win_sample(probe_ports: set[int]) -> tuple[int, int, int, set[int], list[dict]]:
    listening = _probe_local_ports(probe_ports)
    try:
        import psutil  # type: ignore

        vm = psutil.virtual_memory()
        # Prime per-process CPU counters before the 0.25s interval so process cpu_percent() is non-zero in --once runs
        primed = []
        for p in psutil.process_iter(["name"]):
            try:
                nm = p.info.get("name") or ""
                if nm and nm not in ("System Idle Process", "System"):
                    p.cpu_percent(None)
                    primed.append((nm, p))
            except Exception:
                continue
        cpu = round(psutil.cpu_percent(interval=0.25))
        ncpu = psutil.cpu_count() or 1
        tops = []
        for nm, p in primed:
            try:
                c = (p.cpu_percent(None) or 0.0) / ncpu
                if c >= 1:
                    tops.append({"name": nm.replace(".exe", "")[:40], "cpu": round(c)})
            except Exception:
                continue
        tops.sort(key=lambda x: -x["cpu"])
        return cpu, vm.used, vm.total, listening, tops[:3]
    except ImportError:
        cpu, used, total = _win32_cpu_and_mem()
        return cpu, used, total, listening, []


def linux_listening() -> set[int]:
    ports: set[int] = set()
    for proc_net in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(proc_net, encoding="utf-8") as fh:
                for line in fh.read().splitlines()[1:]:
                    cols = line.split()
                    if len(cols) >= 4 and cols[3].upper() == "0A":
                        local_addr = cols[1]
                        if ":" in local_addr:
                            port_hex = local_addr.rsplit(":", 1)[-1]
                            ports.add(int(port_hex, 16))
        except (OSError, ValueError):
            continue
    return ports


def linux_top() -> list[dict]:
    out = run_cmd(["ps", "-eo", "pcpu,comm", "--sort=-pcpu"], 4)
    if not out:
        out = run_cmd(["ps", "-eo", "pcpu,comm"], 4)
    rows = []
    for r in out.splitlines()[1:]:
        parts = r.strip().split(None, 1)
        if len(parts) == 2 and parts[1] not in ("ps", "top"):
            try:
                rows.append({"name": parts[1][:40], "cpu": round(float(parts[0]))})
            except ValueError:
                pass
    rows.sort(key=lambda x: -x["cpu"])
    return rows[:3]


def _linux_cpu_delta() -> int:
    def _read_stat() -> tuple[int, int] | None:
        try:
            with open("/proc/stat", encoding="utf-8") as fh:
                first = fh.readline().split()
            if len(first) >= 5 and first[0] == "cpu":
                vals = [int(x) for x in first[1:]]
                idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
                return sum(vals), idle
        except (OSError, ValueError):
            pass
        return None

    s1 = _read_stat()
    if s1 is not None:
        time.sleep(0.2)
        s2 = _read_stat()
        if s2 is not None and (s2[0] - s1[0]) > 0:
            dt_tot = s2[0] - s1[0]
            dt_idle = s2[1] - s1[1]
            return min(100, max(0, round((1.0 - dt_idle / dt_tot) * 100)))
    try:
        cores = os.cpu_count() or 4
        return min(100, max(0, round(os.getloadavg()[0] / cores * 100)))
    except Exception:
        return 0


def linux_sample() -> tuple[int, int, int, set[int], list[dict]]:
    mem: dict[str, int] = {}
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                if ":" in line:
                    k, v = line.split(":", 1)
                    mem[k.strip()] = int(v.split()[0]) * 1024
    except Exception:
        pass
    total = mem.get("MemTotal", 0)
    used = max(0, total - mem.get("MemAvailable", 0))
    return _linux_cpu_delta(), used, total, linux_listening(), linux_top()


def _win_is_local_fixed_or_removable_drive(drive_root: str) -> bool:
    """Skip DRIVE_REMOTE (4) network SMB shares so offline mapped drives never stall Win32 disk_usage for 30s."""
    try:
        import ctypes

        dtype = int(ctypes.windll.kernel32.GetDriveTypeW(drive_root))  # type: ignore[attr-defined]
        # 2 = DRIVE_REMOVABLE, 3 = DRIVE_FIXED, 6 = DRIVE_RAMDISK
        return dtype in (2, 3, 6)
    except Exception:
        return os.path.exists(drive_root)


def collect_local_snapshot(profile: str = "local", service_defs: list[dict] | None = None, use_macmon: bool = False) -> dict:
    snap: dict = {
        "profile": profile,
        "host": socket.gethostname(),
        "ok": True,
        "t": time.time(),
    }
    ports_to_check = {8889, 18801}
    for s in service_defs or []:
        if s.get("port"):
            ports_to_check.add(int(s["port"]))

    if WINDOWS:
        cpu, used, total, listening, tops = win_sample(ports_to_check)
        snap["gpu"] = nvidia_sample()
    elif MACOS:
        mm = macmon_sample() if use_macmon else None
        if mm:
            raw_cu = mm.get("cpu_usage")
            if isinstance(raw_cu, list) and len(raw_cu) >= 2:
                cpu = min(100, max(0, round(float(raw_cu[1]) * 100)))
            else:
                cpu = min(100, max(0, round(float(mm.get("cpu_usage_pct") or 0) * 100)))
            used, total = mm["memory"]["ram_usage"], mm["memory"]["ram_total"]
            snap["gpu_util"] = round(mm.get("gpu_usage", [0, 0])[1] * 100)
            snap["power"] = round(mm.get("sys_power") or mm.get("all_power") or 0)
            snap["temp"] = round(mm.get("temp", {}).get("cpu_temp_avg") or 0) or None
            fans = [f["rpm"] / f["max_rpm"] for f in mm.get("fans", []) if f.get("max_rpm")]
            snap["fan"] = round(max(fans) * 100) if fans else None
        else:
            cpu = mac_cpu_fast()
            used, total = mac_mem()
            snap["gpu_util"] = mac_gpu()
        listening = _probe_local_ports(ports_to_check)
        tops, ai_cnt = mac_top_and_ai_count()
        snap["claude"] = ai_cnt
    else:
        cpu, used, total, listening, tops = linux_sample()
        gpu = nvidia_sample()
        if gpu:
            snap["gpu"] = gpu

    snap.update(cpu=cpu, mem_used=used, mem_total=total, top=tops, os_kind=("windows" if WINDOWS else ("mac" if MACOS else "linux")))
    try:
        snap["disk_free_gb"] = round(shutil.disk_usage("C:\\" if WINDOWS else "/").free / (1024 ** 3))
    except Exception:
        pass

    vols: list[dict] = []
    if WINDOWS:
        for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
            drive = f"{letter}:\\"
            if not _win_is_local_fixed_or_removable_drive(drive):
                continue
            try:
                du = shutil.disk_usage(drive)
                if du.total <= 0:
                    continue
                pct = round((du.used / du.total) * 100)
                vols.append(
                    {
                        "mount": f"{letter}:",
                        "total": du.total,
                        "used": du.used,
                        "avail": du.free,
                        "size_str": f"{round(du.total / (1024 ** 3))}G",
                        "used_str": f"{round(du.used / (1024 ** 3))}G",
                        "avail_str": f"{round(du.free / (1024 ** 3))}G",
                        "pct": pct,
                    }
                )
            except OSError:
                continue
    else:
        seen_devs: set[int] = set()
        env_mounts = [m.strip() for m in os.environ.get("SYMHOST_VOL_MOUNTS", "").split(",") if m.strip()]
        auto_vols = sorted(
            f"/{name}"
            for name in (os.listdir("/") if os.path.isdir("/") else [])
            if re.match(r"^vol\d+$", name) and os.path.isdir(f"/{name}")
        )
        mount_candidates = ["/", "/Volumes", *(env_mounts or auto_vols)]
        for mp in mount_candidates:
            if mp == "/Volumes" and os.path.isdir("/Volumes"):
                try:
                    sub_names = sorted(os.listdir("/Volumes"))
                except OSError:
                    sub_names = []
                for sub in sub_names:
                    if sub.startswith("."):
                        continue
                    sp = os.path.join("/Volumes", sub)
                    try:
                        if os.path.isdir(sp) and not os.path.islink(sp):
                            dev_id = os.stat(sp).st_dev
                            if dev_id in seen_devs:
                                continue
                            du = shutil.disk_usage(sp)
                            if du.total > 0:
                                seen_devs.add(dev_id)
                                vols.append(
                                    {
                                        "mount": sp,
                                        "total": du.total,
                                        "used": du.used,
                                        "avail": du.free,
                                        "size_str": f"{round(du.total / (1024 ** 3))}G",
                                        "used_str": f"{round(du.used / (1024 ** 3))}G",
                                        "avail_str": f"{round(du.free / (1024 ** 3))}G",
                                        "pct": round((du.used / du.total) * 100),
                                    }
                                )
                    except OSError:
                        continue
                continue
            if os.path.exists(mp):
                try:
                    dev_id = os.stat(mp).st_dev
                    if dev_id in seen_devs:
                        continue
                    du = shutil.disk_usage(mp)
                    if du.total > 0:
                        seen_devs.add(dev_id)
                        vols.append(
                            {
                                "mount": mp,
                                "total": du.total,
                                "used": du.used,
                                "avail": du.free,
                                "size_str": f"{round(du.total / (1024 ** 3))}G",
                                "used_str": f"{round(du.used / (1024 ** 3))}G",
                                "avail_str": f"{round(du.free / (1024 ** 3))}G",
                                "pct": round((du.used / du.total) * 100),
                            }
                        )
                except OSError:
                    continue
    snap["vols"] = vols
    snap["agy_web_up"] = 8889 in listening

    svc = []
    for s in service_defs or []:
        port = int(s.get("port") or 0)
        item = {"name": s.get("name") or f":{port}", "up": port in listening}
        if item["up"] and s.get("probe"):
            try:
                j = http_json(f"http://127.0.0.1:{port}{s['probe']}")
                if s["probe"] == "/system_stats":
                    dev = (j.get("devices") or [{}])[0]
                    vt = dev.get("vram_total") or 0
                    vf = dev.get("vram_free") or 0
                    item["detail"] = f"显存 {(vt - vf) / (1024 ** 3):.1f}/{vt / (1024 ** 3):.0f}G"
                elif "queue_running" in j:
                    item["detail"] = f"运行 {len(j['queue_running'])} · 排队 {len(j.get('queue_pending', []))}"
            except Exception:
                pass
        svc.append(item)
    snap["services"] = svc
    return snap


_PROXY_FORWARD_HEADERS = (
    "X-Forwarded-For",
    "X-Real-IP",
    "Forwarded",
    "CF-Connecting-IP",
    "Via",
    "CF-Ray",
)


def _strip_ip(ip_raw: str) -> str:
    return (ip_raw or "").strip().strip("[]").replace("::ffff:", "").split("%", 1)[0]


def _is_loopback_client(ip_raw: str) -> bool:
    raw = _strip_ip(ip_raw)
    if raw.lower() == "localhost":
        return True
    try:
        return bool(ipaddress.ip_address(raw).is_loopback)
    except ValueError:
        return False


def _is_trusted_subnet_client(ip_raw: str) -> bool:
    raw_cfg = os.environ.get("AITOWN_TRUST_LAN_SUBNETS", "").strip()
    if not raw_cfg:
        return False
    try:
        addr = ipaddress.ip_address(_strip_ip(ip_raw))
    except ValueError:
        return False
    for part in raw_cfg.split(","):
        cidr = part.strip()
        if not cidr:
            continue
        try:
            net = ipaddress.ip_network(cidr, strict=False)
        except ValueError:
            continue
        if net.prefixlen > 0 and addr in net:
            return True
    return False


def _is_lan_client(ip_raw: str) -> bool:
    raw = _strip_ip(ip_raw)
    try:
        addr = ipaddress.ip_address(raw)
        return bool(addr.is_loopback or addr.is_private or addr.is_link_local)
    except ValueError:
        return False


def _is_authorized_agent_request(headers, client_ip: str) -> bool:
    tok = (
        os.environ.get("FLEET_AGENT_TOKEN", "").strip()
        or os.environ.get("AITOWN_EDGE_TOKEN", "").strip()
        or os.environ.get("SYMHOST_EDGE_TOKEN", "").strip()
    )
    if tok:
        auth_hdr = str(headers.get("Authorization") or "").strip()
        alt_hdr = str(headers.get("X-SymHost-Token") or "").strip()
        provided = auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else alt_hdr
        return bool(provided) and hmac.compare_digest(provided.encode("utf-8"), tok.encode("utf-8"))

    if headers.get("CF-Connecting-IP") or headers.get("CF-Ray"):
        return False
    if any(str(headers.get(h) or "").strip() for h in _PROXY_FORWARD_HEADERS):
        return False
    if _is_loopback_client(client_ip):
        return True
    if _is_trusted_subnet_client(client_ip):
        return True
    if os.environ.get("AITOWN_ALLOW_INSECURE_LAN", "").strip() == "1" and _is_lan_client(client_ip):
        return True
    return False


def main() -> None:
    ap = argparse.ArgumentParser(description="Fleet 单机硬件与服务探针")
    ap.add_argument("profile", nargs="?", default="local", help="节点标识（默认 local）")
    ap.add_argument("--host", default=os.environ.get("FLEET_BIND_HOST", "127.0.0.1"), help="监听地址（默认 127.0.0.1）")
    ap.add_argument("--port", type=int, default=int(os.environ.get("FLEET_AGENT_PORT", "18801")))
    ap.add_argument("--macmon", action="store_true", help="macOS 下启用 macmon 采样功耗与温度")
    args = ap.parse_args()

    state = {"data": collect_local_snapshot(args.profile, use_macmon=args.macmon)}
    lock = threading.Lock()

    def loop() -> None:
        while True:
            time.sleep(3)
            try:
                snap = collect_local_snapshot(args.profile, use_macmon=args.macmon)
                with lock:
                    state["data"] = snap
            except Exception:
                time.sleep(2)

    threading.Thread(target=loop, daemon=True).start()

    class H(BaseHTTPRequestHandler):
        timeout = 15

        def log_message(self, *a) -> None:
            pass

        def do_GET(self) -> None:
            cip = str(self.client_address[0]) if self.client_address else ""
            if not _is_authorized_agent_request(self.headers, cip):
                self.send_response(403)
                self.end_headers()
                return
            host_hdr = str(self.headers.get("Host") or "").split(",", 1)[0].strip().lower()
            if host_hdr:
                h_only = host_hdr[1:host_hdr.find("]")] if host_hdr.startswith("[") and "]" in host_hdr else host_hdr.rsplit(":", 1)[0]
                if h_only not in ("localhost", socket.gethostname().split(".")[0].lower()) and not _is_lan_client(h_only) and not h_only.endswith((".local", ".lan", ".internal", ".home", ".home.arpa", ".localdomain")) and not re.match(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$", h_only):
                    self.send_response(403)
                    self.end_headers()
                    return
            else:
                self.send_response(403)
                self.end_headers()
                return
            if self.path.startswith("/api/agent") or self.path == "/":
                with lock:
                    body = json.dumps(state["data"], ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

    print(f"Fleet Agent [{args.profile}] listening on http://{args.host}:{args.port}/api/agent", flush=True)
    ThreadingHTTPServer((args.host, args.port), H).serve_forever()


if __name__ == "__main__":
    main()
