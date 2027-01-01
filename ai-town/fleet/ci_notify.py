"""Notify the signed-in Mac user once per NAS delivery incident."""
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

STAGES = {"discovery": "发现", "auth": "授权", "build": "构建", "release": "发布",
          "sync": "同步", "deploy": "部署", "private": "私有检查"}


def notify(text):
    subprocess.run(["osascript", "-e", "on run argv", "-e",
                    'display notification (item 1 of argv) with title "AI 小镇 · NAS 持续交付"',
                    "-e", "end run", text], check=True, timeout=15)


def update(state, snapshot, now):
    if snapshot is None or not -30 <= now - snapshot["checked"] <= 240:
        missed = state.get("missed", 0) + 1
        if missed == 3:
            notify("连续三次无法读取最新状态，请检查网络和 NAS 看护服务。")
        return dict(state, missed=missed)
    # Include failures that recovered while the Mac was offline.
    records = snapshot["issues"] + [e for e in snapshot["events"] if e["failed"]]
    seen = set(state.get("seen", []))
    current = {f'{e["name"]}/{e["stage"]}/{e["at"]}': e for e in records}
    fresh = [v for key, v in current.items() if key not in seen]
    if fresh:
        stages = "、".join(sorted({STAGES[e["stage"]] for e in fresh}))
        active = len(snapshot["issues"])
        result = f"当前仍有 {active} 项异常" if active else "当前已恢复"
        notify(f"{stages}出现 {len(fresh)} 项异常，{result}。请打开内网看护查看详情。")
    return {"seen": list(current), "missed": 0, "checked": now}


def main(host, path, receipt):
    os.umask(0o077)
    state = json.loads(receipt.read_text()) if receipt.exists() else {}
    try:
        payload = subprocess.check_output(["ssh", "-T", "-oBatchMode=yes", "-oConnectTimeout=8",
                                           "-oStrictHostKeyChecking=yes", "--", host,
                                           "cat -- " + shlex.quote(path)], timeout=20)
        snapshot = json.loads(payload)
    except (OSError, ValueError, subprocess.SubprocessError):
        snapshot = None
    result = update(state, snapshot, int(time.time()))
    tmp = receipt.with_suffix(".tmp")
    tmp.write_text(json.dumps(result))
    tmp.replace(receipt)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], Path(sys.argv[3]))
