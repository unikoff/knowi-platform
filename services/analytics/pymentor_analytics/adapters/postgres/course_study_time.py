"""Private course totals from validated winning time."""

from datetime import datetime, time, timedelta, timezone
import json

from sqlalchemy import text

from pymentor_analytics.adapters.postgres.activity_day_reports import _DAY_SNAPSHOT_VALIDATED
from pymentor_analytics.adapters.postgres.activity_projection_reports import (
    _SNAPSHOT_SOURCES, ProjectionUnavailable, require_valid_projection,
)
from pymentor_analytics.adapters.postgres.course_visitors import guarded_window_course_snapshot
from pymentor_analytics.contracts.course_visitors import (
    MAX_MEMBERSHIPS, MOSCOW, CourseStudyTimeAggregation, CourseStudyTimeReport,
    CourseVisitorCandidates, CourseWindowStudyTimeReport,
)
from pymentor_analytics.contracts.v2 import MAX_INTERVAL_MS
from pymentor_analytics.modules.analytics.reports.window_period import effective_window_period

MAX_WINDOW_PARTS = 300_000


# Find a superset of subjects with winning time before consulting the projection.
# Dirty projections cannot be filtered by their old course labels. The fact index
# supplies identities only. The winner is still computed across all their courses.
_COURSE_CANDIDATES = """
    SELECT DISTINCT f.subject_ref
    FROM analytics.activity_facts f
    LEFT JOIN analytics.subject_fences fence ON fence.subject_ref = f.subject_ref
    WHERE f.source_kind = 'browser_v2' AND f.course_id = :course AND f.lesson_id IS NOT NULL
      AND f.started_at >= :candidate_start AND f.started_at < :to_time
      AND fence.deleted IS DISTINCT FROM TRUE
    ORDER BY f.subject_ref LIMIT :subject_limit
"""
_COURSE_CANDIDATE_QUERY = text(_COURSE_CANDIDATES)


