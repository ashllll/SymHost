#!/usr/bin/env python3
"""SymHost NAS 中心汇聚模块（算力心跳 + 原始会话增量镜像 + 跨端记忆双向同步 Hub）。

100% Python 标准库实现，供 ai-town/web-console/server.py 直接挂载：
  - POST /api/edge/heartbeat        接收 PC / Mac 实时硬件、GPU、磁盘与在线端口心跳
  - GET  /api/edge/mirror-manifest  返回指定主机在 NAS 镜像仓的文件清单 {rel_path: [size, mtime, sha256_32]}
  - POST /api/edge/mirror-sync      字节级断点续传 / 原子替换落盘原始 .jsonl 会话转录
  - POST /api/edge/mirror-prune     清理已归档/迁移的旧镜像文件
  - POST /api/hub/recall/push       接收边缘端 chat-recall 推送的纯净对话记忆包
  - GET  /api/hub/recall/pull       按单调递增 hub_seq 与 hub_epoch 向其他端增量分发跨机记忆
"""
from __future__ import annotations

import base64
import glob
import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import secrets
import shutil
import socket
import sqlite3
import tempfile
import threading
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any

HOST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,48}$")
_UPLOAD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,48}$")
_LAN_IP_RE = re.compile(r"^[0-9a-fA-F:.]{2,64}$")


def _normalize_lan_ip(raw: str) -> str:
    cand = _strip_ip_literal(raw)
    try:
        addr = ipaddress.ip_address(cand)
    except ValueError:
        return ""
    return str(addr) if is_private_lan_ip(str(addr), allow_cgnat=True) else ""
_SAFE_IMG_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_SINGLE_LABEL_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
ALLOWED_MIRROR_PREFIXES = ("antigravity/", "claude/", "codex/")
EXCLUDED_PATH_PARTS = {
    "node_modules",
    ".git",
    "secrets",
    "secret",
    "credentials",
}
SENSITIVE_FILENAME_TOKENS = (
    "auth_token",
    "access_token",
    "refresh_token",
    "id_token",
    "api_key",
    "credential",
    "secret",
)
SENSITIVE_EXACT_FILENAMES = {"auth.jsonl", "tokens.jsonl", "oauth.jsonl"}
HEARTBEAT_TTL_SEC = 300.0
HEARTBEAT_RETENTION_SEC = 30 * 86400.0
STALE_PART_TTL_SEC = 3600.0
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")


def is_private_lan_ip(ip_raw: str, *, allow_cgnat: bool | None = None) -> bool:
    raw = (ip_raw or "").strip()
    if not raw:
        return False
    if raw.lower() == "localhost":
        return True
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    if "%" in raw:
        raw = raw.split("%", 1)[0]
    if raw.lower().startswith("::ffff:"):
        raw = raw[7:]
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    if isinstance(addr, ipaddress.IPv4Address):
        if (
            addr in ipaddress.ip_network("10.0.0.0/8")
            or addr in ipaddress.ip_network("172.16.0.0/12")
            or addr in ipaddress.ip_network("192.168.0.0/16")
        ):
            return True
        cgnat_ok = (
            (os.environ.get("AITOWN_ALLOW_CGNAT", "").strip() in ("1", "true", "yes"))
            if allow_cgnat is None
            else bool(allow_cgnat)
        )
        if cgnat_ok and addr in _CGNAT_NET:
            return True
        return False
    # IPv6 link-local (fe80::/10) or Unique Local Address (fc00::/7)
    return bool(addr.is_link_local or (addr.packed[0] & 0xFE) == 0xFC)


def extract_host_name(host_header: str) -> str:
    raw = (host_header or "").split(",", 1)[0].strip().lower()
    if not raw:
        return ""
    if raw.startswith("["):
        end = raw.find("]")
        return raw[1:end] if end > 1 else ""
    if ":" in raw:
        return raw.rsplit(":", 1)[0].strip()
    return raw


def is_allowed_lan_host(host_header: str) -> bool:
    """Block DNS Rebinding attacks against zero-token LAN endpoints by rejecting public domain Host headers."""
    h = extract_host_name(host_header)
    if not h:
        return False
    if is_private_lan_ip(h, allow_cgnat=True):
        return True
    local_hn = ""
    try:
        local_hn = socket.gethostname().split(".")[0].strip().lower()
    except OSError:
        pass
    if local_hn and h == local_hn:
        return True
    if _SINGLE_LABEL_HOST_RE.match(h):
        return True
    if h.endswith((".local", ".lan", ".internal", ".home", ".home.arpa", ".localdomain")):
        return True
    extra = os.environ.get("AITOWN_ALLOWED_HOSTS", "").strip()
    if extra:
        allowed = {x.strip().lower() for x in extra.split(",") if x.strip()}
        if h in allowed:
            return True
    return False


def _hdr_get(headers: Any, name: str) -> str:
    """Case-insensitive header lookup across HTTPMessage and plain dict mappings."""
    if headers is None:
        return ""
    val = headers.get(name)
    if val is not None:
        return str(val)
    if isinstance(headers, dict):
        low = name.lower()
        for k, v in headers.items():
            if str(k).lower() == low and v is not None:
                return str(v)
    return ""


def is_same_origin_browser_write(headers: Any) -> bool:
    """Block cross-site browser CSRF mutations when Origin or Sec-Fetch-Site is present."""
    sec_site = _hdr_get(headers, "Sec-Fetch-Site").strip().lower()
    if sec_site == "cross-site":
        return False
    origin = _hdr_get(headers, "Origin").strip()
    if not origin:
        return True
    if origin.lower() == "null":
        return False
    try:
        parsed = urllib.parse.urlsplit(origin)
        origin_host = (parsed.netloc or "").strip().lower()
    except Exception:
        return False
    req_host = _hdr_get(headers, "Host").split(",", 1)[0].strip().lower()
    if not origin_host or not req_host:
        return False
    return origin_host == req_host


