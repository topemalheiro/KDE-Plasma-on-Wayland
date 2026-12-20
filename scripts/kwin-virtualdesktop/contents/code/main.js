// Create new virtual desktop at the end
function createDesktop() {
    const desktops = workspace.desktops;
    const lastDesktop = desktops[desktops.length - 1];
    workspace.createDesktop(lastDesktop, "");
}

// Remove current virtual desktop
function removeCurrentDesktop() {
    const current = workspace.currentDesktop;
    if (workspace.desktops.length > 1) {
        workspace.removeDesktop(current);
    }
}

// Register global shortcuts (unbound by default; assign in Window Management)
registerShortcut("Create New Virtual Desktop", "Create New Virtual Desktop", "", createDesktop);
registerShortcut("Remove Current Virtual Desktop", "Remove Current Virtual Desktop", "", removeCurrentDesktop);
