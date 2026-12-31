"""Event and positioning adapters. Missing data abstains; it does not block a trade."""

from __future__ import annotations

import csv
import json
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx
import yfinance as yf
from sqlalchemy import create_engine, text

from trader.config import CONFIG_DIR, get_settings
from trader.markets import parse_market
from trader.scanner import earnings_dates_from_frame
from trader.schemas import Citation, utcnow

logger = logging.getLogger(__name__)

CACHE_TTL = timedelta(hours=6)
_MACRO_PATH = CONFIG_DIR / "macro-calendar.csv"


def _cache_id(kind: str, market: str, ticker: str = "") -> str:
    return f"{kind}:{market}:{ticker.upper()}"


def _read_cache(kind: str, market: str, ticker: str = "") -> dict[str, Any] | None:
    settings = get_settings()
    engine = create_engine(settings.database_url_sync)
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT payload, fetched_at FROM event_cache WHERE id = :id"
                ),
                {"id": _cache_id(kind, market, ticker)},
            ).mappings().first()
        if not row:
            return None
        fetched = row["fetched_at"]
        if fetched is None:
            return None
        if getattr(fetched, "tzinfo", None) is None:
            fetched = fetched.replace(tzinfo=timezone.utc)
        if utcnow() - fetched > CACHE_TTL:
            return None
        payload = row["payload"] or {}
        return dict(payload) if isinstance(payload, dict) else None
    except Exception:  # noqa: BLE001
        return None
    finally:
        engine.dispose()


