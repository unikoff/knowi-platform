"""Private R2 course reports on an owned synthetic database and the Query role."""
import asyncio
from datetime import datetime, time, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
import httpx
import jwt
from psycopg import sql
from psycopg.types.json import Jsonb
import pytest
from sqlalchemy import text

from pymentor_analytics.adapters.auth.verifier import GrantVerifier
from pymentor_analytics.adapters.postgres.activity_projection_reports import ProjectionUnavailable
from pymentor_analytics.adapters.postgres.course_visitors import PostgresCourseWindowReports
from pymentor_analytics.adapters.postgres.database import Database
from pymentor_analytics.adapters.postgres.migrate import upgrade
from pymentor_analytics.app.config import Settings
from pymentor_analytics.contracts.auth_v1 import AuthorizationError
from pymentor_analytics.contracts.course_visitors import (
    MOSCOW, CourseStudyTimeAggregation, CourseStudyTimeGrant, CourseVisitorAggregation,
    CourseVisitorDiscovery, CourseVisitorGrant,
)
from pymentor_analytics.modules.analytics.api.course_visitors_router import router
from tools.bootstrap_postgres import cleanup, config, connect, create


ROOT = Path(__file__).resolve().parents[2]
REVISION = "a017"
NONCE = "e" * 32


@pytest.fixture
def course_window_target():
    if os.environ.get("ANALYTICS_RUN_COURSE_WINDOW_SYNTHETIC") != "1":
        pytest.skip("explicit disposable course windows PostgreSQL opt-in required")
    config_path = Path(os.environ.get("ANALYTICS_COURSE_WINDOW_PG_CONFIG", ROOT / ".local/postgres-connection.json"))
    data = config(config_path)
    name, sentinel, urls = create(data, revision=REVISION)
    try:
        upgrade(Settings(database_url=urls["migrate"]), target_revision=REVISION)
        with connect(data, name) as connection:
            assert connection.execute("SELECT token FROM public.analytics_test_sentinel").fetchone() == (sentinel,)
            assert connection.execute("SELECT version_num FROM public.alembic_version").fetchone() == (REVISION,)
        yield data, name, urls
    finally:
        cleanup(data, name, sentinel, revision=REVISION)


def _digest(subject):
    return sha256((NONCE + str(subject)).encode()).hexdigest()


def _grant(actor, course, *, study):
    stamp = int(datetime.now(timezone.utc).timestamp())
    grant = CourseStudyTimeGrant if study else CourseVisitorGrant
    return grant(grant_version=1, sub=actor, iss="core", course_id=course, body_sha256="0" * 64,
                 aud="analytics-course-study-time" if study else "analytics-course-visitors",
                 iat=stamp, nbf=stamp, exp=stamp + 15)


async def _read_private_course_http(reports, actor, values, *, study):
    async def ready():
        return True

    app = FastAPI()
    app.include_router(router)
    key = Ed25519PrivateKey.generate()
    public_key = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    app.state.grant_verifier = GrantVerifier(issuer="core", public_keys={"fixture": public_key})
    app.state.trust_manifest_validated = True
    app.state.probe = SimpleNamespace(is_ready=ready)
    app.state.course_visitor_slots = asyncio.Semaphore(1)
    app.state.settings = SimpleNamespace(db_timeout_seconds=3)
    app.state.course_window_reports = reports
    at = datetime.now(timezone.utc)
    body = json.dumps({"at": at.isoformat(), "nonce": NONCE, "operation": "aggregate", **values}).encode()
    grant = _grant(actor, "course-b", study=study).model_dump(mode="json")
    grant["body_sha256"] = sha256(body).hexdigest()
    token = jwt.encode(grant, key, algorithm="EdDSA", headers={"kid": "fixture"})
    route = "study-time" if study else "visitors"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.post(f"/internal/analytics/v1/course/{route}", content=body, headers={
            "Authorization": "Bearer " + token, "Content-Type": "application/json",
        })


