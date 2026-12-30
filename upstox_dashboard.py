"""Local NIFTY and SENSEX monitor. Only Upstox market-data GET requests are used."""
import argparse
from contextlib import contextmanager
import paper_history
import crude_mini
import mini_signals
from strike_scan import StrikeScan
from live_quotes import quote as live_quote
from market_flow import LiveFlow, latest_sweep, sweep
from signal_alerts import SoundAlerts, live_alerts, preview_wav
import base64
import gzip
import hashlib
import json
from html import escape
from functools import lru_cache
import math
import os
import ssl
import sys
import time
import ema_strategy
import ema_comparison
from whatsapp_alerts import WhatsAppAlerts
import threading
from functools import lru_cache
import webbrowser
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from http.client import HTTPSConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, urlencode

from dashboard import chart, demo, trailing_display
from nifty import read as read_candles
from mysql_journal import JournalError, MiniArchive, local_journal
from nifty import PAPER_SESSIONS, entry_budget, Session, IST, MAX_SETUPS, MINUTE, SESSION_MINUTES, RISK_FRACTION, DAILY_LOSS_LIMIT, EARLY_RANGE_MINUTES, WINDOWS, parse_candles, simulate_indices, PAPER_CAPITAL, MAX_PURCHASE
from signal_strategies import PROFILES, MIN_RISK, MAX_RISK, MIN_GAIN, MAX_GAIN

INDEX = "NSE_INDEX|Nifty 50"
INDICES = {"NIFTY": INDEX, "SENSEX": "BSE_INDEX|SENSEX"}
# Algos competing for the shared daily signal budget in rolling paper mode.
STRATEGIES = ("rolling", "orb", "ema", "sweep", "burst", "vwap", "momentum", "pullback")
TOKEN_FILE = Path(__file__).with_name("upstox.token.local")
QUOTE_TOKEN_FILE = TOKEN_FILE.with_name("upstox.quotes.token.local")
DEFAULT_TOKEN = os.getenv("UPSTOX_TOKEN") or (TOKEN_FILE.read_text(encoding="utf-8-sig").strip() if TOKEN_FILE.exists() else "")
# Public Upstox BOD contract file: no token, no rate limit. Used for contract
# metadata when the Analytics Token is refused by the option contract API.
INSTRUMENTS_HOST = "assets.upstox.com"
INSTRUMENTS_PATH = "/market-quote/instruments/exchange/complete.json.gz"
INSTRUMENT_CACHE = Path(__file__).with_name("instruments.local.json")
INSTRUMENT_TTL = 12 * 3600       # the file is rebuilt every morning
QUOTE_TTL = 4                    # Expire before the next 20-second poll.
TEMPLATE = Path(__file__).with_name("upstox.html").read_text(encoding="utf-8-sig")
TEMPLATE = TEMPLATE.replace("/* strike renderer */", Path(__file__).with_name("strike_chart.js").read_text(encoding="utf8"))
SCRIPT = TEMPLATE.split("<script>", 1)[1].split("</script>", 1)[0]
SCRIPT_HASH = base64.b64encode(hashlib.sha256(SCRIPT.encode()).digest()).decode()


class DataError(Exception):
    """Only fixed, non-sensitive diagnostics may be displayed."""


class AuthError(DataError):
    """The token was refused by this endpoint, so a different source may answer."""


class NoSession(DataError):
    """The exchange has no session for this date, so quotes come from the last one."""


class Market:
    def __init__(self, token):
        if not token or not token.isascii() or not token.isprintable() or " " in token:
            raise DataError("Enter just the Upstox Analytics Token without a Bearer prefix.")
        self._token = token
        self._quote_token = None
        self._denied = {}
        self._ema_cache = {}
        self._wing_cache = {}
        self._contracts = {}
        self._quotes = {}
        self.index_quotes = {}
        self._bars = {}
        self.replay_cache = {}
        self.quote_view = None
        self._comparison = {}
        self._cache_day = None
        self._closed = {}
        self.scan_history = {}
        self.flow = None
        # Load trusted certificates once for all market data requests.
        self._tls = ssl.create_default_context()

    def reload_credentials(self):
        def read_token(variable, file):
            value = os.getenv(variable)
            if not value and file.is_file():
                value = file.read_text(encoding="utf-8-sig")
            value = (value or "").strip().removeprefix("Bearer ").strip()
            if value and value.isascii() and value.isprintable() and " " not in value:
                return value
            return None

        token = read_token("UPSTOX_TOKEN", TOKEN_FILE) or self._token
        quote_token = read_token("UPSTOX_QUOTE_TOKEN", QUOTE_TOKEN_FILE)
        if (token, quote_token) != (self._token, self._quote_token):
            if self.flow:
                self.flow.stop.set()
                self.flow = None
            self._token, self._quote_token = token, quote_token
            self._denied.clear()
            self._contracts.clear()
            self._quotes.clear()
            self._bars.clear()
            self._closed.clear()
            self.scan_history.clear()
            self.replay_cache.clear()
            self.quote_view = None
            self._comparison.clear()

    def begin_snapshot(self, day):
        if day != self._cache_day:
            self._wing_cache.clear()
            self._closed.clear()
            self.scan_history.clear()
            self.replay_cache.clear()
            self.quote_view = None
            self._comparison.clear()
        # Share spot/option bars within a refresh. Only past dates survive a refresh.
        self._bars = {k: v for k, v in self._bars.items()
                      if self._cache_day == day and k[1] < day and k[2] and v}
        self._cache_day = day

    def _get(self, path):
        # Quote credentials are never sent on candle requests or to any other host.
        if not path.startswith(("/v2/option/", "/v2/market-quote/", "/v3/feed/market-data-feed/authorize")):
            return self._request(path, self._token)
        endpoint = path.partition("?")[0]
        candidates = [self._quote_token, self._token] if self._quote_token else [self._token]
        failure = None
        for index, token in enumerate(dict.fromkeys(candidates)):
            key = endpoint, index
            retry, message = self._denied.get(key, (0, ""))
            if endpoint != "/v2/option/contract" and time.monotonic() < retry:
                failure = AuthError(message)
                continue
            try:
                data = self._request(path, token)
            except AuthError as exc:
                self._denied[key] = time.monotonic()+60, str(exc)
                failure = exc
                continue
            self._denied.pop(key, None)
            return data
        raise failure

    def _request(self, path, token):
        conn = HTTPSConnection("api.upstox.com", timeout=8, context=self._tls)
        try:
            conn.request("GET", path, headers={"Accept": "application/json",
                                              "Content-Type": "application/json",
                                              "Authorization": "Bearer " + token})
            response = conn.getresponse()
            if response.status != 200:
                hint = {401: "Check your Upstox Analytics Token.",
                        403: "Check Upstox market data permissions.",
                        429: "Rate limit reached. Retry later."}
                error = AuthError if response.status in (401, 403) else DataError
                raise error(f"Upstox HTTP {response.status}. " +
                            hint.get(response.status, "Market data unavailable."))
            body = json.load(response)
            if body["status"] != "success":
                raise DataError("Upstox could not return market data.")
            return body["data"]
        finally:
            conn.close()

    def _download_instruments(self):
        """Read the public BOD contract file. It needs no token and counts no quota."""
        conn = HTTPSConnection(INSTRUMENTS_HOST, timeout=60)
        try:
            conn.request("GET", INSTRUMENTS_PATH, headers={"User-Agent": "VS_ALGO_TRADING/1.0",
                                                           "Accept-Encoding": "gzip"})
            response = conn.getresponse()
            if response.status != 200:
                error = AuthError if response.status in (401, 403) else DataError
                raise error(f"Upstox HTTP {response.status}. Instrument file unavailable.")
            raw = gzip.decompress(response.read())
        finally:
            conn.close()
        rows = {}
        for row in json.loads(raw):
            index = row.get("underlying_key")
            if index not in INDICES.values() or row.get("instrument_type") not in ("CE", "PE"):
                continue
            stamp = row.get("expiry")
            if not isinstance(stamp, (int, float)):
                continue
            rows.setdefault(index, []).append({
                "underlying_key": index,
                "expiry": datetime.fromtimestamp(stamp / 1000, timezone.utc).date().isoformat(),
                "strike_price": row["strike_price"],
                "instrument_type": row["instrument_type"],
                "instrument_key": row["instrument_key"],
                "lot_size": row["lot_size"]})
        if not rows:
            raise DataError("Upstox returned no option contracts.")
        return rows

    def _instrument_rows(self, index, refresh=False):
        payload = None
        if not refresh:
            try:
                payload = json.loads(INSTRUMENT_CACHE.read_text(encoding="utf-8"))
                if time.time() - payload.get("fetched", 0) > INSTRUMENT_TTL:
                    payload = None
            except (ValueError, OSError, AttributeError):
                payload = None
        if payload is None:
            try:
                rows = self._download_instruments()
            except (OSError, HTTPException, gzip.BadGzipFile, KeyError, TypeError):
                rows = None
            if rows:
                payload = {"fetched": time.time(), "rows": rows}
                try:
                    INSTRUMENT_CACHE.write_text(json.dumps(payload), encoding="utf-8")
                except OSError:
                    pass
            else:
                try:  # keep working from the last file the download succeeded for
                    payload = json.loads(INSTRUMENT_CACHE.read_text(encoding="utf-8"))
                except (ValueError, OSError, AttributeError):
                    payload = None
        rows = (payload or {}).get("rows", {}).get(index)
        if not rows:
            raise DataError("No option contracts available for this index.")
        return rows

    def _contracts_at(self, expiry, index):
        rows = self._instrument_rows(index)
        wanted = expiry.isoformat()
        if not any(row["expiry"] == wanted for row in rows):
            rows = self._instrument_rows(index, refresh=True)
        return [row for row in rows if row["expiry"] == wanted]

    def contracts(self, day, index=INDEX):
        if (index, day) not in self._contracts:
            try:
                rows = self._get("/v2/option/contract?" + urlencode({"instrument_key": index}))
            except AuthError:
                # The Analytics Token is refused here, so read the public contract file.
                rows = self._instrument_rows(index)
                if not any(date.fromisoformat(r["expiry"]) >= day for r in rows):
                    rows = self._instrument_rows(index, refresh=True)
            valid = [r for r in rows if r["underlying_key"] == index and
                     date.fromisoformat(r["expiry"]) >= day]
            if not valid:
                raise DataError("No active option contracts returned.")
            expiry = min(date.fromisoformat(r["expiry"]) for r in valid)
            self._contracts[index, day] = expiry, [r for r in valid if r["expiry"] == expiry.isoformat()]
        return self._contracts[index, day]

    def chain(self, expiry, index=INDEX, day=None):
        try:
            rows = self._get("/v2/option/chain?" + urlencode(
                {"instrument_key": index, "expiry_date": expiry.isoformat()}))
        except AuthError:
            return self._chain_from_candles(expiry, index, day or date.today())
        return [r for r in rows if r["underlying_key"] == index and r["expiry"] == expiry.isoformat()]

    def index_closes(self):
        """Derive the comparison close from the same quote as its daily move."""
        now = datetime.now(IST)
        regular = self._cache_day == now.date() and SESSION_OPEN <= (now.hour, now.minute) < (15, 30)
        closes = {}
        self.index_quotes = {}
        if regular and self._comparison:
            return self._comparison.copy()
        query = urlencode({"instrument_key": ",".join(INDICES.values())})
        try:
            quotes = self._get("/v2/market-quote/quotes?" + query)
            for key in INDICES.values():
                item = quotes.get(key.replace("|", ":"), {})
                self.index_quotes[key] = item
                price, change = item.get("last_price"), item.get("net_change")
                if all(isinstance(v, (int, float)) and math.isfinite(v) for v in (price, change)):
                    if price > 0 and price > change:
                        closes[key] = round(price - change, 2)
        except (DataError, OSError, HTTPException, ValueError, TypeError, AttributeError, KeyError):
            pass  # Optional display data must never interrupt signal processing.
        if regular and len(closes) == len(INDICES):
            self._comparison = closes.copy()
        return closes

    def verified_quotes(self, keys):
        if not keys:
            return {}
        result = {k: dict(issue="contract absent from REST response") for k in keys}
        try:
            quotes = self._get("/v2/market-quote/quotes?" + urlencode({"instrument_key": ",".join(keys[:100])}))
        except AuthError:
            return {k: dict(issue="REST quote access denied") for k in keys}
        except (DataError, OSError, HTTPException):
            return {k: dict(issue="REST quote request failed") for k in keys}
        for item in quotes.values():
            if not isinstance(item, dict) or item.get("instrument_token") not in result:
                continue
            key = item["instrument_token"]
            depth = item.get("depth")
            if not isinstance(depth, dict) or not depth.get("buy") or not depth.get("sell"):
                result[key] = dict(issue="REST missing bid/ask depth")
                continue
            try:
                buy, sell = depth["buy"][0], depth["sell"][0]
                stamp = str(item["timestamp"])
                ms = int(stamp) if stamp.isdigit() else int(datetime.fromisoformat(stamp).timestamp()*1000)
                result[key] = live_quote(
                    ms, float(buy["price"]), float(sell["price"]), int(buy["quantity"]),
                    int(sell["quantity"]), float(item["last_price"]), int(item["last_trade_time"]),
                    item.get("oi"))
            except (KeyError, IndexError, TypeError, ValueError, OverflowError):
                result[key] = dict(issue="invalid REST price or timestamp")
        return result

    def fill_depth(self, contracts, rows, strike):
        """Use full market depth for the exact opening strike, even after spot moves."""
        row = next((r for r in rows if float(r["strike_price"]) == strike), None)
        if row is None:
            row = {"strike_price": strike}
            rows.append(row)
        missing = {}
        for contract in contracts:
            if float(contract["strike_price"]) != strike:
                continue
            side = "call_options" if contract["instrument_type"] == "CE" else "put_options"
            data = (row.get(side) or {}).get("market_data") or {}
            if not (0 < float(data.get("bid_price") or 0) <= float(data.get("ask_price") or 0)):
                missing[contract["instrument_key"]] = side
        if not missing:
            return None
        try:
            quotes = self._get("/v2/market-quote/quotes?" + urlencode({"instrument_key": ",".join(missing)}))
        except AuthError:
            return "quote authorization denied"
        except (DataError, OSError, HTTPException):
            return "depth request failed"
        for quote_data in quotes.values():
            side = missing.get(quote_data.get("instrument_token"))
            depth = quote_data.get("depth") or {}
            if not side or not depth.get("buy") or not depth.get("sell"):
                continue
            stamp = datetime.fromtimestamp(float(quote_data.get("timestamp") or 0)/1000, IST)
            observed = datetime.now(IST)
            if stamp.replace(second=0, microsecond=0) != observed.replace(second=0, microsecond=0):
                continue
            row[side] = {"market_data": {"bid_price": depth["buy"][0]["price"],
                                         "ask_price": depth["sell"][0]["price"]}}
        return None

    def last_session(self, key, day):
        """Bars of the most recent session on or before the day, within a week."""
        now = datetime.now(IST)
        # Before the session, avoid two empty intraday/history requests per symbol.
        if day == now.date() and (now.hour, now.minute) < MONITOR_START:
            day -= timedelta(days=1)
        for back in range(7):
            stamp = day - timedelta(days=back)
            bars = self.candles(key, stamp, historical=stamp != datetime.now(IST).date())
            if bars:
                return bars, stamp
        return {}, day

    def _last_close(self, key, day):
        """Latest close for a key, stepping back over weekends and holidays."""
        bars, _ = self.last_session(key, day)
        return bars[max(bars)][3] if bars else None

    def _premium(self, contract, day):
        """Reuse the last close for nearby requests within a polling cycle."""
        key = contract["instrument_key"]
        cached = self._quotes.get((key, day))
        if cached and time.monotonic() - cached[0] < QUOTE_TTL:
            return cached[1]
        value = self._last_close(key, day)
        self._quotes[key, day] = (time.monotonic(), value)
        return value

    def _chain_from_candles(self, expiry, index, day):
        """Option chain built from the public contract file and 1-minute candles.

        Used whenever the Analytics Token is refused by the chain API.
        """
        spot = self._last_close(index, day)
        if spot is None or not math.isfinite(spot) or spot <= 0:
            raise DataError("No valid spot price.")
        contracts = self._contracts_at(expiry, index)
        nearby = sorted({row["strike_price"] for row in contracts},
                        key=lambda strike: (abs(strike - spot), strike))[:7]
        pairs = []
        for strike in nearby:
            pair = {row["instrument_type"]: row for row in contracts
                    if row["strike_price"] == strike}
            if "CE" in pair and "PE" in pair:
                pairs.append((strike, pair))
        if not pairs:
            raise DataError("No option chain returned.")

        # Each request owns its HTTPS connection. Consume futures in strike order.
        with ThreadPoolExecutor(max_workers=3) as pool:
            quotes = {
                (strike, side): pool.submit(self._premium, pair[side], day)
                for strike, pair in pairs for side in ("CE", "PE")
            }
            return [dict(
                strike_price=strike, underlying_spot_price=spot,
                call_options={"market_data": {"ltp": quotes[strike, "CE"].result()}},
                put_options={"market_data": {"ltp": quotes[strike, "PE"].result()}})
                for strike, _ in pairs]

    def ema_seed(self, key, day, interval=1):
        """Cache both EMA states through the previous session, excluding today's bars."""
        now = time.monotonic()
        cached = self._ema_cache.get((key, interval))
        if cached and cached[0] == day and now < cached[1]:
            return cached[2]
        end, start = day-timedelta(days=1), day-timedelta(days=14)
        path = f"/v3/historical-candle/{quote(key, safe='')}/minutes/{interval}/{end}/{start}"
        seed = None
        try:
            bars = parse_candles(self._get(path)["candles"])
            count = 0
            for stamp in sorted(bars):
                if not (start <= stamp.date() <= end and SESSION_OPEN <= (stamp.hour, stamp.minute) < (15, 30)):
                    continue
                close = bars[stamp][3]
                if not count:
                    ema = smooth = close
                ema += (close-ema)*2/201
                smooth += (ema-smooth)*2/201
                count += 1
            if count:
                seed = [ema, smooth, count]
        except (DataError, OSError, HTTPException, KeyError, ValueError, TypeError, IndexError):
            pass  # Keep the chart available and retry missing history later.
        self._ema_cache[key, interval] = (day, float("inf") if seed else now+60, seed)
        return seed

    def wing_candles(self, key, now):
        # Reuse a completed prefix until the next bar is due. Retry delayed feeds.
        minute = now.replace(second=0, microsecond=0)
        end = min(minute, minute.replace(hour=15, minute=30))
        cached = self._wing_cache.get(key)
        if cached and cached[0] == end:
            return cached[1]
        bars = self.candles(key, now.date(), historical=now.date()!=datetime.now(IST).date())
        if end-MINUTE in bars:
            self._wing_cache[key] = end, bars
        return bars

    def candles(self, key, day, historical=False):
        cache_key = (key, day, historical)
        if self._cache_day is not None and cache_key in self._bars:
            return self._bars[cache_key]
        instrument = quote(key, safe="")

        def fetch(path):
            cutoff = datetime.now(IST).replace(second=0, microsecond=0)
            bars = parse_candles(self._get(path)["candles"])
            for stamp in list(bars):
                if stamp.date() != day:
                    del bars[stamp]
                    bars.volume.pop(stamp, None)
            if self._cache_day == day and not historical and bars:
                # Reuse only observed, completed bars for this instrument and day.
                # Never carry forward prices or turn a partial bar into a final bar.
                known = self._closed.setdefault(key, {})
                for stamp in bars:
                    if stamp < cutoff:
                        known[stamp] = (bars[stamp], bars.volume.get(stamp))
                for stamp, (ohlc, volume) in known.items():
                    if stamp not in bars:
                        bars[stamp] = ohlc
                        if volume is not None:
                            bars.volume[stamp] = volume
            if self._cache_day is not None:
                self._bars[cache_key] = bars
            return bars

        if historical:
            return fetch(f"/v3/historical-candle/{instrument}/minutes/1/{day}/{day}")
        bars = fetch(f"/v3/historical-candle/intraday/{instrument}/minutes/1")
        # After the close the intraday feed can be empty while the dated feed still has the day.
        if not bars and day.weekday() < 5:
            bars = fetch(f"/v3/historical-candle/{instrument}/minutes/1/{day}/{day}")
        return bars


