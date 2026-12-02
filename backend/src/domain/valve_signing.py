"""Valve-zone branch signing with held-out calibration and estimate reconciliation.

Business rules (the handoff specification)
------------------------------------------
1. Held-out labelled samples calibrate screening scores into probabilities;
   the sum of the calibrated probabilities is the first estimate of how many
   branch lines in the pending batch are leaking.
2. A valve zone is signed (issued to the maintenance crew) in batches.  Every
   line in a sign batch is frozen at its current probability; later
   reconciliation never touches signed lines.  Old sign batches stay readable.
3. Late spot-check records carry a whole-batch estimate ``T``.  After the record
   is posted, only *unsigned* lines are re-adjusted so that the probability
   sum over the whole batch equals ``T``.
4. The probability vector over the whole batch must be isotone in the screening
   score: a higher score never gets a lower probability, and equal scores get
   exactly equal probabilities (tie groups are pooled).
5. If no feasible vector satisfies the frozen anchors, the bounds and the target
   at the same time ("调不平"), signing is stopped (``halted``).  Posting a
   corrected estimate recomputes and, once balance is reachable, reopens
   signing.
6. Posting estimates and issuing batches are linearized by an effective
   sequence number under a single lock; every mutation is an atomic
   state transition and the full ordered event log plus historical sign
   batches can be read back.

The numerical core is a weighted isotonic projection with one equality
constraint (the batch sum).  Tie groups are the variables; signed tie groups
become hard anchors.  Between anchors the problem splits into bounded
isotonic segments solved by PAVA, and the equality multiplier is found by
bisection plus a Newton refinement.  The solution is the feasible vector
closest (weighted squared distance) to the pre-post probabilities, so the
adjustment is deterministic and minimal while all mandated invariants hold.

The module depends only on the standard library and is intentionally free of
web/database imports so the rules can be tested directly.
"""
from __future__ import annotations

import math
import threading
import uuid
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Sequence

try:  # package context (``src.domain`` / ``domain``)
    from .calibration import (
        HeldoutCalibration,
        calibrate_heldout,
        calibrate_scores,
        fit_isotonic,
    )
except ImportError:  # direct path usage with this directory on sys.path
    try:
        from src.domain.calibration import (
            HeldoutCalibration,
            calibrate_heldout,
            calibrate_scores,
            fit_isotonic,
        )
    except ImportError:  # pragma: no cover
        from calibration import (
            HeldoutCalibration,
            calibrate_heldout,
            calibrate_scores,
            fit_isotonic,
        )


FEAS_EPS = 1e-9
SUM_EPS = 1e-9
MAX_LINES = 5000


class ValveSigningError(Exception):
    """Base class for every ledger rule violation."""

    code = "valve_signing_error"
    status = 400

    def __init__(self, message: str, *, code: str | None = None, status: int | None = None,
                 details: Mapping[str, Any] | None = None):
        super().__init__(message)
        if code is not None:
            self.code = code
        if status is not None:
            self.status = status
        self.details = dict(details or {})


class LedgerNotFound(ValveSigningError):
    code = "ledger_missing"
    status = 404


class SignBatchNotFound(ValveSigningError):
    code = "sign_batch_missing"
    status = 404


class LedgerHalted(ValveSigningError):
    """Raised when an issuance is attempted while reconciliation cannot balance."""

    code = "signing_halted"
    status = 409


class InvalidSigningRequest(ValveSigningError):
    code = "invalid_signing_request"
    status = 422


class UnknownLine(ValveSigningError):
    code = "line_missing"
    status = 404


class LineAlreadySigned(ValveSigningError):
    code = "line_already_signed"
    status = 409


class IdempotencyConflict(ValveSigningError):
    code = "request_key_conflict"
    status = 409


class AnchorConflict(ValveSigningError):
    code = "anchor_conflict"
    status = 409


class Report(dict):
    """A dict that also exposes its keys as attributes for ergonomic callers."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:  # pragma: no cover - defensive
            raise AttributeError(name) from exc

    def __setattr__(self, name: str, value: Any) -> None:
        self[name] = value


# ---------------------------------------------------------------------------
# Pure reconciliation mathematics
# ---------------------------------------------------------------------------

def _finite(value: Any, what: str) -> float:
    result = float(value)
    if not math.isfinite(result):
        raise InvalidSigningRequest(f"{what} must be finite.")
    return result


def _group_items(items: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Group lines by exact score; validate anchors and build group records."""
    by_score: dict[float, list[Mapping[str, Any]]] = {}
    for item in items:
        score = _finite(item["score"], "score")
        by_score.setdefault(score, []).append(item)

    groups: list[dict[str, Any]] = []
    for score in sorted(by_score):
        members = by_score[score]
        signed_members = [m for m in members if m.get("signed")]
        frozen_values: set[float] = set()
        for member in signed_members:
            frozen = member.get("frozen_probability")
            if frozen is None:
                frozen = member.get("probability")
            frozen_values.add(_finite(frozen, "frozen probability"))
        if len(frozen_values) > 1:
            raise AnchorConflict(
                f"Score {score!r} ties signed lines with different frozen probabilities.",
                details={"score": score, "frozen_probabilities": sorted(frozen_values)},
            )
        fixed = next(iter(frozen_values)) if frozen_values else None
        if fixed is not None and not (0.0 - FEAS_EPS <= fixed <= 1.0 + FEAS_EPS):
            raise AnchorConflict("A frozen signed probability is outside [0, 1].")
        current_values = [_finite(m["probability"], "probability") for m in members]
        for value in current_values:
            if not (-FEAS_EPS <= value <= 1.0 + FEAS_EPS):
                raise InvalidSigningRequest("Probabilities must lie in [0, 1].")
        if fixed is None:
            # Tie groups are supposed to share one probability; a weighted mean
            # is the deterministic representative when inputs are loose.
            current = sum(current_values) / len(current_values)
        else:
            current = fixed
        groups.append({
            "score": score,
            "ids": [str(m["id"]) for m in members],
            "size": len(members),
            "current": min(1.0, max(0.0, current)),
            "fixed": fixed,
            "signed_ids": [str(m["id"]) for m in signed_members],
        })

    # Frozen anchors across score order must already be ordered.  Signed values
    # are immutable, so a violation can never be repaired by reconciliation.
    anchored = [(g["score"], g["fixed"]) for g in groups if g["fixed"] is not None]
    for (score_a, value_a), (score_b, value_b) in zip(anchored, anchored[1:]):
        if value_a > value_b + FEAS_EPS:
            raise AnchorConflict(
                "Frozen signed probabilities violate score ordering; no adjustment "
                "of unsigned lines can restore the batch monotonicity.",
                code="anchor_order_conflict",
                details={"lower_score": score_a, "lower_probability": value_a,
                         "higher_score": score_b, "higher_probability": value_b},
            )
    return groups


