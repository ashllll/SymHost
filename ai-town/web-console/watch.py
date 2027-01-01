"""Read-only status projection. Never publish raw heartbeats or portal documents."""
import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

import edge_hub


_PROXY_KEYS = {key.lower() for key in edge_hub._PROXY_FORWARD_HEADERS}


def trusted_source(headers, ip, scope):
    hosts = {h.strip().lower() for h in os.getenv(scope + "_HOSTS", "").split(",") if h.strip()}
    return (
        "," not in headers.get("Host", "")
        and edge_hub.extract_host_name(headers.get("Host", "")) in hosts
        and edge_hub._is_trusted_lan_subnet_ip(ip, scope + "_SUBNETS")
        and not any(k.lower().startswith("x-forwarded-") or k.lower() in _PROXY_KEYS for k in headers)
    )


def allowed(headers, ip, scope="AITOWN_WATCH"):
    return trusted_source(headers, ip, scope) and edge_hub.is_same_origin_browser_write(headers)


class Viewers:
    """Revocable browser sessions for explicitly listed dashboard reads only."""
    READS = frozenset("/api/" + path for path in (
        "live", "world", "town", "fleet", "session-preview", "tickets", "usage",
        "capabilities", "projects", "schedule", "hub/state", "watch",
    ))

    def __init__(self, digest, path):
        self.digest = digest if re.fullmatch("[a-f0-9]{64}", digest) else ""
        self.path = path
        self.lock = threading.Lock()
        self.sessions = set()
        if not self.digest:
            return
        try:
            self.sessions = {line for line in path.read_text().splitlines() if re.fullmatch("[a-f0-9]{64}", line)}
        except FileNotFoundError:
            pass
        except (OSError, UnicodeError):
            # Disable only viewer login when existing authorizations cannot be read.
            self.digest = ""

    def _id(self, token):
        # Bind the stored fingerprint to the configured key so rotation invalidates sessions.
        return hashlib.sha256((self.digest + token).encode()).hexdigest()

    def _save(self, sessions):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.path.parent, mode="w", delete=False) as f:
                tmp = Path(f.name)
                # Some NAS mounts override the mode requested at creation.
                if os.name == "posix":
                    os.fchmod(f.fileno(), 0o600)
                f.writelines(item + "\n" for item in sessions)
            tmp.replace(self.path)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
        self.sessions = sessions

    def login(self, key):
        if not self.digest or not isinstance(key, str) or not key or not key.isascii():
            return None
        if not hmac.compare_digest(hashlib.sha256(key.encode()).hexdigest(), self.digest):
            return None
        token = secrets.token_urlsafe(32)
        with self.lock:
            self._save(self.sessions | {self._id(token)})
        return token

    def permits(self, token, path):
        with self.lock:
            return bool(self.digest and token and path in self.READS and self._id(token) in self.sessions)

    def logout(self, token):
        with self.lock:
            fingerprint = self._id(token)
            if fingerprint in self.sessions:
                self._save(self.sessions - {fingerprint})


def nas_summary(sample):
    data = sample if isinstance(sample, dict) else {}
    cpu = data.get("cpu")
    # The system mount can represent the same filesystem as a data volume.
    volumes = [v for v in data.get("vols") or [] if isinstance(v, dict)
               and v.get("mount") not in (None, "", "/")
               and type(v.get("used")) is int and type(v.get("total")) is int
               and 0 <= v["used"] <= v["total"] and v["total"] > 0]
    return {
        "seen": number(data.get("time")), "uptime": number(data.get("uptime")),
        "cpu": cpu if type(cpu) in (int, float) and 0 <= cpu <= 100 else None,
        "mem_total": number(data.get("mem_total")), "mem_used": number(data.get("mem_used")),
        "volumes": len(volumes),
        **{k: sum(v[k] for v in volumes) if volumes else None for k in ("used", "total")},
    }


def number(value):
    return value if type(value) is int and 0 <= value < 10**12 else None


