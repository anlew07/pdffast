#!/usr/bin/env bash
# 在独立运行时安装固定版本的 Indra。
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
RUNTIME="$ROOT/runtimes/indra"
PYTHON="$RUNTIME/.venv/bin/python"
VERSION="${INDRA_VERSION:-1.1.2}"
REVISION="${INDRA_MODEL_REVISION:-}"

if [[ ! "$REVISION" =~ ^[0-9a-fA-F]{40}$ ]]; then
    echo "ERROR: 请将 INDRA_MODEL_REVISION 设置为已批准的 40 位模型提交 SHA" >&2
    exit 2
fi
command -v uv >/dev/null 2>&1 || { echo "ERROR: uv is required" >&2; exit 2; }
test -f "$ROOT/pdffast/providers/indra.py" || { echo "Not a V3 Indra checkout" >&2; exit 2; }
mkdir -p "$RUNTIME/models"
if [[ ! -x "$PYTHON" ]]; then uv venv --python 3.12 "$RUNTIME/.venv"; fi
uv pip install --python "$PYTHON" "indra-ocr==$VERSION"

"$PYTHON" -B "$ROOT/scripts/_install_indra_models.py" "$RUNTIME" "$REVISION"
echo "Indra installed: $PYTHON"
echo "Next: .venv/bin/python scripts/verify_indra_runtime.py --hashes --preflight"
