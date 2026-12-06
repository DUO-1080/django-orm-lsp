#!/usr/bin/env bash
# 构建 OpenIDEA WASM 插件：cargo build --target wasm32-wasip2 → dist/plugin.wasm
set -euo pipefail
cd "$(dirname "$0")"

rustup target add wasm32-wasip2 >/dev/null 2>&1 || true
cargo build --release --target wasm32-wasip2

mkdir -p dist
cp target/wasm32-wasip2/release/openidea_django_orm.wasm dist/plugin.wasm
echo "built: $(pwd)/dist/plugin.wasm"
echo "next:  ./link.sh   然后在 OpenIDEA 里 Settings › Plugins › Reload"
