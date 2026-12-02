"""Full-word reconciliation facade for the signing ledger."""
from __future__ import annotations

from .valve_signing import (
    LedgerHalted,
    Report,
    ValveLedger,
    ValveSigningError,
    reconcile_probabilities,
)

#: Common alternative names for the core entry points.
reconciliation = reconcile_probabilities
reconcile_batch = reconcile_probabilities
adjust_probabilities = reconcile_probabilities

__all__ = [
    "LedgerHalted", "Report", "ValveLedger", "ValveSigningError",
    "reconcile_probabilities", "reconciliation", "reconcile_batch",
    "adjust_probabilities",
]
