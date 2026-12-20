#!/usr/bin/env bash
# Atomically upgrade Arch Linux + KDE Plasma to 6.8.4 while installing the four
# locally patched packages (libplasma, kwin, plasma-workspace, plasma-desktop)
# in a single pacman transaction, then pin them with IgnorePkg + ALPM guard.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
source "$SCRIPT_DIR/package-baseline.sh"

TARGET_USER="${TARGET_USER:-${SUDO_USER:-${USER}}}"
TARGET_HOME="${TARGET_HOME:-$(getent passwd "$TARGET_USER" | cut -d: -f6)}"
BUILT_DIR="${BUILT_DIR:-$TARGET_HOME/.cache/kde-post-repair/built-6.8.4}"

if [[ $EUID -ne 0 ]]; then
    echo "Re-running with sudo..."
    exec sudo --preserve-env=BUILT_DIR,TARGET_USER,TARGET_HOME "$0" "$@"
fi

readonly archives=(
    "$BUILT_DIR/libplasma-6.8.4-1.1-x86_64.pkg.tar.zst"
    "$BUILT_DIR/kwin-6.8.4-3.2-x86_64.pkg.tar.zst"
    "$BUILT_DIR/plasma-workspace-6.8.4-1.1-x86_64.pkg.tar.zst"
    "$BUILT_DIR/plasma-desktop-6.8.4-1.1-x86_64.pkg.tar.zst"
    "$BUILT_DIR/dolphin-26.12.0-1.1-x86_64.pkg.tar.zst"
)

for archive in "${archives[@]}"; do
    [[ -f "$archive" ]] || { echo "Missing built package: $archive" >&2; exit 1; }
done

# Build a temporary local pacman repo inside BUILT_DIR so pacman -Syu resolves
# Qt 6.12 / KF6 6.30+ / Plasma 6.8.4 + our 4 patched packages in one atomic
# transaction with full dependency and conflict checking.
local_repo_dir="$(mktemp -d)"
tmp_conf="$(mktemp)"
marker_dir="/run/kde-post-repair"
marker="$marker_dir/plasma-package-transaction.allow"
cleanup() {
    rm -rf -- "$local_repo_dir" "$tmp_conf" "$marker" /var/lib/pacman/sync/local-patched.db
}
trap cleanup EXIT

