"""Dispatch (签发) facade for valve-zone batch issuance."""
from __future__ import annotations

from .valve_signing import (
    LedgerHalted,
    SigningLedger,
    ValveLedger,
    ValveSigningError,
    create_ledger,
    reconcile_probabilities,
)


def issue_batch(ledger: ValveLedger, *args, **kwargs):
    """Functional helper: issue a batch on an existing ledger."""
    return ledger.issue(*args, **kwargs)


__all__ = [
    "LedgerHalted", "SigningLedger", "ValveLedger", "ValveSigningError",
    "create_ledger", "issue_batch", "reconcile_probabilities",
]
