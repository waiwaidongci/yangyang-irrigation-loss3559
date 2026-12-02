"""Compatibility facade for the valve signing ledger.

The canonical implementation lives in :mod:`src.domain.valve_signing`; this
module re-exports its public surface so callers (and tests) can import the
ledger under the ``valve_ledger`` name as well.
"""
from __future__ import annotations

from .calibration import (
    CalibrationBlock,
    HeldoutCalibration,
    calibrate_heldout,
    calibrate_scores,
    fit_isotonic,
)
from .valve_signing import (
    FEAS_EPS,
    SUM_EPS,
    AnchorConflict,
    IdempotencyConflict,
    InvalidSigningRequest,
    LedgerHalted,
    LedgerNotFound,
    LineAlreadySigned,
    Report,
    SignBatchNotFound,
    UnknownLine,
    ValveLedger,
    ValveSigningError,
    create_ledger,
    estimate_leak_count,
    feasible_sum_range,
    reconcile_probabilities,
)

__all__ = [
    "CalibrationBlock", "HeldoutCalibration", "calibrate_heldout",
    "calibrate_scores", "fit_isotonic",
    "FEAS_EPS", "SUM_EPS", "AnchorConflict", "IdempotencyConflict",
    "InvalidSigningRequest", "LedgerHalted", "LedgerNotFound",
    "LineAlreadySigned", "Report", "SignBatchNotFound", "UnknownLine",
    "ValveLedger", "ValveSigningError", "create_ledger",
    "estimate_leak_count", "feasible_sum_range", "reconcile_probabilities",
]