def _build_segments(groups: Sequence[Mapping[str, Any]]) -> tuple[list[dict[str, Any]], float]:
    """Split free groups into bounded isotonic segments around hard anchors.

    Returns segments ``[{"lo", "hi", "indices"}]`` and the fixed mass
    ``sum(size * fixed)`` contributed by signed tie groups.
    """
    anchor_indices = [i for i, g in enumerate(groups) if g["fixed"] is not None]
    segments: list[dict[str, Any]] = []
    fixed_mass = 0.0

    if not anchor_indices:
        segments.append({"lo": 0.0, "hi": 1.0, "indices": list(range(len(groups)))})
        return segments, fixed_mass

    first = anchor_indices[0]
    if first > 0:
        segments.append({"lo": 0.0, "hi": groups[first]["fixed"],
                          "indices": list(range(0, first))})
    for left, right in zip(anchor_indices, anchor_indices[1:]):
        if right - left > 1:
            segments.append({"lo": groups[left]["fixed"], "hi": groups[right]["fixed"],
                             "indices": list(range(left + 1, right))})
    last = anchor_indices[-1]
    if last < len(groups) - 1:
        segments.append({"lo": groups[last]["fixed"], "hi": 1.0,
                         "indices": list(range(last + 1, len(groups)))})
    for index in anchor_indices:
        fixed_mass += groups[index]["size"] * groups[index]["fixed"]
    return segments, fixed_mass


def _pava_blocks(values: Sequence[float], weights: Sequence[int | float]) -> list[dict[str, Any]]:
    """Weighted PAVA producing non-decreasing constant blocks.

    Each block records the member positions, total weight and weighted mean.
    """
    raw: list[list[Any]] = []  # [positions, weight, weighted_sum]
    for position, (value, weight) in enumerate(zip(values, weights)):
        raw.append([[position], float(weight), float(weight) * float(value)])
        while len(raw) >= 2:
            previous = raw[-2]
            current = raw[-1]
            previous_mean = previous[2] / previous[1] if previous[1] else 0.0
            current_mean = current[2] / current[1] if current[1] else 0.0
            if previous_mean <= current_mean:
                break
            previous[0].extend(current[0])
            previous[1] += current[1]
            previous[2] += current[2]
            raw.pop()
    blocks = []
    for positions, weight, weighted_sum in raw:
        mean = weighted_sum / weight if weight else 0.0
        blocks.append({"positions": positions, "weight": weight, "mean": mean})
    return blocks


def _clip(value: float, low: float, high: float) -> float:
    return low if value < low else high if value > high else value


