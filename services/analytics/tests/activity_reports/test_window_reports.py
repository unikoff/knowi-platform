"""CORP-609 quarter semantics and signed Query requests on disposable PostgreSQL."""
from datetime import date, datetime, time, timedelta, timezone
import os
import re
from urllib.parse import urlparse
from uuid import uuid4

from fastapi.testclient import TestClient
import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb
from pydantic import SecretStr
import pytest
from sqlalchemy import text

from pymentor_analytics.adapters.postgres.database import Database
from pymentor_analytics.adapters.postgres.migrate import upgrade
from pymentor_analytics.adapters.postgres.student_window_reports import PostgresStudentWindowReport
from pymentor_analytics.app.config import Settings
from pymentor_analytics.modules.analytics.api.measured_calendar_router import router as measured_router
from pymentor_analytics.modules.analytics.reports.window_period import MOSCOW, effective_window_period
from test_activity_http import PATH, USER, OTHER, make_app


def _at(hour, minute=0):
    return datetime(2026, 11, 28, hour, minute, tzinfo=timezone.utc)


@pytest.mark.parametrize(("start", "end", "cut", "first", "last", "partial"), (
    (_at(7), _at(7, 6), _at(8), _at(7), _at(7, 15), False),
    (_at(7), _at(7, 15), _at(8), _at(7), _at(7, 15), False),
    (_at(7, 15), _at(7, 16), _at(8), _at(7, 15), _at(7, 30), False),
    (_at(7, 12), _at(7, 13), _at(7, 8), _at(7), _at(7, 8), True),
    (_at(6, 59), _at(7, 5), _at(7, 8), _at(6, 45), _at(7, 8), True),
    (_at(7), _at(8), _at(7, 15), _at(7), _at(7, 15), False),
    (_at(7), _at(8), _at(6), _at(7), _at(7), False),
))
def test_effective_quarter_edges(start, end, cut, first, last, partial):
    period = effective_window_period(start, end, cut)
    assert period.as_dict() == {
        "effective_from_time": first, "effective_to_time": last,
        "current_slot_partial": partial, "confirmed_as_of": cut,
    }
    assert (period.first_key is None) == (period.last_key is None) == (first == last)


def test_window_keys_follow_moscow_midnight_and_zero_width_is_rejected():
    start = _at(20, 59) + timedelta(seconds=59)
    period = effective_window_period(start, start + timedelta(seconds=2), _at(23))
    assert period.first_key == (date(2026, 11, 28), 96)
    assert period.last_key == (date(2026, 11, 29), 1)
    with pytest.raises(ValueError, match="positive"):
        effective_window_period(start, start, _at(23))


@pytest.fixture
def window_query_database():
    dsn = os.environ.get("ANALYTICS_R2_REPORT_FIXTURE_URL")
    if dsn is None:
        pytest.skip("isolated analytics_report_test_<id> PostgreSQL fixture required")
    url = urlparse(dsn)
    name = url.path.removeprefix("/")
    if (url.scheme != "postgresql" or url.hostname != "127.0.0.1"
            or not re.fullmatch(r"analytics_report_test_[0-9a-f]{12}", name) or url.username != "postgres"
            or url.port is None or url.port <= 10_000 or url.port in (57382, 57392, 62332, 62333)
            or url.query or url.fragment):
        raise ValueError("disposable loopback report fixture required")
    with psycopg.connect(dsn, autocommit=True) as owner:
        assert owner.execute("SELECT current_database()").fetchone() == (name,)
        assert owner.execute("SELECT to_regnamespace('analytics')").fetchone() == (None,)
        migrate = f"{name}_migrate"
        for role in ("collector", "processor", "privacy", "query", "transfer_status", "migrate"):
            owner.execute(sql.SQL("CREATE ROLE {} LOGIN NOINHERIT NOSUPERUSER NOBYPASSRLS")
                          .format(sql.Identifier(f"{name}_{role}")))
        owner.execute(sql.SQL("ALTER DATABASE {} OWNER TO {}").format(sql.Identifier(name), sql.Identifier(migrate)))
        # The app allowlists its shared local port; this fixture instead uses a
        # random published port and validates the disposable host and DB above.
        migrate_url = f"postgresql://{migrate}@127.0.0.1:{url.port}/{name}"
        upgrade(Settings.model_construct(database_url=SecretStr(migrate_url)), target_revision="a017")
        reader = f"{name}_query"
        # Exercise the a017 roles, with all legacy report sources inaccessible.
        old = owner.execute("""
            SELECT c.relname,array_agg(a.attname ORDER BY a.attnum)
            FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            JOIN pg_attribute a ON a.attrelid=c.oid
            WHERE n.nspname='analytics' AND c.relkind IN ('r','p','v','m','f') AND a.attnum>0 AND NOT a.attisdropped
              AND (c.relname='activity_facts' OR c.relname LIKE 'activity_projection%'
                   OR c.relname IN ('activity_course_days','activity_credit_windows','activity_credit_days'))
            GROUP BY c.relname
        """).fetchall()
        assert old
        for relation, columns in old:
            table = sql.Identifier("analytics", relation)
            role = sql.Identifier(reader)
            owner.execute(sql.SQL("REVOKE ALL ON {} FROM {}").format(table, role))
            owner.execute(sql.SQL("REVOKE SELECT ({}) ON {} FROM {}").format(
                sql.SQL(",").join(map(sql.Identifier, columns)), table, role,
            ))
            assert owner.execute("SELECT has_any_column_privilege(%s,%s,'SELECT')",
                                 (reader, f"analytics.{relation}")).fetchone() == (False,)
        reader_url = f"postgresql://{reader}@127.0.0.1:{url.port}/{name}"
        database = Database(Settings.model_construct(database_url=SecretStr(reader_url)))

        async def privacy_guard(session):
            await session.execute(text("SELECT 1"))

        database.transaction_guard = privacy_guard
        database.transaction_exit_guard = privacy_guard
        yield owner, database