def _seed(connection, actor, learner, day, start):
    # Same learner and day in both courses. A has an opening and a losing
    # overlap. B has the winning activity, a second slot, and a second-day visit.
    boundary = start + timedelta(hours=10, minutes=15)
    presences = [
        (learner, day, 37, "course-a", None, start + timedelta(hours=9, microseconds=1)),
        (learner, day, 41, "course-a", "loser", start + timedelta(hours=10, minutes=5)),
        (learner, day, 41, "course-b", "winner", start + timedelta(hours=10, minutes=5)),
        (learner, day, 42, "course-b", "winner", start + timedelta(hours=10, minutes=16)),
        (learner, day - timedelta(days=1), 92, "course-b", None, start - timedelta(hours=1)),
        (learner, day - timedelta(days=2), 96, "course-b", None, start + timedelta(hours=12)),
        (actor, day, 41, "course-b", "winner", start + timedelta(hours=10, minutes=5)),
        (learner, day, 41, "course-edge", None, boundary),
        (actor, day, 42, "course-edge", None, boundary + timedelta(microseconds=1)),
    ]
    with connection.transaction(), connection.cursor() as cursor:
        cursor.executemany("""INSERT INTO analytics.student_activity_presence
            (subject_ref, activity_date, slot_no, course_id, lesson_id, first_confirmed_at)
            VALUES (%s,%s,%s,%s,%s,%s)""", presences)
        for subject, slot, amount in ((learner, 41, 60_000), (learner, 42, 120_000), (actor, 41, 40_000)):
            key = (subject, day, slot)
            cursor.execute("""INSERT INTO analytics.student_activity_window_control
                (student_id, activity_date, slot_no, revision, phase) VALUES (%s,%s,%s,1,'verified')""", key)
            cursor.execute("""INSERT INTO analytics.student_activity_windows
                (student_id, activity_date, slot_no, stats, revision) VALUES (%s,%s,%s,%s,1)""",
                (*key, Jsonb([{"tool_id": "theory", "course_id": "course-b", "lesson_id": "winner", "active_ms": amount}])))
            cursor.execute("""UPDATE analytics.student_activity_window_control SET report_ready=TRUE
                WHERE (student_id,activity_date,slot_no)=(%s,%s,%s)""", key)
        cursor.execute("""UPDATE analytics.student_activity_readiness
            SET source_scan_complete=TRUE,identities_rotated=TRUE,source_ready=TRUE WHERE singleton""")


