// Fixed activity slot shortcuts in Window Management.
// Registers Switch to Activity 1..20, Create New Activity, and Remove Current
// Activity regardless of how many activities currently exist. Slot resolution,
// creation, removal, and cloning Base's wallpaper/desktop layout are handled
// by activity-slots-daemon.py over D-Bus (com.local.ActivitySlots).

const SLOT_COUNT = 20;
const BUS = "com.local.ActivitySlots";
const PATH = "/ActivitySlots";
const IFACE = "com.local.ActivitySlots";

function makeSlotHandler(slot) {
    return function () {
        // Pass slot as string to avoid JS number -> D-Bus double/int mismatch.
        callDBus(BUS, PATH, IFACE, "SwitchToSlot", String(slot));
    };
}

for (let i = 1; i <= SLOT_COUNT; i++) {
    const label = "Switch to Activity " + i;
    registerShortcut(label, label, "", makeSlotHandler(i));
}

registerShortcut(
    "Create New Activity",
    "Create New Activity (clone Base wallpaper & desktop)",
    "",
    function () {
        callDBus(BUS, PATH, IFACE, "CreateActivity");
    }
);

registerShortcut(
    "Remove Current Activity",
    "Remove Current Activity (never removes Base)",
    "",
    function () {
        callDBus(BUS, PATH, IFACE, "RemoveCurrentActivity");
    }
);
