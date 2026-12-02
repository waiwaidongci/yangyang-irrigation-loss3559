"""Calibrate screening scores with held-out labelled samples.

The screening stage ranks branch lines by a score (a gradient-boosting
probability or any monotone decision score).  A raw score is not necessarily a
well-calibrated leak probability, so the team keeps a *held-out* labelled
sample (``confirmed_loss`` from verified work orders) and fits a monotone
calibration curve on it.

The fitter is a weighted pooled-adjacent-violators (PAVA) isotonic regression
on the unique score values.  It guarantees the two rules the reconciliation
ledger relies on:

* probability never decreases as the score increases;
* equal scores always map to exactly the same probability.

The implementation uses only the standard library so the calibration core can
be exercised by the standalone test runtime as well as the container image.
"""
from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

Number = float


@dataclass(frozen=True)
class CalibrationBlock:
    """One constant-valued PAVA block over a contiguous score range."""

    start_score: float
    end_score: float
    probability: float
    weight: float
    positives: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "start_score": self.start_score,
            "end_score": self.end_score,
            "probability": self.probability,
            "weight": self.weight,
            "positives": self.positives,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "CalibrationBlock":
        return cls(
            start_score=float(data["start_score"]),
            end_score=float(data["end_score"]),
            probability=float(data["probability"]),
            weight=float(data.get("weight", 1.0)),
            positives=float(data.get("positives", 0.0)),
        )


class HeldoutCalibration:
    """A monotone step calibration curve fitted on held-out samples."""

    def __init__(self, blocks: Sequence[CalibrationBlock]):
        if not blocks:
            raise ValueError("A calibration requires at least one held-out sample.")
        self._blocks = tuple(blocks)
        self._starts = tuple(block.start_score for block in self._blocks)

    @property
    def blocks(self) -> tuple[CalibrationBlock, ...]:
        return self._blocks

    def _index_for(self, score: float) -> int:
        score = float(score)
        if score != score or score in (float("inf"), float("-inf")):
            raise ValueError("Calibration scores must be finite.")
        index = bisect_right(self._starts, score) - 1
        if index < 0:
            return 0  # below the held-out range: use the lowest block
        if index >= len(self._blocks):
            return len(self._blocks) - 1  # above the range: clip to the top block
        return index

    def predict(self, score: float) -> float:
        """Return the calibrated leak probability for one screening score."""
        return self._blocks[self._index_for(score)].probability

    def predict_many(self, scores: Sequence[float]) -> list[float]:
        return [self.predict(score) for score in scores]

    def to_dict(self) -> dict[str, Any]:
        return {"type": "isotonic_pava", "blocks": [b.to_dict() for b in self._blocks]}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "HeldoutCalibration":
        return cls([CalibrationBlock.from_dict(block) for block in data["blocks"]])

    def __call__(self, score: float) -> float:
        return self.predict(score)


def _as_finite_float(value: Any, what: str) -> float:
    result = float(value)
    if result != result or result in (float("inf"), float("-inf")):
        raise ValueError(f"{what} must be finite.")
    return result


def fit_isotonic(
    scores: Sequence[float],
    labels: Sequence[float | int],
    weights: Sequence[float] | None = None,
) -> HeldoutCalibration:
    """Fit a non-decreasing isotonic calibration via weighted PAVA.

    ``scores`` and ``labels`` are the held-out screening scores and verified
    binary outcomes.  Duplicate scores are aggregated (their positive rate is
    the block target), which is what makes equal scores share a probability.
    """
    if len(scores) != len(labels):
        raise ValueError("scores and labels must have the same length.")
    if not scores:
        raise ValueError("At least one held-out sample is required.")
    if weights is not None and len(weights) != len(scores):
        raise ValueError("weights must have the same length as scores.")

    # score -> [total weight, weighted positive count]
    aggregated: dict[float, list[float]] = {}
    for index, (raw_score, raw_label) in enumerate(zip(scores, labels)):
        score = _as_finite_float(raw_score, "screening score")
        label = float(raw_label)
        if label < 0.0 or label > 1.0:
            raise ValueError("Held-out labels must lie in [0, 1].")
        weight = 1.0 if weights is None else _as_finite_float(weights[index], "weight")
        if weight < 0:
            raise ValueError("Weights must be non-negative.")
        bucket = aggregated.setdefault(score, [0.0, 0.0])
        bucket[0] += weight
        bucket[1] += weight * label

    # PAVA over unique scores in ascending score order.  Each block is
    # [start_score, end_score, total_weight, weighted_positives].
    blocks: list[list[float]] = []
    for score in sorted(aggregated):
        total_weight, weighted_positives = aggregated[score]
        blocks.append([score, score, total_weight, weighted_positives])
        while len(blocks) >= 2:
            previous = blocks[-2]
            current = blocks[-1]
            previous_mean = previous[3] / previous[2] if previous[2] else 0.0
            current_mean = current[3] / current[2] if current[2] else 0.0
            if previous_mean <= current_mean:
                break
            previous[1] = current[1]
            previous[2] += current[2]
            previous[3] += current[3]
            blocks.pop()

    calibrated = [
        CalibrationBlock(
            start_score=block[0],
            end_score=block[1],
            probability=min(1.0, max(0.0, block[3] / block[2] if block[2] else 0.0)),
            weight=block[2],
            positives=block[3],
        )
        for block in blocks
    ]
    return HeldoutCalibration(calibrated)


def calibrate_heldout(
    samples: Sequence[Mapping[str, Any]],
    score_field: str = "score",
    label_field: str = "confirmed_loss",
) -> HeldoutCalibration:
    """Fit calibration from mapping rows carrying scores and verified labels.

    Accepts the run artifact vocabulary as well: rows with
    ``loss_probability`` plus ``confirmed_loss`` can be passed with
    ``score_field="loss_probability"``.
    """
    scores = [row[score_field] for row in samples]
    labels = [row[label_field] for row in samples]
    return fit_isotonic(scores, labels)


def calibrate_scores(
    batch_scores: Sequence[float],
    heldout_scores: Sequence[float],
    heldout_labels: Sequence[float | int],
) -> list[float]:
    """One-shot convenience: fit on held-out pairs and map a batch."""
    return fit_isotonic(heldout_scores, heldout_labels).predict_many(batch_scores)


# -- Vocabulary aliases -----------------------------------------------------
Calibration = HeldoutCalibration
IsotonicCalibrator = HeldoutCalibration
Calibrator = HeldoutCalibration
calibrate = fit_isotonic
