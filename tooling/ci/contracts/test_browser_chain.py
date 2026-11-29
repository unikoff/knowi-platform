"""Exercise the v2 browser wire across the real gateway, collector and tracker.

ASGI replaces the network/TLS link. Readiness, catalog, fence and intake storage
are test doubles; this is not evidence of durable PostgreSQL or deployed mTLS.
"""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess

import httpx
from fastapi import FastAPI
from starlette.responses import JSONResponse

from pymentor_core.app import analytics_browser_gateway as gateway

ROOT = Path(__file__).resolve().parents[3]
ANALYTICS = ROOT / 'services/analytics'
WEB = ROOT / 'apps/web'
ROUTE = '/api/analytics/events/batch'

spec = importlib.util.spec_from_file_location('corp612_provider_fixtures', ANALYTICS / 'tests/http/test_intake.py')
provider = importlib.util.module_from_spec(spec)
spec.loader.exec_module(provider)


def _run_gateway(payload, monkeypatch, repeats=1, compatible_provider=False):
    grant = provider.Ed25519PrivateKey.generate()
    producer = provider.Ed25519PrivateKey.generate()
    manifest = {'grant': {'issuer': 'synthetic-issuer', 'keys': {'g': provider.pem(grant)}},
                'producer': {'issuer': 'synthetic-control', 'keys': {'p': provider.pem(producer)},
                             'allowlist': ['synthetic-producer']}}
    store = provider.MemoryIntake()
    collector = provider.app_for((grant, producer, manifest), intake=store,
                                 catalog=provider.Catalog(), fence=provider.Fence())
    if compatible_provider:
        # Scenario-only provider revision: retain actual collector admission and
        # ACK, adding one optional top-level wire member. It does not deploy or
        # claim an actual new release. The old client must consume this response.
        @collector.middleware('http')
        async def add_optional_provider_field(request, call_next):
            response = await call_next(request)
            if request.url.path != ROUTE or response.status_code != 200:
                return response
            body = b''.join([chunk async for chunk in response.body_iterator])
            value = json.loads(body)
            value['provider_revision_hint'] = 'compatible-v2-plus'
            return JSONResponse(value, status_code=response.status_code)
    core = FastAPI()
    core.state.analytics_browser_gateway = {'endpoint': 'https://collector.internal' + ROUTE,
        'verify': 'test-only', 'slots': asyncio.Semaphore(1)}
    core.include_router(gateway.router)
    received = []

    async def scenario():
        async with collector.router.lifespan_context(collector):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=collector), base_url='https://collector.internal') as target:
                async def relay(method, url, **kwargs):
                    received.append(kwargs['body'])
                    response = await target.request(method, url, headers=kwargs['headers'], content=kwargs['body'])
                    return response.status_code, response.content, {}
                monkeypatch.setattr(gateway, 'http_request', relay)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=core), base_url='http://core.test') as browser:
                    body = json.dumps(payload, separators=(',', ':')).encode()
                    headers = {**provider.auth(grant, course_ids=['backend', 'backend-copy']), 'Content-Type': 'application/json'}
                    replies = [await browser.post(ROUTE, headers=headers, content=body) for _ in range(repeats)]
                    assert received == [body] * repeats
                    assert all(response.status_code == 200 for response in replies)
                    return [response.json() for response in replies]

    return asyncio.run(scenario()), store


def _fixture():
    payload = json.loads((ANALYTICS / 'contracts/fixtures/browser-batch.json').read_text(encoding='utf-8'))
    payload['events'][1]['schema_version'] = 3
    return payload


def _assert_ack(ack, payload, first_status):
    assert [(x['index'], x['event_id'], x['status'], x['code']) for x in ack['items']] == [
        (0, payload['events'][0]['event_id'], first_status, 'committed' if first_status == 'accepted' else 'same_payload'),
        (1, payload['events'][1]['event_id'], 'rejected', 'unsupported_version'),
    ]


def test_original_fixture_partial_admission_through_gateway(monkeypatch):
    payload = _fixture()
    replies, store = _run_gateway(payload, monkeypatch)
    _assert_ack(replies[0], payload, 'accepted')
    assert len(store.records) == 1


