#!/usr/bin/env python3
"""Stage the canonical agent Chart and generate MCP resources without modifying source."""
import json
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parent / 'cnos-inoe-agent'
MCP = HERE.parents[1] / 'mcp-gateway'
PLUGINS = {'mcp-server', 'ext-auth'}


def main():
    chart = Path(sys.argv[1])
    sub = chart / 'charts'
    shutil.copytree(SOURCE, chart, symlinks=False,
                    ignore=shutil.ignore_patterns('.DS_Store'))
    generated = sub / 'qwenpaw/generated'
    generated.mkdir()
    subprocess.run([sys.executable, str(MCP / 'render.py'), '--ns', 'zg-namespace-sentinel',
                    '--platform-service', 'zg-platform-sentinel', '--platform-port', '54219',
                    '--out', str(generated)], check=True)
    rendered = generated / 'higress-mcp.yaml'
    resources = list(yaml.safe_load_all(rendered.read_text()))
    rendered.unlink()
    found = set()
    for entry in resources:
        if entry['kind'] == 'WasmPlugin':
            plugin = entry['metadata']['name'].split('.')[0]
            if plugin not in PLUGINS:
                raise ValueError(f'unexpected plugin {plugin}')
            found.add(plugin)
            entry['spec'].update(url=f'file:///opt/zhiguan-{plugin}.wasm',
                                 failStrategy='FAIL_CLOSE')
    if found != PLUGINS:
        raise ValueError('Wasm plugins missing from renderer output')
    (generated / 'resources.json').write_text(json.dumps(resources, ensure_ascii=False))
    for path in chart.rglob('*'):
        if path.is_symlink():
            raise ValueError(f'packaged path may not be a symlink: {path}')


if __name__ == '__main__':
    main()