# The canonical reader supplies the checked full and edge projection rows.
# Keep subject identities until after summing each learner's winning time for
# the day. Presence (including a course opening with no time) is not counted.
_STUDY_TIME_GROUPS = "course_candidates AS MATERIALIZED (" + _COURSE_CANDIDATES + """),
projection_check AS MATERIALIZED (
    SELECT CASE
        WHEN p.error IS NOT NULL THEN p.error
        WHEN COALESCE((SELECT array_agg(subject_ref ORDER BY subject_ref) FROM course_candidates), ARRAY[]::uuid[])
          <> CAST(:scope_subjects AS uuid[]) THEN 'candidate_changed'
        WHEN a.invalid THEN 'projection_unavailable'
        WHEN i.full_items > :max_full_items OR i.edge_items > :max_edge_items
          OR i.full_bytes > :max_full_bytes OR i.edge_bytes > :max_edge_bytes THEN 'item_limit'
    END AS error
    FROM precheck p CROSS JOIN array_checks a CROSS JOIN item_counts i
),
parts AS (
    SELECT b.subject_ref, b.local_day, v.active_ms AS duration_ms
    FROM full_valid b CROSS JOIN LATERAL jsonb_to_recordset(b.contributions)
        AS v(course_id text, active_ms bigint)
    WHERE v.course_id = :course
    UNION ALL
    SELECT b.subject_ref, b.local_day, LEAST(v.end_ms, b.hi_ms) - GREATEST(v.start_ms, b.lo_ms)
    FROM edge_valid b CROSS JOIN LATERAL jsonb_to_recordset(b.winner_intervals)
        AS v(course_id text, start_ms bigint, end_ms bigint)
    WHERE v.course_id = :course AND v.start_ms < b.hi_ms AND v.end_ms > b.lo_ms
),
learner_days AS MATERIALIZED (
    SELECT subject_ref, local_day, sum(duration_ms) AS active_ms
    FROM parts CROSS JOIN projection_check ok
    WHERE ok.error IS NULL AND duration_ms > 0
    GROUP BY subject_ref, local_day
)
"""
_COHORT_TOTALS = """
, digests AS MATERIALIZED (
    SELECT subject_ref, encode(sha256(convert_to(:nonce || CAST(subject_ref AS text), 'UTF8')), 'hex') AS digest
    FROM (SELECT DISTINCT subject_ref FROM learner_days) AS learners
),
classified AS MATERIALIZED (
    SELECT subject_ref, CASE
        WHEN digest = ANY(CAST(:active_subscriptions AS text[])) THEN 'paid'
        WHEN digest = ANY(CAST(:inactive_subscriptions AS text[])) THEN 'free'
        WHEN digest = ANY(CAST(:excluded_subjects AS text[])) THEN 'excluded'
    END AS cohort
    FROM digests
    WHERE :aggregate
),
membership_check AS MATERIALIZED (
    SELECT COALESCE(error, CASE
        WHEN :aggregate AND (
            EXISTS(SELECT 1 FROM classified WHERE cohort IS NULL)
            OR (SELECT count(*) FROM classified) <> (
                cardinality(CAST(:active_subscriptions AS text[]))
                + cardinality(CAST(:inactive_subscriptions AS text[]))
                + cardinality(CAST(:excluded_subjects AS text[]))
            )
        ) THEN 'membership_changed'
        WHEN EXISTS(SELECT 1 FROM learner_days WHERE active_ms > 86400000) THEN 'projection_unavailable'
    END) AS error
    FROM projection_check
),
day_values AS (
    SELECT local_day,
        sum(active_ms) FILTER (WHERE cohort = 'paid') AS paid_ms,
        count(*) FILTER (WHERE cohort = 'paid') AS paid_learners,
        sum(active_ms) FILTER (WHERE cohort = 'free') AS free_ms,
        count(*) FILTER (WHERE cohort = 'free') AS free_learners
    FROM learner_days JOIN classified USING (subject_ref)
    WHERE cohort IN ('paid', 'free') AND (SELECT error FROM membership_check) IS NULL
    GROUP BY local_day
),
daily AS (
    SELECT COALESCE(jsonb_agg(jsonb_build_object(
        'date', to_char(local_day, 'YYYY-MM-DD'),
        'with_subscription', CASE WHEN paid_learners > 0
            THEN jsonb_build_object('active_ms', paid_ms, 'learners', paid_learners) END,
        'without_subscription', CASE WHEN free_learners > 0
            THEN jsonb_build_object('active_ms', free_ms, 'learners', free_learners) END
    ) ORDER BY local_day), '[]'::jsonb) AS value
    FROM day_values
)
SELECT m.error, daily.value AS daily, date_trunc('milliseconds', statement_timestamp()) AS confirmed_as_of,
    COALESCE((SELECT array_agg(digest ORDER BY digest) FROM digests
        WHERE NOT :aggregate AND m.error IS NULL), ARRAY[]::text[]) AS subject_digests
FROM membership_check m CROSS JOIN daily
"""
_BUCKET_STUDY_SNAPSHOT = text(_SNAPSHOT_SOURCES + _STUDY_TIME_GROUPS + _COHORT_TOTALS)
_DAY_STUDY_SNAPSHOT = text(_DAY_SNAPSHOT_VALIDATED + _STUDY_TIME_GROUPS + _COHORT_TOTALS)

_WINDOW_RANGE = """
    AND activity_date >= :first AND (activity_date, slot_no) <= (:last_date, :last_slot)
    AND (activity_date + (slot_no - 1) * interval '15 minutes') AT TIME ZONE 'Europe/Moscow'
        < date_trunc('milliseconds', statement_timestamp())
"""
_PUBLISHED = """c.report_ready AND c.phase <> 'pending_reconciliation'
    AND c.report_revision IS NOT DISTINCT FROM c.revision AND c.report_change_generation = c.change_generation"""
