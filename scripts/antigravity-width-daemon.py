#!/usr/bin/env python3
"""Keep the Antigravity VS Code extension chat and input box full-width.

Antigravity serves its extension UI from the `agy` binary into a nested
localhost iframe (`http://127.0.0.1:<port>/c/...?extensionView=true`), where an
inline stylesheet sets `--max-conversation-width: 48rem` and
`--max-artifact-width: 56rem`. There is no extension setting or editable CSS
file on disk, so this injects a tiny `<style id="antigravity-full-width">` tag
into each open Antigravity iframe over VS Code's local CDP debugging port.

Usage:
    antigravity-width-daemon.py                  # Poll continuously (for systemd)
    antigravity-width-daemon.py --once           # Inject into current iframes and exit
    antigravity-width-daemon.py --toggle-record  # Toggle voice memo in the active Antigravity panel
    antigravity-width-daemon.py --find-record    # Dry-run: print which panel --toggle-record would click
"""

import argparse
import base64
import hashlib
import json
import os
import random
import re
import socket
import struct
import sys
import time
import urllib.parse
import urllib.request

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
STYLE_ID = "antigravity-full-width"
POLL_INTERVAL = 1.5

# Clear the left-edge dot rail (left: 8px, width: 28px -> ends at 36px) inside
# the conversation container (which already has 16px left padding -> 16+24=40px).
FULL_WIDTH_CSS = """
:root {
  --max-conversation-width: 100% !important;
  --max-artifact-width: 100% !important;
}
div.mx-auto.w-full[style*="--max-conversation-width"] {
  padding-left: 24px !important;
  box-sizing: border-box !important;
}
""".strip()

INJECT_JS = f"""(() => {{
  let s = document.getElementById({json.dumps(STYLE_ID)});
  const css = {json.dumps(FULL_WIDTH_CSS)};
  if (s) {{
    if (s.textContent !== css) {{
      s.textContent = css;
      return 'updated';
    }}
    return 'already';
  }}
  if (!document.head) return 'no-head';
  s = document.createElement('style');
  s.id = {json.dumps(STYLE_ID)};
  s.textContent = css;
  document.head.appendChild(s);
  return 'injected';
}})()"""

ANTIGRAVITY_IFRAME_RE = re.compile(r"^http://127\.0\.0\.1:\d+/.*extensionView=true")
RECORD_BTN_SELECTOR = 'button[data-tooltip-id="input-send-button-record-tooltip"]'

TOGGLE_RECORD_JS = f"""(() => {{
  const btn = document.querySelector({json.dumps(RECORD_BTN_SELECTOR)});
  if (!btn) return 'no-button';
  if (btn.disabled) return 'disabled';
  btn.click();
  return 'clicked:' + (btn.getAttribute('aria-label') || '');
}})()"""

INSPECT_RECORD_JS = f"""(() => {{
  const btn = document.querySelector({json.dumps(RECORD_BTN_SELECTOR)});
  return {{
    hasFocus: document.hasFocus(),
    visibility: document.visibilityState,
    hasButton: !!btn,
    disabled: btn ? !!btn.disabled : null,
    ariaLabel: btn ? btn.getAttribute('aria-label') : null,
  }};
}})()"""


