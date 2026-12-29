"""Read-only option quotes. All broker timestamps are epoch milliseconds."""
import csv
import io
import json
import math
import os
import struct
import time
from collections import Counter, deque
from threading import Lock, Thread
from urllib.parse import urlencode
from urllib.request import urlopen

from websockets.sync.client import connect


MAX_CLOCK_LEAD_MS = 2000


def await_quote_clock(ms, bucket, quotes):
    """Wait for small broker clock leads, never accept a future or later-minute quote."""
    ahead = [stamp for q in quotes if q for stamp in (q.get("ms", 0), q.get("traded", 0))
             if ms < stamp <= ms+MAX_CLOCK_LEAD_MS and stamp//60000 == bucket]
    if not ahead:
        return ms
    delay = max(ahead) - int(time.time()*1000)
    if 0 < delay <= MAX_CLOCK_LEAD_MS:
        time.sleep((delay+1)/1000)
    return int(time.time()*1000)


def quote(ms, bid, ask, bq, aq, price, traded, oi):
    return dict(ms=ms, bid_price=bid, ask_price=ask, bid_qty=bq, ask_qty=aq,
                ltp=price, traded=traded, oi=oi)


def quote_issue(q, now):
    if not q:
        return "missing quote"
    if q.get("issue"):
        return q["issue"]
    if now < max(q["ms"], q["traded"]):
        return "future quote timestamp"
    if now-q["ms"] > 5000:
        return "quote older than 5s"
    if now-q["traded"] > 15000:
        return "last trade older than 15s"
    if not 0 < q["bid_price"] < q["ask_price"] < math.inf:
        return "missing or crossed bid/ask"
    if min(q["bid_qty"], q["ask_qty"]) <= 0:
        return "no bid/ask quantity"
    if not 0 < q["ltp"] < math.inf:
        return "invalid last price"
    return None


def fresh(q, now):
    return quote_issue(q, now) is None


def choose(up, kite, rest, now):
    if fresh(up, now):
        if fresh(kite, now):
            mid = up["bid_price"] + up["ask_price"]
            if abs(mid-kite["bid_price"]-kite["ask_price"]) > max(.2, .005*mid):
                return "disagreement", None
        return "Upstox WS", up
    if fresh(kite, now):
        return "Kite WS", kite
    if fresh(rest, now):
        return "Upstox REST", rest
    return "unverified", None


def packets(frame):
    if not isinstance(frame, bytes) or len(frame) < 2:
        return
    offset = 2
    for _ in range(struct.unpack_from(">H", frame)[0]):
        size = struct.unpack_from(">H", frame, offset)[0]
        offset += 2
        if size == 184:
            token, price = struct.unpack_from(">II", frame, offset)
            traded, oi = struct.unpack_from(">II", frame, offset+44)
            ms = struct.unpack_from(">I", frame, offset+60)[0]*1000
            bq, bid = struct.unpack_from(">II", frame, offset+64)
            aq, ask = struct.unpack_from(">II", frame, offset+124)
            yield token, quote(ms, bid/100, ask/100, bq, aq, price/100, traded*1000, oi)
        offset += size


class ExitTape:
    """Keep recent prints and latch the first touch between dashboard refreshes."""
    def __init__(self):
        self.lock = Lock()
        self.reset()

    def reset(self):
        with self.lock:
            self.recent = {}
            self.primary = {}
            self.armed = {}
            self.hits = {}

    def push(self, key, ms, traded, price, backup=False):
        if not (0 < price < math.inf and 0 <= ms-traded <= 5000
                and 0 <= int(time.time()*1000)-ms <= 5000):
            return
        with self.lock:
            if backup and ms-self.primary.get(key, 0) <= 5000:
                return
            if not backup:
                self.primary[key] = ms
            if key not in self.recent:
                self.recent[key] = deque(maxlen=4096)
            tape = self.recent[key]
            if tape and (traded < tape[-1][0] or (traded, price) == tape[-1]):
                return
            tape.append((traded, price))
            while tape and tape[0][0] < ms-180000:
                tape.popleft()
            watch = self.armed.get(key)
            if watch:
                _, start, stop, target = watch
                if start <= traded < start+60000 and not stop < price < target:
                    self.hits.setdefault(watch, (price, traded))

    def read(self, key, start, end, stop, target):
        watch = key, start, stop, target
        with self.lock:
            hit = self.hits.get(watch)
            if hit and hit[1] <= end:
                return hit
            if not start <= end < start+60000:
                return None, None
            self.armed[key] = watch
            mark = None
            for ms, price in self.recent.get(key, ()):
                if ms < start:
                    continue
                if not stop < price < target:
                    self.hits.setdefault(watch, (price, ms))
                    if ms <= end:
                        return price, ms
                    break
                if 0 <= end-ms <= 5000:
                    mark = price
            return mark, None


def reconnect_delay(failures):
    return min(15, 2 ** min(failures, 4))


class Kite:
    def __init__(self, stop, tape=None):
        self.tape = tape
        self.stop = stop
        self.lock = Lock()
        self.wanted = {}
        self.latest = {}
        self.thread = None
        self.auth = dict(api_key=os.getenv("KITE_API_KEY"), access_token=os.getenv("KITE_ACCESS_TOKEN"))
        self.status = "Waiting" if all(self.auth.values()) else "Disabled"

    def watch(self, name, expiry, keys):
        if self.status == "Disabled":
            return
        with self.lock:
            self.wanted.update({(name, str(expiry), strike, side): key
                                for (strike, side), key in keys.items()})
            if not self.thread:
                self.thread = Thread(target=self.run, daemon=True, name="kite-quotes")
                self.thread.start()

    def snapshot(self):
        with self.lock:
            return self.latest.copy()

    def instruments(self):
        mapping = {}
        for exchange, name in (("NFO", "NIFTY"), ("BFO", "SENSEX")):
            with urlopen("https://api.kite.trade/instruments/"+exchange, timeout=15) as response:
                for r in csv.DictReader(io.TextIOWrapper(response, encoding="utf8")):
                    if r["name"] == name and r["instrument_type"] in ("CE", "PE"):
                        identity = name, r["expiry"], float(r["strike"]), r["instrument_type"]
                        mapping[identity] = int(r["instrument_token"])
        return mapping

    def run(self):
        failures = 0
        mapping = {}
        while not self.stop.is_set():
            try:
                self.status = "Connecting"
                mapping = mapping or self.instruments()
                with connect("wss://ws.kite.trade?"+urlencode(self.auth),
                             open_timeout=8, close_timeout=1) as ws:
                    subscribed = set()
                    while not self.stop.is_set():
                        with self.lock:
                            tokens = {mapping[i]: k for i,k in self.wanted.items() if i in mapping}
                        extra = sorted(tokens.keys()-subscribed)
                        if extra:
                            ws.send(json.dumps(dict(a="subscribe", v=extra)))
                            ws.send(json.dumps(dict(a="mode", v=["full", extra])))
                            subscribed.update(extra)
                        frame = ws.recv(timeout=12)
                        with self.lock:
                            for token, q in packets(frame):
                                if token in tokens:
                                    self.latest[tokens[token]] = q
                                    if self.tape:
                                        self.tape.push(tokens[token], q["ms"], q["traded"], q["ltp"], backup=True)
                                    self.status = "Live"
                                    failures = 0
            except Exception as exc:
                self.status = "Reconnecting (" + type(exc).__name__ + ")"
                with self.lock:
                    self.latest.clear()
                self.stop.wait(reconnect_delay(failures))
                failures += 1


def apply_quotes(rows, keys, stream, kite, rest, now):
    counts = Counter()
    for row in rows:
        for side, field in (("CE", "call_options"), ("PE", "put_options")):
            key = keys.get((float(row["strike_price"]), side))
            if not key:
                continue
            data = dict((row.get(field) or {}).get("market_data") or {})
            source, q = choose(stream.get(key, {}).get("quote"), kite.get(key), rest.get(key), now)
            counts[source] += 1
            if q:
                data.update(q)
            else:
                data.update(bid_price=0, ask_price=0, bid_qty=0, ask_qty=0)
                latest = rest.get(key) or stream.get(key, {}).get("quote") or kite.get(key)
                data["quote_issue"] = ("broker prices disagree" if source == "disagreement"
                                       else quote_issue(latest, now))
            data["source"] = source
            row[field] = {**(row.get(field) or {}), "market_data": data}
    return dict(counts)
