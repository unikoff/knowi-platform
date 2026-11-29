"""Scoped reports over confirmed Moscow quarters and independent presence."""
from datetime import timedelta
from hashlib import sha256
import json
import time

from sqlalchemy import text

from pymentor_analytics.adapters.postgres.activity_history_revisions import whole_days
from pymentor_analytics.adapters.postgres.activity_projection_reports import (
    MAX_BREAKDOWN_ROWS, MAX_BUCKET_ROWS, MAX_SUBJECTS, ProjectionPending, ProjectionUnavailable, _validated_daily,
)
from pymentor_analytics.adapters.postgres.activity_reports import ReportLimitExceeded
from pymentor_analytics.contracts.auth_v1 import AuthorizationError
from pymentor_analytics.contracts.locking_v1 import subject_lock_key
from pymentor_analytics.contracts.privacy_v1 import PrivacyUnavailable
from pymentor_analytics.contracts.reports_v1 import (
    ActivityBreakdownRow, ActivityLifetimeQuery, ActivityQuery, ActivityReportPeriod, ActivityValues,
)
from pymentor_analytics.modules.analytics.reports.activity_scope import resolve_scope
from pymentor_analytics.modules.analytics.reports.window_period import MOSCOW, effective_window_period


_READINESS = text("""
SELECT generation, date_trunc('milliseconds', statement_timestamp()) AS now,
       statement_timestamp() AS presence_cutoff,
       pg_postmaster_start_time() AS started, current_database() AS db_name,
       (SELECT oid::bigint FROM pg_database WHERE datname=current_database()) AS db_oid
FROM analytics.student_activity_readiness WHERE singleton AND source_ready
""")

_WINDOW_RANGE = """
    :has_windows
    AND (c.activity_date,c.slot_no) >= (CAST(:first_day AS date),CAST(:first_slot AS smallint))
    AND (c.activity_date,c.slot_no) <= (CAST(:last_day AS date),CAST(:last_slot AS smallint))
"""

_VISIT_RANGE = """
    :has_windows
    AND (p.activity_date,p.slot_no) >= (CAST(:first_day AS date),CAST(:first_slot AS smallint))
    AND (p.activity_date,p.slot_no) <= (CAST(:last_day AS date),CAST(:last_slot AS smallint))
    AND p.first_confirmed_at <= :presence_cutoff
    AND p.course_id IS NOT NULL
    AND (:all_courses OR p.course_id=ANY(CAST(:courses AS text[])))
    AND (CAST(:lesson_id AS text) IS NULL OR p.lesson_id=:lesson_id)
"""

_CANDIDATES = f"""
SELECT ids.subject_ref
FROM (
    SELECT c.student_id AS subject_ref
    FROM analytics.student_activity_window_control c
    WHERE {_WINDOW_RANGE}
      AND (:all_subjects OR c.student_id=ANY(CAST(:subjects AS uuid[])))
    UNION
    SELECT c.student_id AS subject_ref
    FROM analytics.student_activity_windows c
    WHERE {_WINDOW_RANGE}
      AND (:all_subjects OR c.student_id=ANY(CAST(:subjects AS uuid[])))
    UNION
    SELECT p.subject_ref
    FROM analytics.student_activity_presence p
    WHERE {_VISIT_RANGE}
      AND (:all_subjects OR p.subject_ref=ANY(CAST(:subjects AS uuid[])))
) ids
WHERE NOT EXISTS (SELECT FROM analytics.subject_fences f WHERE f.subject_ref=ids.subject_ref AND f.deleted)
ORDER BY ids.subject_ref LIMIT :subject_limit
"""

_DISCOVER = text(_CANDIDATES)

_PROTECTED = text("""
SELECT EXISTS (SELECT FROM analytics.subject_fences
               WHERE subject_ref=ANY(CAST(:protected AS uuid[])) AND deleted)
""")

_DAY_VERSIONS = text(f"""
SELECT c.activity_date,
       array_agg(ARRAY[c.slot_no::text,coalesce(c.report_revision,0)::text,c.report_change_generation::text,c.phase]
                 ORDER BY c.slot_no) AS versions
FROM analytics.student_activity_window_control c
WHERE c.student_id=:actor AND {_WINDOW_RANGE}
GROUP BY c.activity_date
""")


