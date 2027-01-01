import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "web-console"))
import watch


class Delivery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "cicd.json"
        self.row = dict(name="PrivateRepo", discovery="local", auth="private",
                        build="failed", release="private", number=3, tag="", log="SECRET")
        self.event = dict(name="PrivateRepo", stage="build", at=117, failed=True, raw="SECRET")
        self.data = dict(checked=120, health={"sync":"ok", "raw":"SECRET"},
                         rows=[self.row], issues=[self.event], events=[self.event])

    def read(self, detail=False, now=130):
        self.path.write_text(json.dumps(self.data))
        return watch.delivery(self.path, now, detail)

    def test_public_counts_only(self):
        data = self.read()
        self.assertEqual((data["total"], data["failed"], data["private"]), (1, 1, 1))
        self.assertNotIn("PrivateRepo", json.dumps(data))
        self.assertNotIn("SECRET", json.dumps(data))

    def test_private_projection(self):
        data = self.read(True)
        self.assertEqual(data["rows"][0]["name"], "PrivateRepo")
        self.assertEqual(data["events"][0]["stage"], "build")
        self.assertNotIn("SECRET", json.dumps(data))

    def test_stale_and_clock_skew(self):
        for now in [0, 5000]:
            self.assertTrue(self.read(now=now)["stale"])
        self.assertFalse(self.read()["stale"])

    def test_missing_and_broken(self):
        self.assertIsNone(watch.delivery(self.path, 130, True))
        for invalid in [{}, None, [1], dict(self.data, rows=[dict(self.row, build="raw log")])]:
            self.data = invalid
            self.assertTrue(self.read(True)["stale"])

    def test_package_has_its_own_status(self):
        self.row.update(build="ok", package="failed", packageNumber=5)
        self.assertEqual(self.read()["failed"], 1)
        self.assertEqual(self.read(True)["rows"][0]["packageNumber"], 5)
        self.row.update(package="running")
        self.assertEqual(self.read()["running"], 1)

    def test_counts_are_per_project(self):
        self.row.update(auth="missing", release="blocked")
        self.assertEqual(self.read()["failed"], 1)


class Notifications(unittest.TestCase):
    def test_failure_recovery_recurrence_and_retry(self):
        from unittest.mock import patch
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "fleet"))
        import ci_notify
        event = dict(name="PrivateRepo", at=100, stage="build", failed=True)
        data = dict(checked=100, events=[event], issues=[event])
        with patch.object(ci_notify, "notify") as notify:
            state = ci_notify.update({}, data, 101)
            self.assertEqual(notify.call_count, 1)
            self.assertNotIn("PrivateRepo", str(notify.call_args))
            data["issues"] = []
            state = ci_notify.update(state, data, 102)
            self.assertEqual(notify.call_count, 1)
            data["events"].append(dict(event, at=103))
            notify.side_effect = OSError()
            with self.assertRaises(OSError):
                ci_notify.update(state, data, 104)
            notify.side_effect = None
            state = ci_notify.update(state, data, 105)
            self.assertEqual(notify.call_count, 3)
            self.assertIn("已恢复", str(notify.call_args))
            for _ in range(5):
                state = ci_notify.update(state, None, 106)
            self.assertEqual(notify.call_count, 4)
            self.assertEqual(ci_notify.update(state, data, 107)["missed"], 0)
