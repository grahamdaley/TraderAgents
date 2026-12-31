"""Paper-only session pass. Scans, researches a short list, and approves immediately.

The flag is off until AUTO_TRADE_ENABLED is set, and it stays disarmed in live mode.
A finished pass is not repeated the same New York day. A pass that stops before
the finished audit, and a live-mode skip, can both be tried again that day.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from trader import store
from trader.config import Settings, get_settings
from trader.db import get_engine, get_session_factory
from trader.exits import review_exits
from trader.market_hours import market_local_day
from trader.markets import MARKETS, MarketId, get_market, parse_market
from trader.scanner import load_universe, run_scan
from trader.services import get_book_snapshot, maybe_auto_approve, start_research_run

logger = logging.getLogger(__name__)

_NY = ZoneInfo("America/New_York")
_CONVICTION_RANK = {"LOW": 0, "MEDIUM": 1, "HIGH": 2}
_LOCK_NAMESPACE = 481_516_234
_LOCK_NAMESPACE_HK = 481_516_235
_autopilot_lock = asyncio.Lock()


def pass_already_finished(payload: dict[str, Any] | None) -> bool:
    """A finished audit closes the day unless every research name failed on quota."""
    data = payload or {}
    if data.get("phase") != "finished":
        return False
    if data.get("outcome") == "quota_failed":
        return False
    return True


def autopilot_armed(settings: Settings | None = None) -> bool:
    """True only for an explicit paper flag with live orders still off."""
    settings = settings or get_settings()
    return bool(
        settings.auto_trade_enabled
        and settings.ibkr_trading_mode == "paper"
        and not settings.ibkr_live_orders_enabled
    )


def conviction_meets(conviction: str | None, minimum: str) -> bool:
    rank = _CONVICTION_RANK.get(str(conviction or "").upper())
    floor = _CONVICTION_RANK.get(str(minimum or "").upper())
    if rank is None or floor is None:
        return False
    return rank >= floor


def approval_skip_reason(
    *,
    state: dict[str, Any],
    buys_used: int,
    settings: Settings,
) -> str | None:
    """None means the awaiting proposal may be approved. Otherwise a skip reason."""
    if not autopilot_armed(settings):
        return "not_armed"
    thesis = (state or {}).get("pm_thesis") or {}
    proposal = (state or {}).get("trade_proposal") or {}
    side = str(proposal.get("side") or "").upper()
    order_type = str(proposal.get("order_type") or "").upper()
    if order_type != "LIMIT":
        return "not_limit"
    if side not in {"BUY", "SELL"}:
        return "side"
    if not conviction_meets(thesis.get("conviction"), settings.auto_min_conviction):
        return "conviction"
    if side == "BUY" and buys_used >= settings.auto_max_new_buys:
        return "buy_cap"
    return None


def select_research_names(
    candidates: list[dict[str, Any]],
    *,
    limit: int,
    held: set[str],
    blocked: set[str],
    restricted: set[str],
) -> list[dict[str, Any]]:
    """Rank order, at most one name per sector, skipping longs and names already in play."""
    if limit <= 0:
        return []
    ordered = sorted(
        candidates,
        key=lambda row: int(row.get("rank") or 10**6),
    )
    chosen: list[dict[str, Any]] = []
    sectors: set[str] = set()
    for row in ordered:
        ticker = str(row.get("ticker") or "").upper()
        if not ticker:
            continue
        if ticker in held or ticker in blocked or ticker in restricted:
            continue
        sector = str(row.get("sector") or "").strip().upper()
        # Missing sectors must not share one bucket, or the short list collapses.
        if sector and sector in sectors:
            continue
        chosen.append(row)
        if sector:
            sectors.add(sector)
        if len(chosen) >= limit:
            break
    return chosen


def _as_ny(now: datetime) -> datetime:
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    return now.astimezone(_NY)


def _as_market(now: datetime, market: MarketId | str) -> datetime:
    spec = get_market(market)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    return now.astimezone(spec.timezone)


def slot_on(
    now: datetime, minutes_after_open: int, *, market: MarketId | str = "us"
) -> datetime:
    local = _as_market(now, market)
    open_at = local.replace(hour=9, minute=30, second=0, microsecond=0)
    return open_at + timedelta(minutes=max(0, int(minutes_after_open)))


def autopilot_window_open(
    now: datetime, minutes_after_open: int, *, market: MarketId | str = "us"
) -> bool:
    local = _as_market(now, market)
    if local.weekday() >= 5:
        return False
    return local >= slot_on(local, minutes_after_open, market=market)


def next_autopilot_at(
    now: datetime, minutes_after_open: int, *, market: MarketId | str = "us"
) -> datetime:
    """Next weekday slot strictly after `now` once today's slot has passed."""
    local = _as_market(now, market)
    slot = slot_on(local, minutes_after_open, market=market)
    if local < slot and slot.weekday() < 5:
        return slot
    day = local + timedelta(days=1)
    slot = slot_on(day, minutes_after_open, market=market)
    while slot.weekday() >= 5:
        day = day + timedelta(days=1)
        slot = slot_on(day, minutes_after_open, market=market)
    return slot


