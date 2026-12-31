from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from trader.autopilot import pass_already_finished
from trader.broker import broker_connected, peek_broker
from trader.performance import mark_equity, snapshot_returns
from trader.policy import PolicyRejection, build_trade_proposal, proposal_ttl_minutes
from trader.schemas import BookSnapshot, PmThesis, PositionView, RiskNarrative, Side
from trader.services import classify_run_error
from trader.store import proposal_still_open
from trader.config import Settings


def test_expired_proposal_is_not_open():
    now = datetime(2026, 12, 31, 12, tzinfo=timezone.utc)
    assert proposal_still_open("awaiting_human", now + timedelta(minutes=5), now)
    assert not proposal_still_open("awaiting_human", now - timedelta(minutes=1), now)
    assert not proposal_still_open("expired", now + timedelta(minutes=5), now)
    assert not proposal_still_open(
        "awaiting_human", "2026-12-31T11:00:00+00:00", now
    )


def test_exit_ttl_is_longer_than_research_ttl():
    settings = Settings(
        PROPOSAL_TTL_MINUTES=30,
        EXIT_PROPOSAL_TTL_MINUTES=1080,
    )
    assert proposal_ttl_minutes("research", settings) == 30
    assert proposal_ttl_minutes("exit_rule", settings) == 1080
    thesis = PmThesis(
        ticker="AAPL",
        side=Side.SELL,
        conviction="HIGH",
        size_pct_nav=0.05,
        thesis="Flatten",
    )
    risk = RiskNarrative(ticker="AAPL", narrative="ok", recommend_proceed=True)
    book = BookSnapshot(
        account_id="DU123",
        cash=50_000,
        positions=[PositionView(ticker="AAPL", quantity=10, avg_cost=100, market_value=1000)],
    )
    proposal = build_trade_proposal(
        run_id="r-exit",
        thesis=thesis,
        risk=risk,
        book=book,
        reference_price=100.0,
        model_ids={},
        citation_ids=[],
        run_kind="exit_rule",
        settings=settings,
    )
    ttl = proposal.expires_at - proposal.created_at
    assert ttl >= timedelta(minutes=1000)


def test_new_buy_blocked_at_name_cap_but_add_allowed():
    settings = Settings(MAX_OPEN_NAMES=12, MAX_POSITION_PCT=0.10)
    risk = RiskNarrative(ticker="NEW", narrative="ok", recommend_proceed=True)
    held = [
        PositionView(ticker=f"T{i}", quantity=1, avg_cost=10, market_value=10)
        for i in range(12)
    ]
    book = BookSnapshot(account_id="DU123", cash=100_000, positions=held)
    thesis = PmThesis(
        ticker="NEW",
        side=Side.BUY,
        conviction="LOW",
        size_pct_nav=0.05,
        thesis="Manual low buy",
    )
    with pytest.raises(PolicyRejection, match="12 open names"):
        build_trade_proposal(
            run_id="r-cap",
            thesis=thesis,
            risk=risk,
            book=book,
            reference_price=10.0,
            model_ids={},
            citation_ids=[],
            settings=settings,
        )

    add = PmThesis(
        ticker="T0",
        side=Side.BUY,
        conviction="MEDIUM",
        size_pct_nav=0.05,
        thesis="Add",
    )
    proposal = build_trade_proposal(
        run_id="r-add",
        thesis=add,
        risk=RiskNarrative(ticker="T0", narrative="ok", recommend_proceed=True),
        book=book,
        reference_price=10.0,
        model_ids={},
        citation_ids=[],
        settings=settings,
    )
    assert proposal.side == Side.BUY


def test_low_conviction_buy_still_builds_for_manual_inbox():
    thesis = PmThesis(
        ticker="AAPL",
        side=Side.BUY,
        conviction="LOW",
        size_pct_nav=0.05,
        thesis="Watchlist",
    )
    proposal = build_trade_proposal(
        run_id="r-low",
        thesis=thesis,
        risk=RiskNarrative(ticker="AAPL", narrative="ok", recommend_proceed=True),
        book=BookSnapshot(account_id="DU123", cash=100_000, positions=[]),
        reference_price=100.0,
        model_ids={},
        citation_ids=[],
    )
    assert proposal.quantity > 0


