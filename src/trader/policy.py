from __future__ import annotations

import math
from datetime import date, timedelta

from trader.config import Settings, get_settings
from trader.markets import (
    MarketId,
    lot_size_for,
    parse_market,
    round_to_lot,
    round_to_tick,
    tickers_match,
)
from trader.schemas import (
    BookSnapshot,
    PmThesis,
    PolicyCheck,
    RiskNarrative,
    Side,
    TradeProposal,
    utcnow,
)


class PolicyRejection(Exception):
    def __init__(self, reason: str, checks: list[PolicyCheck]):
        super().__init__(reason)
        self.reason = reason
        self.checks = checks


def _position_qty(
    book: BookSnapshot, ticker: str, market: MarketId | str = "us"
) -> float:
    for pos in book.positions:
        if tickers_match(pos.ticker, ticker, market):
            return float(pos.quantity)
    return 0.0


def _open_long_count(book: BookSnapshot) -> int:
    return sum(1 for pos in book.positions if float(pos.quantity or 0) > 0)


def occupied_name_tickers(book: BookSnapshot) -> set[str]:
    """Filled longs plus names with a working BUY that would open a new slot."""
    names = {
        str(pos.ticker).upper()
        for pos in book.positions
        if float(pos.quantity or 0) > 0
    }
    for order in book.open_orders or []:
        side = str(order.get("side") or "").upper()
        if side not in {"BUY", "BOT"}:
            continue
        ticker = str(order.get("ticker") or "").upper()
        if ticker:
            names.add(ticker)
    return names


def _name_cap_blocks_buy(book: BookSnapshot, ticker: str, settings: Settings) -> tuple[bool, int]:
    occupied = occupied_name_tickers(book)
    if ticker.upper() in occupied:
        return False, len(occupied)
    return len(occupied) >= settings.max_open_names, len(occupied)


def _sessions_until(target: date, today: date) -> int:
    """Weekday sessions from today until target. 0 means today."""
    if target <= today:
        return 0
    days = 0
    cursor = today
    while cursor < target:
        cursor = cursor + timedelta(days=1)
        if cursor.weekday() < 5:
            days += 1
    return days


def proposal_ttl_minutes(run_kind: str | None, settings: Settings) -> int:
    if str(run_kind or "") in {"exit_rule", "horizon_review"}:
        return max(1, int(settings.exit_proposal_ttl_minutes))
    return max(1, int(settings.proposal_ttl_minutes))