def _at_moscow(day, hour=0, minute=0, second=0):
    return datetime.combine(day, time(hour, minute, second), MOSCOW).astimezone(timezone.utc)


def _presence(owner, student, day, slot, course, lesson=None, *, received_after=timedelta(seconds=-1)):
    owner.execute("""
        INSERT INTO analytics.student_activity_presence(subject_ref,activity_date,slot_no,course_id,lesson_id,first_confirmed_at)
        VALUES (%s,%s,%s,%s,%s,statement_timestamp()+%s) ON CONFLICT DO NOTHING
    """, (student, day, slot, course, lesson, received_after))


def _window(owner, student, day, slot, amount, *, revision=1, phase="verified", ready=True):
    with owner.transaction():
        owner.execute("""
            INSERT INTO analytics.student_activity_window_control
                (student_id,activity_date,slot_no,revision,phase,report_ready,change_generation)
            VALUES (%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (student_id,activity_date,slot_no) DO UPDATE SET
                revision=excluded.revision,phase=excluded.phase,report_ready=excluded.report_ready,
                change_generation=excluded.change_generation
        """, (student, day, slot, revision, phase, ready, revision))
        owner.execute("""
            INSERT INTO analytics.student_activity_windows(student_id,activity_date,slot_no,stats,revision)
            VALUES (%s,%s,%s,%s,%s)
            ON CONFLICT (student_id,activity_date,slot_no) DO UPDATE SET stats=excluded.stats,revision=excluded.revision
        """, (student, day, slot, Jsonb([{"tool_id": "theory", "course_id": "backend",
                                         "lesson_id": "lesson-a", "active_ms": amount}]), revision))
        _presence(owner, student, day, slot, "backend", "lesson-a")


