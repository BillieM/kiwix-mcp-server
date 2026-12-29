#!/bin/sh
# Build wheels from clean tracked sources. Run outside both trees without pip or a network index.
set -eu
mcp=$(cd "$(dirname "$0")/.." && pwd)
delta=$(cd "${1:?pass the Delta checkout as argument 1}" && pwd)
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
export UV_OFFLINE=1 UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy
unset PYTHONPATH KIWIX_BASE_URLS KIWIX_BASE_URL KIWIX_BOOK KIWIX_ARCHIVE_URL
export KIWIX_DELTA_DB=none
cd "$scratch"
mkdir wheels
uv venv --python "${TEST_PYTHON:-3.12}" env
py=$scratch/env/bin/python
UV_PROJECT_ENVIRONMENT="$scratch/env" uv sync --project "$mcp" --python "$py" --locked --no-install-project
for project in "$mcp" "$delta"; do
    uv build --python "$py" --wheel --out-dir "$scratch/wheels" "$project"
done
uv pip install --python "$py" --no-index --no-deps wheels/kiwix_mcp-*.whl
"$py" -I -c 'from importlib.util import find_spec; assert find_spec("kiwix_delta") is None'
"$py" -I -m unittest discover -s "$mcp/tests"
uv pip install --python "$py" --no-index --no-deps wheels/kiwix_delta-*.whl
uv pip check --python "$py"
for project in "$mcp" "$delta"; do
    "$py" -I -m unittest discover -s "$project/tests"
done
"$py" -I "$mcp/tools/offline_probe.py"
