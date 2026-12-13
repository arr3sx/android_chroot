#!/usr/bin/env python3
import argparse
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

LAUNCHER_SCRIPT = r"""#!/system/bin/sh
umask 022
SCRIPT_NAME="${0##*/}"
BASE_DIR="/data/local/chroot"

case "$SCRIPT_NAME" in
    android_chroot_*)
        DISTRO="${SCRIPT_NAME#android_chroot_}"
        ;;
    *)
        DISTRO="$1"
        ;;
esac

if [ -z "$DISTRO" ]; then
    echo "Usage: android_chroot <distro>  (or android_chroot_<distro>)"
    echo "Installed environments in ${BASE_DIR}:"
    if [ -d "$BASE_DIR" ] && [ -n "$(ls -A "$BASE_DIR" 2>/dev/null)" ]; then
        ls -1 "$BASE_DIR" | sed 's/^/  - /'
    else
        echo "  (none)"
    fi
    exit 1
fi

ROOTFS="${BASE_DIR}/${DISTRO}"

if [ ! -d "$ROOTFS/bin" ] && [ ! -d "$ROOTFS/usr/bin" ]; then
    echo "[-] Error: Rootfs not found at $ROOTFS"
    echo "Installed environments:"
    ls -1 "$BASE_DIR" 2>/dev/null | sed 's/^/  - /' || echo "  (none)"
    exit 1
fi

# 1. Escalate to root with Android network groups (3003=AID_INET, 3004=AID_NET_RAW)
if [ "$(id -u 2>/dev/null)" -ne 0 ]; then
    if su -G 3003 -G 3004 0 -c "true" >/dev/null 2>&1; then
        exec su -G 3003 -G 3004 0 -c "exec \"$0\" $*"
    elif command -v su >/dev/null 2>&1; then
        exec su -c "exec \"$0\" $*"
    else
        echo "[-] Error: Failed to acquire root privileges."
        exit 1
    fi
fi

# 2. Ensure 3003 (inet) group is active if su -G is supported
case " $(id -G 2>/dev/null) " in
    *" 3003 "*) ;;
    *)
        if su -G 3003 -G 3004 0 -c "true" >/dev/null 2>&1; then
            exec su -G 3003 -G 3004 0 -c "exec \"$0\" $*"
        fi
        ;;
esac

is_mounted() {
    grep -qs " $1 " /proc/mounts
}

# Self-bind ROOTFS so statvfs()/df inside chroot resolves a valid mount point (fixes pacman CheckSpace)
is_mounted "$ROOTFS" || mount --bind "$ROOTFS" "$ROOTFS"
# Isolate guest submounts before binding /dev: devpts must not propagate to Android.
mount -o private none "$ROOTFS" || exit 1

mkdir -p \
    "$ROOTFS/dev" \
    "$ROOTFS/proc" \
    "$ROOTFS/sys" \
    "$ROOTFS/tmp" \
    "$ROOTFS/run" \
    "$ROOTFS/etc"

chmod 1777 "$ROOTFS/tmp" 2>/dev/null

is_mounted "$ROOTFS/proc" || mount -t proc proc "$ROOTFS/proc"
is_mounted "$ROOTFS/sys" || mount -t sysfs sys "$ROOTFS/sys"

# Use non-recursive bind for /dev so host /dev/pts is never shared or unmounted
is_mounted "$ROOTFS/dev" || mount -o bind /dev "$ROOTFS/dev"
mount -o rslave none "$ROOTFS/dev" || exit 1

mkdir -p "$ROOTFS/dev/pts" "$ROOTFS/dev/shm"
if ! is_mounted "$ROOTFS/dev/pts"; then
    mount -t devpts devpts "$ROOTFS/dev/pts" -o newinstance,gid=5,mode=620,ptmxmode=0666 2>/dev/null || \
    mount -t devpts devpts "$ROOTFS/dev/pts" -o gid=5,mode=620
fi
is_mounted "$ROOTFS/dev/shm" || mount -t tmpfs -o rw,nosuid,nodev,mode=1777 tmpfs "$ROOTFS/dev/shm"

# Bind DRM/KMS and input devices if available
if [ -d /dev/dri ] && ! is_mounted "$ROOTFS/dev/dri"; then
    mkdir -p "$ROOTFS/dev/dri"
    mount -o bind /dev/dri "$ROOTFS/dev/dri"
fi

if [ -d /dev/input ] && ! is_mounted "$ROOTFS/dev/input"; then
    mkdir -p "$ROOTFS/dev/input"
    mount -o bind /dev/input "$ROOTFS/dev/input"
fi

# Configure clean DNS and loopback networking
rm -f "$ROOTFS/etc/hosts" "$ROOTFS/etc/resolv.conf"
printf "127.0.0.1 localhost\n" > "$ROOTFS/etc/hosts"
printf "nameserver 1.1.1.1\nnameserver 8.8.8.8\n" > "$ROOTFS/etc/resolv.conf"
chmod 0644 "$ROOTFS/etc/hosts" "$ROOTFS/etc/resolv.conf"

# Apply APT sandbox workarounds on Debian/Ubuntu-based rootfs
if [ -d "$ROOTFS/etc/apt" ]; then
    mkdir -p "$ROOTFS/etc/apt/apt.conf.d"
    printf 'APT::Sandbox::User "root";\n' > "$ROOTFS/etc/apt/apt.conf.d/01-android-nosandbox"
    printf 'Acquire::ForceIPv4 "true";\n' > "$ROOTFS/etc/apt/apt.conf.d/99force-ipv4"
fi

# Disable CheckSpace & Landlock/alpm user sandbox and initialize keyring on Arch-based rootfs
if [ -f "$ROOTFS/etc/pacman.conf" ]; then
    sed -i 's/^CheckSpace/#CheckSpace/' "$ROOTFS/etc/pacman.conf" 2>/dev/null || true
    if grep -q "^#DisableSandbox" "$ROOTFS/etc/pacman.conf"; then
        sed -i 's/^#DisableSandbox/DisableSandbox/' "$ROOTFS/etc/pacman.conf"
    elif ! grep -q "^DisableSandbox" "$ROOTFS/etc/pacman.conf"; then
        sed -i '/^\[options\]/a DisableSandbox' "$ROOTFS/etc/pacman.conf"
    fi
    if [ ! -d "$ROOTFS/etc/pacman.d/gnupg" ]; then
        echo "[*] Initializing Arch Linux pacman keyring (first boot)..."
        chroot "$ROOTFS" /usr/bin/env -i PATH=/bin:/usr/bin:/sbin:/usr/sbin /bin/sh -c \
            "pacman-key --init && (pacman-key --populate archlinuxarm || pacman-key --populate archlinux)"
    fi
fi

TARGET_SHELL="/bin/sh"
[ -x "$ROOTFS/bin/bash" ] && TARGET_SHELL="/bin/bash"

# Forward arguments when invoked with a command; otherwise enter an interactive login shell
if [ $# -gt 0 ]; then
    CMD_EXEC="$*"
    if command -v setpriv >/dev/null 2>&1; then
        exec setpriv --reuid=0 --regid=0 --clear-groups --groups=0,3003,3004 \
            chroot "$ROOTFS" \
            /usr/bin/env -i PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin TMPDIR=/tmp HOME=/root LANG=C.UTF-8 TERM="xterm-256color" \
            "$TARGET_SHELL" -c "$CMD_EXEC"
    elif command -v busybox >/dev/null 2>&1 && busybox chpst --help >/dev/null 2>&1; then
        exec busybox chpst -u 0:0:0,3003,3004 \
            chroot "$ROOTFS" \
            /usr/bin/env -i PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin TMPDIR=/tmp HOME=/root LANG=C.UTF-8 TERM="xterm-256color" \
            "$TARGET_SHELL" -c "$CMD_EXEC"
    else
        exec chroot "$ROOTFS" \
            /usr/bin/env -i PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin TMPDIR=/tmp HOME=/root LANG=C.UTF-8 TERM="xterm-256color" \
            "$TARGET_SHELL" -c "$CMD_EXEC"
    fi
fi

echo "[+] Entering ${DISTRO} chroot..."

if command -v setpriv >/dev/null 2>&1; then
    exec setpriv --reuid=0 --regid=0 --clear-groups --groups=0,3003,3004 \
        chroot "$ROOTFS" \
        /usr/bin/env -i PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin TMPDIR=/tmp HOME=/root LANG=C.UTF-8 TERM="xterm-256color" \
        "$TARGET_SHELL" -l
elif command -v busybox >/dev/null 2>&1 && busybox chpst --help >/dev/null 2>&1; then
    exec busybox chpst -u 0:0:0,3003,3004 \
        chroot "$ROOTFS" \
        /usr/bin/env -i PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin TMPDIR=/tmp HOME=/root LANG=C.UTF-8 TERM="xterm-256color" \
        "$TARGET_SHELL" -l
else
    exec chroot "$ROOTFS" \
        /usr/bin/env -i PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin TMPDIR=/tmp HOME=/root LANG=C.UTF-8 TERM="xterm-256color" \
        "$TARGET_SHELL" -l
fi
"""

