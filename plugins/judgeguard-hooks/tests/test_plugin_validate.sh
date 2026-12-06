#!/usr/bin/env bash
set -euo pipefail
PLUGIN_DIR="$(cd "$(dirname "$0")/.." && pwd)"
OUT="$(agy plugin validate "$PLUGIN_DIR" --strict --json)"
echo "$OUT"
echo "$OUT" | python3 -c "import sys,json; d=json.load(sys.stdin); assert d['findings']==[], d; assert d['components']['hooks']==1, d"
