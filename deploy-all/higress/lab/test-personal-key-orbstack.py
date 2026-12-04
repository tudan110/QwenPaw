#!/usr/bin/env python3
"""Exercise the installed chart with synthetic users, then restore the local fixture."""
import argparse
import importlib.util
import json
import secrets
import signal
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('orb_smoke', HERE.parent / 'scripts/smoke-orbstack.py')
smoke = importlib.util.module_from_spec(spec)
spec.loader.exec_module(smoke)
KUBE = smoke.KUBE
SECRET = 'zg-platform-inner-auth'
AUTH_SVC = 'cnos-iomp-inoe-system-auth'
LAB = 'zg-mcp-lab'
LABELS = {'app.kubernetes.io/part-of': LAB}
FIXTURE = {'app': 'zg-test-platform'}
MOCK = {'app': f'{LAB}-gateway'}
TOOL = 'queryHistoricalAlarms'
ALARM_ID = 'LOCAL-ALARM-001'
INIT = smoke.rpc('initialize', {'protocolVersion': '2025-03-26', 'capabilities': {},
                                'clientInfo': {'name': LAB, 'version': '1'}})
CALL = smoke.rpc('tools/call', {'name': TOOL, 'arguments': {
    'beginTime': '2026-12-01 00:00:00', 'endTime': '2026-12-01 23:59:59',
}}, ident=3)


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def kube(*args, stdin=None):
    return subprocess.check_output(KUBE + list(args), input=stdin, text=True, timeout=250)


def obj(kind, name):
    decoded = kube('get', kind, name, '--ignore-not-found', '-o', 'json')
    return json.loads(decoded) if decoded else None


def create(api, kind, name, **fields):
    payload = {'apiVersion': api, 'kind': kind, 'metadata': {'name': name, 'labels': LABELS}, **fields}
    kube('create', '-f', '-', stdin=json.dumps(payload))


def switch_gateway(old, new):
    change = [{'op': action, 'path': '/spec/selector', 'value': value}
              for action, value in [('test', old), ('replace', new)]]
    kube('patch', 'svc', 'gateway', '--type=json', '-p', json.dumps(change))


def wait_deploy(name):
    kube('rollout', 'status', f'deployment/{name}', '--timeout=210s')


def restart_qwenpaw():
    kube('rollout', 'restart', 'deployment/qwenpaw')
    wait_deploy('qwenpaw')


def app_python(code):
    return kube('exec', '-i', 'deploy/qwenpaw', '-c', 'qwenpaw', '--', '/app/venv/bin/python', '-', stdin=code)


def launch(mode, app, port, image):
    name = f'{LAB}-{mode}'
    selector = {'app': name}
    create('apps/v1', 'Deployment', name, spec={
        'replicas': 1, 'selector': {'matchLabels': selector}, 'template': {
            'metadata': {'labels': {**selector, 'app.kubernetes.io/name': app}},
            'spec': {'automountServiceAccountToken': False, 'securityContext': {
                'runAsUser': 10001, 'runAsGroup': 10001, 'runAsNonRoot': True,
                'seccompProfile': {'type': 'RuntimeDefault'},
            }, 'containers': [{
                'name': mode, 'image': image, 'imagePullPolicy': 'Never',
                'command': ['python3', '-B', '/lab/mock-platform.py', mode],
                'securityContext': {'allowPrivilegeEscalation': False, 'readOnlyRootFilesystem': True,
                                    'capabilities': {'drop': ['ALL']}},
                'readinessProbe': {'httpGet': {'path': '/health', 'port': port}},
                'env': [{'name': 'LAB_SIGNING_SECRET', 'valueFrom': {'secretKeyRef': {
                    'name': SECRET, 'key': 'auth-inner-secret',
                }}}],
                'volumeMounts': [{'name': 'lab', 'mountPath': '/lab', 'readOnly': True}],
                'resources': {'requests': {'cpu': '20m', 'memory': '24Mi'},
                              'limits': {'cpu': '300m', 'memory': '96Mi'}},
            }], 'volumes': [{'name': 'lab', 'configMap': {'name': LAB}}]},
        },
    })


