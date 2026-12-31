from __future__ import annotations

import json
import logging
from typing import Any
from uuid import uuid4

from sqlalchemy import create_engine, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from trader.config import get_settings
from trader.db import (
    AuditRow,
    DeskSnapshotRow,
    EventCacheRow,
    FillRow,
    IntentRow,
    PositionPlanRow,
    ProposalRow,
    RunRow,
    ScanCandidateRow,
    ScanRow,
)
from trader.schemas import (
    AuditEvent,
    ExecutionIntent,
    FillRecord,
    TradeProposal,
    utcnow,
)

logger = logging.getLogger(__name__)


async def create_run(
    session: AsyncSession,
    *,
    run_id: str,
    ticker: str,
    thread_id: str,
    nodes: dict[str, Any],
    market: str = "us",
) -> RunRow:
    row = RunRow(
        id=run_id,
        ticker=ticker.upper(),
        market=market,
        status="running",
        thread_id=thread_id,
        nodes=nodes,
        state_snapshot={},
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row


async def update_run(
    session: AsyncSession,
    run_id: str,
    *,
    status: str | None = None,
    nodes: dict[str, Any] | None = None,
    state_snapshot: dict[str, Any] | None = None,
    error: str | None = None,
) -> RunRow | None:
    row = await session.get(RunRow, run_id)
    if not row:
        return None
    if status is not None:
        row.status = status
    if nodes is not None:
        row.nodes = nodes
    if state_snapshot is not None:
        row.state_snapshot = state_snapshot
    if error is not None:
        row.error = error
    row.updated_at = utcnow()
    await session.commit()
    await session.refresh(row)
    return row


async def get_run(session: AsyncSession, run_id: str) -> RunRow | None:
    return await session.get(RunRow, run_id)


async def claim_run_for_decision(session: AsyncSession, run_id: str) -> RunRow | None:
    """Atomically claim an awaiting_human run so duplicate decisions cannot race."""
    result = await session.execute(
        select(RunRow).where(RunRow.id == run_id).with_for_update()
    )
    row = result.scalar_one_or_none()
    if not row or row.status != "awaiting_human":
        return None
    row.status = "processing_decision"
    row.updated_at = utcnow()
    await session.commit()
    await session.refresh(row)
    return row


def _aware(value):
    if value is None:
        return None
    if getattr(value, "tzinfo", None) is None:
        from datetime import timezone

        return value.replace(tzinfo=timezone.utc)
    return value


def proposal_still_open(status: str | None, expires_at, now=None) -> bool:
    """True only for an unexpired awaiting_human proposal."""
    if status != "awaiting_human":
        return False
    moment = now or utcnow()
    if expires_at is None or expires_at == "":
        return True
    if isinstance(expires_at, str):
        from datetime import datetime

        text_value = expires_at.replace("Z", "+00:00")
        try:
            expires_at = datetime.fromisoformat(text_value)
        except ValueError:
            return True
    expires = _aware(expires_at)
    if expires is None:
        return True
    return expires > _aware(moment)


def expire_stale_proposals_sync(market: str | None = None) -> int:
    """Mark past-TTL inbox rows expired. Safe to call often; no-ops on DB errors."""
    settings = get_settings()
    engine = create_engine(settings.database_url_sync)
    expired = 0
    try:
        with engine.begin() as conn:
            params: dict[str, Any] = {}
            market_clause = ""
            if market:
                market_clause = " AND market = :market"
                params["market"] = market
            rows = conn.execute(
                text(
                    "SELECT id, run_id, ticker, market, payload FROM proposals "
                    "WHERE status = 'awaiting_human' AND expires_at <= NOW()"
                    + market_clause
                ),
                params,
            ).mappings()
            for row in rows:
                payload = dict(row["payload"] or {})
                payload["status"] = "expired"
                conn.execute(
                    text(
                        "UPDATE proposals SET status = 'expired', payload = CAST(:payload AS jsonb) "
                        "WHERE id = :id"
                    ),
                    {"id": row["id"], "payload": json.dumps(payload)},
                )
                conn.execute(
                    text(
                        "UPDATE runs SET status = 'expired', updated_at = NOW() "
                        "WHERE id = :run_id AND status IN "
                        "('awaiting_human', 'running', 'processing_decision')"
                    ),
                    {"run_id": row["run_id"]},
                )
                conn.execute(
                    text(
                        "INSERT INTO audit_events (id, run_id, event_type, actor, payload) "
                        "VALUES (:id, :run_id, 'proposal_expired', 'system', CAST(:payload AS jsonb))"
                    ),
                    {
                        "id": str(uuid4()),
                        "run_id": row["run_id"],
                        "payload": json.dumps(
                            {
                                "proposal_id": row["id"],
                                "ticker": row["ticker"],
                                "market": row["market"],
                            }
                        ),
                    },
                )
                expired += 1
    except Exception:  # noqa: BLE001
        logger.exception("expire_stale_proposals_sync failed")
        return 0
    finally:
        engine.dispose()
    return expired


def list_open_proposal_tickers_sync(market: str = "us") -> set[str]:
    """Sync lookup for policy_node (runs inside LangGraph worker threads)."""
    expire_stale_proposals_sync(market)
    settings = get_settings()
    engine = create_engine(settings.database_url_sync)
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT DISTINCT ticker FROM proposals "
                    "WHERE status = 'awaiting_human' AND market = :market "
                    "AND expires_at > NOW()"
                ),
                {"market": market},
            )
            return {str(r[0]).upper() for r in rows if r[0]}
    except Exception:  # noqa: BLE001
        return set()
    finally:
        engine.dispose()


