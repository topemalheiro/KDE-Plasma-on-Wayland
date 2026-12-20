#!/usr/bin/env bash
# Widen the Claude Code VS Code extension chat transcript and input box to fill
# the sidebar (covers both legacy index.css and newLook.css).
#
# The webview lives in an iframe, so workbench CSS (custom-ui-style et al.)
# cannot reach it -- the extension's own stylesheets have to be patched.
# Extension updates ship fresh CSS, so this re-runs via claude-code-width.path.
#
# Targets:
#   1. Any rule block containing both "margin:0 auto" and "max-width:<N>px"
#      (the chat input wrapper, permissions container, banners, etc.).
#   2. The new-look layout variables "--app-column" and "--app-box-column"
#      (even claudeCode.transcriptWidth="full" keeps the input box at 680px).
#
# Matching on those patterns rather than hashed class names survives builds.

set -euo pipefail

EXT_GLOB="${HOME}/.vscode/extensions/anthropic.claude-code-*"
patched=0
found=0

patch_css() {
    local css="$1"
    [ -f "$css" ] || return 0
    found=$((found + 1))

    # Check whether anything still needs patching (idempotent).
    if ! perl -0777 -ne '
        my $hit = 0;
        while (/(\{[^{}]*\})/g) {
            my $b = $1;
            if ($b =~ /margin:\s*0 auto/ && $b =~ /max-width:\s*\d+px/) { $hit = 1; last; }
            if ($b =~ /--app-column\s*:\s*(?!100%\s*[;}])[^;}]+/) { $hit = 1; last; }
            if ($b =~ /--app-box-column\s*:\s*(?!100%\s*[;}])[^;}]+/) { $hit = 1; last; }
        }
        exit($hit ? 0 : 1);
    ' "$css"; then
        echo "already widened: $css"
        return 0
    fi

    [ -f "$css.orig" ] || cp -p "$css" "$css.orig"

    perl -0777 -pi -e '
        BEGIN {
            $col_re = qr/(--app-column\s*:\s*)(?!100%\s*[;}])[^;}]+/;
            $box_re = qr/(--app-box-column\s*:\s*)(?!100%\s*[;}])[^;}]+/;
        }
        s{\{[^{}]*\}}{
            my $b = $&;
            $b =~ s|max-width:\s*\d+px|max-width:100%|g if $b =~ m|margin:\s*0 auto|;
            $b =~ s|$col_re|${1}100%|g;
            $b =~ s|$box_re|${1}100%|g;
            $b
        }ge
    ' "$css"

    echo "patched: $css  (backup at ${css##*/}.orig)"
    patched=$((patched + 1))
}

shopt -s nullglob
for ext in $EXT_GLOB; do
    patch_css "$ext/webview/index.css"
    patch_css "$ext/webview/newLook.css"
done

if [ "$found" -eq 0 ]; then
    echo "no anthropic.claude-code-* extension CSS found under ~/.vscode/extensions" >&2
    exit 1
fi

if [ "$patched" -gt 0 ]; then
    echo "Done -- reload VS Code (Ctrl+Shift+P -> Developer: Reload Window)."
fi
