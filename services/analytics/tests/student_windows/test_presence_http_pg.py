"""Presence-only release route through signed Core and a dedicated PostgreSQL target."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import runpy
import time
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
import httpx
from psycopg import sql
import pytest

from pymentor_analytics.adapters.postgres.migrate import upgrade
from pymentor_analytics.adapters.postgres.privacy import PostgresPrivacyStore
from pymentor_analytics.adapters.privacy_authority.client import AuthorityClient
from pymentor_analytics.app.config import Settings
from pymentor_analytics.app.factory import create_app
from pymentor_analytics.app.privacy import PrivacyRuntime
from pymentor_analytics.contracts.v2 import DeletionFence
from pymentor_analytics.contracts.windows_v1 import MOSCOW, WindowCoordinate, window_bounds
from pymentor_analytics.modules.collector.api import presence_router
from pymentor_analytics.modules.collector.api.presence_router import PATH
from tools.bootstrap_postgres import cleanup, config, connect, create

from .test_http_pg import collector_listener, open_grant

ANALYTICS = Path(__file__).resolve().parents[2]
CORE = ANALYTICS.parent / "core-api"


@pytest.fixture
def presence_target():
    if os.environ.get("ANALYTICS_RUN_PRESENCE_HTTP_PG") != "1":
        pytest.skip("explicit synthetic presence PostgreSQL opt-in required")
    bootstrap = config(Path(os.environ["CORP605_PG_BOOTSTRAP_FILE"]))
    name, sentinel, urls = create(bootstrap, revision="a017")
    try:
        upgrade(Settings(database_url=urls["migrate"]), target_revision="a017")
        with connect(bootstrap, name) as connection:
            assert connection.execute("SELECT token FROM public.analytics_test_sentinel").fetchone() == (sentinel,)
            assert connection.execute("SELECT version_num FROM public.alembic_version").fetchone() == ("a017",)
            connection.execute("""UPDATE analytics.student_activity_readiness
                SET source_scan_complete=true,identities_rotated=true,source_ready=true WHERE singleton""")
            connection.execute(sql.SQL("REVOKE ALL ON analytics.activity_facts FROM {}").format(
                sql.Identifier(name + "_collector")))
        yield bootstrap, name, urls
    finally:
        cleanup(bootstrap, name, sentinel, revision="a017")


def test_presence_opening_losing_context_retries_scope_and_purge(presence_target, tmp_path, monkeypatch):
    bootstrap, name, urls = presence_target
    # Only the window gateway runs in this Core fixture. Principal lookup is a synthetic seam.
    monkeypatch.syspath_prepend(str(CORE))
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://unused@127.0.0.1:1/unused")
    from pymentor_core.app import analytics_presence_gateway as core_presence
    from pymentor_core.app import analytics_windows_gateway as core_windows

    core = runpy.run_path(str(CORE / "tests/analytics_delivery/test_windows_gateway.py"))
    privacy = runpy.run_path(str(ANALYTICS / "tests/privacy_integration/test_signed_deletion_pipeline.py"))
    app, set_scope, _, _, key, env = core["runtime"].__wrapped__(tmp_path, monkeypatch)
    app.include_router(core_presence.router)
    subject = UUID(core["SUBJECT"])
    current = datetime.now(MOSCOW)
    midnight = current.replace(hour=0, minute=0, second=0, microsecond=0)
    # Anchor in a day where three historical quarters fit within the grace period.
    later_quarters_fit = current - midnight >= timedelta(hours=2)
    moment = current - timedelta(minutes=30) if later_quarters_fit else midnight - timedelta(minutes=1)
    other_day = midnight - timedelta(minutes=1) if later_quarters_fit else current

    def coordinates(instant):
        return {"activity_date": instant.date().isoformat(), "slot_no": instant.hour * 4 + instant.minute // 15 + 1}

    opening = {"protocol_version": 1, **coordinates(moment), "course_id": "backend",
               "lesson_id": None, "tool_id": None, "catalog_version": "backend-v1"}
    losing = {**opening, "course_id": "sql", "tool_id": "practice", "lesson_id": "lesson-1",
              "catalog_version": "sql-v1"}
    catalog = json.dumps([
        {"schema_version": 2, "kind": "catalog_snapshot", "control_id": str(uuid4()), "course_id": course,
         "catalog_version": course + "-v1", "track_id": "synthetic", "lessons": [{"lesson_id": "lesson-1"}]}
        for course in ("backend", "sql")
    ])

    def observations(cutoff=None):
        with connect(bootstrap, name) as connection:
            return connection.execute("""SELECT activity_date,slot_no,course_id,lesson_id,first_confirmed_at
                FROM analytics.student_activity_presence
                WHERE subject_ref=%s AND first_confirmed_at <= COALESCE(%s,current_timestamp)
                ORDER BY activity_date,slot_no,course_id,lesson_id""", (subject, cutoff)).fetchall()

    with privacy["authority_server"](tmp_path) as (authority, authority_json, trust, producer, command, _):
        async def apply_privacy():
            database = privacy["database"](urls["privacy"])
            runtime = PrivacyRuntime(AuthorityClient(authority), database,
                                     store=PostgresPrivacyStore(database, windows_only=True), windows_only=True)
            try:
                await privacy["observe"](runtime)
                assert await runtime.is_ready()
            finally:
                await database.close()

        asyncio.run(apply_privacy())
        ring = json.loads(trust)
        ring["grant"] = {"issuer": "core-test", "keys": {"k": privacy["pem"](key)}}
        settings = Settings(database_url=urls["collector"], trust_manifest_json=json.dumps(ring),
                            privacy_authority_json=authority_json, fixture_catalog_json=catalog,
                            windows_intake_enabled=True, windows_authoritative_enabled=True,
                            activity_windows_only=True, windows_cohort=core["SUBJECT"],
                            windows_t0=datetime.now(timezone.utc) - timedelta(hours=1))
        collector = create_app("collector", settings)
        schema = collector.openapi()
        operation = schema["paths"][PATH]["post"]
        assert operation["operationId"] == "collectActivityPresence" and "204" in operation["responses"]
        assert operation["security"] == [{"AnalyticsGrant": []}]
        collector_body = operation["requestBody"]["content"]["application/json"]["schema"]
        core_body = app.openapi()["paths"][PATH]["post"]["requestBody"]["content"]["application/json"]["schema"]
        assert collector_body["properties"] == core_body["properties"]
        assert collector_body["additionalProperties"] is core_body["additionalProperties"] is False
        assert set(collector_body["required"]) == set(core_body["required"])

        with collector_listener(collector) as port:
            origin = f"http://127.0.0.1:{port}"
            app.state.analytics_windows_gateway = core_windows.configure({
                **env, "ANALYTICS_WINDOWS_LOCAL_COLLECTOR_ORIGIN": origin,
            })
            with httpx.Client(base_url=origin, timeout=4, trust_env=False) as direct, TestClient(
                app, cookies={"session": "synthetic"},
            ) as client:
                deadline = time.monotonic() + 8
                while direct.get("/ready").status_code != 200 and time.monotonic() < deadline:
                    time.sleep(.05)
                assert direct.get("/ready").status_code == 200
                legacy = app.state.analytics_grant_signer.grant(
                    subject=str(subject), role="user", scope="collect", courses=["backend"],
                    subjects=[], global_read=False,
                )
                legacy_reply = direct.post("/api/analytics/events/batch", json={"events": []},
                                           headers={"Authorization": "Bearer " + legacy})
                assert legacy_reply.status_code == 410
                grant = open_grant(client, core["WRITER"])
                headers = {"Authorization": "Bearer " + grant["grant"]}
                assert observations() == []
                with TestClient(app) as guest:
                    assert guest.post(PATH, json=opening, headers=headers).status_code == 401
                assert direct.post(PATH, json=opening, headers=headers).status_code == 401
                forged = {**opening, "subject_ref": str(uuid4())}
                assert client.post(PATH, json=forged, headers=headers).status_code == 400
                assert client.post(PATH, json={**losing, "lesson_id": "locked"}, headers=headers).status_code == 403
                assert client.post(PATH, json={**opening, "course_id": "unassigned"}, headers=headers).status_code == 403
                assert client.post(PATH, json={**opening, "tool_id": "workspace", "catalog_version": None},
                                   headers=headers).status_code == 403
                assert client.post(PATH, json={**opening, "catalog_version": "unknown"}, headers=headers).status_code == 403
                too_old = {**opening, "activity_date": (moment.date() - timedelta(days=3)).isoformat()}
                assert client.post(PATH, json=too_old, headers=headers).status_code == 400
                assert observations() == []

                before = datetime.now(timezone.utc)
                accepted = client.post(PATH, json=opening, headers=headers)
                assert accepted.status_code == 204 and not accepted.content
                rows = observations()
                assert len(rows) == 1 and rows[0][:4] == (moment.date(), opening["slot_no"], "backend", None)
                assert before < rows[0][4] <= datetime.now(timezone.utc)
                assert observations(before) == []
                assert observations(rows[0][4]) == rows
                assert client.post(PATH, json=opening, headers=headers).status_code == 204
                assert observations() == rows
                assert client.post(PATH, json=losing, headers=headers).status_code == 204
                expected = {rows[0][:4], (moment.date(), opening["slot_no"], "sql", "lesson-1")}
                for instant in (moment - timedelta(minutes=15), moment - timedelta(minutes=30), other_day):
                    spread = {**opening, **coordinates(instant)}
                    response = client.post(PATH, json=spread, headers=headers)
                    assert response.status_code == 204, response.json().get("code") if response.content else None
                    expected.add((instant.date(), spread["slot_no"], "backend", None))
                assert {row[:4] for row in observations()} == expected
                assert len(expected) == 5

                # Use an explicit Collector clock to exercise allowed clock skew while
                # PostgreSQL supplies the actual receipt and the quarter visibility bound.
                future = current + timedelta(minutes=30)
                early_opening = {**opening, **coordinates(future)}
                start, _ = window_bounds(WindowCoordinate(
                    activity_date=future.date(), slot_no=early_opening["slot_no"],
                ))

                class AheadOfDatabaseClock(datetime):
                    @classmethod
                    def now(cls, tz=None):
                        return (start - timedelta(minutes=1)).astimezone(tz)

                with monkeypatch.context() as early_clock:
                    early_clock.setattr(presence_router, "datetime", AheadOfDatabaseClock)
                    response = client.post(PATH, json=early_opening, headers=headers)
                    assert response.status_code == 204, response.json().get("code") if response.content else None
                assert {row[:4] for row in observations(start)} == expected
                visible_at = start + timedelta(microseconds=1)
                acknowledged = (future.date(), early_opening["slot_no"], "backend", None, visible_at)
                assert acknowledged in observations(visible_at)
                with connect(bootstrap, name) as connection:
                    assert connection.execute("SELECT count(*) FROM analytics.activity_facts").fetchone() == (0,)
                    assert connection.execute("SELECT count(*) FROM analytics.student_activity_windows").fetchone() == (0,)

                set_scope(["backend"], platform=True)
                assert client.post(PATH, json=losing, headers=headers).status_code == 403
                delete = DeletionFence(schema_version=2, kind="deletion_fence", control_id=uuid4(),
                                       subject_ref=subject, epoch=1, occurred_at=datetime.now(timezone.utc))
                append = AuthorityClient(authority).append(delete, producer="synthetic",
                    producer_token=privacy["producer_token"](producer), command_key=command)
                assert asyncio.run(append).seq == 1
                asyncio.run(apply_privacy())
                assert observations(visible_at) == []
                deadline = time.monotonic() + 8
                while direct.get("/ready").status_code != 200 and time.monotonic() < deadline:
                    time.sleep(.05)
                assert direct.get("/ready").status_code == 200
                denied = client.post(PATH, json=opening, headers=headers)
                assert denied.status_code == 403, denied.json().get("code")
                assert observations(visible_at) == []
