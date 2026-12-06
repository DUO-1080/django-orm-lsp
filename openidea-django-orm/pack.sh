#!/usr/bin/env bash
# 发布构建：在无个人路径的临时目录里编译 wasm（清掉二进制里嵌入的
# ~/.cargo/registry 源路径），然后可选签名打包。
#
# 用法:
#   ./pack.sh                          # 只做脱敏构建 → dist/plugin.wasm
#   ./pack.sh --key zenon.key --publisher zenon [--out dist/]
#                                      # 额外产出 <id>-<version>.oiplugin
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"

key="" publisher="" out=""
while [ $# -gt 0 ]; do
  case "$1" in
    --key) key="$2"; shift 2 ;;
    --publisher) publisher="$2"; shift 2 ;;
    --out) out="$2"; shift 2 ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done

tool="${OPENIDEA_PLUGIN_TOOL:-openidea-plugin}"
command -v "$tool" >/dev/null 2>&1 || tool="/tmp/opencode/openidea-plugin"

work="$(mktemp -d /tmp/pkgbuild.XXXXXX)"
trap 'rm -rf "$work"' EXIT
rsync -a --exclude target --exclude dist --exclude '*.oiplugin' "$here/" "$work/pkg/"

cd "$work/pkg"
# 复用本机 crates 缓存与稀疏索引（避免慢网络重新下载），源码解压后路径即脱敏路径。
mkdir -p "$work/cargo-home/registry"
cp -r "$HOME/.cargo/registry/cache" "$work/cargo-home/registry/" 2>/dev/null || true
cp -r "$HOME/.cargo/registry/index" "$work/cargo-home/registry/" 2>/dev/null || true
CARGO_HOME="$work/cargo-home" CARGO_NET_OFFLINE=true cargo build --release --target wasm32-wasip2
mkdir -p dist
cp target/wasm32-wasip2/release/openidea_django_orm.wasm dist/plugin.wasm

# 验证：二进制里不能残留构建机的个人路径
if strings dist/plugin.wasm | grep -qiE "$HOME|/home/|C:\\\\Users"; then
  echo "ERROR: personal paths found in dist/plugin.wasm:" >&2
  strings dist/plugin.wasm | grep -iE "$HOME|/home/|C:\\\\Users" | head -5 >&2
  exit 1
fi

"$tool" check
mkdir -p "$here/dist"
cp dist/plugin.wasm "$here/dist/plugin.wasm"
echo "built: $here/dist/plugin.wasm ($(du -h "$here/dist/plugin.wasm" | cut -f1), 路径已脱敏)"

if [ -n "$key" ] && [ -n "$publisher" ]; then
  dest_dir="${out:-$here/dist}"
  mkdir -p "$dest_dir"
  version="$(sed -n 's/^version *= *\"\(.*\)\".*/\1/p' "$here/plugin.toml" | head -1)"
  pkg="$dest_dir/$publisher.django-orm-lsp-$version.oiplugin"
  "$tool" pack "$work/pkg" --key "$key" --publisher "$publisher" --out "$pkg"
  echo "package: $pkg"
  echo "sha256:  $(sha256sum "$pkg" | cut -d' ' -f1)"
fi
