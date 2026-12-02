"""HTTP surface for the valve-zone signing calibration / reconciliation workflow."""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query

from src.enums import Role
from src.principal import current_user, require_any
from src.schemas.valve_signing import (
    EstimatePostInput,
    IssueInput,
    LedgerCreateInput,
    ledger_payload,
)
from src.services import valve_signing as signing_service_module

router = APIRouter(prefix="/valve-ledgers", tags=["Valve signing reconciliation"])

IdempotencyKey = Annotated[
    str | None, Header(alias="Idempotency-Key", min_length=1, max_length=96)
]


@router.post("", status_code=201)
def create_ledger(
    data: LedgerCreateInput,
    key: IdempotencyKey = None,
    user=Depends(require_any(Role.ANALYST, Role.REVIEWER)),
):
    """Create a pending-inspection batch with screening scores and calibration."""
    payload = ledger_payload(data)
    payload["request_key"] = key or data.request_key
    return signing_service_module.signing_service.create(payload, user["id"])


@router.get("")
def list_ledgers(
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=Depends(current_user),
):
    return signing_service_module.signing_service.list_ledgers(limit, offset)


@router.get("/{ledger_id}")
def get_ledger(ledger_id: str, _user=Depends(current_user)):
    return signing_service_module.signing_service.detail(ledger_id)


@router.post("/{ledger_id}/estimates", status_code=201)
def post_estimate(
    ledger_id: str,
    data: EstimatePostInput,
    key: IdempotencyKey = None,
    user=Depends(require_any(Role.ANALYST, Role.REVIEWER)),
):
    """Post a late whole-batch spot-check estimate (入账) and rebalance.

    A reachable target applies the unsigned-only adjustment and keeps signing
    open; an unreachable target is recorded and flips the ledger to
    ``halted``, after which issuance returns 409 until a corrected estimate
    recomputes successfully.
    """
    payload = data.model_dump()
    payload["request_key"] = key or data.request_key
    return signing_service_module.signing_service.post_estimate(
        ledger_id, payload, user["id"],
    )


@router.post("/{ledger_id}/issues", status_code=201)
def issue_batch(
    ledger_id: str,
    data: IssueInput,
    key: IdempotencyKey = None,
    user=Depends(require_any(Role.ANALYST, Role.REVIEWER)),
):
    """Issue one valve-zone sign batch; selected lines freeze their probabilities."""
    payload = data.model_dump()
    payload["request_key"] = key or data.request_key
    return signing_service_module.signing_service.issue(
        ledger_id, payload, user["id"],
    )


@router.post("/{ledger_id}/recompute")
def recompute(ledger_id: str, user=Depends(require_any(Role.ANALYST, Role.REVIEWER))):
    """Re-run reconciliation against the current effective estimate (重算)."""
    return signing_service_module.signing_service.recompute(ledger_id, user["id"])


@router.get("/{ledger_id}/issues")
def list_sign_batches(ledger_id: str, _user=Depends(current_user)):
    """Read back all historical sign batches with their frozen probabilities."""
    return signing_service_module.signing_service.list_batches(ledger_id)


@router.get("/{ledger_id}/issues/{batch_id}")
def read_sign_batch(ledger_id: str, batch_id: str, _user=Depends(current_user)):
    """Read back one old sign batch (旧签可回读)."""
    return signing_service_module.signing_service.read_batch(ledger_id, batch_id)


@router.get("/{ledger_id}/events")
def ledger_events(ledger_id: str, _user=Depends(current_user)):
    """Ordered effective-order event log for concurrent post/issue processing."""
    return {"ledger_id": ledger_id, "events": signing_service_module.signing_service.events(ledger_id)}