def renewal(value):
    if not isinstance(value, dict):
        return None
    checked, interval, lead = (number(value.get(k)) for k in ("checked", "interval", "lead"))
    history = value.get("history")
    if not (checked and interval and lead and isinstance(history, dict)):
        return {"fault": True, "devices": {}}
    devices = {}
    for label in ("iPhone", "iPad"):
        row = history.get(label)
        if not isinstance(row, dict) or row.get("result") not in ("ok", "sign", "install"):
            continue
        expires = number(row.get("expires"))
        remaining = expires - lead - checked if expires and row["result"] == "ok" else 0
        # The first scheduled check at or after the renewal window, or the next retry.
        due = checked + max(1, (remaining + interval - 1) // interval) * interval
        devices[label] = dict(at=number(row.get("at")), expires=expires, result=row["result"], next=due)
    return dict(checked=checked, interval=interval, fault=value.get("fault") is True or not devices,
                devices=devices)


def machine(entry):
    info = entry["snapshot"].get("watch")
    info = info if isinstance(info, dict) else {}
    agents = info.get("agents")
    revision = info.get("revision")
    return {
        "kind": "mac" if entry["kind"] == "mac" else "pc",
        "seen": int(entry["last_seen"]),
        "renewal": renewal(info.get("renewal")) if entry["kind"] == "mac" else None,
        "agents": [k for k in ("codex", "dsh", "claude") if k in agents] if isinstance(agents, list) else None,
        "revision": revision if re.fullmatch("[a-f0-9]{7,12}", str(revision)) else None,
        **{k: info[k] if type(info.get(k)) is bool else None for k in ("sync", "go", "subscription")},
        **{k: number(info.get(k)) for k in ("sample", "synced", "bots", "automation", "enabled", "failed", "runs", "active")},
    }


def summary(board):
    """Device and service counts only. Keep stale probes distinct from outages."""
    now = board["now"]
    seen = sum(now - node["seen"] <= board["ttl"] for node in board["machines"])
    seen += sum(bool(node["seen"]) and now - node["seen"] <= 60 for node in board["nas"])
    services = board["services"]
    return {
        "checked": board["checked"], "stale": board["stale"],
        "devices": len(board["machines"]) + len(board["nas"]), "online": seen,
        "services": len(services), "healthy": sum(s["ok"] is True for s in services),
        "failed": sum(s["ok"] is False for s in services),
    }


def link(svc, nodes):
    host = nodes.get(svc.get("node"), {}).get("lan", "")
    scheme, port = svc.get("scheme"), number(svc.get("port"))
    path = svc.get("path") or "/"
    if (scheme not in ("http", "https") or not re.fullmatch(r"[a-zA-Z0-9.-]+\.lan", host)
            or not re.fullmatch(r"/[a-zA-Z0-9/_-]*", path) or svc.get("vlan1_only") or svc.get("vlan20_only")):
        return ""
    return f"{scheme}://{host}" + (f":{port}" if port and port <= 65535 else "") + path


class Board:
    def __init__(self, path: Path):
        self.path = path
        self.rows = []
        self.checked = 0
        self.error = True
        self.events, self.previous = [], {}
        try:
            saved = json.loads(path.read_bytes())
            if isinstance(saved, dict) and isinstance(saved.get("previous"), dict) and isinstance(saved.get("events"), list):
                self.previous = saved["previous"]
                self.events = [e for e in saved["events"] if isinstance(e, dict) and number(e.get("at"))]
        except (OSError, ValueError, KeyError, TypeError):
            pass

        try:
            self.expire()
        except OSError:
            pass

    def expire(self):
        cutoff = time.time() - 7 * 86400
        recent = [e for e in self.events if e["at"] > cutoff][:200]
        if self.events != recent:
            self.save(recent, self.previous)

    def save(self, events, previous):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(dict(events=events, previous=previous)), encoding="utf-8")
        tmp.replace(self.path)
        self.events, self.previous = events, previous

    def update(self, data):
        checked = int(data["checked_at"])
        now = int(time.time())
        if data.get("stale") or data.get("ok") is not True or not -30 <= now - checked <= 90:
            raise ValueError("stale portal")
        cfg = data["config"]
        rows, current = [], {}
        events = [e for e in self.events if e["at"] > now - 7 * 86400]
        for svc in cfg["services"]:
            key = svc["id"]
            status = data["status"].get(key, {})
            ok = status.get("ok")
            ok = ok if type(ok) is bool else None
            name = svc["name"][:64]
            rows.append(dict(name=name, ok=ok, ms=number(status.get("ms")), url=link(svc, cfg["nodes"])))
            if ok is not None:
                current[key] = ok
                if self.previous.get(key, True) != ok:
                    events.insert(0, dict(at=checked, name=name, ok=ok))
            elif key in self.previous:
                current[key] = self.previous[key]
        events = events[:200]
        if current != self.previous or events != self.events:
            self.save(events, current)
        self.rows, self.checked, self.error = rows, checked, False

    def public(self):
        return dict(services=self.rows, checked=self.checked,
                    events=[e for e in self.events if e["at"] > time.time() - 7 * 86400],
                    stale=self.error or time.time() - self.checked > 90)

    def run(self, url):
        while True:
            try:
                self.expire()
                with urllib.request.urlopen(url, timeout=5) as res:
                    self.update(json.loads(res.read(512 * 1024)))
            except Exception as exc:
                self.error = True
                print("watch refresh:", type(exc).__name__, flush=True)
            time.sleep(20)


