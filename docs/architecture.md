# Research Desk architecture

How the US and Hong Kong paper desks share one process, one IBKR account, and one Postgres store, while keeping cash, lots, calendars, and research packets market-scoped.

Operator steps live in [user-guide.md](user-guide.md). This document covers components, data sources, agents, and the process flows that connect them.

---

## Purpose and boundaries

The desk researches equities, proposes limit orders, and submits approved orders to IBKR paper. Research agents fetch public data and write structured reports. They never receive order-submit tools. Code policy builds the proposal. A human or paper autopilot then approves, edits, or rejects it. Execution re-checks policy against the live book and quote before IBKR sees the order.

Two desks share the stack:

| Desk | Console | Venue | Currency | Universe | Benchmark |
|---|---|---|---|---|---|
| US | `/us` | SMART | USD | S&P 100 (`config/universe.csv`) | SPX (`^GSPC`) |
| Hong Kong | `/hk` | SEHK | HKD | HSI + Hang Seng TECH (`config/universe-hk.csv`) | HSI (`^HSI`) |

Tickers are stored in Yahoo form (`AAPL`, `0700.HK`). IBKR uses the venue symbol (`AAPL`, `700`). Cash, positions, lots, and session hours are filtered by market. The IBKR account is shared.

Long/flat only. `SELL` flattens an existing long. `HOLD` produces no proposal.

---

## System context

```mermaid
flowchart LR
  Operator[Operator console]
  Caddy[Caddy :8080]
  Web[React console]
  API[FastAPI trader API]
  PG[(Postgres)]
  GW[IB Gateway paper]
  Nous[Nous Portal]
  YF[Yahoo Finance]
  HKEX[HKEX news and Stock Connect]
  Cal[Macro calendar CSV]

  Operator --> Caddy
  Caddy --> Web
  Caddy --> API
  Web --> API
  API --> PG
  API --> GW
  API --> Nous
  API --> YF
  API --> HKEX
  API --> Cal
  GW --> IBKR[IBKR paper account]
```

Compose services:

| Service | Role |
|---|---|
| `caddy` | Single LAN entry on `:8080`. `/api/*` to the API, everything else to the web app. No auth on the internal path. |
| `web` | Vite/React console: Runs, Scan, Inbox, Book, Audit, plus the US / Hong Kong switcher. |
| `api` | FastAPI app. Starts the LangGraph, background loops, and broker session. Bind-mounts `src` and `config` on a local box. |
| `postgres` | Runs, proposals, fills, position plans, scans, desk snapshots, event cache, audit, and LangGraph checkpoints. |
| `ib-gateway` | Headless IB Gateway in paper mode. Host ports `4004` (API) and `5900` (VNC). |

Startup waits for Postgres, then for the Gateway TCP port, then retries the IB handshake for `BROKER_CONNECT_RETRY_SECONDS`. `/api/health` is healthy only when the broker session is connected. The console polls that endpoint and shows `IBKR connected` or `IBKR disconnected`.

---

## Runtime components

```mermaid
flowchart TB
  subgraph console [Operator console]
    Runs[Runs]
    ScanUI[Scan]
    Inbox[Inbox]
    Book[Book]
    AuditUI[Audit]
  end

  subgraph api [API process]
    HTTP[HTTP handlers]
    Graph[LangGraph committee]
    Policy[Policy engine]
    ScanEng[Scanner]
    Exits[Exit review]
    Auto[Paper autopilot]
    Fills[Fill reconcile]
    Perf[Desk snapshots]
    Events[Event adapters]
    Tools[Yahoo research tools]
    Broker[IBKR adapter]
  end

  Runs --> HTTP
  ScanUI --> HTTP
  Inbox --> HTTP
  Book --> HTTP
  AuditUI --> HTTP
  HTTP --> Graph
  HTTP --> ScanEng
  HTTP --> Exits
  HTTP --> Auto
  HTTP --> Fills
  HTTP --> Perf
  Graph --> Policy
  Graph --> Tools
  Graph --> Events
  Graph --> Broker
  ScanEng --> Tools
  Exits --> Tools
  Exits --> Graph
  Auto --> Exits
  Auto --> ScanEng
  Auto --> Graph
  Fills --> Broker
  Perf --> Broker
  Perf --> Tools
```

Background loops started with the API:

| Loop | Cadence | Work |
|---|---|---|
| Boot sweep | Once at startup | Expire stale proposals, then run an unscheduled exit review for each market. |
| Exit review | Weekdays at `EXIT_REVIEW_HOUR_UTC` (default 21:00 UTC) | Loss / SMA50 / horizon checks for both desks. |
| Fill reconcile | Every 30 seconds | Match resting IBKR orders to desk intents, record fills, open or close position plans. |
| Autopilot | Each venue weekday, `AUTO_TRADE_MINUTES_AFTER_OPEN` after 09:30 local | Expire, review exits, approve waiting flatten proposals, scan, research, auto-approve. |

