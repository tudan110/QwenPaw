#!/usr/bin/env python3
"""Check Portal/QwenPaw health and real Higress Wasm auth/discovery (fixture gateway required)."""
import base64
from contextlib import contextmanager
import json
import re
import selectors
import subprocess
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

KUBE = ['kubectl', '--context', 'orbstack', '-n', 'zg-agent-test']


@contextmanager
def forward(service, port):
    with subprocess.Popen(KUBE + ['port-forward', '--address=127.0.0.1',
                      f'svc/{service}', f':{port}'], stdout=subprocess.PIPE,
                      stderr=subprocess.STDOUT, text=True) as p:
        try:
            with selectors.DefaultSelector() as sel:
                sel.register(p.stdout, selectors.EVENT_READ)
                if not sel.select(timeout=15):
                    raise RuntimeError(f'timed out forwarding {service}:{port}')
                match = re.search(r'Forwarding from 127\.0\.0\.1:([0-9]+)', p.stdout.readline())
            if not match:
                raise RuntimeError(f'cannot forward {service}:{port}')
            yield f'http://127.0.0.1:{match[1]}'
        finally:
            p.terminate()
            p.wait(timeout=10)


def http(url, document=None, key=None, session=None):
    headers = {'Accept': 'application/json, text/event-stream'}
    if document is not None:
        headers['Content-Type'] = 'application/json'
    if key is not None:
        headers['X-API-Key'] = key
    if session:
        headers['Mcp-Session-Id'] = session
    data = None if document is None else json.dumps(document).encode()
    try:
        with urlopen(Request(url, data=data, headers=headers), timeout=8) as response:
            if 'text/event-stream' in response.headers.get('Content-Type', ''):
                for line in response:
                    if line.startswith(b'data:'):
                        return response.status, line.removeprefix(b'data:').strip(), response.headers
                raise RuntimeError('SSE response did not contain a data event')
            return response.status, response.read(), response.headers
    except HTTPError as error:
        return error.code, error.read(), error.headers


def rpc(method, params=None, ident=1):
    msg = {'jsonrpc': '2.0', 'method': method}
    if params is not None:
        msg['params'] = params
    if ident is not None:
        msg['id'] = ident
    return msg


def check():
    with forward('cnos-iomp-digital-workforce-portal', 80) as portal:
        assert http(f'{portal}/health')[0] == 200, 'Portal /health failed'
        assert http(f'{portal}/healthz')[0] == 200, 'Portal → QwenPaw /healthz failed'
        assert http(f'{portal}/api/portal/mcp-gateway/authz')[0] in (403, 404), 'authz must not be public'
        print('PASS Portal health, Portal → QwenPaw, and Portal blocks authz')
    key = base64.b64decode(subprocess.check_output(KUBE + ['get', 'secret', 'zg-mcp-gateway',
                                   '-o', 'jsonpath={.data.internal-key}'])).decode()
    initialize = rpc('initialize', {'protocolVersion': '2025-03-26', 'capabilities': {},
                                    'clientInfo': {'name': 'agent-smoke', 'version': '1'}})
    with forward('higress-gateway', 80) as gateway:
        endpoint = f'{gateway}/mcp-servers/alarm'
        for i in range(20):
            status, body, _ = http(endpoint, initialize)
            if status == 401 and b'missing_key' in body:
                break
            time.sleep(2)
        else:
            raise RuntimeError(f'expected QwenPaw missing_key through Higress, got {status}')
        status, body, _ = http(endpoint, initialize, 'zg-smoke-invalid')
        assert status == 401 and b'invalid_key' in body, f'incorrect key must be rejected (HTTP {status})'
        status, body, headers = http(endpoint, initialize, key)
        assert status == 200 and 'serverInfo' in json.loads(body)['result'], f'MCP initialize failed ({status})'
        session = headers.get('Mcp-Session-Id')
        status, _, _ = http(endpoint, rpc('notifications/initialized', ident=None), key, session)
        assert status in (200, 202, 204), f'MCP notification failed ({status})'
        status, body, _ = http(endpoint, rpc('tools/list', ident=2), key, session)
        assert status == 200, f'tools/list failed ({status})'
        names = {tool['name'] for tool in json.loads(body)['result']['tools']}
        assert 'queryHistoricalAlarms' in names, f'expected alarm tool missing ({len(names)} tools returned)'
        print(f'PASS Higress → QwenPaw missing/invalid key rejection; MCP initialize and tools/list ({len(names)} alarm tools)')

    # This direction uses service DNS and the actual QwenPaw pod NetworkPolicy.
    pod_check = r"""
import json, os
from pathlib import Path
from urllib.request import Request, urlopen
prefix = os.environ['QWENPAW_MCP_PER_USER_URL_PREFIXES']
assert prefix.endswith('/mcp-servers/')
gate = Path(os.environ['QWENPAW_MCP_TOOL_GATE_FILE']).read_text()
for server in ('alarm', 'resource', 'inspection', 'order', 'cmdb-query', 'cmdb-edit'):
    assert ('  ' + server + ':') in gate, server
    req = Request(prefix + server, data=__INIT__, headers={
        'Accept': 'application/json, text/event-stream', 'Content-Type': 'application/json',
        'X-API-Key': os.environ['QWENPAW_MCP_INTERNAL_KEY']})
    with urlopen(req, timeout=8) as response:
        assert response.status == 200, server
        if 'text/event-stream' in response.headers.get('Content-Type', ''):
            body = next(line[5:] for line in response if line.startswith(b'data:'))
        else:
            body = response.read()
        assert 'serverInfo' in json.loads(body)['result'], server
print('PASS QwenPaw → Higress via service DNS; six internal MCP servers initialize; tool-gate mounted')
"""
    pod_check = pod_check.replace('__INIT__', repr(json.dumps(initialize).encode()))
    subprocess.run(KUBE + ['exec', '-i', 'deploy/qwenpaw', '-c', 'qwenpaw', '--', 'python3', '-'],
                   input=pod_check, text=True, check=True)



if __name__ == '__main__':
    check()
