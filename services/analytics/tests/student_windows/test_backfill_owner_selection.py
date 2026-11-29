"""Regression checks for a cut-bound owner-selected live window."""
import asyncio
from datetime import date, datetime, timezone
from hashlib import sha256
import json
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from pymentor_analytics.adapters.postgres import student_windows_backfill_verify as verifier
from pymentor_analytics.adapters.postgres.student_windows_backfill import BackfillError, json_digest, live_digest, stat_values
from pymentor_analytics.contracts.windows_v1 import ConfirmedWindow, WindowKey, WindowSnapshot, WindowStat, WindowState, snapshot_digest


def selection_fixture():
    key = WindowKey(student_id=uuid4(), activity_date=date(2026, 1, 14), slot_no=8)
    run = uuid4()
    t0 = datetime(2026, 1, 13, 9, 15, tzinfo=timezone.utc)
    raw = (WindowStat(tool_id="theory", course_id="backend", lesson_id="lesson", active_ms=9400),)
    live = (WindowStat(tool_id="theory", course_id="backend", lesson_id="lesson", active_ms=9000),)
    snap = WindowSnapshot(activity_date=key.activity_date, slot_no=key.slot_no, writer_id=uuid4(),
                          writer_generation=1, server_epoch=1, seq=2, stats=live,
                          catalog_versions={"backend": "v1"}, client_final=True)
    confirmed = ConfirmedWindow(writer_id=snap.writer_id, writer_generation=1, server_epoch=1, seq=2,
                                payload_hash=snapshot_digest(snap), revision=1, stats=live,
                                client_final=True, rebase_at=None)
    state = WindowState(confirmed=confirmed, catalog_versions=(("backend", "v1"),), state="verified",
                        source_generation=1, change_generation=4, reconciled_generation=1)
    evidence = {name: "1" * 64 for name in verifier.OWNER_DIGEST_FIELDS}
    evidence.update(version=1, result="owner_selected_live", key_sha256=json_digest(key.model_dump(mode="json")),
                    run_id=str(run), t0=t0.isoformat(), snapshot="1:1:", snapshot_position=1, final_position=3,
                    raw_stats_sha256=json_digest(stat_values(raw)), live_stats_sha256=json_digest(stat_values(live)),
                    live_sha256=live_digest(confirmed), raw_total_ms=9400, live_total_ms=9000, delta_ms=-400,
                    revision=1, server_epoch=1, seq=2, source_generation=1, change_generation=4,
                    payload_hash=confirmed.payload_hash, recorded_at="2026-01-14T12:00:00+00:00")
    evidence["browser_commitment"] = verifier._browser_commitment(key, state, evidence["live_stats_sha256"])
    row = dict(result="owner_selected_live", reconciliation_evidence={"owner_selected_live": evidence},
               work_revision=1, revision=1, control_revision=1, managed=False, history_backfill_owned=True,
               recheck_at=None, deleted=False, post_t0_source_sha256=evidence["post_t0_source_sha256"])
    checkpoint = dict(snapshot="1:1:", snapshot_position=1, final_position=3, accepted_position=3, applied_position=3)
    counts = dict(v2_closed=True, captured_pending=0, uncaptured_cut=0, keys_pending=0)
    document = dict(version=1, run_id=str(run), t0=t0.isoformat(), final_position=3,
                    owner_authorization_evidence_sha256=evidence["owner_authorization_evidence_sha256"],
                    selections=[evidence])
    async def read(_session, _key):
        return state
    backfill = SimpleNamespace(t0=t0, store=SimpleNamespace(_read=read))
    return key, run, t0, raw, live, state, evidence, row, checkpoint, counts, document, backfill


