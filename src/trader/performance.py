"""Daily sleeve equity versus SPX or HSI."""

from __future__ import annotations

import logging
from typing import Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from trader import store
from trader.db import DeskSnapshotRow
from trader.markets import parse_market
from trader.schemas import utcnow
from trader.services import get_book_snapshot
from trader.tools.market_data import get_market_data_tools

logger = logging.getLogger(__name__)

BENCHMARKS = {"us": ("^GSPC", "SPX"), "hk": ("^HSI", "HSI")}


def snapshot_returns(
    *,
    equity: float,
    first_equity: float | None,
    benchmark_close: float | None,
    first_benchmark: float | None,
) -> dict[str, float | None]:
    sleeve = None
    bench = None
    if first_equity and first_equity > 0:
        sleeve = equity / first_equity - 1.0
    if (
        benchmark_close is not None
        and first_benchmark is not None
        and first_benchmark > 0
    ):
        bench = benchmark_close / first_benchmark - 1.0
    alpha = None
    if sleeve is not None and bench is not None:
        alpha = sleeve - bench
    return {
        "sleeve_return": sleeve,
        "benchmark_return": bench,
        "alpha": alpha,
    }


def mark_equity(book, plans: list[Any] | None = None) -> tuple[float, float, float]:
    """Cash + marked longs. Prefer plan last_close, else avg cost."""
    plan_marks = {}
    for plan in plans or []:
        ticker = str(getattr(plan, "ticker", "") or "").upper()
        last = getattr(plan, "last_close", None)
        if ticker and last is not None:
            plan_marks[ticker] = float(last)
    market_value = 0.0
    for pos in getattr(book, "positions", None) or []:
        qty = float(getattr(pos, "quantity", 0) or 0)
        if qty <= 0:
            continue
        ticker = str(getattr(pos, "ticker", "") or "").upper()
        mark = plan_marks.get(ticker)
        if mark is None:
            mark = getattr(pos, "market_price", None)
        if mark is None:
            mark = getattr(pos, "avg_cost", None) or 0.0
        market_value += qty * float(mark)
    cash = float(getattr(book, "cash", 0) or 0)
    return cash, market_value, cash + market_value


def _benchmark_close(market: str) -> tuple[str, float | None]:
    symbol, label = BENCHMARKS[parse_market(market)]
    try:
        history = get_market_data_tools().get_price_history(symbol, period="5d")
        bars = history.get("bars") or []
        if bars and bars[-1].get("close") is not None:
            return label, float(bars[-1]["close"])
    except Exception as exc:  # noqa: BLE001
        logger.warning("benchmark close failed for %s: %s", symbol, exc)
    return label, None


async def list_snapshots(
    session: AsyncSession, *, market: str, limit: int = 120
) -> list[DeskSnapshotRow]:
    """Return the newest `limit` snapshots in chronological order."""
    mid = parse_market(market)
    result = await session.execute(
        select(DeskSnapshotRow)
        .where(DeskSnapshotRow.market == mid)
        .order_by(DeskSnapshotRow.as_of.desc())
        .limit(limit)
    )
    rows = list(result.scalars())
    rows.reverse()
    return rows


async def first_snapshot(
    session: AsyncSession, *, market: str
) -> DeskSnapshotRow | None:
    mid = parse_market(market)
    result = await session.execute(
        select(DeskSnapshotRow)
        .where(DeskSnapshotRow.market == mid)
        .order_by(DeskSnapshotRow.as_of.asc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def first_benchmark_snapshot(
    session: AsyncSession, *, market: str
) -> DeskSnapshotRow | None:
    mid = parse_market(market)
    result = await session.execute(
        select(DeskSnapshotRow)
        .where(
            DeskSnapshotRow.market == mid,
            DeskSnapshotRow.benchmark_close.is_not(None),
        )
        .order_by(DeskSnapshotRow.as_of.asc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def snapshot_for_day(
    session: AsyncSession, *, market: str, day: str
) -> DeskSnapshotRow | None:
    mid = parse_market(market)
    result = await session.execute(
        select(DeskSnapshotRow)
        .where(DeskSnapshotRow.market == mid)
        .order_by(DeskSnapshotRow.as_of.desc())
        .limit(8)
    )
    for row in result.scalars():
        if row.as_of and row.as_of.date().isoformat() == day:
            return row
    return None


async def record_desk_snapshot(
    session: AsyncSession,
    *,
    market: str = "us",
    book=None,
    plans: list[Any] | None = None,
) -> dict[str, Any]:
    mid = parse_market(market)
    if book is None:
        book = get_book_snapshot(mid)
    if plans is None:
        plans = await store.list_open_plans(session, market=mid)
    cash, market_value, equity = mark_equity(book, plans)
    label, close = _benchmark_close(mid)
    first = await first_snapshot(session, market=mid)
    baseline = await first_benchmark_snapshot(session, market=mid)
    first_equity = float(first.equity) if first else equity
    if baseline and baseline.benchmark_close is not None:
        first_bench = float(baseline.benchmark_close)
    else:
        first_bench = close
    returns = snapshot_returns(
        equity=equity,
        first_equity=first_equity,
        benchmark_close=close,
        first_benchmark=first_bench,
    )
    now = utcnow()
    day = now.date().isoformat()
    row = await snapshot_for_day(session, market=mid, day=day)
    if row is None:
        row = DeskSnapshotRow(
            id=str(uuid4()),
            market=mid,
            as_of=now,
        )
        session.add(row)
    row.as_of = now
    row.cash = cash
    row.market_value = market_value
    row.equity = equity
    row.benchmark_symbol = label
    row.benchmark_close = close
    row.sleeve_return = returns["sleeve_return"]
    row.benchmark_return = returns["benchmark_return"]
    row.alpha = returns["alpha"]
    row.payload = {"day": day, "names": len(getattr(book, "positions", None) or [])}
    await session.commit()
    await session.refresh(row)
    return snapshot_to_dict(row)


def snapshot_to_dict(row: DeskSnapshotRow) -> dict[str, Any]:
    return {
        "id": row.id,
        "market": row.market,
        "as_of": row.as_of,
        "cash": row.cash,
        "market_value": row.market_value,
        "equity": row.equity,
        "benchmark_symbol": row.benchmark_symbol,
        "benchmark_close": row.benchmark_close,
        "sleeve_return": row.sleeve_return,
        "benchmark_return": row.benchmark_return,
        "alpha": row.alpha,
    }