INSTALL_SCRIPT = r"""#!/system/bin/sh
set -e

if [ "$(id -u)" -ne 0 ]; then
    echo "[-] Error: Root privileges required. Run via: su -c sh install.sh <distro>"
    exit 1
fi

DISTRO="$1"
ROOTFS_TAR="$2"
LAUNCHER_SRC="$3"

if [ -z "$DISTRO" ] || [ -z "$ROOTFS_TAR" ] || [ -z "$LAUNCHER_SRC" ]; then
    echo "[-] Usage: install.sh <distro> <rootfs_tar_path> <launcher_script_path>"
    exit 1
fi

ROOTFS="/data/local/chroot/${DISTRO}"
BIN_DIR="/data/local/bin"

if [ ! -s "$ROOTFS_TAR" ]; then
    echo "[-] Error: Rootfs archive not found or empty at $ROOTFS_TAR"
    exit 1
fi

mkdir -p "$BIN_DIR"

echo "[*] Checking and unmounting active mounts under ${ROOTFS}..."
for m in $(cut -d' ' -f2 /proc/mounts | grep -E "^${ROOTFS}(/|$)" | sort -ru); do
    if ! umount "$m"; then
        echo "[-] Error: Mount is busy at $m. Exit active sessions or reboot; no forced unmount was used."
        exit 1
    fi
done

if cut -d' ' -f2 /proc/mounts | grep -Eq "^${ROOTFS}(/|$)"; then
    echo "[-] Error: Active mounts still exist under ${ROOTFS}. Reboot device and try again."
    exit 1
fi

echo "[*] Extracting ${DISTRO} rootfs to ${ROOTFS}..."
rm -rf "$ROOTFS"
mkdir -p "$ROOTFS"

BUSYBOX_BIN=""
for bb in "$(command -v busybox 2>/dev/null || true)" /data/adb/magisk/busybox /data/adb/ksu/bin/busybox /data/adb/ap/bin/busybox; do
    if [ -n "$bb" ] && [ -x "$bb" ]; then
        BUSYBOX_BIN="$bb"
        break
    fi
done

if command -v xz >/dev/null 2>&1; then
    xz -dc "$ROOTFS_TAR" | tar -xf - -C "$ROOTFS"
elif [ -n "$BUSYBOX_BIN" ] && "$BUSYBOX_BIN" xz --help >/dev/null 2>&1; then
    "$BUSYBOX_BIN" xz -dc "$ROOTFS_TAR" | "$BUSYBOX_BIN" tar -xf - -C "$ROOTFS"
else
    tar -xJf "$ROOTFS_TAR" -C "$ROOTFS"
fi

echo "[*] Installing launcher to ${BIN_DIR}/android_chroot_${DISTRO}..."
cp "$LAUNCHER_SRC" "$BIN_DIR/android_chroot"
chown 0:0 "$BIN_DIR/android_chroot"
chmod 0755 "$BIN_DIR/android_chroot"
chcon u:object_r:system_file:s0 "$BIN_DIR/android_chroot" 2>/dev/null || true

ln -sf "$BIN_DIR/android_chroot" "$BIN_DIR/android_chroot_${DISTRO}"

# Optional symlinks for KernelSU / APatch PATH convenience
for dir in /data/adb/ksu /data/adb/ap; do
    if [ -d "$dir" ]; then
        mkdir -p "$dir/bin"
        ln -sf "$BIN_DIR/android_chroot" "$dir/bin/android_chroot"
        ln -sf "$BIN_DIR/android_chroot" "$dir/bin/android_chroot_${DISTRO}"
    fi
done
"""


