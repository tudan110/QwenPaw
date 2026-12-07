#!/usr/bin/env bash
# Read-only smoke render of the real product shape (no cluster writes).
set -euo pipefail
parent=${1:?usage: check-parent.sh PATH_TO_PARENT_CHART VERSIONED_AGENT_TGZ [MCP_VALUES_YAML]}
agent=${2:?missing agent archive}
parent=$(cd "$parent" && pwd)
values=${3:-"$parent/../../release/helm/mcp-platform-auth-values.yaml"}
if [[ ! -r "$values" ]]; then
  printf 'Parent MCP values not found: %s\nPass the parent deployment values as the third argument.\n' "$values" >&2
  exit 1
fi
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir -p "$work/parent" "$work/agent"
cp -R "$parent/." "$work/parent/"
# Mirror the delivery layout, changing only the agent dependency in the copy.
tar -xzf "$agent" -C "$work/agent"
test -f "$work/agent/cnos-inoe-agent/Chart.yaml"
rm -rf "$work/parent/charts/cnos-inoe-agent"
rm -f "$work/parent/charts/"cnos-inoe-agent-*.tgz "$work/parent/Chart.lock"
mv "$work/agent/cnos-inoe-agent" "$work/parent/charts/"
python3 - "$work/parent/Chart.yaml" "$agent" <<'PY'
import subprocess
import sys
from pathlib import Path
import yaml

p = Path(sys.argv[1]); parent = yaml.safe_load(p.read_text())
agent = yaml.safe_load(subprocess.check_output(['helm', 'show', 'chart', sys.argv[2]], text=True))
agent_dep, = [item for item in parent['dependencies'] if item['name'] == 'cnos-inoe-agent']
agent_dep['version'] = agent['version']
p.write_text(yaml.safe_dump(parent, sort_keys=False))
PY
helm template cnos-iomp "$work/parent" --include-crds --namespace cnos-iomp \
  -f "$values" > "$work/rendered.yaml"
python3 - "$work/rendered.yaml" <<'PY'
import sys
from collections import Counter
import yaml

docs = [d for d in yaml.safe_load_all(open(sys.argv[1])) if d and 'kind' in d]
ids = Counter((x['apiVersion'], x['kind'], x['metadata'].get('namespace', 'cnos-iomp'), x['metadata']['name'])
              for x in docs)
assert max(ids.values()) == 1, [i for i, count in ids.items() if count > 1]
services = {x['metadata']['name']: x['spec'] for x in docs if x['kind'] == 'Service'}
for name, port in {'gateway': 8080, 'cnos-iomp-inoe-system-auth': 9201, 'higress-gateway': 80, 'qwenpaw': 8088}.items():
    assert port in [p['port'] for p in services[name]['ports']], name
ports = Counter(p['nodePort'] for svc in services.values() for p in svc['ports'] if p.get('nodePort'))
assert not any(n > 1 for n in ports.values()), ports
plugins = [d for d in docs if d['kind'] == 'WasmPlugin']
assert {p['metadata']['name'] for p in plugins} == {'ext-auth.zhiguan', 'mcp-server.internal'}
pods = {d['metadata']['name']: d['spec']['template'] for d in docs if d['kind']=='Deployment'}
for svc, deploy in [('gateway', 'cnos-iomp-inoe-system-gateway'),
                    ('cnos-iomp-inoe-system-auth', 'cnos-iomp-inoe-system-auth'),
                    ('higress-gateway', 'higress-gateway')]:
    assert services[svc]['selector'].items() <= pods[deploy]['metadata']['labels'].items(), svc
mcp_policy, = [d for d in docs if d['kind'] == 'NetworkPolicy' and d['metadata']['name'] == 'qwenpaw-mcp-gateway']
base_policy, = [d for d in docs if d['kind'] == 'NetworkPolicy' and d['metadata']['name'] == 'qwenpaw']
gateway_rule, = [r for r in base_policy['spec']['egress'] if {'protocol': 'TCP', 'port': 8080} in r['ports']]
assert gateway_rule['to'][0]['podSelector']['matchLabels'].items() <= pods['cnos-iomp-inoe-system-gateway']['metadata']['labels'].items()
for rule, deploy in zip(mcp_policy['spec']['egress'], ['higress-gateway', 'cnos-iomp-inoe-system-auth'], strict=True):
    assert rule['to'][0]['podSelector']['matchLabels'].items() <= pods[deploy]['metadata']['labels'].items(), deploy
assert mcp_policy['spec']['podSelector']['matchLabels'].items() <= pods['qwenpaw']['metadata']['labels'].items()
app, = pods['qwenpaw']['spec']['containers']
env = {e['name']: e for e in app['env']}
assert len(env) == len(app['env']), 'duplicate QwenPaw environment variable'
assert services['cnos-iomp-inoe-system-auth']['type'] == 'ClusterIP'
assert env['QWENPAW_MCP_AUTH_INNER_SECRET']['valueFrom']['secretKeyRef'] == {
    'name': 'zg-platform-inner-auth', 'key': 'auth-inner-secret', 'optional': False,
}
auth, = pods['cnos-iomp-inoe-system-auth']['spec']['containers']
auth_refs = [entry['valueFrom']['secretKeyRef'] for entry in auth['env']
             if entry['name'] == 'ZHIGUAN_INNER_TOKEN_SECRET']
assert auth_refs == [{'name': 'zg-platform-inner-auth', 'key': 'auth-inner-secret'}], (
    'Parent inoe-system-auth must reference zg-platform-inner-auth/auth-inner-secret'
)
assert env['QWENPAW_MCP_AUTH_INNER_URL']['value'] == 'http://cnos-iomp-inoe-system-auth.cnos-iomp.svc.cluster.local:9201'
assert env['QWENPAW_MCP_PER_USER_URL_PREFIXES']['value'] == 'http://higress-gateway.cnos-iomp.svc.cluster.local/mcp-servers/'
assert services['higress-gateway']['type'] == 'ClusterIP'
assert pods['higress-gateway']['spec']['containers'][0]['image'].split(':')[-1].startswith('2.2.3-zg-')
assert all(p['spec']['failStrategy'] == 'FAIL_CLOSE' and p['spec']['url'].startswith('file:///opt/zhiguan-')
           for p in plugins)
print('Parent render OK: unique objects and NodePorts; platform services, gateway, policy selectors and Wasm resources present; auth and QwenPaw reference the same Secret')
PY