def _ny_day(now: datetime) -> str:
    return _as_ny(now).date().isoformat()


def _market_day(now: datetime, market: MarketId | str) -> str:
    return market_local_day(market, now)


def _lock_namespace(market: MarketId | str) -> int:
    return _LOCK_NAMESPACE_HK if parse_market(str(market)) == "hk" else _LOCK_NAMESPACE


def _hold_tickers(runs: list[Any]) -> set[str]:
    found: set[str] = set()
    for run in runs:
        thesis = (getattr(run, "state_snapshot", None) or {}).get("pm_thesis") or {}
        if thesis.get("side") == "HOLD":
            found.add(str(run.ticker).upper())
    return found


def is_exit_rule_state(state: dict[str, Any] | None) -> bool:
    state = state or {}
    if str(state.get("run_kind") or "") == "horizon_review":
        return False
    if str(state.get("run_kind") or "") == "exit_rule":
        return True
    return bool(state.get("exit_reason"))


def proposal_expired(proposal: dict[str, Any] | None, now: datetime) -> bool:
    raw = (proposal or {}).get("expires_at")
    if not raw:
        return False
    if isinstance(raw, datetime):
        expires = raw
    else:
        text_value = str(raw).replace("Z", "+00:00")
        expires = datetime.fromisoformat(text_value)
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    moment = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    return moment > expires


def _ran_today(runs: list[Any], day: str, *, market: MarketId | str = "us") -> set[str]:
    found: set[str] = set()
    for run in runs:
        created = getattr(run, "created_at", None)
        if created is None:
            continue
        if _market_day(created, market) == day:
            found.add(str(run.ticker).upper())
    return found


@asynccontextmanager
async def autopilot_db_lock(day: str, *, market: MarketId | str = "us"):
    """Hold a Postgres advisory lock for this market-local day.

    The lock sits on its own connection, so commits inside the pass do not
    release it. A second process gets False until this one unlocks or dies.
    """
    key = int(day.replace("-", ""))
    namespace = _lock_namespace(market)
    engine = get_engine()
    async with engine.connect() as conn:
        locked = await conn.scalar(
            text("SELECT pg_try_advisory_lock(:k1, :k2)"),
            {"k1": namespace, "k2": key},
        )
        await conn.commit()
        try:
            yield bool(locked)
        finally:
            if locked:
                await conn.execute(
                    text("SELECT pg_advisory_unlock(:k1, :k2)"),
                    {"k1": namespace, "k2": key},
                )
                await conn.commit()


async def _buys_already_used(
    session: AsyncSession, day: str, *, market: MarketId | str = "us"
) -> int:
    """Buy approvals already recorded today, so a retry does not raise the cap."""
    count = 0
    for row in await store.list_events(session, "auto_decision", limit=100):
        created = row.created_at
        if created is None or _market_day(created, market) != day:
            continue
        payload = row.payload or {}
        if (payload.get("market") or "us") != parse_market(str(market)):
            continue
        if not str(payload.get("action") or "").startswith("approve"):
            continue
        if str(payload.get("side") or "").upper() == "BUY":
            count += 1
    return count


async def _approve_waiting(
    session: AsyncSession,
    *,
    run_id: str | None,
    state: dict[str, Any],
    buys_used: int,
    settings: Settings,
) -> dict[str, Any]:
    if not run_id:
        return {"approved": False, "reason": "missing_run", "buys_used": buys_used}
    return await maybe_auto_approve(
        session,
        run_id=run_id,
        state=state,
        buys_used=buys_used,
        settings=settings,
    )


