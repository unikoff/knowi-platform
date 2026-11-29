"""Exercise Runner HTTP through Core submission and the Web result consumer.

Run from the repository root with Core requirements-dev and Web npm ci installed:
DATABASE_URL=postgresql+psycopg://test:test@127.0.0.1:9/test \
PYTHONPATH=services/core-api:. python -m pytest -q tooling/ci/test_runner_core_web_contract.py
"""
import asyncio
import json
from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services/runner-pool"))
import pool_service  # noqa: E402
from pymentor_core.adapters.legacy_runner.provider import LegacyRunner  # noqa: E402
from pymentor_core.modules.learning.api import service  # noqa: E402


class FixturePool:
    """Return the known sandbox response without executing arbitrary code."""
    def __init__(self):
        self.calls = []

    def execute(self, code, timeout, queue_timeout):
        self.calls.append((code, timeout, queue_timeout))
        assert code == "print('hello')"
        return {"result": {"ok": True, "stdout": "hello\n", "stderr": None,
                           "error": None, "traceback": None}}


class CompatibleHandler(pool_service.Handler):
    """Simulated updated provider with the same payload and an extra HTTP header."""
    def send_header(self, keyword, value):
        super().send_header(keyword, value)
        if keyword == "Content-Type":
            super().send_header("X-Contract-Revision", "compatible")


class IncompatibleHandler(pool_service.Handler):
    """Simulated updated provider introducing an extra response JSON field."""
    def reply(self, status, value):
        if status == 200 and self.path == pool_service.PATH:
            value = {**value, "version": 2}
        return super().reply(status, value)


@pytest.mark.parametrize("handler", [pool_service.Handler, CompatibleHandler, IncompatibleHandler],
                         ids=["baseline", "updated-compatible", "updated-incompatible"])
def test_runner_http_core_submit_web_render(handler, monkeypatch):
    pool = FixturePool()
    server = pool_service.Server(("127.0.0.1", 0), pool)
    server.RequestHandlerClass = handler
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    url = f"http://127.0.0.1:{server.server_port}{pool_service.PATH}"
    monkeypatch.setenv("PYMENTOR_REMOTE_RUNNER_URL", url)
    expected = {"value": "hello\n"}

    async def prepare(task_id, revision, request):
        assert (task_id, revision) == ("fixture-task", "fixture-revision")
        return {"user_id": None, "lesson": {"source_file": "chapter_01/fixture.py"},
                "task": {"mode": "script", "tests": [{"assert": "stdout", "expected": expected["value"]}]}}

    async def save(context, request, root):
        return None

    payload = SimpleNamespace(task_revision="fixture-revision", code="print('hello')")
    request = SimpleNamespace(scope={})
    try:
        with patch.object(service, "_prepare_request_task", prepare), \
             patch.object(service, "_save_request_task", save), \
             patch.object(service, "get_runner_policy", return_value=LegacyRunner().policy):
            if handler is IncompatibleHandler:
                with pytest.raises(HTTPException) as exc:
                    asyncio.run(service.submit_task("fixture-task", payload, request))
                assert exc.value.status_code == 503
            else:
                success = asyncio.run(service.submit_task("fixture-task", payload, request))
                expected["value"] = "different\n"
                mismatch = asyncio.run(service.submit_task("fixture-task", payload, request))
                assert success["ok"] is True and success["score"] == 100
                assert success["tests"][0]["passed"] is True
                assert mismatch["ok"] is False and mismatch["score"] == 0
                assert mismatch["tests"][0]["passed"] is False
                assert mismatch["tests"][0]["error"] == service._CHAPTER_ONE_TEST_FAILURE
                rendered = subprocess.run(
                    ["node", str(ROOT / "tooling/ci/runner_core_web_render.mjs")],
                    input=json.dumps({"success": success, "mismatch": mismatch}, ensure_ascii=False),
                    text=True, encoding="utf-8", capture_output=True, cwd=ROOT, check=False, timeout=30,
                )
                assert rendered.returncode == 0, rendered.stdout + rendered.stderr
                assert "Core→Web render passed" in rendered.stdout
        assert pool.calls == [("print('hello')", 10, 20)] * (1 if handler is IncompatibleHandler else 2)
    finally:
        server.shutdown()
        worker.join(timeout=5)
        server.server_close()
