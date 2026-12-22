"""Independent forward-only MCX paper ledger. Never submits orders."""
from datetime import datetime
from functools import lru_cache
import json
import math

import crude_mini
from nifty import (IST, MINUTE, Session, rupee_levels, ENTRY_CUTOFF,
                   MAX_TRADE_LOSS, DAILY_LOSS_LIMIT)
from paper_history import ROOT, save_json
from rolling import classify
from strategy import loss_controls

LIMIT = 10
HOLD_MINUTES = 10


def premium_check(bars, stamp, start, bid, required):
    """Screen the option itself using only contiguous, completed session bars."""
    history = []
    for i in range(1, 31):
        t = stamp - i*MINUTE
        if t < start or t not in bars:
            break
        bar = bars[t]
        if not all(math.isfinite(p) and p > 0 for p in bar):
            break
        history.append(bar)
    if len(history) < 2*HOLD_MINUTES:
        return "Waiting for 20 completed option bars"
    history.reverse()
    # Require a sustained rise, not just an isolated high print.
    best = max(history[j+HOLD_MINUTES-1][3] - history[j][0]
               for j in range(len(history)-HOLD_MINUTES+1))
    if round(best, 4) < round(required, 4):
        return f"Skipped | Best recent 10-min gain {max(0, best):.2f} pts, need {required:.2f}"
    if bid <= max(bar[3] for bar in history[-5:]):
        return "Skipped | Option bid below the recent closing high"
    return ""


@lru_cache(maxsize=2)
def hours(market, day):
    rows = market._get("/v2/market/timings/" + day.isoformat())
    return [(datetime.fromtimestamp(r["start_time"]/1000, IST),
             datetime.fromtimestamp(r["end_time"]/1000, IST))
            for r in rows if r["exchange"] == "MCX"]


def fresh(q, now, require_trade=True):
    try:
        age = (now - datetime.fromisoformat(q["timestamp"])).total_seconds()
        return (-2 <= age <= 15 and (not require_trade or
                -2 <= now.timestamp() - int(q["last_trade_time"])/1000 <= 60))
    except (ValueError, KeyError, TypeError):
        return False


def price(q, side):
    book = (q.get("depth") or {}).get(side)
    if book and (book[0].get("quantity") or 0) > 0:
        value = book[0].get("price") or 0
        if math.isfinite(value) and value > 0:
            return value
    return 0


def record(path, session, stamp, preview=None):
    rows = [{k: v.isoformat() if isinstance(v, datetime) else v for k, v in t.items()}
            for t in session.trades]
    path.parent.mkdir(parents=True, exist_ok=True)
    save_json(path, dict(trades=rows, checked=stamp.isoformat(), status=session.status, preview=preview))