def _write_cache(
    kind: str, market: str, payload: dict[str, Any], ticker: str = ""
) -> None:
    settings = get_settings()
    engine = create_engine(settings.database_url_sync)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO event_cache (id, kind, market, ticker, payload, fetched_at)
                    VALUES (:id, :kind, :market, :ticker, CAST(:payload AS jsonb), NOW())
                    ON CONFLICT (id) DO UPDATE SET
                        payload = EXCLUDED.payload,
                        fetched_at = EXCLUDED.fetched_at
                    """
                ),
                {
                    "id": _cache_id(kind, market, ticker),
                    "kind": kind,
                    "market": market,
                    "ticker": ticker.upper(),
                    "payload": json.dumps(payload, default=str),
                },
            )
    except Exception:  # noqa: BLE001
        logger.debug("event cache write skipped", exc_info=True)
    finally:
        engine.dispose()


def _cached(kind: str, market: str, loader, ticker: str = "") -> dict[str, Any]:
    cached = _read_cache(kind, market, ticker)
    if cached is not None:
        cached["cached"] = True
        return cached
    try:
        payload = loader()
    except Exception as exc:  # noqa: BLE001
        logger.warning("%s fetch failed for %s %s: %s", kind, market, ticker, exc)
        payload = {"available": False, "error": str(exc), "transient": True}
    payload.setdefault("available", True)
    # Do not freeze a transient miss for the full TTL; the next call should retry.
    if not payload.get("error") and not payload.get("transient"):
        _write_cache(kind, market, payload, ticker)
    payload["cached"] = False
    return payload


def load_macro_calendar() -> list[dict[str, str]]:
    if not _MACRO_PATH.exists():
        return []
    rows: list[dict[str, str]] = []
    with _MACRO_PATH.open(newline="") as handle:
        for record in csv.DictReader(handle):
            day = str(record.get("date") or "").strip()
            event = str(record.get("event") or "").strip()
            market = str(record.get("market") or "us").strip().lower() or "us"
            if day and event:
                rows.append({"date": day, "event": event, "market": market})
    return rows


def _weekday_sessions_apart(left: date, right: date) -> int:
    if left == right:
        return 0
    start, end = (left, right) if left < right else (right, left)
    sessions = 0
    cursor = start
    while cursor < end:
        cursor = cursor + timedelta(days=1)
        if cursor.weekday() < 5:
            sessions += 1
    return sessions


def macro_events_near(
    market: str = "us", *, today: date | None = None, sessions: int = 1
) -> list[dict[str, str]]:
    mid = parse_market(str(market))
    today = today or utcnow().date()
    found: list[dict[str, str]] = []
    window = max(0, int(sessions))
    for row in load_macro_calendar():
        if row["market"] not in {mid, "both", "us"} and mid == "hk":
            # HK desk still cares about US FOMC/CPI dates tagged us or both.
            if row["market"] != "us":
                continue
        elif row["market"] not in {mid, "both", "us"}:
            continue
        try:
            event_day = date.fromisoformat(row["date"])
        except ValueError:
            continue
        if _weekday_sessions_apart(today, event_day) <= window:
            found.append(row)
    return found


def event_within_sessions(
    market: str = "us", *, today: date | None = None, sessions: int = 1
) -> bool:
    return bool(macro_events_near(market, today=today, sessions=sessions))


def _parse_earnings_day(payload: dict[str, Any] | None) -> date | None:
    raw = (payload or {}).get("next_earnings")
    if not raw:
        return None
    try:
        return date.fromisoformat(str(raw)[:10])
    except ValueError:
        return None


def next_earnings_date(ticker: str, *, market: str = "us") -> date | None:
    return _parse_earnings_day(earnings_snapshot(ticker, market=market))


def cached_next_earnings_date(ticker: str, *, market: str = "us") -> date | None:
    """Inbox helper: never hits Yahoo on a cache miss."""
    mid = parse_market(str(market))
    cached = _read_cache("earnings", mid, ticker.upper())
    return _parse_earnings_day(cached)


def earnings_snapshot(ticker: str, *, market: str = "us") -> dict[str, Any]:
    mid = parse_market(str(market))
    t = ticker.upper()

    def loader() -> dict[str, Any]:
        dates = earnings_dates_from_frame(yf.Ticker(t).earnings_dates)
        today = utcnow().date()
        upcoming = sorted(day for day in dates if day >= today)
        past = sorted((day for day in dates if day < today), reverse=True)
        return {
            "available": bool(dates),
            "ticker": t,
            "next_earnings": upcoming[0].isoformat() if upcoming else None,
            "last_earnings": past[0].isoformat() if past else None,
            "citation": Citation(
                source_id=f"yf-earnings-{t}",
                label=f"Yahoo Finance earnings dates for {t}",
                as_of=datetime.now(timezone.utc),
            ).model_dump(mode="json"),
        }

    return _cached("earnings", mid, loader, t)


def short_interest_snapshot(ticker: str, *, market: str = "us") -> dict[str, Any]:
    mid = parse_market(str(market))
    t = ticker.upper()

    def loader() -> dict[str, Any]:
        if mid != "us":
            return {
                "available": False,
                "reason": "No reliable public HK short-interest series",
            }
        info = yf.Ticker(t).info or {}
        short_pct = info.get("shortPercentOfFloat")
        shares_short = info.get("sharesShort")
        if short_pct is None and shares_short is None:
            return {"available": False, "reason": "Yahoo short interest unavailable"}
        return {
            "available": True,
            "short_percent_of_float": short_pct,
            "shares_short": shares_short,
            "citation": Citation(
                source_id=f"yf-short-{t}",
                label=f"Yahoo Finance short interest for {t}",
                as_of=datetime.now(timezone.utc),
            ).model_dump(mode="json"),
        }

    return _cached("short_interest", mid, loader, t)


def options_iv_snapshot(ticker: str, *, market: str = "us") -> dict[str, Any]:
    mid = parse_market(str(market))
    t = ticker.upper()

    def loader() -> dict[str, Any]:
        stock = yf.Ticker(t)
        expiries = list(getattr(stock, "options", None) or [])
        if not expiries:
            return {"available": False, "reason": "No listed option chain"}
        chain = stock.option_chain(expiries[0])
        calls = chain.calls
        if calls is None or calls.empty:
            return {"available": False, "reason": "Empty call chain"}
        hist = stock.history(period="5d")
        spot = float(hist["Close"].iloc[-1]) if hist is not None and not hist.empty else None
        if spot is None:
            return {"available": False, "reason": "No spot for ATM IV"}
        idx = (calls["strike"] - spot).abs().idxmin()
        row = calls.loc[idx]
        iv = row.get("impliedVolatility")
        return {
            "available": iv is not None,
            "expiry": expiries[0],
            "atm_strike": float(row.get("strike")),
            "atm_iv": float(iv) if iv is not None else None,
            "citation": Citation(
                source_id=f"yf-iv-{t}",
                label=f"Yahoo Finance ATM implied vol for {t}",
                as_of=datetime.now(timezone.utc),
            ).model_dump(mode="json"),
        }

    return _cached("options_iv", mid, loader, t)


def _hkex_stock_id(ticker: str) -> str:
    code = ticker.upper().replace(".HK", "").strip()
    if not code:
        return ""
    padded = code.zfill(5) if code.isdigit() else code
    url = "https://www1.hkexnews.hk/search/prefix.do"
    params = {
        "callback": "callback",
        "lang": "EN",
        "type": "A",
        "name": padded,
        "market": "SEHK",
    }
    with httpx.Client(timeout=8.0, follow_redirects=True) as client:
        response = client.get(url, params=params)
        response.raise_for_status()
        text_body = response.text.strip()
    if text_body.startswith("callback(") and text_body.endswith(");"):
        text_body = text_body[len("callback(") : -2]
    elif text_body.startswith("callback(") and text_body.endswith(")"):
        text_body = text_body[len("callback(") : -1]
    payload = json.loads(text_body)
    for item in payload.get("stockInfo") or []:
        if str(item.get("code") or "").lstrip("0") == code.lstrip("0") or str(
            item.get("code") or ""
        ) == padded:
            stock_id = item.get("stockId")
            if stock_id is not None:
                return str(stock_id)
    rows = payload.get("stockInfo") or []
    if rows and rows[0].get("stockId") is not None:
        return str(rows[0]["stockId"])
    return ""


def _hkex_result_rows(payload: dict[str, Any]) -> list[Any]:
    rows = payload.get("result") or payload.get("newsInfoLst") or []
    if isinstance(rows, str):
        try:
            rows = json.loads(rows)
        except json.JSONDecodeError:
            return []
    return rows if isinstance(rows, list) else []


def hkex_headlines(ticker: str | None = None, *, limit: int = 8) -> dict[str, Any]:
    t = (ticker or "").upper()

    def loader() -> dict[str, Any]:
        stock_id = _hkex_stock_id(t) if t else ""
        if t and not stock_id:
            return {
                "available": False,
                "headlines": [],
                "reason": f"HKEX stockId lookup failed for {t}",
                "transient": True,
            }
        url = "https://www1.hkexnews.hk/search/titleSearchServlet.do"
        params = {
            "sortDir": "0",
            "sortByOptions": "DateTime",
            "category": "0",
            "market": "SEHK",
            "stockId": stock_id,
            "documentType": "-1",
            "fromDate": (utcnow().date() - timedelta(days=7)).strftime("%Y%m%d"),
            "toDate": utcnow().date().strftime("%Y%m%d"),
            "title": "",
            "searchType": "0",
            "t1code": "-2",
            "t2Gcode": "-2",
            "t2code": "-2",
            "rowRange": str(limit),
            "lang": "E",
        }
        with httpx.Client(timeout=8.0, follow_redirects=True) as client:
            response = client.get(url, params=params)
            response.raise_for_status()
            payload = response.json()
        titles = []
        for item in _hkex_result_rows(payload)[:limit]:
            if not isinstance(item, dict):
                continue
            title = (
                item.get("title")
                or item.get("TITLE")
                or item.get("headline")
                or item.get("SHORT_TEXT")
            )
            if title:
                titles.append(str(title).replace("<br/>", " ").strip())
        if not titles:
            return {
                "available": False,
                "headlines": [],
                "reason": "HKEX search returned no parseable titles",
            }
        return {
            "available": True,
            "headlines": titles,
            "citation": Citation(
                source_id=f"hkex-news-{t or 'market'}",
                label="HKEX news titles",
                as_of=datetime.now(timezone.utc),
            ).model_dump(mode="json"),
        }

    return _cached("hkex_news", "hk", loader, t)


def china_policy_headlines(*, limit: int = 6) -> dict[str, Any]:
    def loader() -> dict[str, Any]:
        headlines: list[str] = []
        try:
            news = yf.Ticker("^HSI").news or []
        except Exception:  # noqa: BLE001
            news = []
        for item in news:
            content = item.get("content") if isinstance(item.get("content"), dict) else {}
            title = item.get("title") or content.get("title") or ""
            if title:
                headlines.append(str(title))
            if len(headlines) >= limit:
                break
        hkex = hkex_headlines(limit=limit)
        for title in hkex.get("headlines") or []:
            if title not in headlines:
                headlines.append(title)
            if len(headlines) >= limit:
                break
        return {
            "available": bool(headlines),
            "headlines": headlines[:limit],
            "citation": Citation(
                source_id="china-hk-policy-headlines",
                label="China/HK policy headlines (Yahoo HSI + HKEX)",
                as_of=datetime.now(timezone.utc),
            ).model_dump(mode="json"),
        }

    return _cached("china_policy", "hk", loader)


def southbound_snapshot() -> dict[str, Any]:
    def loader() -> dict[str, Any]:
        url = (
            "https://www.hkex.com.hk/eng/csm/DailyStat/data_tab_daily_"
            f"{utcnow().strftime('%Y%m%d')}e.js"
        )
        with httpx.Client(timeout=8.0, follow_redirects=True) as client:
            response = client.get(url)
            if response.status_code >= 400:
                # Try previous weekday file.
                prior = utcnow().date() - timedelta(days=1)
                url = (
                    "https://www.hkex.com.hk/eng/csm/DailyStat/data_tab_daily_"
                    f"{prior.strftime('%Y%m%d')}e.js"
                )
                response = client.get(url)
            response.raise_for_status()
            text_body = response.text
        figures = parse_southbound_js(text_body)
        figures["citation"] = Citation(
            source_id="hkex-southbound",
            label="HKEX Stock Connect daily statistics",
            as_of=datetime.now(timezone.utc),
        ).model_dump(mode="json")
        return figures

    return _cached("southbound", "hk", loader)


def _parse_hkex_number(value: Any) -> float | None:
    try:
        text_value = str(value).replace(",", "").strip()
        if not text_value:
            return None
        return float(text_value)
    except (TypeError, ValueError):
        return None


def parse_southbound_js(text_body: str) -> dict[str, Any]:
    raw = text_body.split("=", 1)[-1].strip()
    if raw.endswith(";"):
        raw = raw[:-1]
    data = json.loads(raw)
    figures: dict[str, Any] = {"available": False}
    total = 0.0
    buy = 0.0
    sell = 0.0
    found = False
    for block in data if isinstance(data, list) else []:
        market = str(block.get("market") or "")
        if "Southbound" not in market:
            continue
        content = block.get("content") or []
        table = ((content[0] or {}).get("table") or {}) if content else {}
        rows = table.get("tr") or []
        turnover = None
        buy_turnover = None
        sell_turnover = None
        if rows:
            cells = []
            for row in rows:
                td = (row or {}).get("td") or []
                if td and td[0]:
                    cells.append(td[0][0])
            if cells:
                turnover = _parse_hkex_number(cells[0])
            if len(cells) > 1:
                buy_turnover = _parse_hkex_number(cells[1])
            if len(cells) > 2:
                sell_turnover = _parse_hkex_number(cells[2])
        key = "southbound_sh" if "SSE" in market else "southbound_sz"
        figures[key] = {
            "turnover": turnover,
            "buy_turnover": buy_turnover,
            "sell_turnover": sell_turnover,
            "unit": "HKD million",
        }
        if turnover is not None:
            total += turnover
            found = True
        if buy_turnover is not None:
            buy += buy_turnover
        if sell_turnover is not None:
            sell += sell_turnover
        figures["date"] = block.get("date") or figures.get("date")
    if found:
        figures["available"] = True
        figures["southbound_total"] = total
        figures["southbound_buy"] = buy
        figures["southbound_sell"] = sell
        figures["unit"] = "HKD million"
    else:
        figures["reason"] = "Southbound totals not found"
        figures["transient"] = True
    return figures


def positioning_packet(ticker: str, *, market: str = "us") -> dict[str, Any]:
    """Fail-open bundle for research nodes."""
    mid = parse_market(str(market))
    packet = {
        "earnings": earnings_snapshot(ticker, market=mid),
        "short_interest": short_interest_snapshot(ticker, market=mid),
        "options_iv": options_iv_snapshot(ticker, market=mid),
    }
    if mid == "hk":
        packet["hkex"] = hkex_headlines(ticker)
    citations = []
    for item in packet.values():
        citation = (item or {}).get("citation")
        if citation and citation.get("source_id"):
            citations.append(citation["source_id"])
    packet["citation_ids"] = citations
    return packet


def macro_event_packet(market: str = "us") -> dict[str, Any]:
    mid = parse_market(str(market))
    events = macro_events_near(mid, sessions=1)
    packet: dict[str, Any] = {
        "calendar": events,
        "event_within_1_session": bool(events),
        "citation": Citation(
            source_id=f"macro-calendar-{mid}",
            label="Committed FOMC/CPI/payrolls calendar",
            as_of=datetime.now(timezone.utc),
        ).model_dump(mode="json"),
    }
    if mid == "hk":
        packet["southbound"] = southbound_snapshot()
        packet["china_policy"] = china_policy_headlines()
    return packet
