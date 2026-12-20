'use strict';

const { execFile } = require('child_process');
const path = require('path');
const os = require('os');
const vscode = require('vscode');

const DAEMON_SCRIPT = path.join(
  os.homedir(),
  'Projects',
  'KDE-Plasma-on-Wayland-and-X11',
  'scripts',
  'antigravity-width-daemon.py'
);

function runToggle(args) {
  return new Promise((resolve) => {
    execFile('/usr/bin/python3', args, { timeout: 5000 }, (err, stdout, stderr) => {
      resolve({ ok: !err, stdout: (stdout || '').trim(), stderr: (stderr || '').trim() });
    });
  });
}

function buildArgs() {
  const args = [DAEMON_SCRIPT, '--toggle-record'];
  const activeEditor = vscode.window.activeTextEditor;
  const workspaceName = vscode.workspace.name;
  const activeName = activeEditor && activeEditor.document && activeEditor.document.fileName
    ? path.basename(activeEditor.document.fileName)
    : null;

  if (activeName && workspaceName) {
    args.push('--window-title', `${activeName} - ${workspaceName} - Visual Studio Code`);
  } else if (workspaceName) {
    args.push('--window-title', `${workspaceName} - Visual Studio Code`);
  }

  const folders = vscode.workspace.workspaceFolders;
  if (folders && folders.length > 0) {
    args.push('--workspace-uri', folders[0].uri.toString());
  }
  return args;
}

function activate(context) {
  let busy = false;
  const disposable = vscode.commands.registerCommand('antigravityVoice.toggleRecord', async () => {
    if (busy) {
      return;
    }
    busy = true;
    try {
      const args = buildArgs();
      let res = await runToggle(args);
      if (!res.ok) {
        // Panel may be hidden/not mounted in this window; focus it and retry once.
        try {
          await vscode.commands.executeCommand('antigravity.panel.focus');
          await new Promise((r) => setTimeout(r, 250));
          res = await runToggle(args);
        } catch (_) {
          // Ignore focus errors if Antigravity isn't installed in this profile.
        }
      }
      if (!res.ok) {
        vscode.window.setStatusBarMessage(
          `Antigravity voice toggle failed: ${res.stderr || res.stdout || 'panel not found'}`,
          4000
        );
      }
    } finally {
      busy = false;
    }
  });
  context.subscriptions.push(disposable);
}

function deactivate() {}

module.exports = { activate, deactivate };
