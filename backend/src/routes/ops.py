from typing import Annotated

from fastapi import APIRouter, Depends, Query

from src.cache import client
from src.database import pool
from src.domain import contract, decision
from src.enums import Role
from src.models import audit
from src.principal import require


router = APIRouter(tags=["Operations"])


@router.get("/healthz")
def health():
    with pool.connection() as conn:
        conn.execute("SELECT 1").fetchone()
    client.ping()
    return {"status": "healthy", "project": contract.SLUG, "postgres": "ready", "redis": "ready"}


@router.get("/api/workflow")
def workflow():
    return {
        "project": contract.SLUG, "title": contract.TITLE, "method": contract.METHOD,
        "team": contract.TEAM, "workflow": contract.WORKFLOW, "downstream": contract.DOWNSTREAM,
        "resource": f"/api/{contract.RESOURCE}", "sample_file": contract.SAMPLE_FILE,
        "observation": contract.Observation.model_json_schema(),
        "parameters": contract.Parameters.model_json_schema(),
        "handoff_rule": decision.RULE,
        "signing": {
            "resource": "/api/valve-ledgers",
            "rules": (
                "Hold-out calibration maps screening scores to probabilities; their sum "
                "estimates the leaky branch count. Valve zones are issued in batches with "
                "frozen probabilities. Late spot-check estimates are posted to the ledger "
                "and rebalance unsigned lines only so the whole-batch sum matches; the "
                "vector stays isotone in score with equal scores equal. An unreachable "
                "target halts issuance until a corrected estimate recomputes. Concurrent "
                "post/issue operations are ordered by effective sequence and old batches "
                "remain readable."
            ),
            "endpoints": [
                "POST /api/valve-ledgers",
                "GET /api/valve-ledgers",
                "GET /api/valve-ledgers/{ledger_id}",
                "POST /api/valve-ledgers/{ledger_id}/estimates",
                "POST /api/valve-ledgers/{ledger_id}/issues",
                "POST /api/valve-ledgers/{ledger_id}/recompute",
                "GET /api/valve-ledgers/{ledger_id}/issues",
                "GET /api/valve-ledgers/{ledger_id}/issues/{batch_id}",
                "GET /api/valve-ledgers/{ledger_id}/events",
            ],
        },
    }


@router.get("/api/audit")
def recent_audit(
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    _user=Depends(require(Role.REVIEWER)),
):
    with pool.connection() as conn:
        return audit.recent(conn, limit)