def scan(market, now, key, future, contracts, fees, slip, root=ROOT):
    path = root / now.date().isoformat() / "crude-mini-paper.json"
    state = json.loads(path.read_text(encoding="utf8")) if path.exists() else {}
    session = Session(trades=state.get("trades", []))
    for trade in session.trades:
        for field in ("entry_bar", "exit_bar"):
            if field in trade:
                trade[field] = datetime.fromisoformat(trade[field])

    def report(message):
        session.status = message
        return session

    slot = next(((a,b) for a,b in hours(market, now.date()) if a <= now < b), None)
    last = session.trades[-1] if session.trades else None
    if not slot:
        return report("Session closed" + (" | Unresolved exit" if last and "exit" not in last else ""))
    start, end = slot
    stamp = now.replace(second=0, microsecond=0)
    if last and "exit" not in last:
        deadline = min(last["entry_bar"] + HOLD_MINUTES*MINUTE, end-MINUTE)
        last["hold_seconds"] = (deadline-last["entry_bar"]).total_seconds()
        token = last["token"]
        q = crude_mini.quotes(market, [token]).get(token, {})
        bid = price(q, "buy")
        if not bid or not fresh(q, now, False):
            return report("Open | Waiting for a fresh bid")
        reason = ("stop" if bid <= last["stop"] else "target" if bid >= last["target"]
                  else "timeout" if now >= deadline else None)
        if not reason:
            last["alert_price"] = bid
            return report(f'Open | {last["strike"]:,.0f} {last["side"]} | Bid {bid:.2f}')
        sold = max(0, round(bid - last["slip"], 2))
        last.update(exit=sold, exit_bar=now, reason=reason,
                    net_inr=round((sold-last["entry"])*last["lot"]-last["fees"], 2))
        report("Position closed")
        record(path, session, stamp)
        return session

    if len(session.trades) >= LIMIT:
        return report("Daily signal limit reached")
    streak = pause = 0
    for trade in session.trades:
        streak, pause = loss_controls(streak, trade, count_timeouts=True)
    if streak >= 3 or session.losses + MAX_TRADE_LOSS > DAILY_LOSS_LIMIT:
        return report("Daily risk halt")
    if last and now < last["exit_bar"] + pause*MINUTE:
        return report("Loss cooldown")
    if (now.hour, now.minute) < ENTRY_CUTOFF or now >= end-11*MINUTE:
        return report("Outside entry hours")
    if not fresh(future, now):
        return report("Waiting for a fresh futures quote")
    spot = future["last_price"]

    def watch(preview):
        # Intraminute prices can warn, but never authorize a paper fill.
        if not preview or now.second < 40 or stamp + MINUTE >= end-11*MINUTE:
            return session
        high, low, retest = preview
        side = "CE" if spot > high else "PE" if spot < low else retest
        if side:
            session.watch = (side, stamp)
            session.watch_note = "Awaiting candle close"
            return report(f"Possible {'Call (CE)' if side == 'CE' else 'Put (PE)'} | Awaiting candle close")
        return session

    if state.get("checked") == stamp.isoformat():
        report(state["status"])
        return watch(state.get("preview"))
    bars = market.candles(key, now.date())
    times = [stamp - i*MINUTE for i in range(21, 0, -1)]
    if any(t < start or t not in bars for t in times[-16:]):
        return report("Waiting for 16 consecutive completed bars")
    pending = None
    for i in range(15, 21):
        if times[i-15] >= start and all(t in bars for t in times[i-15:i+1]):
            _, setup, pending = classify([bars[t] for t in times[i-15:i]], bars[times[i]], i, pending)
    report("Watching 5 / 10 / 15 min breaks" if not pending else "Watching for a retest")
    preview = [max(bars[t][1] for t in times[-5:]), min(bars[t][2] for t in times[-5:]),
               pending.side if pending and 20-pending.minute < 5 else None]
    if (now.hour, now.minute) == ENTRY_CUTOFF:
        report("Outside entry hours")
        record(path, session, stamp, preview)
        return watch(preview)
    if setup and (spot-setup.level)*(1 if setup.side == "CE" else -1) > 0:
        candidates = sorted((c for c in contracts if c["instrument_type"] == setup.side
                             and c["underlying_key"] == key),
                            key=lambda c: abs(c["strike_price"]-spot))[:3]
        quotes = crude_mini.quotes(market, [c["instrument_key"] for c in candidates])
        report("No eligible fresh option spread")
        for c in candidates:
            token, lot = c["instrument_key"], int(c["lot_size"])
            q = quotes.get(token, {})
            bid, ask = price(q, "buy"), price(q, "sell")
            if not (fresh(q, now) and lot > 0 and 0 < bid <= ask <= bid*1.01):
                continue
            entry = round(ask+slip, 2)
            stop, target = rupee_levels(entry, lot, fees, slip, extended=setup.kind == "momentum")
            if not 0 < stop < bid:
                continue
            rejection = premium_check(market.candles(token, now.date()), stamp, start, bid, target-bid)
            if rejection:
                # Keep the nearest liquid contract's explanation if all fail.
                if session.status == "No eligible fresh option spread":
                    report(f'{c["strike_price"]:,.0f} {setup.side} | {rejection}')
                continue
            session.trades.append(dict(signal_no=len(session.trades)+1, entry_bar=now,
                entry=entry, token=token, side=setup.side, strike=c["strike_price"],
                lot=lot, fees=fees, slip=slip, stop=stop, active_stop=stop, target=target,
                setup=setup.kind, lookback=setup.period))
            report(f"Paper buy {setup.side}")
            break
    record(path, session, stamp, preview)
    return session if session.trades and "exit" not in session.trades[-1] else watch(preview)
