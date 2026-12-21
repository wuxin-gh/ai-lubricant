#!/bin/sh
# Install the Capy agent CLI so Orca's own "is it installed" detection finds it.
#
# Orca lists an agent when its `detectCmd` executable is on the runtime PATH. We link
# our launcher under a built-in agent id that is NOT otherwise installed (default: devin).
# Orca launches `devin acp --process-model in-process` — our launcher sees the `acp`
# subcommand and runs the ACP server (acp.ts), which returns Capy's cloud models inside
# the ACP `session/new` configOptions (where Orca reads a chat agent's model catalog) and
# streams replies back as `agent_message_chunk` notifications. No Settings change needed.
#
# Usage: sh install.sh [agent-id] [bin-dir]
#   agent-id defaults to "devin" (chat-type agent whose contract is ACP over stdio).
set -e

HERE="$(cd "$(dirname "$0")" && pwd)"
AGENT="${1:-devin}"
BIN="${2:-/usr/local/bin}"

chmod +x "$HERE/capy-agent.mjs"
printf 'Linking: %s/%s -> %s/capy-agent.mjs\n' "$BIN" "$AGENT" "$HERE"
ln -sf "$HERE/capy-agent.mjs" "$BIN/$AGENT"

# Keep a human-readable name too (not detected as any agent, only for manual use).
ln -sf "$HERE/capy-agent.mjs" "$BIN/capy-agent"

printf 'Done. Orca should now detect "%s" (devin) as installed — no Settings change needed.\n' "$AGENT"
printf 'Verify: orca agent installed --json  (look for "devin")\n' "$AGENT"
