"""Minute-stamped contract selection for the shared paper simulator."""
import json
import math
import time
import threading
from datetime import datetime, timedelta

from live_quotes import apply_quotes, await_quote_clock, choose, fresh
from paper_history import save_json
from market_flow import imbalance
from nifty import IST, MAX_PURCHASE
from signal_strategies import RISK_PLAN

MINUTE = timedelta(minutes=1)


def nearby_strikes(contracts, spot):
    """Use the full expiry ladder before filtering by liquidity or affordability."""
    ladder = sorted({float(c["strike_price"]) for c in contracts})
    if not ladder or not math.isfinite(spot) or spot <= 0:
        return []
    atm = min(range(len(ladder)), key=lambda i: abs(ladder[i]-spot))
    return ladder[max(0, atm-1):atm+2]


def adjacent_strikes(contracts, spot):
    nearby = nearby_strikes(contracts, spot)
    if not nearby:
        return {}
    atm = min(nearby, key=lambda strike: abs(strike-spot))
    return {side: strike for side, strike in (("CE", nearby[0]), ("PE", nearby[-1]))
            if strike != atm}


def price_issue(data, lot, fees, slip, budget):
    bid, ask = (float(data.get(k) or 0) for k in ("bid_price", "ask_price"))
    if not (math.isfinite(ask) and 0 < bid <= ask):
        return data.get("quote_issue") or "missing or crossed bid/ask"
    if lot <= 0:
        return "invalid lot size"
    if ask > bid*1.01:
        return f"spread {(ask-bid)/bid:.2%} exceeds 1%"
    cost = (ask + slip)*lot + fees
    if cost > budget:
        return f"lot INR {cost:,.2f} exceeds INR {budget:,.0f}"
    return None


def eligible_quotes(rows, contracts, fees, slip, budget):
    """Screen the entire expiry using only quotes available at this snapshot."""
    by_key = {(float(c["strike_price"]), c["instrument_type"]): c for c in contracts}
    picks = {"CE": [], "PE": []}
    for row in rows:
        strike = float(row["strike_price"])
        for side, field in (("CE", "call_options"), ("PE", "put_options")):
            contract = by_key.get((strike, side))
            if not contract:
                continue
            data = (row.get(field) or {}).get("market_data") or {}
            bid, ask = (float(data.get(k) or 0) for k in ("bid_price", "ask_price"))
            lot = int(contract["lot_size"])
            if price_issue(data, lot, fees, slip, budget):
                continue
            picks[side].append([strike, lot, contract["instrument_key"], bid, ask])
    return picks


