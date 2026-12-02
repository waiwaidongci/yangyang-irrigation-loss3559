"""Specification tests for held-out calibration and the signing reconciliation core.

These tests exercise the pure domain engine that implements the handoff rules:
calibrate scores on held-out labels, estimate leak count by probability sum,
issue batches with frozen probabilities, reconcile a late whole-batch
estimate over unsigned lines only, enforce global score monotonicity and tie
equality, halt on impossibility, resume after correction, and linearize
concurrent post/issue operations with readable history.
"""
from __future__ import annotations

import threading

import pytest

from src.domain.calibration import (
    HeldoutCalibration,
    calibrate_heldout,
    fit_isotonic,
)
from src.domain.valve_signing import (
    IdempotencyConflict,
    InvalidSigningRequest,
    LedgerHalted,
    LineAlreadySigned,
    UnknownLine,
    ValveLedger,
    ValveSigningError,
    reconcile_probabilities,
)


# ---------------------------------------------------------------------------
# Calibration
# ---------------------------------------------------------------------------

def test_isotonic_calibration_is_monotone_and_tie_consistent():
    scores = [1, 2, 3, 4, 5, 6, 7, 8]
    labels = [0, 0, 0, 1, 0, 1, 1, 1]  # one PAVA violator at score 5
    cal = fit_isotonic(scores, labels)
    values = cal.predict_many([0.5, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10])
    assert values == sorted(values)
    # Equal scores always map to the same probability.
    assert cal.predict(5.0) == cal.predict(5.0)
    # The violator (score 5 label 0 after score 4 label 1) is pooled away.
    assert cal.predict(4) == cal.predict(5) == pytest.approx(0.5)
    # Out-of-range queries clip to the endpoint blocks.
    assert cal.predict(-10) == cal.predict(1)
    assert cal.predict(100) == cal.predict(8)


def test_duplicate_scores_aggregate_to_positive_rate():
    cal = fit_isotonic([2.0, 2.0, 2.0], [0, 1, 1])
    assert cal.predict(2.0) == pytest.approx(2 / 3)


def test_calibrate_heldout_accepts_run_artifact_vocabulary():
    samples = [
        {"loss_probability": 0.1, "confirmed_loss": 0},
        {"loss_probability": 0.2, "confirmed_loss": 0},
        {"loss_probability": 0.8, "confirmed_loss": 1},
        {"loss_probability": 0.9, "confirmed_loss": 1},
    ]
    cal = calibrate_heldout(samples, score_field="loss_probability")
    assert cal.predict(0.9) >= cal.predict(0.1)
    data = cal.to_dict()
    assert HeldoutCalibration.from_dict(data).predict(0.8) == cal.predict(0.8)


def test_calibration_rejects_bad_input():
    with pytest.raises(ValueError):
        fit_isotonic([1.0], [])
    with pytest.raises(ValueError):
        fit_isotonic([1.0, 2.0], [0, 2])
    with pytest.raises(ValueError):
        fit_isotonic([float("nan")], [1])


# ---------------------------------------------------------------------------
# Pure reconciliation
# ---------------------------------------------------------------------------

def items_from_rows(rows):
    return [
        {"id": rid, "score": score, "probability": p, "signed": signed,
         "frozen_probability": frozen}
        for rid, score, p, signed, frozen in rows
    ]


def test_tie_group_forces_equal_probability_and_unique_sum():
    # Three lines with the same score: the sum target uniquely fixes q = T/3.
    items = items_from_rows([
        ("A", 1.0, 0.2, False, None),
        ("B", 1.0, 0.4, False, None),
        ("C", 1.0, 0.6, False, None),
    ])
    report = reconcile_probabilities(items, 0.9)
    assert report["ok"]
    probs = report["probabilities"]
    assert probs == {"A": pytest.approx(0.3, abs=1e-12),
                     "B": pytest.approx(0.3, abs=1e-12),
                     "C": pytest.approx(0.3, abs=1e-12)}
    assert report["residual"] == pytest.approx(0.0, abs=1e-9)


def test_single_unsigned_line_takes_residual_exactly():
    items = items_from_rows([
        ("s1", 9.0, 1.0, True, 0.8),   # signed high-score anchor
        ("u1", 1.0, 0.2, False, None),
    ])
    for target, expected in [(1.0, 0.2), (1.5, 0.7), (1.6, 0.8), (0.8, 0.0)]:
        report = reconcile_probabilities(items, target)
        assert report["ok"], (target, report["reason"])
        assert report["probabilities"]["s1"] == 0.8  # signed untouched
        assert report["probabilities"]["u1"] == pytest.approx(expected, abs=1e-10)
        assert report["residual"] == pytest.approx(0.0, abs=1e-9)