def revoke(key_id):
    app_python(f'''from qwenpaw.extensions.mcp_gateway.key_store import get_key_store
store = get_key_store()
record = store.get({key_id!r})
if record and record.username in {{'zg-lab-alarm', 'zg-lab-no-alarm'}}:
    store.revoke(record.key_id, actor='orbstack-mcp-lab')
''')


def issue(user_id, username):
    out = app_python(f'''import json, time
from qwenpaw.extensions.mcp_gateway.key_store import get_key_store
record, key = get_key_store().create(user_id={user_id!r}, username={username!r},
    name='OrbStack local synthetic test', max_active=5, expires_at=time.time() + 600)
print(json.dumps([record.key_id, key]))
''')
    return json.loads(out.strip().splitlines()[-1])


def rpc(endpoint, message, key, session=None):
    status, body, headers = smoke.http(endpoint, message, key, session)
    return status, json.loads(body) if body else {}, headers.get('Mcp-Session-Id')


def session(endpoint, key):
    status, body, session_id = rpc(endpoint, INIT, key)
    require(status == 200 and body.get('result', {}).get('serverInfo'),
            f'initialize failed: HTTP {status}, reason={body.get("error")}')
    status, _, _ = rpc(endpoint, smoke.rpc('notifications/initialized', ident=None), key, session_id)
    require(status in (200, 202, 204), f'notifications/initialized failed: HTTP {status}')
    return session_id


def tools(endpoint, key, session_id):
    status, body, _ = rpc(endpoint, smoke.rpc('tools/list', ident=2), key, session_id)
    require(status == 200 and 'tools' in body.get('result', {}), f'tools/list failed: HTTP {status}')
    return {item['name'] for item in body['result']['tools']}


def acceptance(ids):
    id_a, key_a = issue('990001', 'zg-lab-alarm')
    ids.append(id_a)
    id_b, key_b = issue('990002', 'zg-lab-no-alarm')
    ids.append(id_b)
    with smoke.forward('higress-gateway', 80) as gateway:
        endpoint = f'{gateway}/mcp-servers/zhiguan'
        # Wait until the gateway sees the fixture endpoints, without querying data.
        for _ in range(12):
            status, _, _ = smoke.http(endpoint, INIT, key_a)
            if status == 200:
                break
            time.sleep(2)
        a = session(endpoint, key_a)
        require(TOOL in tools(endpoint, key_a, a), 'A does not see the alarm tool')
        status, body, _ = rpc(endpoint, CALL, key_a, a)
        result = body.get('result', {})
        require(status == 200 and not result.get('isError') and ALARM_ID in json.dumps(result),
                f'A did not receive the fixture alarm: HTTP {status}, tool error={result.get("isError")}')
        print(f'PASS A: 查询成功，返回模拟告警 {ALARM_ID}', flush=True)
        b = session(endpoint, key_b)
        b_tools = tools(endpoint, key_b, b)
        require(bool(b_tools) and TOOL not in b_tools, 'B must see other tools but not the alarm tool')
        status, body, _ = rpc(endpoint, CALL, key_b, b)
        require(status == 403 or (status == 200 and (body.get('error') or body.get('result', {}).get('isError'))),
                f'B direct alarm invocation was not denied: HTTP {status}')
        hits = [line for line in kube('logs', f'deploy/{LAB}-gateway').splitlines() if line.startswith('alarm-call ')]
        require(hits == ['alarm-call user=zg-lab-alarm'], 'unexpected alarm upstream calls or identity')
        print('PASS B: 看不到告警工具，直接调用被拒绝，未到达告警后端', flush=True)
        revoke(id_a)
        status, body, _ = rpc(endpoint, INIT, key_a)
        require(status == 401 and body.get('error') == 'invalid_key', 'revoked key was not rejected')
        print('PASS 撤销 A 的 Key 后，重新请求返回 401 invalid_key', flush=True)


