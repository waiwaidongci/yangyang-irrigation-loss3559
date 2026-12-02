"""Application service for the valve-zone signing reconciliation workflow.

The reference runtime keeps signing ledgers in a process-local, thread-safe
registry.  Every ledger already linearizes its own mutations with an effective
sequence lock (see :mod:`src.domain.valve_signing`); the registry additionally
tracks provenance (source dataset/run and creator) for the HTTP layer.

The domain engine has no database or web imports, which keeps the calibration
and reconciliation rules directly testable.  The PostgreSQL schema in
``migrations/003_valve_signing.sql`` mirrors the ledger state for durable,
multi-process deployment; the in-process registry is the same engine.
"""
from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Any, Mapping
from uuid import uuid4

from src.domain.valve_signing import (
    LedgerHalted,
    ValveLedger,
    ValveSigningError,
)
from src.errors import Problem


def _problem(error: ValveSigningError) -> Problem:
    return Problem(error.status, error.code, str(error))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ValveSigningService:
    """Create and look up signing ledgers and apply the workflow operations."""

    def __init__(self) -> None:
        self._registry_lock = threading.RLock()
        self._ledgers: dict[str, ValveLedger] = {}
        self._meta: dict[str, dict[str, Any]] = {}
        self._order: list[str] = []

    # -- lifecycle ---------------------------------------------------------

    def create(self, payload: Mapping[str, Any], actor_id: str) -> dict[str, Any]:
        try:
            ledger = ValveLedger(
                name=payload.get("name"),
                lines=payload["lines"],
                heldout=payload.get("heldout") or None,
                estimate=payload.get("estimate"),
                estimate_source=payload.get("estimate_source", "spot_check"),
                actor=actor_id,
                id_factory=lambda: uuid4().hex,
            )
        except ValveSigningError as error:
            raise _problem(error) from None
        with self._registry_lock:
            self._ledgers[ledger.id] = ledger
            self._meta[ledger.id] = {
                "dataset_id": payload.get("dataset_id"),
                "run_id": payload.get("run_id"),
                "created_by": actor_id,
                "created_at": _now(),
            }
            self._order.append(ledger.id)
        return self.detail(ledger.id)

    def _require(self, ledger_id: str) -> ValveLedger:
        with self._registry_lock:
            ledger = self._ledgers.get(str(ledger_id))
        if ledger is None:
            raise Problem(404, "ledger_missing", f"Signing ledger {ledger_id} was not found.")
        return ledger

    def detail(self, ledger_id: str) -> dict[str, Any]:
        ledger = self._require(ledger_id)
        snapshot = ledger.snapshot(include_events=False)
        meta = self._meta.get(ledger.id, {})
        return {
            **snapshot,
            "dataset_id": meta.get("dataset_id"),
            "run_id": meta.get("run_id"),
            "created_by": meta.get("created_by"),
            "created_at": meta.get("created_at"),
        }

    def list_ledgers(self, limit: int, offset: int) -> list[dict[str, Any]]:
        with self._registry_lock:
            ids = list(self._order)
        page = ids[offset:offset + limit]
        items = []
        for ledger_id in page:
            ledger = self._ledgers[ledger_id]
            totals = ledger.totals()
            meta = self._meta.get(ledger_id, {})
            items.append({
                "id": ledger.id,
                "name": ledger.name,
                "status": ledger.status,
                "seq": ledger._seq,
                "line_count": totals["line_count"],
                "signed_count": totals["signed_count"],
                "sum_probability": totals["sum_probability"],
                "current_estimate": totals["current_estimate"],
                "dataset_id": meta.get("dataset_id"),
                "run_id": meta.get("run_id"),
                "created_at": meta.get("created_at"),
            })
        return items

    # -- operations --------------------------------------------------------

    def post_estimate(self, ledger_id: str, data: Mapping[str, Any], actor_id: str) -> dict[str, Any]:
        ledger = self._require(ledger_id)
        try:
            result = ledger.post_estimate(
                data["estimate"],
                source=data.get("source", "spot_check"),
                record_ref=data.get("record_ref"),
                correction_of=data.get("correction_of"),
                actor=actor_id,
                request_key=data.get("request_key"),
            )
        except ValveSigningError as error:
            raise _problem(error) from None
        return result

    def issue(self, ledger_id: str, data: Mapping[str, Any], actor_id: str) -> dict[str, Any]:
        ledger = self._require(ledger_id)
        try:
            result = ledger.issue(
                line_ids=data.get("line_ids"),
                count=data.get("count"),
                note=data.get("note"),
                actor=actor_id,
                request_key=data.get("request_key"),
            )
        except ValveSigningError as error:
            raise _problem(error) from None
        return result

    def recompute(self, ledger_id: str, actor_id: str) -> dict[str, Any]:
        ledger = self._require(ledger_id)
        try:
            return ledger.recompute(actor=actor_id)
        except ValveSigningError as error:
            raise _problem(error) from None

    def list_batches(self, ledger_id: str) -> list[dict[str, Any]]:
        return self._require(ledger_id).list_sign_batches()

    def read_batch(self, ledger_id: str, batch_id: str) -> dict[str, Any]:
        ledger = self._require(ledger_id)
        try:
            return ledger.read_sign_batch(batch_id)
        except ValveSigningError as error:
            raise _problem(error) from None

    def events(self, ledger_id: str) -> list[dict[str, Any]]:
        return self._require(ledger_id).events()


# Shared process-wide service used by the HTTP router.
signing_service = ValveSigningService

#: Alternative service name used by some callers/tests.
SigningService = ValveSigningService()