def _run_client(payload, replies):
    web_deps = Path(os.environ.get('KNOWI_CORP612_WEB_DEPS', WEB))
    subprocess.run(['node', str(Path(__file__).with_name('browser_chain_client.mjs')),
                    str(web_deps), str(WEB / 'src/features/analytics-tracker/tracker.ts')],
                   input=json.dumps({'payload': payload, 'first': replies[0], 'retry': replies[1]}),
                   text=True, check=True, timeout=30)


def test_browser_tracker_consumes_real_collector_ack(monkeypatch):
    payload = _fixture()
    # Tracker batches one course at a time; retain the fixture's IDs and schema mutation.
    payload['events'][1]['course_id'] = payload['events'][0]['course_id']
    replies, store = _run_gateway(payload, monkeypatch, repeats=2)
    _assert_ack(replies[0], payload, 'accepted')
    _assert_ack(replies[1], payload, 'duplicate')
    assert len(store.records) == 1
    _run_client(payload, replies)


def test_old_tracker_accepts_compatible_provider_revision(monkeypatch):
    payload = _fixture()
    payload['events'][1]['course_id'] = payload['events'][0]['course_id']
    replies, store = _run_gateway(payload, monkeypatch, repeats=2, compatible_provider=True)
    _assert_ack(replies[0], payload, 'accepted')
    _assert_ack(replies[1], payload, 'duplicate')
    assert all(reply['provider_revision_hint'] == 'compatible-v2-plus' for reply in replies)
    assert len(store.records) == 1
    _run_client(payload, replies)


def test_core_and_collector_in_separate_runtimes():
    """Core interpreter must be supplied explicitly so CI cannot silently mix environments."""
    core_python = os.environ.get('KNOWI_CORP612_CORE_PYTHON')
    assert core_python, 'set KNOWI_CORP612_CORE_PYTHON to the Core venv interpreter'
    import uvicorn

    payload = _fixture()
    payload['events'][1]['course_id'] = payload['events'][0]['course_id']
    grant = provider.Ed25519PrivateKey.generate()
    producer = provider.Ed25519PrivateKey.generate()
    manifest = {'grant': {'issuer': 'synthetic-issuer', 'keys': {'g': provider.pem(grant)}},
                'producer': {'issuer': 'synthetic-control', 'keys': {'p': provider.pem(producer)},
                             'allowlist': ['synthetic-producer']}}
    store = provider.MemoryIntake()
    collector = provider.app_for((grant, producer, manifest), intake=store,
                                 catalog=provider.Catalog(), fence=provider.Fence())

    received = []

    @collector.middleware('http')
    async def capture_wire(request, call_next):
        received.append(await request.body())
        return await call_next(request)

    async def scenario():
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(('127.0.0.1', 0))
        sock.listen(16)
        address = f'http://127.0.0.1:{sock.getsockname()[1]}'
        server = uvicorn.Server(uvicorn.Config(collector, log_level='critical', lifespan='on'))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            for _ in range(1000):
                if server.started:
                    break
                if task.done():
                    await task
                    raise AssertionError('collector server exited before startup')
                await asyncio.sleep(.01)
            assert server.started, 'collector server startup timed out'
            env = os.environ.copy()
            env['PYTHONPATH'] = str(ROOT / 'services/core-api')
            args = {'collector': address, 'headers': {**provider.auth(grant), 'Content-Type': 'application/json'},
                    'body': json.dumps(payload, separators=(',', ':'))}
            proc = await asyncio.to_thread(subprocess.run,
                [core_python, '-B', str(Path(__file__).with_name('core_gateway_process.py'))],
                input=json.dumps(args), text=True, capture_output=True, timeout=30, env=env)
            assert proc.returncode == 0, proc.stderr
            return json.loads(proc.stdout)
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, timeout=10)
            sock.close()

    replies = asyncio.run(scenario())
    expected_wire = json.dumps(payload, separators=(',', ':')).encode()
    assert received == [expected_wire, expected_wire]
    _assert_ack(replies[0], payload, 'accepted')
    _assert_ack(replies[1], payload, 'duplicate')
    assert len(store.records) == 1
    _run_client(payload, replies)
