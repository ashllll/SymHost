"""End-to-end & invariant regression suite for PC <-> fnOS NAS <-> Mac three-way LAN sync."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import random
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
import urllib.parse

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_CONSOLE_DIR = REPO_ROOT / "ai-town" / "web-console"
FLEET_DIR = REPO_ROOT / "ai-town" / "fleet"
RECALL_DIR = REPO_ROOT / "palimpsest" / "chat-recall"
LEDGER_DIR = REPO_ROOT / "ai-token-ledger"

for p in (WEB_CONSOLE_DIR, FLEET_DIR, RECALL_DIR, LEDGER_DIR):
    s = str(p)
    if s not in sys.path:
        sys.path.insert(0, s)

import edge_hub  # noqa: E402
import edge_sync  # noqa: E402
import fleet_agent  # noqa: E402
import fleet_server  # noqa: E402
import recall  # noqa: E402
from ledger.reconcile import collect_and_reconcile  # noqa: E402
from ledger.web_server import LedgerWebApp, create_http_server  # noqa: E402


class _MiniHubServer:
    """In-process HTTP harness exposing exact edge_hub endpoints for deterministic multi-host testing."""

    def __init__(self, tmp_dir: Path, token: str = "") -> None:
        self.tmp_dir = tmp_dir
        self.token = token
        self.heartbeats = edge_hub.EdgeHeartbeatStore(tmp_dir / "heartbeats.json", ttl_sec=2.0)
        self.mirrors = edge_hub.EdgeMirrorStore(tmp_dir / "mirrors")
        self.recall_hub = edge_hub.RecallHubStore(tmp_dir / "recall_hub.db")

        outer = self

        class _H(BaseHTTPRequestHandler):
            def log_message(self, *a: object) -> None:
                pass

            def _send(self, code: int, obj: dict) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _auth(self) -> bool:
                cip = str(self.client_address[0]) if self.client_address else "127.0.0.1"
                if not edge_hub.is_authorized_edge_request(self.headers, cip, outer.token):
                    self._send(403, {"ok": False, "error": "forbidden"})
                    return False
                return True

            def do_GET(self) -> None:
                if not self._auth():
                    return
                u = urllib.parse.urlsplit(self.path)
                qs = urllib.parse.parse_qs(u.query)
                try:
                    if u.path == "/api/edge/mirror-manifest":
                        hid = (qs.get("host") or [""])[0]
                        self._send(200, outer.mirrors.get_manifest(hid))
                    elif u.path == "/api/hub/recall/pull":
                        seq = int((qs.get("since_seq") or ["0"])[0])
                        excl = (qs.get("exclude_host") or [""])[0]
                        lim = int((qs.get("limit") or ["80"])[0])
                        self._send(200, outer.recall_hub.pull_bundles(since_seq=seq, exclude_host=excl, limit=lim))
                    else:
                        self._send(404, {"error": "not_found"})
                except ValueError as exc:
                    self._send(400, {"ok": False, "error": str(exc)})

            def do_POST(self) -> None:
                if not self._auth():
                    return
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads((self.rfile.read(n) if n else b"{}").decode("utf-8"))
                u = urllib.parse.urlsplit(self.path)
                try:
                    if u.path == "/api/edge/heartbeat":
                        cip = str(self.client_address[0]) if self.client_address else "127.0.0.1"
                        self._send(200, outer.heartbeats.record(body, cip))
                    elif u.path == "/api/edge/mirror-sync":
                        self._send(200, outer.mirrors.write_chunk(body))
                    elif u.path == "/api/edge/mirror-prune":
                        self._send(200, outer.mirrors.prune_files(body))
                    elif u.path == "/api/hub/recall/push":
                        self._send(200, outer.recall_hub.push_bundles(body))
                    else:
                        self._send(404, {"error": "not_found"})
                except ValueError as exc:
                    self._send(400, {"ok": False, "error": str(exc)})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


_LAN_HUB_IP = "192." + "168.0.10"
_LAN_CLIENT_IP = "192." + "168.0.20"
_LAN_10_IP = "10." + "0.0.5"
_LAN_172_IP = "172." + "20.0.1"
_LAN_DOCKER_GW = "172." + "18.0.1"


class TestEdgeHubSecurityAndChunkInvariants(unittest.TestCase):
    def test_lan_and_token_auth_boundaries(self) -> None:
        # 1. Zero-token default mode allows loopback direct peers with valid LAN Host,
        #    rejects non-loopback LAN IPs and ALL proxy forwarding headers without explicit opt-in.
        lan_h = {"Host": f"{_LAN_HUB_IP}:8880"}
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AITOWN_ALLOW_INSECURE_LAN", None)
            os.environ.pop("AITOWN_TRUST_LAN_SUBNETS", None)
            self.assertFalse(edge_hub.is_authorized_edge_request({}, _LAN_CLIENT_IP, ""))
            self.assertTrue(edge_hub.is_authorized_edge_request(lan_h, "127.0.0.1", ""))
            self.assertTrue(edge_hub.is_authorized_edge_request(lan_h, "::1", ""))
            self.assertFalse(edge_hub.is_authorized_edge_request(lan_h, _LAN_CLIENT_IP, ""))
            self.assertFalse(edge_hub.is_authorized_edge_request(lan_h, _LAN_10_IP, ""))
            self.assertFalse(edge_hub.is_authorized_edge_request(lan_h, _LAN_172_IP, ""))
            self.assertFalse(edge_hub.is_authorized_edge_request(lan_h, "8.8.8.8", ""))
            for ph, pv in (
                ("X-Forwarded-For", "127.0.0.1"),
                ("X-Real-IP", "127.0.0.1"),
                ("Forwarded", "for=127.0.0.1"),
                ("CF-Connecting-IP", "127.0.0.1"),
                ("Via", "1.1 proxy"),
                ("CF-Ray", "abc"),
            ):
                self.assertFalse(
                    edge_hub.is_authorized_edge_request({**lan_h, ph: pv}, "127.0.0.1", ""),
                    msg=f"Expected rejection for proxy header {ph}",
                )

        # 2. Explicit AITOWN_TRUST_LAN_SUBNETS opt-in allows direct peer in listed subnet only
        with patch.dict(os.environ, {"AITOWN_TRUST_LAN_SUBNETS": "192.0.2.0/24,10.0.0.0/8"}, clear=False):
            os.environ.pop("AITOWN_ALLOW_INSECURE_LAN", None)
            self.assertTrue(edge_hub.is_authorized_edge_request(lan_h, _LAN_10_IP, ""))
            self.assertFalse(edge_hub.is_authorized_edge_request(lan_h, _LAN_172_IP, ""))
            self.assertFalse(
                edge_hub.is_authorized_edge_request({**lan_h, "X-Forwarded-For": _LAN_10_IP}, _LAN_10_IP, "")
            )

        # 3. Explicit AITOWN_ALLOW_INSECURE_LAN=1 restores legacy LAN + private XFF mode (still blocks CF headers)
        with patch.dict(os.environ, {"AITOWN_ALLOW_INSECURE_LAN": "1"}, clear=False):
            self.assertTrue(edge_hub.is_authorized_edge_request(lan_h, _LAN_CLIENT_IP, ""))
            self.assertTrue(edge_hub.is_authorized_edge_request(lan_h, _LAN_10_IP, ""))
            self.assertTrue(edge_hub.is_authorized_edge_request(lan_h, _LAN_172_IP, ""))
            self.assertFalse(edge_hub.is_authorized_edge_request(lan_h, "8.8.8.8", ""))
            self.assertFalse(edge_hub.is_authorized_edge_request({**lan_h, "CF-Ray": "abc"}, "127.0.0.1", ""))
            self.assertFalse(
                edge_hub.is_authorized_edge_request({**lan_h, "X-Forwarded-For": "203.0.113.9"}, "127.0.0.1", "")
            )
            self.assertTrue(
                edge_hub.is_authorized_edge_request({**lan_h, "X-Forwarded-For": _LAN_CLIENT_IP}, _LAN_DOCKER_GW, "")
            )

        # 4. Token mode enforces constant-time bearer verification regardless of loopback/LAN IP
        self.assertFalse(edge_hub.is_authorized_edge_request({}, "127.0.0.1", "secret-123"))
        self.assertFalse(edge_hub.is_authorized_edge_request({}, _LAN_CLIENT_IP, "secret-123"))
        self.assertFalse(
            edge_hub.is_authorized_edge_request({"Authorization": "Bearer wrong"}, "127.0.0.1", "secret-123")
        )
        self.assertTrue(
            edge_hub.is_authorized_edge_request({"Authorization": "Bearer secret-123"}, _LAN_CLIENT_IP, "secret-123")
        )

    def test_malformed_vols_sanitized_before_persist_and_in_to_disks_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_fp = Path(tmp) / "heartbeats.json"
            store = edge_hub.EdgeHeartbeatStore(state_fp)
            store.record(
                {
                    "host_id": "win-bad",
                    "snapshot": {
                        "vols": [
                            {"mount": "C:/", "total": "abc", "used": "xyz", "avail": None, "pct": "nan"},
                            {"mount": "D:/", "total": 100 * 1024 ** 3, "used": 40 * 1024 ** 3, "avail": 60 * 1024 ** 3},
                            "not-a-dict",
                        ]
                    },
                },
                "127.0.0.1",
            )
            persisted = json.loads(state_fp.read_text(encoding="utf-8"))
            saved_vols = persisted["win-bad"]["snapshot"]["vols"]
            self.assertEqual(len(saved_vols), 1)
            self.assertEqual(saved_vols[0]["mount"], "D:/")

            disks = store.to_disks_entry("win-bad")
            assert disks is not None
            self.assertEqual(len(disks), 1)
            self.assertEqual(disks[0]["pct"], 40)

            # Even if pre-existing poisoned state is already loaded in memory, to_disks_entry never crashes
            store._nodes["win-poison"] = {
                "host_id": "win-poison",
                "snapshot": {"vols": [{"mount": "E:/", "total": "abc", "used": "bad", "pct": "oops"}]},
                "last_seen": time.time(),
            }
            self.assertIsNone(store.to_disks_entry("win-poison"))

    def test_fleet_agent_auth_and_loop_guard(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            for k in ("FLEET_AGENT_TOKEN", "AITOWN_EDGE_TOKEN", "SYMHOST_EDGE_TOKEN", "AITOWN_ALLOW_INSECURE_LAN", "AITOWN_TRUST_LAN_SUBNETS"):
                os.environ.pop(k, None)
            # Zero-token default fails closed on non-loopback LAN peers, allows direct loopback, rejects proxy headers & public IPs
            self.assertTrue(fleet_agent._is_authorized_agent_request({}, "127.0.0.1"))
            self.assertFalse(fleet_agent._is_authorized_agent_request({}, _LAN_CLIENT_IP))
            self.assertFalse(fleet_agent._is_authorized_agent_request({}, _LAN_10_IP))
            self.assertFalse(fleet_agent._is_authorized_agent_request({}, "8.8.8.8"))
            self.assertFalse(fleet_agent._is_authorized_agent_request({"X-Forwarded-For": "127.0.0.1"}, "127.0.0.1"))
            self.assertFalse(fleet_agent._is_authorized_agent_request({"X-Forwarded-For": _LAN_CLIENT_IP}, _LAN_CLIENT_IP))
            self.assertFalse(fleet_agent._is_authorized_agent_request({"Forwarded": "for=127.0.0.1"}, "127.0.0.1"))
            self.assertFalse(fleet_agent._is_authorized_agent_request({"Via": "1.1 proxy"}, "127.0.0.1"))
            self.assertEqual(fleet_server._agent_auth_headers(), {})
        with patch.dict(os.environ, {"AITOWN_ALLOW_INSECURE_LAN": "1"}, clear=False):
            for k in ("FLEET_AGENT_TOKEN", "AITOWN_EDGE_TOKEN", "SYMHOST_EDGE_TOKEN", "AITOWN_TRUST_LAN_SUBNETS"):
                os.environ.pop(k, None)
            # Explicit opt-in permits direct unproxied RFC1918 LAN peers while still rejecting proxy headers & public IPs
            self.assertTrue(fleet_agent._is_authorized_agent_request({}, "127.0.0.1"))
            self.assertTrue(fleet_agent._is_authorized_agent_request({}, _LAN_CLIENT_IP))
            self.assertTrue(fleet_agent._is_authorized_agent_request({}, _LAN_10_IP))
            self.assertFalse(fleet_agent._is_authorized_agent_request({}, "8.8.8.8"))
            self.assertFalse(fleet_agent._is_authorized_agent_request({"X-Forwarded-For": _LAN_CLIENT_IP}, _LAN_CLIENT_IP))
            self.assertFalse(fleet_agent._is_authorized_agent_request({"Via": "1.1 proxy"}, "127.0.0.1"))
        with patch.dict(os.environ, {"FLEET_AGENT_TOKEN": "tok-abc"}, clear=False):
            self.assertFalse(fleet_agent._is_authorized_agent_request({}, "127.0.0.1"))
            self.assertFalse(fleet_agent._is_authorized_agent_request({}, _LAN_CLIENT_IP))
            self.assertTrue(fleet_agent._is_authorized_agent_request({"Authorization": "Bearer tok-abc"}, _LAN_CLIENT_IP))
            self.assertEqual(fleet_server._agent_auth_headers(), {"Authorization": "Bearer tok-abc"})
            seen_auth: list[str] = []

            class _FakeResp:
                def __enter__(self) -> "_FakeResp":
                    return self

                def __exit__(self, *_a: object) -> None:
                    return None

                def read(self) -> bytes:
                    return b'{"ok": true}'

            def _fake_open(req: object, timeout: float = 0) -> _FakeResp:
                seen_auth.append(req.get_header("Authorization"))  # type: ignore[attr-defined]
                return _FakeResp()

            with patch.object(fleet_server._opener, "open", side_effect=_fake_open):
                self.assertEqual(fleet_server.fetch("http://192.0.2.20:18801/api/agent"), {"ok": True})
            self.assertEqual(seen_auth, ["Bearer tok-abc"])
        src = (FLEET_DIR / "fleet_agent.py").read_text(encoding="utf-8")
        self.assertIn("timeout = 15", src)
        self.assertIn("except Exception:", src)

    def test_ledger_web_server_browser_get_and_proxy_auth(self) -> None:
        import urllib.error
        import urllib.request

        app = LedgerWebApp(report_builder=lambda _p, **_kw: {"ok": True})
        srv = create_http_server("127.0.0.1", 0, app)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with patch.dict(os.environ, {"SYMHOST_EDGE_TOKEN": "edge-secret-99"}, clear=False):
                os.environ.pop("LEDGER_ALLOW_WAN", None)
                os.environ.pop("LEDGER_ALLOW_INSECURE_LAN", None)
                # 1. Direct loopback/LAN browser GET / without Authorization succeeds
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as r:
                    self.assertEqual(r.status, 200)
                    self.assertIn(b"AI Token Ledger", r.read())
                # 2. Proxied GET without Bearer token is rejected (403)
                req_no_tok = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/health",
                    headers={"X-Forwarded-For": "127.0.0.1"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req_no_tok, timeout=5)
                self.assertEqual(ctx.exception.code, 403)
                # 3. Proxied GET with valid Bearer token succeeds (200)
                req_tok = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/health",
                    headers={"X-Forwarded-For": "127.0.0.1", "Authorization": "Bearer edge-secret-99"},
                )
                with urllib.request.urlopen(req_tok, timeout=5) as r:
                    self.assertEqual(r.status, 200)
                    self.assertTrue(json.loads(r.read())["ok"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_mirror_path_traversal_and_secret_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = edge_hub.EdgeMirrorStore(Path(tmp) / "mirrors")
            malicious_paths = [
                "../escape.jsonl",
                "antigravity/../../escape.jsonl",
                "/etc/passwd.jsonl",
                "antigravity\\win\\transcript.jsonl",
                "unknown_root/session.jsonl",
                "antigravity/conv1/notes.txt",
                "claude/proj/auth_token.jsonl",
                "claude/secrets/session.jsonl",
                "codex/credentials/child.jsonl",
            ]
            for bad in malicious_paths:
                with self.assertRaises(ValueError, msg=f"Expected rejection for {bad}"):
                    store.write_chunk(
                        {
                            "host_id": "pc",
                            "rel_path": bad,
                            "mode": "replace",
                            "offset": 0,
                            "is_final": True,
                            "data_b64": base64.b64encode(b"{}\n").decode("ascii"),
                        }
                    )
            # Legitimate Claude subagent transcripts & projects containing 'token' in project name MUST be allowed
            ok_sub = store.write_chunk(
                {
                    "host_id": "pc",
                    "rel_path": "claude/ai-token-ledger/sess1/subagents/agent-01.jsonl",
                    "mode": "replace",
                    "offset": 0,
                    "is_final": True,
                    "data_b64": base64.b64encode(b'{"ok":true}\n').decode("ascii"),
                }
            )
            self.assertTrue(ok_sub["ok"])
            for bad_host in ("", "../root", "pc/evil", "a" * 60):
                with self.assertRaises(ValueError):
                    store.get_manifest(bad_host)

    def test_randomized_multi_chunk_and_append_sha256_conservation(self) -> None:
        """Property test: across multi-chunk initial upload, incremental appends, and offset mismatch recovery,
        NAS mirror bytes must always match edge source SHA-256 identically with zero leftover .part files."""
        rng = random.Random(20261229)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            hub = _MiniHubServer(base / "nas")
            try:
                edge_root = base / "edge_pc"
                conv_dir = edge_root / "orca" / "agy-sessions" / "6c6b0df4" / "brain" / "conv-big" / ".system_generated" / "logs"
                conv_dir.mkdir(parents=True)
                tf = conv_dir / "transcript.jsonl"

                # Step A: Initial payload > 1.6 MB so it splits across 3 chunks (768KB each)
                lines = [
                    json.dumps(
                        {
                            "step_index": i,
                            "source": "USER_EXPLICIT" if i % 2 == 0 else "MODEL",
                            "type": "USER_INPUT" if i % 2 == 0 else "PLANNER_RESPONSE",
                            "created_at": "2026-12-29T02:00:00Z",
                            "model": "gemini-4-carbon-high",
                            "input_tokens": 100 + (i % 7),
                            "output_tokens": 50,
                            "content": f"第 {i} 轮压力测试载荷 " + ("甲乙丙丁ABCD" * rng.randint(40, 90)),
                        },
                        ensure_ascii=False,
                    )
                    for i in range(1, 1800)
                ]
                raw_v1 = ("\n".join(lines) + "\n").encode("utf-8")
                self.assertGreater(len(raw_v1), 1_550_000)
                tf.write_bytes(raw_v1)

                t_map = edge_sync.discover_local_transcript_files(
                    ag_dirs=[edge_root / "orca" / "agy-sessions" / "6c6b0df4" / "brain"],
                    claude_dir=base / "empty_cc",
                    codex_dir=base / "empty_cx",
                )
                res1 = edge_sync.sync_transcripts_to_hub(hub.base_url, "pc", transcript_map=t_map)
                self.assertEqual(res1["files_uploaded"], 1)
                self.assertEqual(res1["bytes_uploaded"], len(raw_v1))

                nas_file = base / "nas" / "mirrors" / "pc" / "antigravity" / "conv-big" / ".system_generated" / "logs" / "transcript.jsonl"
                self.assertEqual(hashlib.sha256(nas_file.read_bytes()).hexdigest(), hashlib.sha256(raw_v1).hexdigest())
                self.assertEqual(list((base / "nas" / "mirrors").rglob("*.part")), [])

                # Step B: Second sync with no changes uploads 0 bytes
                res_noop = edge_sync.sync_transcripts_to_hub(hub.base_url, "pc", transcript_map=t_map)
                self.assertEqual(res_noop["files_uploaded"], 0)
                self.assertEqual(res_noop["bytes_uploaded"], 0)
                self.assertEqual(res_noop["unchanged"], 1)

                # Step C: Append 50 new lines even if a stale .part file of matching length exists -> must NOT be hijacked by stale .part
                stale_part = nas_file.with_name(nas_file.name + ".part")
                stale_part.write_bytes(b"X" * len(raw_v1))

                extra = ("\n".join(lines[:50]) + "\n").encode("utf-8")
                raw_v2 = raw_v1 + extra
                tf.write_bytes(raw_v2)
                os.utime(tf, (tf.stat().st_mtime + 5, tf.stat().st_mtime + 5))

                res_append = edge_sync.sync_transcripts_to_hub(hub.base_url, "pc", transcript_map=t_map)
                self.assertEqual(res_append["files_uploaded"], 1)
                self.assertEqual(res_append["bytes_uploaded"], len(extra))
                self.assertEqual(hashlib.sha256(nas_file.read_bytes()).hexdigest(), hashlib.sha256(raw_v2).hexdigest())
                self.assertFalse(stale_part.exists())

                # Step D: Corrupt/truncate remote file size so offset mismatches -> auto-recovers via full replace
                nas_file.write_bytes(b"corrupted_short_prefix\n")
                os.utime(tf, (tf.stat().st_mtime + 10, tf.stat().st_mtime + 10))
                res_recover = edge_sync.sync_transcripts_to_hub(hub.base_url, "pc", transcript_map=t_map)
                self.assertEqual(res_recover["files_uploaded"], 1)
                self.assertEqual(hashlib.sha256(nas_file.read_bytes()).hexdigest(), hashlib.sha256(raw_v2).hexdigest())
            finally:
                hub.close()


class TestThreeWayPcNasMacEndToEnd(unittest.TestCase):
    def test_bidirectional_recall_ledger_reconciliation_and_heartbeats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            hub = _MiniHubServer(base / "nas_data", token="lan-token-888")
            try:
                # --- Prepare isolated Windows PC sandbox (Orca agy-sessions + Codex) ---
                pc_root = base / "pc_home"
                pc_orca_brain = pc_root / "AppData" / "Roaming" / "orca" / "agy-sessions" / "sess01" / "brain"
                pc_conv = pc_orca_brain / "pc-conv-001" / ".system_generated" / "logs"
                pc_conv.mkdir(parents=True)
                (pc_conv / "transcript.jsonl").write_text(
                    "\n".join(
                        [
                            json.dumps(
                                {
                                    "step_index": 1,
                                    "source": "USER_EXPLICIT",
                                    "type": "USER_INPUT",
                                    "created_at": "2026-12-28T10:00:00Z",
                                    "content": "<USER_REQUEST>帮我在 Windows PC 上设计宽压 PWM 风扇转速闭环方案</USER_REQUEST>",
                                },
                                ensure_ascii=False,
                            ),
                            json.dumps(
                                {
                                    "step_index": 2,
                                    "source": "MODEL",
                                    "type": "PLANNER_RESPONSE",
                                    "created_at": "2026-12-28T10:00:05Z",
                                    "model": "gemini-4-carbon-high",
                                    "input_tokens": 12000,
                                    "cache_read_tokens": 8000,
                                    "output_tokens": 1500,
                                    "content": "建议在 Windows PC 端采用 25kHz 硬件定时器配合霍尔 FG 脉冲测频。",
                                },
                                ensure_ascii=False,
                            ),
                        ]
                    )
                    + "\n",
                    encoding="utf-8",
                )
                pc_db = str(pc_root / "pc_recall.db")

                # Add an archived Codex state_5.sqlite on PC (PLUS a rollout JSONL referenced by Windows rollout_path with non-UUID stem to prove zero cross-host double-count!)
                pc_codex_home = pc_root / ".codex"
                (pc_codex_home / "sessions").mkdir(parents=True)
                (pc_codex_home / "sessions" / "rollout-custom.jsonl").write_text(
                    json.dumps(
                        {
                            "type": "event_msg",
                            "timestamp": "2026-12-28T11:00:00Z",
                            "payload": {
                                "type": "token_count",
                                "model": "gpt-5-codex",
                                "info": {"total_token_usage": {"input_tokens": 5000, "cached_input_tokens": 3000, "output_tokens": 500}},
                            },
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
                cx_conn = sqlite3.connect(str(pc_codex_home / "state_5.sqlite"))
                try:
                    cx_conn.execute(
                        """
                        CREATE TABLE threads (
                            id TEXT PRIMARY KEY, rollout_path TEXT, created_at INTEGER, created_at_ms INTEGER,
                            model_provider TEXT, model TEXT, cwd TEXT, tokens_used INTEGER, extra_secret TEXT
                        )
                        """
                    )
                    cx_conn.execute(
                        "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        ("cx-arch-01", "", 1766966400, 1766966400000, "openai", "gpt-5-codex", "C:/proj", 10000, "never_synced"),
                    )
                    # Thread whose JSONL still exists under Windows path -> must deduplicate by basename on Linux/NAS!
                    cx_conn.execute(
                        "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            "uuid-different-from-stem",
                            r"C:\Users\alice\.codex\sessions\rollout-custom.jsonl",
                            1766966400,
                            1766966400000,
                            "openai",
                            "gpt-5-codex",
                            "C:/proj",
                            5500,
                            "never_synced",
                        ),
                    )
                    cx_conn.commit()
                finally:
                    cx_conn.close()

                # --- Prepare isolated Mac sandbox (Antigravity + Claude Code) ---
                mac_root = base / "mac_home"
                mac_cc_dir = mac_root / ".claude" / "projects" / "ios-liquid-glass"
                mac_cc_dir.mkdir(parents=True)
                mac_cc_file = mac_cc_dir / "mac-sess-999.jsonl"
                mac_cc_file.write_text(
                    "\n".join(
                        [
                            json.dumps(
                                {
                                    "type": "user",
                                    "timestamp": "2026-12-29T01:10:00Z",
                                    "cwd": "/Users/alice/Projects/AITown",
                                    "message": {"role": "user", "content": "在 Mac 上调优 SwiftUI 液态玻璃折射材质阻尼曲线"},
                                },
                                ensure_ascii=False,
                            ),
                            json.dumps(
                                {
                                    "type": "assistant",
                                    "timestamp": "2026-12-29T01:10:08Z",
                                    "message": {
                                        "id": "msg_mac_01",
                                        "role": "assistant",
                                        "model": "claude-opus-4-6",
                                        "content": [{"type": "text", "text": "Mac 端建议使用 spring(duration: 0.38, bounce: 0.12) 保持丝滑打断。"}],
                                        "usage": {
                                            "input_tokens": 4000,
                                            "output_tokens": 900,
                                            "cache_creation_input_tokens": 1000,
                                            "cache_read_input_tokens": 15000,
                                        },
                                    },
                                },
                                ensure_ascii=False,
                            ),
                        ]
                    )
                    + "\n",
                    encoding="utf-8",
                )
                mac_db = str(mac_root / "mac_recall.db")

                def _sync_simulated_node(
                    host_id: str,
                    host_name: str,
                    db_path: str,
                    ag_home: Path,
                    cc_home: Path,
                    cx_home: Path,
                    hw_payload: dict,
                ) -> dict:
                    # 1. Push simulated hardware heartbeat + raw transcripts
                    # Allow RFC 5737 TEST-NET fixture IP inside this test only (production rejects non-LAN IPs).
                    _orig_is_private = edge_hub.is_private_lan_ip
                    with patch.object(
                        edge_hub,
                        "is_private_lan_ip",
                        side_effect=lambda ip, allow_cgnat=None: ip == "192.0.2.11" or _orig_is_private(ip, allow_cgnat=allow_cgnat),
                    ):
                        edge_sync.hub_request(
                            hub.base_url, "/api/edge/heartbeat", method="POST", payload=hw_payload, token="lan-token-888"
                        )
                    ag_brain = ag_home / "brain" if (ag_home / "brain").is_dir() else ag_home
                    t_map = edge_sync.discover_local_transcript_files(
                        ag_dirs=[ag_brain], claude_dir=cc_home, codex_dir=cx_home
                    )
                    m_res = edge_sync.sync_transcripts_to_hub(
                        hub.base_url, host_id, token="lan-token-888", transcript_map=t_map
                    )
                    # 2. Run isolated recall sync with NAS Hub enabled
                    env_overrides = {
                        "CHAT_RECALL_ANTIGRAVITY_HOME": str(ag_home),
                        "CHAT_RECALL_CLAUDE_PROJECTS_DIR": str(cc_home),
                        "CHAT_RECALL_CODEX_SESSIONS_DIR": str(cx_home),
                        "CHAT_RECALL_AGENTS_MEMORY_DIR": str(base / "empty_agents_mem"),
                        "CHAT_RECALL_MEMORY_DIRS": str(base / "empty_mem"),
                        "CHAT_RECALL_METABOT_HOME": str(base / "empty_meta"),
                        "CHAT_RECALL_HUB_URL": hub.base_url,
                        "CHAT_RECALL_HUB_TOKEN": "lan-token-888",
                        "CHAT_RECALL_HOST_ID": host_id,
                    }
                    saved = {k: os.environ.get(k) for k in env_overrides}
                    os.environ.update(env_overrides)
                    try:
                        r_res = recall.run_sync(db_path, force=False, quiet=True, agent_mode=True)
                    finally:
                        for k, v in saved.items():
                            if v is None:
                                os.environ.pop(k, None)
                            else:
                                os.environ[k] = v
                    return {"mirror": m_res, "recall": r_res}

                pc_hw = {
                    "host_id": "pc",
                    "name": "Windows RTX PC",
                    "kind": "gpu",
                    "spec": "NVIDIA GeForce RTX 5090 · 64 GB",
                    "lan_ip": "192.0.2.11",
                    "agy_web_port": 8889,
                    "busy_sessions": 1,
                    "sessions_24h": 5,
                    "snapshot": {
                        "cpu": 28,
                        "mem_used": 24 * (1024 ** 3),
                        "mem_total": 64 * (1024 ** 3),
                        "disk_free_gb": 512,
                        "gpu": {"name": "RTX 5090", "mem_used": 16384, "mem_total": 32768, "util": 45, "power": 280, "temp": 61},
                        "vols": [{"mount": "C:", "total": 1000 * (1024 ** 3), "used": 488 * (1024 ** 3), "avail": 512 * (1024 ** 3), "pct": 49}],
                    },
                }
                mac_hw = {
                    "host_id": "mac",
                    "name": "MacBook Pro",
                    "kind": "mac",
                    "spec": "Apple M4 Max · 48 GB",
                    "lan_ip": "192.0.2.12",
                    "agy_web_port": 8889,
                    "busy_sessions": 0,
                    "sessions_24h": 3,
                    "snapshot": {
                        "os_kind": "mac",
                        "cpu": 12,
                        "mem_used": 18 * (1024 ** 3),
                        "mem_total": 48 * (1024 ** 3),
                        "disk_free_gb": 320,
                        "gpu_util": 15,
                        "vols": [{"mount": "/", "total": 1000 * (1024 ** 3), "used": 680 * (1024 ** 3), "avail": 320 * (1024 ** 3), "pct": 68}],
                    },
                }

                # Round 1: PC pushes -> Mac pushes & pulls PC -> PC pulls Mac
                r_pc_1 = _sync_simulated_node(
                    "pc", "Windows RTX PC", pc_db, pc_root / "AppData/Roaming/orca/agy-sessions", pc_root / ".claude/projects", pc_codex_home / "sessions", pc_hw
                )
                self.assertEqual(r_pc_1["recall"]["nas_hub"]["pushed_bundles"], 1)

                r_mac_1 = _sync_simulated_node(
                    "mac", "MacBook Pro", mac_db, mac_root / ".gemini/antigravity", mac_root / ".claude/projects", mac_root / ".codex/sessions", mac_hw
                )
                self.assertEqual(r_mac_1["recall"]["nas_hub"]["pushed_bundles"], 1)
                self.assertEqual(r_mac_1["recall"]["nas_hub"]["pulled_bundles"], 1)

                r_pc_2 = _sync_simulated_node(
                    "pc", "Windows RTX PC", pc_db, pc_root / "AppData/Roaming/orca/agy-sessions", pc_root / ".claude/projects", pc_codex_home / "sessions", pc_hw
                )
                self.assertEqual(r_pc_2["recall"]["nas_hub"]["pushed_bundles"], 0)
                self.assertEqual(r_pc_2["recall"]["nas_hub"]["pulled_bundles"], 1)
                self.assertEqual(r_pc_2["recall"]["total_messages"], 4)
                self.assertEqual(r_mac_1["recall"]["total_messages"], 4)

                # Confirm nas_hub_cursor:* never leaked into hub_push_state
                chk_conn = sqlite3.connect(pc_db)
                try:
                    leaked = chk_conn.execute(
                        "SELECT source_key FROM hub_push_state WHERE source_key LIKE 'nas_hub%'"
                    ).fetchall()
                    self.assertEqual(leaked, [])
                finally:
                    chk_conn.close()

                # Verify Mac can search PC's Orca PWM discussion & PC can search Mac's SwiftUI discussion
                mac_hits = recall.run_search(mac_db, "霍尔 FG 脉冲", as_json=True, agent_mode=True)
                self.assertEqual(len(mac_hits), 1)
                self.assertIn("[pc]", mac_hits[0]["title"])

                pc_hits = recall.run_search(pc_db, "bounce: 0.12", as_json=True, agent_mode=True)
                self.assertEqual(len(pc_hits), 1)
                self.assertIn("[mac]", pc_hits[0]["title"])

                # Filter specifically by --source nas_hub returns only remote machine memories
                pc_remote_only = recall.run_search(pc_db, "bounce: 0.12", source="nas_hub", as_json=True, agent_mode=True)
                self.assertEqual(len(pc_remote_only), 1)
                pc_remote_self = recall.run_search(pc_db, "霍尔", source="nas_hub", as_json=True, agent_mode=True)
                self.assertEqual(len(pc_remote_self), 0)

                # Round 2: Idempotency check (repeat sync produces zero duplicate rows)
                r_pc_noop = _sync_simulated_node(
                    "pc", "Windows RTX PC", pc_db, pc_root / "AppData/Roaming/orca/agy-sessions", pc_root / ".claude/projects", pc_codex_home / "sessions", pc_hw
                )
                self.assertEqual(r_pc_noop["recall"]["total_messages"], 4)
                self.assertEqual(r_pc_noop["recall"]["nas_hub"]["pulled_bundles"], 0)

                # Round 3: Mac appends a follow-up turn to existing session -> PC updates cleanly without duplicating turn 1
                with mac_cc_file.open("a", encoding="utf-8") as fh:
                    fh.write(
                        json.dumps(
                            {
                                "type": "user",
                                "timestamp": "2026-12-29T01:20:00Z",
                                "message": {"role": "user", "content": "再补一个 ProMotion 120Hz 掉帧联调指标"},
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
                os.utime(mac_cc_file, (mac_cc_file.stat().st_mtime + 10, mac_cc_file.stat().st_mtime + 10))
                _sync_simulated_node(
                    "mac", "MacBook Pro", mac_db, mac_root / ".gemini/antigravity", mac_root / ".claude/projects", mac_root / ".codex/sessions", mac_hw
                )
                r_pc_3 = _sync_simulated_node(
                    "pc", "Windows RTX PC", pc_db, pc_root / "AppData/Roaming/orca/agy-sessions", pc_root / ".claude/projects", pc_codex_home / "sessions", pc_hw
                )
                self.assertEqual(r_pc_3["recall"]["total_messages"], 5)
                self.assertEqual(len(recall.run_search(pc_db, "ProMotion 120Hz", as_json=True, agent_mode=True)), 1)
                self.assertEqual(len(recall.run_search(pc_db, "bounce: 0.12", as_json=True, agent_mode=True)), 1)

                # --- Verify NAS AI Token Ledger reconciles PC + Mac mirrors with 0 discrepancy & 0 rollout_path double-count ---
                hosts_json = base / "nas_hosts.json"
                hosts_json.write_text(
                    json.dumps({"include_local": False, "mirrors_root": str(base / "nas_data" / "mirrors")}),
                    encoding="utf-8",
                )
                report = collect_and_reconcile(period="all", hosts_path=hosts_json)
                self.assertTrue(report["reconciliation"]["passed"])
                # PC AG: 21500 + PC Codex JSONL (5500, deduplicated against state_5.sqlite rollout_path!) + PC archived Codex sqlite (10000) = 37000; Mac CC: 20900
                self.assertEqual(report["totals"]["total_tokens"], 37000 + 20900)
                host_totals = {h["host"]: h["total_tokens"] for h in report["hosts"]}
                self.assertEqual(host_totals, {"pc": 37000, "mac": 20900})
                # Confirm extra_secret column from original state_5.sqlite was stripped in sanitized mirror
                mirrored_sqlite = base / "nas_data" / "mirrors" / "pc" / "codex" / "state_5.sqlite"
                self.assertTrue(mirrored_sqlite.is_file())
                self.assertNotIn(b"never_synced", mirrored_sqlite.read_bytes())

                # --- Verify NAS Heartbeat Store unit conversions (VRAM GB in fleet.ov, Bytes in live.hw) & TTL standby ---
                pc_fleet = hub.heartbeats.to_fleet_entry("pc")
                assert pc_fleet is not None
                self.assertTrue(pc_fleet["online"])
                self.assertEqual(pc_fleet["ov"]["vram"], [16.0, 32.0])
                self.assertEqual(pc_fleet["agy_web_url"], "http://192.0.2.11:8889")

                pc_hw_live = hub.heartbeats.to_hw_entry("pc")
                assert pc_hw_live is not None
                self.assertEqual(pc_hw_live["gpu"]["mem_used"], 16384 * (1024 ** 2))

                mac_fleet = hub.heartbeats.to_fleet_entry("mac")
                assert mac_fleet is not None
                self.assertTrue(mac_fleet["ov"]["vram_unified"])

                # Wait past 2.0s TTL -> smoothly transitions to offline standby without crashing or losing spec
                time.sleep(2.2)
                pc_offline = hub.heartbeats.to_fleet_entry("pc")
                assert pc_offline is not None
                self.assertFalse(pc_offline["online"])
                self.assertEqual(pc_offline["spec"], "NVIDIA GeForce RTX 5090 · 64 GB")
            finally:
                hub.close()

    def test_round2_audit_regressions_multipart_shrink_codex_archive_sqlite_midpage_and_py39_iso(self) -> None:
        """Regression tests for Round-2 blind audit findings (F-02, F-03, F-04, F-05, F-06, F-08, Neon #1, #13)."""
        import datetime as dt
        from collectors import DEFAULT_TZ, safe_parse_timestamp

        USAGE_DIR = REPO_ROOT / "ai-town" / "gateway" / "usage"
        if str(USAGE_DIR) not in sys.path:
            sys.path.insert(0, str(USAGE_DIR))
        import usage_collect  # type: ignore

        # 1. Python 3.9 ISO fractional second compatibility (1..9 fractional digits + Z/z)
        for iso_sample in (
            "2026-12-29T03:04:05.1Z",
            "2026-12-29T03:04:05.12345z",
            "2026-12-29T03:04:05.123456789Z",
            "2026-12-29T11:04:05.987654321+08:00",
        ):
            parsed_dt = safe_parse_timestamp(iso_sample, 0.0, DEFAULT_TZ)
            self.assertIsNotNone(parsed_dt)
            assert parsed_dt is not None
            self.assertEqual(parsed_dt.strftime("%Y-%m-%d %H:%M:%S"), "2026-12-29 11:04:05")
            self.assertTrue(recall.normalize_iso(iso_sample).startswith("2026-12-29"))
            self.assertEqual(usage_collect.parse_local_day(iso_sample), "2026-12-29")

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            hub = _MiniHubServer(base / "nas_hub")
            try:
                pc_root = base / "pc_node"
                mac_root = base / "mac_node"
                pc_db = str(pc_root / "recall.db")
                mac_db = str(mac_root / "recall.db")

                # 2. Multi-part recall bundle shrink (300 turns -> 2 parts -> shrunk to 4 turns -> emptied to 0 turns)
                #    plus LIKE wildcard `_` in filename to ensure zero collateral deletion
                pc_cc = pc_root / ".claude" / "projects" / "ai-token-ledger"
                pc_cc.mkdir(parents=True)
                big_sess = pc_cc / "big_session_v1.jsonl"
                sibling_sess = pc_cc / "bigXsessionXv1.jsonl"
                sibling_sess.write_text(
                    json.dumps({"type": "user", "timestamp": "2026-12-29T01:00:00Z", "message": {"role": "user", "content": "相邻无下划线会话常驻锚点"}})
                    + "\n",
                    encoding="utf-8",
                )
                big_lines = [
                    json.dumps(
                        {
                            "type": "user" if i % 2 == 0 else "assistant",
                            "timestamp": "2026-12-29T01:00:00Z",
                            "message": {
                                "role": "user" if i % 2 == 0 else "assistant",
                                "content": f"超长分片对话第 {i} 轮唯一标记 TOK_{i}",
                            },
                        },
                        ensure_ascii=False,
                    )
                    for i in range(310)
                ]
                big_sess.write_text("\n".join(big_lines) + "\n", encoding="utf-8")

                # 3. Active Codex session + WAL-mode state_5.sqlite on PC
                pc_cx = pc_root / ".codex"
                (pc_cx / "sessions" / "2026").mkdir(parents=True)
                (pc_cx / "archived_sessions").mkdir(parents=True)
                active_rollout = pc_cx / "sessions" / "2026" / "rollout-2026-12-29-019aaa00-1111-2222-3333-444444444444.jsonl"
                active_rollout.write_text(
                    "\n".join(
                        [
                            json.dumps(
                                {
                                    "type": "session_meta",
                                    "timestamp": "2026-12-29T02:00:00.123456789Z",
                                    "payload": {"id": "019aaa00-1111-2222-3333-444444444444", "cwd": r"C:\Work\SymHost", "model": "gpt-5-codex"},
                                }
                            ),
                            json.dumps(
                                {
                                    "type": "event_msg",
                                    "timestamp": "2026-12-29T02:00:01.123456789Z",
                                    "payload": {"type": "user_message", "message": "在 Codex 中验证会话归档零翻倍与记忆保留"},
                                },
                                ensure_ascii=False,
                            ),
                            json.dumps(
                                {
                                    "type": "event_msg",
                                    "timestamp": "2026-12-29T02:00:05.123456789Z",
                                    "payload": {
                                        "type": "token_count",
                                        "info": {"total_token_usage": {"input_tokens": 6000, "cached_input_tokens": 4000, "output_tokens": 1000}},
                                    },
                                }
                            ),
                        ]
                    )
                    + "\n",
                    encoding="utf-8",
                )

                cx_db_path = pc_cx / "state_5.sqlite"
                cx_live = sqlite3.connect(str(cx_db_path))
                cx_live.execute("PRAGMA journal_mode=WAL")
                cx_live.execute(
                    """
                    CREATE TABLE threads (
                        id TEXT PRIMARY KEY, rollout_path TEXT, created_at INTEGER, created_at_ms INTEGER,
                        model_provider TEXT, model TEXT, cwd TEXT, tokens_used INTEGER
                    )
                    """
                )
                # Insert 30 padding rows + 1 middle row so updating tokens_used in the middle does NOT change SQLite file byte length
                for r_i in range(30):
                    cx_live.execute(
                        "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (f"pad-thread-{r_i:02d}", "", 1766966400, 1766966400000, "openai", "gpt-5-codex", "C:/Work/Pad", 1000),
                    )
                cx_live.execute(
                    "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    ("mid-thread-target", "", 1766966400, 1766966400000, "openai", "gpt-5-codex", "C:/Work/Mid", 5000),
                )
                cx_live.commit()

                def _run_recall(node_id: str, db_p: str, ag_p: Path, cc_p: Path, cx_p: Path) -> dict:
                    env_map = {
                        "CHAT_RECALL_ANTIGRAVITY_HOME": str(ag_p),
                        "CHAT_RECALL_CLAUDE_PROJECTS_DIR": str(cc_p),
                        "CHAT_RECALL_CODEX_SESSIONS_DIR": str(cx_p),
                        "CHAT_RECALL_AGENTS_MEMORY_DIR": str(base / "empty_ag_mem"),
                        "CHAT_RECALL_MEMORY_DIRS": str(base / "empty_mem"),
                        "CHAT_RECALL_METABOT_HOME": str(base / "empty_meta"),
                        "CHAT_RECALL_HUB_URL": hub.base_url,
                        "CHAT_RECALL_HOST_ID": node_id,
                    }
                    old_e = {k: os.environ.get(k) for k in env_map}
                    os.environ.update(env_map)
                    try:
                        return recall.run_sync(db_p, force=False, quiet=True, agent_mode=True)
                    finally:
                        for k, v in old_e.items():
                            if v is None:
                                os.environ.pop(k, None)
                            else:
                                os.environ[k] = v

                # Sync 1: PC uploads 2-part big_session + Codex active session + WAL state_5.sqlite; Mac pulls
                t_map_1 = edge_sync.discover_local_transcript_files(ag_dirs=[pc_root / "no_ag"], claude_dir=pc_cc, codex_dir=pc_cx)
                edge_sync.sync_transcripts_to_hub(hub.base_url, "pc", transcript_map=t_map_1)
                _run_recall("pc", pc_db, pc_root / "no_ag", pc_cc, pc_cx)
                _run_recall("mac", mac_db, mac_root / "no_ag", mac_root / "no_cc", mac_root / "no_cx")

                # Mac sees TOK_305 (from #part1)
                self.assertEqual(len(recall.run_search(mac_db, "TOK_305", as_json=True, agent_mode=True)), 1)

                # Shrink big_session_v1 from 310 turns (2 parts) -> 4 turns (1 part)
                big_sess.write_text("\n".join(big_lines[:4]) + "\n", encoding="utf-8")
                os.utime(big_sess, (big_sess.stat().st_mtime + 10, big_sess.stat().st_mtime + 10))
                _run_recall("pc", pc_db, pc_root / "no_ag", pc_cc, pc_cx)
                _run_recall("mac", mac_db, mac_root / "no_ag", mac_root / "no_cc", mac_root / "no_cx")

                # Stale #part1 (TOK_305) MUST be tombstoned on Mac, while TOK_2 (#part0) and sibling (`_`-wildcard test) survive!
                self.assertEqual(len(recall.run_search(mac_db, "TOK_305", as_json=True, agent_mode=True)), 0)
                self.assertEqual(len(recall.run_search(mac_db, "TOK_2", as_json=True, agent_mode=True)), 1)
                self.assertEqual(len(recall.run_search(mac_db, "常驻锚点", as_json=True, agent_mode=True)), 1)

                # Truncate big_session_v1 to 0 dialogue turns (only noise/blank) -> Mac must receive empty tombstone!
                big_sess.write_text('{"type":"system"}\n', encoding="utf-8")
                os.utime(big_sess, (big_sess.stat().st_mtime + 20, big_sess.stat().st_mtime + 20))
                _run_recall("pc", pc_db, pc_root / "no_ag", pc_cc, pc_cx)
                _run_recall("mac", mac_db, mac_root / "no_ag", mac_root / "no_cc", mac_root / "no_cx")
                self.assertEqual(len(recall.run_search(mac_db, "TOK_2", as_json=True, agent_mode=True)), 0)
                self.assertEqual(len(recall.run_search(mac_db, "常驻锚点", as_json=True, agent_mode=True)), 1)

                # Now archive the Codex session (move sessions/2026/rollout-*.jsonl -> archived_sessions/rollout-*.jsonl)
                # AND update middle row tokens_used in live WAL connection from 5000 -> 15000 (+10000 tokens)!
                archived_rollout = pc_cx / "archived_sessions" / active_rollout.name
                active_rollout.replace(archived_rollout)
                cx_live.execute("UPDATE threads SET tokens_used = 15000 WHERE id = 'mid-thread-target'")
                cx_live.commit()
                # Bump mtime slightly to ensure sub-second filesystem granularity triggers sync immediately
                for p_touch in (cx_db_path, cx_db_path.with_name("state_5.sqlite-wal")):
                    if p_touch.is_file():
                        os.utime(p_touch, (p_touch.stat().st_mtime + 5, p_touch.stat().st_mtime + 5))

                t_map_2 = edge_sync.discover_local_transcript_files(ag_dirs=[pc_root / "no_ag"], claude_dir=pc_cc, codex_dir=pc_cx)
                m_res_2 = edge_sync.sync_transcripts_to_hub(hub.base_url, "pc", transcript_map=t_map_2)
                # Old sessions/2026/rollout-*.jsonl was pruned on NAS!
                self.assertEqual(m_res_2.get("files_pruned"), 1)
                self.assertFalse((base / "nas_hub" / "mirrors" / "pc" / "codex" / "sessions" / "2026" / archived_rollout.name).exists())
                self.assertTrue((base / "nas_hub" / "mirrors" / "pc" / "codex" / "archived_sessions" / archived_rollout.name).is_file())

                # Recall still preserves the archived Codex memory on both PC and Mac!
                _run_recall("pc", pc_db, pc_root / "no_ag", pc_cc, pc_cx)
                _run_recall("mac", mac_db, mac_root / "no_ag", mac_root / "no_cc", mac_root / "no_cx")
                self.assertEqual(len(recall.run_search(pc_db, "归档零翻倍", as_json=True, agent_mode=True)), 1)
                self.assertEqual(len(recall.run_search(mac_db, "归档零翻倍", as_json=True, agent_mode=True)), 1)

                # Ledger on NAS counts: 30 * 1000 (pad) + 15000 (updated mid-thread!) + 7000 (archived rollout JSONL: 2000 uncached + 4000 cached + 1000 out, NOT double-counted!) = 52000
                hosts_json = base / "hosts_r2.json"
                hosts_json.write_text(json.dumps({"include_local": False, "mirrors_root": str(base / "nas_hub" / "mirrors")}), encoding="utf-8")
                rep_r2 = collect_and_reconcile(period="all", hosts_path=hosts_json)
                self.assertTrue(rep_r2["reconciliation"]["passed"])
                self.assertEqual(rep_r2["totals"]["total_tokens"], 52000)

                # Reset NAS recall_hub.db (simulating container volume reset) -> BOTH PC and Mac run normal force=False
                # daemon cycles and automatically detect the new hub_epoch, re-push all local history, and re-pull peers!
                hub.recall_hub.db_path.unlink()
                for sfx in ("-wal", "-shm"):
                    p_w = Path(str(hub.recall_hub.db_path) + sfx)
                    if p_w.exists():
                        p_w.unlink()
                hub.recall_hub._init_db()
                _run_recall("pc", pc_db, pc_root / "no_ag", pc_cc, pc_cx)
                _run_recall("mac", mac_db, mac_root / "no_ag", mac_root / "no_cc", mac_root / "no_cx")
                self.assertEqual(len(recall.run_search(mac_db, "归档零翻倍", as_json=True, agent_mode=True)), 1)

                cx_live.close()
            finally:
                hub.close()

    def test_round1_deployment_audit_regressions(self) -> None:
        """Regression suite for Round-1 deployment & architecture audit findings:
        - DNS rebinding Host rejection, cross-site CSRF rejection, and strict IP parsing ('10.evil.com' rejected)
        - Degraded directory scan & mass-wipe circuit breaker preventing destructive mirror-prune
        - Full-file 32-char SHA-256 detecting in-place middle-byte [1024..2048) rewrites of equal file size
        - Concurrent recall.run_sync threads on same recall.db preserving contentless FTS5 bm25() integrity
        - hub_epoch recovery when NAS recall_hub.db resets AND active host pushes remote_max > sleeping host's since_seq
        - 1-part source_key ending in '#part1' not self-tombstoning + single-char CJK search & emoji query safety
        - usage_collect.py Codex counter-reset & cross-root Antigravity max-step parity
        """
        # 1. Strict IP, DNS Rebinding Host header, and Cross-Site CSRF guards
        self.assertFalse(edge_hub.is_private_lan_ip("10.evil.com"))
        self.assertTrue(edge_hub.is_private_lan_ip("fe80::1%eth0"))
        self.assertFalse(
            edge_hub.is_authorized_edge_request({"Host": "attacker.example.com:8880"}, "127.0.0.1", "")
        )
        self.assertTrue(
            edge_hub.is_authorized_edge_request({"Host": f"{_LAN_HUB_IP}:8880"}, "127.0.0.1", "")
        )
        self.assertTrue(
            edge_hub.is_authorized_edge_request({"Host": "hub.example.lan:8880"}, "127.0.0.1", "")
        )
        self.assertFalse(
            edge_hub.is_authorized_edge_request(
                {"Host": f"{_LAN_HUB_IP}:8880", "Sec-Fetch-Site": "cross-site"},
                "127.0.0.1",
                "",
                is_mutation=True,
            )
        )
        self.assertFalse(
            edge_hub.is_authorized_edge_request(
                {"Host": f"{_LAN_HUB_IP}:8880", "Origin": "http://evil.site"},
                "127.0.0.1",
                "",
                is_mutation=True,
            )
        )

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            hub = _MiniHubServer(base / "hub_r1")
            try:
                # 2. Middle-byte [1024..2048) rewrite detection + degraded-prefix / mass-wipe prune protection
                cc_dir = base / "pc_cc" / "proj"
                cc_dir.mkdir(parents=True)
                files_map: dict[str, Path] = {}
                for idx in range(5):
                    fp = cc_dir / f"sess_{idx}.jsonl"
                    head_pad = '{"type":"user","message":{"role":"user","content":"' + ("A" * 700) + '"}}\n'
                    mid_line = '{"type":"assistant","message":{"role":"assistant","content":"MIDDLE_OLD_VALUE_1234"}}\n'
                    tail_pad = '{"type":"user","message":{"role":"user","content":"' + ("Z" * 700) + '"}}\n'
                    fp.write_text(head_pad + mid_line + tail_pad, encoding="utf-8")
                    files_map[f"claude/proj/sess_{idx}.jsonl"] = fp

                res1 = edge_sync.sync_transcripts_to_hub(hub.base_url, "pc", transcript_map=files_map)
                self.assertEqual(res1["files_uploaded"], 5)

                # In-place middle-byte edit with EXACT same byte length!
                fp0 = files_map["claude/proj/sess_0.jsonl"]
                old_txt = fp0.read_text(encoding="utf-8")
                new_txt = old_txt.replace("MIDDLE_OLD_VALUE_1234", "MIDDLE_NEW_VALUE_9999")
                self.assertEqual(len(old_txt.encode("utf-8")), len(new_txt.encode("utf-8")))
                fp0.write_text(new_txt, encoding="utf-8")
                os.utime(fp0, (fp0.stat().st_mtime + 5, fp0.stat().st_mtime + 5))

                res2 = edge_sync.sync_transcripts_to_hub(hub.base_url, "pc", transcript_map=files_map)
                self.assertEqual(res2["files_uploaded"], 1)
                mirrored_fp0 = base / "hub_r1" / "mirrors" / "pc" / "claude" / "proj" / "sess_0.jsonl"
                self.assertIn("MIDDLE_NEW_VALUE_9999", mirrored_fp0.read_text(encoding="utf-8"))

                # Degraded prefix blocks mirror-prune when claude/ had an OSError
                partial_map = {k: v for k, v in files_map.items() if k != "claude/proj/sess_1.jsonl"}
                res_deg = edge_sync.sync_transcripts_to_hub(
                    hub.base_url, "pc", transcript_map=partial_map, degraded_prefixes={"claude/"}
                )
                self.assertEqual(res_deg.get("files_pruned", 0), 0)
                self.assertTrue((base / "hub_r1" / "mirrors" / "pc" / "claude" / "proj" / "sess_1.jsonl").is_file())

                # Mass-wipe circuit breaker blocks deleting >=5 remote files when local_files is empty
                res_empty = edge_sync.sync_transcripts_to_hub(hub.base_url, "pc", transcript_map={})
                self.assertEqual(res_empty.get("files_pruned", 0), 0)
                self.assertTrue(mirrored_fp0.is_file())

                # 3. 1-part source_key naturally ending in '#part1' must NOT self-tombstone
                push_part1 = hub.recall_hub.push_bundles(
                    {
                        "host_id": "pc",
                        "bundles": [
                            {
                                "source_key": "memory_md:notes#part1",
                                "base_source_key": "memory_md:notes#part1",
                                "total_parts": 1,
                                "source": "memory_md",
                                "conv_id": "notes#part1",
                                "title": "硬件调优分卷笔记 #part1",
                                "messages": [["doc", 0, "2026-12-29 12:00:00", "宽压风扇转速闭环调优记录 🧠"]],
                            }
                        ],
                    }
                )
                self.assertEqual(push_part1["updated"], 1)
                self.assertEqual(push_part1["deleted"], 0)
                pulled = hub.recall_hub.pull_bundles(since_seq=0, exclude_host="mac")
                live_part1 = [b for b in pulled["bundles"] if b["source_key"] == "memory_md:notes#part1"]
                self.assertEqual(len(live_part1), 1)
                self.assertFalse(live_part1[0]["deleted"])

                # 4. Concurrent recall.run_sync stress + single-char CJK + emoji query + hub_epoch high-seq reset
                conc_cc = base / "conc_cc" / "proj"
                conc_cc.mkdir(parents=True)
                conc_file = conc_cc / "s_conc.jsonl"
                conc_file.write_text(
                    json.dumps(
                        {
                            "type": "user",
                            "timestamp": "2026-12-29T04:00:00Z",
                            "message": {"role": "user", "content": "宽压风扇转速闭环控制器方案 25kHz 🧠"},
                        },
                        ensure_ascii=False,
                    )
                    + "\n",
                    encoding="utf-8",
                )
                conc_db = str(base / "conc_recall.db")
                mac_epoch_db = str(base / "mac_epoch.db")
                mac_cc = base / "mac_epoch_cc" / "proj"
                mac_cc.mkdir(parents=True)
                (mac_cc / "m1.jsonl").write_text(
                    json.dumps(
                        {
                            "type": "user",
                            "timestamp": "2026-12-29T04:05:00Z",
                            "message": {"role": "user", "content": "Mac 端独有记忆锚点 EPOCH_MAC_OK"},
                        },
                        ensure_ascii=False,
                    )
                    + "\n",
                    encoding="utf-8",
                )

                env_base = {
                    "CHAT_RECALL_ANTIGRAVITY_HOME": str(base / "no_ag"),
                    "CHAT_RECALL_CLAUDE_PROJECTS_DIR": str(conc_cc),
                    "CHAT_RECALL_CODEX_SESSIONS_DIR": str(base / "no_cx"),
                    "CHAT_RECALL_AGENTS_MEMORY_DIR": str(base / "no_am"),
                    "CHAT_RECALL_MEMORY_DIRS": str(base / "no_md"),
                    "CHAT_RECALL_METABOT_HOME": str(base / "no_mb"),
                }
                old_env = {k: os.environ.get(k) for k in (*env_base.keys(), "CHAT_RECALL_HUB_URL", "CHAT_RECALL_HOST_ID")}
                os.environ.update(env_base)
                os.environ.pop("CHAT_RECALL_HUB_URL", None)
                try:
                    errors: list[Exception] = []

                    def _worker(w_idx: int) -> None:
                        try:
                            for step in range(4):
                                conc_file.write_text(
                                    json.dumps(
                                        {
                                            "type": "user",
                                            "timestamp": "2026-12-29T04:00:00Z",
                                            "message": {
                                                "role": "user",
                                                "content": f"宽压风扇转速闭环控制器方案 25kHz 🧠 worker={w_idx} iter={step}",
                                            },
                                        },
                                        ensure_ascii=False,
                                    )
                                    + "\n",
                                    encoding="utf-8",
                                )
                                os.utime(conc_file, (time.time() + w_idx + step, time.time() + w_idx + step))
                                recall.run_sync(conc_db, force=(step == 2), quiet=True, agent_mode=True, hub_url=hub.base_url, host_id="pc")
                        except Exception as exc:
                            errors.append(exc)

                    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
                    for t in threads:
                        t.start()
                    for t in threads:
                        t.join()
                    self.assertEqual(errors, [])

                    # Single-char CJK query '扇' inside 12-char CJK phrase & emoji query '🧠' both succeed!
                    cjk_1char = recall.run_search(conc_db, "扇 25kHz", as_json=True, agent_mode=True)
                    self.assertEqual(len(cjk_1char), 1)
                    emoji_hits = recall.run_search(conc_db, "🧠", as_json=True, agent_mode=True)
                    self.assertGreaterEqual(len(emoji_hits), 1)

                    # Sync Mac before hub DB wipe
                    os.environ["CHAT_RECALL_CLAUDE_PROJECTS_DIR"] = str(mac_cc)
                    recall.run_sync(mac_epoch_db, force=False, quiet=True, agent_mode=True, hub_url=hub.base_url, host_id="mac")
                    self.assertEqual(len(recall.run_search(mac_epoch_db, "25kHz", as_json=True, agent_mode=True)), 1)

                    # Now wipe NAS recall_hub.db AND push 20 dummy seqs on the new DB so remote_max > mac's old since_seq!
                    hub.recall_hub.db_path.unlink()
                    for sfx in ("-wal", "-shm"):
                        pw = Path(str(hub.recall_hub.db_path) + sfx)
                        if pw.exists():
                            pw.unlink()
                    hub.recall_hub._init_db()
                    for d_i in range(25):
                        hub.recall_hub.push_bundles(
                            {
                                "host_id": "other",
                                "bundles": [
                                    {
                                        "source_key": f"dummy:{d_i}",
                                        "source": "codex",
                                        "conv_id": f"d_{d_i}",
                                        "title": "pad",
                                        "messages": [["user", 0, "2026-12-29 05:00:00", f"pad_{d_i}"]],
                                    }
                                ],
                            }
                        )

                    # Both PC and Mac run force=False -> detect hub_epoch change, re-push local history, and re-sync!
                    os.environ["CHAT_RECALL_CLAUDE_PROJECTS_DIR"] = str(conc_cc)
                    recall.run_sync(conc_db, force=False, quiet=True, agent_mode=True, hub_url=hub.base_url, host_id="pc")
                    os.environ["CHAT_RECALL_CLAUDE_PROJECTS_DIR"] = str(mac_cc)
                    recall.run_sync(mac_epoch_db, force=False, quiet=True, agent_mode=True, hub_url=hub.base_url, host_id="mac")
                    os.environ["CHAT_RECALL_CLAUDE_PROJECTS_DIR"] = str(conc_cc)
                    recall.run_sync(conc_db, force=False, quiet=True, agent_mode=True, hub_url=hub.base_url, host_id="pc")

                    self.assertEqual(len(recall.run_search(mac_epoch_db, "25kHz", as_json=True, agent_mode=True)), 1)
                    self.assertEqual(len(recall.run_search(conc_db, "EPOCH_MAC_OK", as_json=True, agent_mode=True)), 1)
                finally:
                    for k, v in old_env.items():
                        if v is None:
                            os.environ.pop(k, None)
                        else:
                            os.environ[k] = v

                # 5. usage_collect.py Codex counter-reset, same-host multi-root max-step merge & cross-host isolation
                usage_script = REPO_ROOT / "ai-town" / "gateway" / "usage" / "usage_collect.py"
                m_root = base / "usage_mirrors"
                ag1 = m_root / "pc" / "antigravity" / "conv-u1" / ".system_generated" / "logs"
                ag2 = m_root / "mac" / "antigravity" / "conv-u1" / ".system_generated" / "logs"
                ag1.mkdir(parents=True)
                ag2.mkdir(parents=True)
                today_iso = time.strftime("%Y-%m-%dT01:00:00+0000", time.gmtime())
                (ag2 / "transcript.jsonl").write_text(
                    json.dumps({"step_index": 1, "created_at": today_iso, "model": "gemini-4-carbon", "inputTokens": 400, "outputTokens": 100}) + "\n",
                    encoding="utf-8",
                )
                (ag1 / "transcript.jsonl").write_text(
                    json.dumps({"step_index": 1, "created_at": today_iso, "model": "gemini-4-carbon", "inputTokens": 1000, "outputTokens": 200}) + "\n",
                    encoding="utf-8",
                )
                cx_m = m_root / "pc" / "codex" / "sessions"
                cx_m.mkdir(parents=True)
                (cx_m / "rollout-2026-12-29T10-00-00-019ccc00-1111-2222-3333-555555555555.jsonl").write_text(
                    "\n".join(
                        [
                            json.dumps({"timestamp": today_iso, "type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 5000, "input_tokens_details": {"cached_tokens": 4000}, "output_tokens": 500}}}}),
                            # Mid-session counter reset to smaller cumulative total -> must NOT be swallowed by high-water-mark!
                            json.dumps({"timestamp": today_iso, "type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 2000, "input_tokens_details": {"cached_tokens": 1000}, "output_tokens": 300}}}}),
                        ]
                    )
                    + "\n",
                    encoding="utf-8",
                )
                import subprocess as _sp

                empty_home = base / "empty_u_home"
                # Also place two local roots on the SAME host with partial (300) vs full (700) snapshots of conv-local-dup
                loc_ag_a = empty_home / ".gemini" / "antigravity" / "brain" / "conv-local-dup" / ".system_generated" / "logs"
                loc_ag_b = empty_home / "AppData" / "Roaming" / "orca" / "agy-sessions" / "s1" / "brain" / "conv-local-dup" / ".system_generated" / "logs"
                loc_ag_a.mkdir(parents=True)
                loc_ag_b.mkdir(parents=True)
                (loc_ag_a / "transcript.jsonl").write_text(
                    json.dumps({"step_index": 1, "created_at": today_iso, "model": "gemini-4-carbon", "inputTokens": 200, "outputTokens": 100}) + "\n",
                    encoding="utf-8",
                )
                (loc_ag_b / "transcript.jsonl").write_text(
                    json.dumps({"step_index": 1, "created_at": today_iso, "model": "gemini-4-carbon", "inputTokens": 500, "outputTokens": 200}) + "\n",
                    encoding="utf-8",
                )
                u_env = {**os.environ, "HOME": str(empty_home), "USERPROFILE": str(empty_home), "APPDATA": str(empty_home / "AppData" / "Roaming")}
                u_out = _sp.check_output(
                    [sys.executable, str(usage_script), "--days", "7", "--mirrors-root", str(m_root)],
                    env=u_env,
                    text=True,
                    encoding="utf-8",
                )
                u_json = json.loads(u_out)
                sum_7d = sum(int(d["total_tokens"]) for d in u_json["days"])
                # Local merged max (700) + Mac mirror (500) + PC mirror (1200) + CX turn 1 (5500) + CX reset turn 2 (2300) = 10200
                self.assertEqual(sum_7d, 700 + 500 + 1200 + 5500 + 2300)
            finally:
                hub.close()

    def test_round2_preview_sqlite_prune_fts_punct_and_prefix_circuit_breaker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            hub = _MiniHubServer(base / "nas_r2")
            try:
                # 1. Case-insensitive header dict lookup & mandatory Host header in edge_hub
                self.assertTrue(
                    edge_hub.is_same_origin_browser_write(
                        {"origin": f"http://{_LAN_HUB_IP}:8880", "host": f"{_LAN_HUB_IP}:8880"}
                    )
                )
                self.assertFalse(edge_hub.is_authorized_edge_request({}, _LAN_CLIENT_IP, ""))

                # 2. Equal-(size, mtime) overwrite MUST invalidate EdgeMirrorStore._sig_cache
                rel_eq = "claude/proj/eq.jsonl"
                b1 = b'{"a":"1111"}\n'
                b2 = b'{"a":"2222"}\n'
                self.assertEqual(len(b1), len(b2))
                fixed_mt = 1767000000.0
                hub.mirrors.write_chunk({"host_id": "pc", "rel_path": rel_eq, "mode": "replace", "offset": 0, "mtime": fixed_mt, "is_final": True, "data_b64": base64.b64encode(b1).decode("ascii")})
                sig1 = hub.mirrors.get_manifest("pc")["files"][rel_eq][2]
                hub.mirrors.write_chunk({"host_id": "pc", "rel_path": rel_eq, "mode": "replace", "offset": 0, "mtime": fixed_mt, "is_final": True, "data_b64": base64.b64encode(b2).decode("ascii")})
                sig2 = hub.mirrors.get_manifest("pc")["files"][rel_eq][2]
                self.assertNotEqual(sig1, sig2)
                self.assertEqual(sig2, hashlib.sha256(b2).hexdigest()[:32])

                # 3. Empty codex/state_5.sqlite pruning & __EMPTY__ memoization + Per-prefix mass-wipe circuit breaker
                pc_cc = base / "pc_cc"
                pc_cc.mkdir(parents=True)
                for idx in range(5):
                    (pc_cc / f"s{idx}.jsonl").write_text(f'{{"type":"user","content":"hi {idx}"}}\n', encoding="utf-8")
                pc_cx = base / "pc_cx" / "sessions"
                pc_cx.mkdir(parents=True)
                st_db = base / "pc_cx" / "state_5.sqlite"
                sconn = sqlite3.connect(str(st_db))
                try:
                    sconn.execute(
                        "CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, created_at INTEGER, created_at_ms INTEGER, model_provider TEXT, model TEXT, cwd TEXT, tokens_used INTEGER)"
                    )
                    sconn.execute("INSERT INTO threads VALUES ('t1', '/tmp/r1.jsonl', 1767000000, 1767000000000, 'openai', 'gpt-5-codex', '/w', 12000)")
                    sconn.commit()
                finally:
                    sconn.close()

                t_map1, bad1 = edge_sync._discover_local_transcripts_with_health(ag_dirs=[], claude_dir=pc_cc, codex_dir=pc_cx)
                res1 = edge_sync.sync_transcripts_to_hub(hub.base_url, "pc", transcript_map=t_map1, degraded_prefixes=bad1)
                self.assertIn("codex/state_5.sqlite", hub.mirrors.get_manifest("pc")["files"])
                self.assertEqual(sum(1 for k in hub.mirrors.get_manifest("pc")["files"] if k.startswith("claude/")), 5)

                # Clear billable threads in state_5.sqlite AND simulate claude_dir temporarily missing (0 local claude files)
                sconn2 = sqlite3.connect(str(st_db))
                try:
                    sconn2.execute("UPDATE threads SET tokens_used = 0")
                    sconn2.commit()
                finally:
                    sconn2.close()
                os.utime(st_db, (time.time() + 10, time.time() + 10))

                t_map2, bad2 = edge_sync._discover_local_transcripts_with_health(ag_dirs=[], claude_dir=base / "missing_cc", codex_dir=pc_cx)
                res2 = edge_sync.sync_transcripts_to_hub(hub.base_url, "pc", transcript_map=t_map2, degraded_prefixes=bad2)
                man2 = hub.mirrors.get_manifest("pc")["files"]
                # Stale remote codex/state_5.sqlite was pruned, while all 5 claude/*.jsonl were protected by per-prefix circuit breaker!
                self.assertNotIn("codex/state_5.sqlite", man2)
                self.assertIn("claude/", res2.get("mass_wipe_blocked_prefixes", []))
                self.assertEqual(sum(1 for k in man2 if k.startswith("claude/")), 5)

                # 4. server.read_session_preview actually parses JSONL messages
                prev_cc_env = os.environ.get("AITOWN_CONSOLE_CACHE")
                os.environ["AITOWN_CONSOLE_CACHE"] = str(base / "console_cache")
                try:
                    import server as web_console_srv  # type: ignore
                finally:
                    if prev_cc_env is None:
                        os.environ.pop("AITOWN_CONSOLE_CACHE", None)
                    else:
                        os.environ["AITOWN_CONSOLE_CACHE"] = prev_cc_env

                prev_tf = base / "preview_sess.jsonl"
                prev_tf.write_text(
                    "\n".join(
                        [
                            json.dumps({"type": "USER_INPUT", "created_at": "2026-12-29T08:00:00Z", "content": "请检查三端互通状态"}),
                            json.dumps({"type": "PLANNER_RESPONSE", "created_at": "2026-12-29T08:00:05Z", "content": "三端对账零差额正常在线"}),
                        ]
                    )
                    + "\n",
                    encoding="utf-8",
                )
                with web_console_srv.session_idx_lock:
                    web_console_srv.SESSION_PATH_INDEX["testprev01"] = (str(prev_tf), "测试预览", "Antigravity", "SymHost")
                prev_res = web_console_srv.read_session_preview("testprev01")
                self.assertTrue(prev_res["ok"])
                self.assertEqual(prev_res["totalTurns"], 2)
                self.assertEqual(prev_res["messages"][0]["text"], "请检查三端互通状态")
                self.assertEqual(prev_res["messages"][1]["text"], "三端对账零差额正常在线")

                # 5. recall.py punctuation FTS5 queries, cleared Markdown tombstone, offline --force preservation & CHAT_RECALL_HUB_URL="" isolation
                md_dir = base / "mem_r2"
                md_dir.mkdir(parents=True)
                # Create 95 noise docs mentioning unpunctuated 'force' so FTS5 top-80 without SQL LIKE pushdown would starve '--force'
                for n_i in range(95):
                    (md_dir / f"z_noise_{n_i:03d}.md").write_text(f"force force force item {n_i}\n", encoding="utf-8")
                md_fp = md_dir / "a_notes.md"
                md_fp.write_text(
                    "# 调试笔记\n风扇-闭环 读写_锁 你好... PC - Mac python3 - state_5.sqlite --- --force UNIQUE_MD_TOKEN\n",
                    encoding="utf-8",
                )
                pc_r2_db = str(base / "pc_r2.db")
                mac_r2_db = str(base / "mac_r2.db")
                env_r2 = {
                    "CHAT_RECALL_ANTIGRAVITY_HOME": str(base / "no_ag_r2"),
                    "CHAT_RECALL_CLAUDE_PROJECTS_DIR": str(base / "no_cc_r2"),
                    "CHAT_RECALL_CODEX_SESSIONS_DIR": str(base / "no_cx_r2"),
                    "CHAT_RECALL_AGENTS_MEMORY_DIR": str(md_dir),
                    "CHAT_RECALL_MEMORY_DIRS": str(base / "no_md_r2"),
                    "CHAT_RECALL_METABOT_HOME": str(base / "no_mb_r2"),
                }
                saved_env = {k: os.environ.get(k) for k in (*env_r2.keys(), "CHAT_RECALL_HUB_URL", "SYMHOST_HUB_URL")}
                os.environ.update(env_r2)
                try:
                    # CHAT_RECALL_HUB_URL="" must defeat SYMHOST_HUB_URL
                    os.environ["SYMHOST_HUB_URL"] = hub.base_url
                    os.environ["CHAT_RECALL_HUB_URL"] = ""
                    iso_sum = recall.run_sync(pc_r2_db, force=False, quiet=True, agent_mode=True, host_id="pc")
                    self.assertNotIn("nas_hub", iso_sum)

                    os.environ.pop("CHAT_RECALL_HUB_URL", None)
                    recall.run_sync(pc_r2_db, force=False, quiet=True, agent_mode=True, hub_url=hub.base_url, host_id="pc")
                    for q_punct in ("风扇-闭环", "读写_锁", "你好...", "PC - Mac", "python3 -", "state_5.sqlite", "---", "--force"):
                        hits = recall.run_search(pc_r2_db, q_punct, as_json=True, agent_mode=True)
                        self.assertEqual(len(hits), 1, msg=f"Failed query: {q_punct}")

                    # Pull onto Mac, then test offline --force on Mac preserves cached PC memory!
                    os.environ["CHAT_RECALL_AGENTS_MEMORY_DIR"] = str(base / "empty_mac_md")
                    recall.run_sync(mac_r2_db, force=False, quiet=True, agent_mode=True, hub_url=hub.base_url, host_id="mac")
                    self.assertEqual(len(recall.run_search(mac_r2_db, "UNIQUE_MD_TOKEN", as_json=True, agent_mode=True)), 1)

                    recall.run_sync(mac_r2_db, force=True, quiet=True, agent_mode=True, hub_url="http://127.0.0.1:1", host_id="mac")
                    self.assertEqual(len(recall.run_search(mac_r2_db, "UNIQUE_MD_TOKEN", as_json=True, agent_mode=True)), 1)

                    # Now empty md_fp to 0 bytes on PC -> must delete locally AND tombstone on Mac!
                    os.environ["CHAT_RECALL_AGENTS_MEMORY_DIR"] = str(md_dir)
                    md_fp.write_text("", encoding="utf-8")
                    os.utime(md_fp, (time.time() + 20, time.time() + 20))
                    recall.run_sync(pc_r2_db, force=False, quiet=True, agent_mode=True, hub_url=hub.base_url, host_id="pc")
                    self.assertEqual(len(recall.run_search(pc_r2_db, "UNIQUE_MD_TOKEN", as_json=True, agent_mode=True)), 0)

                    os.environ["CHAT_RECALL_AGENTS_MEMORY_DIR"] = str(base / "empty_mac_md")
                    recall.run_sync(mac_r2_db, force=False, quiet=True, agent_mode=True, hub_url=hub.base_url, host_id="mac")
                    self.assertEqual(len(recall.run_search(mac_r2_db, "UNIQUE_MD_TOKEN", as_json=True, agent_mode=True)), 0)
                finally:
                    for k, v in saved_env.items():
                        if v is None:
                            os.environ.pop(k, None)
                        else:
                            os.environ[k] = v
            finally:
                hub.close()


if __name__ == "__main__":
    unittest.main()