CI_FAILURES = {"failed", "missing", "blocked", "stale", "unknown", "denied", "deploy_error"}
CI_STATES = CI_FAILURES | {"ok", "manual", "auto", "local", "private", "waiting", "metadata",
                           "running", "pending", "idle", "published"}
CI_STAGES = ("discovery", "auth", "build", "release")
CI_SERVICES = ("discovery", "sync", "release", "deploy", "private")


def delivery(path, now, detail=False):
    """Read only the sanitized NAS snapshot. Never pass through build payloads."""
    def label(value):
        if not isinstance(value, str) or not re.fullmatch(r"[\w.+-]{1,128}", value):
            raise ValueError("invalid label")
        return value

    def status(value):
        if value not in CI_STATES:
            raise ValueError("invalid status")
        return value

    try:
        if path.stat().st_size > 2_000_000:
            raise ValueError("oversized snapshot")
        raw = json.loads(path.read_text(encoding="utf-8"))
        checked = int(raw["checked"])
        health = {k: status(raw["health"][k]) for k in CI_SERVICES if k in raw["health"]}
        rows = []
        for row in raw["rows"]:
            states = {k: status(row[k]) for k in CI_STAGES}
            if "package" in row:
                states["package"] = status(row["package"])
            rows.append(dict(states, packageNumber=int(row.get("packageNumber", 0)), name=label(row["name"]), tag=label(row["tag"]) if row.get("tag") else "",
                             number=int(row.get("number", 0)), failed=bool(CI_FAILURES.intersection(states.values()))))
        data = dict(checked=checked, stale=not -30 <= now - checked <= 240, health=health,
                    total=len(rows), failed=sum(r["failed"] for r in rows),
                    private=sum(r["auth"] == "private" for r in rows),
                    authorized=sum(r["auth"] == "ok" for r in rows),
                    running=sum("running" in (r["build"], r.get("package")) for r in rows),
                    published=sum(r["release"] == "published" for r in rows))
        if detail:
            data["rows"] = rows
            data["events"] = [dict(name=label(e["name"]), stage=e["stage"], at=int(e["at"]),
                                   failed=e["failed"] is True) for e in raw["events"][:12]
                              if e["stage"] in CI_STAGES + CI_SERVICES]
        return data
    except FileNotFoundError:
        return None
    except (ValueError, TypeError, KeyError, OverflowError, OSError, RecursionError):
        return {"stale": True}