def build_trade_proposal(
    *,
    run_id: str,
    thesis: PmThesis,
    risk: RiskNarrative,
    book: BookSnapshot,
    reference_price: float,
    model_ids: dict[str, str],
    citation_ids: list[str],
    open_proposal_tickers: set[str] | None = None,
    settings: Settings | None = None,
    market: MarketId | str = "us",
    run_kind: str | None = None,
    next_earnings: date | None = None,
    override_earnings_blackout: bool = False,
) -> TradeProposal:
    settings = settings or get_settings()
    mid = parse_market(str(market))
    checks: list[PolicyCheck] = []
    ticker = thesis.ticker.upper()
    open_proposal_tickers = open_proposal_tickers or set()

    if thesis.side == Side.HOLD:
        checks.append(
            PolicyCheck(
                name="hold_no_order",
                passed=True,
                detail="PM recommended HOLD; no order will be proposed",
            )
        )
        raise PolicyRejection("HOLD — no trade proposal", checks)

    if not risk.recommend_proceed:
        checks.append(
            PolicyCheck(
                name="risk_veto",
                passed=False,
                detail="Risk narrative recommended not proceeding",
            )
        )
        raise PolicyRejection("Blocked by risk narrative", checks)

    restricted = ticker in settings.restricted_set
    checks.append(
        PolicyCheck(
            name="restricted_list",
            passed=not restricted,
            detail="Ticker is restricted" if restricted else "Not on restricted list",
        )
    )
    if restricted:
        raise PolicyRejection(f"{ticker} is restricted", checks)

    if ticker in open_proposal_tickers:
        checks.append(
            PolicyCheck(
                name="duplicate_open_proposal",
                passed=False,
                detail="An open proposal already exists for this ticker",
            )
        )
        raise PolicyRejection("Duplicate open proposal", checks)
    checks.append(
        PolicyCheck(
            name="duplicate_open_proposal",
            passed=True,
            detail="No open proposal for ticker",
        )
    )

    if thesis.side == Side.BUY:
        at_cap, open_names = _name_cap_blocks_buy(book, ticker, settings)
        checks.append(
            PolicyCheck(
                name="max_open_names",
                passed=not at_cap,
                detail=(
                    f"{open_names} names already open or working; cap is {settings.max_open_names}"
                    if at_cap
                    else f"{open_names} names open or working; cap is {settings.max_open_names}"
                ),
            )
        )
        if at_cap:
            raise PolicyRejection(
                f"Book already has {settings.max_open_names} open names", checks
            )

    blackout = int(settings.earnings_buy_blackout_sessions or 0)
    if (
        thesis.side == Side.BUY
        and blackout > 0
        and next_earnings is not None
        and not override_earnings_blackout
    ):
        sessions = _sessions_until(next_earnings, utcnow().date())
        inside = sessions <= blackout
        checks.append(
            PolicyCheck(
                name="earnings_blackout",
                passed=not inside,
                detail=(
                    f"Next earnings {next_earnings.isoformat()} is within "
                    f"{blackout} session(s)"
                    if inside
                    else f"Next earnings {next_earnings.isoformat()} is outside the "
                    f"{blackout}-session blackout"
                ),
            )
        )
        if inside:
            raise PolicyRejection(
                "New BUY blocked inside the earnings blackout", checks
            )
    elif thesis.side == Side.BUY:
        checks.append(
            PolicyCheck(
                name="earnings_blackout",
                passed=True,
                detail=(
                    "Operator override"
                    if override_earnings_blackout
                    else "No earnings date available"
                    if next_earnings is None
                    else "Earnings blackout disabled"
                ),
            )
        )

    size_pct = min(max(thesis.size_pct_nav, 0.0), settings.max_position_pct)
    clipped = size_pct < thesis.size_pct_nav
    checks.append(
        PolicyCheck(
            name="max_position_pct",
            passed=True,
            detail=(
                f"Clipped size from {thesis.size_pct_nav:.2%} to {size_pct:.2%}"
                if clipped
                else f"Size {size_pct:.2%} within max {settings.max_position_pct:.2%}"
            ),
        )
    )

    nav = book.cash + sum(
        (p.market_value or 0.0) for p in book.positions
    )
    if nav <= 0:
        nav = max(book.cash, settings.starting_cash)

    if reference_price <= 0:
        checks.append(
            PolicyCheck(
                name="reference_price",
                passed=False,
                detail="Invalid reference price",
            )
        )
        raise PolicyRejection("Invalid reference price", checks)

    target_notional = nav * size_pct
    lot = lot_size_for(ticker, mid)
    # Round down to board lot (US lot=1 → whole shares; IBKR rejects fractions).
    raw_qty = target_notional / reference_price
    quantity = round_to_lot(raw_qty, lot)
    current_qty = _position_qty(book, ticker, mid)

    if thesis.side == Side.BUY:
        # Target % of NAV can round below one board lot (common on HK).
        # Bump to a single lot when cash covers it rather than rejecting.
        if quantity <= 0:
            one_lot_cost = float(lot) * reference_price
            if one_lot_cost <= book.cash:
                quantity = float(lot)
                bumped_pct = (quantity * reference_price) / nav if nav > 0 else size_pct
                size_pct = min(1.0, bumped_pct)
                checks.append(
                    PolicyCheck(
                        name="board_lot_bump",
                        passed=True,
                        detail=(
                            f"Bumped to 1 board lot ({lot} shares); "
                            f"target ~{target_notional:.2f} was below lot "
                            f"(~{one_lot_cost:.2f} {book.currency})"
                        ),
                    )
                )
            else:
                checks.append(
                    PolicyCheck(
                        name="cash_check",
                        passed=False,
                        detail=(
                            f"One board lot ({lot} shares @ {reference_price:.2f}) "
                            f"costs ~{one_lot_cost:.2f}, "
                            f"cash={book.cash:.2f} {book.currency}"
                        ),
                    )
                )
                raise PolicyRejection("Insufficient cash", checks)

        notional = quantity * reference_price
        if notional > book.cash:
            checks.append(
                PolicyCheck(
                    name="cash_check",
                    passed=False,
                    detail=(
                        f"Need ~{notional:.2f} ({quantity} shares, lot={lot}), "
                        f"cash={book.cash:.2f} {book.currency}"
                    ),
                )
            )
            raise PolicyRejection("Insufficient cash", checks)
        checks.append(
            PolicyCheck(
                name="cash_check",
                passed=True,
                detail=(
                    f"Cash {book.cash:.2f} {book.currency} covers {quantity} shares "
                    f"(~{notional:.2f}, lot={lot})"
                ),
            )
        )
    elif thesis.side == Side.SELL:
        if current_qty <= 0:
            checks.append(
                PolicyCheck(
                    name="sell_requires_long",
                    passed=False,
                    detail="No long position to flatten",
                )
            )
            raise PolicyRejection("SELL requires an existing long position", checks)
        quantity = round_to_lot(current_qty, lot) or float(math.floor(current_qty))
        if nav > 0:
            size_pct = min(1.0, (quantity * reference_price) / nav)
        checks.append(
            PolicyCheck(
                name="sell_requires_long",
                passed=True,
                detail=f"Flattening {quantity} shares",
            )
        )

    if quantity <= 0:
        checks.append(
            PolicyCheck(
                name="quantity_positive",
                passed=False,
                detail=f"Computed lot quantity is zero (lot={lot})",
            )
        )
        raise PolicyRejection("Quantity is zero", checks)

    limit_price = round_to_tick(
        reference_price * (1.001 if thesis.side == Side.BUY else 0.999),
        mid,
    )
    expires_at = utcnow() + timedelta(
        minutes=proposal_ttl_minutes(run_kind, settings)
    )
    proposal = TradeProposal(
        run_id=run_id,
        ticker=ticker,
        market=mid,
        side=thesis.side,
        quantity=quantity,
        size_pct_nav=size_pct,
        limit_price=limit_price,
        reference_price=reference_price,
        thesis_summary=thesis.thesis,
        citation_ids=citation_ids,
        policy_checks=checks,
        model_ids=model_ids,
        expires_at=expires_at,
    )
    return proposal.with_hash()