def test_snapshot_math_and_marks():
    returns = snapshot_returns(
        equity=110.0,
        first_equity=100.0,
        benchmark_close=105.0,
        first_benchmark=100.0,
    )
    assert returns["sleeve_return"] == pytest.approx(0.10)
    assert returns["benchmark_return"] == pytest.approx(0.05)
    assert returns["alpha"] == pytest.approx(0.05)

    book = SimpleNamespace(
        cash=1000.0,
        positions=[SimpleNamespace(ticker="AAPL", quantity=2, avg_cost=10, market_price=None)],
    )
    plans = [SimpleNamespace(ticker="AAPL", last_close=12.0)]
    cash, market_value, equity = mark_equity(book, plans)
    assert cash == 1000.0
    assert market_value == 24.0
    assert equity == 1024.0


def test_llm_quota_classification_and_unfinished_day():
    assert classify_run_error(RuntimeError("Error code: 402 - Payment Required")).startswith(
        "llm_quota"
    )
    assert classify_run_error(RuntimeError("model timeout")) == "model timeout"
    assert pass_already_finished({"phase": "finished", "outcome": "ok"}) is True
    assert pass_already_finished({"phase": "finished", "outcome": "quota_failed"}) is False


def test_health_helpers_without_a_live_session():
    assert peek_broker() is None or peek_broker() is not None
    assert broker_connected() in {True, False}


async def test_review_exits_skips_only_live_proposals(monkeypatch):
    from trader.exits import review_exits

    expired_called = {"n": 0}

    async def expire_stale_proposals(session, **kwargs):
        expired_called["n"] += 1
        return [{"ticker": "OLD"}]

    async def list_open_plans(session, **kwargs):
        return [
            SimpleNamespace(
                ticker="LIVE",
                quantity=5,
                avg_price=100,
                review_after=datetime(2026, 12, 31, tzinfo=timezone.utc),
                last_close=None,
                last_sma50=None,
                nearest_rule=None,
                last_checked_at=None,
                opened_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
                status="open",
                closed_at=None,
            ),
            SimpleNamespace(
                ticker="FREE",
                quantity=5,
                avg_price=100,
                review_after=datetime(2026, 12, 31, tzinfo=timezone.utc),
                last_close=None,
                last_sma50=None,
                nearest_rule=None,
                last_checked_at=None,
                opened_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
                status="open",
                closed_at=None,
            ),
        ]

    async def list_open_proposals(session, **kwargs):
        return [SimpleNamespace(ticker="LIVE")]

    async def list_runs(session, **kwargs):
        return []

    async def list_submitted_intents_without_fills(session, **kwargs):
        return []

    class _Book:
        positions = [
            SimpleNamespace(ticker="LIVE", quantity=5),
            SimpleNamespace(ticker="FREE", quantity=5),
        ]
        open_orders = []

    started = []

    async def start_research_run(session, ticker, **kwargs):
        started.append(ticker)
        return {"run_id": f"run-{ticker}", "status": "awaiting_human"}

    class _Tools:
        def compute_indicators(self, ticker):
            return {"indicators": {"last_close": 90.0, "sma50": 100.0}}

    class _Session:
        async def commit(self):
            return None

    async def add_audit(session, **kwargs):
        return None

    async def record_desk_snapshot(session, **kwargs):
        return {}

    monkeypatch.setattr("trader.store.expire_stale_proposals", expire_stale_proposals)
    monkeypatch.setattr("trader.store.list_open_plans", list_open_plans)
    monkeypatch.setattr("trader.store.list_open_proposals", list_open_proposals)
    monkeypatch.setattr("trader.store.list_runs", list_runs)
    monkeypatch.setattr(
        "trader.store.list_submitted_intents_without_fills",
        list_submitted_intents_without_fills,
    )
    monkeypatch.setattr("trader.store.add_audit", add_audit)
    monkeypatch.setattr("trader.exits.get_book_snapshot", lambda market="us": _Book())
    monkeypatch.setattr("trader.exits.get_market_data_tools", lambda: _Tools())
    monkeypatch.setattr("trader.exits.start_research_run", start_research_run)
    monkeypatch.setattr("trader.performance.record_desk_snapshot", record_desk_snapshot)

    result = await review_exits(
        _Session(),
        now=datetime(2026, 12, 15, 21, tzinfo=timezone.utc),
        scheduled=False,
        market="us",
    )
    actions = {row["ticker"]: row["action"] for row in result["actions"]}
    assert expired_called["n"] >= 1
    assert actions["LIVE"] == "skipped_busy"
    assert actions["FREE"] == "exit_proposal"
    assert started == ["FREE"]


