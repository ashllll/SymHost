#!/usr/bin/env python3
"""在 NAS 本机或通过 SSH 只读采集（ssh nas-host python3 - < nas_live.py）：
每块盘的容量、型号、所属阵列和卷、1 秒内的读写速度；卷的 df（按 st_dev/设备源去重，兼容容器无 /dev/dm-* 环境）；CPU、内存、网络。输出 JSON。"""
import json, os, re, subprocess, time

SKIP = re.compile(r"^(loop|ram|zram|md|dm-|synoboot|nbd|isd|sr)")


def read(p, d=""):
    try:
        with open(p) as f:
            return f.read()
    except OSError:
        return d


def diskstats():
    out = {}
    for line in read("/proc/diskstats").splitlines():
        p = line.split()
        if len(p) >= 14:
            out[p[2]] = (int(p[5]), int(p[9]))
    return out


def cpu():
    lines = read("/proc/stat").splitlines()
    if not lines:
        return 0, 0
    p = list(map(int, lines[0].split()[1:]))
    return sum(p), p[3] + (p[4] if len(p) > 4 else 0)


def net():
    rx = tx = 0
    for line in read("/proc/net/dev").splitlines()[2:]:
        name, rest = line.split(":", 1)
        name = name.strip()
        if name == "lo" or name.startswith(("docker", "veth", "br-", "ovs", "tun")):
            continue
        v = rest.split()
        rx += int(v[0])
        tx += int(v[8])
    return rx, tx


def slaves(dev):
    """dm / md 设备一路往下找到物理盘。"""
    out = set()
    sd = f"/sys/class/block/{dev}/slaves"
    if not os.path.isdir(sd):
        base = re.sub(r"p?\d+$", "", dev) if not dev.startswith("nvme") else re.sub(r"p\d+$", "", dev)
        return {base}
    for s in os.listdir(sd):
        out |= slaves(s)
    return out


def md_level(dev):
    return read(f"/sys/block/{dev}/md/level").strip()


def find_md(dev):
    sd = f"/sys/class/block/{dev}/slaves"
    if dev.startswith("md"):
        return dev
    if os.path.isdir(sd):
        for s in os.listdir(sd):
            m = find_md(s)
            if m:
                return m
    return None


def _bind_placeholder_mounts() -> set[str]:
    """Identify bind-mounted placeholder directories (e.g. missing /volN auto-created on host rootfs by Docker).

    In /proc/self/mountinfo, a genuine storage volume mounted at /volN has mount_root == '/' (or btrfs '/@...'),
    whereas a bind mount of an auto-created '/volN' directory on the host rootfs has mount_root == '/volN'.
    """
    placeholders: set[str] = set()
    for line in read("/proc/self/mountinfo").splitlines():
        parts = line.split()
        if len(parts) >= 5:
            mnt_root, mnt_pt = parts[3], parts[4]
            if mnt_pt != "/" and mnt_root == mnt_pt and re.match(r"^/(volume\d+|vol\d+)$", mnt_pt):
                placeholders.add(mnt_pt)
    return placeholders