def chain_table(rows, spot, breaks=(), previous_close=None):
    def quote(row, field, key):
        value = ((row.get(field) or {}).get("market_data") or {}).get(key)
        return value if isinstance(value, (int, float)) and math.isfinite(value) and value > 0 else 0

    def cell(row, side, field):
        price = quote(row, field, "ltp")
        close = quote(row, field, "close_price")
        flag = '<b class="profit" title="Above prior five sampled minute highs"> ↑</b>' if (
            float(row["strike_price"]), side) in breaks else ""
        amount = f"₹{price:,.2f}" if price else "—"
        change = "—"
        if price and close:
            pct = (price / close - 1) * 100
            color = "up" if pct > 0 else "down" if pct < 0 else ""
            change = f'<span class="{color}">{pct:+.2f}%</span>' if pct else "0.00%"
        streaming = ((row.get(field) or {}).get("market_data") or {}).get("streaming")
        marker = '<span title="Streaming quote within 5 seconds" style="color:#08b58a">● </span>' if streaming else ""
        return f'<td data-side="{side}" data-price="{price}">{marker}{amount}{flag}<small>{change}</small></td>'

    ordered = sorted(rows, key=lambda row: float(row["strike_price"]))
    atm = min(ordered, key=lambda row: abs(float(row["strike_price"]) - spot))
    marker = f"{spot:,.2f}"
    if previous_close and math.isfinite(previous_close) and previous_close > 0:
        delta = round(spot - previous_close, 2)
        marker += f"  {delta:+,.2f} ({abs(delta)/previous_close:.2%})"
    line = f'<tr class="spot-line"><td colspan="3"><span>{marker}</span></td></tr>'
    position = sum(float(row["strike_price"]) <= spot for row in ordered)
    fields = ("call_options", "put_options")
    peak = max(quote(row, field, "oi") for row in ordered for field in fields) or 1
    result = []
    for row in ordered:
        bars = "".join(f'<i style="width:{49*quote(row, field, "oi")/peak:.2f}%"></i>'
                       for field in fields)
        result.append(
            f'<tr class="{"atm" if row is atm else ""}">{cell(row, "CE", fields[0])}'
            f'<th scope="row" data-strike="{float(row["strike_price"]):g}"><span>{float(row["strike_price"]):,.0f}</span>'
            f'<div class="oi">{bars}</div></th>{cell(row, "PE", fields[1])}</tr>')
    result.insert(position, line)
    return "".join(result)


def _draw_candles(candles, geometry, offset=0):
    top, bottom, left, head, plot_h, step, body = geometry

    def y(price):
        return head + (top - price) * plot_h / (top - bottom)

    parts = []
    for i, (opening, high, low, close) in enumerate(candles, offset):
        px = left + (i + .5) * step
        color = "#087c66" if close >= opening else "#bd4552"
        parts.append(f'<line x1="{px:.1f}" y1="{y(high):.1f}" x2="{px:.1f}" '
                     f'y2="{y(low):.1f}" stroke="{color}"/>')
        hi, lo = y(max(opening, close)), y(min(opening, close))
        parts.append(f'<rect x="{px-body/2:.1f}" y="{hi:.1f}" width="{body:.1f}" '
                     f'height="{max(1.0, lo-hi):.1f}" fill="{color}"/>')
    return "".join(parts)


@lru_cache(maxsize=16)
def _completed_candles(candles, geometry):
    return _draw_candles(candles, geometry)


def canvas_chart(bars, seed=None, markers=None):
    """Send one set of candle data for the interactive main chart."""
    if not bars:
        return ""
    volume = getattr(bars, "volume", {})
    times = sorted(bars)
    if any(SESSION_OPEN <= (t.hour,t.minute) < (15,30) for t in times) and (times[-1].hour,times[-1].minute) <= (15,30):
        times = [t for t in times if SESSION_OPEN <= (t.hour,t.minute) < (15,30)]
    rows = [[f"{t.hour:02}:{t.minute:02}", *bars[t], volume.get(t)] for t in times]
    payload = json.dumps(rows, separators=(",", ":"), allow_nan=False)
    state = f' data-ema="{json.dumps(seed)}"' if seed else ""
    if markers:
        state += f" data-markers='{json.dumps(markers)}'"
    return ('<div role="img" aria-label="One-minute candles for the session">'
            f'<template data-session="{min(bars).date()}"{state}>{payload}</template></div>')


def index_chart(bars):
    """One-minute candlestick chart of an index session, in the page's chart style."""
    if not bars:
        return ""
    times = sorted(bars)
    top = max(bars[t][1] for t in times)
    bottom = min(bars[t][2] for t in times)
    if top == bottom and top > 0:
        top, bottom = top+.05, bottom-.05
    if not math.isfinite(top) or top <= bottom:
        return ""
    width, height = 900, 300
    left, right, head, foot = 6, 76, 14, 24
    plot_w, plot_h = width - left - right, height - head - foot
    step = plot_w / len(times)
    body = max(1.0, step * .7)

    def x(i):
        return left + (i + .5) * step

    def y(price):
        return head + (top - price) * plot_h / (top - bottom)

    # Reuse completed candles while the final candle is forming. A correction,
    # rescale or new minute changes the key, including all geometry inputs.
    geometry = (top, bottom, left, head, plot_h, step, body)
    history = tuple(tuple(bars[t]) for t in times[:-1])
    parts = [_completed_candles(history, geometry),
             _draw_candles((bars[times[-1]],), geometry, len(history))]
    last = bars[times[-1]][3]
    parts.append(f'<line x1="{left}" y1="{y(last):.1f}" x2="{width-right}" y2="{y(last):.1f}" '
                 f'stroke="#335fdb" stroke-dasharray="4 4"/>')
    parts.append(f'<text class="axis" x="{width-right+5}" y="{y(last)+5:.1f}" '
                 f'fill="#335fdb">{last:,.2f}</text>')
    parts.append(f'<text class="axis" x="{width-right+5}" y="{y(top)+12:.1f}" '
                 f'fill="#627184">{top:,.2f}</text>')
    parts.append(f'<text class="axis" x="{width-right+5}" y="{y(bottom)-4:.1f}" '
                 f'fill="#627184">{bottom:,.2f}</text>')
    # Use actual candles and preserve the first and latest timestamps.
    last_index = len(times) - 1
    count = min(8, last_index)
    for n in range(count + 1):
        i = round(last_index * n / count) if count else 0
        anchor = "start" if not n else "end" if n == count else "middle"
        px = left if not n else width-right if n == count else x(i)
        extra = " minor" if n % 2 and n < count and count > 4 else ""
        parts.append(f'<text class="tick{extra}" x="{px:.1f}" y="{height-6}" fill="#627184" '
                     f'text-anchor="{anchor}">{times[i]:%H:%M}</text>')
    stamps = ",".join(t.strftime("%H:%M") for t in times)
    return (f'<svg viewBox="0 0 {width} {height}" role="img" '
            f'data-session="{times[0].date()}" data-times="{stamps}" '
            f'aria-label="One-minute candles for the session">{"".join(parts)}</svg>')


def strike_band(contracts, atm):
    pairs = {}
    for contract in contracts:
        strike = float(contract["strike_price"])
        pairs.setdefault(strike, {})[contract["instrument_type"]] = contract
    levels = sorted(pairs)
    center = levels.index(atm)
    order = (center, center-1, center+1, center-2, center+2)
    return [(levels[i], pairs[levels[i]]) for i in order if 0 <= i < len(levels)]


def wing_file(directory, name, strike, side):
    return directory / f"{name}-{strike:g}-{side}.json"


def archive_wings(directory, wings):
    for name, pairs in wings.items():
        for strike, ce, pe, _ in pairs:
            for side, bars in (("CE",ce), ("PE",pe)):
                candles = [[t.isoformat(), *bars[t], bars.volume.get(t)] for t in sorted(bars)]
                paper_history.save_json(wing_file(directory,name,strike,side), {"data":{"candles":candles}})


