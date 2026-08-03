#!/usr/bin/env bash
# Build all agent-compose node binaries (execution + management) for every
# supported OS/arch into ``dist/``. Each binary is named after its role so the
# install scripts and the ``_NODE_BIN_NAME_RE`` regex can find it:
#
#   node-execution-<os>-<arch>[.exe]
#   agent-compose-node-management-<os>-<arch>[.exe]
#
# Run from the repo root:
#   bash nodes/build.sh
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DIST="$HERE/dist"
rm -rf "$DIST"
mkdir -p "$DIST"

# Version stamped into both binaries' main.buildVersion via -ldflags -X. Prefer
# an explicit VERSION env (a release tag); otherwise derive <utc-date>-<short-sha>
# from git so every build self-identifies. The node reports this as the
# client_version capability label the console shows.
VERSION="${VERSION:-}"
if [ -z "$VERSION" ]; then
  SHA="$(git -C "$HERE" rev-parse --short HEAD 2>/dev/null || echo unknown)"
  VERSION="$(date -u +%Y%m%d)-$SHA"
fi
echo "version: $VERSION"

# role:label  ->  import-path
ROLES="execution:node-execution management:agent-compose-node-management"
# os/arch pairs
TARGETS="linux:amd64 linux:arm64 darwin:amd64 darwin:arm64 windows:amd64 windows:arm64"

for role_pair in $ROLES; do
  role="${role_pair%%:*}"
  label="${role_pair##*:}"
  for ta in $TARGETS; do
    os="${ta%%:*}"
    arch="${ta##*:}"
    ext=""
    [ "$os" = "windows" ] && ext=".exe"
    out="$DIST/$label-$os-$arch$ext"
    echo "building $out"
    ( cd "$HERE" && GOOS="$os" GOARCH="$arch" go build -ldflags="-s -w -X main.buildVersion=$VERSION" -o "$out" "./$role" )
  done
done

# Stamp the built version into dist/VERSION so the server can read the latest
# available node version (see nodes_service.latest_node_version) and offer a
# self-upgrade to nodes still reporting an older client_version.
printf '%s\n' "$VERSION" > "$DIST/VERSION"

echo "checksums"
( cd "$DIST" && sha256sum -- * > checksums-sha256.txt )

echo "done; artifacts in $DIST:"
ls -la "$DIST"
