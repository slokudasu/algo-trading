"""Local NIFTY and SENSEX monitor. Only Upstox market-data GET requests are used."""
import argparse
import paper_history
import base64
import gzip
import hashlib
import json
import math
import os
import ssl
import sys
import time
import webbrowser
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from http.client import HTTPSConnection, HTTPException
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import quote, urlencode

from dashboard import chart, demo, trailing_display
from mysql_journal import JournalError, local_journal
from nifty import IST, MAX_SETUPS, MINUTE, RISK_FRACTION, WINDOWS, parse_candles, simulate_indices

INDEX = "NSE_INDEX|Nifty 50"
INDICES = {"NIFTY": INDEX, "SENSEX": "BSE_INDEX|SENSEX"}
TOKEN_FILE = Path(__file__).with_name("upstox.token.local")
DEFAULT_TOKEN = os.getenv("UPSTOX_TOKEN") or (TOKEN_FILE.read_text(encoding="utf8").strip() if TOKEN_FILE.exists() else "")
# Public Upstox BOD contract file: no token, no rate limit. Used for contract
# metadata when the Analytics Token is refused by the option contract API.
INSTRUMENTS_HOST = "assets.upstox.com"
INSTRUMENTS_PATH = "/market-quote/instruments/exchange/complete.json.gz"
INSTRUMENT_CACHE = Path(__file__).with_name("instruments.local.json")
INSTRUMENT_TTL = 12 * 3600       # the file is rebuilt every morning
QUOTE_TTL = 4                    # Expire before the next 20-second poll.
TEMPLATE = Path(__file__).with_name("upstox.html").read_text(encoding="utf-8-sig")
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
        self._contracts = {}
        self._quotes = {}
        self._bars = {}
        self._cache_day = None
        # Load trusted certificates once for all market data requests.
        self._tls = ssl.create_default_context()

    def begin_snapshot(self, day):
        # Share spot/option bars within a refresh. Only past dates survive a refresh.
        self._bars = {k: v for k, v in self._bars.items()
                      if self._cache_day == day and k[1] < day and k[2] and v}
        self._cache_day = day

    def _get(self, path):
        conn = HTTPSConnection("api.upstox.com", timeout=8, context=self._tls)
        try:
            conn.request("GET", path, headers={"Accept": "application/json",
                                              "Authorization": "Bearer " + self._token})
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

    def last_session(self, key, day):
        """Bars of the most recent session on or before the day, within a week."""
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

    def candles(self, key, day, historical=False):
        cache_key = (key, day, historical)
        if self._cache_day is not None and cache_key in self._bars:
            return self._bars[cache_key]
        instrument = quote(key, safe="")

        def fetch(path):
            bars = parse_candles(self._get(path)["candles"])
            for stamp in list(bars):
                if stamp.date() != day:
                    del bars[stamp]
                    bars.volume.pop(stamp, None)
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


def premium(row, side):
    value = ((row.get(side) or {}).get("market_data") or {}).get("ltp")
    return f"{value:,.2f}" if isinstance(value, (float, int)) and math.isfinite(value) and value > 0 else "—"


def chain_table(rows, spot):
    nearby = sorted(rows, key=lambda r: abs(float(r["strike_price"]) - spot))[:7]
    ordered = sorted(nearby, key=lambda r: float(r["strike_price"]))
    return "".join(
        f'<tr class="{"atm" if row is nearby[0] else ""}"><td>{premium(row, "call_options")}</td>'
        f'<th>{float(row["strike_price"]):,.0f}</th><td>{premium(row, "put_options")}</td></tr>'
        for row in ordered)