def load_session(market, index, contracts, now):
    start = now.replace(hour=9, minute=15, second=0, microsecond=0)
    # The intraday feed only serves the current session, so any other day is history.
    historical = now.date() != datetime.now(IST).date()
    bars = market.candles(index, now.date(), historical=historical)
    if not bars:
        # No candles at all means the exchange is closed today, not a feed failure.
        raise NoSession("No session for this date.")
    if start not in bars:
        raise DataError("Today's 09:15 IST candle is unavailable.")
    opening = bars[start][0]
    strikes = [float(c["strike_price"]) for c in contracts]
    strike = min(strikes, key=lambda k: (abs(k-opening), k))
    pair = {c["instrument_type"]: c for c in contracts if float(c["strike_price"]) == strike}
    lot = int(pair["CE"]["lot_size"])
    if lot != pair["PE"]["lot_size"] or lot <= 0:
        raise DataError("Contract lot sizes are inconsistent.")
    label = f"<span>Strike <b>{strike:,.0f}</b></span><span>{lot} units</span><span>Index open {opening:,.2f}</span>"
    # Request option history only after the earliest possible breakout.
    ce, pe = {}, {}
    if now >= start + 16 * MINUTE:
        ce, pe = (market.candles(pair[side]["instrument_key"], now.date(), historical=historical)
                  for side in ("CE", "PE"))
    return label, (bars, ce, pe, lot), strike


def render_signal(label, session, ce, pe):
    result = session.latest
    badge = ""
    if result and "entry" in result:
        state = "Paper trade closed" if "exit" in result else "Paper position open"
        badge_class = "badge" if "exit" in result else "badge confirmed"
        badge = f'<span class="{badge_class}">{state}</span>'
    label = f'<div class="mini">{label}{badge}</div>'
    if session.watch_note:
        label += f'<p class="status"><strong>{session.watch_note}</strong></p>'
    notes = []
    if session.status and (session.trades or session.skipped):
        notes.append(session.status)
    if session.trades and session.skipped:
        notes.append(f'{len(session.skipped)} filtered · {session.skipped[-1]["status"]}')
    tail = "".join(f'<p class="status">{note}</p>' for note in notes)
    if len(session.trades) > 1:
        previous = ''.join(
            f'<tr><td>{t["side"]}</td><td>{t["entry_bar"]:%H:%M} ₹{t["entry"]:.2f}</td>'
            f'<td>{t["exit_bar"]:%H:%M} ₹{t["exit"]:.2f}</td><td>₹{t["net_inr"]:+,.2f}</td></tr>'
            for t in session.trades[:-1])
        tail += ('<details><summary>Earlier setups today</summary><table><thead><tr><th>Side</th>'
                  '<th>Buy</th><th>Sell</th><th>Net</th></tr></thead><tbody>' + previous +
                  '</tbody></table></details>')
    if not result:
        return label + "<h2>No trade</h2><p>No qualifying breakout before the entry cutoff.</p>"
    side = result.get("side", "")
    if "entry" not in result:
        extra = f'<p>Premium plus fees ₹{result["exposure_inr"]:,.2f}</p>' if "exposure_inr" in result else ""
        return label + f'<h2>{side} {result["status"]}</h2>' + extra + tail
    entry = result["entry"]
    risk, reward = result["stop_points"], result.get("target_points",0)
    trail, raised = trailing_display(result)
    target_note = f'From ₹{result["initial_target"]:.2f}' if result["target_changes"] else f'+{reward:g} pts'
    metrics = (f'<div class="metrics" data-setup="{len(session.trades)}" data-entry="{entry:.2f}" '
               f'data-stop="{risk:g}" data-target="{reward:g}">'
               f'<div class="entry" aria-label="Simulated BUY {side}">Buy {side}<b>₹{entry:.2f}</b><span>{result["entry_bar"]:%H:%M}</span></div>'
               f'<div class="risk" aria-label="Initial SL ₹{result["stop"]:.2f}">Initial SL<b>₹{result["stop"]:.2f}</b><span>−{risk:g} pts</span></div>'
               f'<div class="trail">Trailing SL<b>{trail}</b><span>{raised}</span></div>'
               + ('<div class="reward">Target<b>Unlimited</b><span>Dynamic trail</span></div>' if result.get('dynamic_exit') else
               f'<div class="reward" aria-label="Initial Target ₹{result["initial_target"]:.2f}, last target ₹{result["target"]:.2f}">Target<b>₹{result["target"]:.2f}</b><span>{target_note}</span></div>'))
    plot = ""
    if "exit" in result:
        reason = {"stop": "Stop", "trailing": "Trail", "target": "Target", "timeout": "Time",
                  "reversal": "EMA reversal" if "ema" in result else "Momentum reversal"}[result["reason"]]
        if result.get("session_close"):
            reason = "Session close"
        metrics += (f'<div aria-label="Simulated SELL {side}">Sell {side}<b>₹{result["exit"]:.2f}</b>'
                    f'<span>{result["exit_bar"]:%H:%M} · {reason}</span></div>')
        tone = "profit" if result["net_inr"] >= 0 else "loss"
        plot = (f'<div class="row caption">Premium · 1 min<b class="{tone}">Trade P&amp;L ₹{result["net_inr"]:+,.2f}</b></div>'
                f'<div class="chart">{chart(ce if side == "CE" else pe, result)}</div>')
    else:
        metrics += '<div>Sell<b>—</b><span>Pending</span></div>'
    gain = f'<span>Planned net target <b>INR {result["planned_gain"]:,.2f}</b></span>' if "planned_gain" in result else ""
    measure = (f'EMA 200 <b>{result["ema"]:.2f}</b>' if "ema" in result
               else f'ATR (5) <b>{result["atr"]:.2f}</b>')
    facts = (f'<div class="facts">{gain}<span>{measure}</span>'
             + ('' if result.get('dynamic_exit') else f'<span>Net reward/risk <b>{result["net_ratio"]:.2f}×</b></span>') +
             f'<span>Exposure <b>₹{result["exposure_inr"]:,.2f}</b></span>'
             f'<span>Planned risk <b>₹{result["planned_loss"]:,.2f}</b></span>'
             f'<span>Index P&amp;L <b>₹{session.net:+,.2f}</b></span></div>')
    return label + metrics + "</div>" + plot + facts + tail


EXIT_LABELS = {"stop": "Initial SL", "trailing": "Trailing SL", "target": "TR", "timeout": "Time"}


def points_label(points):
    value = round(points, 2)
    tone = "profit" if value > 0 else "loss" if value < 0 else "muted"
    text = f"{value:+.2f}" if value else "0.00"
    return f'<span class="{tone}">{text} pts</span>'


SIGNAL_HEADERS = ("Sl No", "Entry date &amp; time (IST)", "Signal", "Strike", "Buy",
                  "Initial SL", "Active SL", "Target", "Exit price", "Exit IST", "Net INR")
SIGNAL_HEADING = "".join(f"<th>{label}</th>" for label in SIGNAL_HEADERS)


def strike_rows(bars, day, *, demo_end=None):
    volume = getattr(bars, "volume", {})
    return [[t.strftime("%H:%M"), *bars[t],
             volume.get(t) if demo_end is None else 100*(12+(i*17)%37)+int(abs(bars[t][3]-bars[t][0])*1800)]
            for i, t in enumerate(sorted(bars))
            if t.date() == day and SESSION_OPEN <= (t.hour,t.minute) < (15,30) and (demo_end is None or t < demo_end)]


def timeframe_history(request, client):
    """Return earlier candles only. The plotted session is supplied by live updates."""
    scale, day_text, name, *option = request.split("/")
    day = date.fromisoformat(day_text)
    today = datetime.now(IST).date()
    if day > today or scale not in ("minutes", "days"):
        raise ValueError
    key = INDICES[name]
    if option:
        side, value, expiry_text = option
        if side not in ("CE", "PE"):
            raise ValueError
        expiry, contracts = client.contracts(today, key)
        if expiry.isoformat() != expiry_text:
            raise ValueError
        key = next((c["instrument_key"] for c in contracts
                    if c["instrument_type"] == side and float(c["strike_price"]) == float(value)), None)
        if not key:
            raise ValueError
    start = day-timedelta(days=14 if scale=="minutes" else 365)
    end = day-timedelta(days=1)
    path = f"/v3/historical-candle/{quote(key, safe='')}/{scale}/1/{end}/{start}"
    bars = parse_candles(client._get(path)["candles"])
    return [[t.strftime("%Y-%m-%d %H:%M"), *bars[t], bars.volume.get(t)]
            for t in sorted(bars) if start <= t.date() <= end and
            (scale=="days" or SESSION_OPEN <= (t.hour,t.minute) < (15,30))]


def chain_chart(request, client):
    name, side, value, expiry_text = request.split("/")
    day = datetime.now(IST).date()
    strike = float(value)
    if side not in ("CE", "PE") or not 0 < strike < 1_000_000:
        raise ValueError
    if name == "CRUDEOILM":
        expiry, _, contracts = crude_mini.contracts_for(day)
    else:
        expiry, contracts = client.contracts(day, INDICES[name])
    if expiry.isoformat() != expiry_text:
        raise ValueError
    key = next((c["instrument_key"] for c in contracts if c["instrument_type"] == side
                and float(c["strike_price"]) == strike), None)
    if not key:
        raise ValueError
    bars, session = client.last_session(key, day)
    return dict(rows=strike_rows(bars, session), day=session.isoformat(), seed=client.ema_seed(key, session))


def strike_chart(request, client):
    day_text, name, side, value, clock = request.split("/")
    day = date.fromisoformat(day_text)
    today = datetime.now(IST).date()
    strike = float(value)
    if (day > today or name not in INDICES or side not in ("CE", "PE")
            or not 0 < strike < 1_000_000 or len(clock) != 4 or not clock.isdigit()):
        raise ValueError
    stamp = datetime.strptime(clock, "%H%M") - MINUTE
    folder = paper_history.ROOT / day.isoformat()
    archived = paper_history.ROOT / "ema200" / day.isoformat()
    if (archived/"sessions.csv").is_file():
        state = json.loads((archived/"ema.json").read_text(encoding="utf8"))
        for level, initial in state.get("wings", {}).get(name, []):
            if level == strike:
                bars = read_candles(wing_file(archived, name, strike, side))
                return dict(rows=strike_rows(bars, day), seed=initial[0 if side=="CE" else 1])
        if state["strikes"][name] == strike:
            path = archived / (("sensex_" if name == "SENSEX" else "") + side.lower() + ".json")
            return dict(rows=strike_rows(read_candles(path), day), seed=state["seeds"][name][1 if side=="CE" else 2])
    if day < today:
        # Historical lookups must never silently roll to the current expiry.
        opening = list(folder.glob(f"{name}-????-??-??-{strike:g}.json"))
        path = folder / (("sensex_" if name == "SENSEX" else "") + side.lower() + ".json")
        if len(opening) == 1 and path.is_file():
            return dict(rows=strike_rows(read_candles(path), day))
        files = list((folder / "chain").glob(f"{name}-????-??-??-{stamp:%H%M}.json"))
        if len(files) != 1:
            return dict(rows=[])
        picks = json.loads(files[0].read_text(encoding="utf8"))[side]
        key = next((p[2] for p in picks if p[0] == strike), None)
        if not key:
            return dict(rows=[])
    client.reload_credentials()
    if day == today:
        _, contracts = client.contracts(day, INDICES[name])
        key = next((c["instrument_key"] for c in contracts if c["instrument_type"] == side
                    and float(c["strike_price"]) == strike), None)
    if not key:
        return dict(rows=[])
    rows = strike_rows(client.candles(key, day, historical=day < today), day)
    return dict(rows=rows, seed=client.ema_seed(key, day) if rows else None)


def signal_grid(sessions, strikes=None):
    trades = sorted(((t["entry_bar"], name, t) for name, day in sessions.items()
                     for t in day.trades if "entry_bar" in t), key=lambda item: item[0])
    if not trades:
        return ""
    rows = []
    for number, (when, name, trade) in enumerate(trades, 1):
        sold = trade["exit_bar"].strftime("%H:%M") if "exit_bar" in trade else "-"
        exit_price = f'{trade["exit"]:.2f}' if trade.get("exit") is not None else "-"
        if trade.get("ambiguous"):
            exit_price = f'<span title="both touched, SL assumed">{exit_price}</span>'
        net = f'{trade["net_inr"]:+,.2f}' if "net_inr" in trade else "-"
        amount = round(trade.get("net_inr", 0), 2)
        tone = "profit" if amount > 0 else "loss" if amount < 0 else "flat"
        pnl = f' data-pnl="{tone}"' if "net_inr" in trade else ""
        if trade.get("exit") is not None and "net_inr" in trade:
            pnl += f' data-net-paise="{round(amount * 100)}"'
        levels = "".join(f"<td>{trade[k]:.2f}</td>" if trade.get(k) is not None else "<td>Unlimited</td>" if trade.get("dynamic_exit") else "<td>-</td>"
                         for k in ("stop", "active_stop", "target"))
        strike = trade.get("strike", (strikes or {}).get(name))
        contract = f"{strike:,.0f}" if strike else "-"
        if strike and name in INDICES and trade["side"] in ("CE", "PE"):
            code = f'{when:%Y-%m-%d}/{name}/{trade["side"]}/{float(strike):g}/{when:%H%M}'
            replay_attr = ""
            if trade.get("replay"):
                details = {k:trade[k] for k in ("entry","stop","active_stop","target","exit","reason","setup")}
                details["sold"] = sold
                details["changes"] = [[datetime.fromisoformat(t).strftime("%H:%M"),v] for t,v in trade["stop_changes"]]
                replay_attr = 'data-replay="' + escape(json.dumps(details)) + '" '
            contract = (f'<button type="button" class="breakout-strike" data-trade="{code}" {replay_attr}'
                        f'aria-label="Show {name} {contract} {trade["side"]} chart at {when:%H:%M}">'
                        f'{contract}</button>')
        state = {"target": "target", "stop": "stop", "trailing": "stop",
                 "timeout": "partial", "reversal": "partial"}.get(trade.get("reason"), "open")
        marker = f' class="trade-{state}"'
        setup = f'<br>{escape(trade["setup"])}' if "ema" in trade else ""
        if trade.get("replay"):
            outcome = {"stop":"SL", "trailing":"Trailing SL", "target":"TR", "reversal":"EMA reversal", "timeout":"Time"}
            exit_price += f'<br>{outcome[trade["reason"]]}'
        rows.append(f'<tr{marker}><td>{number}</td><td>{when:%Y-%m-%d %H:%M}</td>'
                    f'<td>{name} {trade["side"]}{setup}</td><td>{contract}</td><td>{trade["entry"]:.2f}</td>'
                    f'{levels}<td>{exit_price}</td><td>{sold}</td><td{pnl}>{net}</td></tr>')
    replay_flag = ' data-replay-grid="true"' if trades[0][2].get("replay") else ""
    return (f'<div class="signal-grid"{replay_flag}><table><thead><tr>{SIGNAL_HEADING}'
            '</tr></thead><tbody>' + "".join(reversed(rows)) + '</tbody></table></div>')


