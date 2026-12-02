"""Persistent snapshot storage for valve signing ledgers.

The HTTP service currently runs the same engine in a process-local thread-safe
registry; this repository is the durable adapter for multi-process deployment.
Every mutation transaction locks the ledger row with ``FOR UPDATE`` and stores
the full :meth:`ValveLedger.export_state` snapshot as JSONB, so concurrent
入账/签发 across API processes are serialized exactly like the in-process
engine lock and the effective sequence numbers stay dense.
"""
from __future__ import annotations

from typing import Any, Mapping
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb


def insert_state(
    conn,
    *,
    ledger_id: str | UUID | None = None,
    name: str | None,
    dataset_id: str | UUID | None,
    run_id: str | UUID | None,
    actor_id: str | UUID | None,
    status: str,
    seq: int,
    state: Mapping[str, Any],
):
    ledger_id = ledger_id or uuid4()
    return conn.execute(
        """INSERT INTO valve_ledgers
               (id, name, dataset_id, run_id, created_by, status, seq, state)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
           RETURNING id, status, seq, created_at, updated_at""",
        (ledger_id, name, dataset_id, run_id, actor_id, status, seq, Jsonb(dict(state))),
    ).fetchone()


def load_for_update(conn, ledger_id: str | UUID):
    """Lock the ledger row for the duration of the calling transaction."""
    return conn.execute(
        "SELECT * FROM valve_ledgers WHERE id=%s FOR UPDATE", (ledger_id,),
    ).fetchone()


def load(conn, ledger_id: str | UUID):
    return conn.execute(
        "SELECT * FROM valve_ledgers WHERE id=%s", (ledger_id,),
    ).fetchone()


def save_state(conn, ledger_id: str | UUID, *, status: str, seq: int, state: Mapping[str, Any]):
    return conn.execute(
        """UPDATE valve_ledgers
           SET status=%s, seq=%s, state=%s, updated_at=now()
           WHERE id=%s
           RETURNING id, status, seq, updated_at""",
        (status, seq, Jsonb(dict(state)), ledger_id),
    ).fetchone()


def latest(conn, limit: int, offset: int):
    return conn.execute(
        """SELECT id, name, dataset_id, run_id, created_by, status, seq, created_at, updated_at
           FROM valve_ledgers
           ORDER BY created_at DESC, id DESC
           LIMIT %s OFFSET %s""",
        (limit, offset),
    ).fetchall()
