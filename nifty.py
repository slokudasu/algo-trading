"""Offline opening-range experiment using saved Kite one-minute responses."""
import argparse
import json
import math
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from strategy import assess, loss_controls, underlying_check
from rolling import scan_windows, levels
from market_flow import flow_score, latest_sweep
from statistics import median
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

IST = timezone(timedelta(hours=5, minutes=30))
MINUTE = timedelta(minutes=1)
STOP_POINTS = 10
TARGET_POINTS = 12
MIN_NET_RATIO = 1.5
BREAKOUT_BUFFER = 0.10
MIN_FIVE_MINUTE_MOVE = 5.0  # Index points, exclusive
RISK_FRACTION = 0.025
SESSION_MINUTES = 375  # 09:15 to 15:30 IST
SCAN_END = SESSION_MINUTES - 4  # last entry at 15:26 IST
MORNING_END = 65  # 10:20 IST
EARLY_RANGE_MINUTES = 5
ENTRY_CUTOFF = (9, 20)  # No entry through the 09:20 IST minute.
MAX_SETUPS = 10
# Minute offsets from 09:15. Only the final window extends to the entry cutoff.
WINDOW_EDGES = (0, 36, 73, 109, 146, 182, 219, 255, 292, 328, SCAN_END)
WINDOWS = tuple(zip(WINDOW_EDGES, WINDOW_EDGES[1:]))


@dataclass
class Session:
    trades: list = field(default_factory=list)
    status: str = ""
    skipped: list = field(default_factory=list)
    breakouts: list = field(default_factory=list)
    incomplete_windows: set = field(default_factory=set)
    watch: tuple = ()
    watch_note: str = ""
    watch_strike: float | None = None
    ten_minute_breaks: list = field(default_factory=list)
    option_checks: list = field(default_factory=list)
    retest_notes: dict = field(default_factory=dict)

    @property
    def net(self):
        return math.fsum(t.get("net_inr", 0) for t in self.trades)

    @property
    def losses(self):
        return math.fsum(max(0, -t.get("net_inr", 0)) for t in self.trades)

    @property
    def latest(self):
        if self.trades:
            return self.trades[-1]
        if self.skipped:
            return self.skipped[-1]
        return {"status": self.status} if self.status else None


def breakout_side(close, high, low, buffer):
    if close > high and close >= high + buffer:
        return "CE"
    if close < low and close <= low - buffer:
        return "PE"
    return None


def market_distances(candles):
    """Six completed option bars give five true ranges, including price gaps."""
    previous = candles[0][3]
    ranges = []
    for _, high, low, close in candles[1:]:
        ranges.append(max(high, previous) - min(low, previous))
        previous = close
    atr = round(math.fsum(ranges) / len(ranges), 10)
    if atr <= 0 or atr > 4:
        return None
    # Experimental half-point increments, fixed when the signal is generated.
    risk = max(4, math.ceil(4 * atr) / 2)
    reward = 13 + round((risk - 4) * 2.5) / 2
    return risk, reward, atr


MAX_TRADE_LOSS = 500
NET_TARGET = 700
MAX_NET_TARGET = 1000
DAILY_LOSS_LIMIT = 5000
PRICE_TICK = Decimal("0.05")


def rupee_levels(entry, lot, fees, slip, *, extended=False):
    """Use the first tick meeting each net INR bound after exit costs."""
    entry, fees, slip = (Decimal(str(x)) for x in (entry, fees, slip))

    def trigger(net, rounding=ROUND_CEILING):
        raw = entry + slip + (net + fees) / lot
        return float((raw / PRICE_TICK).to_integral_value(rounding=rounding) * PRICE_TICK)

    target = trigger(MAX_NET_TARGET, ROUND_FLOOR) if extended else trigger(NET_TARGET)
    return trigger(-MAX_TRADE_LOSS), target


def exit_levels(buy_price, stop_points=STOP_POINTS, target_points=TARGET_POINTS):
    """Return stop and target premiums for a purchased call or put."""
    # Avoid binary rounding noise when a candle touches a level exactly.
    return round(buy_price - stop_points, 10), round(buy_price + target_points, 10)


