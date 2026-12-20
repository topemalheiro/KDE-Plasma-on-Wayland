#!/usr/bin/env python3
"""D-Bus service + auto-cloner for KDE Plasma 6 fixed activity slots.

Provides `com.local.ActivitySlots` on the session bus (`/ActivitySlots`):
  - SwitchToSlot(s slot)        Switch to 1-indexed activity slot (stable order, Base = 1)
  - CreateActivity()            Create next "Activity N", switch to it, clone Base layout
  - RemoveCurrentActivity()     Remove current activity (refuses last activity or Base)
  - CloneActivity(s activityId) Clone Base wallpapers, Folder View config & ScreenMapping
  - ListSlots() -> s            JSON list of current slot mappings

Also listens to `org.kde.ActivityManager.Activities` signals so activities
created manually (System Settings -> Activities or Meta+Q) automatically get
Base's per-screen wallpapers, Folder View positions, and desktop icon screen
assignments once switched to.

CLI helpers:
  activity-slots-daemon.py --clone-file SRC DEST NEW_ID [--base-id ID]
  activity-slots-daemon.py --list
"""

import argparse
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Dict, List, Optional, Tuple

BUS_NAME = "com.local.ActivitySlots"
OBJ_PATH = "/ActivitySlots"
IFACE_NAME = "com.local.ActivitySlots"

AM_BUS = "org.kde.ActivityManager"
AM_PATH = "/ActivityManager/Activities"
AM_IFACE = "org.kde.ActivityManager.Activities"

PLASMA_BUS = "org.kde.plasmashell"
PLASMA_PATH = "/PlasmaShell"
PLASMA_IFACE = "org.kde.PlasmaShell"

APPLETS_RC = pathlib.Path.home() / ".config" / "plasma-org.kde.plasma.desktop-appletsrc"
STATE_DIR = pathlib.Path.home() / ".local" / "state" / "kde-activity-slots"
STATE_FILE = STATE_DIR / "state.json"
BACKUP_DIR = STATE_DIR / "backups"
DEFAULT_BASE_NAME = "Base"
DEFAULT_BASE_FALLBACK_ID = "ae2edebb-1c50-4fa1-aba3-36a85c6e2b5a"
MAX_BACKUPS = 3

INTROSPECTION_XML = f"""
<node>
  <interface name="{IFACE_NAME}">
    <method name="SwitchToSlot">
      <arg type="s" name="slot" direction="in"/>
    </method>
    <method name="CreateActivity"/>
    <method name="RemoveCurrentActivity"/>
    <method name="CloneActivity">
      <arg type="s" name="activityId" direction="in"/>
    </method>
    <method name="ListSlots">
      <arg type="s" name="json" direction="out"/>
    </method>
  </interface>
</node>
"""


def log(msg: str) -> None:
    print(f"[activity-slots] {msg}", flush=True)