class StrikeScan:
    def __init__(self, folder, market, day, *, require_verified=False, expanded=False):
        self.expanded = expanded
        self.ladders = {}
        self.require_verified = require_verified
        self.folder = folder / "chain"
        self.market = market
        self.day = day
        self.sources = {}
        self.loaded = {}
        self.breaks = {}
        self.ready = set()
        self.metrics = {}
        self.decisions = {}
        self.skipped = set()
        self.allowed = {}
        self.dynamic_keys = {}
        self.risk_plans = {}
        self.rejections = {}
        self.latest = {}

    def path(self, name, stamp):
        expiry = self.sources[name][0]
        return self.folder / f"{name}-{expiry}-{stamp:%H%M}.json"

    def record(self, name, expiry, opening_strike, inputs, rows, contracts, observed, fees, slip,
               *, spot=None, index_key=None):
        self.sources[name] = expiry, opening_strike, inputs
        picks = eligible_quotes(rows, contracts, fees, slip, MAX_PURCHASE)
        self.folder.mkdir(parents=True, exist_ok=True)
        if spot is not None:
            self.allowed[name] = {}
        keys = {(float(c["strike_price"]),c["instrument_type"]): c["instrument_key"] for c in contracts}
        feed = getattr(self.market, "flow", None)
        stream = {}
        if feed:
            checkpoint = self.folder / f"{name}-{expiry}-cvd.json"
            seed = {}
            if feed.day != self.day or not set(keys.values()).issubset(feed.keys):
                if checkpoint.exists():
                    seed = json.loads(checkpoint.read_text(encoding="utf8"))
            feed.subscribe(self.day, keys.values(), seed)
            feed.kite.watch(name, expiry, keys)
            ms, stream = feed.snapshot(keys.values())
            if inputs is not None:
                # Never require a usable chain quote before asking REST for missing depth.
                rest = {}
                bucket = int(observed.timestamp())//60
                for attempt in range(3):
                    if ms//60000 != bucket:
                        break
                    if spot is not None and index_key:
                        tick = feed.display()[0].get(index_key)
                        if tick and 0 <= ms-tick[0] <= 5000 and tick[0]//60000 == bucket:
                            spot = tick[1][3]
                    if spot is not None:
                        adjacent = adjacent_strikes(contracts, spot)
                        if self.expanded:
                            wanted = [keys[k,s] for k in nearby_strikes(contracts, spot)
                                      for s in ("CE", "PE") if (k,s) in keys]
                        else:
                            wanted = [keys[k,s] for s,k in adjacent.items() if (k,s) in keys]
                    else:
                        wanted = [item[2] for group in picks.values() for item in group]
                    backup = feed.kite.snapshot()
                    captured = ms
                    ms = await_quote_clock(ms, bucket, (
                        q for k in wanted for q in (stream.get(k, {}).get("quote"),
                                                    backup.get(k), rest.get(k))))
                    if ms//60000 != bucket:
                        break
                    missing = [k for k in wanted if not fresh(stream.get(k, {}).get("quote"), ms)
                               and not fresh(backup.get(k), ms) and not fresh(rest.get(k), ms)]
                    conflicts = [k for k in wanted if choose(stream.get(k, {}).get("quote"),
                                 backup.get(k), rest.get(k), ms)[0] == "disagreement"]
                    # Re-reading a matured quote can replace it with a new future tick.
                    if not missing and not conflicts and (spot is not None or ms > captured):
                        break
                    if attempt == 2:
                        break
                    if attempt and (missing or conflicts) and ms % 60000 < 59750:
                        # Give both streams time to recover before repeating REST.
                        time.sleep(.15)
                        ms, stream = feed.snapshot(keys.values())
                        if ms//60000 != bucket:
                            break
                        backup = feed.kite.snapshot()
                        missing = [k for k in missing if not fresh(stream.get(k, {}).get("quote"), ms)
                                   and not fresh(backup.get(k), ms)]
                    if missing:
                        rest.update(self.market.verified_quotes(missing))
                    elif attempt and not conflicts:
                        break
                    ms, stream = feed.snapshot(keys.values())
                if ms//60000 != int(observed.timestamp())//60:
                    self.skipped.add(name)
                    self.metrics[name] = {}
                    self.breaks[name] = set()
                    feed.sources[name] = {"minute changed": len(keys)}
                    return {"CE": [], "PE": []}
                if spot is not None:
                    present = {float(row["strike_price"]) for row in rows}
                    strikes = nearby_strikes(contracts, spot) if self.expanded else adjacent.values()
                    rows.extend({"strike_price": k} for k in strikes if k not in present)
                feed.sources[name] = apply_quotes(rows, keys, stream, backup, rest, ms)
                picks = eligible_quotes(rows, contracts, fees, slip, MAX_PURCHASE)
            # Never leak updates from a later minute into a completed signal.
            if ms//60000 != int(observed.timestamp())//60:
                stream = {}
            if stream:
                save_json(checkpoint, feed.checkpoint(keys.values()))
        if spot is not None:
            self.allowed[name] = adjacent_strikes(contracts, spot)
            if self.expanded:
                self.ladders[name] = nearby_strikes(contracts, spot)
                picks = {side: [q for q in group if q[0] in self.ladders[name]] for side, group in picks.items()}
            else:
                picks = {side: [q for q in group if q[0] == self.allowed[name].get(side)]
                         for side, group in picks.items()}
        self.metrics[name] = {}
        # Compare every premium against the sampled highs of five prior
        # minutes. These watch markers are separate from candle confirmation.
        path = self.path(name, observed)
        highs = json.loads(path.read_text(encoding="utf8")).get("highs", {}) if path.exists() else {}
        prior = []
        for k in range(1, 6):
            past = self.path(name, observed-k*MINUTE)
            if past.exists():
                prior.append(json.loads(past.read_text(encoding="utf8")).get("highs", {}))
        if len(prior) == 5:
            self.ready.add(name)
        self.breaks[name] = set()
        for row in rows:
            strike = float(row["strike_price"])
            for side, field in (("CE", "call_options"), ("PE", "put_options")):
                data = (row.get(field) or {}).get("market_data") or {}
                identity = (strike, side)
                metrics = dict(stream.get(keys.get(identity), {}))
                metrics.pop("quote", None)
                if data.get("source"):
                    if data["source"] != "Upstox WS":
                        metrics.clear()
                    metrics.update(source=data["source"], quote_ms=data.get("ms"))
                if "book_pct" not in metrics:
                    metrics.update(book_pct=imbalance(data.get("bid_qty") or 0, data.get("ask_qty") or 0), levels=1)
                oi, prev = data.get("oi"), data.get("prev_oi")
                if oi is not None and prev is not None:
                    metrics.update(oi=oi, previous_oi=prev, oi_change=oi-prev)
                self.metrics[name][identity] = metrics
                if data.get("source") in ("unverified", "disagreement"):
                    continue
                price = float(data.get("ltp") or 0)
                if not math.isfinite(price) or price <= 0:
                    continue
                key = f"{strike:g}-{side}"
                highs[key] = max(highs.get(key, 0), price)
                if len(prior) == 5 and all(key in h and price > h[key] for h in prior):
                    self.breaks[name].add((strike, side))
        flow = {f"{strike:g}-{side}": value for (strike, side), value in self.metrics[name].items()}
        snapshot = dict(picks, highs=highs, flow=flow)
        if spot is not None:
            by_strike = {float(row["strike_price"]): row for row in rows}
            lots = {c["instrument_key"]: int(c["lot_size"]) for c in contracts}
            rejected = {}
            for side, field in (("CE", "call_options"), ("PE", "put_options")):
                if picks[side]:
                    continue
                if self.expanded:
                    reasons = []
                    for strike in self.ladders[name]:
                        key = keys.get((strike, side))
                        if key:
                            data = (by_strike.get(strike, {}).get(field) or {}).get("market_data") or {}
                            issue = price_issue(data, lots[key], fees, slip, MAX_PURCHASE)
                            reasons.append(f"{strike:,.0f}: {issue}")
                    rejected[side] = " / ".join(reasons) or "no nearby contract"
                    continue
                strike = self.allowed[name].get(side)
                key = keys.get((strike, side))
                if not key:
                    rejected[side] = "adjacent strike unavailable"
                    continue
                data = (by_strike.get(strike, {}).get(field) or {}).get("market_data") or {}
                issue = price_issue(data, lots[key], fees, slip, MAX_PURCHASE)
                rejected[side] = f"{strike:,.0f} {side} · {issue}"
            self.latest[name] = observed.replace(second=0, microsecond=0)
            self.rejections[name, self.latest[name]] = rejected
            snapshot.update(spot=spot, adjacent_strikes=self.allowed[name], exit_policy="dynamic-v1",
                            risk_plan=RISK_PLAN, rejected=rejected)
            if self.expanded:
                snapshot["ladder"] = self.ladders[name]
                snapshot["minute"] = self.latest[name].isoformat()
        save_json(path, snapshot)
        return picks

    def rejection(self, name, minute, side):
        return self.rejections.get((name, minute), {}).get(side, "no eligible quote recorded")

    def watch_strike(self, name, stamp, side, remaining, fees, slip):
        """Closest affordable strike at the original breakout, before retest scoring."""
        minute = stamp - MINUTE
        path = self.path(name, minute)
        spot = self.sources[name][2][0]
        if not path.exists() or (minute not in spot and minute != self.latest.get(name)):
            return None
        saved = json.loads(path.read_text(encoding="utf8"))
        price = saved["spot"] if "spot" in saved else spot[minute][3]
        picks = saved[side]
        ranked = [(abs(strike-price), ask-bid, strike) for strike, lot, _, bid, ask in picks
                  if (ask+slip)*lot + fees <= remaining]
        return min(ranked)[2] if ranked else None

    def reported_open(self, identity, stamp, as_of):
        feed = getattr(self.market, "flow", None)
        if self.expanded and feed and identity in self.dynamic_keys:
            return feed.reported_open(self.dynamic_keys[identity], stamp, as_of)
        return None

    def tick_reader(self, identity, as_of):
        """Keep the first observed intrabar exit stable when later candles replace live ticks."""
        if identity not in self.dynamic_keys:
            return None
        name, stamp, side, strike = identity
        key = self.dynamic_keys[identity]
        path = self.folder / f"{name}-{stamp:%H%M}-{strike:g}-{side}-exit.json"
        saved = json.loads(path.read_text(encoding="utf8")) if path.exists() else None
        feed = getattr(self.market, "flow", None) if as_of else None
        end = int(as_of.timestamp()*1000) if as_of else math.inf
        def read(minute, stop, target):
            start = int(minute.timestamp()*1000)
            if saved:
                if start <= saved["ms"] < start+60000 and saved["ms"] <= end:
                    return saved["price"], saved["ms"]
                return None, None
            if not feed:
                return None, None
            price, ms = feed.tape.read(key, start, end, stop, target)
            if ms is not None:
                save_json(path, dict(ms=ms, price=price))
            return price, ms
        return read

    def choices(self, name, stamp, side):
        expiry, opening, inputs = self.sources[name]
        path = self.path(name, stamp)
        if self.expanded and not path.exists():
            path = self.folder / "backup" / path.name
        if not path.exists():
            if self.require_verified or name in self.allowed:
                self.rejections[name, stamp] = {s:"missing minute snapshot" for s in ("CE","PE")}
                return []
            # Pre-upgrade sessions only recorded the opening strike. Never backfill
            # an earlier decision with a current chain.
            option = inputs[1 if side == "CE" else 2]
            return [(opening, option, inputs[3])]
        snapshot = json.loads(path.read_text(encoding="utf8"))
        if self.expanded and "ladder" in snapshot and snapshot.get("minute") != stamp.isoformat():
            self.rejections[name, stamp] = {side: "wrong snapshot minute"}
            return []
        self.rejections[name, stamp] = snapshot.get("rejected", {})
        if not snapshot[side] and side not in self.rejections[name, stamp]:
            strike = snapshot.get("adjacent_strikes", {}).get(side)
            if strike is not None:
                source = snapshot.get("flow", {}).get(f"{strike:g}-{side}", {}).get("source")
                self.rejections[name, stamp][side] = {
                    "unverified":"unverified quote", "disagreement":"broker prices disagree"
                }.get(source, "no spread and premium match")
        picks = snapshot[side]
        if self.require_verified:
            adjacent = snapshot.get("adjacent_strikes", {}).get(side)
            allowed = snapshot.get("ladder", [adjacent]) if self.expanded else [adjacent]
            picks = [p for p in picks if p[0] in allowed and
                     snapshot.get("flow", {}).get(f"{p[0]:g}-{side}", {}).get("source")
                     in ("Upstox WS", "Kite WS", "Upstox REST")]
            if not picks:
                self.rejections[name, stamp].setdefault(side, "no verified adjacent quote")
        candidates = []
        for strike, lot, key, bid, ask in picks:
            # A dynamic position may stay open beyond the legacy cache horizon.
            self.risk_plans[name, stamp, side, strike] = snapshot.get("risk_plan")
            dynamic = snapshot.get("exit_policy") == "dynamic-v1"
            if dynamic:
                self.dynamic_keys[name, stamp, side, strike] = key
            cache = self.market.scan_history
            option = None if dynamic else cache.get((key, stamp))
            if option is None:
                option = self.market.candles(key, self.day)
                if not dynamic and stamp + 12*MINUTE in option:
                    cache[key, stamp] = option
            self.decisions[name, stamp, side, strike] = snapshot.get("flow", {}).get(f"{strike:g}-{side}")
            option.quotes[stamp] = (bid, ask)
            self.loaded[name, side, strike] = option
            candidates.append((strike, option, lot))
        return candidates