cp -- "${archives[@]}" "$local_repo_dir/"
chmod -R a+rX "$local_repo_dir"
repo-add "$local_repo_dir/local-patched.db.tar.zst" "$local_repo_dir"/*.pkg.tar.zst >/dev/null

python3 - /etc/pacman.conf "$tmp_conf" "$local_repo_dir" "$KDE_POST_REPAIR_PACMAN_HOLD_START" "$KDE_POST_REPAIR_PACMAN_HOLD_END" <<'PY'
from pathlib import Path
import re, sys

src = Path(sys.argv[1]).read_text()
dst = Path(sys.argv[2])
repo_dir = sys.argv[3]
start_m = sys.argv[4]
end_m = sys.argv[5]

# Strip the managed IgnorePkg block ONLY inside the temporary config so this
# single atomic transaction upgrades all 4 packages alongside Qt/KF6/Plasma.
src = re.sub(rf"(?ms)^\s*{re.escape(start_m)}\n.*?^{re.escape(end_m)}\s*\n?", "", src)

# Inject [local-patched] before the first repository section ([core]/[extra]).
repo_block = (
    "[local-patched]\n"
    "SigLevel = Optional TrustAll\n"
    f"Server = file://{repo_dir}\n\n"
)
m = re.search(r"(?m)^\[(?!options\])", src)
assert m, "Could not find repository section in /etc/pacman.conf"
src = src[:m.start()] + repo_block + src[m.start():]
dst.write_text(src)
PY

# Install/refresh guard script + hook.
install -Dm755 "$REPO_ROOT/scripts/plasma-package-guard" /usr/local/lib/kde-post-repair/plasma-package-guard
install -Dm644 "$REPO_ROOT/config/pacman-hooks/95-kde-patched-plasma-guard.hook" /etc/pacman.d/hooks/95-kde-patched-plasma-guard.hook

echo "=== Downloading Arch + Plasma 6.8.4 packages before transaction ==="
pacman --config "$tmp_conf" -Syuw --noconfirm

# Issue the one-shot guard token right before -Su so download time cannot expire it.
install -d -m700 "$marker_dir"
token="$(tr -d '-' </proc/sys/kernel/random/uuid)"
install -m600 /dev/null "$marker"
printf '%s\n' "$token" > "$marker"

echo "=== Performing single atomic Arch + Plasma 6.8.4 upgrade ==="
KDE_POST_REPAIR_PLASMA_TOKEN="$token" pacman --config "$tmp_conf" -Su

echo "=== Enforcing managed IgnorePkg hold (incl. dolphin) ==="
python3 - /etc/pacman.conf "$KDE_POST_REPAIR_PACMAN_HOLD_START" "$KDE_POST_REPAIR_PACMAN_HOLD_END" <<'PY'
from pathlib import Path
import re, sys

path = Path(sys.argv[1])
start_m, end_m = sys.argv[2], sys.argv[3]
content = path.read_text()
block = f"{start_m}\nIgnorePkg = libplasma plasma-desktop plasma-workspace kwin dolphin\n{end_m}\n"
updated, n = re.subn(
    rf"(?ms)^{re.escape(start_m)}\n.*?^{re.escape(end_m)}\n?",
    block,
    content,
    count=1,
)
if n == 0:
    m = re.search(r"(?m)^\[options\]\n", content)
    assert m, "Missing [options] section"
    updated = content[:m.end()] + block + content[m.end():]
path.write_text(updated)
PY

echo "=== Updating user plasmashell overrides off stale /usr/local/bin/plasmashell (6.6.5) ==="
override_conf="$TARGET_HOME/.config/systemd/user/plasma-plasmashell.service.d/override.conf"
if [[ -f "$override_conf" ]] && grep -q "/usr/local/bin/plasmashell" "$override_conf"; then
    cp -a "$override_conf" "$override_conf.bak-6.6.5"
    sed -i 's|/usr/local/bin/plasmashell|/usr/bin/plasmashell|g' "$override_conf"
    chown "$TARGET_USER:" "$override_conf" "$override_conf.bak-6.6.5"
    echo "Updated $override_conf -> /usr/bin/plasmashell --no-respawn"
fi
local_desktop="$TARGET_HOME/.local/share/applications/org.kde.plasmashell.desktop"
if [[ -f "$local_desktop" ]] && grep -q "/usr/local/bin/plasmashell" "$local_desktop"; then
    mv -f "$local_desktop" "$local_desktop.bak-6.6.5"
    echo "Moved stale $local_desktop aside (.bak-6.6.5)"
fi

echo "=== Retiring stale Qt 6.11 user-space Dolphin overrides ==="
for stale in \
    "$TARGET_HOME/.local/share/applications/org.kde.dolphin.desktop" \
    "$TARGET_HOME/.local/bin/dolphin"
do
    if [[ -e "$stale" ]]; then
        mv -f "$stale" "$stale.bak-qt6.11"
        echo "Moved aside: $stale -> $stale.bak-qt6.11"
    fi
done
sudo -u "$TARGET_USER" kbuildsycoca6 --noincremental >/dev/null 2>&1 || true

echo "=== Verifying installed patched versions ==="
pacman -Q libplasma kwin plasma-workspace plasma-desktop dolphin
echo "Done. Log out and back in (or reboot) to enter KDE Plasma 6.8.4 with all native C++ patches."
echo "After logging in, run: $SCRIPT_DIR/retire-temp-activity-scripts.sh"
