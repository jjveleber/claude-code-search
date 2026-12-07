#!/usr/bin/env bash
# Capture hook for UserPromptSubmit, PostToolUse, PostToolUseFailure.
# Gate first: no state file for this Claude process means no session of it
# started in an enabled repo. Exit before reading stdin or starting python.
[ -e "${CODE_SEARCH_HOME:-$HOME/.code-search}/state/sessions/$PPID.json" ] || exit 0
PLUGIN_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHONPATH="${PLUGIN_ROOT}${PYTHONPATH:+:$PYTHONPATH}" exec python3 -m engine.capture