def read(path):
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"))["data"]
    bars = parse_candles(data["candles"])
    bars.previous_close = data.get("previous_close")
    bars.preopen_range = data.get("preopen_range")
    bars.quotes = {datetime.fromisoformat(t): q for t, q in data.get("quotes", {}).items()}
    return bars


class CandleSeries(dict):
    """Keep OHLC tuples compatible with charts and store optional volume by time."""
    def __init__(self):
        super().__init__()
        self.volume = {}
        self.quotes = {}


def parse_candles(candles):
    bars = CandleSeries()
    for stamp, o, h, low, c, *extra in candles:
        t = datetime.fromisoformat(stamp)
        if t.tzinfo is None or t.second or t.microsecond:
            raise ValueError("Expected timezone-aware minute timestamps")
        t = t.astimezone(IST)
        if t in bars or not all(math.isfinite(p) and p > 0 for p in (o, h, low, c)):
            raise ValueError(f"Duplicate or invalid candle at {t}")
        if not low <= min(o, c) <= max(o, c) <= h:
            raise ValueError(f"Inconsistent OHLC at {t}")
        bars[t] = o, h, low, c
        if extra and isinstance(extra[0], (float, int)) and math.isfinite(extra[0]) and extra[0] >= 0:
            bars.volume[t] = extra[0]
    return bars


def sideways_market(bars, direction, entry_time):
    """Check eleven completed index candles, including the breakout candle."""
    minute = entry_time.hour * 60 + entry_time.minute
    # Require more consistent movement during the observed midday chop.
    if 660 <= minute < 780:  # 11:00?13:00 IST
        short, long, multiples, advances = .75, .60, 3.0, 4
    elif 630 <= minute < 840:  # remaining 10:30?14:00 IST
        short, long, multiples, advances = .65, .50, 2.5, 4
    else:
        short, long, multiples, advances = .50, .35, 2.0, 3

    moves = [direction * (b[3] - a[3]) for a, b in zip(bars, bars[1:])]
    recent = moves[-5:]
    progress = math.fsum(recent)
    # Compare to typical price movement, including gaps, before the breakout.
    typical = median(max(b[1], a[3]) - min(b[2], a[3])
                     for a, b in zip(bars, bars[1:-1]))
    return (progress <= max(MIN_FIVE_MINUTE_MOVE, multiples * typical)
            or sum(x > 0 for x in recent) < advances
            or progress < short * math.fsum(map(abs, recent))
            or math.fsum(moves) < long * math.fsum(map(abs, moves)))


def index_filter(spot, times, i, side):
    if any(t not in spot for t in times[-11:]):
        return "missing index candles"
    direction = 1 if side == "CE" else -1
    prices = [spot[t][3] for t in times[-11:]]
    end = (i + 1) // 5 * 5 - 1
    if (direction * (prices[-1] - prices[-2]) <= 0 or
            direction * (spot[times[end]][3] - spot[times[end-5]][3]) <= 0):
        return "1m and 5m trends disagree"
    index_bars = [spot[t] for t in times[-11:]]
    if sideways_market(index_bars, direction, times[-1] + MINUTE):
        return "sideways index"
    opened, high, low, close = spot[times[-1]]
    if direction * (close-opened) <= 0 or direction * (close-(high+low)/2) < (high-low)/4:
        return "weak breakout candle"
    if abs(close - opened) < 0.5 * (high - low):
        return "small breakout body"
    if any(direction * (close - bar[1 if direction == 1 else 2]) <= 0
           for bar in index_bars[:-1]):
        return "inside recent index range"
    return None


def entry_filter(spot, option, start, i, side, indicators=None, *, setup=None):
    """Return a rejection reason using only completed regular-session minutes."""
    # A new move only needs the recent premium history for RSI and rolling VWAP.
    times = [start + k * MINUTE for k in range(i-14 if setup else 0, i + 1)]
    volume = getattr(option, "volume", {})
    if any(t not in option or t not in volume for t in times):
        return "missing option volume or candles"
    reason = None if setup else index_filter(spot, times, i, side)
    if reason:
        return reason
    bars = [option[t] for t in times]
    volumes = [volume[t] for t in times]
    if volumes[-1] <= 0 or volumes[-1] <= 1.25 * math.fsum(volumes[-6:-1]) / 5:
        return "weak option volume"
    period = setup.period if setup else len(bars)
    vwap = math.fsum(sum(b[1:4]) * v / 3 for b, v in zip(bars[-period:], volumes[-period:])) / math.fsum(volumes[-period:])
    if bars[-1][3] <= vwap:
        return "option below VWAP"
    moves = [b[3]-a[3] for a, b in zip(bars[-15:-1], bars[-14:])]
    change = math.fsum(abs(x) for x in moves)
    if not change or not 55 <= 100 * math.fsum(max(x, 0) for x in moves) / change <= 80:
        return "option RSI outside 55-80"
    if indicators is not None:
        mean_volume = math.fsum(volumes[-6:-1]) / 5
        indicators.update(relative_volume=volumes[-1]/mean_volume if mean_volume else 0,
                          rsi=100 * math.fsum(max(x, 0) for x in moves) / change, vwap=vwap)
    return None