def run_cmd(cmd: list[str], timeout: int = 15) -> tuple[int, str, str]:
    try:
        res = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
        return res.returncode, res.stdout.strip(), res.stderr.strip()
    except subprocess.TimeoutExpired:
        return 124, "", "Command timed out"
    except FileNotFoundError:
        return 127, "", f"Executable not found: {cmd[0]}"


def get_ssl_context() -> ssl.SSLContext:
    return ssl.create_default_context()


def fetch_available_images() -> list[dict]:
    url = "https://images.linuxcontainers.org/"
    req = urllib.request.Request(url, headers={"User-Agent": "android_chroot/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=20, context=get_ssl_context()) as resp:
            html = resp.read().decode("utf-8", errors="ignore")
    except urllib.error.URLError as e:
        print(f"[-] Host Error: Failed to fetch image index ({e})")
        return []

    rows = re.findall(
        r"<tr><td>([^<]+)</td><td>([^<]+)</td><td>([^<]+)</td><td>([^<]+)</td>"
        r'<td><a href="([^"]+)">[^<]+</a></td><td>(YES|NO)</td>',
        html,
    )
    images = []
    for distro, release, arch, variant, href, lxc_priv in rows:
        if lxc_priv == "YES":
            images.append(
                {
                    "distro": distro.strip(),
                    "release": release.strip(),
                    "arch": arch.strip(),
                    "variant": variant.strip(),
                    "href": href.strip(),
                }
            )
    return images


def prompt_distro_and_release(
    distro_arg: str | None,
    release_arg: str | None,
    variant_arg: str | None,
    target_arches: set[str],
) -> tuple[str, str, str]:
    if distro_arg and release_arg:
        return (
            distro_arg.strip().lower(),
            release_arg.strip(),
            (variant_arg or "default").strip().lower(),
        )

    print("[*] Fetching live compatible images from linuxcontainers.org...")
    images = fetch_available_images()
    filtered = [
        img
        for img in images
        if img["arch"] in target_arches and img["variant"] in ("default", "openrc", "systemd", "musl")
    ]

    if distro_arg and not release_arg:
        matches = [img for img in filtered if img["distro"].lower() == distro_arg.strip().lower()]
        if not matches:
            print(f"[-] No compatible builds found for '{distro_arg}' on {sorted(target_arches)}.")
            sys.exit(1)
        print(f"\nAvailable releases for '{distro_arg}':")
        for idx, img in enumerate(matches, 1):
            print(f"  [{idx}] {img['distro']} / {img['release']} ({img['variant']}) [{img['arch']}]")
        choice = input("Choice: ").strip()
        if choice.isdigit() and 1 <= int(choice) <= len(matches):
            sel = matches[int(choice) - 1]
            return sel["distro"], sel["release"], sel["variant"]
        print("[-] Invalid selection. Aborting.")
        sys.exit(1)

    if not filtered:
        d = input("Distro name (e.g., debian, alpine, archlinux, fedora): ").strip().lower()
        r = input("Release (e.g., trixie, edge, current, 45): ").strip()
        v = input("Variant [default]: ").strip().lower() or "default"
        return d, r, v

    print(f"\nAvailable LXC images for {', '.join(sorted(target_arches))}:")
    for idx, img in enumerate(filtered, 1):
        print(f"  [{idx:2d}] {img['distro']:<14} | {img['release']:<12} | {img['variant']}")
    print("  [ C] Custom manual entry")

    choice = input("Choice: ").strip().lower()
    if choice == "c":
        d = input("Distro name: ").strip().lower()
        r = input("Release: ").strip()
        v = input("Variant [default]: ").strip().lower() or "default"
        if not d or not r:
            print("[-] Error: Distro and release cannot be empty.")
            sys.exit(1)
        return d, r, v

    if choice.isdigit() and 1 <= int(choice) <= len(filtered):
        sel = filtered[int(choice) - 1]
        return sel["distro"], sel["release"], sel["variant"]

    print("[-] Invalid selection. Aborting.")
    sys.exit(1)


def detect_device_arch(serial: str) -> str:
    rc, out, _ = run_cmd(["adb", "-s", serial, "shell", "uname -m"], timeout=8)
    if rc == 0:
        arch = out.strip()
        if arch in ("aarch64", "arm64"):
            return "arm64"
        if arch.startswith("armv7") or arch.startswith("armv8l"):
            return "armhf"
        if arch in ("x86_64", "amd64"):
            return "amd64"
    return "arm64"


def fetch_rootfs_on_host(distro: str, release: str, arch: str, variant: str, dest_file: Path) -> bool:
    base_url = f"https://images.linuxcontainers.org/images/{distro}/{release}/{arch}/{variant}"
    print(f"[*] Host: Fetching build index from {base_url}/ ...")

    req = urllib.request.Request(f"{base_url}/", headers={"User-Agent": "android_chroot/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=20, context=get_ssl_context()) as resp:
            html = resp.read().decode("utf-8", errors="ignore")
    except urllib.error.URLError as e:
        print(f"[-] Host Error: Failed to connect to linuxcontainers.org ({e})")
        return False

    builds = sorted(set(re.findall(r'href="(\d{8}_[^"/]+)/"', html)))
    if not builds:
        print("[-] Host Error: Could not find any valid build directory. Verify distro/release/arch/variant.")
        return False

    latest_href = builds[-1]
    latest_display = latest_href.replace("%3A", ":").replace("%3a", ":")
    build_url = f"{base_url}/{latest_href}"

    try:
        b_req = urllib.request.Request(f"{build_url}/", headers={"User-Agent": "android_chroot/1.0"})
        with urllib.request.urlopen(b_req, timeout=20, context=get_ssl_context()) as b_resp:
            b_html = b_resp.read().decode("utf-8", errors="ignore")
    except urllib.error.URLError as e:
        print(f"[-] Host Error: Failed to inspect build directory ({e})")
        return False

    if 'href="rootfs.tar.xz"' not in b_html:
        print(f"[-] Host Error: {distro}/{release} ({variant}) does not provide a rootfs.tar.xz archive.")
        return False

    tar_url = f"{build_url}/rootfs.tar.xz"
    print(f"[*] Host: Downloading {distro}/{release} ({latest_display}) [{arch}/{variant}] rootfs.tar.xz...")

    dl_req = urllib.request.Request(tar_url, headers={"User-Agent": "android_chroot/1.0"})
    try:
        with urllib.request.urlopen(dl_req, timeout=60, context=get_ssl_context()) as resp, open(
            dest_file, "wb"
        ) as out_f:
            total_size = int(resp.headers.get("Content-Length", 0))
            downloaded = 0
            chunk_size = 65536
            last_pct = -1

            while True:
                chunk = resp.read(chunk_size)
                if not chunk:
                    break
                out_f.write(chunk)
                downloaded += len(chunk)

                if total_size > 0:
                    pct = int(downloaded * 100 / total_size)
                    if pct != last_pct:
                        cur_mb = downloaded / (1024 * 1024)
                        tot_mb = total_size / (1024 * 1024)
                        sys.stdout.write(f"\r    Progress: {pct:3d}% ({cur_mb:.1f} / {tot_mb:.1f} MiB)")
                        sys.stdout.flush()
                        last_pct = pct
                else:
                    cur_mb = downloaded / (1024 * 1024)
                    sys.stdout.write(f"\r    Downloaded: {cur_mb:.1f} MiB...")
                    sys.stdout.flush()

            print()
    except urllib.error.URLError as e:
        print(f"\n[-] Host Error: Download failed ({e})")
        return False

    return dest_file.is_file() and dest_file.stat().st_size > 0


def get_connected_devices() -> list[dict]:
    rc, out, err = run_cmd(["adb", "devices", "-l"])
    if rc != 0:
        print(f"[-] ADB error: {err}")
        sys.exit(1)

    devices = []
    for line in out.splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        serial = parts[0]
        state = parts[1] if len(parts) > 1 else "unknown"
        model = "unknown"
        for p in parts[2:]:
            if p.startswith("model:"):
                model = p.split(":", 1)[1]
                break
        devices.append({"serial": serial, "state": state, "model": model})
    return devices


def check_root_access(serial: str) -> tuple[bool, str]:
    rc, out, _ = run_cmd(["adb", "-s", serial, "shell", "id -u"], timeout=8)
    if rc == 0 and out == "0":
        return True, "adbd_root"

    rc, out, _ = run_cmd(["adb", "-s", serial, "shell", "su -c 'id -u'"], timeout=10)
    if rc == 0 and "0" in out.splitlines():
        return True, "su"

    rc, out, _ = run_cmd(["adb", "-s", serial, "root"], timeout=10)
    if rc == 0 and "cannot run as root" not in out.lower():
        run_cmd(["adb", "-s", serial, "wait-for-device"], timeout=10)
        rc2, out2, _ = run_cmd(["adb", "-s", serial, "shell", "id -u"], timeout=8)
        if rc2 == 0 and out2 == "0":
            return True, "adbd_root"

    return False, "none"


def generate_local_scripts(temp_dir: Path) -> tuple[Path, Path]:
    installer_file = temp_dir / "install.sh"
    launcher_file = temp_dir / "android_chroot_launcher.sh"

    installer_file.write_text(INSTALL_SCRIPT, encoding="utf-8", newline="\n")
    launcher_file.write_text(LAUNCHER_SCRIPT, encoding="utf-8", newline="\n")

    return installer_file, launcher_file


def deploy_to_device(
    serial: str,
    root_method: str,
    installer_path: Path,
    launcher_path: Path,
    rootfs_path: Path,
    distro: str,
) -> bool:
    remote_installer = "/data/local/tmp/ac_install.sh"
    remote_launcher = "/data/local/tmp/ac_launcher.sh"
    remote_rootfs = "/data/local/tmp/ac_rootfs.tar.xz"

    print(f"[*] Pushing scripts and rootfs archive to {serial}...")
    for local_f, remote_f in [
        (installer_path, remote_installer),
        (launcher_path, remote_launcher),
        (rootfs_path, remote_rootfs),
    ]:
        rc, _, err = run_cmd(["adb", "-s", serial, "push", str(local_f), remote_f], timeout=120)
        if rc != 0:
            print(f"[-] Failed to push {local_f.name}: {err}")
            run_cmd(["adb", "-s", serial, "shell", f"rm -f {remote_installer} {remote_launcher} {remote_rootfs}"])
            return False

    install_cmd = (
        f"chmod 0755 {remote_installer} {remote_launcher} && "
        f"sh {remote_installer} {distro} {remote_rootfs} {remote_launcher}"
    )
    cleanup_cmd = f"rm -f {remote_installer} {remote_launcher} {remote_rootfs}"

    print(f"[*] Extracting and installing {distro} chroot on {serial}...")
    if root_method == "adbd_root":
        exec_list = ["adb", "-s", serial, "shell", f"{install_cmd}; ret=$?; {cleanup_cmd}; exit $ret"]
    else:
        exec_list = ["adb", "-s", serial, "shell", f"su -c '{install_cmd}'; ret=$?; {cleanup_cmd}; exit $ret"]

    proc = subprocess.Popen(exec_list)
    proc.wait()

    if proc.returncode == 0:
        print(f"[+] Successfully deployed {distro} on /data/local/bin/android_chroot_{distro}")
        return True
    else:
        print(f"[-] Installation failed on {serial} (exit code: {proc.returncode})")
        return False


def main():
    parser = argparse.ArgumentParser(description="android_chroot — Host-Fetched Linux Chroot Deployer for Android/AOSP")
    parser.add_argument("-d", "--distro", default=None, help="Target Linux distro (e.g., debian, alpine, archlinux)")
    parser.add_argument("-r", "--release", default=None, help="Target distro release (e.g., trixie, edge, current)")
    parser.add_argument("-v", "--variant", default=None, help="Image variant (default: default; e.g., openrc, systemd, musl)")
    parser.add_argument("-a", "--arch", default="auto", help="Target architecture: auto, arm64, armhf, amd64 (default: auto)")
    parser.add_argument("-s", "--serial", default=None, help="Target specific device serial (optional)")
    parser.add_argument("--list", action="store_true", help="List available LXC images and exit")
    parser.add_argument("--all", action="store_true", help="Deploy to all rooted devices automatically")
    parser.add_argument(
        "--export-scripts",
        metavar="DIR",
        default=None,
        help="Export standalone install.sh and android_chroot scripts to a local directory",
    )
    args = parser.parse_args()

    if args.list:
        images = fetch_available_images()
        target_arch = None if args.arch == "auto" else args.arch
        for img in images:
            if target_arch and img["arch"] != target_arch:
                continue
            print(f"{img['distro']:<14} | {img['release']:<12} | {img['arch']:<8} | {img['variant']}")
        sys.exit(0)

    if args.export_scripts:
        export_dir = Path(args.export_scripts).resolve()
        export_dir.mkdir(parents=True, exist_ok=True)
        inst, lnch = generate_local_scripts(export_dir)
        lnch.rename(export_dir / "android_chroot")
        print(f"[+] Exported standalone scripts to: {export_dir}")
        sys.exit(0)

    if shutil.which("adb") is None:
        print("[-] Error: 'adb' not found in PATH.")
        sys.exit(1)

    print("[*] Scanning for connected Android/AOSP devices...")
    devices = get_connected_devices()
    if not devices:
        print("[-] No ADB devices detected.")
        sys.exit(1)

    rooted_targets = []
    for dev in devices:
        serial = dev["serial"]
        state = dev["state"]
        model = dev["model"]

        if args.serial and serial != args.serial:
            continue

        if state != "device":
            print(f"[!] Skipping {serial} ({model}) - state is '{state}' (authorize USB debugging)")
            continue

        has_root, root_method = check_root_access(serial)
        arch = detect_device_arch(serial) if args.arch == "auto" else args.arch
        status_str = f"ROOTED ({root_method})" if has_root else "NO ROOT"
        print(f"  -> {serial:<22} | Model: {model:<16} | Arch: {arch:<6} | Status: {status_str}")

        if has_root:
            rooted_targets.append((serial, model, root_method, arch))

    if not rooted_targets:
        print("[-] No eligible rooted devices found.")
        sys.exit(1)

    if args.all or len(rooted_targets) == 1:
        targets_to_install = rooted_targets
    else:
        print("\nSelect target device(s):")
        for idx, (serial, model, method, arch) in enumerate(rooted_targets, 1):
            print(f"  [{idx}] {serial} ({model}) [{method} | {arch}]")
        print("  [A] All rooted devices")
        choice = input("Choice: ").strip().lower()

        if choice == "a":
            targets_to_install = rooted_targets
        elif choice.isdigit() and 1 <= int(choice) <= len(rooted_targets):
            targets_to_install = [rooted_targets[int(choice) - 1]]
        else:
            print("[-] Invalid selection. Aborting.")
            sys.exit(1)

    target_arches = {t[3] for t in targets_to_install}
    distro, release, variant = prompt_distro_and_release(
        args.distro, args.release, args.variant, target_arches
    )

    arch_groups: dict[str, list[tuple[str, str, str]]] = {}
    for serial, model, method, arch in targets_to_install:
        arch_groups.setdefault(arch, []).append((serial, model, method))

    failed = False
    with tempfile.TemporaryDirectory(prefix="android_chroot_") as tmpdir:
        tmp_path = Path(tmpdir)
        installer_path, launcher_path = generate_local_scripts(tmp_path)

        for arch, group in arch_groups.items():
            rootfs_archive = tmp_path / f"rootfs_{arch}.tar.xz"
            if not fetch_rootfs_on_host(distro, release, arch, variant, rootfs_archive):
                failed = True
                continue

            for serial, _, method in group:
                print("-" * 60)
                if not deploy_to_device(
                    serial,
                    method,
                    installer_path,
                    launcher_path,
                    rootfs_archive,
                    distro,
                ):
                    failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
