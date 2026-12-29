"""Sampled Upstox full-depth flow. Signed trade volume is an estimate."""
from collections import deque
from live_quotes import ExitTape, Kite, quote, reconnect_delay, MAX_CLOCK_LEAD_MS
from datetime import timedelta
from threading import Event, Lock, Thread
from urllib.parse import urlsplit
import json
import math
import time

from upstox_flow_pb2 import FeedResponse
from websockets.sync.client import connect


def imbalance(bids, asks):
    if bids <= 0 or asks <= 0:
        return None
    return round(100 * (bids - asks) / (bids + asks), 2)


def quote_flow(previous, current):
    """Best-quote order-flow imbalance, including additions and removals."""
    bp, bq, ap, aq = previous
    bid, size, ask, offered = current
    demand = (size if bid >= bp else 0) - (bq if bid <= bp else 0)
    supply = (offered if ask <= ap else 0) - (aq if ask >= ap else 0)
    return demand - supply, abs(demand) + abs(supply)


class Book:
    def __init__(self, cvd=0, since=None):
        self.cvd = cvd
        self.since = since
        self.last = None
        self.events = deque()
        self.last_sign = 0
        self.depth = None
        self.levels = 0

    def push(self, ms, data, initial=False):
        depth = data.marketLevel.bidAskQuote
        if not depth or ms <= 0 or (self.last and ms < self.last[0]):
            return
        best = depth[0]
        if not (0 < best.bidP < best.askP and best.bidQ > 0 and best.askQ > 0):
            self.last = None
            self.events.clear()
            return
        quote = (best.bidP, best.bidQ, best.askP, best.askQ)
        self.depth = imbalance(sum(q.bidQ for q in depth[:5]), sum(q.askQ for q in depth[:5]))
        self.levels = min(5, len(depth))
        t = data.ltpc
        old = self.last
        self.last = ms, quote, data.vtt, t.ltp, t.ltt
        self.oi = data.oi
        if self.since is None:
            self.since = ms
        if initial or not old or ms-old[0] > 15000 or data.vtt < old[2]:
            # Skip volume between disjoint snapshots. Preserve observed CVD.
            self.events.clear()
            self.last_sign = 0
            return
        ofi, weight = quote_flow(old[1], quote)
        volume = data.vtt - old[2]
        signed = 0
        if volume and t.ltp > 0 and t.ltt > old[4] and t.ltq > 0:
            # A frame may group multiple executions. Only classify the last print.
            if t.ltp >= old[1][2]:
                sign = 1
            elif t.ltp <= old[1][0]:
                sign = -1
            else:
                sign = 1 if t.ltp > old[3] else -1 if t.ltp < old[3] else self.last_sign
            self.last_sign = sign
            signed = sign * min(volume, t.ltq)
        self.cvd += signed
        self.events.append((ms, ofi, weight, signed, volume))
        self.prune(ms)

    def prune(self, ms):
        while self.events and self.events[0][0] <= ms-60000:
            self.events.popleft()

    def snapshot(self, ms):
        if not self.last or not 0 <= ms-self.last[0] <= 15000:
            return {}
        self.prune(ms)
        ofi = weight = delta = volume = classified = 0
        for _, change, size, signed, qty in self.events:
            ofi += change
            weight += size
            delta += signed
            classified += abs(signed)
            volume += qty
        _, (bid, bq, ask, aq), _, price, traded = self.last
        return dict(quote=quote(self.last[0], bid, ask, bq, aq, price, traded, self.oi),
                    book_pct=self.depth, levels=self.levels, ofi_60s=ofi,
                    flow_pct=round(100*ofi/weight, 2) if weight else None,
                    est_delta_60s=delta, estimated_cvd=self.cvd, cvd_since_ms=self.since,
                    classified_60s=classified, unclassified_60s=volume-classified,
                    coverage_pct=round(100*classified/volume, 1) if volume else None,
                    observed_ms=self.last[0])