def test_signed_probabilities_are_never_adjusted():
    rows = [
        ("h1", 10.0, 0.95, True, 0.95),
        ("h2", 9.0, 0.9, True, 0.9),
        ("m1", 5.0, 0.5, False, None),
        ("l1", 1.0, 0.1, False, None),
    ]
    items = items_from_rows(rows)
    # Frozen mass is 1.8; target 2.2 leaves 0.4 for the two unsigned lines.
    report = reconcile_probabilities(items, 2.2)
    assert report["ok"]
    probs = report["probabilities"]
    assert probs["h1"] == 0.95 and probs["h2"] == 0.9
    assert "h1" not in report["adjustments"]
    # Whole-batch ordering holds across frozen anchors and adjusted lines.
    by_score = sorted(rows, key=lambda row: row[1])
    values = [probs[rid] for rid, _, _, _, _ in by_score]
    assert values == sorted(values)
    assert sum(probs.values()) == pytest.approx(2.2, abs=1e-9)


@pytest.mark.parametrize("target", [-1.0])
def test_negative_estimate_rejected(target):
    with pytest.raises(InvalidSigningRequest):
        reconcile_probabilities(items_from_rows([("A", 1.0, 0.5, False, None)]), target)


def test_infeasible_targets_report_bounds_without_probabilities():
    items = items_from_rows([
        ("h", 10.0, 1.0, True, 1.0),
        ("a", 5.0, 0.5, False, None),
        ("b", 1.0, 0.0, False, None),
    ])
    # Fixed mass 1.0; free prefix bounded above by the anchor 1.0: max free
    # mass = 2 (two lines at 1.0), min free mass = 0 -> range [1, 3].
    low_report = reconcile_probabilities(items, 0.5)
    assert not low_report["ok"] and low_report["reason"] == "target_below_minimum"
    assert low_report["lower"] == pytest.approx(1.0)
    high_report = reconcile_probabilities(items, 3.5)
    assert not high_report["ok"] and high_report["reason"] == "target_above_maximum"
    assert high_report["upper"] == pytest.approx(3.0)
    assert high_report["probabilities"] is None


def test_anchor_order_violation_is_hard_error():
    items = items_from_rows([
        ("low-score-signed", 1.0, 0.9, True, 0.9),
        ("high-score-signed", 9.0, 0.1, True, 0.1),
    ])
    with pytest.raises(ValveSigningError) as exc:
        reconcile_probabilities(items, 1.0)
    assert exc.value.code == "anchor_order_conflict"


def test_reconciliation_is_minimal_change_when_sum_already_matches():
    # A monotone current vector whose sum is the target needs no real movement.
    rows = [
        ("A", 1.0, 0.1, False, None),
        ("B", 2.0, 0.2, False, None),
        ("C", 3.0, 0.4, False, None),
        ("D", 4.0, 0.6, False, None),
    ]
    items = items_from_rows(rows)
    target = sum(current for _, _, current, _, _ in rows)
    report = reconcile_probabilities(items, target)
    assert report["ok"]
    for rid, _, current, _, _ in rows:
        assert report["probabilities"][rid] == pytest.approx(current, abs=1e-9)


def test_random_targets_always_satisfy_invariants():
    import random
    rng = random.Random(20261202)
    for trial in range(60):
        n = rng.randint(1, 40)
        score_choices = [round(rng.uniform(0, 10), 2) for _ in range(rng.randint(1, 8))]
        rows = []
        for i in range(n):
            score = rng.choice(score_choices)
            rows.append((f"L{i:03d}", score, rng.uniform(0.05, 0.95), False, None))
        items = items_from_rows(rows)
        # Feasible range for an entirely unsigned batch is [0, n].
        target = rng.uniform(0.0, n)
        report = reconcile_probabilities(items, target)
        assert report["ok"], (trial, target, report.get("reason"))
        probs = report["probabilities"]
        assert sum(probs.values()) == pytest.approx(target, abs=1e-7)
        # Tie equality + global monotonicity (tolerant of float rounding).
        groups: dict[float, list[float]] = {}
        for rid, score, *_ in rows:
            groups.setdefault(score, []).append(probs[rid])
        for score, values in groups.items():
            assert max(values) - min(values) < 1e-9
        ordered = [groups[s][0] for s in sorted(groups)]
        for lower, higher in zip(ordered, ordered[1:]):
            assert lower <= higher + 1e-12
        assert all(0.0 <= p <= 1.0 for p in probs.values())


