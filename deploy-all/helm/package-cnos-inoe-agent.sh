#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
OUTPUT_DIR="${1:-$SCRIPT_DIR}"
mkdir -p "$OUTPUT_DIR"
OUTPUT_DIR="$(cd "$OUTPUT_DIR" && pwd)"
STAGE="$(mktemp -d "$OUTPUT_DIR/.package-stage.XXXXXXXX")"
trap 'rm -rf "$STAGE"' EXIT

CHART_STAGE="$STAGE/cnos-inoe-agent"
python3 "$SCRIPT_DIR/chart-build/stage.py" "$CHART_STAGE" >&2
helm lint "$CHART_STAGE" >&2
helm package "$CHART_STAGE" --destination "$STAGE" >&2
archives=("$STAGE"/cnos-inoe-agent-*.tgz)
[[ ${#archives[@]} == 1 && -f ${archives[0]} ]]
PACKAGE_PATH="$OUTPUT_DIR/$(basename "${archives[0]}")"

# An existing release is immutable. Reuse it only if every packaged file matches.
python3 - "${archives[0]}" "$PACKAGE_PATH" <<'PY'
import sys
import tarfile
from pathlib import Path

candidate, published = map(Path, sys.argv[1:])


def read_chart(file):
    with tarfile.open(file) as archive:
        assert all(m.isfile() or m.isdir() for m in archive), f'unsupported archive entry: {file}'
        files = {m.name: archive.extractfile(m).read() for m in archive if m.isfile()}
    for path in ['Chart.yaml', 'charts/qwenpaw/Chart.yaml',
                 'charts/digital-workforce-portal/Chart.yaml', 'charts/higress/Chart.yaml',
                 'charts/qwenpaw/generated/resources.json', 'charts/qwenpaw/generated/tool_gate.yaml']:
        assert f'cnos-inoe-agent/{path}' in files, f'missing {path}: {file}'
    return files


files = read_chart(candidate)
if published.exists():
    old = read_chart(published)
    changed = sorted(name for name in files.keys() | old.keys() if files.get(name) != old.get(name))
    if changed:
        sys.exit('Refusing to overwrite a published Chart. Bump version in Chart.yaml.\n'
                 + '\n'.join(changed))
else:
    published.hardlink_to(candidate)
PY
printf '%s\n' "$PACKAGE_PATH"