def test_windows_http_intervals_presence_acl_and_late_delta(window_query_database):
    owner, database = window_query_database
    today = owner.execute("SELECT (statement_timestamp() AT TIME ZONE 'Europe/Moscow')::date").fetchone()[0]
    day = today - timedelta(days=4)
    following = day + timedelta(days=1)
    app, token = make_app(courses=("backend", "other", "later"))
    app.include_router(measured_router)
    store = PostgresStudentWindowReport(database, None)
    app.state.activity_reports = store
    headers = {"Authorization": f"Bearer {token}"}
    start, end = _at_moscow(day, 10), _at_moscow(day, 10, 6)
    interval = {"course_id": "backend", "from_time": start.isoformat(), "to_time": end.isoformat()}
    history = {
        "course_id": "backend", "from_time": _at_moscow(day).isoformat(),
        "to_time": _at_moscow(today).isoformat(),
    }
    with TestClient(app) as client:
        try:
            assert client.get(PATH, params=interval, headers=headers).status_code == 503
            owner.execute("""
                UPDATE analytics.student_activity_readiness
                SET source_scan_complete=true,identities_rotated=true,source_ready=true
            """)
            _presence(owner, USER, day, 45, "later")
            earlier = {**interval, "course_id": "later", "to_time": _at_moscow(day, 10, 15).isoformat()}
            later = {**earlier, "from_time": _at_moscow(day, 11).isoformat(),
                     "to_time": _at_moscow(day, 11, 15).isoformat()}
            out_of_period = client.get(PATH, params=earlier, headers=headers)
            assert out_of_period.status_code == 200 and out_of_period.json()["totals"]["unique_visitors"] == 0
            in_period = client.get(PATH, params=later, headers=headers)
            assert in_period.json()["totals"] == {"unique_visitors": 1, "active_ms": 0, "theory_ms": 0, "practice_ms": 0}

            _presence(owner, USER, day, 41, "later", received_after=timedelta(days=1))
            before_confirmation = client.get(PATH + "/details", params=earlier, headers=headers)
            assert before_confirmation.status_code == 200 and before_confirmation.json()["rows"] == []
            seen = client.get(PATH + "/details", params=later, headers=headers)
            assert seen.json()["report"]["totals"] == in_period.json()["totals"]

            _window(owner, USER, day, 41, 300_000)
            _window(owner, USER, day, 42, 120_000)
            _window(owner, OTHER, day, 41, 1_000)
            _window(owner, USER, day, 96, 1_000)
            _window(owner, USER, following, 1, 1_000)
            _presence(owner, USER, following, 1, "backend")
            _presence(owner, USER, day, 41, "other")
            _presence(owner, uuid4(), day, 45, "backend")
            _presence(owner, uuid4(), day, 41, "backend", received_after=timedelta(days=1))

            response = client.get(PATH, params=interval, headers=headers)
            assert response.status_code == 200, response.text
            assert response.headers["cache-control"] == "no-store"
            result = response.json()
            assert datetime.fromisoformat(result["to_time"]) == end
            assert datetime.fromisoformat(result["effective_from_time"]) == start
            assert datetime.fromisoformat(result["effective_to_time"]) == _at_moscow(day, 10, 15)
            assert result["current_slot_partial"] is False
            assert result["totals"] == {"unique_visitors": 1, "active_ms": 300_000,
                                         "theory_ms": 300_000, "practice_ms": 0}
            exact = client.get(PATH, params={**interval, "to_time": _at_moscow(day, 10, 15).isoformat()}, headers=headers)
            assert exact.json()["totals"] == result["totals"]
            midnight = client.get(PATH, params={
                **interval, "from_time": _at_moscow(day, 23, 59, 59).isoformat(),
                "to_time": _at_moscow(following, 0, 0, 1).isoformat(),
            }, headers=headers)
            assert [row["active_ms"] for row in midnight.json()["daily"]] == [1000, 1000]
            assert midnight.json()["totals"]["unique_visitors"] == 1
            open_only = client.get(PATH, params={**interval, "course_id": "other"}, headers=headers)
            assert open_only.json()["totals"]["unique_visitors"] == 1
            assert open_only.json()["totals"]["active_ms"] == 0
            measured = client.get("/api/analytics/reports/measured-calendar",
                                  params={"year": day.year, "month": day.month, "course_id": "other"}, headers=headers)
            assert measured.status_code == 200 and measured.json()["days"] == []
            assert measured.json()["confirmed_as_of"]
            current = client.get(PATH, params={
                **interval, "from_time": _at_moscow(today).isoformat(),
                "to_time": _at_moscow(today + timedelta(days=1)).isoformat(),
            }, headers=headers).json()
            cutoff = datetime.fromisoformat(current["confirmed_as_of"])
            assert datetime.fromisoformat(current["effective_to_time"]) == cutoff
            assert current["current_slot_partial"] is bool(cutoff.minute % 15 or cutoff.second or cutoff.microsecond)

            first = client.get(PATH + "/details", params={**interval, "limit": 1}, headers=headers)
            final = client.get(PATH + "/details", params={**interval, "limit": 1, "offset": 1}, headers=headers)
            assert first.json()["rows"][0]["level"] == "course" and first.json()["next_offset"] == 1
            assert final.json()["rows"][0]["lesson_id"] == "lesson-a" and final.json()["next_offset"] is None
            outline = client.post(PATH + "/outline", json={
                **interval, "chapters": [{"chapter_id": "chapter", "lesson_ids": ["lesson-a"]}],
            }, headers=headers)
            assert outline.json()["lessons"][0]["active_ms"] == 300_000
            assert outline.json()["effective_to_time"] == result["effective_to_time"]
            lifetime = client.post(PATH + "/outline/lifetime", json={
                "course_id": "backend", "chapters": [{"chapter_id": "chapter", "lesson_ids": ["lesson-a"]}],
            }, headers=headers)
            assert lifetime.status_code == 200 and lifetime.json()["lessons"][0]["active_ms"] == 422_000
            assert client.get(PATH, params={**interval, "subject_ref": str(OTHER)}, headers=headers).status_code == 403
            assert client.get(PATH, params={**interval, "course_id": "foreign"}, headers=headers).status_code == 403

            self_verifier = app.state.grant_verifier
            leader, leader_token = make_app(role="leader", subject=OTHER, roster=(USER,), scope="report:student")
            app.state.grant_verifier = leader.state.grant_verifier
            selected = {"course_id": "backend", "subject_ref": str(USER),
                        "chapters": [{"chapter_id": "chapter", "lesson_ids": ["lesson-a"]}]}
            leader_headers = {"Authorization": f"Bearer {leader_token}"}
            selected_lifetime = client.post(PATH + "/outline/lifetime/student", json=selected, headers=leader_headers)
            assert selected_lifetime.status_code == 200
            assert selected_lifetime.json()["lessons"][0]["active_ms"] == 422_000
            assert client.post(PATH + "/outline/lifetime/student", json={**selected, "subject_ref": str(OTHER)},
                               headers=leader_headers).status_code == 403

            admin, admin_token = make_app(role="admin", subject=OTHER, courses=(), global_read=True)
            app.state.grant_verifier = admin.state.grant_verifier
            admin_headers = {"Authorization": f"Bearer {admin_token}"}
            global_report = client.get(PATH, params=interval, headers=admin_headers)
            assert global_report.status_code == 200
            assert global_report.json()["totals"]["unique_visitors"] == 2
            assert global_report.json()["totals"]["active_ms"] == 301_000
            global_detail = client.get(PATH + "/details", params=interval, headers=admin_headers)
            assert global_detail.status_code == 200
            assert global_detail.json()["report"]["totals"] == global_report.json()["totals"]
            app.state.grant_verifier = self_verifier

            cold = client.post(PATH + "/calendar",
                               json={**history, "known_generation": None, "known_revisions": []}, headers=headers).json()
            known = {**history, "known_generation": cold["history_generation"], "known_revisions": cold["revisions"]}
            warm = client.post(PATH + "/calendar", json=known, headers=headers).json()
            assert day.isoformat() in warm["reused_dates"]
            _window(owner, USER, day, 41, 330_000, revision=2, ready=False, phase="pending_reconciliation")
            assert client.get(PATH, params=interval, headers=headers).status_code == 503
            _window(owner, USER, day, 41, 330_000, revision=2, phase="accumulating")
            owner.execute("""
                UPDATE analytics.student_activity_window_control SET change_generation=3
                WHERE student_id=%s AND activity_date=%s AND slot_no=41
            """, (USER, day))
            assert client.get(PATH, params=interval, headers=headers).status_code == 503
            _window(owner, USER, day, 41, 330_000, revision=3, phase="accumulating")
            changed = client.post(PATH + "/calendar", json=known, headers=headers).json()
            assert day.isoformat() not in changed["reused_dates"]
            ordinary = client.get(PATH, params={**history, "history_revisions": True}, headers=headers).json()
            assert changed["daily"] == [row for row in ordinary["daily"] if row["date"] == day.isoformat()]
            assert changed["daily"][0]["active_ms"] == 451_000
            assert next(item for item in changed["revisions"] if item["date"] == day.isoformat()) in ordinary["history_revisions"]

            owner.execute("UPDATE analytics.student_activity_readiness SET generation=generation+1")
            reset = client.post(PATH + "/calendar", json=known, headers=headers).json()
            assert reset["history_generation"] != cold["history_generation"] and not reset["reused_dates"]
            owner.execute("INSERT INTO analytics.subject_fences VALUES (%s,1,true,%s)", (USER, uuid4()))
            assert client.get(PATH, params=interval, headers=headers).status_code == 403
        finally:
            client.portal.call(database.close)