class MinuteRecorder:
    """Keep verified same-minute depth available even during a REST outage."""

    def __init__(self, feed, folder, fees, slip):
        self.feed = feed
        self.folder = folder / "chain" / "backup"
        self.fees, self.slip = fees, slip
        self.instruments = {}
        self.lock = threading.Lock()
        self.thread = None

    def watch(self, name, index, expiry, contracts):
        with self.lock:
            self.instruments[name] = (index, expiry, contracts)
            if not self.thread or not self.thread.is_alive():
                self.thread = threading.Thread(target=self.run, name="minute-depth", daemon=True)
                self.thread.start()

    def run(self):
        while not self.feed.stop.wait(4):
            now = datetime.now(IST)
            if now.date() != self.feed.day or (now.hour, now.minute) >= (15,30):
                return
            if (now.hour, now.minute) < (9,15):
                continue
            with self.lock:
                watched = self.instruments.copy()
            for name, inputs in watched.items():
                try:
                    self.capture(name, *inputs, datetime.now(IST))
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    print(f"{name} backup sample skipped ({type(exc).__name__})", flush=True)

    def capture(self, name, index, expiry, contracts, now):
        minute = now.replace(second=0, microsecond=0)
        bucket = int(minute.timestamp())//60
        tick = self.feed.display()[0].get(index)
        if not tick or tick[0]//60000 != bucket:
            return
        spot = tick[1][3]
        ladder = nearby_strikes(contracts, spot)
        selected = [c for c in contracts if float(c["strike_price"]) in ladder]
        keys = {(float(c["strike_price"]),c["instrument_type"]):c["instrument_key"] for c in selected}
        ms, stream = self.feed.snapshot(keys.values())
        ms = await_quote_clock(ms, bucket, [{"ms": tick[0]}])
        if ms//60000 != bucket or not 0 <= ms-tick[0] <= 5000:
            return
        rows = [{"strike_price": k} for k in ladder]
        apply_quotes(rows, keys, stream, self.feed.kite.snapshot(), {}, ms)
        flow = {}
        for row in rows:
            k = row["strike_price"]
            for side, field in (("CE","call_options"), ("PE","put_options")):
                data = row.get(field, {}).get("market_data", {})
                source = data.get("source")
                if source not in ("Upstox WS", "Kite WS") or data["ms"]//60000 != bucket:
                    row.pop(field, None)
                    continue
                metrics = dict(stream.get(keys[k,side], {})) if source == "Upstox WS" else {}
                metrics.pop("quote", None)
                metrics.update(source=source, quote_ms=data["ms"])
                flow[f"{k:g}-{side}"] = metrics
        picks = eligible_quotes(rows, selected, self.fees, self.slip, MAX_PURCHASE)
        if not any(picks.values()):
            return
        self.folder.mkdir(parents=True, exist_ok=True)
        path = self.folder / f"{name}-{expiry}-{minute:%H%M}.json"
        save_json(path, dict(picks, minute=minute.isoformat(), spot=spot, ladder=ladder,
                             flow=flow, exit_policy="dynamic-v1", risk_plan=RISK_PLAN))