_PROXY_FORWARD_HEADERS = (
    "X-Forwarded-For",
    "X-Real-IP",
    "Forwarded",
    "CF-Connecting-IP",
    "Via",
    "CF-Ray",
)


def _strip_ip_literal(ip_raw: str) -> str:
    raw = (ip_raw or "").strip()
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    if "%" in raw:
        raw = raw.split("%", 1)[0]
    if raw.lower().startswith("::ffff:"):
        raw = raw[7:]
    return raw


def _is_loopback_ip(ip_raw: str) -> bool:
    raw = _strip_ip_literal(ip_raw)
    if not raw:
        return False
    if raw.lower() == "localhost":
        return True
    try:
        return bool(ipaddress.ip_address(raw).is_loopback)
    except ValueError:
        return False


def _is_trusted_lan_subnet_ip(ip_raw: str, env_var: str = "AITOWN_TRUST_LAN_SUBNETS") -> bool:
    raw_cfg = os.environ.get(env_var, "").strip()
    if not raw_cfg:
        return False
    raw = _strip_ip_literal(ip_raw)
    try:
        addr = ipaddress.ip_address(raw)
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
        if net.prefixlen == 0:
            continue
        if addr in net:
            return True
    return False


def is_authorized_edge_request(
    headers: Any,
    client_ip: str,
    expected_token: str = "",
    *,
    is_mutation: bool = False,
) -> bool:
    """校验边缘同步请求权限：配置了令牌时强制常量时间比对；未配置时仅允许本机环回直连并拦截代理头/DNS Rebinding/跨站 CSRF（局域网免令牌需显式 opt-in）。"""
    if is_mutation and not is_same_origin_browser_write(headers):
        return False

    tok = (expected_token or "").strip()
    if tok:
        auth_hdr = _hdr_get(headers, "Authorization").strip()
        alt_hdr = _hdr_get(headers, "X-SymHost-Token").strip()
        provided = auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else alt_hdr
        if not provided:
            return False
        return hmac.compare_digest(provided.encode("utf-8"), tok.encode("utf-8"))

    # 零配置模式：拦截公网域名 Host（DNS Rebinding）与外部隧道头
    host_hdr = _hdr_get(headers, "Host").strip()
    if not host_hdr or not is_allowed_lan_host(host_hdr):
        return False
    if _hdr_get(headers, "CF-Connecting-IP") or _hdr_get(headers, "CF-Ray"):
        return False

    allow_insecure_lan = os.environ.get("AITOWN_ALLOW_INSECURE_LAN", "").strip() == "1"
    has_proxy_hdr = any(bool(_hdr_get(headers, h).strip()) for h in _PROXY_FORWARD_HEADERS)
    if has_proxy_hdr:
        if not allow_insecure_lan:
            return False
        xff_raw = _hdr_get(headers, "X-Forwarded-For").strip()
        if xff_raw:
            hops = [h.strip() for h in xff_raw.split(",") if h.strip()]
            if not hops or not all(is_private_lan_ip(h) for h in hops):
                return False
        x_real = _hdr_get(headers, "X-Real-IP").strip()
        if x_real and not is_private_lan_ip(x_real):
            return False

    if _is_loopback_ip(client_ip):
        return True
    if _is_trusted_lan_subnet_ip(client_ip):
        return True
    if allow_insecure_lan and is_private_lan_ip(client_ip):
        return True
    return False


def is_safe_mirror_rel_path(rel_path: str) -> bool:
    if not isinstance(rel_path, str) or not rel_path or len(rel_path) > 512:
        return False
    if "\\" in rel_path or "\x00" in rel_path or rel_path.startswith("/"):
        return False
    if rel_path == "codex/state_5.sqlite":
        return True
    if not rel_path.startswith(ALLOWED_MIRROR_PREFIXES) or not rel_path.endswith(".jsonl"):
        return False
    parts = rel_path.split("/")
    if any(not p or p in (".", "..") for p in parts):
        return False
    lower_parts = {p.lower() for p in parts}
    if lower_parts & EXCLUDED_PATH_PARTS:
        return False
    fname = parts[-1].lower()
    if fname in SENSITIVE_EXACT_FILENAMES:
        return False
    return not any(t in fname for t in SENSITIVE_FILENAME_TOKENS)


def compute_full_sha256(fp: Path, max_bytes: int | None = None) -> str:
    """Compute a 32-hex-char SHA-256 digest over the entire file (or first max_bytes)."""
    h = hashlib.sha256()
    remaining = max_bytes
    with fp.open("rb") as fh:
        while True:
            to_read = 262144 if remaining is None else min(262144, remaining)
            if to_read <= 0:
                break
            blk = fh.read(to_read)
            if not blk:
                break
            h.update(blk)
            if remaining is not None:
                remaining -= len(blk)
    return h.hexdigest()[:32]


def compute_prefix_sig(fp: Path, size: int) -> str:
    """Compute full 32-hex-char SHA-256 over [0..size) so middle-byte edits are never missed."""
    if size <= 0:
        return ""
    return compute_full_sha256(fp, max_bytes=size)