def forming_bar(ms, data, old):
    price = data.ltpc.ltp
    minute = ms // 60000
    bar = old[1] if old and old[0] // 60000 == minute else None
    opened, high, low, _ = bar or (price,)*4
    for c in data.marketOHLC.ohlc:
        if (c.interval == "I1" and c.ts // 60000 == minute
                and 0 < c.low <= c.open <= c.high < math.inf):
            opened, high, low = c.open, max(high, c.high), min(low, c.low)
    return opened, max(high, price), min(low, price), price


class LiveFlow:
    def __init__(self, market):
        self.market = market
        self.lock = Lock()
        self.books = {}
        self.indices = {}
        self.prices = {}
        self.minute_opens = {}
        self.tape = ExitTape()
        self.keys = set()
        self.day = None
        self.stop = Event()
        self.kite = Kite(self.stop, self.tape)
        self.sources = {}
        self.thread = None
        self.status = "Connecting"

    def subscribe(self, day, keys, seed):
        with self.lock:
            if self.day != day:
                self.day = day
                self.books.clear()
                self.indices.clear()
                self.prices.clear()
                self.minute_opens.clear()
                self.tape.reset()
                self.keys.clear()
            for key in keys:
                state = seed.get(key, {})
                if key not in self.books:
                    self.books[key] = Book(state.get("estimated_cvd", 0), state.get("cvd_since_ms"))
            self.keys.update(keys)
            if not self.thread or not self.thread.is_alive():
                self.thread = Thread(target=self.run, name="upstox-depth", daemon=True)
                self.thread.start()

    def ingest(self, frame):
        with self.lock:
            ms = frame.currentTs
            for key, feed in frame.feeds.items():
                if key not in self.books or ms <= 0:
                    continue
                full = feed.fullFeed
                if full.HasField("marketFF"):
                    data = full.marketFF
                    self.books[key].push(ms, data, frame.type == 0)
                    if (0 < data.ltpc.ltp < math.inf and math.isfinite(data.oi)
                            and ms >= self.prices.get(key, (0,))[0]):
                        self.prices[key] = ms, forming_bar(ms, data, self.prices.get(key)), data.oi
                        # Only the broker's explicit I1 open can stand in for a delayed REST open.
                        prior = self.minute_opens.get(key)
                        if prior is None or prior[0]//60000 != ms//60000:
                            for candle in data.marketOHLC.ohlc:
                                if (candle.interval == "I1" and candle.ts == ms//60000*60000
                                        and 0 < candle.low <= candle.open <= candle.high < math.inf):
                                    self.minute_opens[key] = ms, candle.open
                                    break
                        if frame.type == 1:
                            self.tape.push(key, ms, data.ltpc.ltt, data.ltpc.ltp)
                elif full.HasField("indexFF"):
                    data = full.indexFF
                    price = data.ltpc.ltp
                    old = self.indices.get(key)
                    if not 0 < price < math.inf or (old and ms < old[0]):
                        continue
                    self.indices[key] = ms, forming_bar(ms, data, old)
            self.status = "Live"

    def reported_open(self, key, stamp, as_of):
        with self.lock:
            opening = self.minute_opens.get(key)
        if opening and opening[0]//60000 == int(stamp.timestamp())//60 and opening[0] <= as_of.timestamp()*1000:
            return opening[1]
        return None

    def display(self):
        with self.lock:
            return self.indices.copy(), self.prices.copy()

    def run(self):
        failures = 0
        while not self.stop.is_set():
            try:
                url = self.market._get("/v3/feed/market-data-feed/authorize")["authorized_redirect_uri"]
                parts = urlsplit(url)
                if parts.scheme != "wss" or not (parts.hostname or "").endswith(".upstox.com"):
                    raise ValueError("Unexpected quote server")
                with connect(url, open_timeout=8, close_timeout=1, max_size=8*1024*1024) as socket:
                    subscribed = set()
                    self.status = "Connecting"
                    while not self.stop.is_set():
                        with self.lock:
                            extra = self.keys - subscribed
                        if extra:
                            socket.send(json.dumps({"guid":"paper-depth", "method":"sub",
                                "data":{"mode":"full","instrumentKeys":sorted(extra)}}).encode())
                            subscribed.update(extra)
                        frame = FeedResponse.FromString(socket.recv(timeout=12))
                        if not frame.feeds:
                            continue
                        self.ingest(frame)
                        failures = 0
            except Exception as error:
                # WebSocket exceptions may contain a signed URL. Never log it.
                with self.lock:
                    self.indices.clear()
                    self.prices.clear()
                    for book in self.books.values():
                        book.last = None
                self.status = "Reconnecting (" + type(error).__name__ + ")"
                self.stop.wait(reconnect_delay(failures))
                failures += 1

    def checkpoint(self, keys):
        with self.lock:
            return {k:dict(estimated_cvd=self.books[k].cvd, cvd_since_ms=self.books[k].since)
                    for k in keys if k in self.books}

    def snapshot(self, keys):
        # Freeze the book before waiting. A new tick may arrive during the wait.
        # Never hold the feed lock while sleeping or move the decision clock forward.
        with self.lock:
            now = int(time.time()*1000)
            bucket = now // 60000
            result = {}
            ready = now
            for key in keys:
                book = self.books.get(key)
                if not book:
                    continue
                stamp = book.last[0] if book.last else now
                if now < stamp <= now + MAX_CLOCK_LEAD_MS and stamp // 60000 == bucket:
                    result[key] = book.snapshot(stamp)
                    ready = max(ready, stamp)
                else:
                    result[key] = book.snapshot(now)
        if ready > now:
            delay = ready - int(time.time()*1000)
            if 0 < delay <= MAX_CLOCK_LEAD_MS:
                time.sleep((delay+1)/1000)
            now = int(time.time()*1000)
            if now // 60000 != bucket:
                return now, {}
            result = {k:v for k,v in result.items() if v.get("observed_ms", 0) <= now}
        return now, result