def reconcile_probabilities(
    items: Sequence[Mapping[str, Any]],
    target: float,
    *,
    eps: float = FEAS_EPS,
) -> Report:
    """Adjust unsigned lines so the whole-batch probability sum equals ``target``.

    ``items`` are mappings with keys:

    * ``id`` -- unique branch-line id;
    * ``score`` -- screening score (ordering key);
    * ``probability`` -- current probability;
    * ``signed`` -- whether the line has already been issued;
    * ``frozen_probability`` -- the probability frozen at issue (for signed).

    Returns a :class:`Report` with ``ok``, feasibility ``lower``/``upper``
    sums, the solved ``probabilities`` map (all lines), per-line
    ``adjustments`` for unsigned lines and the tie-group decomposition.
    When the target cannot be balanced, ``ok`` is False and no probability
    map is returned; the ledger then stops issuing.
    """
    target = _finite(target, "estimate")
    if target < 0:
        raise InvalidSigningRequest("The whole-batch estimate cannot be negative.")
    if not items:
        raise InvalidSigningRequest("A batch needs at least one branch line.")
    if len(items) > MAX_LINES:
        raise InvalidSigningRequest(f"A batch holds at most {MAX_LINES} lines.")

    groups = _group_items(items)
    segments, fixed_mass = _build_segments(groups)

    # Precompute PAVA blocks per segment from the current free group values.
    solved_segments: list[dict[str, Any]] = []
    lower_mass = fixed_mass
    upper_mass = fixed_mass
    for segment in segments:
        indices = segment["indices"]
        values = [groups[i]["current"] for i in indices]
        weights = [groups[i]["size"] for i in indices]
        blocks = _pava_blocks(values, weights)
        block_records = []
        for block in blocks:
            block["group_indices"] = [indices[pos] for pos in block["positions"]]
            block_records.append(block)
            lower_mass += block["weight"] * segment["lo"]
            upper_mass += block["weight"] * segment["hi"]
        solved_segments.append({"lo": segment["lo"], "hi": segment["hi"], "blocks": block_records})

    feasible = target >= lower_mass - eps and target <= upper_mass + eps
    if not feasible:
        reason = ("target_below_minimum" if target < lower_mass
                  else "target_above_maximum")
        return Report(
            ok=False,
            target=target,
            lower=round(lower_mass, 12),
            upper=round(upper_mass, 12),
            reason=reason,
            probabilities=None,
            adjustments=None,
            groups=[_group_public(group, None) for group in groups],
            residual=None,
            shift=None,
        )

    def mass_at(delta: float) -> tuple[float, float]:
        mass = fixed_mass
        slope = 0.0
        for segment in solved_segments:
            low, high = segment["lo"], segment["hi"]
            for block in segment["blocks"]:
                raw = block["mean"] + delta
                value = _clip(raw, low, high)
                mass += block["weight"] * value
                if low < raw < high:
                    slope += block["weight"]
        return mass, slope

    # Bisection on the monotone mass curve over the saturating delta range.
    delta_low, delta_high = -2.0, 2.0
    mass_low, _ = mass_at(delta_low)
    mass_high, _ = mass_at(delta_high)
    if target <= mass_low + eps:
        delta = delta_low
    elif target >= mass_high - eps:
        delta = delta_high
    else:
        for _ in range(90):
            mid = (delta_low + delta_high) / 2.0
            mass_mid, _ = mass_at(mid)
            if mass_mid < target:
                delta_low = mid
            else:
                delta_high = mid
        delta = (delta_low + delta_high) / 2.0
        # Newton refinement against the active (unclipped) blocks.
        for _ in range(40):
            mass, slope = mass_at(delta)
            residual = target - mass
            if abs(residual) <= SUM_EPS * max(1.0, abs(target)):
                break
            if slope <= 0.0:
                break
            delta += residual / slope
            if delta < -3.0 or delta > 3.0:
                delta = min(3.0, max(-3.0, delta))
                break

    # Materialize the final group values and line probabilities.
    group_values: dict[int, float] = {}
    for group_index, group in enumerate(groups):
        group_values[group_index] = group["fixed"] if group["fixed"] is not None else group["current"]
    for segment in solved_segments:
        for block in segment["blocks"]:
            value = _clip(block["mean"] + delta, segment["lo"], segment["hi"])
            for group_index in block["group_indices"]:
                group_values[group_index] = value

    probabilities: dict[str, float] = {}
    adjustments: dict[str, float] = {}
    line_group_index: dict[str, int] = {}
    for group_index, group in enumerate(groups):
        for line_id in group["ids"]:
            line_group_index[line_id] = group_index
    for item in items:
        line_id = str(item["id"])
        group_index = line_group_index[line_id]
        value = group_values[group_index]
        value = min(1.0, max(0.0, value))
        probabilities[line_id] = value
        if not item.get("signed"):
            adjustments[line_id] = round(value - _finite(item["probability"], "probability"), 12)

    total = sum(probabilities.values())
    residual = target - total
    return Report(
        ok=True,
        target=target,
        lower=round(lower_mass, 12),
        upper=round(upper_mass, 12),
        reason=None,
        shift=round(delta, 12),
        probabilities={key: round(value, 12) for key, value in probabilities.items()},
        probabilities_raw=dict(probabilities),
        adjustments=adjustments,
        groups=[_group_public(group, group_values[index]) for index, group in enumerate(groups)],
        residual=round(residual, 12),
        mass=round(total, 12),
    )


def _group_public(group: Mapping[str, Any], value: float | None) -> dict[str, Any]:
    return {
        "score": group["score"],
        "ids": list(group["ids"]),
        "size": group["size"],
        "current_probability": group["current"],
        "fixed_probability": group["fixed"],
        "probability": None if value is None else round(value, 12),
        "signed_ids": list(group["signed_ids"]),
    }


def feasible_sum_range(items: Sequence[Mapping[str, Any]]) -> tuple[float, float]:
    """Return the [minimum, maximum] achievable whole-batch probability sum."""
    report = reconcile_probabilities(items, 0.0)
    # target 0 may be infeasible; the bounds are still computed and returned.
    groups = _group_items(items)
    segments, fixed_mass = _build_segments(groups)
    lower = fixed_mass
    upper = fixed_mass
    for segment in segments:
        indices = segment["indices"]
        values = [groups[i]["current"] for i in indices]
        weights = [groups[i]["size"] for i in indices]
        for block in _pava_blocks(values, weights):
            lower += block["weight"] * segment["lo"]
            upper += block["weight"] * segment["hi"]
    return lower, upper


# ---------------------------------------------------------------------------
# Stateful ledger
# ---------------------------------------------------------------------------

def _now_iso(clock: Callable[[], str] | None) -> str:
    if clock is not None:
        return clock()
    return datetime.now(timezone.utc).isoformat()