def _safe_num(val: Any, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool):
        return default
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except (ValueError, TypeError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    return int(round(_safe_num(val, float(default))))


def _fmt_gb_str(num_bytes: int | float) -> str:
    val = _safe_num(num_bytes, 0.0)
    if val >= 1024 ** 4:
        return f"{val / (1024 ** 4):.1f}T"
    if val >= 1024 ** 3:
        return f"{round(val / (1024 ** 3))}G"
    return f"{max(1, round(val / (1024 ** 2)))}M"


def _sanitize_vols(raw_vols: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_vols, list):
        return []
    out: list[dict[str, Any]] = []
    for v in raw_vols:
        if not isinstance(v, dict):
            continue
        tot = _safe_int(v.get("total"), 0)
        if tot <= 0:
            continue
        used = max(0, _safe_int(v.get("used"), 0))
        avail = max(0, _safe_int(v.get("avail"), 0))
        raw_pct = v.get("pct")
        if raw_pct is not None and not isinstance(raw_pct, bool):
            pct = max(0, min(100, _safe_int(raw_pct, round(used / max(1, tot) * 100))))
        else:
            pct = max(0, min(100, round(used / max(1, tot) * 100)))
        cleaned: dict[str, Any] = {
            "mount": str(v.get("mount") or "/"),
            "total": tot,
            "used": used,
            "avail": avail,
            "pct": pct,
        }
        for sk in ("size_str", "used_str", "avail_str"):
            if v.get(sk) is not None:
                cleaned[sk] = str(v.get(sk))
        out.append(cleaned)
    return out


class EdgeHeartbeatStore:
    """管理 PC / Mac 边缘节点主动推送的实时算力与磁盘心跳快照。"""

    def __init__(
        self,
        state_file: Path,
        ttl_sec: float = HEARTBEAT_TTL_SEC,
        retention_sec: float = HEARTBEAT_RETENTION_SEC,
    ) -> None:
        self.state_file = state_file
        self.ttl_sec = ttl_sec
        self.retention_sec = retention_sec
        self._lock = threading.RLock()
        self._nodes: dict[str, dict[str, Any]] = {}
        self._last_persist = 0.0
        self._load()

    def _load(self) -> None:
        now = time.time()
        try:
            if self.state_file.is_file():
                raw = json.loads(self.state_file.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for k, v in raw.items():
                        if isinstance(k, str) and HOST_ID_RE.match(k) and isinstance(v, dict):
                            seen = _safe_num(v.get("last_seen"), 0.0)
                            if seen <= 0 or (now - seen) <= self.retention_sec:
                                self._nodes[k] = v
        except Exception:
            pass

    def _prune_retired_locked(self, now: float) -> bool:
        expired = [
            k
            for k, v in self._nodes.items()
            if (now - _safe_num(v.get("last_seen"), now)) > self.retention_sec
        ]
        for k in expired:
            self._nodes.pop(k, None)
        return bool(expired)

    def _persist(self, force: bool = False) -> None:
        now = time.time()
        if not force and (now - self._last_persist) < 10.0:
            return
        tmp_path: str | None = None
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=str(self.state_file.parent),
                prefix=f".{self.state_file.name}.",
                suffix=".tmp",
                delete=False,
            ) as fh:
                tmp_path = fh.name
                json.dump(self._nodes, fh, ensure_ascii=False, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, self.state_file)
            tmp_path = None
            self._last_persist = now
        except OSError:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def record(self, payload: dict[str, Any], client_ip: str) -> dict[str, Any]:
        host_id = str(payload.get("host_id") or "").strip().lower()
        if not HOST_ID_RE.match(host_id):
            raise ValueError("invalid host_id")
        snap = dict(payload.get("snapshot")) if isinstance(payload.get("snapshot"), dict) else {}
        if "vols" in snap:
            snap["vols"] = _sanitize_vols(snap.get("vols"))
        now = time.time()
        norm_lan_ip = _normalize_lan_ip(str(payload.get("lan_ip") or ""))
        clean_client_ip = _strip_ip_literal(client_ip)
        if norm_lan_ip and norm_lan_ip not in ("127.0.0.1", "::1"):
            effective_ip = norm_lan_ip
        else:
            effective_ip = clean_client_ip if _LAN_IP_RE.match(clean_client_ip) else ""
        raw_img = os.path.basename(str(payload.get("image") or "").strip())
        safe_img = raw_img if _SAFE_IMG_RE.match(raw_img) else ""
        raw_port = _safe_int(payload.get("agy_web_port"), 0)
        safe_port = raw_port if 0 < raw_port <= 65535 else 0

        with self._lock:
            pruned = self._prune_retired_locked(now)
            is_new = host_id not in self._nodes
            entry = {
                "host_id": host_id,
                "name": str(payload.get("name") or snap.get("host") or host_id).strip()[:64],
                "kind": str(payload.get("kind") or snap.get("os_kind") or "mac").strip()[:24],
                "spec": str(payload.get("spec") or "").strip()[:120],
                "image": safe_img,
                "ip": effective_ip,
                "agy_web_port": safe_port,
                "busy_sessions": max(0, _safe_int(payload.get("busy_sessions"), 0)),
                "sessions_24h": max(0, _safe_int(payload.get("sessions_24h"), 0)),
                "snapshot": snap,
                "last_seen": now,
            }
            self._nodes[host_id] = entry
            self._persist(force=is_new or pruned)
        return {"ok": True, "host_id": host_id, "online": True, "ip": effective_ip}

    def remove(self, host_id: str) -> bool:
        hid = (host_id or "").strip().lower()
        with self._lock:
            removed = self._nodes.pop(hid, None) is not None
            if removed:
                self._persist(force=True)
            return removed

    def list_ids(self) -> list[str]:
        with self._lock:
            self._prune_retired_locked(time.time())
            return sorted(self._nodes.keys())

    def get(self, host_id: str) -> dict[str, Any] | None:
        with self._lock:
            entry = self._nodes.get(host_id)
            return dict(entry) if entry else None

    def is_online(self, entry: dict[str, Any] | None) -> bool:
        if not entry:
            return False
        return (time.time() - float(entry.get("last_seen") or 0)) <= self.ttl_sec

    def to_node_meta(self, host_id: str, idx: int) -> dict[str, Any] | None:
        entry = self.get(host_id)
        if not entry:
            return None
        kind = entry.get("kind") or "mac"
        snap = entry.get("snapshot") or {}
        has_nv_gpu = isinstance(snap.get("gpu"), dict) and bool(snap["gpu"].get("name"))
        if kind == "windows":
            ui_kind = "gpu" if has_nv_gpu else "windows"
        elif kind in ("mac", "gpu", "linux", "windows") or kind.startswith("nas"):
            ui_kind = kind
        else:
            ui_kind = "mac"
        default_img = "rtx5090.webp" if ui_kind == "gpu" else ("mac-studio.webp" if ui_kind == "mac" else "mac-mini.webp")
        img = entry.get("image") or default_img
        if not img.startswith("/"):
            img = f"/v3/assets/{img}"
        code = re.sub(r"[^A-Za-z0-9]", "", host_id.upper())[:2] or f"E{idx}"
        agy_note = f" · AGY 工作台 http://{entry['ip']}:{entry['agy_web_port']}" if entry.get("agy_web_port") else ""
        role_txt = f"局域网边缘工作站 ({entry.get('ip') or 'LAN'}){agy_note}"
        return {
            "id": host_id,
            "name": entry.get("name") or host_id,
            "code": code,
            "shortRole": f"{entry.get('spec') or '边缘计算节点'}",
            "role": role_txt,
            "spec": entry.get("spec") or "",
            "kind": ui_kind,
            "local": False,
            "img": img,
            "nas": 0,
            "fans": [],
        }

    def to_fleet_entry(self, host_id: str, override_meta: dict[str, Any] | None = None) -> dict[str, Any] | None:
        entry = self.get(host_id)
        if not entry:
            return None
        online = self.is_online(entry)
        snap = entry.get("snapshot") or {}
        mem_used_gb = round(_safe_num(snap.get("mem_used")) / (1024 ** 3), 1)
        mem_tot_gb = max(1, round(_safe_num(snap.get("mem_total"), 1.0) / (1024 ** 3)))
        mem_pct = min(100.0, round(mem_used_gb / mem_tot_gb * 100, 1))
        cpu_val = max(0, min(100, _safe_int(snap.get("cpu"), 0))) if online else 0
        nv_gpu = snap.get("gpu") if isinstance(snap.get("gpu"), dict) else None
        raw_gpu_val = (nv_gpu.get("util") if nv_gpu else snap.get("gpu_util")) if online else 0
        gpu_val = max(0, min(100, _safe_int(raw_gpu_val, 0))) if raw_gpu_val is not None else 0
        is_mac = (entry.get("kind") == "mac") or (snap.get("os_kind") == "mac")
        mem_note = "统一内存" if is_mac else "系统内存"
        busy_sess = max(0, _safe_int(entry.get("busy_sessions"), 0)) if online else 0
        sess_24h = max(0, _safe_int(entry.get("sessions_24h"), 0))

        name = (override_meta or {}).get("name") or entry.get("name") or host_id
        role = (override_meta or {}).get("shortRole") or (override_meta or {}).get("role") or entry.get("spec") or ""
        spec = (override_meta or {}).get("spec") or entry.get("spec") or ""

        if not online:
            assign = "节点当前休眠或离线（保留最近快照）"
        elif busy_sess > 0:
            assign = f"{busy_sess} 个活跃会话运行中"
        elif entry.get("agy_web_port"):
            assign = f"在线就绪 · AGY Web :{entry['agy_web_port']}"
        else:
            assign = "局域网在线运行中"

        vram_pair = (
            [round(_safe_num(nv_gpu.get("mem_used")) / 1024, 1), round(_safe_num(nv_gpu.get("mem_total")) / 1024, 1)]
            if nv_gpu and _safe_num(nv_gpu.get("mem_total")) > 0
            else [mem_used_gb, mem_tot_gb]
        )
        return {
            "id": host_id,
            "name": name,
            "role": role,
            "spec": spec,
            "ip": entry.get("ip") or "",
            "agy_web_url": f"http://{entry['ip']}:{entry['agy_web_port']}" if entry.get("ip") and entry.get("agy_web_port") else "",
            "online": online,
            "busy": online and (cpu_val >= 60 or busy_sess > 0),
            "assignment": assign,
            "stats": [
                {"label": "CPU", "value": cpu_val, "unit": "%", "note": "实时负载" if online else "离线", "meter": cpu_val},
                {"label": "内存", "value": mem_used_gb, "unit": f"/ {mem_tot_gb} GB", "note": mem_note, "meter": mem_pct},
                {
                    "label": "GPU",
                    "value": gpu_val if gpu_val is not None else 0,
                    "unit": "%",
                    "note": nv_gpu.get("name", "图形核心") if nv_gpu else "图形核心",
                    "meter": gpu_val or 0,
                },
                {"label": "磁盘可用", "value": snap.get("disk_free_gb", "—"), "unit": "GB", "note": "系统卷", "meter": None},
                {"label": "活跃会话", "value": busy_sess, "unit": "", "note": f"24h 共 {sess_24h} 个会话", "meter": None},
            ],
            "ov": {
                "cpu": cpu_val,
                "mem": [mem_used_gb, mem_tot_gb],
                "gpu": gpu_val,
                "vram": vram_pair,
                "vram_unified": is_mac and not nv_gpu,
            },
        }

    def to_hw_entry(self, host_id: str) -> dict[str, Any] | None:
        entry = self.get(host_id)
        if not entry or not self.is_online(entry):
            return None
        snap = entry.get("snapshot") or {}
        nv_gpu = snap.get("gpu") if isinstance(snap.get("gpu"), dict) else None
        gpu_hw = None
        if nv_gpu:
            # fleet_agent reports GPU memory in MiB; web-console live.hw expects Bytes
            gpu_hw = {
                "name": str(nv_gpu.get("name") or "GPU")[:64],
                "util": _safe_num(nv_gpu.get("util")),
                "mem_used": _safe_num(nv_gpu.get("mem_used")) * (1024 ** 2),
                "mem_total": _safe_num(nv_gpu.get("mem_total")) * (1024 ** 2),
                "power": _safe_num(nv_gpu.get("power")),
                "temp": _safe_num(nv_gpu.get("temp")),
            }
        elif snap.get("gpu_util") is not None:
            is_mac = (entry.get("kind") == "mac") or (snap.get("os_kind") == "mac")
            gpu_hw = {
                "name": "Apple Silicon GPU" if is_mac else "Integrated GPU",
                "util": _safe_num(snap.get("gpu_util")),
                "mem_used": _safe_num(snap.get("mem_used")) if is_mac else 0.0,
                "mem_total": _safe_num(snap.get("mem_total")) if is_mac else 0.0,
                "power": _safe_num(snap.get("power")),
                "temp": _safe_num(snap.get("temp")),
            }
        vols_hw = []
        for v in snap.get("vols") or []:
            if isinstance(v, dict) and _safe_int(v.get("total")) > 0:
                vols_hw.append(
                    {
                        "mount": str(v.get("mount") or "/"),
                        "total": _safe_int(v.get("total")),
                        "avail": _safe_int(v.get("avail")),
                        "used": _safe_int(v.get("used")),
                    }
                )
        return {
            "cpu": _safe_num(snap.get("cpu")),
            "mem_total": _safe_int(snap.get("mem_total")),
            "mem_used": _safe_int(snap.get("mem_used")),
            "gpu": gpu_hw,
            "vols": vols_hw,
            "time": _safe_int(entry.get("last_seen"), int(time.time())),
        }

    def to_disks_entry(self, host_id: str) -> list[dict[str, Any]] | None:
        entry = self.get(host_id)
        if not entry:
            return None
        snap = entry.get("snapshot") or {}
        raw_vols = snap.get("vols") or []
        if not isinstance(raw_vols, list) or not raw_vols:
            return None
        out = []
        for v in raw_vols:
            if not isinstance(v, dict):
                continue
            tot = _safe_int(v.get("total"), 0)
            if tot <= 0:
                continue
            used = max(0, _safe_int(v.get("used"), 0))
            avail = max(0, _safe_int(v.get("avail"), 0))
            raw_pct = v.get("pct")
            pct = (
                max(0, min(100, _safe_int(raw_pct, round(used / max(1, tot) * 100))))
                if raw_pct is not None and not isinstance(raw_pct, bool)
                else max(0, min(100, round(used / max(1, tot) * 100)))
            )
            out.append(
                {
                    "mount": str(v.get("mount") or "/"),
                    "size": str(v.get("size_str") or _fmt_gb_str(tot)),
                    "used": str(v.get("used_str") or _fmt_gb_str(used)),
                    "avail": str(v.get("avail_str") or _fmt_gb_str(avail)),
                    "pct": pct,
                }
            )
        return out or None


class EdgeMirrorStore:
    """管理边缘节点增量上传的原始会话转录文件（全文件 SHA-256 指纹内存缓存 + 独立会话 .part 原子替换）。"""

    def __init__(self, mirrors_root: Path) -> None:
        self.mirrors_root = mirrors_root
        self._locks_guard = threading.Lock()
        self._host_locks: dict[str, threading.Lock] = {}
        # Memoized (size, mtime_ns) -> sha256_32 per (host_id, rel_path) so idle manifest polls do 0 disk reads
        self._sig_cache: dict[tuple[str, str], tuple[int, int, str]] = {}

    def _lock_for(self, host_id: str) -> threading.Lock:
        with self._locks_guard:
            lk = self._host_locks.get(host_id)
            if lk is None:
                lk = threading.Lock()
                self._host_locks[host_id] = lk
            return lk

    def _cached_full_sha(self, hid: str, rel: str, fp: Path, st: os.stat_result) -> str:
        sz = int(st.st_size)
        if sz <= 0:
            return ""
        mt_ns = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)))
        ck = (hid, rel)
        prev = self._sig_cache.get(ck)
        if prev is not None and prev[0] == sz and prev[1] == mt_ns:
            return prev[2]
        digest = compute_full_sha256(fp)
        self._sig_cache[ck] = (sz, mt_ns, digest)
        return digest

    def _sweep_stale_parts_locked(self, host_dir: Path, now: float) -> None:
        if not host_dir.is_dir():
            return
        for part_fp in host_dir.rglob("*.part"):
            try:
                if part_fp.is_file() and (now - part_fp.stat().st_mtime) > STALE_PART_TTL_SEC:
                    part_fp.unlink()
            except OSError:
                continue

    def get_manifest(self, host_id: str) -> dict[str, Any]:
        hid = (host_id or "").strip().lower()
        if not HOST_ID_RE.match(hid):
            raise ValueError("invalid host_id")
        host_dir = self.mirrors_root / hid
        files: dict[str, list[Any]] = {}
        now = time.time()
        with self._lock_for(hid):
            if host_dir.is_dir():
                self._sweep_stale_parts_locked(host_dir, now)
                for sub in ("antigravity", "claude", "codex"):
                    sub_dir = host_dir / sub
                    if not sub_dir.is_dir():
                        continue
                    for fp in sub_dir.rglob("*.jsonl"):
                        if not fp.is_file():
                            continue
                        rel = fp.relative_to(host_dir).as_posix()
                        if not is_safe_mirror_rel_path(rel):
                            continue
                        try:
                            st = fp.stat()
                            sz = int(st.st_size)
                            sig = self._cached_full_sha(hid, rel, fp, st)
                            files[rel] = [sz, round(float(st.st_mtime), 3), sig]
                        except OSError:
                            continue
                codex_db = host_dir / "codex" / "state_5.sqlite"
                if codex_db.is_file():
                    try:
                        st_db = codex_db.stat()
                        sz_db = int(st_db.st_size)
                        sig_db = self._cached_full_sha(hid, "codex/state_5.sqlite", codex_db, st_db)
                        files["codex/state_5.sqlite"] = [sz_db, round(float(st_db.st_mtime), 3), sig_db]
                    except OSError:
                        pass
        return {"ok": True, "host_id": hid, "files": files}

    def prune_files(self, payload: dict[str, Any]) -> dict[str, Any]:
        hid = str(payload.get("host_id") or "").strip().lower()
        if not HOST_ID_RE.match(hid):
            raise ValueError("invalid host_id")
        rel_paths = payload.get("rel_paths") or []
        if not isinstance(rel_paths, list):
            raise ValueError("invalid rel_paths")
        host_root = (self.mirrors_root / hid).resolve()
        pruned = 0
        if not host_root.is_dir():
            return {"ok": True, "host_id": hid, "pruned": 0}
        with self._lock_for(hid):
            for raw_rel in rel_paths[:2000]:
                rel = str(raw_rel or "").strip()
                if not is_safe_mirror_rel_path(rel):
                    continue
                target = (host_root / Path(*rel.split("/"))).resolve()
                try:
                    target.relative_to(host_root)
                except ValueError:
                    continue
                self._sig_cache.pop((hid, rel), None)
                try:
                    if target.is_file():
                        target.unlink()
                        pruned += 1
                except OSError:
                    pass
                if target.parent.is_dir():
                    for p_cand in target.parent.glob(glob.escape(target.name) + "*.part"):
                        try:
                            p_cand.unlink()
                        except OSError:
                            pass
                cur_dir = target.parent
                while cur_dir != host_root and host_root in cur_dir.parents:
                    try:
                        cur_dir.rmdir()
                    except OSError:
                        break
                    cur_dir = cur_dir.parent
        return {"ok": True, "host_id": hid, "pruned": pruned}

    def write_chunk(self, payload: dict[str, Any]) -> dict[str, Any]:
        hid = str(payload.get("host_id") or "").strip().lower()
        if not HOST_ID_RE.match(hid):
            raise ValueError("invalid host_id")
        rel_path = str(payload.get("rel_path") or "").strip()
        if not is_safe_mirror_rel_path(rel_path):
            raise ValueError("unsafe rel_path")

        mode = str(payload.get("mode") or "replace").strip()
        if mode not in ("replace", "replace_cont", "append"):
            raise ValueError("invalid mode")
        offset = int(payload.get("offset") or 0)
        if offset < 0:
            raise ValueError("negative offset")
        raw_upload_id = str(payload.get("upload_id") or "").strip()
        if raw_upload_id and not _UPLOAD_ID_RE.match(raw_upload_id):
            raise ValueError("invalid upload_id")
        raw_mtime = payload.get("mtime")
        try:
            mtime = float(raw_mtime) if raw_mtime is not None else time.time()
            if not math.isfinite(mtime) or mtime <= 0:
                mtime = time.time()
        except (ValueError, TypeError):
            mtime = time.time()
        is_final = bool(payload.get("is_final", True))
        b64_str = str(payload.get("data_b64") or "")
        max_b64_len = (4 * 1024 * 1024 * 4) // 3 + 16
        if len(b64_str) > max_b64_len:
            raise ValueError("chunk exceeds 4MB limit")
        chunk = base64.b64decode(b64_str.encode("ascii"), validate=True) if b64_str else b""
        if len(chunk) > 4 * 1024 * 1024:
            raise ValueError("chunk exceeds 4MB limit")

        self.mirrors_root.mkdir(parents=True, exist_ok=True)
        host_root = (self.mirrors_root / hid).resolve()
        host_root.mkdir(parents=True, exist_ok=True)
        target = (host_root / Path(*rel_path.split("/"))).resolve()
        target.relative_to(host_root)

        part_suffix = f".{raw_upload_id}.part" if raw_upload_id else ".part"
        part_path = target.with_name(target.name + part_suffix)

        def _finalize_part() -> None:
            os.utime(part_path, (mtime, mtime))
            os.replace(part_path, target)
            legacy_part = target.with_name(target.name + ".part")
            if legacy_part != part_path and legacy_part.is_file():
                try:
                    legacy_part.unlink()
                except OSError:
                    pass
            self._sig_cache.pop((hid, rel_path), None)
            try:
                st_fin = target.stat()
                self._cached_full_sha(hid, rel_path, target, st_fin)
            except OSError:
                self._sig_cache.pop((hid, rel_path), None)

        with self._lock_for(hid):
            target.parent.mkdir(parents=True, exist_ok=True)

            if mode == "replace":
                if offset != 0:
                    raise ValueError("replace mode requires offset=0")
                with part_path.open("wb") as fh:
                    fh.write(chunk)
                    fh.flush()
                    os.fsync(fh.fileno())
                if is_final:
                    _finalize_part()
                return {"ok": True, "written": len(chunk), "finalized": is_final}

            if mode == "replace_cont":
                if not part_path.is_file():
                    return {"ok": False, "need_full": True, "remote_size": 0}
                cur_part_sz = part_path.stat().st_size
                if cur_part_sz != offset:
                    try:
                        part_path.unlink()
                    except OSError:
                        pass
                    return {"ok": False, "need_full": True, "remote_size": 0}
                with part_path.open("ab") as fh:
                    fh.write(chunk)
                    fh.flush()
                    os.fsync(fh.fileno())
                if is_final:
                    _finalize_part()
                return {"ok": True, "written": len(chunk), "finalized": is_final}

            # mode == "append": stage existing target into isolated .part first so readers never see partial lines
            if rel_path == "codex/state_5.sqlite" or not target.is_file():
                return {"ok": False, "need_full": True, "remote_size": 0}
            cur_sz = target.stat().st_size
            if cur_sz != offset:
                return {"ok": False, "need_full": True, "remote_size": cur_sz}
            shutil.copyfile(target, part_path)
            with part_path.open("ab") as fh:
                fh.write(chunk)
                fh.flush()
                os.fsync(fh.fileno())
            if is_final:
                _finalize_part()
            return {"ok": True, "written": len(chunk), "finalized": is_final}