def test_reconcile_is_deterministic():
    items = items_from_rows([
        ("A", 3.0, 0.8, False, None), ("B", 3.0, 0.2, False, None),
        ("C", 1.0, 0.4, False, None), ("D", 2.0, 0.1, True, 0.3),
    ])
    first = reconcile_probabilities(items, 1.2)
    second = reconcile_probabilities(items, 1.2)
    assert first["probabilities"] == second["probabilities"]


# ---------------------------------------------------------------------------
# Ledger lifecycle narrative from the task statement
# ---------------------------------------------------------------------------

def _heldout_samples():
    # Deterministic held-out set with a monotone signal and one pooled violator.
    return [
        {"score": 1.0, "confirmed_loss": 0},
        {"score": 2.0, "confirmed_loss": 0},
        {"score": 3.0, "confirmed_loss": 0},
        {"score": 4.0, "confirmed_loss": 1},
        {"score": 4.5, "confirmed_loss": 0},
        {"score": 5.0, "confirmed_loss": 1},
        {"score": 6.0, "confirmed_loss": 1},
        {"score": 7.0, "confirmed_loss": 1},
        {"score": 8.0, "confirmed_loss": 1},
        {"score": 9.0, "confirmed_loss": 1},
        {"score": 10.0, "confirmed_loss": 1},
    ]


def _batch_lines():
    return [
        {"id": "L01", "score": 9.0},
        {"id": "L02", "score": 9.0},   # tied with L01
        {"id": "L03", "score": 7.0},
        {"id": "L04", "score": 5.0},
        {"id": "L05", "score": 5.0},   # tied with L04
        {"id": "L06", "score": 3.0},
        {"id": "L07", "score": 1.0},
    ]


@pytest.fixture
def ledger():
    counter = iter(range(1000, 10_000)).__next__
    return ValveLedger(
        name="greenway-valves-w32",
        lines=_batch_lines(),
        heldout=_heldout_samples(),
        id_factory=counter,
        clock=lambda: "2026-12-02T08:30:00+00:00",
    )


def test_creation_calibrates_and_sums_probabilities_as_estimate(ledger):
    ledger = ValveLedger(lines=_batch_lines(), heldout=_heldout_samples())
    view = {line["id"]: line["probability"] for line in ledger.lines_view()}
    # High-score block calibrates to 1, low block to 0.
    assert view["L01"] == pytest.approx(1.0)
    assert view["L07"] == pytest.approx(0.0)
    assert ledger.totals()["sum_probability"] == pytest.approx(5.0)
    assert ledger.verify_invariants() == []


def test_issue_freezes_probabilities_and_old_batch_reads_back(ledger):
    response = ledger.issue(count=3, actor="analyst", note="first batch")
    batch = response["batch"]
    assert [item["line_id"] for item in batch["items"]] == ["L01", "L02", "L03"]
    frozen = {item["line_id"]: item["frozen_probability"] for item in batch["items"]}

    # A later reconciliation must not move signed lines.
    ledger.post_estimate(4.0, source="spot_check", record_ref="SP-1")
    read_back = ledger.read_sign_batch(batch["id"])
    assert {item["line_id"]: item["frozen_probability"] for item in read_back["items"]} == frozen
    for line in ledger.lines_view():
        if line["id"] in frozen:
            assert line["probability"] == frozen[line["id"]]
            assert line["frozen_probability"] == frozen[line["id"]]
    assert ledger.verify_invariants() == []


def test_estimate_post_adjusts_only_unsigned_to_match_total(ledger):
    ledger.issue(count=3)  # L01/L02/L03 frozen at 1.0
    result = ledger.post_estimate(4.0, source="spot_check", record_ref="SP-1")
    recon = result["reconciliation"]
    assert recon["ok"] and recon["residual"] == pytest.approx(0.0, abs=1e-9)
    probs = recon["probabilities"]
    # Signed mass is 3; the tied score-5 pair shares the remaining 1.0 mass
    # and the low lines stay at their calibrated 0.
    assert probs["L01"] == probs["L02"] == probs["L03"] == 1.0
    assert probs["L04"] == probs["L05"] == pytest.approx(0.5, abs=1e-9)
    assert probs["L06"] == probs["L07"] == 0.0
    assert sum(probs.values()) == pytest.approx(4.0, abs=1e-9)
    assert ledger.totals()["gap_to_estimate"] == pytest.approx(0.0, abs=1e-6)
    assert ledger.verify_invariants() == []