def run():
    deployment = obj('deploy', 'qwenpaw')
    gateway = obj('svc', 'gateway')
    require(deployment and deployment['metadata']['annotations'].get('meta.helm.sh/release-name') == 'zg-agent-test',
            'install the local zg-agent-test chart first')
    require(gateway and gateway['spec']['selector'] == FIXTURE and obj('deploy', 'zg-test-platform'),
            'refusing to switch a gateway that is not the original OrbStack fixture')
    container, = [c for c in deployment['spec']['template']['spec']['containers'] if c['name'] == 'qwenpaw']
    env = {e['name']: e for e in container['env']}
    auth_ref = env['QWENPAW_MCP_AUTH_INNER_SECRET']['valueFrom']['secretKeyRef']
    require(auth_ref == {'name': SECRET, 'key': 'auth-inner-secret', 'optional': True},
            'this test expects the standalone optional auth Secret')
    require(env['QWENPAW_MCP_AUTH_INNER_URL']['value'] ==
            f'http://{AUTH_SVC}.zg-agent-test.svc.cluster.local:9201', 'unexpected auth service')
    require(env['QWENPAW_MCP_MENU_BASE_URL']['value'] == 'http://gateway.zg-agent-test.svc.cluster.local:8080',
            'unexpected platform gateway service')
    for kind, name in [('secret', SECRET), ('svc', AUTH_SVC), ('configmap', LAB),
                       ('deploy', f'{LAB}-gateway'), ('deploy', f'{LAB}-auth')]:
        require(not obj(kind, name), f'refusing to overwrite existing {kind}/{name}')

    ids, created = [], []
    switched = restarted = False
    failure = None
    try:
        create('v1', 'Secret', SECRET, type='Opaque', stringData={'auth-inner-secret': secrets.token_hex(32)})
        created.append(('secret', SECRET))
        create('v1', 'ConfigMap', LAB, data={'mock-platform.py': (HERE / 'mock-platform.py').read_text()})
        created.append(('configmap', LAB))
        for mode, app, port in [('gateway', 'inoe-system-gateway', 8080), ('auth', 'inoe-system-auth', 9201)]:
            launch(mode, app, port, container['image'])
            created.append(('deploy', f'{LAB}-{mode}'))
        create('v1', 'Service', AUTH_SVC, spec={'selector': {'app': f'{LAB}-auth'}, 'ports': [
            {'name': 'http', 'port': 9201, 'targetPort': 9201},
        ]})
        created.append(('svc', AUTH_SVC))
        wait_deploy(f'{LAB}-auth')
        wait_deploy(f'{LAB}-gateway')
        switch_gateway(FIXTURE, MOCK)
        switched = True
        print('模拟平台已就绪，正在重启本地测试 QwenPaw 以加载临时 Secret…', flush=True)
        restarted = True
        restart_qwenpaw()
        acceptance(ids)
    except (Exception, KeyboardInterrupt) as exc:
        failure = exc
    finally:
        errors = []

        def undo(action, *args):
            try:
                action(*args)
            except Exception as exc:
                errors.append(str(exc))

        for key_id in ids:
            undo(revoke, key_id)
        if switched:
            undo(switch_gateway, MOCK, FIXTURE)
        for kind, name in reversed(created):
            undo(kube, 'delete', kind, name, '--ignore-not-found', '--timeout=40s')
        if restarted:
            undo(restart_qwenpaw)
        if errors:
            print('ERROR 本地恢复未完全成功，请检查 zg-agent-test：\n' + '\n'.join(errors), file=sys.stderr)
        elif created:
            print('已撤销测试 Key、删除模拟服务和临时 Secret，并恢复原占位服务。', flush=True)
        if errors and failure is None:
            failure = RuntimeError('cleanup failed')
    if failure is not None:
        raise failure


def interrupted(*_):
    raise KeyboardInterrupt


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', action='store_true', help='explicitly allow temporary changes and restarts in zg-agent-test')
    if not parser.parse_args().run:
        parser.error('pass --run to temporarily change the OrbStack test namespace')
    signal.signal(signal.SIGTERM, interrupted)
    run()