class RecallHubStore:
    """基于 SQLite WAL 的多端记忆双向同步中心（hub_epoch 实例标识 + 单调递增 hub_seq 游标 + 删除墓碑）。"""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._write_lock = threading.RLock()
        self.hub_epoch = ""
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_db(self) -> None:
        with self._write_lock:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS hub_meta (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS hub_seq_counter (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        seq INTEGER NOT NULL
                    );
                    INSERT OR IGNORE INTO hub_seq_counter(id, seq) VALUES (1, 0);

                    CREATE TABLE IF NOT EXISTS hub_bundles (
                        host_id TEXT NOT NULL,
                        source_key TEXT NOT NULL,
                        source TEXT NOT NULL DEFAULT 'antigravity',
                        conv_id TEXT NOT NULL DEFAULT '',
                        title TEXT NOT NULL DEFAULT '',
                        messages_json TEXT NOT NULL DEFAULT '[]',
                        content_hash TEXT NOT NULL DEFAULT '',
                        deleted INTEGER NOT NULL DEFAULT 0,
                        hub_seq INTEGER NOT NULL,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (host_id, source_key)
                    );
                    CREATE INDEX IF NOT EXISTS idx_hub_bundles_seq ON hub_bundles(hub_seq ASC);
                    """
                )
                row = conn.execute("SELECT value FROM hub_meta WHERE key = 'hub_epoch'").fetchone()
                if row and row[0]:
                    self.hub_epoch = str(row[0])
                else:
                    self.hub_epoch = secrets.token_hex(8)
                    conn.execute(
                        "INSERT OR REPLACE INTO hub_meta(key, value) VALUES ('hub_epoch', ?)",
                        (self.hub_epoch,),
                    )
                conn.commit()
            finally:
                conn.close()

    def _ensure_epoch(self, conn: sqlite3.Connection) -> str:
        row = conn.execute("SELECT value FROM hub_meta WHERE key = 'hub_epoch'").fetchone()
        if row and row[0]:
            self.hub_epoch = str(row[0])
            return self.hub_epoch
        self.hub_epoch = secrets.token_hex(8)
        conn.execute("INSERT OR REPLACE INTO hub_meta(key, value) VALUES ('hub_epoch', ?)", (self.hub_epoch,))
        return self.hub_epoch

    def _next_seq(self, conn: sqlite3.Connection) -> int:
        conn.execute("UPDATE hub_seq_counter SET seq = seq + 1 WHERE id = 1")
        row = conn.execute("SELECT seq FROM hub_seq_counter WHERE id = 1").fetchone()
        return int(row[0]) if row else 1

    @staticmethod
    def _escape_glob(val: str) -> str:
        return re.sub(r"([*?\[])", r"[\1]", val)

    def push_bundles(self, payload: dict[str, Any]) -> dict[str, Any]:
        hid = str(payload.get("host_id") or "").strip().lower()
        if not HOST_ID_RE.match(hid):
            raise ValueError("invalid host_id")
        bundles = payload.get("bundles") or []
        deleted_keys = payload.get("deleted_keys") or []
        if not isinstance(bundles, list) or not isinstance(deleted_keys, list):
            raise ValueError("invalid bundles or deleted_keys")
        if len(bundles) > 500 or len(deleted_keys) > 2000:
            raise ValueError("batch size exceeds limit")

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        updated_count = 0
        unchanged_count = 0
        deleted_count = 0

        with self._write_lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    epoch = self._ensure_epoch(conn)
                    for dk_raw in deleted_keys:
                        dk = str(dk_raw or "").strip()
                        if not dk or len(dk) > 512:
                            continue
                        glob_pat = f"{self._escape_glob(dk)}#part*"
                        matching_rows = conn.execute(
                            """
                            SELECT source_key, deleted FROM hub_bundles
                            WHERE host_id = ? AND (source_key = ? OR source_key GLOB ?)
                            """,
                            (hid, dk, glob_pat),
                        ).fetchall()
                        for m_sk, m_del in matching_rows:
                            if int(m_del) == 0:
                                seq = self._next_seq(conn)
                                conn.execute(
                                    """
                                    UPDATE hub_bundles
                                    SET messages_json = '[]', content_hash = '', deleted = 1, hub_seq = ?, updated_at = ?
                                    WHERE host_id = ? AND source_key = ?
                                    """,
                                    (seq, now_str, hid, m_sk),
                                )
                                deleted_count += 1

                    for b in bundles:
                        if not isinstance(b, dict):
                            continue
                        sk = str(b.get("source_key") or "").strip()
                        if not sk or len(sk) > 512:
                            continue
                        src = str(b.get("source") or "antigravity").strip()[:48]
                        cid = str(b.get("conv_id") or sk).strip()[:128]
                        title = str(b.get("title") or "").strip()[:300]
                        raw_msgs = b.get("messages")
                        if not isinstance(raw_msgs, list):
                            continue
                        clean_msgs = []
                        for m in raw_msgs:
                            if not isinstance(m, (list, tuple)) or len(m) < 4:
                                continue
                            txt = str(m[3] or "").strip()
                            if not txt:
                                continue
                            item: list[Any] = [
                                str(m[0] or "user")[:24],
                                _safe_int(m[1], 0),
                                str(m[2] or "")[:32],
                                txt[:16000],
                            ]
                            if len(m) >= 6:
                                row_cid = str(m[4] if m[4] is not None else cid)[:128] or cid
                                row_title = ("" if m[5] is None else str(m[5]))[:300]
                                item.extend([row_cid, row_title])
                            clean_msgs.append(item)

                        msgs_json = json.dumps(clean_msgs, ensure_ascii=False, separators=(",", ":"))
                        c_hash = hashlib.sha256(f"{src}|{cid}|{title}|{msgs_json}".encode("utf-8")).hexdigest()
                        prev = conn.execute(
                            "SELECT content_hash, deleted FROM hub_bundles WHERE host_id = ? AND source_key = ?",
                            (hid, sk),
                        ).fetchone()
                        if prev and prev[0] == c_hash and int(prev[1]) == 0:
                            unchanged_count += 1
                        else:
                            seq = self._next_seq(conn)
                            conn.execute(
                                """
                                INSERT INTO hub_bundles(
                                    host_id, source_key, source, conv_id, title,
                                    messages_json, content_hash, deleted, hub_seq, updated_at
                                )
                                VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                                ON CONFLICT(host_id, source_key) DO UPDATE SET
                                    source=excluded.source,
                                    conv_id=excluded.conv_id,
                                    title=excluded.title,
                                    messages_json=excluded.messages_json,
                                    content_hash=excluded.content_hash,
                                    deleted=0,
                                    hub_seq=excluded.hub_seq,
                                    updated_at=excluded.updated_at
                                """,
                                (hid, sk, src, cid, title, msgs_json, c_hash, seq, now_str),
                            )
                            updated_count += 1

                        if b.get("total_parts") is not None:
                            tot_parts = max(1, _safe_int(b.get("total_parts"), 1))
                            explicit_base = str(b.get("base_source_key") or "").strip()
                            if explicit_base:
                                base_sk = explicit_base
                            elif tot_parts == 1:
                                # When total_parts == 1, sk IS base_sk (even if sk naturally contains '#part1')
                                base_sk = sk
                            else:
                                m_part = re.match(r"^(.*)#part(\d+)$", sk)
                                base_sk = m_part.group(1) if m_part else sk
                            glob_base = f"{self._escape_glob(base_sk)}#part*"
                            tail_rows = conn.execute(
                                """
                                SELECT source_key, deleted FROM hub_bundles
                                WHERE host_id = ? AND source_key GLOB ?
                                """,
                                (hid, glob_base),
                            ).fetchall()
                            prefix_len = len(base_sk) + len("#part")
                            for t_sk, t_del in tail_rows:
                                suffix = str(t_sk)[prefix_len:]
                                if suffix.isdigit() and int(suffix) >= tot_parts and int(t_del) == 0:
                                    seq_t = self._next_seq(conn)
                                    conn.execute(
                                        """
                                        UPDATE hub_bundles
                                        SET messages_json = '[]', content_hash = '', deleted = 1, hub_seq = ?, updated_at = ?
                                        WHERE host_id = ? AND source_key = ?
                                        """,
                                        (seq_t, now_str, hid, t_sk),
                                    )
                                    deleted_count += 1

                    max_seq_row = conn.execute("SELECT seq FROM hub_seq_counter WHERE id = 1").fetchone()
                    max_seq = int(max_seq_row[0]) if max_seq_row else 0
                    if max_seq == 0 and (bundles or deleted_keys):
                        max_seq = self._next_seq(conn)
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
            finally:
                conn.close()

        return {
            "ok": True,
            "host_id": hid,
            "hub_epoch": epoch,
            "updated": updated_count,
            "unchanged": unchanged_count,
            "deleted": deleted_count,
            "max_seq": max_seq,
        }

    def pull_bundles(self, *, since_seq: int = 0, exclude_host: str = "", limit: int = 80) -> dict[str, Any]:
        safe_since = max(0, int(since_seq or 0))
        safe_limit = max(1, min(200, int(limit or 80)))
        excl = (exclude_host or "").strip().lower()

        if not self.db_path.is_file():
            self._init_db()

        # WAL concurrent readers use a single BEGIN read snapshot so epoch, max_seq, and rows are consistent
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            ep_row = conn.execute("SELECT value FROM hub_meta WHERE key = 'hub_epoch'").fetchone()
            epoch = str(ep_row[0]) if ep_row and ep_row[0] else self.hub_epoch
            max_seq_row = conn.execute("SELECT seq FROM hub_seq_counter WHERE id = 1").fetchone()
            max_seq = int(max_seq_row[0]) if max_seq_row else 0

            if excl:
                rows = conn.execute(
                    """
                    SELECT host_id, source_key, source, conv_id, title, messages_json, deleted, hub_seq, updated_at
                    FROM hub_bundles
                    WHERE hub_seq > ? AND host_id != ?
                    ORDER BY hub_seq ASC
                    LIMIT ?
                    """,
                    (safe_since, excl, safe_limit + 1),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT host_id, source_key, source, conv_id, title, messages_json, deleted, hub_seq, updated_at
                    FROM hub_bundles
                    WHERE hub_seq > ?
                    ORDER BY hub_seq ASC
                    LIMIT ?
                    """,
                    (safe_since, safe_limit + 1),
                ).fetchall()
            conn.rollback()
        finally:
            conn.close()

        has_more = len(rows) > safe_limit
        slice_rows = rows[:safe_limit]
        out_bundles: list[dict[str, Any]] = []
        for r in slice_rows:
            try:
                msgs = json.loads(r[5]) if not r[6] else []
            except Exception:
                msgs = []
            out_bundles.append(
                {
                    "host_id": r[0],
                    "source_key": r[1],
                    "source": r[2],
                    "conv_id": r[3],
                    "title": r[4],
                    "messages": msgs,
                    "deleted": bool(r[6]),
                    "hub_seq": int(r[7]),
                    "updated_at": r[8],
                }
            )
        return {
            "ok": True,
            "hub_epoch": epoch,
            "bundles": out_bundles,
            "has_more": has_more,
            "max_seq": max_seq,
        }
