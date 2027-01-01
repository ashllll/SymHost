import datetime as dt
import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


source = Path(__file__).resolve().parents[1] / "ios/WatchHome/renew.py"
spec = importlib.util.spec_from_file_location("town_renew", source)
renew = importlib.util.module_from_spec(spec)
spec.loader.exec_module(renew)


class RenewalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "status.json"
        self.cfg = dict(devices={"tablet": "A"*40, "phone": "B"*40}, bundle="com.example.app",
                        team="EXAMPLE", url="https://example.com", lead_hours=72, profiles=str(self.root / "cache"))
        clock = patch.object(renew.time, "time", return_value=1000)
        clock.start()
        self.addCleanup(clock.stop)
        self.new = dict(version="101", expires=1000 + 7 * 86400, installed=[])

    def test_retry_only_offline_device(self):
        with patch.object(renew, "refresh", return_value=self.new) as build, \
             patch.object(renew, "inspect_app", return_value=("101", self.new["expires"])), \
             patch.object(renew, "install", side_effect=[subprocess.TimeoutExpired("install", 1), None, None]) as install:
            self.assertEqual(renew.check(self.cfg, self.root), 1)
            self.assertEqual(json.loads(self.state.read_text())["installed"], ["tablet"])
            self.assertEqual(renew.check(self.cfg, self.root), 0)
            self.assertEqual(renew.check(self.cfg, self.root), 0)
            self.assertEqual([c.args[1] for c in install.call_args_list], ["B"*40, "A"*40, "B"*40])
            build.assert_called_once()
            self.assertEqual(json.loads(self.state.read_text())["errors"], {})

    def test_boundary_and_sign_failure_keep_previous(self):
        deadline = 1000 + self.cfg["lead_hours"] * 3600
        renew.save(self.state, dict(version="100", expires=deadline + 1, installed=["phone", "tablet"],
                                    target=renew.target_id(self.cfg)))
        with patch.object(renew, "refresh", side_effect=ValueError("unchanged expiry")) as refresh:
            self.assertEqual(renew.check(self.cfg, self.root), 0)
            refresh.assert_not_called()
            with patch.object(renew.time, "time", return_value=1001):
                self.assertEqual(renew.check(self.cfg, self.root), 1)
            refresh.assert_called_once()
            self.assertEqual(json.loads(self.state.read_text())["version"], "100")

    def test_profile_scope_and_restore_on_failure(self):
        cache = Path(self.cfg["profiles"])
        cache.mkdir()
        target = cache / "app.mobileprovision"
        other = cache / "other.mobileprovision"
        for path in (target, other):
            path.write_bytes(b"original")
        def profile(path):
            name = "EXAMPLE.com.example.app" if path == target else "EXAMPLE.com.example.other"
            return {"Entitlements":{"application-identifier":name}, "TeamIdentifier":["EXAMPLE"],
                    "ExpirationDate":dt.datetime.fromtimestamp(2000, dt.timezone.utc)}
        def build(*args, **kwargs):
            self.assertFalse(target.exists())
            self.assertTrue(other.exists())
            raise subprocess.TimeoutExpired("build", 5)
        with patch.object(renew, "profile", side_effect=profile), patch.object(renew, "run", side_effect=build):
            self.assertRaises(subprocess.TimeoutExpired, renew.refresh, self.cfg, self.root, 0)
        for path in (target, other):
            self.assertEqual(path.read_bytes(), b"original")

    def test_wrong_device_receipt_is_not_success(self):
        def command(*args, **kwargs):
            if "--json-output" in args:
                path = args[args.index("--json-output") + 1]
                path.write_text(json.dumps({"result":{"apps":[{"bundleIdentifier":self.cfg["bundle"],
                                                               "bundleVersion":"100"}]}}))
        with patch.object(renew, "run", side_effect=command):
            self.assertRaises(ValueError, renew.install, self.root, "B", self.cfg["bundle"], "101")

    def test_registration_fallback_only_pinned_devices(self):
        with patch.object(renew, "run", side_effect=[subprocess.CalledProcessError(1, "build"), None]) as run, \
             patch.object(renew, "inspect_app", return_value=("101", 2000)):
            renew.build(self.cfg, self.root, "101")
        first, second = run.call_args_list
        self.assertNotIn("-allowProvisioningDeviceRegistration", first.args)
        self.assertIn("-allowProvisioningDeviceRegistration", second.args)
        self.assertEqual({s for s in second.args if str(s).startswith("platform=")},
                         {"platform=iOS,id=" + k*40 for k in "AB"})

    def test_unchanged_expiry_does_not_replace_good_build(self):
        with patch.object(renew, "build", return_value=(self.root, ("1000", 2000))):
            self.assertRaises(ValueError, renew.refresh, self.cfg, self.root, 2000)
        self.assertFalse((self.root / "1000.app").exists())

    def test_invalid_device_sets_never_sign(self):
        for devices in ({}, {k:k*40 for k in "ABC"}, {"x": "A"*40, "y": "a"*40},
                        {"x": ""}, {"x": " "}, {"x": None}, ["a"]):
            with self.subTest(devices=devices), patch.object(renew, "refresh") as refresh:
                with self.assertRaises(ValueError):
                    renew.check({**self.cfg, "devices":devices}, self.root)
                refresh.assert_not_called()
                self.assertFalse(self.state.exists())

    def test_same_label_new_device_rejects_old_receipt(self):
        renew.save(self.state, {**self.new, "installed":["phone","tablet"], "target":renew.target_id(self.cfg)})
        self.cfg["devices"]["phone"] = "C"*40
        with patch.object(renew, "refresh", side_effect=ValueError("offline")) as build:
            self.assertEqual(renew.check(self.cfg, self.root), 1)
            build.assert_called_once()
            self.assertFalse(json.loads(self.state.read_text()).get("installed"))