def _strip_jsonc(text: str) -> str:
    text = re.sub(r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/', lambda m: m.group(1) or "", text, flags=re.S)
    return re.sub(r'("(?:\\.|[^"\\])*")|,(\s*[}\]])', lambda m: m.group(1) or m.group(2), text)


def get_cdp_port() -> int:
    home = os.path.expanduser("~")
    for port_file in (
        os.path.join(home, ".config", "Code", "DevToolsActivePort"),
        os.path.join(home, ".config", "VSCodium", "DevToolsActivePort"),
        os.path.join(home, ".config", "Code - OSS", "DevToolsActivePort"),
    ):
        if os.path.exists(port_file):
            try:
                with open(port_file, "r", encoding="utf-8") as f:
                    port = int(f.readline().strip())
                    if port > 0:
                        return port
            except (OSError, ValueError):
                pass

    for argv_file in (
        os.path.join(home, ".vscode", "argv.json"),
        os.path.join(home, ".vscode-oss", "argv.json"),
        os.path.join(home, ".vscode-insiders", "argv.json"),
    ):
        if os.path.exists(argv_file):
            try:
                with open(argv_file, "r", encoding="utf-8") as f:
                    data = json.loads(_strip_jsonc(f.read()))
                port = data.get("remote-debugging-port")
                if port:
                    return int(str(port))
            except (OSError, ValueError, json.JSONDecodeError):
                pass
    return 9222


class _MinimalWS:
    def __init__(self, url: str, timeout: float = 3.0):
        m = re.match(r"ws://([^/:]+)(?::(\d+))?(.*)", url)
        if not m:
            raise ValueError(f"Unsupported WebSocket URL: {url}")
        host, port, path = m.group(1), int(m.group(2) or 80), m.group(3) or "/"
        self.sock = socket.create_connection((host, port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("WebSocket handshake closed")
            resp += chunk
        header = resp.split(b"\r\n\r\n", 1)[0]
        expected = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest())
        if b"101" not in header.split(b"\r\n", 1)[0] or expected not in header:
            raise ConnectionError("WebSocket handshake failed")

    def _recv_exact(self, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("WebSocket closed")
            buf += chunk
        return buf

    def send_text(self, text: str) -> None:
        data = text.encode("utf-8")
        mask = struct.pack("<I", random.getrandbits(32))
        n = len(data)
        if n < 126:
            hdr = struct.pack("!BB", 0x81, 0x80 | n)
        elif n < 65536:
            hdr = struct.pack("!BBH", 0x81, 0x80 | 126, n)
        else:
            hdr = struct.pack("!BBQ", 0x81, 0x80 | 127, n)
        self.sock.sendall(hdr + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def recv_text(self) -> str:
        while True:
            b1, b2 = self._recv_exact(2)
            opcode = b1 & 0x0F
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if (b2 & 0x80) else None
            payload = self._recv_exact(length)
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x08:
                raise ConnectionError("WebSocket closed by server")
            if opcode == 0x09:
                self.sock.sendall(struct.pack("!BB", 0x8A, 0) + payload)
                continue
            if opcode in (0x01, 0x02):
                return payload.decode("utf-8")

    def evaluate(self, expression: str):
        msg_id = 1
        self.send_text(json.dumps({
            "id": msg_id,
            "method": "Runtime.evaluate",
            "params": {"expression": expression, "returnByValue": True},
        }))
        while True:
            data = json.loads(self.recv_text())
            if data.get("id") == msg_id:
                return data.get("result", {}).get("result", {}).get("value")

    def close(self) -> None:
        try:
            self.sock.sendall(struct.pack("!BB", 0x88, 0))
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def inject_once(verbose: bool = False) -> int:
    port = get_cdp_port()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=2) as resp:
            targets = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return 0

    changed = 0
    for target in targets:
        if target.get("type") != "iframe":
            continue
        url = target.get("url", "")
        ws_url = target.get("webSocketDebuggerUrl")
        if not ws_url or not ANTIGRAVITY_IFRAME_RE.match(url):
            continue
        ws = None
        try:
            ws = _MinimalWS(ws_url, timeout=3.0)
            result = ws.evaluate(INJECT_JS)
            if result in ("injected", "updated"):
                changed += 1
                print(f"[antigravity-width] {result}: {target.get('id', '')[:8]} {url.split('?')[0]}", flush=True)
            elif verbose:
                print(f"[antigravity-width] {result}: {target.get('id', '')[:8]} {url.split('?')[0]}", flush=True)
        except Exception:
            if verbose:
                print(f"[antigravity-width] failed: {target.get('id', '')[:8]}", file=sys.stderr, flush=True)
        finally:
            if ws:
                ws.close()
    return changed


def _ws_eval(ws_url: str, expression: str, timeout: float = 2.0):
    ws = _MinimalWS(ws_url, timeout=timeout)
    try:
        return ws.evaluate(expression)
    finally:
        ws.close()


def _find_owner_page(target: dict, by_id: dict) -> dict | None:
    cur = target
    seen = set()
    while cur:
        cid = cur.get("id")
        if cid in seen:
            break
        seen.add(cid)
        if cur.get("type") == "page":
            return cur
        pid = cur.get("parentId")
        cur = by_id.get(pid) if pid else None
    return None


def _select_record_target(
    window_title: str | None = None,
    workspace_uri: str | None = None,
) -> tuple[dict, dict | None, dict] | None:
    port = get_cdp_port()
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=2) as resp:
        targets = json.loads(resp.read().decode("utf-8"))

    by_id = {t.get("id"): t for t in targets if t.get("id")}
    candidates = []
    page_focus_cache: dict[str, bool] = {}

    for target in targets:
        if target.get("type") != "iframe":
            continue
        url = target.get("url", "")
        ws_url = target.get("webSocketDebuggerUrl")
        if not ws_url or not ANTIGRAVITY_IFRAME_RE.match(url):
            continue
        owner = _find_owner_page(target, by_id)
        try:
            info = _ws_eval(ws_url, INSPECT_RECORD_JS, timeout=2.0) or {}
        except Exception:
            continue
        if not info.get("hasButton"):
            continue
        page_focused = False
        if owner and owner.get("webSocketDebuggerUrl"):
            oid = owner.get("id", "")
            if oid not in page_focus_cache:
                try:
                    page_focus_cache[oid] = bool(
                        _ws_eval(owner["webSocketDebuggerUrl"], "document.hasFocus()", timeout=1.5)
                    )
                except Exception:
                    page_focus_cache[oid] = False
            page_focused = page_focus_cache[oid]
        candidates.append((target, owner, info, page_focused))

    if not candidates:
        return None

    def _rank_sort(items):
        items.sort(key=lambda c: (
            0 if c[2].get("hasFocus") else 1,
            0 if c[3] else 1,
            0 if c[2].get("visibility") == "visible" else 1,
        ))
        return items[0] if items else None

    if window_title or workspace_uri:
        chosen = None
        if window_title:
            wt = window_title.strip()
            matches = [c for c in candidates if c[1] is not None and wt in (c[1].get("title") or "")]
            chosen = _rank_sort(matches)
        if not chosen and workspace_uri:
            raw_uri = workspace_uri.strip()
            enc_uri = urllib.parse.quote(raw_uri, safe="")
            matches = [
                c for c in candidates
                if raw_uri in (c[0].get("url") or "") or enc_uri in (c[0].get("url") or "")
            ]
            chosen = _rank_sort(matches)
        if not chosen:
            return None
    else:
        chosen = _rank_sort(list(candidates))
        if not chosen:
            return None

    target, owner, info, _ = chosen
    return target, owner, info


def toggle_record(
    window_title: str | None = None,
    workspace_uri: str | None = None,
    dry_run: bool = False,
) -> int:
    try:
        selected = _select_record_target(window_title=window_title, workspace_uri=workspace_uri)
    except Exception as exc:
        print(f"[antigravity-voice] CDP error: {exc}", file=sys.stderr, flush=True)
        return 1
    if not selected:
        print("[antigravity-voice] no Antigravity iframe with record button found", file=sys.stderr, flush=True)
        return 1
    target, owner, info = selected
    owner_title = owner.get("title") if owner else None
    if dry_run:
        print(json.dumps({
            "iframeId": target.get("id"),
            "ownerTitle": owner_title,
            "url": target.get("url"),
            "button": info,
        }), flush=True)
        return 0
    result = _ws_eval(target["webSocketDebuggerUrl"], TOGGLE_RECORD_JS, timeout=2.0)
    print(f"[antigravity-voice] {result} ({owner_title or target.get('id', '')[:8]})", flush=True)
    return 0 if isinstance(result, str) and result.startswith("clicked:") else 1


def main() -> None:
    parser = argparse.ArgumentParser(description="Widen Antigravity VS Code extension chat panels")
    parser.add_argument("--once", action="store_true", help="Inject into currently open panels and exit")
    parser.add_argument("--toggle-record", action="store_true", help="Toggle voice memo recording in active Antigravity panel")
    parser.add_argument("--find-record", action="store_true", help="Dry-run target selection for --toggle-record")
    parser.add_argument("--window-title", default=None, help="Owning VS Code window title hint for target selection")
    parser.add_argument("--workspace-uri", default=None, help="Workspace URI hint for target selection")
    args = parser.parse_args()

    if args.toggle_record or args.find_record:
        sys.exit(toggle_record(
            window_title=args.window_title,
            workspace_uri=args.workspace_uri,
            dry_run=args.find_record,
        ))

    if args.once:
        inject_once(verbose=True)
        return

    while True:
        inject_once()
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