_WINDOW_PARTS = f"""
    SELECT w.student_id AS subject_ref, w.activity_date AS local_day, v.active_ms,
           ({_PUBLISHED}) AND c.revision = w.revision AS ready,
           c.phase = 'incomplete_coverage' AS historical_coverage_partial
    FROM analytics.student_activity_windows w
    JOIN analytics.student_activity_window_control c USING (student_id, activity_date, slot_no)
    LEFT JOIN analytics.subject_fences f ON f.subject_ref = w.student_id
    CROSS JOIN LATERAL jsonb_to_recordset(w.stats) AS v(course_id text, lesson_id text, tool_id text, active_ms bigint)
    WHERE w.stats @> CAST(:course_selector AS jsonb)
      AND v.course_id = :course AND v.lesson_id IS NOT NULL AND v.tool_id IN ('theory', 'practice')
      AND v.active_ms > 0 AND f.deleted IS DISTINCT FROM TRUE
""" + _WINDOW_RANGE
_WINDOW_STUDY_CANDIDATES = text("""
    SELECT DISTINCT subject_ref FROM (""" + _WINDOW_PARTS + """) AS parts
    ORDER BY subject_ref LIMIT :subject_limit
""")
# Presence can identify unresolved lesson activity in a quarter even when its
# control row has no window yet.
_UNPROVEN_WINDOW_PRESENCE = f"""
    SELECT 1 FROM analytics.student_activity_window_control c
    LEFT JOIN analytics.subject_fences f ON f.subject_ref = c.student_id
    WHERE (({_PUBLISHED}) IS NOT TRUE OR (c.revision IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM analytics.student_activity_windows w
        WHERE (w.student_id, w.activity_date, w.slot_no, w.revision)
            = (c.student_id, c.activity_date, c.slot_no, c.revision)
    )))
      AND f.deleted IS DISTINCT FROM TRUE
""" + _WINDOW_RANGE + """
      AND EXISTS (
        SELECT 1 FROM analytics.student_activity_presence p
        WHERE (p.subject_ref, p.activity_date, p.slot_no) = (c.student_id, c.activity_date, c.slot_no)
          AND p.course_id = :course AND p.lesson_id IS NOT NULL
          AND p.first_confirmed_at <= date_trunc('milliseconds', statement_timestamp())
      )
"""
_PARTIAL_WINDOW_PRESENCE = """
    SELECT 1 FROM analytics.student_activity_window_control c
    LEFT JOIN analytics.subject_fences f ON f.subject_ref = c.student_id
    WHERE c.phase = 'incomplete_coverage' AND f.deleted IS DISTINCT FROM TRUE
""" + _WINDOW_RANGE + """
      AND EXISTS (
        SELECT 1 FROM analytics.student_activity_presence p
        WHERE (p.subject_ref, p.activity_date, p.slot_no) = (c.student_id, c.activity_date, c.slot_no)
          AND p.course_id = :course AND p.lesson_id IS NOT NULL
          AND p.first_confirmed_at <= date_trunc('milliseconds', statement_timestamp())
      )
"""
_WINDOW_STUDY_SNAPSHOT = text("""
WITH window_parts AS MATERIALIZED (""" + _WINDOW_PARTS + """ LIMIT :row_limit),
projection_check AS MATERIALIZED (
    SELECT CASE
        WHEN EXISTS (SELECT 1 FROM analytics.subject_fences WHERE subject_ref = :actor AND deleted)
            THEN 'actor_or_target_deleted'
        WHEN NOT EXISTS (
            SELECT 1 FROM analytics.student_activity_readiness
            WHERE singleton AND source_ready AND generation = :expected_generation
        ) THEN 'projection_unavailable'
        WHEN (SELECT count(*) FROM window_parts) >= :row_limit THEN 'item_limit'
        WHEN EXISTS (SELECT 1 FROM window_parts WHERE NOT (subject_ref = ANY(CAST(:locked AS uuid[]))))
            THEN 'candidate_changed'
        WHEN EXISTS (SELECT 1 FROM window_parts WHERE ready IS NOT TRUE)
          OR EXISTS (""" + _UNPROVEN_WINDOW_PRESENCE + """) THEN 'projection_unavailable'
    END AS error
),
learner_days AS MATERIALIZED (
    SELECT subject_ref, local_day, sum(active_ms) AS active_ms
    FROM window_parts CROSS JOIN projection_check
    WHERE error IS NULL
    GROUP BY subject_ref, local_day
)
""" + _COHORT_TOTALS.replace(
    'FROM membership_check m CROSS JOIN daily',
    ", (EXISTS (SELECT 1 FROM window_parts WHERE historical_coverage_partial) OR EXISTS ("
    + _PARTIAL_WINDOW_PRESENCE + ")) AS historical_coverage_partial\nFROM membership_check m CROSS JOIN daily",
))