def test_unbalanceable_estimate_halts_issuance_and_keeps_state(ledger):
    ledger.issue(count=3)
    ledger.post_estimate(4.0)
    ledger.issue(count=2)  # L04/L05 frozen at 0.5 each
    before = {line["id"]: line["probability"] for line in ledger.lines_view()}

    bad = ledger.post_estimate(99.0, source="spot_check", record_ref="SP-BAD")
    assert bad["status"] == "halted"
    assert bad["reconciliation"]["ok"] is False
    assert ledger.halted is True
    # Probabilities are untouched by a failed reconciliation.
    after = {line["id"]: line["probability"] for line in ledger.lines_view()}
    assert after == before
    with pytest.raises(LedgerHalted) as exc:
        ledger.issue(count=1)
    assert exc.value.code == "signing_halted"
    # Explicit selection is rejected too.
    with pytest.raises(LedgerHalted):
        ledger.issue(line_ids=["L06"])
    assert ledger.verify_invariants() == []


def test_corrected_estimate_recomputes_and_reopens_signing(ledger):
    ledger.issue(count=3)
    ledger.post_estimate(4.0)
    ledger.issue(count=2)  # anchors now cap the batch sum at 5.0
    bad = ledger.post_estimate(99.0, record_ref="SP-BAD")
    bad_post_id = bad["estimate_post"]["id"]

    corrected = ledger.post_estimate(
        4.5, correction_of=bad_post_id, source="correction", record_ref="SP-BAD-2",
    )
    assert corrected["status"] == "active"
    assert corrected["kind"] == "estimate.corrected"
    assert corrected["reconciliation"]["ok"]
    assert corrected["reconciliation"]["residual"] == pytest.approx(0.0, abs=1e-9)
    assert ledger.halted is False
    # The corrected record links back to the original.
    history = {post["id"]: post for post in ledger.estimate_history()}
    assert history[bad_post_id]["corrected_by"] == corrected["estimate_post"]["id"]
    # Signing works again for the remaining lines.
    batch = ledger.issue(line_ids=["L06", "L07"])
    assert {item["line_id"] for item in batch["batch"]["items"]} == {"L06", "L07"}
    assert all(line["signed"] for line in ledger.lines_view())
    assert ledger.verify_invariants() == []


def test_correction_must_reference_existing_post(ledger):
    with pytest.raises(InvalidSigningRequest):
        ledger.post_estimate(1.0, correction_of="does-not-exist")


def test_issue_selection_rules(ledger):
    # count picks highest scores first with stable tie by id.
    batch = ledger.issue(count=2)
    assert [i["line_id"] for i in batch["batch"]["items"]] == ["L01", "L02"]

    with pytest.raises(UnknownLine):
        ledger.issue(line_ids=["NOPE"])
    with pytest.raises(LineAlreadySigned):
        ledger.issue(line_ids=["L01"])
    with pytest.raises(InvalidSigningRequest):
        ledger.issue(line_ids=["L03", "L03"])
    with pytest.raises(InvalidSigningRequest):
        ledger.issue(count=0)
    with pytest.raises(InvalidSigningRequest):
        ledger.issue(count=100)  # only 7 lines
    # Explicit valid selection works.
    ledger.issue(line_ids=["L07", "L06"])
    with pytest.raises(LineAlreadySigned):
        ledger.issue(line_ids=["L07"])
    assert ledger.verify_invariants() == []


def test_all_remaining_can_be_issued_as_one_batch(ledger):
    response = ledger.issue()
    assert len(response["batch"]["items"]) == 7
    with pytest.raises(InvalidSigningRequest):
        ledger.issue()


