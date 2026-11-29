"""CORP-611: actual Core HTTP route + old Web client across loopback.

The route has synthetic auth, clock and persistence; this is a contract test,
not a production E2E test. A proxy mutation creates a breaking response.
"""
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import threading
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pymentor_core.modules.identity.api import router

ROOT = Path(__file__).resolve().parents[3]
CONSUMER = Path(__file__).with_name('corp611-activity-consumer.mjs')


def test_core_http_response_is_consumed_by_old_web_and_missing_date_fails(monkeypatch):
    app = FastAPI()
    app.include_router(router.user_router, prefix='/api/user')
    clock = SimpleNamespace(now=lambda: datetime(2026, 11, 17, 22, 30, tzinfo=timezone.utc))
    app.state.composition_root = SimpleNamespace(for_request=lambda db: SimpleNamespace(clock=clock, uow=object()))
    monkeypatch.setenv('PYMENTOR_ANALYTICS_DELIVERY_ENABLED', '0')
    monkeypatch.setattr(router, '_local_async_identity', lambda request: None)
    monkeypatch.setattr(router.service, 'get_current_user', lambda request, db: SimpleNamespace(id=42))
    async def run_sql(request, identity, operation):
        return operation(object())
    monkeypatch.setattr(router, '_run_identity_sql', run_sql)
    monkeypatch.setattr(router.activity, 'record_activity_day', lambda **kwargs: SimpleNamespace(
        activity_date=kwargs['activity_date'], visited_at=kwargs['visited_at']))
    with TestClient(app) as core:
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers['Content-Length']))
                response = core.post(self.path, content=body, headers={'Content-Type': 'application/json'})
                data = response.json()
                # Simulate a compatible newer provider adding an optional output field.
                data['corp611_extension'] = 'new-provider'
                if self.server.break_contract:
                    data.pop('activity_date', None)
                raw = json.dumps(data).encode('utf-8')
                self.send_response(response.status_code)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        server.break_contract = False
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f'http://127.0.0.1:{server.server_port}'
            good = subprocess.run(['node', str(CONSUMER), url, str(ROOT)], capture_output=True, text=True, timeout=30)
            assert good.returncode == 0, good.stdout + good.stderr
            assert 'CORP611_WEB_CONSUMER_OK' in good.stdout
            server.break_contract = True
            bad = subprocess.run(['node', str(CONSUMER), url, str(ROOT)], capture_output=True, text=True, timeout=30)
            assert bad.returncode != 0, bad.stdout + bad.stderr
            assert 'CONTRACT: missing or wrong activity_date' in bad.stderr, bad.stderr
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
