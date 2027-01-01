"""Renew a private TownWatch build on a logged-in Mac. No passwords or device discovery."""
import argparse
import datetime as dt
import hashlib
import re
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import tempfile
import time


PROJECT = Path(__file__).resolve().parent
APP = "TownWatch.app"
EXTENSION = "PlugIns/TownWatchWidget.appex"


def run(*args, timeout=60):
    return subprocess.run(args, capture_output=True, timeout=timeout, check=True).stdout


def profile(path):
    return plistlib.loads(run("security", "cms", "-D", "-i", path))


def identity(data):
    return data.get("Entitlements", {}).get("application-identifier")


def inspect_app(app, cfg):
    run("codesign", "--verify", "--strict", "--deep", app)
    expiry = []
    versions = set()
    for folder, suffix in ((app, ""), (app / EXTENSION, ".widget")):
        info = plistlib.loads((folder / "Info.plist").read_bytes())
        signed = profile(folder / "embedded.mobileprovision")
        bundle = cfg["bundle"] + suffix
        if (info["CFBundleIdentifier"] != bundle or info["TownWatchURL"] != cfg["url"]
                or identity(signed) != cfg["team"] + "." + bundle
                or not set(cfg["devices"].values()) <= set(signed.get("ProvisionedDevices", []))):
            raise ValueError("unexpected target, network configuration or profile coverage")
        versions.add(info["CFBundleVersion"])
        expiry.append(signed["ExpirationDate"].replace(tzinfo=dt.timezone.utc).timestamp())
    if len(versions) != 1:
        raise ValueError("extension and app versions differ")
    return versions.pop(), min(expiry)


def build(cfg, tmp, version):
    command = ["xcodebuild", "-project", PROJECT / "TownWatch.xcodeproj", "-scheme", "TownWatch",
               "-configuration", "Release", "-allowProvisioningUpdates", "-derivedDataPath", tmp,
               "DEVELOPMENT_TEAM=" + cfg["team"], "TOWN_BUNDLE_ID=" + cfg["bundle"],
               "TOWN_WATCH_URL=" + cfg["url"], "CURRENT_PROJECT_VERSION=" + version]
    app = Path(tmp) / "Build/Products/Release-iphoneos" / APP
    try:
        run(*command, "-destination", "generic/platform=iOS", "build", timeout=600)
        return app, inspect_app(app, cfg)
    except (subprocess.CalledProcessError, ValueError):
        # If Apple dropped a registration, only the explicitly configured devices may be registered.
        destinations = ["-allowProvisioningDeviceRegistration", "-destination-timeout", "15"]
        for device in cfg["devices"].values():
            destinations.extend(["-destination", "platform=iOS,id=" + device])
        run(*command, *destinations, "build", timeout=600)
        return app, inspect_app(app, cfg)


def refresh(cfg, root, previous):
    # Xcode reuses eligible profiles. Temporarily set aside only this app and extension.
    cache = Path(cfg["profiles"])
    backup = root / "profiles"
    backup.mkdir(exist_ok=True)
    targets = {cfg["team"] + "." + cfg["bundle"] + suffix for suffix in ("", ".widget")}
    version = str(int(time.time()))
    try:
        for path in cache.glob("*.mobileprovision"):
            try:
                signed = profile(path)
            except (subprocess.CalledProcessError, plistlib.InvalidFileException):
                continue
            if (identity(signed) in targets and cfg["team"] in signed.get("TeamIdentifier", [])
                    and signed["ExpirationDate"].replace(tzinfo=dt.timezone.utc).timestamp() > time.time()):
                path.replace(backup / path.name)
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            app, (built, expires) = build(cfg, tmp, version)
            if built != version or expires <= max(time.time(), previous):
                raise ValueError("no newer valid profile")
            app.rename(root / (version + ".app"))
            return {"version": version, "expires": expires, "installed": []}
    finally:
        for saved in backup.glob("*.mobileprovision"):
            original = cache / saved.name
            if not original.exists():
                saved.rename(original)


def install(app, device, bundle, version):
    run("xcrun", "devicectl", "device", "install", "app", "--device", device,
        "--timeout", "90", app, timeout=105)
    with tempfile.TemporaryDirectory() as folder:
        receipt = Path(folder) / "installed.json"
        run("xcrun", "devicectl", "device", "info", "apps", "--device", device,
            "--bundle-id", bundle, "--json-output", receipt, "--timeout", "30")
        apps = json.loads(receipt.read_bytes())["result"]["apps"]
        if not any(a["bundleIdentifier"] == bundle and a["bundleVersion"] == version for a in apps):
            raise ValueError("installed build not verified")


