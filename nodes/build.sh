#!/usr/bin/env bash
# Build all agent-compose node binaries (execution + management) for every
# supported OS/arch into ``dist/``, and optionally package the agent-compose
# JavaScript runtime as a per-platform tarball.
#
# Artifact names are the contract shared by three consumers: the install
# scripts, ``node_server/binaries.py:_NODE_BIN_NAME_RE``, and the marketplace
# node-version uploader (which derives role/platform/arch from the filename).
# The script asserts every produced name against that contract, so a future
# rename fails the build instead of silently breaking upload recognition.
#
#   node-execution-<os>-<arch>[.exe]
#   agent-compose-node-management-<os>-<arch>[.exe]
#   agent-compose-runtime-<os>-<arch>.tar.gz          (only with RUNTIME_DIST)
#
# Run from the repo root:
#   bash nodes/build.sh
#
# To also package the runtime, point RUNTIME_DIST at a built runtime directory
# containing ``dist/cli.js`` (the node verifies ``runtime/dist/cli.js`` after
# extraction):
#   RUNTIME_DIST=nodes/runtime/javascript bash nodes/build.sh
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

# Marketplace-recognized artifact names. Keep in sync with
# monkeycode_compat/marketplace/validator.py:identify_node_asset.
assert_artifact_name() {
  local name="$1"
  if [[ "$name" =~ ^(node-execution|agent-compose-node-management|node-ios)-(linux|darwin|windows)-(amd64|arm64)(\.exe)?$ ]]; then
    local os="${BASH_REMATCH[2]}" exe="${BASH_REMATCH[4]:-}"
    if [ "$os" = "windows" ] && [ -z "$exe" ]; then
      echo "artifact name rejected (windows binary must end with .exe): $name" >&2
      exit 1
    fi
    if [ "$os" != "windows" ] && [ -n "$exe" ]; then
      echo "artifact name rejected (non-windows binary must not end with .exe): $name" >&2
      exit 1
    fi
    return 0
  fi
  if [[ "$name" =~ ^agent-compose-runtime-(linux|darwin|windows)-(amd64|arm64)\.tar\.gz$ ]]; then
    return 0
  fi
  echo "artifact name rejected (does not match marketplace naming contract): $name" >&2
  exit 1
}

# role:label  ->  import-path
ROLES="execution:node-execution management:agent-compose-node-management ios:node-ios"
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
    name="$label-$os-$arch$ext"
    assert_artifact_name "$name"
    out="$DIST/$name"
    echo "building $out"
    ( cd "$HERE" && GOOS="$os" GOARCH="$arch" go build -ldflags="-s -w -X main.buildVersion=$VERSION" -o "$out" "./$role" )
  done
done

# Stamp the built version into dist/VERSION so the server can read the latest
# available node version (see nodes_service.latest_node_version) and offer a
# self-upgrade to nodes still reporting an older client_version.
printf '%s\n' "$VERSION" > "$DIST/VERSION"

# Optional: package the JavaScript runtime for every platform. The archive is
# platform-independent in content but named per platform because the node picks
# it by os/arch; the tar root must be ``runtime/`` since the node validates
# ``runtime/dist/cli.js`` after extraction.
RUNTIME_DIST="${RUNTIME_DIST:-}"
if [ -n "$RUNTIME_DIST" ]; then
  if [ ! -f "$RUNTIME_DIST/dist/cli.js" ]; then
    echo "RUNTIME_DIST=$RUNTIME_DIST does not contain dist/cli.js" >&2
    exit 1
  fi
  RUNTIME_SRC="$(cd "$RUNTIME_DIST" && pwd)"
  RUNTIME_VERSION="${RUNTIME_VERSION:-$VERSION}"
  STAGE="$(mktemp -d)"
  trap 'rm -rf "$STAGE"' EXIT
  mkdir -p "$STAGE/runtime"
  cp -R "$RUNTIME_SRC/." "$STAGE/runtime/"
  for ta in $TARGETS; do
    os="${ta%%:*}"
    arch="${ta##*:}"
    name="agent-compose-runtime-$os-$arch.tar.gz"
    assert_artifact_name "$name"
    echo "packaging $DIST/$name"
    ( cd "$STAGE" && tar -czf "$DIST/$name" runtime )
  done
  printf '%s\n' "$RUNTIME_VERSION" > "$DIST/runtime-VERSION"
  ( cd "$DIST" && sha256sum -- agent-compose-runtime-*.tar.gz > runtime-checksums-sha256.txt )
else
  echo "skipping runtime packaging (set RUNTIME_DIST=<runtime dir with dist/cli.js> to include it)"
fi

echo "checksums"
( cd "$DIST" && sha256sum -- * > checksums-sha256.txt )

echo "done; artifacts in $DIST:"
ls -la "$DIST"