Graph invokes are serialized on a process lock so concurrent runs cannot interleave the compiled graph. Checkpoints go to Postgres when the saver is available, otherwise to memory.

---

## Agents and the investment committee

A research run is a LangGraph over shared `ICState`. Specialist nodes run in parallel. The portfolio manager waits for all four reports (`defer=True`). Risk writes a narrative. Policy is ordinary Python.

```mermaid
flowchart TD
  Start([Start run]) --> Begin{run_kind}
  Begin -->|research or horizon_review| Fanout[Fan out]
  Begin -->|exit_rule| ExitThesis[Deterministic flatten thesis]
  Fanout --> Fund[Fundamental agent]
  Fanout --> Tech[Technical agent]
  Fanout --> Sent[Sentiment agent]
  Fanout --> Macro[Macro agent]
  Fund --> PM[Portfolio manager]
  Tech --> PM
  Sent --> PM
  Macro --> PM
  PM --> Risk[Risk narrative]
  Risk --> Policy[Policy engine]
  ExitThesis --> Policy
  Policy -->|HOLD, veto, or rule fail| Rejected([Rejected: no proposal])
  Policy -->|proposal built| Gate[Human or autopilot gate]
  Gate -->|reject or request research| DoneReject([Run rejected])
  Gate -->|approve or edit| Exec[Revalidate and submit]
  Exec --> BrokerOut[IBKR paper]
```

### Specialist and decision agents

Each model node fetches a tool packet first, then asks Nous Portal for JSON that matches a schema. Models may only use that packet. Citations are source ids attached by the graph, not invented by the model.

| Role | Default model | Inputs | Output |
|---|---|---|---|
| Fundamental | Claude Sonnet | Yahoo statements, ratios, cash flow; positioning packet (earnings, short interest, ATM IV; HKEX titles on HK) | `FundamentalsReport` |
| Technical | Claude Sonnet | Yahoo daily bars → SMA20/50, RSI14, 20-day vol, 1-month and 3-month returns | `TechnicalsReport` |
| Sentiment | Claude Haiku | Yahoo headlines; HKEX titles and China/HK policy headlines on the HK desk | `SentimentReport` |
| Macro | Claude Sonnet | Venue index, VIX or HSI realized-vol proxy, US 10-year yield on US; calendar within 1 weekday session; southbound turnover on HK | `MacroReport` |
| Portfolio manager | Claude Opus | The four reports, plus position context on a horizon review | `PmThesis`: side, conviction, size, horizon |
| Risk | Claude Opus | Thesis plus specialist reports | `RiskNarrative` with `recommend_proceed` |

Horizon reviews tell the PM to choose `SELL` or `HOLD`. A `BUY` on that path is rewritten to `HOLD`.

Exit-rule runs skip the committee. The graph writes a HIGH-conviction flatten thesis from the mechanical reason and jumps to policy.

Default model ids live in `config/models.yaml` and can be overridden with `MODEL_*` env vars. Startup verifies the Nous catalog unless `SKIP_NOUS_CATALOG_CHECK=true`. Nous HTTP 402 is stored as `llm_quota`.

---

## Data sources

Research is fail-open. A missing packet is marked unavailable and the run continues. Transient fetch errors are not written to the 6-hour `event_cache`, so the next call retries. The Inbox reads cached earnings dates only, so listing proposals does not call Yahoo on the event loop.

```mermaid
flowchart LR
  subgraph public [Public and committed data]
    YF2[Yahoo Finance]
    HKEX2[HKEX]
    CSV[config/macro-calendar.csv]
  end

  subgraph packets [Desk packets]
    FundP[Fundamentals and bars]
    NewsP[Headlines]
    MacroP[Index, VIX or HSI vol, TNX]
    PosP[Earnings, short interest, IV]
    HkP[HKEX titles, China/HK policy]
    FlowP[Southbound turnover]
    CalP[FOMC, CPI, payrolls]
  end

  subgraph consumers [Consumers]
    Scan2[Scanner]
    IC[Committee nodes]
    Exit2[Exit review]
    Pol[Policy earnings blackout]
    Snap[Sleeve vs index]
    Inbox2[Inbox earnings column]
  end

  YF2 --> FundP
  YF2 --> NewsP
  YF2 --> MacroP
  YF2 --> PosP
  YF2 --> HkP
  HKEX2 --> HkP
  HKEX2 --> FlowP
  CSV --> CalP
  FundP --> Scan2
  FundP --> IC
  FundP --> Exit2
  NewsP --> Scan2
  NewsP --> IC
  MacroP --> Scan2
  MacroP --> IC
  PosP --> IC
  PosP --> Pol
  PosP --> Inbox2
  HkP --> IC
  FlowP --> IC
  CalP --> IC
  MacroP --> Snap
```

