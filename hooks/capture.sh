#!/usr/bin/env bash
# Capture hook for UserPromptSubmit, PostToolUse, PostToolUseFailure.
# Gate first: no state file for this Claude process means no session of it
# started in an enabled repo. Exit before reading stdin or starting python.
[ -e "${CODE_SEARCH_HOME:-$HOME/.code-search}/state/sessions/$PPID.json" ] || exit 0
PLUGIN_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# python -m puts the current directory first on sys.path. The hook starts in
# the user's project, and a project with its own "engine" package would be
# imported (and run) in place of ours: start python from the plugin root.
cd "$PLUGIN_ROOT" || exit 0
PYTHONPATH="${PLUGIN_ROOT}${PYTHONPATH:+:$PYTHONPATH}" exec python3 -m engine.capture
