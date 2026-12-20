#!/usr/bin/env bash
# Install kwin 6.8.4-3.2 (adds Super+G Grid View VD names overlay) and
# dolphin 26.12.0-1.1 (multi-select Copy Location built against Qt 6.12.1),
# retire the stale Qt 6.11 user-space Dolphin override, and pin dolphin in
# /etc/pacman.conf IgnorePkg alongside the four Plasma packages.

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

marker_dir="/run/kde-post-repair"
marker="$marker_dir/plasma-package-transaction.allow"
cleanup() {
    rm -f -- "$marker"
}
trap cleanup EXIT

install -d -m700 "$marker_dir"
token="$(tr -d '-' </proc/sys/kernel/random/uuid)"
install -m600 /dev/null "$marker"
printf '%s\n' "$token" > "$marker"

echo "=== Installing kwin 6.8.4-3.2 + dolphin 26.12.0-1.1 (with all 4 Plasma packages) ==="
KDE_POST_REPAIR_PLASMA_TOKEN="$token" pacman -U --noconfirm -- "${archives[@]}"

echo "=== Pinning dolphin in /etc/pacman.conf IgnorePkg hold ==="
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

echo "=== Installed versions ==="
pacman -Q libplasma kwin plasma-workspace plasma-desktop dolphin
echo "Done. Log out and back in (or reboot) if you haven't already."