def test_certified_incomplete_windows_are_scoped_and_partial(window_query_database):
    owner, database = window_query_database
    today = owner.execute("SELECT (statement_timestamp() AT TIME ZONE 'Europe/Moscow')::date").fetchone()[0]
    day = today - timedelta(days=4)
    owner.execute("""UPDATE analytics.student_activity_readiness
                     SET source_scan_complete=true,identities_rotated=true,source_ready=true""")
    _window(owner, USER, day, 41, 300_000, phase="incomplete_coverage")
    _presence(owner, USER, day, 41, "later")
    app, token = make_app(courses=("backend", "other", "later"))
    app.include_router(measured_router)
    app.state.activity_reports = PostgresStudentWindowReport(database, None)
    headers = {"Authorization": f"Bearer {token}"}
    interval = {"course_id": "backend", "from_time": _at_moscow(day, 10).isoformat(),
                "to_time": _at_moscow(day, 10, 15).isoformat()}
    history = {"course_id": "backend", "from_time": _at_moscow(day).isoformat(),
               "to_time": _at_moscow(today).isoformat(), "known_generation": None, "known_revisions": []}
    with TestClient(app) as client:
        try:
            report = client.get(PATH, params=interval, headers=headers)
            assert report.status_code == 200, report.text
            assert report.json()["quality"] == "partial" and report.json()["totals"]["active_ms"] == 300_000
            unrelated = client.get(PATH, params={**interval, "course_id": "other"}, headers=headers)
            assert unrelated.status_code == 200 and unrelated.json()["quality"] == "unknown"
            zero = client.get(PATH, params={**interval, "course_id": "later"}, headers=headers).json()
            assert zero["status"] == "ok" and zero["quality"] == "partial" and zero["totals"]["active_ms"] == 0
            measured = client.get("/api/analytics/reports/measured-calendar",
                                  params={"year": day.year, "month": day.month, "course_id": "backend"}, headers=headers)
            assert measured.status_code == 200 and measured.json()["coverage"] == "partial"
            outline = client.post(PATH + "/outline/lifetime", json={
                "course_id": "backend", "chapters": [{"chapter_id": "chapter", "lesson_ids": ["lesson-a"]}],
            }, headers=headers)
            assert outline.status_code == 200, outline.text
            assert outline.json()["quality"] == "partial" and outline.json()["lessons"][0]["active_ms"] == 300_000
            lesson = client.get(PATH, params={**interval, "lesson_id": "lesson-a"}, headers=headers)
            assert lesson.status_code == 200 and lesson.json()["quality"] == "partial"
            assert client.get(PATH, params={**interval, "subject_ref": str(OTHER)}, headers=headers).status_code == 403
            verifier = app.state.grant_verifier
            admin, admin_token = make_app(role="admin", subject=OTHER, courses=(), global_read=True)
            app.state.grant_verifier = admin.state.grant_verifier
            detail = client.get(PATH + "/details", params=interval,
                                headers={"Authorization": f"Bearer {admin_token}"})
            assert detail.status_code == 200 and detail.json()["report"]["quality"] == "partial"
            assert detail.json()["report"]["totals"]["active_ms"] == 300_000
            app.state.grant_verifier = verifier
            cold = client.post(PATH + "/calendar", json=history, headers=headers).json()
            assert cold["quality"] == "partial"
            known = {**history, "known_generation": cold["history_generation"], "known_revisions": cold["revisions"]}
            warm = client.post(PATH + "/calendar", json=known, headers=headers).json()
            assert warm["quality"] == "partial" and day.isoformat() in warm["reused_dates"]
            owner.execute("""UPDATE analytics.student_activity_window_control SET phase='verified'
                             WHERE student_id=%s AND activity_date=%s AND slot_no=41""", (USER, day))
            changed = client.post(PATH + "/calendar", json=known, headers=headers).json()
            assert changed["quality"] == "unknown" and day.isoformat() not in changed["reused_dates"]
            owner.execute("""UPDATE analytics.student_activity_window_control
                             SET phase='incomplete_coverage',change_generation=change_generation+1
                             WHERE student_id=%s AND activity_date=%s AND slot_no=41""", (USER, day))
            assert client.get(PATH, params=interval, headers=headers).status_code == 503
            owner.execute("""UPDATE analytics.student_activity_window_control SET report_ready=false
                             WHERE student_id=%s AND activity_date=%s AND slot_no=41""", (USER, day))
            assert client.get(PATH, params=interval, headers=headers).status_code == 503
        finally:
            client.portal.call(database.close)