| Source | What the desk takes | Used by | Notes |
|---|---|---|---|
| Yahoo Finance via yfinance | Statements, ratios, daily bars, news, earnings dates, US short interest, option chains, `^GSPC`, `^VIX`, `^TNX`, `^HSI` | Scanner, specialists, exits, snapshots | HK vol is HSI 20-day realized vol because Yahoo no longer serves `^VHSI`. |
| HKEX news | `prefix.do` maps a stock code to `stockId`; `titleSearchServlet.do` returns recent titles | HK sentiment and fundamental positioning | A stock code sent as `stockId` returns empty results. |
| HKEX Stock Connect daily JS | Southbound total / buy / sell turnover in HKD million | HK macro | File name is `data_tab_daily_YYYYMMDDe.js`. Prior weekday is tried if today's file is missing. |
| `config/macro-calendar.csv` | Dated FOMC, CPI, and payrolls | Macro snapshot and macro agent | "Within 1 session" counts weekday sessions. HK also sees US rows. |
| IBKR via Gateway | Quotes, cash, positions, open orders, fills | Policy, Book, execution, fill reconcile | Research last-close is the fallback quote if the live quote fails. |
| Nous Portal | Structured agent completions | Committee nodes | Agents never call IBKR. |

Committed universes are refreshed with `python -m trader.refresh_universe` and `python -m trader.refresh_universe_hk`.

---

## Policy, Inbox, and execution

Policy is the only path that creates a `TradeProposal`. Hard checks include HOLD, risk veto, restricted tickers, duplicate open proposals, `MAX_OPEN_NAMES` (filled longs plus working BUYs), earnings blackout for new BUYs, size clip to `MAX_POSITION_PCT`, cash, board lots, and a live long for SELLs. Missing earnings dates fail open. Operators can set `override_earnings_blackout` on a manual run or scan research.

Research proposals expire after `PROPOSAL_TTL_MINUTES` (default 30). Exit-rule and horizon-review proposals use `EXIT_PROPOSAL_TTL_MINUTES` (default 1080) so a flatten proposed after the cash close can still be approved at the next open. Expired rows leave the Inbox and no longer block a new exit review.

At submit, policy runs again: content hash, TTL, name cap, cash, long size, restricted list, and `PRICE_BAND_PCT` while that venue's cash session is open. Off-hours, the price band is skipped and a LIMIT DAY order rests at IBKR. Market orders are refused off-hours.

Approvals are idempotent. A second decision on the same run returns HTTP 409.

```mermaid
sequenceDiagram
  participant UI as Console or autopilot
  participant API as FastAPI
  participant G as LangGraph
  participant Pol as Policy
  participant IB as IBKR
  participant DB as Postgres

  UI->>API: Start research or scan name
  API->>G: Invoke committee
  G->>Pol: Thesis plus live book and quote
  alt Policy rejects
    Pol-->>API: rejected, no proposal
  else Proposal built
    Pol-->>G: TradeProposal
    G-->>API: interrupt awaiting_human
    API->>DB: Inbox row with TTL
    UI->>API: Approve, edit, or reject
    API->>Pol: Revalidate hash, TTL, book, band
    API->>IB: LIMIT order
    IB-->>API: submitted or filled
    API->>DB: Intent, fill, audit
  end
```

A buy fill opens a position plan: quantity, average price, horizon (14–60 days, default 30), and entry SMA50. A flatten fill closes or reduces that plan.

---

## Scanner

The scanner ranks the committed universe with no model calls.

1. Download one year of daily bars.
2. Classify regime from VIX (or the HSI realized-vol proxy) and the venue index 1-month return: `risk_on`, `risk_off`, or `neutral`.
3. Score each name on momentum, inverse volatility, trend, sector heat, attention, and whether the book lacks that sector.
4. Enrich a short list with EPS revisions, earnings-confirmed gaps, fundamentals, headlines, and the next earnings date.

Held names and recent HOLD names are skipped. Autopilot then takes at most `AUTO_RESEARCH_TOP_N` names, one per sector, excluding restricted tickers and names already researched that market day.

---

## Exit review

Each open position plan is classified in this order: max-loss versus average price (`EXIT_MAX_LOSS_PCT`), last close below SMA50, then elapsed horizon.

```mermaid
flowchart TD
  Plans[Open position plans] --> Expire[Expire stale Inbox rows]
  Expire --> Qty{Still long in IBKR?}
  Qty -->|no| Close[Close the plan]
  Qty -->|yes| Busy{Open proposal, in-flight run, or working SELL?}
  Busy -->|yes| Skip[Skip this name]
  Busy -->|no| Rules{Loss or SMA50 break?}
  Rules -->|yes| Flatten[Start exit_rule run: HIGH SELL proposal]
  Rules -->|no| Horizon{Horizon elapsed?}
  Horizon -->|yes, scheduled autopilot| Record[Record horizon, skip committee]
  Horizon -->|yes, manual or daily review| HR[Start horizon_review committee]
  Horizon -->|no| Hold[Keep the long]
```