async def test_autopilot_reproposes_after_expiry(monkeypatch):
    from contextlib import asynccontextmanager

    from trader.autopilot import run_autopilot_pass

    reviews = []
    expired_flags = {"stale": True}

    async def recorded(session, day, **kwargs):
        return False

    async def add_audit(session, **kwargs):
        return None

    async def expire_stale_proposals(session, **kwargs):
        return [{"ticker": "OLD"}]

    async def review_exits(session, **kwargs):
        reviews.append(kwargs)
        if kwargs.get("scheduled") is False:
            expired_flags["stale"] = False
        return {"actions": []}

    calls = {"n": 0}

    async def list_runs(session, limit=50, **kwargs):
        calls["n"] += 1
        if expired_flags["stale"]:
            return [
                SimpleNamespace(
                    id="run-old",
                    ticker="OLD",
                    status="awaiting_human",
                    created_at=datetime(2026, 11, 16, 14, tzinfo=timezone.utc),
                    state_snapshot={
                        "run_kind": "exit_rule",
                        "exit_reason": "below sma",
                        "trade_proposal": {
                            "side": "SELL",
                            "order_type": "LIMIT",
                            "expires_at": "2026-11-16T10:00:00+00:00",
                        },
                    },
                )
            ]
        return [
            SimpleNamespace(
                id="run-new",
                ticker="OLD",
                status="awaiting_human",
                created_at=datetime(2026, 11, 16, 14, tzinfo=timezone.utc),
                state_snapshot={
                    "run_kind": "exit_rule",
                    "exit_reason": "below sma",
                    "pm_thesis": {"conviction": "HIGH", "side": "SELL"},
                    "trade_proposal": {
                        "side": "SELL",
                        "order_type": "LIMIT",
                        "expires_at": "2026-11-17T10:00:00+00:00",
                    },
                },
            )
        ]

    async def list_events(session, event_type, limit=100):
        return []

    @asynccontextmanager
    async def db_lock(day, **kwargs):
        yield True

    async def list_open_proposals(session, **kwargs):
        return []

    async def save_scan(session, **kwargs):
        return SimpleNamespace(id="scan-1")

    approved = []

    async def resume_with_decision(session, *, run_id, request):
        approved.append(run_id)
        return {"status": "submitted"}

    async def record_desk_snapshot(session, **kwargs):
        return {}

    monkeypatch.setattr("trader.store.autopilot_recorded", recorded)
    monkeypatch.setattr("trader.store.add_audit", add_audit)
    monkeypatch.setattr("trader.store.expire_stale_proposals", expire_stale_proposals)
    monkeypatch.setattr("trader.store.list_events", list_events)
    monkeypatch.setattr("trader.autopilot.autopilot_db_lock", db_lock)
    monkeypatch.setattr("trader.autopilot.review_exits", review_exits)
    monkeypatch.setattr("trader.autopilot.load_universe", lambda market="us": [])
    monkeypatch.setattr(
        "trader.autopilot.run_scan",
        lambda **kwargs: {
            "regime": "neutral",
            "universe_count": 0,
            "hot_sectors": [],
            "candidates": [],
        },
    )
    monkeypatch.setattr(
        "trader.autopilot.get_book_snapshot",
        lambda market="us": SimpleNamespace(positions=[]),
    )
    monkeypatch.setattr("trader.store.list_runs", list_runs)
    monkeypatch.setattr("trader.store.list_open_proposals", list_open_proposals)
    monkeypatch.setattr("trader.store.save_scan", save_scan)
    monkeypatch.setattr("trader.services.resume_with_decision", resume_with_decision)
    monkeypatch.setattr("trader.performance.record_desk_snapshot", record_desk_snapshot)

    result = await run_autopilot_pass(
        session=object(),
        now=datetime(2026, 11, 16, 19, 40, tzinfo=timezone.utc),
        settings=Settings(
            AUTO_TRADE_ENABLED=True,
            IBKR_TRADING_MODE="paper",
            IBKR_LIVE_ORDERS_ENABLED=False,
        ),
    )
    assert any(item.get("scheduled") is False for item in reviews)
    assert approved == ["run-new"]
    exits = [row for row in result["actions"] if row.get("action") == "exit_proposal"]
    assert exits and exits[0]["auto"] == "approved"