def _rollup_statement(*, daily, breakdown):
    # SQL fragments are fixed. Scope, coordinates and content IDs are always bound parameters.
    grouping_sets = ["()"]
    if daily:
        grouping_sets.append("(activity_date)")
    if breakdown:
        grouping_sets.extend(("(course_id)", "(course_id,lesson_id)"))
    grouped_day = "GROUPING(activity_date)" if daily else "1"
    grouped_course = "GROUPING(course_id)" if breakdown else "1"
    grouped_lesson = "GROUPING(lesson_id)" if breakdown else "1"
    return text(f"""
WITH candidates AS MATERIALIZED ({_CANDIDATES}),
controls AS MATERIALIZED (
    SELECT c.student_id,c.activity_date,c.slot_no,c.revision,c.phase,
           (c.report_ready AND c.report_revision IS NOT DISTINCT FROM c.revision
            AND c.report_change_generation=c.change_generation) AS ready
    FROM analytics.student_activity_window_control c
    WHERE {_WINDOW_RANGE}
      AND c.student_id=ANY(CAST(:locked_subjects AS uuid[]))
    LIMIT :window_limit
),
payloads AS MATERIALIZED (
    SELECT c.student_id,c.activity_date,c.slot_no,c.revision,c.stats
    FROM analytics.student_activity_windows c
    WHERE {_WINDOW_RANGE}
      AND c.student_id=ANY(CAST(:locked_subjects AS uuid[]))
    LIMIT :window_limit
),
precheck AS MATERIALIZED (
    SELECT CASE
      WHEN NOT EXISTS(SELECT FROM analytics.student_activity_readiness WHERE singleton AND source_ready
                      AND generation=:expected_generation) THEN 'unavailable'
      WHEN (SELECT count(*) FROM candidates)>=:subject_limit THEN 'limit'
      WHEN ARRAY(SELECT subject_ref FROM candidates ORDER BY subject_ref)<>CAST(:locked_subjects AS uuid[]) THEN 'changed'
      WHEN (SELECT count(*) FROM controls)>=:window_limit THEN 'limit'
      WHEN (SELECT count(*) FROM payloads)>=:window_limit THEN 'limit'
      WHEN EXISTS (SELECT FROM payloads w LEFT JOIN controls c USING(student_id,activity_date,slot_no)
                   WHERE c.revision IS DISTINCT FROM w.revision) THEN 'unavailable'
      WHEN EXISTS (SELECT FROM controls WHERE ready IS NOT TRUE) THEN 'pending'
      WHEN EXISTS (SELECT FROM controls c LEFT JOIN payloads w USING(student_id,activity_date,slot_no)
                   WHERE c.phase='incomplete_coverage' AND (w.revision IS NULL OR c.revision IS NULL))
           THEN 'unavailable'
    END AS error,
    EXISTS (
      SELECT FROM controls c JOIN payloads w USING(student_id,activity_date,slot_no)
      WHERE c.phase='incomplete_coverage' AND (
        (:all_courses AND CAST(:lesson_id AS text) IS NULL)
        OR EXISTS (SELECT FROM jsonb_to_recordset(w.stats)
                   s(course_id text,lesson_id text,tool_id text,active_ms int)
                   WHERE s.tool_id IN ('theory','practice') AND s.course_id IS NOT NULL AND s.lesson_id IS NOT NULL
                     AND (:all_courses OR s.course_id=ANY(CAST(:courses AS text[])))
                     AND (CAST(:lesson_id AS text) IS NULL OR s.lesson_id=:lesson_id))
        OR EXISTS (SELECT FROM analytics.student_activity_presence p
                   WHERE p.subject_ref=c.student_id AND p.activity_date=c.activity_date AND p.slot_no=c.slot_no
                     AND {_VISIT_RANGE})
      )
    ) AS partial
),
observations AS (
    SELECT p.activity_date,p.subject_ref,p.course_id,p.lesson_id,true AS visited,
           0 AS theory_ms,0 AS practice_ms
    FROM analytics.student_activity_presence p JOIN candidates c USING(subject_ref)
    WHERE {_VISIT_RANGE} AND (SELECT error IS NULL FROM precheck)
    UNION ALL
    SELECT w.activity_date,w.student_id,s.course_id,s.lesson_id,false,
           CASE WHEN s.tool_id='theory' THEN s.active_ms ELSE 0 END,
           CASE WHEN s.tool_id='practice' THEN s.active_ms ELSE 0 END
    FROM payloads w
    CROSS JOIN LATERAL jsonb_to_recordset(w.stats) s(tool_id text,course_id text,lesson_id text,active_ms int)
    WHERE (SELECT error IS NULL FROM precheck)
      AND s.tool_id IN ('theory','practice') AND s.course_id IS NOT NULL AND s.lesson_id IS NOT NULL
      AND (:all_courses OR s.course_id=ANY(CAST(:courses AS text[])))
      AND (CAST(:lesson_id AS text) IS NULL OR s.lesson_id=:lesson_id)
),
rollups AS (
    SELECT {"activity_date" if daily else "NULL::date"} AS day,
           {"course_id" if breakdown else "NULL::text"} AS course,
           {"lesson_id" if breakdown else "NULL::text"} AS lesson,
           {grouped_day} AS g_day,{grouped_course} AS g_course,{grouped_lesson} AS g_lesson,
           count(DISTINCT subject_ref) FILTER (WHERE visited) AS unique_visitors,
           coalesce(sum(theory_ms),0) AS theory_ms,coalesce(sum(practice_ms),0) AS practice_ms
    FROM observations
    GROUP BY GROUPING SETS ({','.join(grouping_sets)})
)
SELECT r.*,p.error,p.partial
FROM rollups r CROSS JOIN precheck p
WHERE r.g_lesson=1 OR r.lesson IS NOT NULL
ORDER BY g_day DESC,day,g_course DESC,course COLLATE "C",g_lesson DESC,lesson COLLATE "C"
LIMIT :row_limit
""")