def revalidate_for_execution(
    *,
    proposal: TradeProposal,
    content_hash: str,
    book: BookSnapshot,
    live_price: float,
    settings: Settings | None = None,
    skip_price_band: bool = False,
) -> list[PolicyCheck]:
    settings = settings or get_settings()
    checks: list[PolicyCheck] = []

    if proposal.content_hash != content_hash:
        raise PolicyRejection(
            "Content hash mismatch",
            [
                PolicyCheck(
                    name="content_hash",
                    passed=False,
                    detail="Proposal was amended; re-approval required",
                )
            ],
        )
    checks.append(
        PolicyCheck(name="content_hash", passed=True, detail="Hash matches approval")
    )

    if utcnow() > proposal.expires_at:
        raise PolicyRejection(
            "Proposal expired",
            [PolicyCheck(name="ttl", passed=False, detail="Past expires_at")],
        )
    checks.append(PolicyCheck(name="ttl", passed=True, detail="Within TTL"))

    mid = parse_market(getattr(proposal, "market", None) or "us")
    if skip_price_band:
        checks.append(
            PolicyCheck(
                name="price_band",
                passed=True,
                detail="Skipped outside regular hours; limit order will rest at IBKR",
            )
        )
    else:
        band = settings.price_band_pct
        move = abs(live_price - proposal.reference_price) / proposal.reference_price
        if move > band:
            raise PolicyRejection(
                "Price moved outside band",
                [
                    PolicyCheck(
                        name="price_band",
                        passed=False,
                        detail=(
                            f"Live {live_price:.4f} vs ref {proposal.reference_price:.4f} "
                            f"({move:.2%} > {band:.2%})"
                        ),
                    )
                ],
            )
        checks.append(
            PolicyCheck(
                name="price_band",
                passed=True,
                detail=f"Price move {move:.2%} within {band:.2%}",
            )
        )

    if proposal.ticker.upper() in settings.restricted_set:
        raise PolicyRejection(
            "Ticker restricted",
            [
                PolicyCheck(
                    name="restricted_list",
                    passed=False,
                    detail="Restricted at execution time",
                )
            ],
        )

    if proposal.side == Side.BUY:
        at_cap, open_names = _name_cap_blocks_buy(book, proposal.ticker, settings)
        if at_cap:
            raise PolicyRejection(
                f"Book already has {settings.max_open_names} open names",
                [
                    PolicyCheck(
                        name="max_open_names",
                        passed=False,
                        detail=(
                            f"{open_names} names already open or working; "
                            f"cap is {settings.max_open_names}"
                        ),
                    )
                ],
            )
        checks.append(
            PolicyCheck(
                name="max_open_names",
                passed=True,
                detail=f"{open_names} names open or working; cap is {settings.max_open_names}",
            )
        )
        notional = proposal.quantity * live_price
        if notional > book.cash:
            raise PolicyRejection(
                "Insufficient cash at execution",
                [
                    PolicyCheck(
                        name="cash_check",
                        passed=False,
                        detail=f"Need {notional:.2f}, cash={book.cash:.2f}",
                    )
                ],
            )
        checks.append(
            PolicyCheck(
                name="cash_check",
                passed=True,
                detail=f"Cash {book.cash:.2f} covers notional {notional:.2f}",
            )
        )
    elif proposal.side == Side.SELL:
        current_qty = _position_qty(book, proposal.ticker, mid)
        if current_qty <= 0:
            raise PolicyRejection(
                "SELL requires an existing long position",
                [
                    PolicyCheck(
                        name="sell_requires_long",
                        passed=False,
                        detail="No long position at execution",
                    )
                ],
            )
        if proposal.quantity > current_qty:
            raise PolicyRejection(
                "SELL quantity exceeds the live long",
                [
                    PolicyCheck(
                        name="sell_requires_long",
                        passed=False,
                        detail=(
                            f"Requested {proposal.quantity} exceeds long {current_qty}"
                        ),
                    )
                ],
            )
        checks.append(
            PolicyCheck(
                name="sell_requires_long",
                passed=True,
                detail=f"Long {current_qty} covers sell {proposal.quantity}",
            )
        )

    return checks