def index_chart(bars):
    """One-minute candlestick chart of an index session, in the page's chart style."""
    if not bars:
        return ""
    times = sorted(bars)
    top = max(bars[t][1] for t in times)
    bottom = min(bars[t][2] for t in times)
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

    parts = []
    for i, t in enumerate(times):
        opening, high, low, close = bars[t]
        color = "#087c66" if close >= opening else "#bd4552"
        parts.append(f'<line x1="{x(i):.1f}" y1="{y(high):.1f}" x2="{x(i):.1f}" '
                     f'y2="{y(low):.1f}" stroke="{color}"/>')
        hi, lo = y(max(opening, close)), y(min(opening, close))
        parts.append(f'<rect x="{x(i)-body/2:.1f}" y="{hi:.1f}" width="{body:.1f}" '
                     f'height="{max(1.0, lo-hi):.1f}" fill="{color}"/>')
    last = bars[times[-1]][3]
    parts.append(f'<line x1="{left}" y1="{y(last):.1f}" x2="{width-right}" y2="{y(last):.1f}" '
                 f'stroke="#335fdb" stroke-dasharray="4 4"/>')
    parts.append(f'<text class="axis" x="{width-right+5}" y="{y(last)+5:.1f}" '
                 f'fill="#335fdb">{last:,.2f}</text>')
    parts.append(f'<text class="axis" x="{width-right+5}" y="{y(top)+12:.1f}" '
                 f'fill="#627184">{top:,.2f}</text>')
    parts.append(f'<text class="axis" x="{width-right+5}" y="{y(bottom)-4:.1f}" '
                 f'fill="#627184">{bottom:,.2f}</text>')
    for i, anchor, px in ((0, "start", left), (len(times)//2, "middle", x(len(times)//2)),
                          (len(times)-1, "end", width-right)):
        parts.append(f'<text x="{px:.1f}" y="{height-6}" fill="#627184" '
                     f'text-anchor="{anchor}">{times[i]:%H:%M}</text>')
    return (f'<svg viewBox="0 0 {width} {height}" role="img" '
            f'aria-label="One-minute candles for the session">{"".join(parts)}</svg>')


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
        badge = f'<span class="badge">{state}</span>'
    label = f'<div class="mini">{label}{badge}</div>'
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
        return label + "<h2>No trade</h2><p>No qualifying breakout before 15:00 IST.</p>"
    side = result.get("side", "")
    if "entry" not in result:
        extra = f'<p>Premium plus fees ₹{result["exposure_inr"]:,.2f}</p>' if "exposure_inr" in result else ""
        return label + f'<h2>{side} {result["status"]}</h2>' + extra + tail
    entry = result["entry"]
    risk, reward = result["stop_points"], result["target_points"]
    trail, raised = trailing_display(result)
    target_note = f'From ₹{result["initial_target"]:.2f}' if result["target_changes"] else f'+{reward:g} pts'
    metrics = (f'<div class="metrics" data-setup="{len(session.trades)}" data-entry="{entry:.2f}" '
               f'data-stop="{risk:g}" data-target="{reward:g}">'
               f'<div class="entry" aria-label="Simulated BUY {side}">Buy {side}<b>₹{entry:.2f}</b><span>{result["entry_bar"]:%H:%M}</span></div>'
               f'<div class="risk" aria-label="Initial SL ₹{result["stop"]:.2f}">Initial SL<b>₹{result["stop"]:.2f}</b><span>−{risk:g} pts</span></div>'
               f'<div class="trail">Trailing SL<b>{trail}</b><span>{raised}</span></div>'
               f'<div class="reward" aria-label="Initial Target ₹{result["initial_target"]:.2f}, last target ₹{result["target"]:.2f}">Target<b>₹{result["target"]:.2f}</b><span>{target_note}</span></div>')
    plot = ""
    if "exit" in result:
        reason = {"stop": "Stop", "trailing": "Trail", "target": "Target", "timeout": "Time"}[result["reason"]]
        metrics += (f'<div aria-label="Simulated SELL {side}">Sell {side}<b>₹{result["exit"]:.2f}</b>'
                    f'<span>{result["exit_bar"]:%H:%M} · {reason}</span></div>')
        tone = "profit" if result["net_inr"] >= 0 else "loss"
        plot = (f'<div class="row caption">Premium · 1 min<b class="{tone}">Trade P&amp;L ₹{result["net_inr"]:+,.2f}</b></div>'
                f'<div class="chart">{chart(ce if side == "CE" else pe, result)}</div>')
    else:
        metrics += '<div>Sell<b>—</b><span>Pending</span></div>'
    facts = (f'<div class="facts"><span>ATR (5) <b>{result["atr"]:.2f}</b></span>'
             f'<span>Net reward/risk <b>{result["net_ratio"]:.2f}×</b></span>'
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


def signal_grid(sessions):
    trades = sorted(((t["entry_bar"], name, t) for name, day in sessions.items()
                     for t in day.trades if "entry_bar" in t), key=lambda item: item[0])
    if not trades:
        return ""
    rows = []
    for number, (when, name, trade) in enumerate(trades, 1):
        outcome = EXIT_LABELS.get(trade.get("reason"), "Open")
        if trade.get("ambiguous"):
            outcome += " (both touched, SL assumed)"
        sold = trade["exit_bar"].strftime("%H:%M") if "exit_bar" in trade else "-"
        net = f'{trade["net_inr"]:+,.2f}' if "net_inr" in trade else "-"
        rows.append(f'<tr><td>{number}</td><td>{when:%Y-%m-%d %H:%M}</td>'
                    f'<td>{name} {trade["side"]}</td><td>{trade["entry"]:.2f}</td>'
                    f'<td>{trade.get("score", "-")}</td><td>{outcome}</td><td>{sold}</td><td>{net}</td></tr>')
    return ('<div class="signal-grid"><table><thead><tr><th>Sl No</th><th>Entry date &amp; time (IST)</th>'
            '<th>Signal</th><th>Buy</th><th>Score / 100</th><th>Outcome</th><th>Exit IST</th><th>Net INR</th>'
            '</tr></thead><tbody>' + "".join(rows) + '</tbody></table></div>')


def render_hits(sessions, strikes=None):
    """Group actual paper exits by cause, counting a raised stop only once."""
    if not sessions:
        return '<div class="hits muted">Daily SL and TR counts unavailable</div>'
    closed = [(name, t) for name, day in sessions.items() for t in day.trades if "exit" in t]

    def tally(reasons, index=None, side=None):
        moves = [t["exit"] - t["entry"] for name, t in closed
                 if t["reason"] in reasons and (index is None or name == index)
                 and (side is None or t["side"] == side)]
        return f'<b>{len(moves)}</b> {points_label(math.fsum(moves))}'

    summary = "".join(f'<div>{label} {tally(reasons)}</div>' for label, reasons in (
        ("SL hits", ("stop", "trailing")), ("TR hits", ("target",)), ("Time exits", ("timeout",))))
    rows = []
    for name, session in sessions.items():
        strike = f'<small>Strike {strikes[name]:,.0f}</small>' if strikes and name in strikes else ""
        for side in ("CE", "PE"):
            entries = []
            for trade in session.trades:
                if trade.get("side") != side:
                    continue
                when = trade["entry_bar"].strftime("%H:%M") if "entry_bar" in trade else ""
                status = " · Open" if "exit" not in trade else ""
                entries.append(f'<div><strong>₹{trade["entry"]:,.2f}</strong> <time>{when}{status}</time></div>')
            cells = "".join(f'<td data-label="{title}">{tally((r,), name, side)}</td>'
                            for r, title in EXIT_LABELS.items())
            rows.append(f'<tr><th scope="row">{name}{strike}</th><td class="side-{side}">{side}</td>'
                        f'<td class="buy-price">{"".join(entries) or "—"}</td>{cells}</tr>')
    headers = "".join(f'<th scope="col">{label}</th>' for label in EXIT_LABELS.values())
    return (f'<details class="hits"><summary>{summary}</summary>'
            f'<div class="hit-grid"><table><thead><tr><th scope="col">Index</th>'
            f'<th scope="col">Call / Put</th><th scope="col">Buy price · IST</th>{headers}</tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></div>'
            f'{signal_grid(sessions)}'
            '<p>SL includes initial and trailing stops. TR means target reached. '
            'Points are exit minus entry per option unit, including simulated slippage and excluding fees. '
            'Buy prices are simulated option premiums. Only closed trades count toward exit totals.</p></details>')


def render_windows(sessions, now, unavailable=False, idle=False):
    start = now.replace(hour=9, minute=15, second=0, microsecond=0)
    trades = {t["window"]: (name, t) for name, day in sessions.items() for t in day.trades}
    events = {name: Counter(day.breakouts) for name, day in sessions.items()}
    rejected = {t["window"]: t["status"].removeprefix("Skipped: ")
                for day in sessions.values() for t in day.skipped}
    halted = next((day.status for day in sessions.values()
                   if day.status.startswith("Daily loss limit")), "")
    cells = []
    for n, (left, right) in enumerate(WINDOWS):
        begin, end = start + left * MINUTE, start + right * MINUTE
        if n in trades:
            name, trade = trades[n]
            state = f'#{trade["signal_no"]} {name} {trade["side"]}'
            if "score" in trade:
                state += f' | {trade["score"]}/100'
            note = f'{trade["entry_bar"]:%d %b %Y %H:%M} IST · Buy ₹{trade["entry"]:.2f}'
            if "exit" in trade:
                outcome = EXIT_LABELS[trade["reason"]]
                note += f'<span class="outcome">{outcome} {points_label(trade["exit"] - trade["entry"])}</span>'
            else:
                note += '<span class="outcome">Open</span>'
            style = "filled"
        elif unavailable or idle or now.weekday() >= 5:
            note = "Feed paused" if unavailable else "Weekend" if now.weekday() >= 5 else "No session"
            state, style = "SKIP", "skip"
        elif halted and n > max(trades, default=-1):
            state, note, style = "SKIP", halted, "skip"
        elif now >= end:
            state, note, style = "SKIP", rejected.get(n, "No qualifying signal"), "skip"
        elif now < begin:
            state, note, style = "NEXT", "Scheduled", "next"
        else:
            state, note, style = "WATCH", rejected.get(n, "Checking signals"), "watch"
        if unavailable or idle or now < begin or now.weekday() >= 5:
            counts = '<div class="counts">Signals —</div>'
        else:
            count = int(n in trades)
            raw = sum(c[n, side] for c in events.values() for side in ("CE", "PE"))
            incomplete = any(n in day.incomplete_windows for day in sessions.values())
            raw_label = "Breakouts —" if incomplete else f'{raw} breakout{"s" if raw != 1 else ""}'
            breakdown = "".join(f'<div>{name} · incomplete</div>' if n in sessions[name].incomplete_windows
                                else f'<div>{name} · {c[n, "CE"]} CE / {c[n, "PE"]} PE</div>'
                                for name, c in events.items())
            counts = (f'<details class="counts"><summary><strong>{count} signal{"s" if count != 1 else ""}</strong>'
                      f'<span>{raw_label}</span></summary>'
                      f'<div class="split">{breakdown}</div></details>')
        cells.append(f'<li class="{style}"><time>{begin:%H:%M}<span>–{end:%H:%M}</span></time>'
                     f'<b>{state}</b><span>{note}</span>{counts}</li>')
    return "".join(cells)


def snapshot_data(market, now, fees, slip, *, journal=None, feed="paper", confirmed=False, filtered=False):

    strikes, contract_info = {}, {}
    warnings = []
    folder = paper_history.ROOT / now.date().isoformat()
    prices, expiries, chains, labels, inputs, errors = {}, {}, {}, {}, {}, {}
    charts, chart_days = {}, {}
    trading_day = now.weekday() < 5 and (now.hour, now.minute) >= (9, 15)
    idle = False
    for name, index in INDICES.items():
        try:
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
            chains[name] = chain_table(rows, spot)
            if trading_day:
                try:
                    labels[name], inputs[name], strikes[name] = load_session(market, index, contracts, now)
                    contract_info[name] = (expiry, strikes[name], inputs[name][3])
                    if filtered:
                        bars = inputs[name][0]
                        bars.previous_close = market._last_close(index, now.date()-timedelta(days=1))
                        if not bars.previous_close:
                            raise DataError("Previous session close unavailable.")
                        if not paper_history.capture(folder, name, expiry, strikes[name],
                                                     inputs[name], rows, observed):
                            warnings.append(name + " bid/ask missing")
                except NoSession:
                    idle = True  # Exchange closed today; quotes already come from the last session.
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

    # Never rebuild the shared risk ledger from only one feed after an outage.
    sessions = {}
    if trading_day and not errors and not idle:
        try:
            sessions = simulate_indices(inputs, fees, slip, as_of=now, confirmed=confirmed, filtered=filtered,
                                        enhanced=filtered)
        except (ValueError, KeyError, TypeError, IndexError, OverflowError):
            errors["Session"] = "Missing or invalid candles or contract details."
    total = "Shared limits · Waiting for session"
    if errors:
        total = "Shared signals paused"
    elif sessions:
        count = sum(len(day.trades) for day in sessions.values())
        net = sum(day.net for day in sessions.values())
        losses = sum(day.losses for day in sessions.values())
        total = f"Combined · {count}/{MAX_SETUPS} entry signals · Closed ₹{net:+,.2f} · Losses ₹{losses:,.2f}"

    if filtered:
        total = "Retest v2 | " + " | ".join(warnings + [total])
        if sessions and (now.hour, now.minute) >= (15, 30) and not (folder / "sessions.csv").exists():
            try:
                paper_history.archive(folder, inputs, fees, slip)
            except (OSError, ValueError):
                total += " | Replay archive failed"
    elif confirmed:
        total = "Experimental option confirmation | " + total
    storage = "MySQL off"
    if journal is not None:
        storage = "MySQL · waiting for complete data"
        if sessions and not any(day.incomplete_windows for day in sessions.values()):
            try:
                journal.save(feed, now, sessions, contract_info)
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
        elif not trading_day or idle:
            signal = "<h2>Waiting for a regular session</h2><p>Quotes may be from the previous session.</p>"
        else:
            _, ce, pe, _ = inputs[name]
            signal = render_signal(labels[name], sessions[name], ce, pe)
        chart_html = ""
        if charts.get(name):
            label = "Today's session" if chart_days[name] == now.date() else "Last session"
            chart_html = (f'<div class="row caption">Index · 1 min candles<b>'
                          f'{label} · {chart_days[name]:%a %d %b %Y}</b></div>'
                          f'<div class="chart">{index_chart(charts[name])}</div>')
        indices[name] = dict(price=prices.get(name, "\u2014"), expiry=expiries.get(name, "\u2014"),
                             chain=chains.get(name, '<tr><td colspan="3">Unavailable</td></tr>'),
                             signal=signal, chart=chart_html)
    return dict(indices=indices, total=total, journal=storage, day=now.date().isoformat(),
                time=now.strftime("%d %b %Y \u00b7 %H:%M:%S IST"),
                windows=render_windows(sessions, now, bool(errors), idle),
                hits=render_hits(sessions, strikes))


def snapshot(market, now, fees, slip, *, journal=None, feed="paper"):
    data = snapshot_data(market, now, fees, slip, journal=journal, feed=feed)
    return render_page(data, fees, slip)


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
    return ((before + "".join(panels) + after)
            .replace("@BUTTONS", "".join(buttons)).replace("@TOTAL", data["total"])
            .replace("@WINDOWS", data["windows"]).replace("@HITS", data["hits"])
            .replace("@JOURNAL", data["journal"]).replace("@TIME", data["time"])
            .replace("@DAY", data["day"])
            .replace("@RISK", f"{RISK_FRACTION:.1%}")
            .replace("@FEES", f"{fees:.2f}").replace("@SLIP", f"{slip:.2f}"))


def preview(fees, slip, *, journal=None):
    """Fictional sessions with non-overlapping call and put breakouts."""
    spot, ce, pe = demo(1)
    start = min(spot)
    sensex, _, put = demo(-1, 64)
    second_spot = {}
    second_put = {}
    for i in range(356):
        t = start + i * MINUTE
        shifted = start + min(75, max(0, i-65)) * MINUTE
        source = sensex[t] if i < 20 else sensex[shifted]
        second_spot[t] = tuple(82000 + (v - 25000) * 3 for v in source)
        second_put[t] = put[shifted]
    session = {INDEX: spot, "NIFTYCE": ce, "NIFTYPE": pe,
               INDICES["SENSEX"]: second_spot, "SENSEXCE": second_put, "SENSEXPE": second_put}

    class SampleMarket:
        def contracts(self, day, index):
            name, strike, lot, expiry = (("NIFTY", 25000, 50, 6) if index == INDEX
                                         else ("SENSEX", 82000, 20, 8))
            return date(2026, 1, expiry), [
                dict(strike_price=strike, instrument_type=side, instrument_key=name+side, lot_size=lot)
                for side in ("CE", "PE")]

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

    page = snapshot(SampleMarket(), start + 356 * MINUTE, fees, slip, journal=journal, feed="demo")
    return (page.replace('<body data-live>', '<body>')
            .replace("READ ONLY · PAPER SIGNALS", "OFFLINE DEMO · SYNTHETIC DATA")
            .replace("<time>Requested ", "<time>Sample session · ")
            .replace("Checks for updates every 20 seconds. Request time is local, not an exchange timestamp. Prices can be delayed or from a prior session.",
                     "Static preview with fictional prices and lot size."))


def saved_report(journal, feed, day):
    sessions, strikes = journal.load(feed, day)
    if not sessions:
        raise JournalError(f"No {feed} breakdown saved for {day}.")
    style = TEMPLATE.split("<style>", 1)[1].split("</style>", 1)[0]
    title = "Synthetic demo" if feed == "demo" else "Upstox paper trades"
    breakdown = render_hits(sessions, strikes).replace('<details class="hits">', '<details class="hits" open>')
    net = sum(session.net for session in sessions.values())
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{title} · {day}</title><style>{style}</style></head><body>'
            f'<header><nav><strong>{title}</strong><time>{day} IST</time></nav></header>'
            f'<div class="bar">Saved breakdown · Closed ₹{net:+,.2f}</div>{breakdown}</body></html>')


def daily_breakdown(journal, day):
    sessions, strikes = journal.load("paper", day)
    if not sessions:
        return dict(title=f"No paper signals saved for {day} IST.", html="")
    net = sum(session.net for session in sessions.values())
    html = render_hits(sessions, strikes).replace('<details class="hits">', '<details class="hits" open>')
    return dict(title=f"Saved paper signals for {day} IST | Closed INR {net:+,.2f} | Other panels remain live",
                html=html)


def serve(market, args, journal=None):
    class Monitor(HTTPServer):
        def update_snapshot(self):
            now = datetime.now(IST)
            market.begin_snapshot(now.date())
            self.data = snapshot_data(market, now, args.fees, args.slip, journal=journal,
                                      confirmed=args.confirmed, filtered=not args.confirmed)
            self.refresh = time.monotonic() + 4

        def service_actions(self):
            now = datetime.now(IST)
            if (now.weekday() < 5 and (9, 15) <= (now.hour, now.minute) <= (15, 35)
                    and time.monotonic() >= self.refresh):
                try:
                    self.update_snapshot()
                except (DataError, OSError, HTTPException, ValueError, KeyError, TypeError, IndexError, OverflowError):
                    print("Background snapshot failed, retrying.", file=sys.stderr, flush=True)
                    self.refresh = time.monotonic() + 4
                    self.data = None

    class Page(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.headers.get("Host") != address:
                self.send_error(404)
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
                    if journal is None:
                        raise JournalError("Unavailable")
                    data = daily_breakdown(journal, day)
                except (JournalError, ValueError, KeyError, TypeError):
                    self.send_error(503)
                    return
                self.send_body(json.dumps(data).encode(), "application/json")
                return
            if self.path not in ("/", "/api/dashboard"):
                self.send_error(404)
                return
            if time.monotonic() >= self.server.refresh:
                try:
                    self.server.update_snapshot()
                except (DataError, OSError, HTTPException, ValueError, KeyError, TypeError, IndexError, OverflowError):
                    self.send_error(503, "Dashboard unavailable")
                    return
            if self.server.data is None:
                self.send_error(503)
                return
            if self.path == "/api/dashboard":
                body = json.dumps(self.server.data, ensure_ascii=False).encode()
                content_type = "application/json"
            else:
                body = render_page(self.server.data, args.fees, args.slip).encode()
                content_type = "text/html"
            self.send_body(body, content_type)

        def send_body(self, body, content_type):
            compressed = "gzip" in [v.strip() for v in self.headers.get("Accept-Encoding", "").split(",")]
            if compressed:
                body = gzip.compress(body, compresslevel=1)
            self.send_response(200)
            if compressed:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Type", content_type + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'none'; connect-src 'self'; style-src 'unsafe-inline'; "
                             f"script-src 'sha256-{SCRIPT_HASH}'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with Monitor(("127.0.0.1", args.port), Page) as server:
        address = f"127.0.0.1:{server.server_port}"
        server.refresh = 0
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
    parser.add_argument("--confirmed", action="store_true", help="Use the earlier option breakout filter alone instead of the full trend and volume filters")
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
        if not args.history or args.saved:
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
                page = preview(args.fees, args.slip, journal=journal)
                output = Path("upstox_demo.html").resolve()
                if journal:
                    print("Demo breakdown saved to MySQL.")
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