_ROLLUPS = {
    (True, False): _rollup_statement(daily=True, breakdown=False),
    (True, True): _rollup_statement(daily=True, breakdown=True),
    (False, True): _rollup_statement(daily=False, breakdown=True),
}


async def require_window_readiness(session):
    if (await session.execute(text("SELECT analytics.lock_student_activity_readiness()"))).scalar_one() is not True:
        raise ProjectionUnavailable()
    return await _window_metadata(session)


async def _window_metadata(session):
    metadata = (await session.execute(_READINESS)).mappings().one_or_none()
    if metadata is None:
        raise ProjectionUnavailable()
    return metadata


async def lock_window_report_subjects(database, session, subjects):
    guard = database.transaction_guard
    if guard is None:
        raise PrivacyUnavailable()
    await session.execute(text("""
        SELECT pg_advisory_xact_lock_shared(locks.lock_key)
        FROM unnest(CAST(:keys AS bigint[])) AS locks(lock_key) ORDER BY locks.lock_key
    """), {"keys": sorted({subject_lock_key(subject) for subject in subjects})})
    await guard(session)


def _parameters(period, scope, lesson_id, presence_cutoff):
    first = period.first_key
    last = period.last_key
    first_day, first_slot = first or (period.effective_from_time.astimezone(MOSCOW).date(), 1)
    last_day, last_slot = last or (first_day, first_slot)
    return {
        "has_windows": first is not None, "first_day": first_day, "first_slot": first_slot,
        "last_day": last_day, "last_slot": last_slot, "presence_cutoff": presence_cutoff,
        "all_courses": scope.courses is None, "courses": list(scope.courses or ()), "lesson_id": lesson_id,
        "all_subjects": scope.subjects is None, "subjects": list(scope.subjects or ()),
        "subject_limit": MAX_SUBJECTS + 1,
    }


def _hash(*parts):
    return sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def _revisions(query, scope, metadata, daily, versions):
    generation = _hash("window-calendar-generation-v1", str(scope.actor), query.course_id, metadata["generation"],
                       metadata["db_oid"], metadata["db_name"], metadata["started"].isoformat())
    first = query.from_time.astimezone(MOSCOW).date()
    end = query.to_time.astimezone(MOSCOW).date()
    today = metadata["now"].astimezone(MOSCOW).date()
    by_day = {row["date"]: row for row in daily}
    revisions = []
    for offset in range(29, 1, -1):
        day = today - timedelta(days=offset)
        values = by_day.get(day, {})
        token = None
        if first <= day < end:
            token = _hash("window-calendar-day-v1", generation, day.isoformat(), versions.get(day, []),
                          *(values.get(key, 0) for key in ("unique_visitors", "active_ms", "theory_ms", "practice_ms")))
        revisions.append({"date": day.isoformat(), "token": token})
    return generation, revisions


def _calendar_scope(grant, query):
    if (grant.role != "user" or grant.scope != "report:read" or grant.global_read or grant.subject_refs
            or query.subject_ref is not None or query.course_id is None or query.lesson_id is not None
            or not whole_days(query)):
        raise AuthorizationError()