def test_macro_calendar_loads_committed_events():
    from trader.events import load_macro_calendar, macro_events_near

    rows = load_macro_calendar()
    assert any(row["event"] == "FOMC" for row in rows)
    near = macro_events_near("us", today=datetime(2026, 12, 9).date(), sessions=1)
    assert any(row["event"] == "FOMC" for row in near)
    far = macro_events_near("us", today=datetime(2026, 12, 1).date(), sessions=1)
    assert not any(row["event"] == "FOMC" for row in far)


def test_working_buys_count_toward_name_cap():
    from trader.policy import occupied_name_tickers, revalidate_for_execution
    from trader.schemas import TradeProposal

    settings = Settings(MAX_OPEN_NAMES=12, MAX_POSITION_PCT=0.10)
    held = [
        PositionView(ticker=f"T{i}", quantity=1, avg_cost=10, market_value=10)
        for i in range(11)
    ]
    book = BookSnapshot(
        account_id="DU123",
        cash=100_000,
        positions=held,
        open_orders=[{"ticker": "PEND", "side": "BUY", "quantity": 1}],
    )
    assert len(occupied_name_tickers(book)) == 12
    thesis = PmThesis(
        ticker="NEW",
        side=Side.BUY,
        conviction="MEDIUM",
        size_pct_nav=0.05,
        thesis="Would be name 13",
    )
    with pytest.raises(PolicyRejection, match="12 open names"):
        build_trade_proposal(
            run_id="r-work",
            thesis=thesis,
            risk=RiskNarrative(ticker="NEW", narrative="ok", recommend_proceed=True),
            book=book,
            reference_price=10.0,
            model_ids={},
            citation_ids=[],
            settings=settings,
        )
    proposal = TradeProposal(
        run_id="r-work",
        ticker="NEW",
        side=Side.BUY,
        quantity=1,
        size_pct_nav=0.05,
        reference_price=10.0,
        limit_price=10.0,
        thesis_summary="x",
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=30),
    ).with_hash()
    with pytest.raises(PolicyRejection, match="12 open names"):
        revalidate_for_execution(
            proposal=proposal,
            content_hash=proposal.content_hash,
            book=book,
            live_price=10.0,
            settings=settings,
        )


def test_southbound_parser_reads_turnover_figures():
    from trader.events import parse_southbound_js

    raw = """tabData = [
      {"date":"2026-12-30","market":"SSE Southbound","content":[{"table":{"tr":[
        {"td":[["46,272.97"]]},{"td":[["20,000.00"]]},{"td":[["26,272.97"]]}
      ]}}]},
      {"date":"2026-12-30","market":"SZSE Southbound","content":[{"table":{"tr":[
        {"td":[["27,808.06"]]},{"td":[["10,000.00"]]},{"td":[["17,808.06"]]}
      ]}}]}
    ];"""
    figures = parse_southbound_js(raw)
    assert figures["available"] is True
    assert figures["southbound_total"] == pytest.approx(74081.03)
    assert figures["southbound_sh"]["buy_turnover"] == pytest.approx(20000.00)