def test_request_key_idempotency_for_post_and_issue(ledger):
    first = ledger.post_estimate(3.0, request_key="est-1")
    replay = ledger.post_estimate(3.0, request_key="est-1")
    assert replay["replayed"] is True
    assert replay["estimate_post"]["id"] == first["estimate_post"]["id"]
    with pytest.raises(IdempotencyConflict):
        ledger.post_estimate(3.1, request_key="est-1")

    b1 = ledger.issue(count=2, request_key="issue-1")
    b2 = ledger.issue(count=2, request_key="issue-1")
    assert b2["replayed"] is True
    assert b2["batch"]["id"] == b1["batch"]["id"]
    # Only one batch of two lines exists.
    assert len(ledger.list_sign_batches()) == 1
    with pytest.raises(IdempotencyConflict):
        ledger.issue(count=3, request_key="issue-1")


def test_export_import_roundtrip_preserves_full_state(ledger):
    ledger.issue(count=3, actor="a")
    ledger.post_estimate(4.0, record_ref="SP-1")
    ledger.issue(count=2, actor="a")
    state = ledger.export_state()
    restored = ValveLedger.import_state(state)
    assert restored.id == ledger.id
    assert restored.verify_invariants() == []
    assert restored.probability_map() == ledger.probability_map()
    assert [b["id"] for b in restored.list_sign_batches()] == \
           [b["id"] for b in ledger.list_sign_batches()]
    assert restored.events() == ledger.events()
    # The restored ledger keeps working.
    result = restored.post_estimate(4.2)
    assert result["reconciliation"]["ok"]


def test_concurrent_post_and_issue_are_linearized(ledger):
    errors: list[tuple[str, str]] = []
    barrier = threading.Barrier(16)

    def post(target: float, tag: str) -> None:
        barrier.wait()
        try:
            ledger.post_estimate(target, request_key=f"concurrent-post-{tag}")
        except ValveSigningError as exc:  # halt/conflict are valid outcomes
            errors.append(("post", exc.code))

    def issue(count: int, tag: str) -> None:
        barrier.wait()
        try:
            ledger.issue(count=count, request_key=f"concurrent-issue-{tag}-{threading.get_ident()}")
        except ValveSigningError as exc:
            errors.append(("issue", exc.code))

    threads = [threading.Thread(target=post, args=(t, str(t)))
               for t in (2.0, 3.0, 4.0, 5.0, 6.0)]
    threads += [threading.Thread(target=issue, args=(1, str(j))) for j in range(11)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()

    # No corruption: invariants hold and effective sequence numbers are dense.
    assert ledger.verify_invariants() == []
    events = ledger.events()
    assert [event["seq"] for event in events] == list(range(1, len(events) + 1))
    seqs = [event["seq"] for event in events]
    assert len(set(seqs)) == len(seqs)
    # Every historical batch is still readable with intact frozen snapshots.
    for batch in ledger.list_sign_batches():
        read = ledger.read_sign_batch(batch["id"])
        assert read["items"] == batch["items"]
    # Any rejected concurrent operation must be the halt rule, never a crash.
    assert all(code in {"signing_halted", "request_key_conflict",
                        "line_already_signed", "invalid_signing_request"}
               for _, code in errors)


def test_many_sequential_batches_and_estimates_keep_rules():
    ledger = ValveLedger(lines=[
        {"id": f"B{i:03d}", "score": float(i % 25),
         "probability": (i % 25) / 25.0}
        for i in range(300)
    ])
    for batch_index in range(10):
        # Recover from any halt caused by the previous target before issuing.
        if ledger.halted:
            probe = reconcile_probabilities(ledger._solver_items(), 0.0)
            recovery = (probe["lower"] + probe["upper"]) / 2.0
            ledger.post_estimate(
                recovery, correction_of=ledger.estimate_history()[-1]["id"],
                source="correction",
            )
            assert ledger.verify_invariants() == []
        ledger.issue(count=10, note=f"batch {batch_index}")
        # Choose the requested target but clamp it inside the feasible envelope
        # so the loop also exercises repeated balancing rather than halting.
        requested = 120.0 + batch_index * 4
        probe = reconcile_probabilities(ledger._solver_items(), requested)
        target = min(max(requested, probe["lower"] + 0.01), probe["upper"] - 0.01)
        result = ledger.post_estimate(target)
        assert result["reconciliation"]["ok"]
        assert ledger.verify_invariants() == []
    # Read back every batch and confirm frozen values equal current signed p.
    for batch in ledger.list_sign_batches():
        for item in batch["items"]:
            line = next(l for l in ledger.lines_view() if l["id"] == item["line_id"])
            assert line["probability"] == item["frozen_probability"]