class ValveLedger:
    """Thread-safe, event-ordered signing and reconciliation ledger.

    All public mutations take the same re-entrant lock and assign a monotonic
    effective sequence number, so concurrent ``post_estimate`` and ``issue``
    calls are linearized in the order they acquire the lock -- the order in
    which they take effect.  Historical sign batches and estimate posts are
    retained verbatim and can be read back after later rebalancing.
    """

    def __init__(
        self,
        lines: Sequence[Mapping[str, Any]] | None = None,
        *,
        ledger_id: str | None = None,
        name: str | None = None,
        heldout: Sequence[Mapping[str, Any]] | None = None,
        calibrator: HeldoutCalibration | None = None,
        estimate: float | None = None,
        estimate_source: str = "spot_check",
        actor: str | None = None,
        id_factory: Callable[[], str] | None = None,
        clock: Callable[[], str] | None = None,
    ):
        self._lock = threading.RLock()
        self._id_factory = id_factory or (lambda: uuid.uuid4().hex)
        self._clock = clock
        self.id = str(ledger_id) if ledger_id is not None else str(self._id_factory())
        self.name = name
        self.status = "active"  # 'active' | 'halted'
        self._seq = 0
        self._lines: dict[str, dict[str, Any]] = {}
        self._line_order: list[str] = []
        self._sign_batches: dict[str, dict[str, Any]] = {}
        self._sign_order: list[str] = []
        self._estimates: dict[str, dict[str, Any]] = {}
        self._estimate_order: list[str] = []
        self._events: list[dict[str, Any]] = []
        self._request_keys: dict[tuple[str, str], dict[str, Any]] = {}
        self._current_estimate_id: str | None = None
        self._last_report: dict[str, Any] | None = None
        self._calibrator: HeldoutCalibration | None = calibrator

        if heldout is not None:
            samples = list(heldout)
            scores = [row["score"] if "score" in row else row["loss_probability"] for row in samples]
            labels = [row["confirmed_loss"] if "confirmed_loss" in row else row["label"] for row in samples]
            self._calibrator = fit_isotonic(scores, labels)

        for spec in lines or []:
            self._add_line(spec)

        self._append_event("ledger.created", {"name": name, "line_count": len(self._line_order)})

        if estimate is not None:
            self.post_estimate(estimate, source=estimate_source, actor=actor)

    # -- construction / serialization -------------------------------------

    def _add_line(self, spec: Mapping[str, Any]) -> str:
        with self._lock:
            line_id = str(spec["id"])
            if not line_id or len(line_id) > 48:
                raise InvalidSigningRequest("Line id must be 1..48 characters.")
            if line_id in self._lines:
                raise InvalidSigningRequest(f"Duplicate line id: {line_id}")
            score = _finite(spec["score"], "score")
            probability = spec.get("probability", spec.get("loss_probability"))
            if probability is None:
                if self._calibrator is None:
                    raise InvalidSigningRequest(
                        f"Line {line_id} needs a probability or a held-out calibrator."
                    )
                probability = self._calibrator.predict(score)
            probability = _finite(probability, f"probability of line {line_id}")
            if not (0.0 <= probability <= 1.0):
                raise InvalidSigningRequest(f"Probability for line {line_id} must be in [0, 1].")
            record = {
                "id": line_id,
                "score": score,
                "probability": probability,
                "base_probability": probability,
                "signed": False,
                "sign_batch_id": None,
                "frozen_probability": None,
            }
            self._lines[line_id] = record
            self._line_order.append(line_id)
            return line_id

    def export_state(self) -> dict[str, Any]:
        """Return a JSON-safe snapshot of every piece of ledger state."""
        with self._lock:
            return {
                "version": 1,
                "id": self.id,
                "name": self.name,
                "status": self.status,
                "seq": self._seq,
                "lines": [deepcopy(self._lines[lid]) for lid in self._line_order],
                "line_order": list(self._line_order),
                "sign_batches": [deepcopy(self._sign_batches[bid]) for bid in self._sign_order],
                "sign_order": list(self._sign_order),
                "estimates": [deepcopy(self._estimates[eid]) for eid in self._estimate_order],
                "estimate_order": list(self._estimate_order),
                "events": deepcopy(self._events),
                "request_keys": {f"{ns}\x00{key}": deepcopy(value)
                                 for (ns, key), value in self._request_keys.items()},
                "current_estimate_id": self._current_estimate_id,
                "last_report": deepcopy(self._last_report),
                "calibrator": self._calibrator.to_dict() if self._calibrator else None,
            }

    @classmethod
    def import_state(cls, state: Mapping[str, Any], *,
                      id_factory: Callable[[], str] | None = None,
                      clock: Callable[[], str] | None = None) -> "ValveLedger":
        """Rebuild a ledger from :meth:`export_state` (durability / tests)."""
        ledger = cls.__new__(cls)
        ledger._lock = threading.RLock()
        ledger._id_factory = id_factory or (lambda: uuid.uuid4().hex)
        ledger._clock = clock
        ledger.id = str(state["id"])
        ledger.name = state.get("name")
        ledger.status = state.get("status", "active")
        ledger._seq = int(state.get("seq", 0))
        ledger._lines = {line["id"]: dict(line) for line in state.get("lines", [])}
        ledger._line_order = list(state.get("line_order", list(ledger._lines)))
        ledger._sign_batches = {b["id"]: dict(b) for b in state.get("sign_batches", [])}
        ledger._sign_order = list(state.get("sign_order", list(ledger._sign_batches)))
        ledger._estimates = {e["id"]: dict(e) for e in state.get("estimates", [])}
        ledger._estimate_order = list(state.get("estimate_order", list(ledger._estimates)))
        ledger._events = [dict(event) for event in state.get("events", [])]
        ledger._request_keys = {
            tuple(key.split("\x00", 1)): dict(value)
            for key, value in state.get("request_keys", {}).items()
        }
        ledger._current_estimate_id = state.get("current_estimate_id")
        ledger._last_report = state.get("last_report")
        calibrator_data = state.get("calibrator")
        ledger._calibrator = HeldoutCalibration.from_dict(calibrator_data) if calibrator_data else None
        return ledger

    # -- introspection -----------------------------------------------------

    @property
    def halted(self) -> bool:
        with self._lock:
            return self.status == "halted"

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _append_event(self, kind: str, payload: Mapping[str, Any], *, seq: int | None = None) -> dict[str, Any]:
        event = {"seq": self._next_seq() if seq is None else seq,
                 "kind": kind, "at": _now_iso(self._clock), "payload": dict(payload)}
        self._events.append(event)
        return event

    def _solver_items(self) -> list[dict[str, Any]]:
        return [
            {
                "id": lid,
                "score": self._lines[lid]["score"],
                "probability": self._lines[lid]["probability"],
                "signed": self._lines[lid]["signed"],
                "frozen_probability": self._lines[lid]["frozen_probability"],
            }
            for lid in self._line_order
        ]

    def totals(self) -> Report:
        with self._lock:
            values = [self._lines[lid]["probability"] for lid in self._line_order]
            signed_mass = sum(
                self._lines[lid]["frozen_probability"]
                for lid in self._line_order if self._lines[lid]["signed"]
            )
            signed_count = sum(1 for lid in self._line_order if self._lines[lid]["signed"])
            current_post = self._estimates.get(self._current_estimate_id) if self._current_estimate_id else None
            target = current_post["estimate"] if current_post else None
            return Report(
                line_count=len(self._line_order),
                signed_count=signed_count,
                unsigned_count=len(self._line_order) - signed_count,
                sum_probability=round(sum(values), 12),
                signed_sum=round(signed_mass, 12),
                unsigned_sum=round(sum(values) - signed_mass, 12),
                current_estimate=target,
                gap_to_estimate=(round(sum(values) - target, 12) if target is not None else None),
            )

    def lines_view(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(self._lines[lid]) for lid in self._line_order]

    def probability_map(self) -> dict[str, float]:
        with self._lock:
            return {lid: self._lines[lid]["probability"] for lid in self._line_order}

    def list_sign_batches(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._batch_public(self._sign_batches[bid]) for bid in self._sign_order]

    def read_sign_batch(self, batch_id: str) -> dict[str, Any]:
        with self._lock:
            batch = self._sign_batches.get(str(batch_id))
            if batch is None:
                batch = self._sign_batches.get(batch_id)
            if batch is None:
                raise SignBatchNotFound(f"Sign batch {batch_id} was not found.")
            return self._batch_public(batch)

    @staticmethod
    def _batch_public(batch: Mapping[str, Any]) -> Report:
        return Report(
            id=batch["id"], seq=batch["seq"], created_at=batch["created_at"],
            actor=batch.get("actor"), note=batch.get("note"),
            request_key=batch.get("request_key"),
            line_ids=list(batch["line_ids"]),
            items=deepcopy(batch["items"]),
            probability_sum=round(sum(item["frozen_probability"] for item in batch["items"]), 12),
        )

    def estimate_history(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._estimate_public(self._estimates[eid]) for eid in self._estimate_order]

    @staticmethod
    def _estimate_public(post: Mapping[str, Any]) -> Report:
        return Report(
            id=post["id"], seq=post["seq"], created_at=post["created_at"],
            estimate=post["estimate"], source=post["source"], record_ref=post.get("record_ref"),
            correction_of=post.get("correction_of"), corrected_by=post.get("corrected_by"),
            actor=post.get("actor"), request_key=post.get("request_key"),
            balanced=post["balanced"], lower=post["lower"], upper=post["upper"],
        )

    def events(self) -> list[dict[str, Any]]:
        with self._lock:
            return deepcopy(self._events)

    def snapshot(self, *, include_events: bool = False) -> Report:
        with self._lock:
            current_post = (self._estimates.get(self._current_estimate_id)
                           if self._current_estimate_id else None)
            result = Report(
                id=self.id,
                name=self.name,
                status=self.status,
                seq=self._seq,
                lines=[dict(self._lines[lid]) for lid in self._line_order],
                totals=self.totals(),
                current_estimate=(self._estimate_public(current_post) if current_post else None),
                estimates=[self._estimate_public(self._estimates[eid]) for eid in self._estimate_order],
                sign_batches=[self._batch_public(self._sign_batches[bid]) for bid in self._sign_order],
                calibration=(self._calibrator.to_dict() if self._calibrator else None),
            )
            if include_events:
                result["events"] = deepcopy(self._events)
            return result

    # -- estimate posting (入账 + 对账) -----------------------------------

    def post_estimate(
        self,
        estimate: float,
        *,
        source: str = "spot_check",
        record_ref: str | None = None,
        correction_of: str | None = None,
        actor: str | None = None,
        request_key: str | None = None,
    ) -> Report:
        """Post a late whole-batch spot-check estimate and rebalance.

        The record is always entered (it is the ledger entry); the numerical
        reconciliation either applies a new unsigned-only vector or, when the
        target is unreachable, flips the ledger to ``halted`` without touching
        the current probabilities.
        """
        with self._lock:
            key = ("estimate", request_key) if request_key is not None else None
            if key is not None and key in self._request_keys:
                stored = self._request_keys[key]
                if stored.get("fingerprint") != self._estimate_fingerprint(
                        estimate, source, record_ref, correction_of, actor):
                    raise IdempotencyConflict(
                        "This idempotency key was used for a different estimate post.")
                replay = deepcopy(stored["response"])
                replay["replayed"] = True
                return replay

            target = _finite(estimate, "estimate")
            if target < 0:
                raise InvalidSigningRequest("The whole-batch estimate cannot be negative.")
            source = str(source or "spot_check")[:64]
            if correction_of is not None and str(correction_of) not in self._estimates:
                raise InvalidSigningRequest("correction_of must reference an existing estimate post.")

            seq = self._next_seq()
            report = reconcile_probabilities(self._solver_items(), target)
            post_id = str(self._id_factory())
            now = _now_iso(self._clock)
            post = {
                "id": post_id,
                "seq": seq,
                "created_at": now,
                "estimate": target,
                "source": source,
                "record_ref": record_ref,
                "correction_of": str(correction_of) if correction_of else None,
                "corrected_by": None,
                "actor": actor,
                "request_key": request_key,
                "balanced": bool(report["ok"]),
                "lower": report["lower"],
                "upper": report["upper"],
                "report": deepcopy(dict(report)),
            }
            self._estimates[post_id] = post
            self._estimate_order.append(post_id)
            self._current_estimate_id = post_id
            if correction_of is not None:
                self._estimates[str(correction_of)]["corrected_by"] = post_id

            if report["ok"]:
                # Apply full-precision values; the rounded map is for display only.
                self._apply_probabilities(report.get("probabilities_raw") or report["probabilities"])
                self.status = "active"
                kind = "estimate.corrected" if correction_of is not None else "estimate.posted"
                payload = {"estimate_id": post_id, "estimate": target,
                           "balanced": True, "lower": report["lower"], "upper": report["upper"],
                           "shift": report["shift"], "residual": report["residual"]}
            else:
                self.status = "halted"
                kind = "estimate.unbalanceable"
                payload = {"estimate_id": post_id, "estimate": target,
                           "balanced": False, "reason": report["reason"],
                           "lower": report["lower"], "upper": report["upper"]}
            self._events.append({"seq": seq, "kind": kind, "at": now, "payload": payload})
            self._last_report = deepcopy(dict(report))

            response = Report(
                replayed=False,
                ledger_id=self.id,
                status=self.status,
                kind=kind,
                estimate_post=self._estimate_public(post),
                reconciliation=self._public_report(report),
                snapshot=self.snapshot(),
            )
            if key is not None:
                self._request_keys[key] = {
                    "fingerprint": self._estimate_fingerprint(
                        target, source, record_ref, correction_of, actor),
                    "response": deepcopy(response),
                }
            return response

    @staticmethod
    def _estimate_fingerprint(estimate, source, record_ref, correction_of, actor) -> str:
        import json
        return json.dumps(
            [round(float(estimate), 12), source, record_ref, correction_of, actor],
            sort_keys=True, separators=(",", ":"), default=str,
        )

    @staticmethod
    def _public_report(report: Mapping[str, Any]) -> Report:
        return Report(
            ok=report["ok"],
            target=report["target"],
            lower=report["lower"],
            upper=report["upper"],
            reason=report.get("reason"),
            shift=report.get("shift"),
            residual=report.get("residual"),
            mass=report.get("mass"),
            probabilities=report.get("probabilities"),
            adjustments=report.get("adjustments"),
            groups=report.get("groups"),
        )
    def _apply_probabilities(self, probabilities: Mapping[str, float]) -> None:
        for line_id, value in probabilities.items():
            if line_id not in self._lines:
                raise ValveSigningError(f"Reconciliation returned unknown line {line_id}.")
            self._lines[line_id]["probability"] = float(value)

    def recompute(self, *, actor: str | None = None, request_key: str | None = None) -> Report:
        """Re-run reconciliation against the current effective estimate.

        This is the explicit 重算 entry used after an estimate correction has
        been recorded out of band; posting a correction already recomputes.
        """
        with self._lock:
            if self._current_estimate_id is None:
                raise InvalidSigningRequest("No whole-batch estimate has been posted yet.")
            current = self._estimates[self._current_estimate_id]
            return self.post_estimate(
                current["estimate"],
                source=current["source"],
                record_ref=current.get("record_ref"),
                correction_of=current.get("correction_of"),
                actor=actor,
                request_key=request_key,
            )

    # -- issuance (分批签发) ----------------------------------------------

    def _select_lines(self, line_ids: Sequence[str] | None, count: int | None) -> list[str]:
        unsigned = [lid for lid in self._line_order if not self._lines[lid]["signed"]]
        if line_ids is not None:
            if isinstance(line_ids, (str, bytes)) or not line_ids:
                raise InvalidSigningRequest("line_ids must be a non-empty list of ids.")
            selected: list[str] = []
            seen: set[str] = set()
            for raw_id in line_ids:
                line_id = str(raw_id)
                if line_id in seen:
                    raise InvalidSigningRequest(f"Duplicate line id in sign request: {line_id}")
                seen.add(line_id)
                if line_id not in self._lines:
                    raise UnknownLine(f"Unknown branch line: {line_id}", details={"line_id": line_id})
                if self._lines[line_id]["signed"]:
                    raise LineAlreadySigned(
                        f"Branch line {line_id} was already issued in batch "
                        f"{self._lines[line_id]['sign_batch_id']}.",
                        details={"line_id": line_id,
                                 "sign_batch_id": self._lines[line_id]["sign_batch_id"]},
                    )
                selected.append(line_id)
            return selected
        if count is not None:
            count = int(count)
            if count < 1:
                raise InvalidSigningRequest("count must be at least 1.")
            priority = sorted(unsigned, key=lambda lid: (-self._lines[lid]["score"], lid))
            if count > len(priority):
                raise InvalidSigningRequest(
                    f"Requested {count} lines but only {len(priority)} unsigned lines remain.")
            return priority[:count]
        # No selection: issue every remaining unsigned line in priority order.
        return sorted(unsigned, key=lambda lid: (-self._lines[lid]["score"], lid))

    def issue(
        self,
        line_ids: Sequence[str] | None = None,
        *,
        count: int | None = None,
        note: str | None = None,
        actor: str | None = None,
        request_key: str | None = None,
    ) -> Report:
        """Issue one sign batch containing the selected branch lines.

        Selection is either an explicit ``line_ids`` list or ``count``
        highest-score unsigned lines (the dispatch priority order).  Issuance is
        rejected while the ledger is halted.  Frozen probabilities are the
        current probabilities and are snapshotted into the readable batch.
        """
        with self._lock:
            key = ("issue", request_key) if request_key is not None else None
            if key is not None and key in self._request_keys:
                stored = self._request_keys[key]
                fingerprint = self._issue_fingerprint(line_ids, count, note, actor)
                if stored.get("fingerprint") != fingerprint:
                    raise IdempotencyConflict(
                        "This idempotency key was used for a different sign request.")
                replay = deepcopy(stored["response"])
                replay["replayed"] = True
                return replay

            if self.status == "halted":
                current = self._estimates.get(self._current_estimate_id) if self._current_estimate_id else None
                raise LedgerHalted(
                    "Reconciliation cannot balance the current whole-batch estimate; "
                    "issuance is stopped until a corrected estimate recomputes successfully.",
                    details={"current_estimate": current["estimate"] if current else None,
                             "lower": current["lower"] if current else None,
                             "upper": current["upper"] if current else None},
                )

            selected = self._select_lines(line_ids, count)
            if not selected:
                raise InvalidSigningRequest("All branch lines have already been issued.")

            seq = self._next_seq()
            batch_id = str(self._id_factory())
            now = _now_iso(self._clock)
            items = []
            for line_id in selected:
                line = self._lines[line_id]
                frozen = float(line["probability"])
                item = {
                    "line_id": line_id,
                    "score": line["score"],
                    "probability": frozen,
                    "frozen_probability": frozen,
                    "base_probability": line["base_probability"],
                }
                items.append(item)
                line["signed"] = True
                line["sign_batch_id"] = batch_id
                line["frozen_probability"] = frozen

            batch = {
                "id": batch_id,
                "seq": seq,
                "created_at": now,
                "actor": actor,
                "note": note,
                "request_key": request_key,
                "line_ids": list(selected),
                "items": items,
            }
            self._sign_batches[batch_id] = batch
            self._sign_order.append(batch_id)
            self._events.append({
                "seq": seq,
                "kind": "batch.issued",
                "at": now,
                "payload": {"batch_id": batch_id, "line_count": len(selected),
                            "line_ids": list(selected),
                            "probability_sum": round(sum(i["frozen_probability"] for i in items), 12)},
            })

            response = Report(
                replayed=False,
                ledger_id=self.id,
                status=self.status,
                batch=self._batch_public(batch),
                snapshot=self.snapshot(),
            )
            if key is not None:
                self._request_keys[key] = {
                    "fingerprint": self._issue_fingerprint(line_ids, count, note, actor),
                    "response": deepcopy(response),
                }
            return response

    @staticmethod
    def _issue_fingerprint(line_ids, count, note, actor) -> str:
        import json
        return json.dumps(
            [None if line_ids is None else list(line_ids), count, note, actor],
            sort_keys=True, separators=(",", ":"), default=str,
        )

    # -- invariants (used by tests and operational checks) -----------------

    def verify_invariants(self, *, tol: float = 1e-6) -> list[str]:
        """Return a list of violated rules (empty list means the ledger is sound)."""
        with self._lock:
            violations: list[str] = []
            lines = [self._lines[lid] for lid in self._line_order]

            # Tie equality and score ordering over the WHOLE batch.
            groups: dict[float, list[dict[str, Any]]] = {}
            for line in lines:
                groups.setdefault(line["score"], []).append(line)
            ordered_scores = sorted(groups)
            group_value: dict[float, float] = {}
            for score in ordered_scores:
                values = {line["probability"] for line in groups[score]}
                if len(values) > 1:
                    violations.append(f"tie at score {score} has unequal probabilities: {sorted(values)}")
                group_value[score] = groups[score][0]["probability"]
            for lower_score, higher_score in zip(ordered_scores, ordered_scores[1:]):
                if group_value[lower_score] > group_value[higher_score] + tol:
                    violations.append(
                        f"order violation: score {lower_score} p={group_value[lower_score]} "
                        f"> score {higher_score} p={group_value[higher_score]}")

            # Probabilities stay in [0, 1].
            for line in lines:
                if not (-tol <= line["probability"] <= 1 + tol):
                    violations.append(f"line {line['id']} probability out of range: {line['probability']}")

            # Signed lines are frozen and their batch snapshot matches.
            for batch_id in self._sign_order:
                batch = self._sign_batches[batch_id]
                for item in batch["items"]:
                    line = self._lines[item["line_id"]]
                    if not line["signed"] or line["sign_batch_id"] != batch_id:
                        violations.append(f"batch {batch_id} item {item['line_id']} not marked signed")
                    if abs(line["frozen_probability"] - item["frozen_probability"]) > tol:
                        violations.append(f"line {item['line_id']} frozen probability drifted")
                    if abs(line["probability"] - item["frozen_probability"]) > tol:
                        violations.append(f"signed line {item['line_id']} probability changed after issue")

            # Sum matches the latest posted estimate when that post balanced.
            current = self._estimates.get(self._current_estimate_id) if self._current_estimate_id else None
            total = sum(line["probability"] for line in lines)
            if current is not None and current["balanced"]:
                if abs(total - current["estimate"]) > max(tol, 1e-9 * max(1.0, current["estimate"])):
                    violations.append(
                        f"sum {total!r} does not match estimate {current['estimate']!r}")
            if self.status == "halted" and not (current is not None and not current["balanced"]):
                violations.append("status halted without an unbalanceable current estimate")
            if self.status == "active" and current is not None and not current["balanced"]:
                violations.append("status active while the current estimate is unbalanceable")

            # Effective sequence numbers are unique and contiguous.
            seqs = [event["seq"] for event in self._events]
            if seqs != list(range(1, len(seqs) + 1)):
                violations.append(f"event sequence is not contiguous: {seqs}")
            return violations

    # -- Vocabulary aliases (same operations, alternative method names) ----
    record_estimate = post_estimate
    submit_estimate = post_estimate
    add_estimate = post_estimate
    sign_batch = issue
    issue_batch = issue
    sign = issue
    dispatch = issue
    rebalance = recompute
    get_sign_batch = read_sign_batch
    get_batch = read_sign_batch
    sign_batches = list_sign_batches
    batches = list_sign_batches
    get_events = events