async def run_autopilot_pass(
    session: AsyncSession,
    *,
    now: datetime | None = None,
    settings: Settings | None = None,
    market: MarketId | str = "us",
) -> dict[str, Any]:
    """One market session: exits, scan, research, immediate approve.

    The finished audit is written only after the attempt ends. A crash before
    that, or a live-mode skip, leaves the day open for another try.
    """
    mid = parse_market(str(market))
    async with _autopilot_lock:
        moment = now or datetime.now(UTC)
        settings = settings or get_settings()
        day = _market_day(moment, mid)
        if await store.autopilot_recorded(session, day, market=mid):
            return {
                "skipped": True,
                "date": day,
                "market": mid,
                "reason": "already_ran",
                "actions": [],
            }

        if not settings.auto_trade_enabled:
            return {
                "skipped": True,
                "date": day,
                "market": mid,
                "reason": "disabled",
                "actions": [],
            }

        if not autopilot_armed(settings):
            await store.add_audit(
                session,
                event_type="autopilot_skipped",
                actor="autopilot",
                payload={
                    "date": day,
                    "market": mid,
                    "reason": "refused unless paper mode with live orders disabled",
                    "trading_mode": settings.ibkr_trading_mode,
                    "live_orders_enabled": settings.ibkr_live_orders_enabled,
                },
            )
            return {
                "skipped": True,
                "date": day,
                "market": mid,
                "reason": "not_armed",
                "actions": [],
            }

        async with autopilot_db_lock(day, market=mid) as locked:
            if not locked:
                return {
                    "skipped": True,
                    "date": day,
                    "market": mid,
                    "reason": "in_progress",
                    "actions": [],
                }
            if await store.autopilot_recorded(session, day, market=mid):
                return {
                    "skipped": True,
                    "date": day,
                    "market": mid,
                    "reason": "already_ran",
                    "actions": [],
                }

            return await _run_locked_pass(
                session, moment=moment, day=day, settings=settings, market=mid
            )