def notify(summary: str, body: str = "") -> None:
    try:
        subprocess.Popen(
            ["notify-send", "-a", "Activity Slots", "-i", "preferences-desktop-activities",
             "-t", "4000", summary, body],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        pass


# =============================================================================
# Lossless KDE rc parser & KConfig list splitter
# =============================================================================

def parse_kde_rc(text: str) -> List[Tuple[Optional[str], List[str]]]:
    """Parse a KDE rc file into [(header_or_None, lines), ...] preserving exact bytes."""
    sections: List[Tuple[Optional[str], List[str]]] = []
    header: Optional[str] = None
    body: List[str] = []
    for line in text.splitlines():
        if line.startswith("[") and line.endswith("]"):
            if header is not None or body:
                sections.append((header, body))
            header = line
            body = []
        else:
            body.append(line)
    if header is not None or body:
        sections.append((header, body))
    return sections


def serialize_kde_rc(sections: List[Tuple[Optional[str], List[str]]]) -> str:
    out: List[str] = []
    for header, body in sections:
        if header is not None:
            out.append(header)
        out.extend(body)
    return "\n".join(out) + "\n"


def get_kv(lines: List[str], key: str) -> Optional[str]:
    prefix = f"{key}="
    for line in lines:
        if line.startswith(prefix):
            return line[len(prefix):]
    return None


def set_kv(lines: List[str], key: str, value: str) -> List[str]:
    prefix = f"{key}="
    updated = False
    new_lines: List[str] = []
    for line in lines:
        if line.startswith(prefix):
            if not updated:
                new_lines.append(f"{prefix}{value}")
                updated = True
        else:
            new_lines.append(line)
    if not updated:
        # Insert before trailing blank lines so section spacing stays tidy.
        insert_at = len(new_lines)
        while insert_at > 0 and new_lines[insert_at - 1] == "":
            insert_at -= 1
        new_lines.insert(insert_at, f"{prefix}{value}")
    return new_lines


def split_kconfig_list_raw(value: str) -> List[str]:
    """Split a KConfig list on unescaped commas, keeping each token's escapes intact.

    Handles both single-escaped `\\,` and double-escaped `\\\\,` (which Plasma
    writes to appletsrc for filenames containing literal commas).
    """
    if not value:
        return []
    tokens: List[str] = []
    buf: List[str] = []
    i = 0
    n = len(value)
    while i < n:
        ch = value[i]
        if ch == "\\" and i + 2 < n and value[i + 1] == "\\" and value[i + 2] == ",":
            buf.append("\\\\,")
            i += 3
            continue
        if ch == "\\" and i + 1 < n:
            buf.append(ch)
            buf.append(value[i + 1])
            i += 2
            continue
        if ch == ",":
            tokens.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    tokens.append("".join(buf))
    return tokens


_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def find_desktop_containments(
    sections: List[Tuple[Optional[str], List[str]]],
    activity_id: str,
) -> Dict[str, str]:
    """Return {lastScreen: containmentId} for org.kde.plasma.folder containments of activity_id."""
    result: Dict[str, str] = {}
    pat = re.compile(r"^\[Containments\]\[(\d+)\]$")
    for header, lines in sections:
        if not header:
            continue
        m = pat.match(header)
        if not m:
            continue
        if get_kv(lines, "activityId") != activity_id:
            continue
        if get_kv(lines, "plugin") != "org.kde.plasma.folder":
            continue
        screen = get_kv(lines, "lastScreen")
        if screen is not None:
            result[screen] = m.group(1)
    return result


def clone_activity_in_appletsrc(text: str, base_id: str, new_id: str) -> Tuple[str, Dict[str, int]]:
    """Return (new_text, stats) after cloning base_id's desktop setup onto new_id."""
    if base_id == new_id:
        raise ValueError("Refusing to clone Base onto itself")

    sections = parse_kde_rc(text)
    base_screens = find_desktop_containments(sections, base_id)
    new_screens = find_desktop_containments(sections, new_id)

    if not base_screens:
        raise RuntimeError(f"No desktop containments found for base activity {base_id}")
    if not new_screens:
        raise RuntimeError(f"No desktop containments found for new activity {new_id}")

    # Map base_cid -> new_cid for every screen present in both activities.
    # Also assign any new containment stuck at lastScreen=-1 to the remaining
    # unmatched Base screens so all monitors end up cloned cleanly.
    cid_map: Dict[str, str] = {}
    forced_screen: Dict[str, str] = {}
    unmatched_new_cids: List[str] = []
    for screen, new_cid in sorted(new_screens.items()):
        if screen in base_screens:
            cid_map[base_screens[screen]] = new_cid
        elif screen == "-1":
            unmatched_new_cids.append(new_cid)
    # Fallback: also scan raw containments with lastScreen=-1 in case multiple share "-1".
    pat = re.compile(r"^\[Containments\]\[(\d+)\]$")
    for header, lines in sections:
        if not header:
            continue
        m = pat.match(header)
        if m and get_kv(lines, "activityId") == new_id and get_kv(lines, "plugin") == "org.kde.plasma.folder":
            if get_kv(lines, "lastScreen") == "-1" and m.group(1) not in unmatched_new_cids:
                unmatched_new_cids.append(m.group(1))
    unused_base_screens = [s for s in sorted(base_screens) if base_screens[s] not in cid_map]
    for new_cid, target_screen in zip(unmatched_new_cids, unused_base_screens):
        cid_map[base_screens[target_screen]] = new_cid
        forced_screen[new_cid] = target_screen
    if not cid_map:
        raise RuntimeError(
            f"No overlapping screens between base ({sorted(base_screens)}) "
            f"and new ({sorted(new_screens)})"
        )

    # Index Base's top-level containment keys and [Wallpaper]/[General] subsections.
    base_top: Dict[str, List[str]] = {}
    base_subs: Dict[str, List[Tuple[str, List[str]]]] = {bc: [] for bc in cid_map}
    sub_pat_by_base = {
        bc: re.compile(rf"^\[Containments\]\[{re.escape(bc)}\](\[(?:Wallpaper|General)\].*)$")
        for bc in cid_map
    }

    for header, lines in sections:
        if not header:
            continue
        for bc in cid_map:
            if header == f"[Containments][{bc}]":
                base_top[bc] = lines
                break
            sm = sub_pat_by_base[bc].match(header)
            if sm:
                base_subs[bc].append((sm.group(1), lines))
                break

    new_cids = set(cid_map.values())
    drop_sub_pats = [
        re.compile(rf"^\[Containments\]\[{re.escape(nc)}\]\[(?:Wallpaper|General)\].*$")
        for nc in new_cids
    ]
    base_for_new = {nc: bc for bc, nc in cid_map.items()}
    top_new_pat = re.compile(r"^\[Containments\]\[(\d+)\]$")

    out_sections: List[Tuple[Optional[str], List[str]]] = []
    inserted_subs_for: set = set()
    cloned_screens = 0

    for header, lines in sections:
        if header and any(p.match(header) for p in drop_sub_pats):
            continue

        if header:
            tm = top_new_pat.match(header)
            if tm and tm.group(1) in base_for_new:
                new_cid = tm.group(1)
                bc = base_for_new[new_cid]
                new_screen = forced_screen.get(new_cid) or get_kv(lines, "lastScreen") or ""
                merged = list(lines)
                for bline in base_top.get(bc, []):
                    if "=" not in bline:
                        continue
                    k, v = bline.split("=", 1)
                    if k in ("activityId", "lastScreen"):
                        continue
                    merged = set_kv(merged, k, v)
                merged = set_kv(merged, "activityId", new_id)
                if new_screen != "":
                    merged = set_kv(merged, "lastScreen", new_screen)
                out_sections.append((header, merged))
                for suffix, sub_lines in base_subs[bc]:
                    out_sections.append((f"[Containments][{new_cid}]{suffix}", list(sub_lines)))
                inserted_subs_for.add(new_cid)
                cloned_screens += 1
                continue

        if header == "[ScreenMapping]":
            raw_map = get_kv(lines, "screenMapping")
            if raw_map is not None:
                tokens = split_kconfig_list_raw(raw_map)
                if len(tokens) % 3 != 0:
                    raise RuntimeError(
                        f"Malformed [ScreenMapping] screenMapping list ({len(tokens)} tokens)"
                    )
                for i in range(0, len(tokens), 3):
                    if not tokens[i + 1].isdigit() or not _UUID_RE.match(tokens[i + 2]):
                        raise RuntimeError(
                            f"Unexpected [ScreenMapping] triplet at {i}: {tokens[i:i+3]!r}"
                        )
                kept: List[str] = []
                cloned_entries: List[str] = []
                for i in range(0, len(tokens), 3):
                    url_tok, screen_tok, act_tok = tokens[i], tokens[i + 1], tokens[i + 2]
                    if act_tok == new_id:
                        continue
                    kept.extend((url_tok, screen_tok, act_tok))
                    if act_tok == base_id:
                        cloned_entries.extend((url_tok, screen_tok, new_id))
                combined = kept + cloned_entries
                lines = set_kv(list(lines), "screenMapping", ",".join(combined))
                mappings_cloned = len(cloned_entries) // 3
            else:
                mappings_cloned = 0
            # Drop stale itemsOnDisabledScreens buckets for new_id so cloned
            # screenMapping entries aren't overridden by earlier uncloned state.
            raw_dis = get_kv(lines, "itemsOnDisabledScreens")
            if raw_dis:
                dtoks = split_kconfig_list_raw(raw_dis)
                kept_dis: List[str] = []
                idx = 0
                ok_dis = True
                while idx < len(dtoks):
                    if idx + 2 >= len(dtoks) or not dtoks[idx].isdigit() or not dtoks[idx + 2].isdigit():
                        ok_dis = False
                        break
                    count = int(dtoks[idx + 2])
                    end = idx + 3 + count
                    if end > len(dtoks):
                        ok_dis = False
                        break
                    if dtoks[idx + 1] != new_id:
                        kept_dis.extend(dtoks[idx:end])
                    idx = end
                if ok_dis:
                    lines = set_kv(list(lines), "itemsOnDisabledScreens", ",".join(kept_dis))
            out_sections.append((header, lines))
            continue

        out_sections.append((header, lines))

    # If [ScreenMapping] wasn't seen above, report 0.
    mappings_count = 0
    for header, lines in out_sections:
        if header == "[ScreenMapping]":
            raw_map = get_kv(lines, "screenMapping")
            if raw_map:
                tokens = split_kconfig_list_raw(raw_map)
                mappings_count = sum(1 for i in range(2, len(tokens), 3) if tokens[i] == new_id)
            break

    stats = {
        "screens_cloned": cloned_screens,
        "mappings_cloned": mappings_count,
    }
    return serialize_kde_rc(out_sections), stats


def backup_appletsrc(path: pathlib.Path) -> pathlib.Path:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest = BACKUP_DIR / f"plasma-org.kde.plasma.desktop-appletsrc.{stamp}"
    shutil.copy2(path, dest)
    backups = sorted(BACKUP_DIR.glob("plasma-org.kde.plasma.desktop-appletsrc.*"))
    for old in backups[:-MAX_BACKUPS]:
        try:
            old.unlink()
        except OSError:
            pass
    return dest


# =============================================================================
# State persistence (stable creation-order slots)
# =============================================================================

def load_state() -> dict:
    try:
        if STATE_FILE.exists():
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("slots", [])
                data.setdefault("pending_clone", [])
                data.setdefault("cloned", [])
                return data
    except (OSError, json.JSONDecodeError) as e:
        log(f"Failed to load state: {e}")
    return {"slots": [], "pending_clone": [], "cloned": []}


def save_state(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, STATE_FILE)


# =============================================================================
# Activity Manager & PlasmaShell D-Bus helpers
# =============================================================================

def _dbus_call(service: str, path: str, iface: str, method: str, *args: str) -> Tuple[int, str]:
    res = subprocess.run(
        ["qdbus6", "--literal", service, path, f"{iface}.{method}", *args],
        capture_output=True,
        text=True,
        timeout=10,
    )
    return res.returncode, res.stdout.strip()


def list_activities_info() -> List[Tuple[str, str]]:
    """Return [(activity_id, name), ...] from kactivitymanagerd."""
    rc, out = _dbus_call(AM_BUS, AM_PATH, AM_IFACE, "ListActivitiesWithInformation")
    if rc != 0:
        log(f"ListActivitiesWithInformation failed: {out}")
        return []
    pairs = re.findall(r'\[Argument: \(ssssi\) "([^"]+)", "([^"]*)",', out)
    return pairs


def current_activity() -> Optional[str]:
    rc, out = _dbus_call(AM_BUS, AM_PATH, AM_IFACE, "CurrentActivity")
    return out if rc == 0 and out else None


def find_base_id(activities: List[Tuple[str, str]]) -> Optional[str]:
    for aid, name in activities:
        if name == DEFAULT_BASE_NAME:
            return aid
    for aid, _ in activities:
        if aid == DEFAULT_BASE_FALLBACK_ID:
            return aid
    return activities[0][0] if activities else None


def plasma_eval(js: str) -> Tuple[int, str]:
    res = subprocess.run(
        ["qdbus6", PLASMA_BUS, PLASMA_PATH, f"{PLASMA_IFACE}.evaluateScript", js],
        capture_output=True,
        text=True,
        timeout=10,
    )
    return res.returncode, res.stdout.strip()


def wait_for_containments(new_id: str, expected_count: int, timeout: float = 8.0) -> int:
    """Wait until PlasmaShell has created desktop containments for new_id."""
    deadline = time.monotonic() + timeout
    last_count = 0
    js = (
        f"var ds = desktopsForActivity('{new_id}');"
        "var arr = [];"
        "for (var i = 0; i < ds.length; i++) { arr.push(ds[i].id + ':' + ds[i].screen); }"
        "print(arr.join(','));"
    )
    while time.monotonic() < deadline:
        rc, out = plasma_eval(js)
        if rc == 0 and out:
            items = [x for x in out.split(",") if ":" in x]
            last_count = len(items)
            if last_count >= expected_count:
                return last_count
        time.sleep(0.25)
    return last_count


class ActivitySlotsService:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state = load_state()
        self._creating = False
        self._ignore_added: set = set()
        self.sync_slots()

    def sync_slots(self) -> List[Tuple[str, str]]:
        """Reconcile stable slot order with live kactivitymanagerd activities."""
        activities = list_activities_info()
        live_map = {aid: name for aid, name in activities}
        base_id = find_base_id(activities)

        with self._lock:
            slots = [aid for aid in self._state["slots"] if aid in live_map]
            # Always pin Base at slot 1 when it exists.
            if base_id:
                slots = [base_id] + [aid for aid in slots if aid != base_id]
            for aid, _ in activities:
                if aid not in slots:
                    slots.append(aid)
            self._state["slots"] = slots
            self._state["pending_clone"] = [a for a in self._state["pending_clone"] if a in live_map]
            self._state["cloned"] = [a for a in self._state["cloned"] if a in live_map]
            save_state(self._state)

        return [(aid, live_map[aid]) for aid in slots]

    def switch_to_slot(self, slot_str: str) -> None:
        try:
            slot = int(slot_str)
        except ValueError:
            log(f"Invalid slot: {slot_str!r}")
            return
        if slot < 1:
            return
        ordered = self.sync_slots()
        if slot > len(ordered):
            log(f"Slot {slot} requested, only {len(ordered)} activity/activities exist")
            return
        aid, name = ordered[slot - 1]
        log(f"Switching to slot {slot}: {name} ({aid})")
        _dbus_call(AM_BUS, AM_PATH, AM_IFACE, "SetCurrentActivity", aid)

    def _next_activity_name(self, activities: List[Tuple[str, str]]) -> str:
        existing = {name for _, name in activities}
        n = 2
        while f"Activity {n}" in existing:
            n += 1
        return f"Activity {n}"

    def create_activity(self) -> None:
        threading.Thread(target=self._create_activity_worker, daemon=True).start()

    def _create_activity_worker(self) -> None:
        with self._lock:
            if self._creating:
                log("Already creating an activity, ignoring duplicate trigger")
                return
            self._creating = True
        try:
            activities = list_activities_info()
            base_id = find_base_id(activities)
            name = self._next_activity_name(activities)
            rc, new_id = _dbus_call(AM_BUS, AM_PATH, AM_IFACE, "AddActivity", name)
            if rc != 0 or not new_id:
                log(f"AddActivity({name!r}) failed: {new_id}")
                notify("Activity creation failed", new_id)
                return

            with self._lock:
                self._ignore_added.add(new_id)
                if new_id not in self._state["slots"]:
                    self._state["slots"].append(new_id)
                save_state(self._state)

            log(f"Created {name} ({new_id}); switching to create containments")
            _dbus_call(AM_BUS, AM_PATH, AM_IFACE, "SetCurrentActivity", new_id)

            if base_id and new_id != base_id:
                self._clone_activity_impl(base_id, new_id, name)
            else:
                notify(f"Created {name}")
        finally:
            with self._lock:
                self._creating = False

    def remove_current_activity(self) -> None:
        activities = list_activities_info()
        if len(activities) <= 1:
            log("Refusing to remove the only activity")
            notify("Cannot remove activity", "Only one activity remains.")
            return
        cur = current_activity()
        base_id = find_base_id(activities)
        if not cur:
            return
        if cur == base_id:
            log("Refusing to remove Base activity via shortcut")
            notify("Protected activity", "Remove Base manually in System Settings if you really want to.")
            return

        target = base_id or next(aid for aid, _ in activities if aid != cur)
        name = dict(activities).get(cur, cur)
        log(f"Removing {name} ({cur}), switching to {target} first")
        _dbus_call(AM_BUS, AM_PATH, AM_IFACE, "SetCurrentActivity", target)
        time.sleep(0.15)
        _dbus_call(AM_BUS, AM_PATH, AM_IFACE, "RemoveActivity", cur)
        self.sync_slots()
        notify("Activity removed", name)

    def clone_activity(self, activity_id: str) -> None:
        threading.Thread(
            target=self._clone_manual_worker, args=(activity_id,), daemon=True
        ).start()

    def _clone_manual_worker(self, activity_id: str) -> None:
        activities = list_activities_info()
        base_id = find_base_id(activities)
        if not base_id or activity_id == base_id:
            return
        name = dict(activities).get(activity_id, activity_id)
        self._clone_activity_impl(base_id, activity_id, name)

    def _clone_activity_impl(self, base_id: str, new_id: str, name: str) -> None:
        # Determine how many desktop screens Base has from appletsrc.
        try:
            current_text = APPLETS_RC.read_text(encoding="utf-8")
            expected_screens = len(find_desktop_containments(parse_kde_rc(current_text), base_id))
        except OSError as e:
            log(f"Failed to read {APPLETS_RC}: {e}")
            return

        if expected_screens == 0:
            log(f"Base activity {base_id} has no desktop containments; skipping clone")
            return

        found = wait_for_containments(new_id, expected_screens, timeout=8.0)
        log(f"Containments ready for {name} ({new_id}): {found}/{expected_screens}")
        if found == 0:
            log(f"Timed out waiting for containments on {new_id}; leaving pending")
            with self._lock:
                if new_id not in self._state["pending_clone"]:
                    self._state["pending_clone"].append(new_id)
                    save_state(self._state)
            return

        # Stop plasmashell so it flushes the new containments and stops holding
        # ScreenMapper in memory, patch appletsrc atomically, then restart it.
        restarted = False
        try:
            log("Stopping plasma-plasmashell.service to apply cloned desktop & ScreenMapping")
            subprocess.run(
                ["systemctl", "--user", "stop", "plasma-plasmashell.service"],
                check=False,
                timeout=15,
            )
            text = APPLETS_RC.read_text(encoding="utf-8")
            new_text, stats = clone_activity_in_appletsrc(text, base_id, new_id)
            backup_path = backup_appletsrc(APPLETS_RC)
            tmp = APPLETS_RC.with_suffix(".activity-clone.tmp")
            tmp.write_text(new_text, encoding="utf-8")
            os.replace(tmp, APPLETS_RC)
            log(
                f"Cloned Base -> {name} ({new_id}): "
                f"{stats['screens_cloned']} screens, {stats['mappings_cloned']} icon mappings "
                f"(backup: {backup_path.name})"
            )
            with self._lock:
                if new_id not in self._state["cloned"]:
                    self._state["cloned"].append(new_id)
                self._state["pending_clone"] = [a for a in self._state["pending_clone"] if a != new_id]
                save_state(self._state)
            notify(
                f"Created {name}",
                f"Cloned {stats['screens_cloned']} screens and {stats['mappings_cloned']} desktop shortcuts from Base.",
            )
        except Exception as e:
            log(f"Clone failed for {name} ({new_id}): {e}")
            notify("Activity clone failed", str(e))
        finally:
            subprocess.run(
                ["systemctl", "--user", "start", "plasma-plasmashell.service"],
                check=False,
                timeout=15,
            )
            restarted = True
        if restarted:
            log("plasma-plasmashell.service restarted")

    def on_activity_added(self, aid: str) -> None:
        activities = list_activities_info()
        base_id = find_base_id(activities)
        with self._lock:
            if self._creating or aid in self._ignore_added:
                self._ignore_added.discard(aid)
                return
            if aid not in self._state["slots"]:
                self._state["slots"].append(aid)
            if aid != base_id and aid not in self._state["cloned"] and aid not in self._state["pending_clone"]:
                self._state["pending_clone"].append(aid)
            save_state(self._state)
        log(f"Activity added externally: {aid} (queued to clone from Base when opened)")
        # If Plasma already switched to it immediately, trigger cloning.
        if current_activity() == aid and aid != base_id:
            self.on_current_activity_changed(aid)

    def on_current_activity_changed(self, aid: str) -> None:
        with self._lock:
            if self._creating or aid not in self._state["pending_clone"] or aid in self._state["cloned"]:
                return
            self._state["pending_clone"] = [a for a in self._state["pending_clone"] if a != aid]
            save_state(self._state)
        log(f"Switching to uncloned new activity {aid}; cloning from Base")
        self.clone_activity(aid)

    def on_activity_removed(self, aid: str) -> None:
        with self._lock:
            self._state["slots"] = [a for a in self._state["slots"] if a != aid]
            self._state["pending_clone"] = [a for a in self._state["pending_clone"] if a != aid]
            self._state["cloned"] = [a for a in self._state["cloned"] if a != aid]
            save_state(self._state)
        log(f"Activity removed: {aid}")

    def list_slots_json(self) -> str:
        ordered = self.sync_slots()
        return json.dumps(
            [{"slot": i + 1, "id": aid, "name": name} for i, (aid, name) in enumerate(ordered)]
        )


def run_daemon() -> None:
    import gi
    gi.require_version("Gio", "2.0")
    from gi.repository import Gio, GLib

    service = ActivitySlotsService()
    loop = GLib.MainLoop()

    node_info = Gio.DBusNodeInfo.new_for_xml(INTROSPECTION_XML)
    iface_info = node_info.interfaces[0]

    def on_method_call(connection, sender, object_path, interface_name, method_name, parameters, invocation):
        try:
            if method_name == "SwitchToSlot":
                slot_str = parameters.unpack()[0]
                service.switch_to_slot(slot_str)
                invocation.return_value(None)
            elif method_name == "CreateActivity":
                service.create_activity()
                invocation.return_value(None)
            elif method_name == "RemoveCurrentActivity":
                service.remove_current_activity()
                invocation.return_value(None)
            elif method_name == "CloneActivity":
                aid = parameters.unpack()[0]
                service.clone_activity(aid)
                invocation.return_value(None)
            elif method_name == "ListSlots":
                invocation.return_value(GLib.Variant("(s)", (service.list_slots_json(),)))
            else:
                invocation.return_dbus_error(
                    f"{IFACE_NAME}.UnknownMethod", f"Unknown method {method_name}"
                )
        except Exception as e:
            log(f"Error handling {method_name}: {e}")
            invocation.return_dbus_error(f"{IFACE_NAME}.Error", str(e))

    def on_bus_acquired(connection, name):
        connection.register_object(OBJ_PATH, iface_info, on_method_call, None, None)

        def on_am_signal(conn, sender, path, iface, signal_name, params):
            aid = params.unpack()[0]
            if signal_name == "ActivityAdded":
                service.on_activity_added(aid)
            elif signal_name == "CurrentActivityChanged":
                service.on_current_activity_changed(aid)
            elif signal_name == "ActivityRemoved":
                service.on_activity_removed(aid)

        connection.signal_subscribe(
            AM_BUS, AM_IFACE, None, AM_PATH, None,
            Gio.DBusSignalFlags.NONE, on_am_signal,
        )
        log(f"Listening on {BUS_NAME} {OBJ_PATH} and subscribed to {AM_IFACE}")

    def on_name_lost(connection, name):
        log(f"Lost D-Bus name {name}; exiting")
        loop.quit()

    Gio.bus_own_name(
        Gio.BusType.SESSION,
        BUS_NAME,
        Gio.BusNameOwnerFlags.NONE,
        on_bus_acquired,
        None,
        on_name_lost,
    )
    loop.run()


def main() -> None:
    parser = argparse.ArgumentParser(description="KDE Plasma fixed activity slots daemon")
    parser.add_argument("--list", action="store_true", help="Print current activity slot order")
    parser.add_argument(
        "--clone-file",
        nargs=3,
        metavar=("SRC", "DEST", "NEW_ID"),
        help="Offline dry-run: clone Base inside SRC appletsrc to NEW_ID and write DEST",
    )
    parser.add_argument("--base-id", default=DEFAULT_BASE_FALLBACK_ID)
    args = parser.parse_args()

    if args.clone_file:
        src, dest, new_id = args.clone_file
        text = pathlib.Path(src).read_text(encoding="utf-8")
        out, stats = clone_activity_in_appletsrc(text, args.base_id, new_id)
        pathlib.Path(dest).write_text(out, encoding="utf-8")
        print(json.dumps(stats))
        return

    if args.list:
        svc = ActivitySlotsService()
        print(svc.list_slots_json())
        return

    run_daemon()


if __name__ == "__main__":
    main()