Loss and trend breaks create Inbox proposals. They do not submit by themselves. Autopilot may approve those flatten proposals on the next paper pass if conviction meets `AUTO_MIN_CONVICTION` and the proposal is still live. The scheduled daily review includes horizon research, capped by `HORIZON_REVIEW_CAP`. The autopilot pass calls exit review with horizon research off, so the morning pass stays mechanical.

If Yahoo indicators fail, the review still proposes a flatten rather than leaving a broken name unmarked.

---

## Paper autopilot

Autopilot arms only when `AUTO_TRADE_ENABLED=true`, `IBKR_TRADING_MODE=paper`, and `IBKR_LIVE_ORDERS_ENABLED=false`. Live mode records a skip and leaves the Inbox manual.

```mermaid
flowchart TD
  Slot[Venue weekday after open] --> Lock[Postgres advisory lock for that market day]
  Lock --> Done{Finished pass already recorded?}
  Done -->|yes, unless quota_failed| Stop[Skip until next session]
  Done -->|no| Expire2[Expire stale proposals]
  Expire2 --> ExitPass[Exit review without horizon research]
  ExitPass --> Stale{Expired flatten still awaiting?}
  Stale -->|yes| Reexit[Expire again and re-propose]
  Stale -->|no| ApproveExits[Approve live exit SELLs that clear the conviction floor]
  Reexit --> ApproveExits
  ApproveExits --> Cap{Occupied names at MAX_OPEN_NAMES?}
  Cap -->|yes| SkipScanBuys[Scan still runs; research list is empty]
  Cap -->|no| Scan3[Scan universe]
  SkipScanBuys --> Snap2[Write sleeve snapshot]
  Scan3 --> Research[Research top names, one per sector]
  Research --> AutoAppr{LIMIT and conviction at least AUTO_MIN_CONVICTION?}
  AutoAppr -->|BUY and under AUTO_MAX_NEW_BUYS| Buy[Approve]
  AutoAppr -->|LOW, HOLD, or policy reject| InboxStay[Leave in Inbox or reject]
  Buy --> Snap2
  InboxStay --> Snap2
  Snap2 --> Finish{All research names quota-failed?}
  Finish -->|yes| Retry[Retry in 30s while the window is open]
  Finish -->|no| CloseDay[Record finished pass]
```

A finished `ok` pass is not repeated that market-local day. A pass that dies before the finished audit, a live-mode skip, or a `quota_failed` outcome can run again. Names already researched or bought that day are skipped. Exit sells do not consume `AUTO_MAX_NEW_BUYS`. LOW-conviction buys stay in the Inbox for a human; autopilot leaves them unapproved.

---

## Performance snapshots

After an exit review or autopilot pass, and on `POST /api/performance/snapshot`, the desk stores cash, marked market value, equity, and the benchmark close. US marks against SPX; HK marks against HSI. Sleeve return, benchmark return, and alpha are measured from the first snapshot, using the first non-null benchmark close so a missing first print does not freeze alpha at zero. The Book panel reads `GET /api/performance`.

---

## Persistence

| Table | Contents |
|---|---|
| `runs` | Status, node map, and latest state snapshot, scoped by market. |
| `proposals` | Inbox payload, content hash, expiry. |
| `execution_intents` | Idempotent client order ids and broker order ids. |
| `fills` | Desk fill records used by Book P&L and position plans. |
| `position_plans` | Open longs under exit rules. |
| `scans` / `scan_candidates` | Latest ranked list per run of the scanner. |
| `desk_snapshots` | Daily sleeve versus index. |
| `event_cache` | 6-hour packets for earnings, headlines, southbound, short interest, IV, and the macro calendar. |
| `audit_events` | `run_started`, `proposal_created`, `human_decision`, `auto_decision`, fills, autopilot, exit review, failures. |
| LangGraph checkpoint tables | Interrupted human-gate state so a later approval can resume the same thread. |

---

## Safety

- Research agents have tool access to public data only.
- Policy runs when the proposal is built and again at submit.
- Paper mode refuses an account id that does not start with `DU`.
- Live orders require both `IBKR_TRADING_MODE=live` and `IBKR_LIVE_ORDERS_ENABLED=true`.
- Autopilot never arms in live mode.
- Secrets stay in `.env`. Audit payloads may include account and order ids, not passwords.

---

## Related docs

- Project overview: [README.md](../README.md)
- Operator guide: [user-guide.md](user-guide.md)
- Model map: [config/models.yaml](../config/models.yaml)
- Environment template: [.env.example](../.env.example)