def sweep(spot, stamp, lookback=15):
    """A completed wick takes out a prior extreme and closes back inside."""
    minute = timedelta(minutes=1)
    history = [spot.get(stamp-k*minute) for k in range(1, lookback+1)]
    if stamp not in spot or not all(history):
        return None
    opened, high, low, close = spot[stamp]
    ceiling = max(b[1] for b in history)
    floor = min(b[2] for b in history)
    if not floor < close < ceiling or (low < floor and high > ceiling):
        return None
    if low < floor and min(opened, close) >= floor and close > opened:
        return dict(side="CE", level=floor, extreme=low, time=stamp.isoformat())
    if high > ceiling and max(opened, close) <= ceiling and close < opened:
        return dict(side="PE", level=ceiling, extreme=high, time=stamp.isoformat())
    return None


def latest_sweep(spot, stamp, minutes=5):
    for k in range(minutes):
        event = sweep(spot, stamp-timedelta(minutes=k))
        if event:
            return event
    return None


def flow_score(metrics, side, event):
    """Score purchased option pressure. Both CE and PE positions are long."""
    if event and event["side"] != side:
        return 0, "opposing index liquidity sweep"
    score = 2 if event else 0
    book = metrics.get("book_pct")
    flow = metrics.get("flow_pct")
    delta = metrics.get("est_delta_60s")
    cvd = metrics.get("estimated_cvd")
    classified = metrics.get("classified_60s", 0)
    if book is not None and abs(book) >= 20:
        score += 1 if book > 0 else -1
    if flow is not None and abs(flow) >= 10:
        score += 1 if flow > 0 else -1
    reliable = classified and (metrics.get('coverage_pct') or 0) >= 10
    if reliable and delta is not None and abs(delta) >= classified*.2:
        score += 1 if delta > 0 else -1
        if cvd and delta*cvd > 0:
            score += 1 if cvd > 0 else -1
    # Rising OI confirms participation, not buyer direction by itself.
    if reliable and (metrics.get("oi_change") or 0) > 0 and (delta or 0) > 0 and (flow or 0) > 0:
        score += 1
    if (book is not None and book <= -20 and flow is not None and flow <= -10
            and reliable and (delta or 0) <= -.2*classified and (cvd or 0) < 0):
        return score, "sell pressure in book, order flow and estimated CVD"
    return score, None