async def read_course_study_time(activity_reports, grant, request):
    cutoff = request.at.replace(microsecond=request.at.microsecond // 1000 * 1000)
    first = cutoff.astimezone(MOSCOW).date() - timedelta(days=29)
    start = datetime.combine(first, time.min, tzinfo=MOSCOW)
    aggregate = isinstance(request, CourseStudyTimeAggregation)
    snapshot = _DAY_STUDY_SNAPSHOT if activity_reports.day_projection_enabled else _BUCKET_STUDY_SNAPSHOT
    memberships = _study_time_memberships(request, aggregate)

    async def read():
        async with activity_reports._guarded_snapshot(
            start, cutoff, actor=grant.sub, selected_subject=None, subjects=None,
            expires_at=grant.exp, max_subjects=MAX_MEMBERSHIPS,
            candidate_query=_COURSE_CANDIDATE_QUERY,
            candidate_params={"course": grant.course_id, "candidate_start": start - timedelta(milliseconds=MAX_INTERVAL_MS)},
        ) as (session, args, _):
            row = (await session.execute(snapshot, {
                **args, **memberships, "nonce": request.nonce, "aggregate": aggregate,
            })).mappings().one()
            require_valid_projection(row["error"])
            await activity_reports.database.transaction_guard(session)
            try:
                if not aggregate:
                    return CourseVisitorCandidates(course_id=grant.course_id, subject_digests=row["subject_digests"])
                return _daily_report(grant.course_id, first, row["daily"])
            except (ValueError, TypeError, KeyError):
                raise ProjectionUnavailable() from None

    return await activity_reports._retry_pending(read)


async def read_window_course_study_time(database, grant, request):
    first = request.at.astimezone(MOSCOW).date() - timedelta(days=29)
    start = datetime.combine(first, time.min, tzinfo=MOSCOW).astimezone(timezone.utc)
    last_date, last_slot = effective_window_period(start, request.at, request.at).last_key
    aggregate = isinstance(request, CourseStudyTimeAggregation)
    params = {
        "first": first, "last_date": last_date, "last_slot": last_slot,
        "course": grant.course_id, "course_selector": json.dumps([{"course_id": grant.course_id}]),
    }
    async with guarded_window_course_snapshot(database, grant, _WINDOW_STUDY_CANDIDATES, params) as (session, args):
        row = (await session.execute(_WINDOW_STUDY_SNAPSHOT, {
            **args, **_study_time_memberships(request, aggregate),
            "nonce": request.nonce, "aggregate": aggregate, "row_limit": MAX_WINDOW_PARTS + 1,
        })).mappings().one()
        require_valid_projection(row["error"])
        try:
            if not aggregate:
                return CourseVisitorCandidates(course_id=grant.course_id, subject_digests=row["subject_digests"])
            period = effective_window_period(start, request.at, row["confirmed_as_of"])
            return _daily_report(grant.course_id, first, row["daily"], period={
                "from_time": start, "to_time": request.at, **period.as_dict(),
                "historical_coverage_partial": row["historical_coverage_partial"],
            })
        except (ValueError, TypeError, KeyError):
            raise ProjectionUnavailable() from None


def _study_time_memberships(request, aggregate):
    return {
        key: getattr(request, key) if aggregate else []
        for key in ("active_subscriptions", "inactive_subscriptions", "excluded_subjects")
    }


def _daily_report(course_id, first, rows, *, period=None):
    observed = {day["date"]: day for day in rows}
    if len(observed) != len(rows) or len(rows) > 30:
        raise ValueError("invalid observed day count")
    daily = []
    for offset in range(30):
        day = first + timedelta(days=offset)
        cohorts = observed.pop(day.isoformat(), {})
        daily.append({
            "date": day, "with_subscription": cohorts.get("with_subscription"),
            "without_subscription": cohorts.get("without_subscription"),
        })
    if observed:
        raise ValueError("unexpected study date")
    if period is not None:
        return CourseWindowStudyTimeReport(course_id=course_id, daily=daily, **period)
    return CourseStudyTimeReport(course_id=course_id, daily=daily)
