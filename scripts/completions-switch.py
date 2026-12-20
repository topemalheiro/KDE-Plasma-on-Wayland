#!/usr/bin/env python3
"""Switch VS Code's inline (Tab) completions between GitHub Copilot and a local
llama.cpp model (llama.vscode extension + the llama-fim user service on :8012).

  completions-switch auto     # Copilot while its free quota lasts, else local
  completions-switch copilot  # force Copilot
  completions-switch local    # force the local model
  completions-switch status   # show the quota, the server and the current mode

`auto` runs from the completions-switch.timer every 30 minutes and at login.
VS Code picks up settings.json changes live, no reload needed.
"""
import json, re, subprocess, sys, urllib.request
from pathlib import Path

SETTINGS = Path.home() / ".config/Code/User/settings.json"
ENDPOINT = "http://127.0.0.1:8012"


def copilot_quota():
    """(has_quota, remaining, entitlement, reset_date) for completions, or None."""
    try:
        out = subprocess.run(["gh", "api", "/copilot_internal/user"],
                             capture_output=True, text=True, timeout=20, check=True).stdout
        u = json.loads(out)
        c = u["quota_snapshots"]["completions"]
        return (c.get("unlimited") or c.get("has_quota", False),
                c.get("remaining"), c.get("entitlement"), u.get("quota_reset_date"))
    except Exception:
        return None


def local_up():
    try:
        with urllib.request.urlopen(ENDPOINT + "/health", timeout=3) as r:
            return r.status == 200
    except Exception:
        return False


def set_key(text, key, value):
    """Set a top-level key in VS Code's JSONC settings without touching the rest."""
    line = f'"{key}": {json.dumps(value)},'
    pat = re.compile(r'^(\s*)"' + re.escape(key) + r'"\s*:\s*(\{[^{}]*\}|[^,\n]*),?[ \t]*$', re.M)
    if pat.search(text):
        return pat.sub(lambda m: m.group(1) + line, text, count=1)
    return re.sub(r'^\{', '{\n  ' + line, text, count=1)


def apply(mode):
    text = SETTINGS.read_text()
    copilot = mode == "copilot"
    text = set_key(text, "github.copilot.enable", {"*": copilot})
    text = set_key(text, "llama-vscode.enabled", not copilot)
    text = set_key(text, "llama-vscode.endpoint", ENDPOINT)
    text = set_key(text, "editor.inlineSuggest.enabled", True)
    SETTINGS.write_text(text)


def current():
    t = SETTINGS.read_text()
    m = re.search(r'"llama-vscode\.enabled"\s*:\s*(true|false)', t)
    return "local" if m and m.group(1) == "true" else "copilot"


def notify(msg):
    subprocess.run(["notify-send", "-a", "Completions", "-i", "code", "Completions", msg],
                   capture_output=True)


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "status"
    if mode == "status":
        q = copilot_quota()
        print("Copilot completions:", "unknown (gh api failed)" if q is None
              else f"{q[1]}/{q[2]} left, resets {q[3]}")
        print("Local server:", "up" if local_up() else "down", ENDPOINT)
        print("Current mode:", current())
        return
    if mode == "auto":
        q = copilot_quota()
        if q is not None and q[0]:
            mode = "copilot"
        elif local_up():
            mode = "local"
        else:
            mode = "copilot"  # nothing local to fall back on
        if mode == current():
            return
        apply(mode)
        notify(f"Switched to {'GitHub Copilot' if mode == 'copilot' else 'the local model'}")
        print(mode)
        return
    if mode not in ("copilot", "local"):
        sys.exit(__doc__)
    apply(mode)
    print(mode)


if __name__ == "__main__":
    main()