@pytest.mark.parametrize("check_measurement", [False, True], ids=["visits", "study-time"])
def test_course_windows_keep_visits_cohorts_quarter_edges_and_access(course_window_target, check_measurement):
    data, name, urls = course_window_target
    actor, learner = uuid4(), uuid4()
    day = datetime.now(MOSCOW).date() - timedelta(days=2)
    start = datetime.combine(day, time.min, MOSCOW).astimezone(timezone.utc)
    cutoff = start + timedelta(hours=10, minutes=6)
    digest = _digest(learner)
    excluded = _digest(actor)
    discovery = CourseVisitorDiscovery(at=cutoff, nonce=NONCE, operation="discover")
    visit = CourseVisitorAggregation(at=cutoff, nonce=NONCE, operation="aggregate",
                                     active_subscriptions=[], inactive_subscriptions=[digest])
    study = CourseStudyTimeAggregation(at=cutoff, nonce=NONCE, operation="aggregate",
                                      active_subscriptions=[], inactive_subscriptions=[digest], excluded_subjects=[excluded])
    with connect(data, name) as connection:
        _seed(connection, actor, learner, day, start)

    async def run():
        db = Database(Settings(database_url=urls["query"]))

        async def guard(_session):
            return None

        db.transaction_guard = guard
        reports = PostgresCourseWindowReports(db)
        try:
            # Prove the R2 readers work with Query-role access to only retained data.
            # Revoke access in this synthetic DB even while old objects still exist.
            with connect(data, name) as connection:
                connection.execute(sql.SQL("REVOKE SELECT ON analytics.activity_facts FROM {}").format(
                    sql.Identifier(name + "_query")))
            async with db.transaction() as session:
                assert (await session.execute(text("""
                    SELECT has_table_privilege('analytics.activity_facts', 'SELECT')
                """))).scalar_one() is False
            visits_a = await reports.discover_visitors(_grant(actor, "course-a", study=False), discovery)
            assert visits_a.subject_digests == [digest]
            overview = await reports.read_visitors(_grant(actor, "course-a", study=False), visit)
            assert overview.daily[-1].without_subscription == 1
            assert overview.daily[-1].with_subscription is None
            assert overview.daily[-2].without_subscription is None
            visits_b = await reports.discover_visitors(_grant(actor, "course-b", study=False), discovery)
            assert visits_b.subject_digests == sorted([digest, excluded])
            visit_b = visit.model_copy(update={"active_subscriptions": [excluded]})
            overview_b = await reports.read_visitors(_grant(actor, "course-b", study=False), visit_b)
            assert overview_b.daily[-1].without_subscription == overview_b.daily[-2].without_subscription == 1
            assert overview_b.daily[-3].without_subscription is None  # accepted after signed cutoff

            boundary = cutoff.replace(minute=15)
            edge_grant = _grant(actor, "course-edge", study=False)
            before_boundary = await reports.discover_visitors(edge_grant, discovery)
            at_boundary = await reports.discover_visitors(edge_grant, discovery.model_copy(update={"at": boundary}))
            after_boundary = await reports.discover_visitors(
                edge_grant, discovery.model_copy(update={"at": boundary + timedelta(microseconds=1)}),
            )
            assert before_boundary.subject_digests == []
            assert at_boundary.subject_digests == [digest]
            assert after_boundary.subject_digests == sorted([digest, excluded])

            if not check_measurement:
                return
            async with db.transaction() as session:
                assert (await session.execute(text("""
                    SELECT count(student_id) FROM analytics.student_activity_window_control
                    WHERE report_ready AND report_revision=revision AND report_change_generation=change_generation
                """))).scalar_one() == 3

            empty_study = study.model_copy(update={"inactive_subscriptions": [], "excluded_subjects": []})
            course_a = await reports.read_study_time(_grant(actor, "course-a", study=True), empty_study)
            assert all(row.without_subscription is None and row.with_subscription is None for row in course_a.daily)
            course_b_grant = _grant(actor, "course-b", study=True)
            measured = await reports.read_study_time(course_b_grant, discovery)
            assert measured.subject_digests == sorted([digest, excluded])
            for minute, expected in ((6, 60_000), (15, 60_000), (16, 180_000)):
                to = cutoff.replace(minute=minute)
                report = await reports.read_study_time(course_b_grant, study.model_copy(update={"at": to}))
                assert report.daily[-1].without_subscription.model_dump() == {"active_ms": expected, "learners": 1}
                assert report.daily[-1].with_subscription is None
                assert report.daily[-2].without_subscription is None
                assert report.from_time == start - timedelta(days=29)
                assert report.to_time == to and report.current_slot_partial is False
                assert report.effective_to_time == cutoff.replace(minute=15 if minute <= 15 else 30)

            # A future requested end still exposes only confirmation through the current quarter.
            future = datetime.now(timezone.utc) + timedelta(minutes=15)
            open_window = await reports.read_study_time(_grant(actor, "no-measurement", study=True),
                empty_study.model_copy(update={"at": future}))
            assert open_window.current_slot_partial is True
            assert open_window.effective_to_time == open_window.confirmed_as_of < open_window.to_time

            wrong_cohorts = study.model_copy(update={"excluded_subjects": []})
            with pytest.raises(ProjectionUnavailable):
                await reports.read_study_time(course_b_grant, wrong_cohorts)
            with connect(data, name) as connection:
                connection.execute("""UPDATE analytics.student_activity_window_control SET change_generation=1
                    WHERE student_id=%s AND activity_date=%s AND slot_no=41""", (learner, day))
            with pytest.raises(ProjectionUnavailable):
                await reports.read_study_time(course_b_grant, study)
            with connect(data, name) as connection, connection.transaction():
                connection.execute("""UPDATE analytics.student_activity_windows SET revision=2,stats=%s
                    WHERE student_id=%s AND activity_date=%s AND slot_no=41""",
                    (Jsonb([{"tool_id": "theory", "course_id": "course-b", "lesson_id": "winner", "active_ms": 90_000}]),
                     learner, day))
                connection.execute("""UPDATE analytics.student_activity_window_control SET revision=2,report_ready=TRUE
                    WHERE student_id=%s AND activity_date=%s AND slot_no=41""", (learner, day))
            corrected = await reports.read_study_time(course_b_grant, study)
            assert corrected.daily[-1].without_subscription.active_ms == 90_000

            study_values = {"active_subscriptions": [], "inactive_subscriptions": [digest], "excluded_subjects": [excluded]}
            http_study = await _read_private_course_http(reports, actor, study_values, study=True)
            assert http_study.status_code == 200 and http_study.headers["Cache-Control"] == "no-store"
            measured_day = next(row for row in http_study.json()["daily"] if row["date"] == day.isoformat())
            assert measured_day["without_subscription"] == {"active_ms": 210_000, "learners": 1}
            assert measured_day["with_subscription"] is None
            visits_values = {"active_subscriptions": [excluded], "inactive_subscriptions": [digest]}
            http_visits = await _read_private_course_http(reports, actor, visits_values, study=False)
            assert http_visits.status_code == 200
            visit_day = next(row for row in http_visits.json()["daily"] if row["date"] == day.isoformat())
            assert visit_day["without_subscription"] == 1 and visit_day["with_subscription"] == 1

            with connect(data, name) as connection:
                connection.execute("""INSERT INTO analytics.subject_fences (subject_ref,epoch,deleted,control_id)
                    VALUES (%s,1,TRUE,%s)""", (actor, uuid4()))
            with pytest.raises(AuthorizationError):
                await reports.read_visitors(_grant(actor, "course-a", study=False), visit)
            with pytest.raises(AuthorizationError):
                await reports.read_study_time(course_b_grant, study)
            assert (await _read_private_course_http(reports, actor, study_values, study=True)).status_code == 403
            assert (await _read_private_course_http(reports, actor, visits_values, study=False)).status_code == 403
        finally:
            await db.close()

    asyncio.run(run())


