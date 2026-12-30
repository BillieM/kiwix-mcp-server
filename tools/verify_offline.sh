#!/bin/sh
# Build wheels from clean tracked sources. Run outside both trees without pip or a network index.
set -eu
destination=
if [ "${1:-}" = "--install" ]; then
    destination=${2:?provide a new environment directory}
    case "$destination" in
        /*) ;;
        *) destination=$PWD/$destination ;;
    esac
    shift 2
fi
source_mcp=$(cd "$(dirname "$0")/.." && pwd)
source_delta=$(cd "${1:?pass the Delta checkout as argument 1}" && pwd)
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
export UV_OFFLINE=1 UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy
unset PYTHONPATH KIWIX_BASE_URLS KIWIX_BASE_URL KIWIX_BOOK KIWIX_ARCHIVE_URL
export KIWIX_DELTA_DB=none
cd "$scratch"
mcp=$scratch/mcp
delta=$scratch/delta
mkdir wheels "$mcp" "$delta"
snapshot() {
    revision=$(git -C "$1" rev-parse --verify --end-of-options "$2^{commit}")
    echo "Testing $revision" >&2
    git -C "$1" archive --format=tar --output="$scratch/source.tar" "$revision"
    tar -xf "$scratch/source.tar" -C "$3"
}
harness=$(git -C "$source_mcp" rev-parse --verify HEAD)
echo "Probe $harness" >&2
git -C "$source_mcp" show "$harness:tools/offline_probe.py" > "$scratch/probe.py"
snapshot "$source_mcp" "${2:-HEAD}" "$mcp"
snapshot "$source_delta" "${3:-HEAD}" "$delta"
# Older Delta test modules prepend their parent to sys.path. Detach both
# suites so that even historical tests can only import the installed code.
mkdir "$scratch/suites"
cp -R "$mcp/tests" "$scratch/suites/mcp"
cp -R "$delta/tests" "$scratch/suites/delta"
# An explicit install must never sync into an existing environment.
venv=${destination:-$scratch/env}
mkdir "$venv"
uv venv --python "${TEST_PYTHON:-3.12}" "$venv"
py=$venv/bin/python
UV_PROJECT_ENVIRONMENT="$venv" uv sync --project "$mcp" --python "$py" --locked --no-install-project
for project in "$mcp" "$delta"; do
    uv build --python "$py" --wheel --out-dir "$scratch/wheels" "$project"
done
uv pip install --python "$py" --no-index --no-deps wheels/kiwix_mcp-*.whl
"$py" -I -c 'from importlib.util import find_spec; assert find_spec("kiwix_delta") is None'
"$py" -I -m unittest discover -s "$scratch/suites/mcp"
uv pip install --python "$py" --no-index --no-deps wheels/kiwix_delta-*.whl
uv pip check --python "$py"
for project in mcp delta; do
    "$py" -I -m unittest discover -s "$scratch/suites/$project"
done
"$py" -I "$scratch/probe.py"
if [ -n "$destination" ]; then
    echo "Verified $venv/bin/kiwix-mcp and $venv/bin/kiwix-delta" >&2
fi