class PostgresStudentWindowReport:
    supports_history_revisions = True
    supports_measured_calendar = True

    def __init__(self, database, fence):
        self.database = database
        self.fence = fence

    async def read_activity(self, grant, query, *, include_breakdown=False, include_history_revisions=False):
        if not isinstance(query, ActivityQuery):
            raise ValueError("validated activity query required")
        if include_history_revisions and include_breakdown:
            raise AuthorizationError()
        return await self._read(grant, query, daily=True, breakdown=include_breakdown,
                                revisions=include_history_revisions)

    async def read_lifetime_activity(self, grant, query):
        if not isinstance(query, ActivityLifetimeQuery):
            raise ValueError("validated lifetime activity query required")
        return await self._read(grant, query, daily=False, breakdown=True)

    async def read_calendar(self, grant, query, known_generation, known_revisions):
        snapshot = await self.read_activity(grant, query, include_history_revisions=True)
        generation = snapshot["history_generation"]
        known = {item.date.isoformat(): item.token for item in known_revisions} if known_generation == generation else {}
        revisions = [item for item in snapshot["history_revisions"] if item["token"] is not None]
        reused = {item["date"] for item in revisions if known.get(item["date"]) == item["token"]}
        return {
            "history_generation": generation, "revisions": revisions, "reused_dates": sorted(reused),
            "daily": [row for row in snapshot["daily"] if row["date"].isoformat() not in reused],
            "as_of": snapshot["confirmed_as_of"], "quality": snapshot["quality"],
            **{key: snapshot[key] for key in ActivityReportPeriod.model_fields},
        }

    async def _read(self, grant, query, *, daily, breakdown, revisions=False):
        scope = resolve_scope(grant, query)
        if revisions:
            _calendar_scope(grant, query)
        if self.database.transaction_guard is None:
            raise PrivacyUnavailable()
        async with self.database.transaction() as session:
            initial = await require_window_readiness(session)
            period = effective_window_period(query.from_time, query.to_time, initial["now"])
            args = _parameters(period, scope, query.lesson_id, initial["presence_cutoff"])
            candidates = (await session.execute(_DISCOVER, args)).scalars().all()
            if len(candidates) > MAX_SUBJECTS:
                raise ReportLimitExceeded()
            protected = {scope.actor}
            if scope.selected_subject is not None:
                protected.add(scope.selected_subject)
            await lock_window_report_subjects(self.database, session, protected.union(candidates))
            if (await session.execute(_PROTECTED, {"protected": sorted(protected)})).scalar_one():
                raise AuthorizationError()
            if time.time() >= grant.expires_at:
                raise AuthorizationError()

            metadata = await _window_metadata(session)
            if metadata["generation"] != initial["generation"]:
                raise ProjectionUnavailable()
            period = effective_window_period(query.from_time, query.to_time, metadata["now"])
            args = _parameters(period, scope, query.lesson_id, metadata["presence_cutoff"])
            rows = (await session.execute(_ROLLUPS[daily, breakdown], {
                **args, "locked_subjects": candidates, "expected_generation": metadata["generation"],
                "window_limit": MAX_BUCKET_ROWS + 1, "row_limit": MAX_BREAKDOWN_ROWS + 34,
            })).mappings().all()
            report = self._build(rows, scope, period, daily, breakdown)
            if revisions:
                day_rows = (await session.execute(_DAY_VERSIONS, {**args, "actor": scope.actor})).mappings().all()
                versions = {row["activity_date"]: row["versions"] for row in day_rows}
                report["history_generation"], report["history_revisions"] = _revisions(
                    query, scope, metadata, report["daily"], versions,
                )
            await self.database.transaction_guard(session)
        if time.time() >= grant.expires_at:
            raise AuthorizationError()
        return report

    @staticmethod
    def _build(rows, scope, period, include_daily, include_breakdown):
        error = rows[0]["error"]
        if error == "limit":
            raise ReportLimitExceeded()
        if error in {"pending", "changed"}:
            raise ProjectionPending()
        if error is not None:
            raise ProjectionUnavailable()
        totals = None
        daily, breakdown = [], []
        try:
            for row in rows:
                counts = {"unique_visitors": row["unique_visitors"], "theory_ms": row["theory_ms"],
                          "practice_ms": row["practice_ms"], "active_ms": row["theory_ms"] + row["practice_ms"]}
                if counts["active_ms"] and not counts["unique_visitors"]:
                    raise ValueError("duration lacks its presence fact")
                if row["g_course"] == 0:
                    breakdown.append(ActivityBreakdownRow(
                        **counts, level="course" if row["g_lesson"] else "lesson",
                        course_id=row["course"], lesson_id=row["lesson"],
                    ).model_dump())
                elif row["g_day"] == 0:
                    daily.append({"date": row["day"].isoformat(), **counts})
                else:
                    totals = ActivityValues.model_validate(counts).model_dump()
            if len(breakdown) > MAX_BREAKDOWN_ROWS:
                raise ReportLimitExceeded()
            values = {
                "course_id": scope.course_id, "quality": "partial" if rows[0]["partial"] else "unknown", "totals": totals,
                "as_of": period.confirmed_as_of if totals["unique_visitors"] else None, **period.as_dict(),
            }
            if include_daily:
                values.update(daily=_validated_daily(daily, totals), lag_seconds=None)
            if include_breakdown:
                values["breakdown"] = breakdown
            return values
        except (KeyError, TypeError, ValueError):
            raise ProjectionUnavailable() from None