def simulate(spot, ce, pe, lot, fees, slip, capital=10000, daily_loss=None, *, as_of=None, fixed=False, guarded=True, momentum=True, morning_only=False, confirmed=False, filtered=False, enhanced=False, rupee_exits=False):
    return simulate_indices({"NIFTY": (spot, ce, pe, lot)}, fees, slip, capital,
                            daily_loss, as_of=as_of, fixed=fixed, guarded=guarded, momentum=momentum,
                            morning_only=morning_only, confirmed=confirmed, filtered=filtered, enhanced=enhanced,
                            rupee_exits=rupee_exits)["NIFTY"]


def simulate_indices(instruments, fees, slip, capital=10000, daily_loss=None, *, as_of=None, fixed=False, guarded=True, momentum=True, morning_only=False, confirmed=False, filtered=False, enhanced=False, rupee_exits=False, scan=None, scalp=None, hold_minutes=3, rolling=False, active_from=None, independent_replay=False):
    if independent_replay and (as_of is not None or not rolling):
        raise ValueError("Independent strike comparisons require offline rolling replay")
    """With as_of, use only closed bars for signals and allow an unfinished trade."""
    if rolling:
        if fixed or scalp or morning_only:
            raise ValueError("Rolling windows require full-day paper mode")
        enhanced = rupee_exits = True
    if daily_loss is None:
        daily_loss = DAILY_LOSS_LIMIT if rupee_exits or scalp is not None else 2000
    if not all(math.isfinite(x) and x > 0 for x in (capital, daily_loss)):
        raise ValueError("Capital and daily loss limit must be positive")
    if any(lot <= 0 for _, _, _, lot in instruments.values()) or not all(math.isfinite(x) and x >= 0 for x in (fees, slip)):
        raise ValueError("Use a positive lot and nonnegative costs")
    if scalp is not None:
        from scalping import SETUPS, candidates as scalp_candidates
        if scalp not in (*SETUPS, "all") or type(hold_minutes) is not int or hold_minutes not in (1, 2, 3):
            raise ValueError("Unknown scalp setup or holding period")
        if scan or fixed or morning_only or as_of is not None:
            raise ValueError("Scalps require offline full-session replay")
        enhanced = guarded = rupee_exits = True
    max_hold = hold_minutes if scalp else 10
    filtered = filtered or enhanced
    guarded = guarded and not fixed
    momentum = guarded and momentum
    dates = {t.date() for spot, ce, pe, _ in instruments.values() for series in (spot, ce, pe) for t in series}
    if len(dates) != 1:
        raise ValueError("Provide one session at a time")
    start = datetime.combine(dates.pop(), datetime.min.time(), IST).replace(hour=9, minute=15)
    # Preserve old 09:15–10:30 replays without treating missing future candles
    # as completed bars. Reserve ten exit minutes after the final possible entry.
    scan_end = MORNING_END if morning_only else SCAN_END
    if as_of is None and not morning_only:
        last_spot = min(max(spot) for spot, _, _, _ in instruments.values())
        last_minute = (last_spot - start) // MINUTE
        if last_minute < SESSION_MINUTES - 1:
            scan_end = min(SCAN_END, max(MORNING_END, last_minute - 10))

    def bar(series, i):
        t = start + i * MINUTE
        if t not in series:
            raise ValueError(f"Missing required candle at {t}")
        return series[t]

    opening_minutes = 15
    completed = opening_minutes if as_of is None else min(opening_minutes, (as_of - start) // MINUTE)
    if completed < EARLY_RANGE_MINUTES:
        return {name: Session(status=f"Building opening range until {start + opening_minutes*MINUTE:%H:%M} IST") for name in instruments}
    days = {name: Session() for name in instruments}
    ranges = {}
    rolling_signals, watches = {}, {}
    for name, (spot, _, _, _) in instruments.items():
        opening = [bar(spot, i) for i in range(completed)]
        # Opening observations are informational. Compare each close with
        # previous candles only and reset at the final opening range.
        if not morning_only and not rolling:
            early_high = max(b[1] for b in opening[:EARLY_RANGE_MINUTES])
            early_low = min(b[2] for b in opening[:EARLY_RANGE_MINUTES])
            previous = None
            for candle in opening[EARLY_RANGE_MINUTES:]:
                side = breakout_side(candle[3], early_high, early_low,
                                     (early_high - early_low) * BREAKOUT_BUFFER)
                if side and side != previous:
                    days[name].breakouts.append((0, side))
                previous = side
                early_high = max(early_high, candle[1])
                early_low = min(early_low, candle[2])
        if completed < opening_minutes:
            days[name].status = "Monitoring opening range until 09:30 IST"
            continue
        high = max(b[1] for b in opening)
        low = min(b[2] for b in opening)
        ranges[name] = high, low, (high - low) * BREAKOUT_BUFFER
        if rolling:
            limit = scan_end if as_of is None else min(scan_end, (as_of-start)//MINUTE)
            rolling_signals[name], watches[name] = scan_windows(
                spot, start, WINDOWS, limit, days[name], active_from)
            continue
        # Count market events independently of open trades and risk filters.
        # A sustained move counts once, even when it spans two time windows.
        ready = True
        for window, (left, right) in enumerate(WINDOWS):
            for minute in range(max(left, opening_minutes), min(right, scan_end)):
                if as_of is not None and start + (minute + 1) * MINUTE > as_of:
                    break
                candle = spot.get(start + minute * MINUTE)
                if candle is None:
                    days[name].incomplete_windows.add(window)
                    ready = None
                    continue
                close = candle[3]
                if low <= close <= high:
                    ready = True
                elif ready is None:
                    days[name].incomplete_windows.add(window)
                elif ready:
                    side = breakout_side(close, *ranges[name])
                    if side:
                        days[name].breakouts.append((window, side))
                        ready = False

    if completed < opening_minutes:
        return days

    def evaluate(i, side, option, lot, cash, remaining, metadata):
        entry_time = start + (i + 1) * MINUTE
        horizon = min(max_hold, SESSION_MINUTES - i - 1)
        if (entry_time.hour, entry_time.minute) <= ENTRY_CUTOFF:
            return dict(status="Skipped: entries locked through 09:20 IST", side=side,
                        net_inr=0, ending_inr=cash)
        if confirmed or filtered:
            # Use only completed bars, before looking up the entry price.
            opened, _, _, closed = bar(option, i)
            prior_high = max(bar(option, k)[1] for k in range(i - 5, i))
            if closed <= max(opened, prior_high):
                return dict(status="Skipped: option breakout unconfirmed", side=side,
                            net_inr=0, ending_inr=cash)
        if as_of is not None and entry_time not in option and as_of < entry_time + MINUTE:
            return dict(status="Breakout detected. Waiting for option opening price", side=side)
        entry = bar(option, i + 1)[0] + slip
        if enhanced:
            entry = max(entry, metadata["ask"] + slip)
        # Reserve the entire premium plus fees, even if the stop gaps.
        exposure = entry * lot + fees
        if exposure > min(cash, remaining):
            reason = "capital" if exposure > cash else "daily loss limit"
            return dict(status=f"Skipped: exceeds {reason}", side=side,
                        exposure_inr=exposure, net_inr=0, ending_inr=cash)
        risk, reward, atr = STOP_POINTS, TARGET_POINTS, None
        if not fixed:
            history = [bar(option, k) for k in range(i - 5, i + 1)]
            distances = market_distances(history)
            if distances is None:
                return dict(status="Skipped: option range is flat or too volatile",
                            side=side, net_inr=0, ending_inr=cash)
            risk, reward, atr = distances
            # Both calls and puts are bought. Reject a weakening option premium.
            if momentum and history[-1][3] < math.fsum(c[3] for c in history[:-1]) / 5:
                return dict(status="Skipped: premium below its prior five-close average",
                            side=side, net_inr=0, ending_inr=cash)
        if rupee_exits:
            stop, target = rupee_levels(entry, lot, fees, slip)
            if stop >= entry:
                return dict(status="Skipped: costs exhaust trade risk budget", side=side,
                            net_inr=0, ending_inr=cash)
            risk, reward = round(entry-stop, 10), round(target-entry, 10)
        else:
            stop, target = exit_levels(entry, risk, reward)
        if stop <= 0:
            return dict(status=f"Skipped: entry too low for a {risk:g}-point stop",
                        side=side, net_inr=0, ending_inr=cash)
        # Entry includes slippage. Allow another adverse fill and all round-trip charges.
        planned_gain = round((reward - slip) * lot - fees, 8)
        planned_loss = round((risk + slip) * lot + fees, 8)
        ratio = planned_gain / planned_loss
        if not fixed and not rupee_exits and ratio < MIN_NET_RATIO:
            return dict(status=f"Skipped: net reward/risk {ratio:.2f} below {MIN_NET_RATIO:g}",
                        side=side, net_inr=0, ending_inr=cash)
        risk_cap = MAX_TRADE_LOSS if rupee_exits else min(cash, capital) * RISK_FRACTION
        if guarded and planned_loss > risk_cap:
            return dict(status=f"Skipped: planned loss ₹{planned_loss:.2f} exceeds ₹{risk_cap:.2f}",
                        side=side, net_inr=0, ending_inr=cash)
        active_stop = stop
        changes = []
        trade = dict(side=side, entry_bar=entry_time, entry=entry, stop=stop, target=target,
                     stop_points=risk, target_points=reward, atr=atr, net_ratio=ratio,
                     planned_loss=planned_loss, active_stop=active_stop, stop_changes=changes,
                     initial_target=target, target_changes=[], exposure_inr=exposure)
        if enhanced:
            trade.update(metadata, max_unrealized_profit_inr=0, max_unrealized_loss_inr=0)
        if rupee_exits:
            trade.update(planned_gain=planned_gain, risk_limit_inr=MAX_TRADE_LOSS,
                         target_net_inr=NET_TARGET, strategy_version=metadata.get("strategy_version", f"retest-{MAX_TRADE_LOSS}-{NET_TARGET}-v1"))
        for j in range(i + 1, i + 1 + horizon):
            if as_of is not None and as_of < start + (j + 1) * MINUTE:
                # Intrabar highs and lows are provisional.
                current = option.get(start + j * MINUTE) if as_of > start + j * MINUTE else None
                return dict(trade, status="Open simulation", hold_seconds=horizon * 60,
                            alert_price=current[3] if current else None)
            o, h, floor, close = bar(option, j)
            if enhanced:
                # Do not include prices after an exit. On a touch bar only the
                # open and the modeled trigger are known to precede the exit.
                upper = lower = o
                if active_stop < o < target:
                    if floor <= active_stop:
                        lower = active_stop
                    elif h >= target:
                        upper = target
                    else:
                        upper, lower = h, floor
                trade["max_unrealized_profit_inr"] = max(trade["max_unrealized_profit_inr"], round((upper-entry)*lot, 2))
                trade["max_unrealized_loss_inr"] = max(trade["max_unrealized_loss_inr"], round((entry-lower)*lot, 2))
            if o >= target:
                price, reason = target, "target"
            elif floor <= active_stop:
                # Minute OHLC cannot establish the order of two intrabar touches.
                if o > active_stop and h >= target:
                    trade["ambiguous"] = True
                price, reason = min(o, active_stop), "trailing" if changes else "stop"
            elif h >= target:
                price, reason = target, "target"
            else:
                # A close can only tighten the stop for the next minute.
                if guarded and j < i + horizon and close >= entry + risk:
                    cost_recovery = entry + slip + fees / lot
                    distance = risk
                    if enhanced:
                        recent = [bar(option, k) for k in range(j-2, j+1)]
                        distance = min(risk, max(risk/2, 1.5*median(b[1]-b[2] for b in recent)))
                    candidate = math.ceil(round(max(cost_recovery, close - distance) * 100, 8)) / 100
                    if rupee_exits:
                        candidate = math.ceil(round(candidate * 20, 8)) / 20
                    if active_stop < candidate < close:
                        active_stop = candidate
                        trade["active_stop"] = active_stop
                        changes.append((start + (j + 1) * MINUTE, active_stop))
                    # Extend only an untouched target, once, starting next minute.
                    if (momentum and not scalp and not trade["target_changes"] and j <= i + 8
                            and close >= entry + 0.8 * reward and close > o
                            and close >= floor + 0.75 * (h - floor) and active_stop >= cost_recovery):
                        if rupee_exits:
                            _, target = rupee_levels(entry, lot, fees, slip, extended=True)
                            trade["target_net_inr"] = MAX_NET_TARGET
                            trade["planned_gain"] = round((target - entry - slip) * lot - fees, 8)
                            trade["net_ratio"] = trade["planned_gain"] / planned_loss
                            trade["target_points"] = round(target - entry, 10)
                        else:
                            target = round(target + risk / 2, 10)
                        trade["target"] = target
                        trade["target_changes"].append((start + (j + 1) * MINUTE, target))
                continue
            break
        else:
            j = i + 1 + horizon
            if j == SESSION_MINUTES:
                # The last regular-session bar has closed. No 15:30 opening tick is required.
                price, reason = bar(option, j-1)[3], "timeout"
            else:
                if as_of is not None and start + j * MINUTE not in option and as_of < start + (j+1)*MINUTE:
                    return dict(trade, status="Timeout reached. Waiting for exit price")
                price, reason = bar(option, j)[0], "timeout"
        exit_price = max(0, price - slip)
        net = round((exit_price - entry) * lot - fees, 8)
        return dict(trade, exit_bar=start + j * MINUTE, exit=exit_price,
                    reason=reason, net_inr=net, ending_inr=cash + net)

    armed = dict.fromkeys(instruments, True)
    pending = {}
    streak = resume = 0
    portfolio = Session()
    used = set()
    i = opening_minutes
    while i < scan_end:
        window = next(n for n, (first, end) in enumerate(WINDOWS) if first <= i < end)
        if as_of is not None and as_of < start + (i + 1) * MINUTE:
            for name, day in days.items():
                high, low, buffer = ranges[name]
                if i < resume:
                    day.status = f"Cooldown until {start + resume*MINUTE:%H:%M} IST"
                elif rolling:
                    day.watch_note = ""
                    if i in watches[name] and watches[name][i].minute >= resume:
                        event = watches[name][i]
                        day.watch = event.side, start + (event.minute+1)*MINUTE
                        if scan:
                            day.watch_strike = scan.watch_strike(name, day.watch[1], event.side,
                                min(capital + portfolio.net, daily_loss - portfolio.losses), fees, slip)
                        day.watch_note = f"{event.period}m {event.side} break. Watching {event.level:,.2f} for a retest."
                        day.status = "Waiting for momentum or a retest"
                    else:
                        history = [instruments[name][0].get(start+k*MINUTE) for k in range(i-15, i)]
                        day.status = "Rolling high / low: " + " | ".join(
                            f"{k}m {h:,.2f} / {l:,.2f}" for k,h,l in levels(history)
                        ) if None not in history else "Waiting for complete index candles"
                elif (name in pending and pending[name][2] == window and window not in used
                      and i - pending[name][0] <= 5):
                    first, side, _ = pending[name]
                    day.watch = side, start + (first+1)*MINUTE
                    if scan:
                        day.watch_strike = scan.watch_strike(name, day.watch[1], side,
                            min(capital + portfolio.net, daily_loss - portfolio.losses), fees, slip)
                    level = high+buffer if side == "CE" else low-buffer
                    deadline = start + min(first+6, WINDOWS[window][1])*MINUTE
                    direction = "above" if side == "CE" else "below"
                    day.watch_note = (f"Index must retest {level:,.2f} and close {direction} it "
                                      f"by {deadline:%H:%M} IST. Buy, SL and TR pending.")
                    day.status = "Waiting for a confirmed retest"
                elif window in used:
                    day.status = "Window filled. Waiting for the next scheduled opportunity."
                else:
                    if name in pending:
                        day.watch_note = f"{pending[name][1]} setup expired without a qualifying retest."
                    day.status = (f"Waiting for a close above {high+buffer:,.2f} or below {low-buffer:,.2f}"
                                  if armed[name] else "Waiting for a close back inside the opening range")
            break
        # Rank simultaneous candidates using completed bars only.
        candidates = []
        for name, (spot, ce, pe, lot) in instruments.items():
            day = days[name]
            high, low, buffer = ranges[name]
            if not rolling:
                close = bar(spot, i)[3]
            if i < resume:
                day.status = "Cooldown after losing stop"
                continue
            if scalp:
                if window not in used:
                    candidates.extend(scalp_candidates(instruments, name, start, i, scalp, entry_filter))
                continue
            setup = context = None
            if rolling:
                if i not in rolling_signals[name]:
                    continue
                setup, reason = rolling_signals[name][i]
                if setup.kind == "retest" and setup.minute < resume:
                    continue
                side, boundary = setup.side, setup.level
                if not reason:
                    context = underlying_check(instruments, name, side, start+i*MINUTE, setup)
                    if isinstance(context, str):
                        reason = context
                if reason:
                    day.skipped.append(dict(window=window, side=side, status="Skipped: " + reason,
                                            net_inr=0, ending_inr=capital+portfolio.net))
                    continue
            else:
                if low <= close <= high:
                    if name in pending:
                        first, expected, slot = pending.pop(name)
                        day.watch_note = f"{expected} setup cancelled. Index returned inside the opening range."
                    armed[name] = True
                    continue
                side = breakout_side(close, high, low, buffer)
                # Check both the original breakout and any retest before issuing alerts.
                auction = getattr(spot, "preopen_range", None)
                if enhanced and window == 0 and auction and side and (armed[name] or name in pending):
                    pre_low, pre_high = auction
                    if (side == "CE" and close <= pre_high) or (side == "PE" and close >= pre_low):
                        pending.pop(name, None)
                        armed[name] = False
                        day.watch_note = f"{side} skipped. Pre-open range not cleared."
                        day.skipped.append(dict(status="Skipped: pre-open range not cleared",
                                                window=window, side=side, net_inr=0,
                                                ending_inr=capital+portfolio.net))
                        continue
                first = i
                if name in pending:
                    first, expected, slot = pending[name]
                    if i-first > 5 or slot != window or (side and expected != side):
                        pending.pop(name)
                        day.watch_note = f"{expected} setup expired without a qualifying retest."
                        continue
                    if not side:
                        continue
                    _, top, bottom, _ = bar(spot, i)
                    level = high+buffer if side == "CE" else low-buffer
                    if (bottom > level if side == "CE" else top < level):
                        continue
                    pending.pop(name)
                    day.watch_note = ""
                    armed[name] = True
                elif enhanced and armed[name] and side and window not in used:
                    pending[name] = i, side, window
                    armed[name] = False
                    continue
                if not armed[name] or not side:
                    continue
                armed[name] = False
                if window in used:
                    continue
                boundary = high+buffer if side == "CE" else low-buffer
                if scan and filtered:
                    # Every strike must pass the same underlying trend test.
                    times = [start+k*MINUTE for k in range(i+1)]
                    reason = index_filter(spot, times, i, side)
                    if reason:
                        day.watch_note = f"{side} setup skipped. {reason}."
                        day.skipped.append(dict(status="Skipped: " + reason, window=window,
                                                side=side, net_inr=0, ending_inr=capital+portfolio.net))
                        continue
            day.option_checks.append((window, side))
            options = (scan.choices(name, start+i*MINUTE, side) if scan else
                       [(None, ce if side == "CE" else pe, lot)])
            reasons = []
            for strike, option, units in options:
                metadata = {}
                if filtered:
                    indicators = {}
                    reason = entry_filter(spot, option, start, i, side, indicators, setup=setup)
                    if enhanced and not reason:
                        check = assess(instruments, name, side, start+i*MINUTE, boundary,
                                       units, indicators, option=option, setup=setup, context=context)
                        if isinstance(check, str):
                            reason = check
                        else:
                            metadata = check
                    if reason:
                        reasons.append(reason)
                        continue
                if strike is not None:
                    metadata.update(strike=strike, lot_size=units, strategy_version="chain-retest-v1")
                    stamp = start + i*MINUTE
                    flow = scan.decisions.get((name, stamp, side, strike))
                    if flow is not None:
                        event = latest_sweep(spot, stamp)
                        points, veto = flow_score(flow, side, event)
                        if veto:
                            reasons.append(veto)
                            continue
                        metadata.update(strategy_version="chain-flow-v1", flow=flow,
                                        liquidity_sweep=event, flow_score=points)
                if setup:
                    metadata.update(strategy_version="rolling-v1", setup=setup.kind,
                                    lookback=setup.period, breakout_level=boundary,
                                    entry_reason=f"{setup.period}m {setup.kind} at {boundary:,.2f}")
                candidates.append((name, side, option, units, metadata))
            if not options or len(reasons) == len(options):
                reason = reasons[0] if reasons else "no spread and premium match"
                if enhanced:
                    if not rolling and any(r.startswith("Waiting") for r in reasons) and i-first < 5:
                        pending[name] = first, side, window
                    day.watch_note = f"{side} setup skipped. {reason}."
                day.skipped.append(dict(status="Skipped: " + reason, window=window,
                                        side=side, net_inr=0, ending_inr=capital+portfolio.net))
        candidates.sort(key=lambda c: (-c[-1].get("score", 0), -c[-1].get("flow_score", 0),
                                       c[-1].get("ask", 0)-c[-1].get("bid", 0),
                                       c[-1].get("strike", 0)))
        for name, side, option, lot, metadata in candidates:
            day = days[name]
            result = evaluate(i, side, option, lot, capital + portfolio.net,
                              daily_loss - portfolio.losses, metadata)
            result["window"] = window
            if independent_replay:
                # Overlapping alternatives each start with the original budget.
                # They must never enter the live portfolio or consume its slots.
                if "entry" in result:
                    day.trades.append(result)
                continue
            if "entry" in result:
                if not morning_only:
                    used.add(window)
                result["signal_no"] = len(portfolio.trades) + 1
                day.trades.append(result)
                portfolio.trades.append(result)
                if enhanced and "exit" in result:
                    streak, pause = loss_controls(streak, result, count_timeouts=bool(scalp))
                    resume = (result["exit_bar"] - start) // MINUTE + 1 + pause
                    pending.clear()
                halt = ""
                if portfolio.losses >= daily_loss:
                    halt = "Daily loss limit reached"
                elif streak >= 3:
                    halt = ("Daily loss limit reached after three losing scalps" if scalp else
                            "Daily loss limit reached after three losing stops")
                elif len(portfolio.trades) == MAX_SETUPS:
                    halt = "Daily setup limit reached"
                if halt:
                    for session in days.values():
                        session.status = halt
                    if "exit" not in result:
                        day.status = result["status"]
                    return days
                if "exit" in result:
                    armed = dict.fromkeys(instruments, False)
                    i = (result["exit_bar"] - start) // MINUTE
                    break
            elif "net_inr" in result:
                if enhanced:
                    day.watch_note = f'{side} {result["status"]}'
                day.skipped.append(result)
                continue
            for session in days.values():
                session.status = f"Waiting for {name} setup to resolve"
            day.status = result["status"]
            return days
        i += 1
    return days


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("spot", "ce", "pe"):
        parser.add_argument(name, type=read)
    parser.add_argument("--lot", type=int, required=True)
    parser.add_argument("--capital", type=float, default=10000)
    parser.add_argument("--daily-loss", type=float, default=2000)
    parser.add_argument("--fees", type=float, required=True)
    parser.add_argument("--slip", type=float, required=True)
    parser.add_argument("--fixed", action="store_true", help="Replay the original 10/12-point baseline")
    parser.add_argument("--previous", action="store_false", dest="guarded", help="Replay the prior adaptive rules")
    parser.add_argument("--morning-only", action="store_true", help="Replay the previous unscheduled morning strategy")
    try:
        result = simulate(**vars(parser.parse_args()))
    except ValueError as exc:
        parser.error(str(exc))
    print(f"Historical simulation | {len(result.trades)}/{MAX_SETUPS} setups | Net INR {result.net:+.2f}")
    for number, trade in enumerate(result.trades, 1):
        print(f"Setup {number}")
        for key, value in trade.items():
            print(key, f"{value:.2f}" if isinstance(value, float) else value)
    for skip in result.skipped:
        print(skip["side"], skip["status"])
