import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "web-console"), str(ROOT / "fleet")]
import watch
import edge_sync


class WatchTests(unittest.TestCase):
    @patch.dict(os.environ, {"AITOWN_WATCH_SUBNETS":"192.0.2.0/24", "AITOWN_WATCH_HOSTS":"town.example.com"})
    def test_guest_boundary(self):
        headers = {"Host":"town.example.com"}
        self.assertTrue(watch.allowed(headers, "192.0.2.23"))
        for ip in ("198.51.100.1", "127.0.0.1", "bad"):
            self.assertFalse(watch.allowed(headers, ip))
        for key in ("X-Forwarded-For", "Via", "Forwarded", "CF-Ray", "Host", "Origin"):
            self.assertFalse(watch.allowed({**headers, key:"other.example.com"}, "192.0.2.23"))
        with patch.dict(os.environ, {"AITOWN_WATCH_SUBNETS":""}):
            self.assertFalse(watch.allowed(headers, "192.0.2.23"))

    def test_history_and_redaction(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "history.json"
            board = watch.Board(path)
            svc = {"id":"demo","name":"Demo","node":"server","scheme":"http","port":80,"path":"/?token=SECRET"}
            status = {"ok":True,"ms":7,"detail":"SECRET"}
            data = {"ok":True,"checked_at":time.time(),"config":{"services":[svc],"nodes":{"server":{"lan":"example.com"}}},"status":{"demo":status}}
            board.update(data)
            self.assertEqual(board.events, [])
            status["ok"] = False
            board.update(data)
            board.update(data)
            self.assertEqual(len(board.events), 1)
            board = watch.Board(path)
            status["ok"] = True
            board.update(data)
            self.assertEqual([x["ok"] for x in board.events], [True, False])
            self.assertNotIn("SECRET", json.dumps(board.public()))
            data["stale"] = True
            with self.assertRaises(ValueError):
                board.update(data)

    def test_private_fields_never_forwarded(self):
        node = {"kind":"gpu","name":"SECRET","last_seen":time.time(),"snapshot":{
            "watch":{"agents":["codex","SECRET"],"automation":2,"prompt":"SECRET","bots":-2,"revision":"SECRET"}}}
        clean = watch.machine(node)
        self.assertNotIn("SECRET", json.dumps(clean))
        self.assertEqual(clean["agents"], ["codex"])
        self.assertIsNone(clean["bots"])

    def test_orca_missing(self):
        with patch.object(edge_sync.shutil, "which", return_value=None):
            self.assertNotIn("automation", edge_sync.watch_snapshot())

    @patch.dict(os.environ, {"AITOWN_WATCH_SUBNETS":"192.0.2.0/24", "AITOWN_WATCH_HOSTS":"town.example.com"})
    def test_forwarding_markers(self):
        from email.message import Message
        for key in ("X-Forwarded-Host", "x-FORWARDED-proto", "X-Forwarded-Port", "Via", "X-Real-IP"):
            headers = Message()
            headers["Host"] = "town.example.com"
            headers[key] = ""
            self.assertFalse(watch.allowed(headers, "192.0.2.2"))
            headers[key] = "other.example.com"
            self.assertFalse(watch.allowed(headers, "192.0.2.2"))

    def test_retention_when_offline(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "history.json"
            path.write_text(json.dumps({"previous":{}, "events":[{"at":int(time.time())-8*86400}]}))
            board = watch.Board(path)
            self.assertEqual(board.public()["events"], [])
            self.assertEqual(json.loads(path.read_bytes())["events"], [])
            board.events = [{"at":int(time.time())}]
            with patch.object(watch.time, "time", return_value=time.time()+8*86400):
                self.assertEqual(board.public()["events"], [])

    def test_invalid_optional_sources(self):
        with patch.object(Path, "read_bytes", return_value=b'{"lastSyncHealth":{"ts":null}}'), \
             patch.object(edge_sync.shutil, "which", return_value="orca"), \
             patch.object(edge_sync.subprocess, "check_output", return_value=b'{"result":{"agents":[null]}}'):
            data = edge_sync.watch_snapshot()
            self.assertFalse({"synced","agents","active"} & data.keys())

    def test_monitor_recovers(self):
        with patch.object(edge_sync, "watch_snapshot", side_effect=[ValueError(), {"bots":3}]), \
             patch.object(edge_sync, "_watch", {}):
            edge_sync._sample_watch()
            self.assertEqual(edge_sync._watch, {})
            edge_sync._sample_watch()
            self.assertEqual(edge_sync._watch, {"bots":3})

    def test_nas_projection(self):
        sample = {"time": 100, "cpu": 0, "mem_total": 100, "mem_used": 20, "uptime": 400,
                  "vols": [{"mount": p, "used": 10, "total": 100} for p in ("/", "/example-a", "/example-b")],
                  "disks": [{"model": "PRIVATE"}]}
        public = watch.nas_summary(sample)
        self.assertEqual((public["used"], public["total"], public["volumes"]), (20, 200, 2))
        self.assertEqual(public["cpu"], 0)
        self.assertNotIn("PRIVATE", json.dumps(public))
        self.assertIsNone(watch.nas_summary(None)["seen"])
        self.assertIsNone(watch.nas_summary({"vols": []})["used"])

    def session_file(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        return Path(folder.name) / "sessions"

    def test_viewer_persistence_rotation_logout(self):
        import hashlib
        import secrets
        key = secrets.token_urlsafe()
        path_on_disk = self.session_file()
        digest = hashlib.sha256(key.encode()).hexdigest()
        access = watch.Viewers(digest, path_on_disk)
        self.assertIsNone(watch.Viewers("", path_on_disk).login(key))
        self.assertIsNone(access.login("bad"))
        token = access.login(key)
        self.assertTrue(token and token != key)
        for path in ("/api/live", "/api/session-preview", "/api/projects", "/api/town"):
            self.assertTrue(access.permits(token, path))
        for path in ("/api/edge/heartbeat", "/api/hub/recall/pull", "/api/hub/pause", "/api/edge/mirror-manifest"):
            self.assertFalse(access.permits(token, path))
        second = access.login(key)
        for secret in (token, second, key, digest):
            self.assertNotIn(secret, path_on_disk.read_text())
        if os.name == "posix":
            self.assertEqual(path_on_disk.stat().st_mode & 0o777, 0o600)
        self.assertFalse(watch.Viewers(secrets.token_hex(32), path_on_disk).permits(token, "/api/live"))
        access = watch.Viewers(digest, path_on_disk)
        self.assertTrue(access.permits(token, "/api/live"))
        access.logout(token)
        access = watch.Viewers(digest, path_on_disk)
        self.assertFalse(access.permits(token, "/api/live"))
        self.assertTrue(access.permits(second, "/api/live"))
        path_on_disk.write_text("invalid")
        self.assertFalse(watch.Viewers(digest, path_on_disk).permits(second, "/api/live"))

    def test_widget_counts_only(self):
        board = dict(now=500, ttl=300, machines=[{"seen":200}, {"seen":199}],
                     nas=[{"seen":440}, {"seen":None}], checked=499, stale=False,
                     services=[{"name":"PRIVATE", "ok":v} for v in (False, True, None)])
        self.assertEqual(watch.summary(board), dict(checked=499, stale=False, online=2,
                         devices=4, services=3, healthy=1, failed=1))

    def test_http_viewer_boundaries(self):
        import hashlib
        import http.client
        import secrets
        import threading
        from http.server import ThreadingHTTPServer
        import server

        key = secrets.token_urlsafe()
        viewer = watch.Viewers(hashlib.sha256(key.encode()).hexdigest(), self.session_file())
        with ThreadingHTTPServer(("localhost", 0), server.Handler) as httpd, \
             patch.object(server, "EDGE_TOKEN", secrets.token_urlsafe()), \
             patch.object(server, "VIEWERS", viewer), patch.object(server, "WATCH_URL", "configured"), \
             patch.dict(os.environ, {"AITOWN_VIEW_AUTO":"0", "AITOWN_VIEW_HOSTS":"localhost",
                                     "AITOWN_VIEW_SUBNETS":httpd.server_address[0]+"/32"}):
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                def call(method, path, session="", body=None, **headers):
                    conn = http.client.HTTPConnection("localhost", httpd.server_port, timeout=3)
                    try:
                        conn.request(method, path, json.dumps(body or {}), {
                            "Content-Type":"application/json", "X-Town-View":session,
                            "Origin":f"http://localhost:{httpd.server_port}", **headers})
                        response = conn.getresponse()
                        return response.status, json.loads(response.read())
                    finally:
                        conn.close()
                for headers in ({"Sec-Fetch-Site":"cross-site"}, {"Origin":"null"}, {"Via":"proxy"}, {"Origin":"https://example.com"}):
                    self.assertEqual(call("POST", "/api/view/login", body={"key":key}, **headers)[0], 403)
                local = {"X-Town-Local":"1"}
                details = {"X-Town-CI":"1"}
                with patch.object(watch, "delivery", side_effect=lambda path, now, detail: {"details": detail}):
                    self.assertFalse(call("GET", "/api/watch")[1]["delivery"]["details"])
                    self.assertEqual(call("GET", "/api/watch", **details)[0], 403)
                    self.assertNotIn("delivery", call("GET", "/api/watch/summary", **details)[1])
                    with patch.dict(os.environ, {"AITOWN_VIEW_AUTO":"1"}):
                        self.assertTrue(call("GET", "/api/watch", **local, **details)[1]["delivery"]["details"])
                        self.assertEqual(call("GET", "/api/watch", **local, **details,
                                              **{"Sec-Fetch-Site":"cross-site"})[0], 403)
                self.assertEqual(call("GET", "/api/live", **local)[0], 403)
                with patch.dict(os.environ, {"AITOWN_VIEW_AUTO":"1"}):
                    self.assertEqual(call("GET", "/api/live")[0], 403)
                    self.assertEqual(call("GET", "/api/live", **local)[0], 200)
                    for extra in ({"Origin":"null"}, {"Origin":"https://example.com"}, {"Via":"proxy"},
                                  {"X-Forwarded-For":"192.0.2.12"}, {"Sec-Fetch-Site":"cross-site"}):
                        self.assertEqual(call("GET", "/api/live", **local, **extra)[0], 403)
                    for field in ("AITOWN_VIEW_SUBNETS", "AITOWN_VIEW_HOSTS"):
                        with patch.dict(os.environ, {field:""}):
                            self.assertEqual(call("GET", "/api/live", **local)[0], 403)
                    for path in ("/api/hub/recall/pull", "/api/edge/mirror-manifest", "/api/other"):
                        self.assertEqual(call("GET", path, **local)[0], 403)
                    self.assertEqual(call("POST", "/api/hub/pause", **local)[0], 403)
                    self.assertFalse(viewer.sessions)
                status, result = call("POST", "/api/view/login", body={"key":key})
                self.assertEqual(status, 200)
                token = result["session"]
                self.assertEqual(call("GET", "/api/live", token)[0], 200)
                self.assertEqual(call("GET", "/api/live", token, **{"Sec-Fetch-Site":"cross-site"})[0], 403)
                self.assertEqual(call("POST", "/api/hub/pause", token)[0], 403)
                self.assertEqual(call("GET", "/api/hub/recall/pull", token)[0], 403)
                self.assertEqual(call("POST", "/api/view/logout", token)[0], 200)
                self.assertEqual(call("GET", "/api/live", token)[0], 403)
            finally:
                httpd.shutdown()
                thread.join()

    def test_bind_mount_order_and_unavailable_filesystems(self):
        import nas_live
        from types import SimpleNamespace
        label = "/volume" + str(42)
        rows = ["disk 120 20 100 17% /app", f"disk 120 20 100 17% {label}", "ghost - - - - /"]
        def df(args, **kwargs):
            self.assertIn("-a", args)
            return SimpleNamespace(stdout="Filesystem Total Used Free Pct Mounted\n" + "\n".join(rows))
        with patch.object(nas_live.subprocess, "run", side_effect=df):
            for _ in range(len(rows)):
                self.assertEqual(list(nas_live.volume_rows()), [(0, label, "disk", 120, 20, 100)])
                rows.append(rows.pop(0))

    def test_optional_storage_failures(self):
        import nas_live
        import subprocess
        with patch.object(nas_live.subprocess, "run", side_effect=subprocess.TimeoutExpired("df", 5)):
            self.assertEqual(list(nas_live.volume_rows()), [])

    def test_unreadable_sessions_fail_closed(self):
        import secrets
        path = self.session_file()
        path.mkdir()
        self.assertFalse(watch.Viewers("", path).permits("unknown", "/api/live"))
        self.assertFalse(watch.Viewers(secrets.token_hex(32), path).digest)

    def test_local_bot_and_dispatch_counts(self):
        rows = [{"status": status} for status in ("dispatch_failed", "failed", "skipped_precheck", "running", "completed")]
        data = {"runs": rows, "bots": [{"name": "local"}, {"name": "remote", "server":{"on":"other"}}]}
        with patch.object(Path, "read_bytes", side_effect=FileNotFoundError), \
             patch.object(edge_sync.shutil, "which", return_value="orca"), \
             patch.object(edge_sync.subprocess, "check_output", return_value=json.dumps({"result":data}).encode()):
            info = edge_sync.watch_snapshot()
            self.assertEqual((info["bots"], info["failed"], info["runs"]), (1, 2, 5))

    @unittest.skipUnless(os.name == "posix", "POSIX permissions")
    def test_session_mode_on_permissive_mount(self):
        import hashlib
        import secrets
        create = tempfile.NamedTemporaryFile
        def permissive_file(**kwargs):
            f = create(**kwargs)
            os.fchmod(f.fileno(), 0o755)
            return f
        key = secrets.token_urlsafe()
        path = self.session_file()
        access = watch.Viewers(hashlib.sha256(key.encode()).hexdigest(), path)
        with patch.object(tempfile, "NamedTemporaryFile", side_effect=permissive_file):
            session = access.login(key)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            access.logout(session)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_renewal_projection_and_schedule(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "status.json"
            report = dict(checked=1000, interval=100, lead=300, target="SECRET", errors={"iPad":"SECRET"},
                          history={"iPhone":dict(at=600, result="ok", expires=1551, detail="SECRET"),
                                   "iPad":dict(at=800, result="install", expires=1100),
                                   "SECRET":dict(at=1, result="ok")})
            path.write_text(json.dumps(report))
            with patch.dict(os.environ, {"SYMHOST_RENEW_STATUS":str(path)}), \
                 patch.object(edge_sync.shutil, "which", return_value=None):
                sample = edge_sync.watch_snapshot()["renewal"]
                self.assertNotIn("SECRET", json.dumps(sample))
                sample["history"]["iPhone"]["private"] = "SECRET"
                node = {"kind":"mac", "last_seen":1000, "snapshot":{"watch":{"renewal":sample}}}
                clean = watch.machine(node)["renewal"]
                self.assertNotIn("SECRET", json.dumps(clean))
                self.assertEqual(clean["devices"]["iPhone"]["next"], 1300)
                self.assertEqual(clean["devices"]["iPad"]["next"], 1100)
                self.assertEqual(clean["devices"]["iPad"]["expires"], 1100)
                node["kind"] = "windows"
                self.assertFalse(watch.machine(node).get("renewal"))
                path.write_text("broken")
                self.assertTrue(edge_sync.watch_snapshot()["renewal"]["fault"])

    def test_renewal_does_not_trust_heartbeat_fields(self):
        for val in (None, "SECRET", [], {"history":[]}, {"checked":1, "interval":0, "lead":-1},
                    {"history":{"iPad":{"result":"SECRET", "at":True, "expires":"SECRET"}}}):
            node = {"kind":"mac", "last_seen":42, "snapshot":{"watch":{"renewal":val}}}
            self.assertNotIn("SECRET", json.dumps(watch.machine(node)))
