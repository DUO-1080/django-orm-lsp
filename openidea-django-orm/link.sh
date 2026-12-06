#!/usr/bin/env bash
# 把本目录注册为 OpenIDEA 的 linked plugin（等价于 openidea-plugin link）。
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
plugins="${OPENIDEA_PLUGINS_DIR:-$HOME/.local/share/ai.l0ng.openidea/plugins}"
mkdir -p "$plugins"

python3 - "$plugins/links.json" "$here" <<'PY'
import json, os, sys

path, entry = sys.argv[1], os.path.abspath(sys.argv[2])
data = {"paths": []}
if os.path.exists(path):
    with open(path, encoding="utf-8") as f:
        data = json.load(f) or {"paths": []}
paths = [p for p in data.get("paths", []) if p != entry]
paths.append(entry)
data["paths"] = paths
tmp = path + ".tmp"
with open(tmp, "w", encoding="utf-8") as f:
    json.dump(data, f, ensure_ascii=False, indent=2)
    f.write("\n")
os.replace(tmp, path)
print(f"linked {entry}")
PY

echo "now: OpenIDEA → Settings › Plugins › Reload（首次会询问 project.read / project.write / lsp:django-orm-lsp）"