def render_hits(sessions, strikes=None):
    """Group actual paper exits by cause, counting a raised stop only once."""
    if not any(session.trades for session in sessions.values()):
        return ""
    closed = [(name, t) for name, day in sessions.items() for t in day.trades if "exit" in t]

    def tally(reasons, index=None, side=None):
        moves = [t["exit"] - t["entry"] for name, t in closed
                 if t["reason"] in reasons and (index is None or name == index)
                 and (side is None or t["side"] == side)]
        return f'<b>{len(moves)}</b> {points_label(math.fsum(moves))}'

    exit_labels = dict(EXIT_LABELS)
    groups = [("SL hits", ("stop", "trailing")), ("TR hits", ("target",)), ("Time exits", ("timeout",))]
    if any(t["reason"] == "reversal" for _, t in closed):
        exit_labels["reversal"] = "Reversal"
        groups.append(("Reversals", ("reversal",)))
    summary = "".join(f'<div>{label} {tally(reasons)}</div>' for label, reasons in groups)
    rows = []
    for name, session in sessions.items():
        strike = (f'<small>Strike {strikes[name]:,.0f}</small>' if strikes and name in strikes
                  and not any("strike" in t for t in session.trades) else "")
        for side in ("CE", "PE"):
            entries = []
            for trade in session.trades:
                if trade.get("side") != side:
                    continue
                when = trade["entry_bar"].strftime("%H:%M") if "entry_bar" in trade else ""
                status = " · Open" if "exit" not in trade else ""
                contract = f'Strike {trade["strike"]:,.0f} / ' if "strike" in trade else ""
                entries.append(f'<div>{contract}<strong>₹{trade["entry"]:,.2f}</strong> <time>{when}{status}</time></div>')
            cells = "".join(f'<td data-label="{title}">{tally((r,), name, side)}</td>'
                            for r, title in exit_labels.items())
            rows.append(f'<tr><th scope="row">{name}{strike}</th><td class="side-{side}">{side}</td>'
                        f'<td class="buy-price">{"".join(entries) or "—"}</td>{cells}</tr>')
    headers = "".join(f'<th scope="col">{label}</th>' for label in exit_labels.values())
    return (f'<section class="hits" aria-label="Breakdown"><div class="hit-summary">{summary}</div><p class="hit-notice"></p>'
            f'<div class="hit-grid"><table><thead><tr><th scope="col">Index</th>'
            f'<th scope="col">Call / Put</th><th scope="col">Buy price · IST</th>{headers}</tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></div>'
            f'<div class="signal-list">{signal_grid(sessions, strikes)}</div>'
            '<p class="exit-notes">SL includes initial and trailing stops. TR means target reached. '
            'Points are exit minus entry per option unit, including simulated slippage and excluding fees. '
            'Buy prices are simulated option premiums. Only closed trades count toward exit totals.</p></section>')


MONITOR_START = (9, 0)
SESSION_OPEN = (9, 15)


def render_windows(sessions, now, unavailable=False, idle=False, *, paced=False, ema_only=False):
    start = now.replace(hour=9, minute=15, second=0, microsecond=0)
    trades = {}
    counts_by_window = Counter()
    for name, session in sessions.items():
        for trade in session.trades:
            window = trade["window"]
            counts_by_window[window] += 1
            if window not in trades or trade["entry_bar"] > trades[window][1]["entry_bar"]:
                trades[window] = name, trade
    events = {name: Counter(day.breakouts) for name, day in sessions.items()}
    checks = {name: Counter(i for i, _ in day.option_checks) for name, day in sessions.items()}
    ten_minute = {name: Counter(day.ten_minute_breaks) for name, day in sessions.items()}
    retests = {n: note for day in sessions.values() for n, note in day.retest_notes.items()}
    rejected = {t["window"]: t["status"].removeprefix("Skipped: ")
                for day in sessions.values() for t in day.skipped}
    rejections = [Counter() for _ in WINDOWS]
    for name, day in sessions.items():
        for item in day.skipped:
            reason = item["status"].removeprefix("Skipped: ")
            rejections[item["window"]][name, reason] += 1
    halted = next((day.status for day in sessions.values()
                   if day.status.startswith("Daily loss limit")), "")
    cells = []
    for n, (left, right) in enumerate(WINDOWS):
        if paced:
            right = min(right, PAPER_SESSIONS[-1][1])
        begin, end = start + left * MINUTE, start + right * MINUTE
        if n == 0:
            begin = start.replace(hour=MONITOR_START[0], minute=MONITOR_START[1])
        if n in trades:
            name, trade = trades[n]
            state = f'#{trade["signal_no"]} {name} {trade["side"]}'
            if "strike" in trade:
                state += f' {trade["strike"]:,.0f}'
            if "score" in trade:
                state += f' | {trade["score"]}/100'
            note = f'{trade["entry_bar"]:%d %b %Y %H:%M} IST · Buy ₹{trade["entry"]:.2f}'
            if "exit" in trade:
                outcome = "Reversal" if trade["reason"] == "reversal" else EXIT_LABELS[trade["reason"]]
                note += f'<span class="outcome">{outcome} {points_label(trade["exit"] - trade["entry"])}</span>'
            else:
                note += '<span class="outcome">Open</span>'
            style = "filled" if "exit" in trade else "filled confirmed"
        elif unavailable or idle or now.weekday() >= 5:
            note = "Feed paused" if unavailable else "Weekend" if now.weekday() >= 5 else "No session"
            state, style = "SKIP", "skip"
        elif begin <= now < start:
            state, note, style = "WATCH", "Pre-open checks", "watch"
        elif halted and n > max(trades, default=-1):
            state, note, style = "SKIP", halted, "skip"
        elif now >= end:
            state, note, style = "SKIP", rejected.get(n, retests.get(n, "No qualifying signal")), "skip"
        elif now < begin:
            state, note, style = "NEXT", "Scheduled", "next"
        else:
            state, note, style = "WATCH", rejected.get(n, "Checking signals"), "watch"
        if unavailable or idle or now < begin or now.weekday() >= 5:
            counts = '<div class="counts">Signals —</div>'
        else:
            count = counts_by_window[n]
            raw = sum(c[n, side] for c in events.values() for side in ("CE", "PE"))
            incomplete = any(n in day.incomplete_windows for day in sessions.values())
            raw_label = "Breakouts —" if incomplete else f'{raw} breakout{"s" if raw != 1 else ""}'
            breakdown = "".join(f'<div>{name} · incomplete</div>' if n in sessions[name].incomplete_windows
                                else f'<div>{name} · {c[n, "CE"]} CE / {c[n, "PE"]} PE'
                                f'<br>10m · {ten_minute[name][n, "CE"]} CE / {ten_minute[name][n, "PE"]} PE'
                                f'<br>Option checks · {checks[name][n]}</div>'
                                for name, c in events.items())
            if ema_only:
                raw_label = f"{raw} EMA setups"
                breakdown = "".join(f'<div>{name} | {c[n,"CE"]} CE / {c[n,"PE"]} PE</div>'
                                    for name,c in events.items())
            if rejections[n]:
                breakdown += '<div>Skipped checks</div>' + "".join(
                    f'<div>{name} · {qty} × {escape(reason)}</div>'
                    for (name, reason), qty in rejections[n].most_common())
            counts = (f'<details class="counts"><summary><strong>{count} signal{"s" if count != 1 else ""}</strong>'
                      f'<span>{raw_label}</span></summary>'
                      f'<div class="split">{breakdown}</div></details>')
        cells.append(f'<li class="{style}"><time>{begin:%H:%M}<span>–{end:%H:%M}</span></time>'
                     f'<b>{state}</b><span>{note}</span>{counts}</li>')
    return "".join(cells)