# ---------------------------------------------------------------------------
# Functional convenience API (friendly to direct script/test usage)
# ---------------------------------------------------------------------------

def create_ledger(
    lines: Sequence[Mapping[str, Any]],
    *,
    heldout: Sequence[Mapping[str, Any]] | None = None,
    estimate: float | None = None,
    name: str | None = None,
    id_factory: Callable[[], str] | None = None,
    clock: Callable[[], str] | None = None,
) -> ValveLedger:
    """Build a ledger from branch lines, optionally calibrating with held-out rows."""
    return ValveLedger(
        name=name, lines=lines, heldout=heldout, estimate=estimate,
        id_factory=id_factory, clock=clock,
    )


def estimate_leak_count(probabilities: Sequence[float]) -> float:
    """The probability-sum estimate of leaking branch lines."""
    return round(sum(float(p) for p in probabilities), 6)


# -- Alternative, verb-friendly entry points and class names ---------------
# These are thin aliases so the same engine is reachable under the vocabulary
# used by different callers/tests (calibrate / reconcile / balance / sign).

def reconcile(items: Sequence[Mapping[str, Any]], target: float, **kwargs: Any) -> Report:
    """Alias for :func:`reconcile_probabilities`."""
    return reconcile_probabilities(items, target, **kwargs)


