#!/usr/bin/env bash
# Retire the temporary Python/JS activity-slot and virtual-desktop scripts
# now that their behavior is compiled natively into KWin, plasma-workspace,
# and plasma-desktop 6.8.4.

set -euo pipefail

echo "Disabling activity-slots.service..."
systemctl --user disable --now activity-slots.service 2>/dev/null || true

echo "Disabling temporary KWin JS scripts in kwinrc..."
kwriteconfig6 --file kwinrc --group Plugins --key activity-slotsEnabled false
kwriteconfig6 --file kwinrc --group Plugins --key virtualdesktop-shortcutsEnabled false

for script in activity-slots kwin-virtualdesktop; do
    qdbus6 org.kde.KWin /Scripting org.kde.kwin.Scripting.unloadScript "$script" >/dev/null 2>&1 || true
done

echo "Reloading KWin configuration..."
qdbus6 org.kde.KWin /KWin org.kde.KWin.reconfigure >/dev/null 2>&1 || true

echo "Done. Native C++ shortcuts and per-activity virtual desktops remain active."
echo "Your existing keybinds (including Meta+Ctrl+X on Remove Current Virtual Desktop) are preserved."