async def _run_locked_pass(
    session: AsyncSession,
    *,
    moment: datetime,
    day: str,
    settings: Settings,
    market: MarketId = "us",
) -> dict[str, Any]:
    actions: list[dict[str, Any]] = []
    buys_used = await _buys_already_used(session, day, market=market)
    error: str | None = None
    try:
        expired = await store.expire_stale_proposals(session, market=market)
        if expired:
            actions.append(
                {
                    "action": "expire_stale",
                    "market": market,
                    "count": len(expired),
                }
            )
        await review_exits(
            session,
            now=moment,
            scheduled=True,
            include_horizon=False,
            market=market,
        )
        waiting = await store.list_runs(session, limit=200, market=market)
        stale_exits = False
        for run in waiting:
            if getattr(run, "status", None) != "awaiting_human":
                continue
            state = getattr(run, "state_snapshot", None) or {}
            if not is_exit_rule_state(state):
                continue
            proposal = state.get("trade_proposal") or {}
            if proposal_expired(proposal, moment):
                stale_exits = True
                break
        if stale_exits:
            await store.expire_stale_proposals(session, market=market)
            await review_exits(
                session,
                now=moment,
                scheduled=False,
                include_horizon=False,
                market=market,
            )
            waiting = await store.list_runs(session, limit=200, market=market)
        for run in waiting:
            if getattr(run, "status", None) != "awaiting_human":
                continue
            state = getattr(run, "state_snapshot", None) or {}
            if not is_exit_rule_state(state):
                continue
            proposal = state.get("trade_proposal") or {}
            entry = {
                "ticker": getattr(run, "ticker", ""),
                "market": market,
                "action": "exit_proposal",
                "run_id": getattr(run, "id", None),
                "status": "awaiting_human",
            }
            if proposal_expired(proposal, moment):
                actions.append({**entry, "auto": "expired"})
                continue
            try:
                decision = await _approve_waiting(
                    session,
                    run_id=getattr(run, "id", None),
                    state=state,
                    buys_used=buys_used,
                    settings=settings,
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("autopilot exit approve failed")
                actions.append({**entry, "auto": "error", "error": str(exc)})
                continue
            buys_used = int(decision["buys_used"])
            actions.append(
                {
                    **entry,
                    "auto": decision["reason"],
                    "final_status": decision.get("status"),
                }
            )

        held: set[str] = set()
        occupied: set[str] = set()
        try:
            book = await asyncio.to_thread(get_book_snapshot, market)
            held = {
                p.ticker.upper()
                for p in book.positions
                if getattr(p, "quantity", 0) > 0
            }
            from trader.policy import occupied_name_tickers

            occupied = occupied_name_tickers(book)
        except Exception as exc:  # noqa: BLE001
            logger.warning("autopilot scan continuing without book: %s", exc)
            actions.append({"action": "book_unavailable", "error": str(exc)})

        recent = await store.list_runs(session, limit=200, market=market)
        universe = load_universe(market=market)
        result = await asyncio.to_thread(
            run_scan,
            market=market,
            universe=universe,
            held_tickers=held,
            hold_tickers=_hold_tickers(recent),
        )
        scan = await store.save_scan(
            session,
            regime=result["regime"],
            universe_count=result["universe_count"],
            payload={"hot_sectors": result.get("hot_sectors") or [], "market": market},
            candidates=result["candidates"],
            market=market,
        )
        actions.append(
            {
                "action": "scan",
                "market": market,
                "scan_id": scan.id,
                "candidates": len(result["candidates"]),
            }
        )

        open_rows = await store.list_open_proposals(session, market=market)
        blocked = {row.ticker.upper() for row in open_rows}
        blocked |= _ran_today(recent, day, market=market)
        research_limit = settings.auto_research_top_n
        occupied_count = len(occupied or held)
        if occupied_count >= settings.max_open_names:
            research_limit = 0
            actions.append(
                {
                    "action": "book_cap",
                    "market": market,
                    "open_names": occupied_count,
                    "cap": settings.max_open_names,
                }
            )
        chosen = select_research_names(
            result["candidates"],
            limit=research_limit,
            held=held,
            blocked=blocked,
            restricted=settings.restricted_set,
        )
        for row in chosen:
            ticker = str(row["ticker"]).upper()
            try:
                started = await start_research_run(session, ticker, market=market)
            except Exception as exc:  # noqa: BLE001
                logger.exception("autopilot research failed for %s", ticker)
                from trader.services import classify_run_error

                classified = classify_run_error(exc)
                actions.append(
                    {
                        "ticker": ticker,
                        "market": market,
                        "action": "research_error",
                        "error": classified,
                    }
                )
                continue
            entry = {
                "ticker": ticker,
                "market": market,
                "action": "research",
                "run_id": started.get("run_id"),
                "status": started.get("status"),
            }
            if started.get("status") == "awaiting_human":
                try:
                    decision = await _approve_waiting(
                        session,
                        run_id=started.get("run_id"),
                        state=started.get("state") or {},
                        buys_used=buys_used,
                        settings=settings,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.exception("autopilot approve failed for %s", ticker)
                    entry["auto"] = "error"
                    entry["error"] = str(exc)
                else:
                    buys_used = int(decision["buys_used"])
                    entry["auto"] = decision["reason"]
                    entry["final_status"] = decision.get("status")
            else:
                entry["auto"] = "no_proposal"
            actions.append(entry)
    except Exception as exc:  # noqa: BLE001
        logger.exception("autopilot pass failed")
        error = str(exc)

    research_rows = [
        row
        for row in actions
        if row.get("action") in {"research", "research_error"}
    ]
    quota_rows = [
        row
        for row in research_rows
        if str(row.get("error") or "").startswith("llm_quota")
        or str(row.get("status") or "") == "failed"
        and "llm_quota" in str(row.get("error") or "")
    ]
    outcome = "ok"
    if research_rows and len(quota_rows) == len(research_rows):
        outcome = "quota_failed"
    await store.add_audit(
        session,
        event_type="autopilot_completed",
        actor="autopilot",
        payload={
            "date": day,
            "market": market,
            "phase": "finished",
            "outcome": outcome,
            "actions": actions,
            "buys": buys_used,
            "error": error,
        },
    )
    try:
        from trader.performance import record_desk_snapshot

        await record_desk_snapshot(session, market=market)
    except Exception:
        logger.exception("autopilot snapshot failed for %s", market)
    return {
        "skipped": False,
        "date": day,
        "market": market,
        "reason": "quota_failed" if outcome == "quota_failed" else "finished",
        "actions": actions,
        "error": error,
        "outcome": outcome,
    }


async def autopilot_loop() -> None:
    """Weekday pass after each market open. A finished pass is not repeated that day."""
    while True:
        try:
            settings = get_settings()
            now = datetime.now(UTC)
            minutes = settings.auto_trade_minutes_after_open
            due: list[MarketId] = [
                mid
                for mid in MARKETS
                if autopilot_window_open(now, minutes, market=mid)
            ]
            if due:
                factory = get_session_factory()
                any_in_progress = False
                any_quota_retry = False
                async with factory() as session:
                    for mid in due:
                        result = await run_autopilot_pass(
                            session, now=now, settings=settings, market=mid
                        )
                        if result.get("reason") == "in_progress":
                            any_in_progress = True
                        if result.get("reason") == "quota_failed":
                            any_quota_retry = True
                if any_in_progress or any_quota_retry:
                    delay = 30.0
                else:
                    next_slots = [
                        next_autopilot_at(datetime.now(UTC), minutes, market=mid)
                        for mid in MARKETS
                    ]
                    delay = max(
                        60.0,
                        (min(next_slots) - datetime.now(UTC)).total_seconds(),
                    )
            else:
                next_slots = [
                    next_autopilot_at(now, minutes, market=mid) for mid in MARKETS
                ]
                delay = max(1.0, (min(next_slots) - now).total_seconds())
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("autopilot loop failed")
            await asyncio.sleep(60)