async def list_runs(
    session: AsyncSession, limit: int = 50, *, market: str | None = None
) -> list[RunRow]:
    stmt = select(RunRow).order_by(RunRow.created_at.desc()).limit(limit)
    if market:
        stmt = stmt.where(RunRow.market == market)
    result = await session.execute(stmt)
    return list(result.scalars())


async def upsert_proposal(session: AsyncSession, proposal: TradeProposal) -> ProposalRow:
    existing = await session.get(ProposalRow, proposal.proposal_id)
    payload = proposal.model_dump(mode="json")
    market = getattr(proposal, "market", None) or "us"
    if existing:
        existing.status = proposal.status.value
        existing.content_hash = proposal.content_hash
        existing.payload = payload
        existing.expires_at = proposal.expires_at
        existing.market = market
        row = existing
    else:
        row = ProposalRow(
            id=proposal.proposal_id,
            run_id=proposal.run_id,
            ticker=proposal.ticker,
            market=market,
            status=proposal.status.value,
            content_hash=proposal.content_hash,
            payload=payload,
            expires_at=proposal.expires_at,
        )
        session.add(row)
    await session.commit()
    await session.refresh(row)
    return row


async def expire_stale_proposals(
    session: AsyncSession, *, market: str | None = None
) -> list[dict[str, Any]]:
    """Mark awaiting_human proposals past expires_at as expired, with their runs.

    Idempotent: already-expired rows are ignored. Safe to call from inbox,
    exit review, autopilot, and policy duplicate checks.
    """
    now = utcnow()
    stmt = select(ProposalRow).where(ProposalRow.status == "awaiting_human")
    if market:
        stmt = stmt.where(ProposalRow.market == market)
    result = await session.execute(stmt)
    expired: list[dict[str, Any]] = []
    for row in result.scalars():
        if proposal_still_open(row.status, row.expires_at, now):
            continue
        payload = dict(row.payload or {})
        payload["status"] = "expired"
        row.status = "expired"
        row.payload = payload
        run = await session.get(RunRow, row.run_id)
        if run and run.status in {"awaiting_human", "running", "processing_decision"}:
            run.status = "expired"
            run.updated_at = now
        item = {
            "proposal_id": row.id,
            "run_id": row.run_id,
            "ticker": row.ticker,
            "market": getattr(row, "market", None) or "us",
        }
        expired.append(item)
        session.add(
            AuditRow(
                id=str(uuid4()),
                run_id=row.run_id,
                event_type="proposal_expired",
                actor="system",
                payload=item,
            )
        )
    if expired:
        await session.commit()
    return expired


async def list_open_proposals(
    session: AsyncSession, *, market: str | None = None
) -> list[ProposalRow]:
    await expire_stale_proposals(session, market=market)
    now = utcnow()
    stmt = (
        select(ProposalRow)
        .where(ProposalRow.status == "awaiting_human")
        .order_by(ProposalRow.created_at.desc())
    )
    if market:
        stmt = stmt.where(ProposalRow.market == market)
    result = await session.execute(stmt)
    return [
        row
        for row in result.scalars()
        if proposal_still_open(row.status, row.expires_at, now)
    ]


async def get_proposal(session: AsyncSession, proposal_id: str) -> ProposalRow | None:
    return await session.get(ProposalRow, proposal_id)