def save(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(path)


def target_id(cfg):
    devices = cfg["devices"]
    if (not isinstance(devices, dict) or not 1 <= len(devices) <= 2
            or any(not isinstance(d, str) or not re.fullmatch(r"(?:[a-f0-9]{8}-[a-f0-9]{16}|[a-f0-9]{40})", d, re.I)
                   for d in devices.values())
            or len({d.upper() for d in devices.values()}) != len(devices)):
        raise ValueError("expected one or two distinct paired device UDIDs")
    target = [cfg["team"], cfg["bundle"], cfg["url"], devices]
    return hashlib.sha256(json.dumps(target, sort_keys=True).encode()).hexdigest()


def notify(message):
    # Pass text as argv so device labels can never become AppleScript.
    run("osascript", "-e", 'on run argv', "-e",
        'display notification (item 1 of argv) with title "AI 小镇 · 小组件续签"',
        "-e", "end run", message, timeout=10)


def alert(root, issues):
    receipt = root / "last-alert.json"
    if not issues:
        receipt.unlink(missing_ok=True)
        return
    if receipt.exists() and json.loads(receipt.read_bytes()) == issues:
        return
    if "sign" in issues:
        message = "签名更新失败，请检查 Mac 上的 Xcode 登录和网络。"
    elif "check" in issues:
        message = "续签任务异常，请检查 Mac 上的自动续签状态。"
    else:
        names = "、".join(k for k in ("iPhone", "iPad") if k in issues)
        message = (names or "设备") + " 安装未完成，请解锁并连接 Mac。下次检查会重试。"
    try:
        notify(message)
    except (OSError, subprocess.SubprocessError):
        return  # No receipt: retry the notification on the next check.
    save(receipt, issues)


def check(cfg, root, force=False):
    target = target_id(cfg)
    path = root / "status.json"
    state = json.loads(path.read_bytes()) if path.exists() else {}
    if state.get("target") != target:
        state = {}
    now = int(time.time())
    errors = {}
    previous = state.get("expires", 0)
    history = state.setdefault("history", {})
    for label in state.get("installed", []):
        # Older builds used their signing start time as the build number.
        history.setdefault(label, dict(at=int(state["version"]), result="ok", expires=int(previous)))
    if force or "sign" in state.get("errors", {}) or previous <= now + cfg["lead_hours"] * 3600:
        try:
            state = dict(refresh(cfg, root, previous), target=target, history=history)
            save(path, state)
        except (OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
            errors["sign"] = type(exc).__name__
            for label in cfg["devices"]:
                history.setdefault(label, {}).update(at=now, result="sign")
    pending = set(cfg["devices"]) - set(state.get("installed", []))
    # Failed signing must not block a pending install of a still-valid cached build.
    if pending and state.get("expires", 0) > time.time():
        version = state["version"]
        app = root / (version + ".app")
        if inspect_app(app, cfg) != (version, state["expires"]):
            raise ValueError("cached build changed")
        for label in sorted(pending):
            try:
                install(app, cfg["devices"][label], cfg["bundle"], version)
            except (OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
                errors[label] = type(exc).__name__
                history.setdefault(label, {}).update(at=now, result="install")
                continue
            history[label] = dict(at=now, result="sign" if "sign" in errors else "ok",
                                  expires=int(state["expires"]))
            state["installed"].append(label)
            save(path, state)
    state.update(checked=now, errors=errors, lead=int(cfg["lead_hours"] * 3600),
                 interval=cfg.get("interval_seconds"))
    save(path, state)
    if cfg.get("notify"):
        alert(root, sorted(errors))
    if not errors and set(cfg["devices"]) <= set(state["installed"]):
        for old in root.glob("*.app"):
            if old.stem.isdecimal() and old.stem != state["version"]:
                shutil.rmtree(old)
    return int(bool(errors))


def main():
    import fcntl

    parser = argparse.ArgumentParser()
    parser.add_argument("config", type=Path)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    root = args.config.resolve().parent / "renewal"
    root.mkdir(exist_ok=True)
    with (root / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        cfg = {}
        fault = root / "check-failed"
        try:
            cfg = json.loads(args.config.read_bytes())
            if not 0 < cfg["lead_hours"] < 168:
                raise ValueError("invalid renewal window")
            result = check(cfg, root, args.force)
            fault.unlink(missing_ok=True)
            return result
        except Exception:
            fault.touch()
            if cfg.get("notify"):
                alert(root, ["check"])
            raise


if __name__ == "__main__":
    raise SystemExit(main())