def test_study_time_certified_incomplete_history_keeps_proofs_and_cohorts(course_window_target):
    data, name, urls = course_window_target
    actor, learner = uuid4(), uuid4()
    day = datetime.now(MOSCOW).date() - timedelta(days=2)
    start = datetime.combine(day, time.min, MOSCOW).astimezone(timezone.utc)
    cutoff = start + timedelta(hours=12)
    request = CourseStudyTimeAggregation(at=cutoff, nonce=NONCE, operation="aggregate",
        active_subscriptions=[], inactive_subscriptions=[_digest(learner)], excluded_subjects=[_digest(actor)])
    discovery = CourseVisitorDiscovery(at=cutoff, nonce=NONCE, operation="discover")
    with connect(data, name) as connection:
        _seed(connection, actor, learner, day, start)
        with connection.transaction(), connection.cursor() as cursor:
            for slot in range(43, 48):
                key = (learner, day, slot)
                cursor.execute("""INSERT INTO analytics.student_activity_window_control
                    (student_id,activity_date,slot_no,revision,phase)
                    VALUES (%s,%s,%s,1,'incomplete_coverage')""", key)
                cursor.execute("""INSERT INTO analytics.student_activity_windows
                    (student_id,activity_date,slot_no,stats,revision) VALUES (%s,%s,%s,%s,1)""",
                    (*key, Jsonb([{"tool_id": "theory", "course_id": "course-b", "lesson_id": "winner", "active_ms": 1000 * slot}])))
                cursor.execute("""INSERT INTO analytics.student_activity_presence
                    (subject_ref,activity_date,slot_no,course_id,lesson_id,first_confirmed_at)
                    VALUES (%s,%s,%s,'course-b','winner',%s)""", (*key, start + timedelta(hours=10)))
                cursor.execute("""UPDATE analytics.student_activity_window_control SET report_ready=TRUE
                    WHERE (student_id,activity_date,slot_no)=(%s,%s,%s)""", key)

    async def run():
        db = Database(Settings(database_url=urls["query"]))
        async def guard(_session):
            return None
        db.transaction_guard = guard
        reports = PostgresCourseWindowReports(db)
        grant = _grant(actor, "course-b", study=True)
        try:
            candidates = await reports.read_study_time(grant, discovery)
            assert candidates.subject_digests == sorted([_digest(learner), _digest(actor)])
            report = await reports.read_study_time(grant, request)
            assert report.historical_coverage_partial is True
            assert report.current_slot_partial is False
            assert report.daily[-1].without_subscription.model_dump() == {
                "active_ms": 180_000 + sum(1000 * slot for slot in range(43, 48)), "learners": 1,
            }
            assert report.daily[-1].with_subscription is None
            assert report.model_dump(mode="json")["historical_coverage_partial"] is True
            for update in (
                "report_ready=FALSE", "change_generation=change_generation+1", "phase='pending_reconciliation'",
            ):
                with connect(data, name) as connection:
                    connection.execute(f"""UPDATE analytics.student_activity_window_control SET {update}
                        WHERE student_id=%s AND activity_date=%s AND slot_no=43""", (learner, day))
                with pytest.raises(ProjectionUnavailable):
                    await reports.read_study_time(grant, request)
                with connect(data, name) as connection:
                    connection.execute("""UPDATE analytics.student_activity_window_control
                        SET phase='incomplete_coverage',change_generation=0,report_ready=TRUE
                        WHERE student_id=%s AND activity_date=%s AND slot_no=43""", (learner, day))
            with connect(data, name) as connection:
                connection.execute("""UPDATE analytics.student_activity_windows SET revision=2
                    WHERE student_id=%s AND activity_date=%s AND slot_no=43""", (learner, day))
            with pytest.raises(ProjectionUnavailable):
                await reports.read_study_time(grant, request)
            with connect(data, name) as connection:
                connection.execute("""UPDATE analytics.student_activity_windows SET revision=1
                    WHERE student_id=%s AND activity_date=%s AND slot_no=43""", (learner, day))
                connection.execute("UPDATE analytics.student_activity_readiness SET source_ready=FALSE WHERE singleton")
            with pytest.raises(ProjectionUnavailable):
                await reports.read_study_time(grant, request)
        finally:
            await db.close()
    asyncio.run(run())