def session_targets(sessions, now, ema_only=False):
    start = now.replace(hour=9, minute=15, second=0, microsecond=0)
    entries = [(t["entry_bar"] - start)//MINUTE for day in sessions.values() for t in day.trades]
    cells = []
    for left, right, target in PAPER_SESSIONS:
        begin, end = start + left*MINUTE, start + right*MINUTE
        taken = sum(left <= m < right for m in entries)
        carry = max(0, entry_budget(left) - target - sum(m < left for m in entries))
        style = "next" if now < begin else "watch" if now < end else "filled" if taken else "skip"
        detail = "Scheduled" if now < begin else f"{carry} carried in"
        if ema_only:
            cells.append(f'<li class="{style}"><time>{begin:%H:%M}&ndash;{end:%H:%M}</time>'
                         f'<b>{taken} entries</b><span>EMA 200</span></li>')
            continue
        cells.append(f'<li class="{style}"><time>{begin:%H:%M}&ndash;{end:%H:%M}</time>'
                     f'<b>Target {target}</b><div>Trade signals: <strong>{taken}</strong></div>'
                     f'<span>{detail}</span></li>')
    return "".join(cells)


def completed_through(inputs, now):
    """Process only the common closed prefix. A trailing delay is not a data hole."""
    start = now.replace(hour=9, minute=15, second=0, microsecond=0)
    boundary = min(now.replace(second=0, microsecond=0), start + SESSION_MINUTES*MINUTE)
    if boundary < start + EARLY_RANGE_MINUTES*MINUTE:
        return now
    limit = boundary
    for name, series in inputs.items():
        for kind, candles in zip(("index", "CE", "PE"), series):
            if kind != "index" and boundary < start + 16*MINUTE:
                continue
            if not candles:
                raise DataError(f"{name} {kind} candles unavailable.")
            end = min(boundary, max(candles) + MINUTE)
            if boundary - end > 2*MINUTE:
                raise DataError(f"{name} {kind} delayed since {end:%H:%M} IST.")
            for k in range((end-start)//MINUTE):
                stamp = start + k*MINUTE
                if stamp not in candles:
                    raise DataError(f"{name} {kind} missing {stamp:%H:%M} IST candle.")
            limit = min(limit, end)
    return limit if limit < boundary else now


def dashboard_response(body, seeds, flow, now, *, stale=False):
    """Keep the analysis timestamp separate from the quote check on each request."""
    # Live overlays only write these dictionaries. Keep the shared snapshot
    # immutable across concurrent viewers without round-tripping through JSON.
    if isinstance(body, dict):
        data = dict(body, indices={name: dict(item) for name, item in body["indices"].items()})
        if "live_quotes" in body:
            data["live_quotes"] = body["live_quotes"].copy()
    else:
        data = json.loads(body)
    data["signal_time"] = data.get("signal_time", data["time"])
    data["time"] = now.strftime("%d %b %Y · %H:%M:%S IST")
    if now.weekday() >= 5 or (now.hour, now.minute) >= (15, 30):
        state = "Outside session"
    elif (now.hour, now.minute) < MONITOR_START:
        state = "Before market"
    elif (now.hour, now.minute) < SESSION_OPEN:
        state = "Pre-open"
    else:
        live_display(data, seeds, flow, now)
        state = "Streaming" if any(
            x.get("live", {}).get("index_ms") or x.get("live", {}).get("fresh_options")
            for x in data["indices"].values()) else "Awaiting fresh quotes"
    data["quote_status"] = state
    if data["signal_time"] == "Pending":
        data["signal_status"] = "Calculating signals"
    elif stale or data.get("day", now.date().isoformat()) != now.date().isoformat():
        data["signal_status"] = "Previous signals only"
        data["alerts"] = []
    elif state in ("Streaming", "Awaiting fresh quotes") and not data.get("signals_ready", True):
        data["signal_status"] = "Waiting for candles"
    else:
        data["signal_status"] = ""
    data["poll_seconds"] = {"Streaming": 1, "Pre-open": 5,
                            "Awaiting fresh quotes": 5}.get(state, 60)
    if data["signal_time"] == "Pending":
        data["poll_seconds"] = min(5, data["poll_seconds"])
    return json.dumps(data, ensure_ascii=False).encode()


def live_display(data, seeds, flow, now):
    """Overlay display-only ticks on a private copy of the paper snapshot."""
    ms = int(now.timestamp()*1000)
    if not flow or flow.day != now.date() or not SESSION_OPEN <= (now.hour, now.minute) < (15, 30):
        return
    indices, prices = flow.display()
    data.setdefault("live_quotes", {}).update(upstox=flow.status, kite=flow.kite.status)
    backup = flow.kite.snapshot()
    for name, seed in seeds.items():
        item = data["indices"][name]
        rows, keys, spot, reference, breaks, history, active, premium_history = seed
        tick = indices.get(INDICES[name])
        current = tick and 0 <= ms-tick[0] <= 5000 and tick[0]//60000 == ms//60000
        status = "Index snapshot"
        if current:
            stamp = datetime.fromtimestamp(tick[0]/1000, IST)
            minute = stamp.replace(second=0, microsecond=0)
            opened, high, low, spot = tick[1]
            item["price"] = f"{spot:,.2f}"
            bars = {t:b for t,b in history.items() if t < minute and t.date() == now.date()}
            if minute in history:
                opened, h, l, _ = history[minute]
                high, low = max(high, h), min(low, l)
            bars[minute] = opened, high, low, spot
            status = f"Live index {stamp:%H:%M:%S} IST"
            seed_state = item.get("ema_seed") if item.get("ema_day") == str(minute.date()) else None
            item["chart"] = (f'<div class="row caption">Index · 1 min candles<b>{status} · forming</b></div>'
                             f'{canvas_chart(bars, seed_state, item.get("markers"))}')
        fresh_count = 0
        premium = ""
        updated = []
        for base in rows:
            row = dict(base)
            updated.append(row)
            strike = float(row["strike_price"])
            for field, side in (("call_options", "CE"), ("put_options", "PE")):
                identity = strike, side
                key = keys.get(identity)
                sample = prices.get(key)
                alt = backup.get(key)
                if sample and 0 <= ms-sample[0] <= 5000:
                    sample_ms, candle, oi = sample
                    price = candle[3]
                elif alt and 0 <= ms-alt["ms"] <= 5000 and alt["ltp"] > 0:
                    sample_ms, candle = alt["ms"], None
                    price, oi = alt["ltp"], alt["oi"]
                else:
                    continue
                leg = row.get(field) or {}
                row[field] = dict(leg, market_data=dict(leg.get("market_data") or {},
                                                       ltp=price, oi=oi, streaming=True))
                fresh_count += 1
                if identity == active:
                    premium = f" · {strike:,.0f} {side} LTP ₹{price:,.2f}"
                    if candle and premium_history and sample_ms//60000 == ms//60000:
                        minute = now.replace(second=0, microsecond=0)
                        bars = {t:b for t,b in premium_history.items() if t < minute}
                        if minute in premium_history:
                            o, h, l, _ = premium_history[minute]
                            candle = o, max(h, candle[1]), min(l, candle[2]), price
                        bars[minute] = candle
                        item["signal"] += (f'<div class="row caption">{strike:,.0f} {side} premium'
                                           f'<b>1 min · forming</b></div>'
                                           f'<div class="chart">{index_chart(bars)}</div>')
        item["chain"] = chain_table(updated, spot, breaks, reference)
        item["live"] = dict(index_ms=tick[0] if current else None, fresh_options=fresh_count)
        item["signal"] = (f'<div class="mini"><span>{status} · {fresh_count} streaming options'
                          f'{premium}</span></div>' + item["signal"])



def snapshot_data(market, now, fees, slip, *, journal=None, feed="paper", confirmed=False, filtered=False, index_closes=None, auction_bars=None, active_from=None, display_seeds=None, publish_alerts=None, ema_history=False, ema_only=False):
    ema_seeds, higher, wings = {}, {}, {}
    if ema_only:
        filtered = confirmed = False
        ema_path = paper_history.ROOT / "ema200" / now.date().isoformat()

    strikes, contract_info = {}, {}
    warnings = []
    folder = paper_history.ROOT / now.date().isoformat()
    prices, expiries, chains, labels, inputs, errors = {}, {}, {}, {}, {}, {}
    charts, chart_days = {}, {}
    # Preserve the existing paper ledger on deployment day and earlier dates.
    paced = filtered and feed == "paper" and now.date() >= date(2026, 12, 24)
    scan = StrikeScan(folder, market, now.date(), require_verified=paced) if filtered and feed == "paper" else None
    clock = (now.hour, now.minute)
    preopen = now.weekday() < 5 and MONITOR_START <= clock < SESSION_OPEN
    trading_day = now.weekday() < 5 and clock >= SESSION_OPEN
    idle = False
    for name, index in INDICES.items():
        try:
            auction = (auction_bars or {}).get(name, {})
            levels = None
            auction_note = "Pre-open range unavailable"
            if auction:
                low = min(b[2] for b in auction.values())
                high = max(b[1] for b in auction.values())
                auction_note = f"09:00–09:15 · Low {low:,.2f} · High {high:,.2f} · {len(auction)}/15 min sampled"
                if low < high and len(auction) >= 2:
                    levels = (low, high)
                else:
                    auction_note += " · Insufficient movement or coverage"
            expiry, contracts = market.contracts(now.date(), index)
            expiries[name] = expiry.strftime("%d %b %Y")
            rows = market.chain(expiry, index, now.date())
            observed = datetime.now(IST)
            if not rows:
                raise DataError("No option chain returned.")
            spot = float(rows[0]["underlying_spot_price"])
            if not math.isfinite(spot) or spot <= 0:
                raise DataError("No valid spot price.")
            prices[name] = f"{spot:,.2f}"
            reference = (index_closes or {}).get(index)
            chains[name] = chain_table(rows, spot, previous_close=reference)
            if preopen:
                # No opening strike or regular-session candles exist yet.
                if scan:
                    if market.flow is None:
                        market.flow = LiveFlow(market)
                    picks = scan.record(name, expiry, None, None, rows, contracts, observed, fees, slip)
                    chains[name] = chain_table(rows, spot, scan.breaks[name], reference)
                    labels[name] = f'{len(rows)} strikes checked · Eligible quotes {len(picks["CE"])} CE / {len(picks["PE"])} PE'
                else:
                    labels[name] = f"{len(rows)} strikes checked"
                labels[name] += f"<br>{auction_note}"
                charts[name], chart_days[name] = auction, now.date()
                continue
            if trading_day:
                try:
                    labels[name], inputs[name], strikes[name] = load_session(market, index, contracts, now)
                    contract_info[name] = (expiry, strikes[name], inputs[name][3])
                    if ema_only:
                        band = strike_band(contracts, strikes[name])
                        instruments = [index]
                        wings[name] = []
                        higher[name] = market.ema_seed(index, now.date(), 5)
                        ema_seeds[name] = [market.ema_seed(index, now.date())]
                        for strike, pair in band:
                            if any(side not in pair or int(pair[side]["lot_size"]) != inputs[name][3]
                                   for side in ("CE","PE")):
                                raise DataError(f"Incomplete contract pair at {strike:g}")
                            keys = [pair[side]["instrument_key"] for side in ("CE","PE")]
                            instruments.extend(keys)
                            initial = [market.ema_seed(key, now.date()) for key in keys]
                            if strike == strikes[name]:
                                ema_seeds[name].extend(initial)
                            else:
                                calls, puts = ({}, {})
                                if clock >= (9,31):
                                    calls, puts = (market.wing_candles(key, now) for key in keys)
                                wings[name].append((strike,calls,puts,initial))
                        if clock < (15,30) and (monitor_flow := getattr(market, "flow", None)):
                            monitor_flow.subscribe(now.date(), instruments, {})
                        levels_text = " / ".join(f"{k:g}" for k,_ in sorted(band))
                        labels[name] += f"<span>1m index crossover | Premium confirmation required | 5m trend | CE + PE {levels_text}</span>"
                        if len(band) < 5:
                            warnings.append(f"{name} {len(band)}/5 strikes available")
                    if filtered:
                        bars = inputs[name][0]
                        bars.preopen_range = levels
                        bars.previous_close = market._last_close(index, now.date()-timedelta(days=1))
                        if not bars.previous_close:
                            raise DataError("Previous session close unavailable.")
                        issue = None if scan else market.fill_depth(contracts, rows, strikes[name])
                        if scan:
                            if (now.hour, now.minute) < (15,30) and market.flow is None:
                                market.flow = LiveFlow(market)
                            picks = scan.record(name, expiry, strikes[name], inputs[name], rows,
                                                contracts, observed, fees, slip, spot=spot, index_key=index)
                            metrics = scan.metrics[name]
                            chains[name] = chain_table(rows, spot, scan.breaks[name], reference or bars.previous_close)
                            labels[name] = (f'<span>{len(rows)} strikes | {2*len(rows)} CE/PE contracts</span>'
                                            f'<span>Spread and premium pass: {len(picks["CE"])} CE / {len(picks["PE"])} PE</span>')
                            allowed = scan.allowed[name]
                            call = f'{allowed["CE"]:,.0f}' if "CE" in allowed else "Unavailable"
                            put = f'{allowed["PE"]:,.0f}' if "PE" in allowed else "Unavailable"
                            labels[name] += f'<span>CE below ATM · {call} | PE above ATM · {put}</span>'
                            if name in scan.latest:
                                for side in ("CE", "PE"):
                                    if not picks[side]:
                                        issue_text = scan.rejection(name, scan.latest[name], side)
                                        labels[name] += f'<span>{side} skipped · {issue_text}</span>'
                            covered = sum("observed_ms" in x for x in metrics.values())
                            mode = market.flow.status if market.flow else "Closed"
                            labels[name] += f'<span>Depth {mode} | {covered}/{len(metrics)} fresh</span>'
                            if market.flow and name in market.flow.sources:
                                counts = market.flow.sources[name]
                                labels[name] += "<span>" + " | ".join(f"{k} {v}" for k,v in counts.items()) + "</span>"
                            if len(rows)*2 < len(contracts):
                                warnings.append(name + " partial chain")
                        labels[name] += f"<span>{auction_note}</span>"
                        if scan and name in scan.skipped:
                            warnings.append(name + " quote refresh crossed minute, sample skipped")
                        elif not paper_history.capture(folder, name, expiry, strikes[name],
                                                     inputs[name], rows, observed):
                            if not scan or (not any(picks.values()) and name not in scan.latest):
                                warnings.append(name + " " + (issue or "bid/ask unavailable"))
                except NoSession:
                    idle = True  # Exchange closed today; quotes already come from the last session.
            if display_seeds is not None and trading_day and rows:
                keys = {(float(c["strike_price"]), c["instrument_type"]): c["instrument_key"]
                        for c in contracts}
                display_seeds[name] = (rows, keys, spot, reference,
                                       scan.breaks.get(name, ()) if scan else ())
            # The chart shows this session when it loaded, otherwise the most recent one.
            try:
                charts[name], chart_days[name] = (
                    (inputs[name][0], now.date()) if inputs.get(name) and inputs[name][0]
                    else market.last_session(index, now.date()))
            except Exception:
                pass  # The chart is optional and must never pause the signals.
        except DataError as exc:
            errors[name] = str(exc)
        except (OSError, HTTPException, ValueError, KeyError, TypeError, IndexError, OverflowError):
            errors[name] = "Check network, candles and contract details."

    # Publish quote inputs before replay. Readers overlay ticks on private copies.
    monitor = display_seeds is not None and isinstance(market, Market) and feed == "paper"
    if monitor and display_seeds and not errors and not idle:
        pending = loading_snapshot(now)
        pending.update(loading=False, sound="Starting", time="Pending", total="Calculating signals...")
        seeds = {}
        for name, seed in display_seeds.items():
            pending["indices"][name].update(price=prices[name], expiry=expiries[name],
                chain=chains[name], signal="<h2>Calculating signals...</h2>")
            seeds[name] = seed + (dict(charts.get(name) or {}), None, None)
        market.quote_view = now.date(), json.dumps(pending).encode(), seeds

    # Never rebuild the shared risk ledger from only one feed after an outage.
    sessions = {}
    experiments = {}
    cutoff = now
    if trading_day and not errors and not idle:
        try:
            if filtered or ema_only:
                checked = dict(inputs)
                for name, pairs in wings.items():
                    for strike, ce, pe, _ in pairs:
                        checked[f"{name} {strike:g}"] = (inputs[name][0], ce, pe)
                cutoff = completed_through(checked, now)
                if cutoff < now:
                    warnings.append(f"Waiting for {cutoff:%H:%M} IST candles")
            if ema_only:
                session_file = ema_path / "ema.json"
                if feed == "paper" and session_file.exists():
                    state = json.loads(session_file.read_text(encoding="utf8"))
                    if state["strikes"] != strikes:
                        raise DataError("Opening ATM pair changed. EMA replay paused.")
                    ema_seeds = state["seeds"]
                    higher = state["higher"]
                    for name, pairs in wings.items():
                        saved = state["wings"][name]
                        if [x[0] for x in saved] != [x[0] for x in pairs]:
                            raise DataError("EMA strike band changed during replay.")
                        wings[name] = [(k,c,p,seed) for (k,c,p,_),(_,seed) in zip(pairs,saved)]
                experiments = {
                    mode: ema_strategy.simulate(inputs, strikes, ema_seeds, cutoff, fees, slip,
                                                mode, higher=higher, wings=wings)
                    for mode in ema_strategy.INDEX_SETUPS
                }
                sessions = experiments["break_next"]
            else:
                sessions = simulate_indices(inputs, fees, slip, as_of=cutoff, confirmed=confirmed, filtered=filtered,
                                            enhanced=filtered, rupee_exits=feed in ("paper", "sample"), scan=scan,
                                            rolling=filtered, active_from=active_from, paced=paced,
                                            replay_cache=market.replay_cache if monitor and scan else None,
                                            strategies=STRATEGIES if filtered else None)
        except (OSError, HTTPException):
            errors["Session"] = "Strike history unavailable. Retrying."
        except DataError as exc:
            errors["Session"] = str(exc)
        except (ValueError, KeyError, TypeError, IndexError, OverflowError):
            errors["Session"] = "Missing or invalid candles or contract details."
    total = "Pre-open checks · Entries locked" if preopen else "Shared limits · Waiting for session"
    if errors:
        total = "Shared signals paused"
    elif sessions:
        count = sum(len(day.trades) for day in sessions.values())
        net = sum(day.net for day in sessions.values())
        losses = sum(day.losses for day in sessions.values())
        signals = (f"{count} confirmed " + ("entry" if count == 1 else "entries") if ema_only
                   else f"{count}/{MAX_SETUPS} entry signals")
        total = f"Combined · {signals} · Closed ₹{net:+,.2f} · Losses ₹{losses:,.2f}"

    if filtered:
        if scan and scan.sources:
            warnings.insert(0, " / ".join(
                f"{key} {len(scan.breaks[key])} above 5m sampled highs" if key in scan.ready
                else f"{key} collecting 5m prices" for key in scan.sources))
        if any("authorization denied" in w for w in warnings):
            if market._quote_token == market._token:
                warnings.append("Duplicate tokens. Run python setup_quotes.py with a separate Upstox app token")
            else:
                warnings.append("Quote access denied. Check upstox.quotes.token.local")
        if active_from and (active_from.hour, active_from.minute) > (9, 30):
            warnings.append(f"Active from {active_from:%H:%M} IST")
        if sessions:
            remaining = MAX_SETUPS - count
            if not remaining:
                warnings.insert(0, "Daily goal reached")
            elif any(d.status.startswith("Daily loss limit") for d in sessions.values()):
                warnings.insert(0, "Risk halt")
            elif (now.hour, now.minute) >= (15, 20 if paced else 26):
                warnings.insert(0, "Entry period ended")
            else:
                if paced:
                    minute = (now - now.replace(hour=9, minute=15, second=0, microsecond=0)) // MINUTE
                    slots = max(0, entry_budget(minute) - count)
                    warnings.insert(0, f"{slots} available this session including carryover")
                warnings.insert(0, f"Daily goal {MAX_SETUPS} · {remaining} remaining")
        total = " | ".join(warnings + [total])
        if sessions and (cutoff.hour, cutoff.minute) >= (15, 30) and not (folder / "sessions.csv").exists():
            try:
                paper_history.archive(folder, inputs, fees, slip)
            except (OSError, ValueError):
                total += " | Replay archive failed"
    elif confirmed:
        total = "Experimental option confirmation | " + total
    # Publish before journal writes, charts and full-page rendering.
    saved_bc = (ema_only and feed == "paper" and clock >= (15,30)
                and any((ema_path/f"replay_BC_{kind}.json").exists() for kind in ("trailing","premium")))
    alerts = live_alerts(sessions, now) if feed == "paper" and cutoff == now and not saved_bc else []
    if feed in ("sample", "demo"):
        # Show the latest simulated entry even when the sample has already exited.
        for name, session in sessions.items():
            if not session.trades:
                continue
            trade = session.trades[-1]
            strike = trade.get("strike") or strikes[name]
            alerts.append(dict(kind="entry", index=name,
                               text=f'Test data | {trade["entry_bar"]:%H:%M} IST',
                               headline=f'{name} {trade["side"]} - {strike:,.0f} | Buy - {trade["entry"]:.2f}'
                                        f' | SL - {trade["stop"]:.2f}' + (' | Dynamic trail' if trade.get('dynamic_exit') else f' | TR - {trade["target"]:.2f}')))
    alert_version = time.time_ns() // 1000
    if publish_alerts is not None:
        publish_alerts(now.date(), alert_version, alerts)
    storage = "MySQL off"
    if ema_only:
        total = " | ".join(["EMA 200", *warnings, total])
        storage = "EMA paper ledger"
        if sessions and feed == "paper" and not saved_bc:
            directory = ema_path
            try:
                directory.mkdir(parents=True, exist_ok=True)
                trades = [dict(index=n, **t) for n,d in sessions.items() for t in d.trades]
                if not session_file.exists() and (trades or (cutoff.hour, cutoff.minute) >= (15,30)):
                    band_seeds = {n:[[k,seed] for k,_,_,seed in pairs] for n,pairs in wings.items()}
                    paper_history.save_json(session_file, dict(strikes=strikes, seeds=ema_seeds,
                                                              higher=higher, wings=band_seeds))
                paper_history.save_json(directory/"trades.json", json.loads(json.dumps(
                    dict(as_of=cutoff, fees=fees, slip=slip, net=sum(d.net for d in sessions.values()),
                         trades=sorted(trades, key=lambda t:t["signal_no"])), default=str)))
                if (cutoff.hour, cutoff.minute) >= (15, 30) and not (directory/"sessions.csv").exists():
                    archive_wings(directory, wings)
                    paper_history.archive(directory, inputs, fees, slip)
            except OSError:
                storage = "EMA ledger save failed"
            if journal and any(d.trades for d in sessions.values()):
                try:
                    journal.save(feed, cutoff, sessions, contract_info)
                    storage += " | MySQL saved"
                except JournalError:
                    storage += " | MySQL save failed"
    elif journal is not None:
        storage = "MySQL · waiting for complete data"
        if sessions and feed == "paper" and not any(day.trades for day in sessions.values()):
            storage = "MySQL | Waiting for first entry"
        elif sessions and not any(day.incomplete_windows for day in sessions.values()):
            try:
                journal.save(feed, cutoff, sessions, contract_info)
                storage = "MySQL · saved"
            except JournalError as exc:
                if feed == "demo":
                    raise
                print(str(exc), file=sys.stderr, flush=True)
                storage = "MySQL save failed · retry on refresh"
        elif feed == "demo":
            raise JournalError("Demo session incomplete. No breakdown saved.")

    indices = {}
    for name in INDICES:
        if errors:
            message = " ".join(f"{source}: {reason}" for source, reason in errors.items())
            signal = f"<h2>Signal paused</h2><p>{message}</p>"
        elif preopen:
            signal = (f'<h2>Pre-open checks</h2><p>{labels[name]}</p>'
                      '<p>Entries locked. Opening range starts at 09:15 IST.</p>')
        elif not trading_day or idle:
            signal = "<h2>Waiting for a regular session</h2><p>Quotes may be from the previous session.</p>"
        else:
            _, ce, pe, lot = inputs[name]
            day = sessions[name]
            if scan:
                last = min(cutoff.replace(second=0,microsecond=0) - MINUTE, max(inputs[name][0]))
                event = latest_sweep(inputs[name][0], last)
                label = "No liquidity sweep in last 5 closed bars"
                if event:
                    direction = "Bullish" if event["side"] == "CE" else "Bearish"
                    label = f'{direction} sweep | {event["level"]:,.2f} | {event["time"][11:16]} IST'
                events = [result for t in sorted(inputs[name][0]) if t <= last
                          and (result := sweep(inputs[name][0], t))]
                labels[name] += f'<span class="sweep">{label}</span>'
                if events:
                    recent = " | ".join(f'{x["time"][11:16]} {x["side"]} {x["level"]:,.2f}' for x in events[-3:])
                    labels[name] += f'<span>Today: {len(events)} sweeps. Latest: {recent} IST</span>'
            if day.watch:
                side, _ = day.watch
                if scan:
                    watch_label = (f"Candidate: {name} {day.watch_strike:,.0f} {side}"
                                   if day.watch_strike is not None else f"Rechecking {side} eligibility")
                    labels[name] += f"<span>{watch_label}</span>"
                option = ce if side == "CE" else pe
                for level, calls, puts, _ in wings.get(name, []):
                    if level == day.watch_strike:
                        option = calls if side == "CE" else puts
                stamp = cutoff.replace(second=0, microsecond=0) - MINUTE
                if not scan and stamp in option:
                    premium = option[stamp][3]
                    day.watch_note += (f" {day.watch_strike or strikes[name]:,.0f} {side} last close INR {premium:.2f}."
                                       f" One lot INR {premium*lot:,.2f} before fees.")
                if any(w in (name + " bid/ask unavailable", name + " quote authorization denied") for w in warnings):
                    day.watch_note += " Quote access unavailable. Entry blocked."
            if scan and day.trades:
                current = day.trades[-1]
                side = current["side"]
                strike = current["strike"]
                if current.get("setup"):
                    depth = f'{current["lookback"]}m ' if current.get("lookback") else ""
                    labels[name] += f'<span>{depth}{current["setup"]} · Level {current["breakout_level"]:,.2f}</span>'
                labels[name] += f'<span>Signal #{current["signal_no"]} | {strike:,.0f} {side}</span>'
                if side == "CE":
                    ce = scan.loaded.get((name, side, strike), ce)
                else:
                    pe = scan.loaded.get((name, side, strike), pe)
            if ema_only and day.trades:
                for level, calls, puts, _ in wings[name]:
                    if level == day.trades[-1]["strike"]:
                        ce, pe = calls, puts
                labels[name] += f'<span>{day.trades[-1]["setup"]}</span>'
            signal = render_signal(labels[name], sessions[name], ce, pe)
        if display_seeds is not None and name in display_seeds:
            active = premium_history = None
            if name in sessions:
                session = sessions[name]
                if session.trades and "exit" not in session.trades[-1]:
                    trade = session.trades[-1]
                    active = trade.get("strike"), trade["side"]
                    if scan:
                        series = scan.loaded.get((name, trade["side"], active[0]))
                        if series:
                            premium_history = {t:series[t] for t in sorted(series)[-30:]}
                elif session.watch:
                    active = session.watch_strike, session.watch[0]
            display_seeds[name] += (dict(charts.get(name) or {}), active, premium_history)
        markers = {}
        if ema_only and name in sessions:
            for trade in sessions[name].trades:
                for field, action in (("entry_bar","Buy"), ("exit_bar","Sell")):
                    if field in trade:
                        markers.setdefault(trade[field].strftime("%H:%M"), []).append([action,trade["side"],trade["strike"]])
        chart_html = ""
        seed_state = None
        if charts.get(name):
            if ema_only and name in ema_seeds:
                seed_state = ema_seeds[name][0]
            elif ema_history and not preopen:
                seed_state = market.ema_seed(INDICES[name], chart_days[name])
            label = "Today's session" if chart_days[name] == now.date() else "Last session"
            if preopen:
                label = "Pre-open samples"
            chart_html = (f'<div class="row caption">Index · 1 min candles<b>'
                          f'{label} · {chart_days[name]:%a %d %b %Y}</b></div>'
                          f'{canvas_chart(charts[name], seed_state, markers)}')
        indices[name] = dict(price=prices.get(name, "\u2014"), expiry=expiries.get(name, "\u2014"),
                             chain=chains.get(name, '<tr><td colspan="3">Unavailable</td></tr>'),
                             signal=signal, chart=chart_html, markers=markers, ema_seed=seed_state, ema_day=str(chart_days.get(name)))
    hits = render_hits(sessions, None if scan else strikes)
    if saved_bc:
        hits = replay_hits(now.date())
        total = "B primary | " + total + " | B and C replay below"
    elif ema_only and feed == "paper" and clock >= (15,30) and not hits:
        hits = replay_hits(now.date())
        if hits:
            total = "Original strategy: 0 entries | Showing replay" if sessions else "Showing saved replay"
    return dict(feed=feed, ema_only=ema_only, indices=indices,
                comparison=ema_comparison.comparison(experiments,now.date(),fees,slip), total=total, journal=storage, day=now.date().isoformat(),
                time=now.strftime("%d %b %Y \u00b7 %H:%M:%S IST"),
                targets=session_targets(sessions, now, ema_only),
                windows=render_windows(sessions, now, bool(errors), idle, paced=paced, ema_only=ema_only),
                alerts=alerts, alert_version=alert_version,
                signal_time=cutoff.strftime("%d %b %Y \u00b7 %H:%M:%S IST") if sessions else "Unavailable",
                signals_ready=bool(sessions) and cutoff == now,
                available=bool(sessions or hits), hits=hits)


def snapshot(market, now, fees, slip, *, journal=None, feed="paper"):
    data = snapshot_data(market, now, fees, slip, journal=journal, feed=feed)
    return render_page(data, fees, slip)


def mini_trade_table(session):
    if not session.trades:
        return ""
    rows = []
    for trade in reversed(session.trades):
        call = trade["side"] == "CE"
        option = "Call (CE)" if call else "Put (PE)"
        direction = "Bullish" if call else "Bearish"
        boundary = "high" if call else "low"
        setup = {"momentum": "breakout", "reversal": "reversal",
                 "continuation": "continuation", "retest": "retest"}[trade["setup"]]
        signal = (f'<strong>Buy {trade["strike"]:,.0f} {option}</strong>'
                  f'<span>{direction} {setup}</span>'
                  f'<span>{trade["lookback"]}-min {boundary} '
                  f'{"retested" if setup == "retest" else "broken"}</span>')
        state = {"target": "target", "stop": "stop", "timeout": "partial"}.get(trade.get("reason"), "open")
        exit_price = f'{trade["exit"]:.2f}' if trade.get("exit") is not None else "—"
        exit_time = f'{trade["exit_bar"]:%H:%M}' if "exit_bar" in trade else "—"
        cells = (trade["signal_no"], f'{trade["entry_bar"]:%Y-%m-%d}<span>{trade["entry_bar"]:%H:%M}</span>',
                 signal, f'{trade["strike"]:,.0f}', f'{trade["entry"]:.2f}', f'{trade["stop"]:.2f}',
                 f'{trade["active_stop"]:.2f}', f'{trade["target"]:.2f}',
                 exit_price, exit_time, f'{trade["net_inr"]:+,.2f}' if "net_inr" in trade else "—")
        rows.append(f'<tr class="trade-{state}">' + "".join(
            f'<td data-label="{label}">{value}</td>' for label, value in zip(SIGNAL_HEADERS, cells)) + '</tr>')
    return ('<div class="signal-grid"><table aria-label="Crude Oil Mini paper trades"><thead><tr>'
            + SIGNAL_HEADING
            + '</tr></thead><tbody>' + "".join(rows) + '</tbody></table></div>')


def mini_snapshot(market, detailed, paper=None):
    now = datetime.now(IST)
    market.reload_credentials()
    expiry, key, contracts = crude_mini.contracts_for(now.date())
    keys = [key]
    if detailed:
        keys.extend(c["instrument_key"] for c in contracts)
    values = crude_mini.quotes(market, keys)
    future = values[key]
    price = future["last_price"]
    if not math.isfinite(price) or price <= 0:
        raise DataError("MCX future price unavailable")
    result = dict(price=f"{price:,.2f}", expiry=expiry.strftime("%d %b %Y"))
    if not detailed:
        if paper:
            result.update(paper(market, key, future, contracts))
        return result
    previous = crude_mini.reference(future)
    rows = crude_mini.option_rows(contracts, values)
    result["chain"] = chain_table(rows, price, previous_close=previous)
    result["chart"] = ""
    try:
        bars, session_day = market.last_session(key, now.date())
        if bars:
            result["chart"] = (f'<div class="row caption">MCX future · 1 min<b>{session_day:%d %b %Y} IST</b></div>'
                               f'{canvas_chart(bars)}')
    except (DataError, OSError, HTTPException, ValueError, KeyError):
        result["chart"] = "<p>Futures chart unavailable.</p>"
    stats = future.get("ohlc") or {}
    move = f"{price-previous:+,.2f} ({(price-previous)/previous:+.2%})" if previous and previous > 0 else "—"
    metrics = [("Future", result["price"]), ("Change", move)]
    for field in ("open", "high", "low"):
        value = stats.get(field)
        metrics.append((field.title(), f"{value:,.2f}" if value else "—"))
    result["signal"] = (f'<div class="mini">MCX · {len(rows)} strikes · Lot {int(contracts[0]["lot_size"])}'
                        f' · Quote check {now:%H:%M:%S} IST</div>'
                        '<div class="metrics">' + "".join(f"<div>{label}<b>{value}</b></div>" for label,value in metrics)
                        + "</div>")
    return result


MINI_ENABLED = False


def banner_text(event):
    if "index" in event:
        hidden = "" if event["index"] == "NIFTY" else " hidden"
        return (f'<span data-example="{escape(event["index"])}"{hidden}>'
                f'<span class="trade-headline">{escape(event["headline"])}</span>'
                f' | {escape(event["text"])}</span>')
    headline = event.get("headline")
    if headline:
        return f'<span class="trade-headline">{escape(headline)}</span>' + escape(event["text"][len(headline):])
    return escape(event["text"])


def render_page(data, fees, slip):
    before, panel, after = TEMPLATE.split("<!-- panel -->")
    buttons, panels = [], []
    for name, item in data["indices"].items():
        active = name == "NIFTY"
        buttons.append(f'<button type="button" aria-controls="{name}" aria-pressed="{str(active).lower()}">'
                       f'{name}<strong>{item["price"]}</strong></button>')
        panels.append(panel.replace("@NAME", name).replace("@HIDDEN", "" if active else "hidden")
                      .replace("@EXPIRY", item["expiry"]).replace("@CHAIN", item["chain"])
                      .replace("@SIGNAL", item["signal"]).replace("@CHART", item["chart"]))
    if MINI_ENABLED and data.get("feed") == "paper":
        buttons.append('<button type="button" aria-controls="CRUDEOILM" aria-pressed="false">'
                       'Crude Oil Mini<strong>MCX</strong></button>')
        panels.append(panel.replace('id="@NAME"', 'id="CRUDEOILM"').replace("@NAME", "Crude Oil Mini")
                      .replace("@HIDDEN", "hidden").replace("@EXPIRY", "…").replace("@CHAIN", "")
                      .replace("@SIGNAL", "<p>Loading MCX quotes…</p>").replace("@CHART", ""))
    return ((before + "".join(panels) + after)
            .replace("@STRATEGIES", "EMA 200 | B next bar break | C retest | ATM +/- 2" if data.get("ema_only", True) else " \u00b7 ".join(escape(PROFILES[key]["label"]) for key in STRATEGIES))
            .replace("@EMA_STYLE",ema_comparison.STYLE)
            .replace("@BUTTONS", "".join(buttons)).replace("@TOTAL", data["total"])
            .replace("@BREAKDOWN_HIDDEN", "" if data["hits"] else "hidden").replace("@TARGETS", data.get("targets", "")).replace("@WINDOWS", data["windows"]).replace("@HITS", data["hits"])
            .replace("@POWER_STATUS", data.get("power", ""))
            .replace("@JOURNAL", data["journal"]).replace("@TIME", data["time"])
            .replace("@CHECKED", data["time"][-12:])
            .replace("@ALERTS", ("" if data.get("feed") in ("demo", "sample") else " / ").join(banner_text(e) for e in data.get("alerts", [])) or "No active paper setup")
            .replace("@ALERT_KIND", data["alerts"][0]["kind"] if data.get("alerts") else "")
            .replace("@SOUND", data.get("sound", "Off"))
            .replace("@DAY", data["day"])
            .replace("@CAPITAL", f"₹{PAPER_CAPITAL:,} capital · ₹{MAX_PURCHASE:,} purchase cap per trade"
                     if data.get("feed") in ("paper", "sample") else "₹10,000 demo capital")
            .replace("@BUDGET", f"{DAILY_LOSS_LIMIT:,}" if data.get("feed") in ("paper", "sample") else "2,000")
            .replace("@RISK", ("EMA 200 target unlimited. Exit on stop, EMA reversal or session close." if data.get("ema_only") else f"Planned risk INR {MIN_RISK} to {MAX_RISK}, initial net target INR {MIN_GAIN}–{MAX_GAIN} per trade, rounded to option ticks. No profit cap. Breakeven at INR 500 net, adaptive trailing at INR 700 net."
                               if data.get("feed") in ("paper", "sample") else f"Demo risk limit {RISK_FRACTION:.1%}."))
            .replace("@FEES", f"{fees:.2f}").replace("@SLIP", f"{slip:.2f}"))


def preview(fees, slip, *, journal=None, minutes=SESSION_MINUTES, paper_plan=False, scroll_test=False, ema_only=False):
    """Fictional sessions with non-overlapping call and put breakouts."""
    spot, ce, pe = demo(1)
    start = min(spot)
    sensex, _, put = demo(-1, 64)
    second_spot = {}
    second_put = {}
    for i in range(SESSION_MINUTES):
        t = start + i * MINUTE
        shifted = start + min(75, max(0, i-65)) * MINUTE
        source = sensex[t] if i < 20 else sensex[shifted]
        second_spot[t] = tuple(82000 + (v - 25000) * 3 for v in source)
        second_put[t] = put[shifted]
    if paper_plan:
        # Drive the actual simulator with a target, a stop and a smaller time exit.
        ce = ce.copy()
        ce[start + 26*MINUTE] = (32.75, 40, 32.5, 34.5)
        second_put[start + 90*MINUTE] = (58, 58.5, 40, 56.5)
        # Reset the index inside its opening range before the next breakout.
        for i in range(120, 140):
            spot[start + i*MINUTE] = (25000, 25001, 24999, 25000)
        for i in range(135, SESSION_MINUTES):
            price = 38 + min(10, max(0, i - 141)) * .6
            close = price + .6 if 141 <= i < 151 else price
            ce[start + i*MINUTE] = (price, close + .5, price - .5, close)
    session = {INDEX: spot, "NIFTYCE": ce, "NIFTYPE": pe,
               INDICES["SENSEX"]: second_spot, "SENSEXCE": second_put, "SENSEXPE": second_put}

    if ema_only:
        # Deterministic test candles. Both legs use the same engine as the paper feed.
        session = {}
        for name, key in INDICES.items():
            up = name == "NIFTY"
            base, direction = (25000, 1) if up else (82000, -1)
            session[key], rising, falling = {}, {}, {}
            for i in range(SESSION_MINUTES):
                t = start+i*MINUTE
                # Synthetic crosses followed by a next-bar break on alternating indices.
                offset = (i-(19 if up else 33)) % 28
                distance = -2 if offset in (10,27) and i<150 else 10 if offset==0 else 15 if offset==1 else 7
                level = base + direction*distance if i else base
                session[key][t] = (level, level+.2, level-.2, level)
                close = 70+i*.12
                touches = range(20 if up else 34, 152, 28)
                touch = i in touches
                if i+2 in touches:
                    close = 69
                rising[t] = (close, close+.1, 69 if touch else close-.05, close)
                opposing = 100-i*.1
                falling[t] = (opposing, opposing+.1, opposing-.1, opposing)
            session[name+"CE"], session[name+"PE"] = (rising, falling) if up else (falling, rising)

    class SampleMarket:
        def contracts(self, day, index):
            name, strike, lot, expiry = (("NIFTY", 25000, 50, 6) if index == INDEX
                                         else ("SENSEX", 82000, 20, 8))
            return date(2026, 1, expiry), [
                dict(strike_price=strike+offset*(50 if index==INDEX else 100),
                     instrument_type=side, instrument_key=name+side, lot_size=lot)
                for offset in (range(-2,3) if ema_only else [0]) for side in ("CE", "PE")]

        def chain(self, expiry, index, day=None):
            if index == INDEX:
                last, strikes = 25020, range(24850, 25200, 50)
                calls = (170.45, 121.15, 73.20, 38.00, 5.75, 1.65, .55)
            else:
                last, strikes = 81940, range(81600, 82300, 100)
                calls = (345, 253, 169, 89, 36, 12, 4)
            return [dict(strike_price=strike, underlying_spot_price=last,
                         call_options={"market_data": {"ltp": call}},
                         put_options={"market_data": {"ltp": call + strike - last}})
                    for strike, call in zip(strikes, calls)]

        def candles(self, key, day, historical=False):
            return session[key]

        def wing_candles(self, key, now):
            return session[key]

        def ema_seed(self, key, day, interval=1):
            price = session[key][start][3]
            return [price, price, 375]

    data = snapshot_data(SampleMarket(), start + minutes * MINUTE, fees, slip, journal=journal,
                         ema_only=ema_only, ema_history=ema_only, feed="sample" if paper_plan or ema_only else "demo", index_closes={INDEX: 24900, INDICES["SENSEX"]: 82300})
    if scroll_test:
        # UI fixtures only. Never feed these entries into the scanner or journal.
        fixtures = {name: Session() for name in INDICES}
        for i in range(10):
            name, strike, side = ("NIFTY", 25000, "CE") if i%2 == 0 else ("SENSEX", 82000, "PE")
            stamp = start + (21 + 13*i)*MINUTE
            price = session[name+side][stamp][0]
            trade = dict(entry_bar=stamp, strike=strike, side=side, entry=price,
                         stop=price-4, active_stop=price-4, target=price+6)
            if i == 9:
                data.update(hits=render_hits(fixtures), total="Breakout test", alerts=[], windows="")
            else:
                reason, change = (("target", 6), ("stop", -4), ("timeout", 1))[i%3]
                trade.update(exit_bar=stamp+5*MINUTE, exit=price+change, reason=reason,
                             net_inr=change*(50 if name=="NIFTY" else 20)-fees)
            fixtures[name].trades.append(trade)
    page = render_page(data, fees, slip)
    sounds = ('<div class="sound-preview" role="group" aria-label="Test trade sounds">'
              '<strong>Test sounds</strong>'
              '<button data-tone="watch">Watch trade</button>'
              '<button data-tone="entry">Entry trade</button>'
              '<button data-tone="raised">Active SL raised</button>'
              '<button data-tone="danger">Exit warning</button>'
              '<button data-tone="exit">Close trade</button>'
              '<span role="status">Click to listen</span></div>')
    page = page.replace('<div class="trade-heading">', sounds + '<div class="trade-heading">')
    if scroll_test:
        controls = ('<div class="scroll-test"><strong>Latest breakout · Use View all for history</strong>'
                    '<button id="simulate-breakout" type="button">Add breakout #10</button>'
                    '<a href="/demo/scroll">Reset</a></div>'
                    f'<template id="next-breakout">{render_hits(fixtures)}</template>')
        page = page.replace('<div id="live-hits">', controls + '<div id="live-hits">')
    samples = "".join(
        f'<template data-sample="{name}/{side}/{strike}">'
        + json.dumps(strike_rows(session[name+side], start.date(), demo_end=start+minutes*MINUTE))
        + '</template>'
        for name, strike in (("NIFTY", 25000), ("SENSEX", 82000)) for side in ("CE", "PE"))
    page = page.replace("</body>", samples + "</body>")
    return (page.replace('<body data-live>', '<body>')
            .replace("READ ONLY · PAPER SIGNALS", "OFFLINE DEMO · SYNTHETIC DATA")
            .replace("<time>Requested ", "<time>Sample session · ")
            .replace("Checks for confirmed alerts every second while visible. Request time is local, not an exchange timestamp. Prices can be delayed or from a prior session.",
                     "Static preview with fictional prices and lot size."))


def load_report(journal, feed, day):
    path = paper_history.ROOT / "ema200" / day.isoformat() / "trades.json"
    if feed == "paper" and path.exists():
        sessions = {name:Session() for name in INDICES}
        for trade in json.loads(path.read_text(encoding="utf8"))["trades"]:
            for field in ("entry_bar","exit_bar"):
                if field in trade:
                    trade[field] = datetime.fromisoformat(trade[field])
            sessions[trade.pop("index")].trades.append(trade)
        return sessions, {}
    if journal is None:
        return {}, {}
    return journal.load(feed, day)


def saved_report(journal, feed, day):
    sessions, strikes = load_report(journal, feed, day)
    if not sessions:
        raise JournalError(f"No {feed} breakdown saved for {day}.")
    style = TEMPLATE.split("<style>", 1)[1].split("</style>", 1)[0]
    title = "Synthetic demo" if feed == "demo" else "Upstox paper trades"
    breakdown = render_hits(sessions, strikes)
    net = sum(session.net for session in sessions.values())
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{title} · {day}</title><style>{style}</style></head><body>'
            f'<header><nav><strong>{title}</strong><time>{day} IST</time></nav></header>'
            f'<div class="bar">Saved breakdown · Closed ₹{net:+,.2f}</div>{breakdown}</body></html>')


def replay_hits(day):
    sessions = ema_comparison.saved_replay(paper_history.ROOT/"ema200"/day.isoformat())
    if not sessions:
        return ""
    count = sum(len(s.trades) for s in sessions.values())
    notice = f'Replay | {day} IST | {count} distinct replay trades. Select a strike to check SL and TR.'
    return render_hits(sessions).replace('<p class="hit-notice"></p>',f'<p class="hit-notice">{notice}</p>')


def daily_breakdown(journal, day):
    sessions, strikes = load_report(journal, "paper", day)
    html = render_hits(sessions, strikes)
    if not html:
        saved = replay_hits(day)
        return dict(title=f"Paper replay for {day} IST" if saved else "", html=saved)
    net = sum(session.net for session in sessions.values())
    return dict(title=f"Saved paper signals for {day} IST | Closed INR {net:+,.2f} | Other panels remain live",
                html=html)


@contextmanager
def prevent_idle_sleep(set_state=None):
    """Keep the monitor thread awake without requesting the display or changing the power plan."""
    if set_state is None:
        if sys.platform != "win32":
            yield False
            return
        import ctypes
        set_state = ctypes.windll.kernel32.SetThreadExecutionState
        set_state.argtypes = [ctypes.c_uint32]
        set_state.restype = ctypes.c_uint32
    continuous, system_required = 0x80000000, 0x00000001
    previous = set_state(continuous | system_required)
    try:
        yield bool(previous)
    finally:
        if previous:
            set_state(continuous | previous)


class SnapshotCache:
    """Publish complete snapshots atomically. Only one worker owns the market feed."""
    def __init__(self, build, label="Dashboard", *, session_aware=False):
        self.session_aware = session_aware
        self.idle = False
        self.viewer_until = 0
        self.label = label
        self.build = build
        self.lock = threading.Lock()
        self.current = None
        self.refresh = 0
        self.running = self.failed = False

    def get(self, *, viewer=False):
        with self.lock:
            now = time.monotonic()
            if viewer:
                # Cover one browser polling interval plus scheduling jitter.
                self.viewer_until = now + 75
            if self.session_aware:
                clock = datetime.now(IST)
                idle = clock.weekday() >= 5 or not MONITOR_START <= (clock.hour, clock.minute) <= (15, 35)
                if idle != self.idle:
                    self.refresh = 0
                    self.idle = idle
            if not self.running and now >= self.refresh:
                self.running = True
                threading.Thread(target=self._update, args=(now,), daemon=True).start()
            stale = self.failed or bool(self.current and now - self.current[0] >= (75 if self.idle else 15))
            return self.current, stale

    def _update(self, started):
        try:
            result = self.build()
        except Exception as exc:
            print(f"{self.label} refresh failed ({type(exc).__name__}), retrying.", file=sys.stderr, flush=True)
            with self.lock:
                self.refresh = time.monotonic() + 4
                self.failed = True
                self.running = False
            return
        with self.lock:
            self.current = started, result
            self.refresh = max(started + (60 if self.idle else (2 if self.session_aware else 4.5)), time.monotonic() + .25)
            self.running = self.failed = False


def loading_snapshot(now):
    return dict(feed="paper", day=now.date().isoformat(), time=now.strftime("%H:%M:%S IST"),
                total="Loading EMA 200...", journal="", targets=session_targets({}, now, True), windows=render_windows({}, now, ema_only=True),
                alerts=[], available=False, hits="", loading=True,
                indices={name: dict(price="...", expiry="...", signal="<h2>Loading quotes...</h2>",
                                    chain="", chart="") for name in INDICES})


def serve(market, args, journal=None):
    # Chart requests use separate API clients but reuse prior closes by contract and session.
    option_ema_cache = {}

    def option_client():
        client = Market(DEFAULT_TOKEN)
        client._ema_cache = option_ema_cache
        return client

    whatsapp = WhatsAppAlerts() if getattr(args, "whatsapp", False) else None
    sound = SoundAlerts()

    @lru_cache(maxsize=1)
    def demo_page(scroll_test=False):
        return preview(40, .05, minutes=SESSION_MINUTES, ema_only=True, scroll_test=scroll_test).encode()

    @lru_cache(maxsize=24)
    def history_bytes(request):
        client = option_client()
        client.reload_credentials()
        rows = timeframe_history(request, client)
        return json.dumps(rows, separators=(",", ":"), allow_nan=False).encode()

    # MCX quote work never blocks the paper scanner or shares its mutable feed state.
    mini_sound = SoundAlerts()
    mini_sound.lock = sound.lock
    if MINI_ENABLED:
        archive = MiniArchive(paper_history.ROOT, journal)
        archive_cache = SnapshotCache(lambda: archive.sync(datetime.now(IST).date()), "Crude Mini MySQL")

    def mini_paper(client, key, future, contracts):
        now = datetime.now(IST)
        session = mini_signals.scan(client, now, key, future, contracts, args.fees, args.slip)
        sessions = {crude_mini.SYMBOL: session}
        events = live_alerts(sessions, now)
        mini_sound.update(now.date().isoformat(), events)
        count = f"{len(session.trades)}/{mini_signals.LIMIT}"
        grid = mini_trade_table(session)
        warning = next((e["text"] for e in events if e["kind"] == "danger"), "")
        return dict(count=count, paper=(
            f'<div class="row">Paper signals · {now:%d %b %Y} · Experimental premium filter <b>{count}</b></div>'
            f'<div class="mini">{session.status} · Closed net ₹{session.net:+,.2f}</div>'
            + (f'<div class="exit-warning">{warning}</div>' if warning else '')
            + ('<p>MySQL sync delayed. Saved locally.</p>' if archive_cache.failed else '')
            + grid))

    mini_caches = {}
    for detailed in ((False, True) if MINI_ENABLED else ()):
        client = Market(DEFAULT_TOKEN)
        mini_caches[detailed] = SnapshotCache(
            lambda client=client, detailed=detailed: mini_snapshot(client, detailed, mini_paper))

    class Monitor(ThreadingHTTPServer):
        latest_alerts = None

        def publish_alerts(self, day, version, alerts):
            self.latest_alerts = (day, time.monotonic(), version, alerts)


        def update_snapshot(self):
            now = datetime.now(IST)
            if market.flow and (market.flow.day != now.date() or (now.hour,now.minute) >= (15,30)):
                market.flow.stop.set()
                market.flow = None
            market.reload_credentials()
            market.begin_snapshot(now.date())
            if now.weekday() < 5 and SESSION_OPEN <= (now.hour, now.minute) < (15, 30):
                if market.flow is None:
                    market.flow = LiveFlow(market)
                market.flow.subscribe(now.date(), INDICES.values(), {})
            display_seeds = {}
            closes = market.index_closes()
            observed = datetime.now(IST)
            auction_bars = {}
            if now.weekday() < 5 and (now.hour, now.minute) >= MONITOR_START:
                folder = paper_history.ROOT / now.date().isoformat()
                for name, index in INDICES.items():
                    try:
                        auction_bars[name] = paper_history.preopen_bars(
                            folder, name, observed, market.index_quotes.get(index))
                    except (OSError, ValueError, TypeError, AttributeError):
                        print(f"{name} pre-open samples unavailable", file=sys.stderr)
            data = snapshot_data(market, now, args.fees, args.slip, ema_only=True, journal=journal,
                                 index_closes=closes, auction_bars=auction_bars,
                                 display_seeds=display_seeds, publish_alerts=self.publish_alerts, ema_history=True)
            if whatsapp:
                whatsapp.update(data["alerts"])
            data["live_quotes"] = dict(
                upstox=market.flow.status if market.flow else "Inactive",
                kite=market.flow.kite.status if market.flow else "Inactive",
                contracts=market.flow.sources if market.flow else {})
            data["power"] = self.power_status
            # EMA candidates are informational until the paper entry is confirmed.
            sound.update(data["day"], [event for event in data["alerts"]
                                       if event["kind"] in ("entry", "raised", "danger", "exit") and "key" in event])
            data["sound"] = sound.status()
            page = render_page(data, args.fees, args.slip).encode()
            return {"seeds": display_seeds, "/": (page, gzip.compress(page, compresslevel=1)),
                    "/api/dashboard": (data, None)}

        def service_actions(self):
            now = datetime.now(IST)
            if MINI_ENABLED:
                archive_cache.get()
                if now.weekday() < 5 and now.hour >= 9:
                    mini_caches[False].get()
            # Run the minute refresh independently of browser polling. Otherwise
            # an idle poll can start a refresh and display the old result for 60s.
            if (now.weekday() < 5 and MONITOR_START <= (now.hour, now.minute) <= (15, 35)
                    or time.monotonic() < self.snapshots.viewer_until):
                self.snapshots.get()

    class Page(BaseHTTPRequestHandler):
        def do_POST(self):
            if (self.headers.get("Host") != address or self.headers.get("Origin") != "http://" + address
                    or self.path != "/api/sound/test"):
                self.send_error(403)
                return
            if sound.status() != "Unavailable":
                sound.play("test")
            self.send_body(json.dumps(sound.status()).encode(), "application/json")

        def do_GET(self):
            if self.headers.get("Host") != address:
                self.send_error(404)
                return
            if self.path in ("/api/crude", "/api/crude/chain"):
                if not MINI_ENABLED:
                    self.send_error(404)
                    return
                detailed = self.path.endswith("/chain")
                current, stale = mini_caches[detailed].get()
                item = current[1] if current else {"loading": True}
                if detailed:
                    scanner, failed = mini_caches[False].get()
                    stale = stale or failed
                    item = dict(item, paper=scanner[1]["paper"] if scanner else "Waiting for paper scanner")
                self.send_body(json.dumps(item, ensure_ascii=False).encode(), "application/json", stale=stale)
                return
            if self.path.startswith("/api/chart-history/"):
                try:
                    payload = history_bytes(self.path.removeprefix("/api/chart-history/"))
                except (ValueError, KeyError, IndexError, TypeError, OSError, HTTPException, DataError):
                    self.send_error(503)
                    return
                self.send_body(payload, "application/json")
                return
            if self.path.startswith("/api/chain-chart/"):
                try:
                    client = option_client()
                    client.reload_credentials()
                    result = chain_chart(self.path.removeprefix("/api/chain-chart/"), client)
                except (ValueError, KeyError, TypeError, IndexError, OSError, HTTPException, DataError):
                    result = {"rows": []}
                self.send_body(json.dumps(result).encode(), "application/json")
                return
            if self.path.startswith("/api/strike/"):
                try:
                    result = strike_chart(self.path.removeprefix("/api/strike/"), option_client())
                except (ValueError, KeyError, TypeError, IndexError, OSError, HTTPException, DataError):
                    result = {"rows": []}
                self.send_body(json.dumps(result).encode(), "application/json")
                return
            if self.path in ("/demo/watch.wav", "/demo/entry.wav", "/demo/raised.wav", "/demo/danger.wav", "/demo/exit.wav"):
                self.send_body(preview_wav(Path(self.path).stem), "audio/wav")
                return
            if self.path in ("/demo", "/demo/scroll"):
                self.send_body(demo_page(self.path == "/demo/scroll"), "text/html")
                return
            if self.path.startswith("/api/breakdown/"):
                try:
                    day = date.fromisoformat(self.path.removeprefix("/api/breakdown/"))
                    if day > datetime.now(IST).date():
                        raise ValueError
                except ValueError:
                    self.send_error(400)
                    return
                try:
                    data = daily_breakdown(journal, day)
                except (JournalError, ValueError, KeyError, TypeError, OSError):
                    self.send_error(503)
                    return
                self.send_body(json.dumps(data).encode(), "application/json")
                return
            if self.path == "/api/alerts":
                latest = self.server.latest_alerts
                now = datetime.now(IST)
                result = {}
                if (latest and latest[0] == now.date() and time.monotonic()-latest[1] < 15
                        and SESSION_OPEN <= (now.hour, now.minute) < (15, 30)):
                    result = dict(alert_version=latest[2], alerts=latest[3])
                self.send_body(json.dumps(result).encode(), "application/json")
                return
            if self.path not in ("/", "/api/dashboard"):
                self.send_error(404)
                return
            current, stale = self.server.snapshots.get(viewer=True)
            api = self.path == "/api/dashboard"
            content_type = "application/json" if api else "text/html"
            now = datetime.now(IST)
            view = market.quote_view
            if view and view[0] != now.date():
                view = None
            if current is None:
                if api and view:
                    body = dashboard_response(view[1], view[2], market.flow, now)
                    self.send_body(body, content_type, stale=stale)
                    return
                data = loading_snapshot(now)
                body = json.dumps(data).encode() if api else render_page(data, args.fees, args.slip).encode()
                self.send_body(body, content_type, stale=stale)
                return
            started, responses = current
            body, compressed = responses[self.path]
            if api:
                seeds = responses["seeds"]
                if view and SESSION_OPEN <= (now.hour, now.minute) < (15, 30):
                    seeds = {name: seed[:6] + seeds.get(name, seed)[6:]
                             for name, seed in view[2].items()}
                body = dashboard_response(body, seeds, market.flow, now, stale=stale)
                compressed = None
            if stale and not api:
                body = body.replace(b'<time>Requested ', b'<time>Previous snapshot ')
                compressed = None
            self.send_body(body, content_type, compressed, stale, started)

        def send_body(self, body, content_type, encoded=None, stale=False, started=None):
            compressed = "gzip" in [v.strip() for v in self.headers.get("Accept-Encoding", "").split(",")]
            if compressed:
                body = encoded or gzip.compress(body, compresslevel=1)
            self.send_response(200)
            if stale:
                self.send_header("X-Snapshot-Stale", "1")
            if started is not None:
                self.send_header("X-Snapshot-Age", str(int(time.monotonic() - started)))
            if compressed:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Type", content_type + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'none'; connect-src 'self'; media-src 'self'; style-src 'unsafe-inline'; "
                             f"script-src 'sha256-{SCRIPT_HASH}'; frame-ancestors 'none'")
            self.end_headers()
            try:
                self.wfile.write(body)
            except ConnectionError:
                pass  # Browser navigated away during a refresh.

        def log_message(self, *args):
            pass

    with Monitor(("127.0.0.1", args.port), Page) as server, prevent_idle_sleep() as awake:
        server.power_status = "Idle sleep blocked" if awake else "Idle sleep protection unavailable"
        print(server.power_status, flush=True)
        address = f"127.0.0.1:{server.server_port}"
        server.snapshots = SnapshotCache(server.update_snapshot, session_aware=True)
        server.snapshots.get()
        print(f"Open http://{address}/  |  Ctrl+C stops the monitor.", flush=True)
        if not args.no_browser:
            webbrowser.open(f"http://{address}/")
        server.serve_forever()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--history", type=date.fromisoformat, help="Read one past index session and exit")
    parser.add_argument("--index", choices=INDICES, default="NIFTY", help="Index for --history")
    mode.add_argument("--demo", action="store_true", help="Open a synthetic dashboard without a token")
    parser.add_argument("--whatsapp", action="store_true", help="Send fresh EMA paper entries to configured WhatsApp recipients")
    parser.add_argument("--port", type=int, default=0, help="Local dashboard port (default: automatic)")
    parser.add_argument("--no-browser", action="store_true", help="Serve without opening a new tab")
    parser.add_argument("--mysql", action="store_true", help="Save breakdowns to an existing local MySQL database")
    parser.add_argument("--saved", type=date.fromisoformat, metavar="YYYY-MM-DD",
                        help="Open a saved MySQL breakdown. Add --demo for sample data.")
    parser.add_argument("--fees", type=float, default=40, help="Estimated round-trip INR charges")
    parser.add_argument("--slip", type=float, default=.05, help="Estimated points per fill")
    args = parser.parse_args()
    if any(not math.isfinite(x) or x < 0 for x in (args.fees, args.slip)):
        parser.error("Costs must be finite and nonnegative.")
    if args.history and (args.saved or args.mysql):
        parser.error("--history reads index candles only. Use --saved to read a breakdown.")
    try:
        journal = None
        if args.mysql or (args.saved and (args.demo or not (paper_history.ROOT/"ema200"/str(args.saved)/"trades.json").exists())):
            try:
                journal = local_journal(read_only=bool(args.saved))
            except JournalError as exc:
                if args.saved:
                    raise
                print(f"MySQL unavailable, continuing without saving: {exc}",
                      file=sys.stderr, flush=True)
        if args.saved or args.demo:
            if args.saved:
                feed = "demo" if args.demo else "paper"
                page = saved_report(journal, feed, args.saved)
                output = Path(f"saved_breakdown_{feed}_{args.saved}.html").resolve()
            else:
                page = preview(args.fees, args.slip, ema_only=True)
                output = Path("upstox_demo.html").resolve()

            output.write_text(page, encoding="utf-8")
            print(output)
            webbrowser.open(output.as_uri())
            return
        market = Market(DEFAULT_TOKEN)
        if args.history:
            candles = market.candles(INDICES[args.index], args.history, historical=True)
            if not candles:
                raise DataError("No candles for that date. Select a past trading day.")
            print(f"{args.history} {args.index} | {len(candles)} one-minute candles | "
                  f"Open {candles[min(candles)][0]:,.2f} | Last close {candles[max(candles)][3]:,.2f}")
        else:
            serve(market, args, journal)
    except KeyboardInterrupt:
        print("Stopped.")
    except (DataError, JournalError) as exc:
        raise SystemExit(str(exc)) from None
    except (EOFError, OSError, HTTPException, ValueError, TypeError, KeyError, IndexError):
        raise SystemExit("Check terminal, network and Upstox data availability.") from None


if __name__ == "__main__":
    main()