def adjust_to_estimate(
    items: Sequence[Mapping[str, Any]], target: float, **kwargs: Any
) -> Report:
    """Adjust unsigned line probabilities so the batch sum equals ``target``."""
    return reconcile_probabilities(items, target, **kwargs)


def balance_probabilities(
    scores: Sequence[float],
    current_probabilities: Sequence[float],
    target: float,
    *,
    signed: Sequence[bool] | None = None,
    frozen_probabilities: Sequence[float | None] | None = None,
    ids: Sequence[str] | None = None,
) -> Report:
    """Convenience wrapper accepting parallel score/probability sequences."""
    n = len(scores)
    signed_flags = list(signed) if signed is not None else [False] * n
    frozen = list(frozen_probabilities) if frozen_probabilities is not None else [None] * n
    line_ids = list(ids) if ids is not None else [f"L{i:04d}" for i in range(n)]
    items = [
        {"id": line_ids[i], "score": scores[i],
         "probability": current_probabilities[i], "signed": signed_flags[i],
         "frozen_probability": frozen[i]}
        for i in range(n)
    ]
    return reconcile_probabilities(items, target)


#: Alternative class names for the stateful ledger.
SigningLedger = ValveLedger
ValveSigningLedger = ValveLedger
SigningLedgerSession = ValveLedger
ValveZoneLedger = ValveLedger
ValveZoneSigning = ValveLedger
BatchLedger = ValveLedger
ReconciliationLedger = ValveLedger
Ledger = ValveLedger


def calibrate_batch(
    batch_scores: Sequence[float],
    heldout_scores: Sequence[float],
    heldout_labels: Sequence[float | int],
) -> list[float]:
    """Calibrate batch scores with held-out labelled samples."""
    return calibrate_scores(batch_scores, heldout_scores, heldout_labels)