async def save_intent(session: AsyncSession, intent: ExecutionIntent) -> IntentRow:
    row = IntentRow(
        id=intent.intent_id,
        proposal_id=intent.proposal_id,
        run_id=intent.run_id,
        approval_id=intent.approval_id,
        client_order_id=intent.client_order_id,
        payload=intent.model_dump(mode="json"),
        status="created",
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row


async def mark_intent_submitted(
    session: AsyncSession, intent_id: str, broker_order_id: str
) -> None:
    row = await session.get(IntentRow, intent_id)
    if row:
        if broker_order_id:
            row.broker_order_id = broker_order_id
        row.status = "submitted"
        await session.commit()


async def mark_intent_status(
    session: AsyncSession,
    intent_id: str,
    status: str,
    *,
    broker_order_id: str | None = None,
) -> None:
    row = await session.get(IntentRow, intent_id)
    if not row:
        return
    row.status = status
    if broker_order_id:
        row.broker_order_id = broker_order_id
    await session.commit()


async def get_fill_for_intent(session: AsyncSession, intent_id: str) -> FillRow | None:
    result = await session.execute(
        select(FillRow).where(FillRow.intent_id == intent_id).limit(1)
    )
    return result.scalar_one_or_none()


async def list_submitted_intents_without_fills(
    session: AsyncSession, *, limit: int = 200
) -> list[IntentRow]:
    """Resting intents that still need fill reconciliation.

    Includes legacy ``created`` rows from before submit_result was persisted
    on graph state (those never flipped to ``submitted``).
    """
    result = await session.execute(
        select(IntentRow)
        .outerjoin(FillRow, FillRow.intent_id == IntentRow.id)
        .where(IntentRow.status.in_(("submitted", "created")))
        .where(FillRow.id.is_(None))
        .order_by(IntentRow.created_at.asc())
        .limit(limit)
    )
    return list(result.scalars())


async def save_fill(session: AsyncSession, fill: FillRecord) -> FillRow:
    row = FillRow(
        id=fill.fill_id,
        intent_id=fill.intent_id,
        broker_order_id=fill.broker_order_id,
        ticker=fill.ticker,
        market=getattr(fill, "market", None) or "us",
        side=fill.side.value,
        quantity=fill.quantity,
        fill_price=fill.fill_price,
        account_id=fill.account_id,
        payload=fill.model_dump(mode="json"),
        filled_at=fill.filled_at,
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row


async def save_intent_and_fill(
    session: AsyncSession,
    *,
    intent: ExecutionIntent,
    fill: FillRecord,
) -> tuple[IntentRow, FillRow]:
    """Persist intent + fill in one commit so they cannot diverge."""
    intent_row = IntentRow(
        id=intent.intent_id,
        proposal_id=intent.proposal_id,
        run_id=intent.run_id,
        approval_id=intent.approval_id,
        client_order_id=intent.client_order_id,
        broker_order_id=fill.broker_order_id,
        payload=intent.model_dump(mode="json"),
        status="submitted",
    )
    fill_row = FillRow(
        id=fill.fill_id,
        intent_id=fill.intent_id,
        broker_order_id=fill.broker_order_id,
        ticker=fill.ticker,
        market=getattr(fill, "market", None) or getattr(intent, "market", None) or "us",
        side=fill.side.value,
        quantity=fill.quantity,
        fill_price=fill.fill_price,
        account_id=fill.account_id,
        payload=fill.model_dump(mode="json"),
        filled_at=fill.filled_at,
    )
    session.add(intent_row)
    session.add(fill_row)
    await session.commit()
    await session.refresh(intent_row)
    await session.refresh(fill_row)
    return intent_row, fill_row


async def list_fills(
    session: AsyncSession, limit: int = 100, *, market: str | None = None
) -> list[FillRow]:
    stmt = select(FillRow).order_by(FillRow.filled_at.desc()).limit(limit)
    if market:
        stmt = stmt.where(FillRow.market == market)
    result = await session.execute(stmt)
    return list(result.scalars())


async def add_audit(
    session: AsyncSession,
    *,
    event_type: str,
    actor: str = "system",
    run_id: str | None = None,
    payload: dict[str, Any] | None = None,
) -> AuditRow:
    event = AuditEvent(
        event_id=str(uuid4()),
        run_id=run_id,
        event_type=event_type,
        actor=actor,
        payload=payload or {},
    )
    row = AuditRow(
        id=event.event_id,
        run_id=run_id,
        event_type=event_type,
        actor=actor,
        payload=event.payload,
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row


async def save_scan(
    session: AsyncSession,
    *,
    regime: str,
    universe_count: int,
    payload: dict[str, Any],
    candidates: list[dict[str, Any]],
    market: str = "us",
) -> ScanRow:
    scan_id = str(uuid4())
    scan = ScanRow(
        id=scan_id,
        market=market,
        regime=regime,
        universe_count=universe_count,
        payload=payload,
    )
    session.add(scan)
    for candidate in candidates:
        session.add(
            ScanCandidateRow(
                id=str(uuid4()),
                scan_id=scan_id,
                ticker=candidate["ticker"],
                market=market,
                rank=int(candidate["rank"]),
                score=float(candidate["score"]),
                sector=candidate.get("sector") or "",
                name=candidate.get("name") or "",
                reason=candidate.get("reason") or "",
                signals=list(candidate.get("signals") or []),
                headlines=list(candidate.get("headlines") or []),
            )
        )
    await session.commit()
    await session.refresh(scan)
    return scan


async def latest_scan(
    session: AsyncSession,
    *,
    market: str | None = None,
) -> tuple[ScanRow, list[ScanCandidateRow]] | None:
    stmt = select(ScanRow).order_by(ScanRow.created_at.desc()).limit(1)
    if market:
        stmt = stmt.where(ScanRow.market == market)
    result = await session.execute(stmt)
    scan = result.scalar_one_or_none()
    if not scan:
        return None
    rows = await session.execute(
        select(ScanCandidateRow)
        .where(ScanCandidateRow.scan_id == scan.id)
        .order_by(ScanCandidateRow.rank)
    )
    return scan, list(rows.scalars())


async def get_open_plan(
    session: AsyncSession, ticker: str, *, market: str | None = None
) -> PositionPlanRow | None:
    stmt = (
        select(PositionPlanRow)
        .where(
            PositionPlanRow.ticker == ticker.upper(),
            PositionPlanRow.status == "open",
        )
        .order_by(PositionPlanRow.opened_at.desc())
    )
    if market:
        stmt = stmt.where(PositionPlanRow.market == market)
    result = await session.execute(stmt)
    rows = list(result.scalars())
    if not rows:
        return None
    if len(rows) > 1:
        logger.warning(
            "multiple open plans for %s; keeping newest and closing %s older",
            ticker.upper(),
            len(rows) - 1,
        )
        for older in rows[1:]:
            older.status = "closed"
            older.closed_at = utcnow()
    return rows[0]


async def list_open_plans(
    session: AsyncSession, *, market: str | None = None
) -> list[PositionPlanRow]:
    stmt = (
        select(PositionPlanRow)
        .where(PositionPlanRow.status == "open")
        .order_by(PositionPlanRow.opened_at)
    )
    if market:
        stmt = stmt.where(PositionPlanRow.market == market)
    result = await session.execute(stmt)
    return list(result.scalars())


async def exit_review_done(session: AsyncSession, day: str) -> bool:
    result = await session.execute(
        select(AuditRow)
        .where(AuditRow.event_type == "exit_review_completed")
        .order_by(AuditRow.created_at.desc())
        .limit(30)
    )
    for row in result.scalars():
        if (row.payload or {}).get("date") == day:
            return True
    return False


async def autopilot_recorded(
    session: AsyncSession, day: str, *, market: str = "us"
) -> bool:
    """True only after a pass for this market-local day has finished.

    A started row, a live-mode skip, or a crash before the finished audit
    does not block another attempt.
    """
    from trader.autopilot import pass_already_finished

    result = await session.execute(
        select(AuditRow)
        .where(AuditRow.event_type == "autopilot_completed")
        .order_by(AuditRow.created_at.desc())
        .limit(80)
    )
    for row in result.scalars():
        payload = row.payload or {}
        payload_market = payload.get("market") or "us"
        if (
            payload.get("date") == day
            and payload_market == market
            and pass_already_finished(payload)
        ):
            return True
    return False


async def list_events(
    session: AsyncSession, event_type: str, limit: int = 100
) -> list[AuditRow]:
    result = await session.execute(
        select(AuditRow)
        .where(AuditRow.event_type == event_type)
        .order_by(AuditRow.created_at.desc())
        .limit(limit)
    )
    return list(result.scalars())


async def list_audit(
    session: AsyncSession, limit: int = 200, *, market: str | None = None
) -> list[AuditRow]:
    result = await session.execute(
        select(AuditRow).order_by(AuditRow.created_at.desc()).limit(limit * 3 if market else limit)
    )
    rows = list(result.scalars())
    if not market:
        return rows[:limit]
    filtered = [
        row
        for row in rows
        if ((row.payload or {}).get("market") or "us") == market
    ]
    return filtered[:limit]
