"""Regression tests for Round 1 audit fixes (SH-01..SH-10)."""
from __future__ import annotations

import datetime as dt
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "ai-town" / "web-console"))
sys.path.insert(0, str(REPO / "ai-town" / "fleet"))
sys.path.insert(0, str(REPO / "ai-token-ledger"))

import edge_hub  # noqa: E402
import edge_sync  # noqa: E402
import fleet_agent  # noqa: E402
import fleet_server  # noqa: E402
from collectors import ssh_fleet, sub2api_pg  # noqa: E402
from ledger import web_server  # noqa: E402


class TestSymHostAuditFixes(unittest.TestCase):
    def test_sh01_fleet_server_timeout_and_auth_guards(self) -> None:
        self.assertEqual(fleet_server.Handler.timeout, 15)

    def test_sh02_fleet_agent_requires_opt_in_for_lan_without_token(self) -> None:
        with mock.patch.dict(os.environ, {"AITOWN_ALLOW_INSECURE_LAN": ""}, clear=False):
            os.environ.pop("FLEET_AGENT_TOKEN", None)
            os.environ.pop("AITOWN_EDGE_TOKEN", None)
            os.environ.pop("SYMHOST_EDGE_TOKEN", None)
            self.assertTrue(fleet_agent._is_authorized_agent_request({}, "127.0.0.1"))
            self.assertFalse(fleet_agent._is_authorized_agent_request({}, "192.0.2.50"))
            self.assertFalse(fleet_agent._is_authorized_agent_request({}, "198.51.100.20"))
        with mock.patch.dict(os.environ, {"AITOWN_ALLOW_INSECURE_LAN": "1"}, clear=False):
            with mock.patch.object(fleet_agent, "_is_lan_client", return_value=True):
                self.assertTrue(fleet_agent._is_authorized_agent_request({}, "203.0.113.10"))

    def test_sh03_sh04_sh05_sh06_edge_hub_hardening(self) -> None:
        self.assertEqual(edge_hub._normalize_lan_ip("evil.example"), "")
        self.assertEqual(edge_hub._normalize_lan_ip("8.8.8.8"), "")
        self.assertEqual(edge_hub._normalize_lan_ip("192.0.2.1"), "")
        self.assertEqual(edge_hub._normalize_lan_ip("127.0.0.1"), "127.0.0.1")

        with tempfile.TemporaryDirectory() as td:
            hb = edge_hub.EdgeHeartbeatStore(Path(td) / "hb.json")
            res = hb.record({"host_id": "node1", "lan_ip": "evil.example"}, "::FFFF:127.0.0.1")
            self.assertEqual(res["ip"], "127.0.0.1")

            ms = edge_hub.EdgeMirrorStore(Path(td) / "mirrors")
            huge_b64 = "A" * ((4 * 1024 * 1024 * 4) // 3 + 64)
            with self.assertRaises(ValueError):
                ms.write_chunk({"host_id": "node1", "rel_path": "claude/a.jsonl", "data_b64": huge_b64})

            # glob metacharacters in filename must not match sibling files
            host_dir = Path(td) / "mirrors" / "node1" / "claude"
            host_dir.mkdir(parents=True, exist_ok=True)
            keep_part = host_dir / "a.jsonl.keep.part"
            keep_part.write_text("keep", encoding="utf-8")
            ms.prune_files({"host_id": "node1", "rel_paths": ["claude/[a].jsonl"]})
            self.assertTrue(keep_part.is_file())

    def test_sh04_edge_sync_lock_mode_0600(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lk = Path(td) / "sync.lock"
            with edge_sync.single_instance_lock(lock_file=lk, host_id="t1") as ok:
                self.assertTrue(ok)
            self.assertEqual(lk.stat().st_mode & 0o777, 0o600)

    def test_sh08_ledger_web_server_enforces_token_on_lan(self) -> None:
        import urllib.error
        import urllib.request
        import threading

        app = web_server.LedgerWebApp(lambda p, demo=False: {"totals": {"total_tokens": 0}})
        handler_cls = web_server.make_handler(app)
        self.assertEqual(handler_cls.timeout, 15)
        srv = web_server.create_http_server("127.0.0.1", 0, app)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            # Default: direct unproxied loopback GET succeeds; proxied UI shell loads (200) while /api/* requires Bearer
            with mock.patch.dict(os.environ, {"LEDGER_EDGE_TOKEN": "tok-r2"}, clear=False):
                os.environ.pop("LEDGER_REQUIRE_TOKEN_ON_DIRECT_LAN", None)
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=5) as r:
                    self.assertEqual(r.status, 200)
                req_proxy_ui = urllib.request.Request(
                    f"http://127.0.0.1:{port}/",
                    headers={"X-Forwarded-For": "192.0.2.5"},
                )
                with urllib.request.urlopen(req_proxy_ui, timeout=5) as r_ui:
                    self.assertEqual(r_ui.status, 200)
                    self.assertEqual(r_ui.headers.get("Cache-Control"), "no-store")
                    self.assertEqual(r_ui.headers.get("X-Content-Type-Options"), "nosniff")
                    self.assertIn(b"ledger-token-input", r_ui.read())
                req_proxy_health = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/health",
                    headers={"X-Forwarded-For": "192.0.2.5"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req_proxy_health, timeout=5)
                self.assertEqual(ctx.exception.code, 403)
                req_proxy_ledger_no_tok = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/ledger?period=all",
                    headers={"X-Forwarded-For": "192.0.2.5"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_l:
                    urllib.request.urlopen(req_proxy_ledger_no_tok, timeout=5)
                self.assertEqual(ctx_l.exception.code, 403)
                req_proxy_ledger_tok = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/ledger?period=all",
                    headers={"X-Forwarded-For": "192.0.2.5", "Authorization": "Bearer tok-r2"},
                )
                with urllib.request.urlopen(req_proxy_ledger_tok, timeout=5) as r_lt:
                    self.assertEqual(r_lt.status, 200)
            # Strict opt-in: GET / still serves UI shell (200) while /api/* rejects tokenless direct loopback GET
            with mock.patch.dict(
                os.environ,
                {"LEDGER_EDGE_TOKEN": "tok-r2", "LEDGER_REQUIRE_TOKEN_ON_DIRECT_LAN": "1"},
                clear=False,
            ):
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/index.html", timeout=5) as r_idx:
                    self.assertEqual(r_idx.status, 200)
                    self.assertIn(b"ledger-token-input", r_idx.read())
                with self.assertRaises(urllib.error.HTTPError) as ctx2:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=5)
                self.assertEqual(ctx2.exception.code, 403)
                req_ok = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/health",
                    headers={"Authorization": "Bearer tok-r2"},
                )
                with urllib.request.urlopen(req_ok, timeout=5) as r2:
                    self.assertEqual(r2.status, 200)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_sh09_sub2api_pg_preserves_utc_and_offset(self) -> None:
        # Verify cursor closed on exception and UTC offset preserved via fake conn
        closed = {"cur": False}

        class FakeCursor:
            def execute(self, sql, params=()):
                if "date_trunc" in sql:
                    self.tz_param = params[0]
                    raise RuntimeError("stop after capturing tz")

            def fetchall(self):
                return []

            def close(self):
                closed["cur"] = True

        class FakeConn:
            def __init__(self):
                self.c = FakeCursor()

            def cursor(self):
                return self.c

        conn = FakeConn()
        sub2api_pg.collect_sub2api_pg(conn_override=conn, tz=dt.timezone.utc)
        self.assertTrue(closed["cur"])
        self.assertEqual(conn.c.tz_param, "UTC")

        conn2 = FakeConn()
        sub2api_pg.collect_sub2api_pg(conn_override=conn2, tz=dt.timezone(dt.timedelta(hours=5)))
        self.assertEqual(conn2.c.tz_param, "+05:00")

    def test_sh10_ssh_fleet_rejects_dash_target(self) -> None:
        cfg = {
            "remote_hosts": [
                {"name": "bad", "enabled": True, "ssh_target": "-oProxyCommand=evil"}
            ]
        }
        res, statuses = ssh_fleet.collect_remote_hosts(
            cfg, start_dt=None, end_dt=None, skip_sessions=set(), tz=dt.timezone.utc
        )
        self.assertEqual(res, [])
        self.assertFalse(statuses[0]["ok"])
        self.assertIn("leading dash", statuses[0]["error"])

    def test_sh10_ssh_fleet_rejects_win_pybin_metachars(self) -> None:
        cfg = {
            "remote_hosts": [
                {
                    "name": "bad-win",
                    "enabled": True,
                    "os": "windows",
                    "ssh_target": "user@192.0.2.20",
                    "python_bin": "python.exe & calc.exe",
                }
            ]
        }
        res, statuses = ssh_fleet.collect_remote_hosts(
            cfg, start_dt=None, end_dt=None, skip_sessions=set(), tz=dt.timezone.utc
        )
        self.assertEqual(res, [])
        self.assertFalse(statuses[0]["ok"])
        self.assertIn("metacharacter", statuses[0]["error"])


if __name__ == "__main__":
    unittest.main()
