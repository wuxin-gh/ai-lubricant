#!/usr/bin/env bash
# 编译 marvis-exec 各平台二进制（产物自带运行时，目标机不需要 Python / Go）。
#
#   bash script/build_marvis_exec_binaries.sh            # 全平台
#   TARGETS="darwin/arm64" bash script/build_marvis_exec_binaries.sh
#
# 产物：marvis-exec/dist/marvis-exec-<os>-<arch>[.exe]
# 说明：Go 1.21+ 即可；仓库未内置 Go 工具链，用系统 go 或设置 GO 环境变量。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="$ROOT/marvis-exec"
DIST="$SRC/dist"
GO="${GO:-$(command -v go || true)}"

if [ -z "$GO" ]; then
  echo "找不到 go：安装 Go 1.21+ 或设置 GO=/path/to/go" >&2
  exit 2
fi

TARGETS="${TARGETS:-darwin/arm64 darwin/amd64 linux/amd64 linux/arm64 windows/amd64}"
mkdir -p "$DIST"

for t in $TARGETS; do
  os="${t%/*}"
  arch="${t#*/}"
  out="$DIST/marvis-exec-$os-$arch"
  [ "$os" = windows ] && out="$out.exe"
  echo "build $os/$arch"
  ( cd "$SRC" && CGO_ENABLED=0 GOOS="$os" GOARCH="$arch" \
      "$GO" build -trimpath -ldflags "-s -w -X main.version=${VERSION:-0.1.0}" -o "$out" . )
done

ls -lh "$DIST"