def test_pinned_manifest_rejects_tampering_and_duplicates(tmp_path):
    key, run, t0, raw, live, state, evidence, row, checkpoint, counts, document, backfill = selection_fixture()
    target = tmp_path / "decision.json"
    target.write_text(json.dumps(document), encoding="utf-8")
    digest = sha256(target.read_bytes()).hexdigest()
    proof = verifier.load_owner_selection(target, digest, run, t0)
    assert proof["selections"][evidence["key_sha256"]] == evidence
    with pytest.raises(BackfillError):
        verifier.load_owner_selection(target, "0" * 64, run, t0)
    duplicate = {**document, "selections": [evidence, evidence]}
    target.write_text(json.dumps(duplicate), encoding="utf-8")
    with pytest.raises(BackfillError):
        verifier.load_owner_selection(target, sha256(target.read_bytes()).hexdigest(), run, t0)


@pytest.mark.parametrize(("root_t0", "item_t0", "accepted"), [
    ("2026-01-13T09:15:00Z", "2026-01-13T09:15:00+00:00", True),
    ("2026-01-13T09:15:00Z", "2026-01-13T12:15:00+03:00", True),
    ("2026-01-13T09:15:00Z", "2026-01-13T09:15:01+00:00", False),
    ("2026-01-13T09:15:00Z", "2026-01-13T09:15:00", False),
    ("2026-01-13T09:15:00", "2026-01-13T09:15:00+00:00", False),
])
def test_owner_selection_requires_same_aware_t0(tmp_path, root_t0, item_t0, accepted):
    *_, document, _ = selection_fixture()
    document["t0"] = root_t0
    document["selections"][0]["t0"] = item_t0
    target = tmp_path / "decision.json"
    target.write_text(json.dumps(document), encoding="utf-8")
    digest = sha256(target.read_bytes()).hexdigest()
    run = UUID(document["run_id"])
    t0 = datetime(2026, 1, 13, 9, 15, tzinfo=timezone.utc)
    if accepted:
        assert verifier.load_owner_selection(target, digest, run, t0)["document"] == document
    else:
        with pytest.raises(BackfillError):
            verifier.load_owner_selection(target, digest, run, t0)


def test_owner_selection_checks_raw_live_ack_and_closed_cut(monkeypatch, tmp_path):
    key, run, t0, raw, live, state, evidence, row, checkpoint, counts, document, backfill = selection_fixture()
    target = tmp_path / "decision.json"
    target.write_text(json.dumps(document), encoding="utf-8")
    proof = verifier.load_owner_selection(target, sha256(target.read_bytes()).hexdigest(), run, t0)
    async def facts(_session, _key):
        return ()
    monkeypatch.setattr(verifier, "source_window", facts)
    monkeypatch.setattr(verifier, "post_t0_source_digest", lambda facts, key, t0: evidence["post_t0_source_sha256"])
    async def admitted(row=row, checkpoint=checkpoint, counts=counts, raw=raw, live=live, proof=proof):
        return await verifier._owner_selected(None, backfill, checkpoint, counts, key, row, raw, live, proof)
    assert asyncio.run(admitted())
    for changed in (
        {**checkpoint, "final_position": 2}, {**checkpoint, "accepted_position": 4},
    ):
        assert not asyncio.run(admitted(checkpoint=changed))
    assert not asyncio.run(admitted(counts={**counts, "v2_closed": False}))
    assert not asyncio.run(admitted(row={**row, "work_revision": 2}))
    assert not asyncio.run(admitted(row={**row, "history_backfill_owned": False}))
    assert not asyncio.run(admitted(row={**row, "post_t0_source_sha256": "2" * 64}))
    assert not asyncio.run(admitted(raw=(raw[0].model_copy(update={"active_ms": 9399}),)))
    assert not asyncio.run(admitted(live=(live[0].model_copy(update={"lesson_id": "other"}),)))
    assert not asyncio.run(admitted(proof=None))
    nonfinal = state.confirmed.model_copy(update={"client_final": False})
    from dataclasses import replace
    async def read_nonfinal(_session, _key):
        return replace(state, confirmed=nonfinal)
    backfill.store._read = read_nonfinal
    assert not asyncio.run(admitted())
    modified = dict(evidence, browser_commitment="3" * 64)
    assert not asyncio.run(admitted(row={**row, "reconciliation_evidence": {"owner_selected_live": modified}}))
