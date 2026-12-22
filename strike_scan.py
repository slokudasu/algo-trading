"""Minute-stamped contract selection for the shared paper simulator."""
import json
import math
from datetime import timedelta

from paper_history import save_json
from market_flow import imbalance
from nifty import DAILY_LOSS_LIMIT

MINUTE = timedelta(minutes=1)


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
            if not (math.isfinite(ask) and 0 < bid <= ask <= bid*1.01 and lot > 0):
                continue
            if (ask + slip)*lot + fees > budget:
                continue
            picks[side].append([strike, lot, contract["instrument_key"], bid, ask])
    return picks


class StrikeScan:
    def __init__(self, folder, market, day):
        self.folder = folder / "chain"
        self.market = market
        self.day = day
        self.sources = {}
        self.loaded = {}
        self.breaks = {}
        self.ready = set()
        self.metrics = {}
        self.decisions = {}

    def path(self, name, stamp):
        expiry = self.sources[name][0]
        return self.folder / f"{name}-{expiry}-{stamp:%H%M}.json"

    def record(self, name, expiry, opening_strike, inputs, rows, contracts, observed, fees, slip):
        self.sources[name] = expiry, opening_strike, inputs
        picks = eligible_quotes(rows, contracts, fees, slip, DAILY_LOSS_LIMIT)
        self.folder.mkdir(parents=True, exist_ok=True)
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
            ms, stream = feed.snapshot(keys.values())
            # Never leak updates from a later minute into a completed signal.
            if ms//60000 != int(observed.timestamp())//60:
                stream = {}
            if stream:
                save_json(checkpoint, feed.checkpoint(keys.values()))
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
                if "book_pct" not in metrics:
                    metrics.update(book_pct=imbalance(data.get("bid_qty") or 0, data.get("ask_qty") or 0), levels=1)
                oi, prev = data.get("oi"), data.get("prev_oi")
                if oi is not None and prev is not None:
                    metrics.update(oi=oi, previous_oi=prev, oi_change=oi-prev)
                self.metrics[name][identity] = metrics
                price = float(data.get("ltp") or 0)
                if not math.isfinite(price) or price <= 0:
                    continue
                key = f"{strike:g}-{side}"
                highs[key] = max(highs.get(key, 0), price)
                if len(prior) == 5 and all(key in h and price > h[key] for h in prior):
                    self.breaks[name].add((strike, side))
        flow = {f"{strike:g}-{side}": value for (strike, side), value in self.metrics[name].items()}
        save_json(path, dict(picks, highs=highs, flow=flow))
        return picks

    def watch_strike(self, name, stamp, side, remaining, fees, slip):
        """Closest affordable strike at the original breakout, before retest scoring."""
        minute = stamp - MINUTE
        path = self.path(name, minute)
        spot = self.sources[name][2][0]
        if minute not in spot or not path.exists():
            return None
        price = spot[minute][3]
        picks = json.loads(path.read_text(encoding="utf8"))[side]
        ranked = [(abs(strike-price), ask-bid, strike) for strike, lot, _, bid, ask in picks
                  if (ask+slip)*lot + fees <= remaining]
        return min(ranked)[2] if ranked else None

    def choices(self, name, stamp, side):
        expiry, opening, inputs = self.sources[name]
        path = self.path(name, stamp)
        if not path.exists():
            # Pre-upgrade sessions only recorded the opening strike. Never backfill
            # an earlier decision with a current chain.
            option = inputs[1 if side == "CE" else 2]
            return [(opening, option, inputs[3])]
        snapshot = json.loads(path.read_text(encoding="utf8"))
        picks = snapshot[side]
        candidates = []
        for strike, lot, key, bid, ask in picks:
            # Once the entire possible holding window has closed, reuse
            # that contract history on subsequent same-day replays.
            cache = self.market.scan_history
            option = cache.get((key, stamp))
            if option is None:
                option = self.market.candles(key, self.day)
                if stamp + 12*MINUTE in option:
                    cache[key, stamp] = option
            self.decisions[name, stamp, side, strike] = snapshot.get("flow", {}).get(f"{strike:g}-{side}")
            option.quotes[stamp] = (bid, ask)
            self.loaded[name, side, strike] = option
            candidates.append((strike, option, lot))
        return candidates
