# Project Instructions (KDE-Plasma-on-Wayland)

## Patched Arch / KDE Package Builds & Host Safety

When building or installing patched Arch packages (`libplasma`, `kwin`, `plasma-workspace`, `plasma-desktop`, `dolphin`) for this host:

1. **Never blindly run `pacman -Syu` inside a Docker build container.**
   - Rolling Arch mirrors can bump library SONAMEs (for example `libdisplay-info.so.3` → `libdisplay-info.so.4`) in the hours between the host's last update and the build, producing binaries that crash on the host (partial upgrade).
   - Match build-container dependencies to the **host's** installed package/library versions (e.g., install from the host's `/var/cache/pacman/pkg/` or a date-matched Arch Linux Archive snapshot), or update the host first so both sides share the same SONAMEs.

2. **In-container `ldd -r` proves nothing about the host.**
   - Checking linked libraries inside the same container that compiled the binary will almost always pass.
   - Before installing, verify every `NEEDED` SONAME against the host's `/usr/lib/`.

3. **Always run post-install `ldd` verification on the host before any logout or reboot.**
   - Install scripts must check `ldd` on the **host** immediately after `pacman -U` and fail loudly (never tell the user to log out or reboot) if any `"not found"` or `"undefined symbol"` appears.
   - Critical targets: `/usr/bin/kwin_wayland`, `/usr/lib/libkwin.so.*`, `/usr/bin/plasmashell`, modified plugins (such as `/usr/lib/qt6/qml/org/kde/private/desktopcontainment/folder/libfolderplugin.so`), and `/usr/bin/dolphin` (when updated).
   - Example guard for install scripts:
     ```bash
     for bin in /usr/bin/kwin_wayland /usr/lib/libkwin.so.* /usr/bin/plasmashell; do
         [[ -e "$bin" ]] || continue
         if ldd "$bin" 2>&1 | grep -q "not found"; then
             echo "ABORT: missing shared libraries for $bin — DO NOT REBOOT!" >&2
             ldd "$bin" 2>&1 | grep "not found" >&2
             exit 1
         fi
     done
     ```

4. **Incident note (2026-12-20):**
   - `kwin 6.8.4-3.3` was built in Docker after `pacman -Syu`, linking against `libdisplay-info 0.4.0` (`libdisplay-info.so.4`) pushed ~7 hours after the host's update. `ldd -r` passed inside Docker, `install-kwin-3.3.sh` skipped host `ldd` verification, and rebooting failed to start `kwin_wayland` until repaired from an Arch USB.