def volume_rows():
    # GNU df otherwise hides some bind targets when the same disk also hosts the app.
    try:
        lines = subprocess.run(["df", "-a", "-B1", "-P"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return
    for line in lines.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 6 or not re.fullmatch(r"/(?:volume|vol)\d+|/", parts[5]):
            continue
        try:
            total, used, avail = map(int, parts[1:4])
        except ValueError:  # Inaccessible or pseudo filesystems report dashes.
            continue
        mnt = parts[5]
        yield (0 if mnt != "/" else 1, mnt, parts[0], total, used, avail)


def main() -> None:
    d1, c1, n1, t1 = diskstats(), cpu(), net(), time.time()
    time.sleep(1)
    d2, c2, n2, t2 = diskstats(), cpu(), net(), time.time()
    dt = max(0.001, t2 - t1)

    disks = []
    block_names = sorted(os.listdir("/sys/block")) if os.path.isdir("/sys/block") else []
    for name in block_names:
        if SKIP.match(name):
            continue
        size = int(read(f"/sys/block/{name}/size", "0") or 0) * 512
        if size < 8e9:
            continue
        r = (d2.get(name, (0, 0))[0] - d1.get(name, (0, 0))[0]) * 512 / dt
        w = (d2.get(name, (0, 0))[1] - d1.get(name, (0, 0))[1]) * 512 / dt
        disks.append(
            {
                "dev": name,
                "size": size,
                "model": read(f"/sys/block/{name}/device/model").strip(),
                "ssd": read(f"/sys/block/{name}/queue/rotational").strip() == "0",
                "read": int(r),
                "write": int(w),
            }
        )

    dm_map = {}
    devno_map = {}
    for d in block_names:
        dev_num = read(f"/sys/block/{d}/dev").strip()
        if dev_num:
            devno_map[dev_num] = d
        if d.startswith("dm-"):
            dm_name = read(f"/sys/block/{d}/dm/name").strip()
            if dm_name:
                dm_map[dm_name] = d

    vols = []
    seen_vol_keys = set()
    placeholder_mounts = _bind_placeholder_mounts()
    # Process real /volN /volumeN mounts before '/' so container rootfs overlay doesn't shadow host volumes,
    # and skip bind-mounted placeholder folders whose st_dev duplicates an existing mount or host rootfs.
    root_st_dev = None
    try:
        root_st_dev = os.stat("/").st_dev
    except OSError:
        pass
    for _, mnt, src, total, used, avail in sorted(volume_rows()):
        if mnt in placeholder_mounts:
            continue
        if total <= 0:
            continue
        st_dev = None
        try:
            st_m = os.stat(mnt)
            st_dev = st_m.st_dev
        except OSError:
            pass
        if mnt != "/" and root_st_dev is not None and st_dev == root_st_dev and src in ("overlay", "rootfs"):
            continue
        dedup_k = st_dev if st_dev is not None else src
        if dedup_k in seen_vol_keys:
            continue
        seen_vol_keys.add(dedup_k)

        raw_base = os.path.basename(src) if src.startswith("/dev/") else ""
        real_base = os.path.basename(os.path.realpath(src)) if src.startswith("/dev/") else ""
        dev = dm_map.get(raw_base) or dm_map.get(real_base) or real_base or raw_base
        if (not dev or not os.path.exists(f"/sys/class/block/{dev}")) and st_dev is not None:
            maj, minr = os.major(st_dev), os.minor(st_dev)
            dev = devno_map.get(f"{maj}:{minr}", dev)
        phys = sorted(slaves(dev)) if dev and os.path.exists(f"/sys/class/block/{dev}") else []
        md = find_md(dev) if dev else None
        vols.append(
            {
                "mount": mnt,
                "total": total,
                "used": used,
                "avail": avail,
                "disks": phys,
                "raid": md_level(md) if md else ("" if dev.startswith(("nvme", "sd")) else ""),
                "md": md,
            }
        )

    mem = {k: int(v.split()[0]) * 1024 for k, v in (l.split(":", 1) for l in read("/proc/meminfo").splitlines() if ":" in l)}
    ct, ci = c2[0] - c1[0], c2[1] - c1[1]
    print(
        json.dumps(
            {
                "time": int(t2),
                "disks": disks,
                "vols": vols,
                "cpu": round(100 * (1 - ci / ct), 1) if ct else None,
                "cores": os.cpu_count(),
                "mem_total": mem.get("MemTotal"),
                "mem_used": mem.get("MemTotal", 0) - mem.get("MemAvailable", 0),
                "net_rx": int((n2[0] - n1[0]) / dt),
                "net_tx": int((n2[1] - n1[1]) / dt),
                "load": read("/proc/loadavg").split()[:3],
                "uptime": int(float(read("/proc/uptime", "0").split()[0])),
            }
        )
    )


if __name__ == "__main__":
    main()
