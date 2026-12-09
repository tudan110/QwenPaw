"""Test-only platform: synthetic accounts, scoped tokens, and a fixed alarm record."""
import hashlib
import hmac
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

SECRET = os.environ['LAB_SIGNING_SECRET'].encode()
USERS = {'zg-lab-alarm': ('990001', '告警中心'), 'zg-lab-no-alarm': ('990002', '工单中心')}
ALARM_PATH = '/resource/alarm/statistics/hisAlarmList'


def token_for(user):
    return hmac.new(SECRET, b'mcp-fixture:' + user.encode(), hashlib.sha256).hexdigest()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        # Do not log paths, request values or credentials.
        pass

    def reply(self, status, **body):
        data = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def handle_request(self):
        parsed = urlsplit(self.path)
        path, query = parsed.path, parse_qs(parsed.query)
        if self.command == 'GET' and path == '/health':
            return self.reply(200, code=200)
        if self.server.mode == 'auth':
            if path not in ('/inner/token-by-username', '/inner/user-status'):
                return self.reply(404, code=404)
            supplied = self.headers.get('X-Zhiguan-Secret', '').encode()
            if self.headers.get('from-source') != 'inner' or not hmac.compare_digest(supplied, SECRET):
                return self.reply(403, code=403)
            user = query.get('username', [''])[0]
            if user not in USERS:
                return self.reply(200, code=500, msg='用户不存在')
            if self.command == 'POST' and path == '/inner/token-by-username':
                return self.reply(200, code=200, data={'access_token': token_for(user), 'expires_in': 120})
            if self.command == 'GET' and path == '/inner/user-status':
                return self.reply(200, code=200, data={'userId': USERS[user][0], 'status': '0', 'delFlag': '0'})
            return self.reply(405, code=405)
        if self.command != 'GET':
            return self.reply(405, code=405)
        token = self.headers.get('Authorization', '').removeprefix('Bearer ').encode()
        user = next((u for u in USERS if hmac.compare_digest(token, token_for(u).encode())), None)
        if path == ALARM_PATH:
            print(f'alarm-call user={user or "unknown"}', flush=True)
        if not user:
            return self.reply(401, code=401)
        user_id, menu = USERS[user]
        if path == '/admin/user/getInfo':
            return self.reply(200, code=200, user={'userId': user_id, 'username': user}, roles=[], permissions=[])
        if path.startswith('/admin/menu/getRouters/'):
            return self.reply(200, code=200, data=[{'meta': {'title': menu}}])
        if path == ALARM_PATH:
            if user != 'zg-lab-alarm':
                return self.reply(403, code=403)
            if not all(query.get(key) for key in ('beginTime', 'endTime')):
                return self.reply(400, code=400)
            return self.reply(200, code=200, total=1, rows=[{
                'alarmuniqueid': 'LOCAL-ALARM-001', 'alarmtitle': 'OrbStack 模拟历史告警',
            }])
        return self.reply(404, code=404)

    do_GET = do_POST = handle_request


if __name__ == '__main__':
    mode = sys.argv[1]
    server = ThreadingHTTPServer(('0.0.0.0', {'gateway': 8080, 'auth': 9201}[mode]), Handler)
    server.mode = mode
    server.serve_forever()
