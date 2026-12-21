"""Offline opening-range experiment using saved Kite one-minute responses."""
import argparse
import json
import math
from strategy import assess, loss_controls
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
SCAN_END = 345  # 15:00 IST, in minutes after 09:15
MORNING_END = 65  # 10:20 IST
WINDOWS = ((15, 75), (75, 135), (135, 195), (195, 255), (255, SCAN_END))
MAX_SETUPS = len(WINDOWS)


@dataclass
class Session:
    trades: list = field(default_factory=list)
    status: str = ""
    skipped: list = field(default_factory=list)
    breakouts: list = field(default_factory=list)
    incomplete_windows: set = field(default_factory=set)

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


def exit_levels(buy_price, stop_points=STOP_POINTS, target_points=TARGET_POINTS):
    """Return stop and target premiums for a purchased call or put."""
    # Avoid binary rounding noise when a candle touches a level exactly.
    return round(buy_price - stop_points, 10), round(buy_price + target_points, 10)


def read(path):
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"))["data"]
    bars = parse_candles(data["candles"])
    bars.previous_close = data.get("previous_close")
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


def entry_filter(spot, option, start, i, side, indicators=None):
    """Return a rejection reason using only completed regular-session minutes."""
    times = [start + k * MINUTE for k in range(i + 1)]
    volume = getattr(option, "volume", {})
    if any(t not in option or t not in volume for t in times):
        return "missing option volume or candles"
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
    bars = [option[t] for t in times]
    volumes = [volume[t] for t in times]
    if volumes[-1] <= 0 or volumes[-1] <= 1.25 * math.fsum(volumes[-6:-1]) / 5:
        return "weak option volume"
    vwap = math.fsum(sum(b[1:4]) * v / 3 for b, v in zip(bars, volumes)) / math.fsum(volumes)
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


def simulate(spot, ce, pe, lot, fees, slip, capital=10000, daily_loss=2000, *, as_of=None, fixed=False, guarded=True, momentum=True, morning_only=False, confirmed=False, filtered=False, enhanced=False):
    return simulate_indices({"NIFTY": (spot, ce, pe, lot)}, fees, slip, capital,
                            daily_loss, as_of=as_of, fixed=fixed, guarded=guarded, momentum=momentum,
                            morning_only=morning_only, confirmed=confirmed, filtered=filtered, enhanced=enhanced)["NIFTY"]


def simulate_indices(instruments, fees, slip, capital=10000, daily_loss=2000, *, as_of=None, fixed=False, guarded=True, momentum=True, morning_only=False, confirmed=False, filtered=False, enhanced=False):
    """With as_of, use only closed bars for signals and allow an unfinished trade."""
    if not all(math.isfinite(x) and x > 0 for x in (capital, daily_loss)):
        raise ValueError("Capital and daily loss limit must be positive")
    if any(lot <= 0 for _, _, _, lot in instruments.values()) or not all(math.isfinite(x) and x >= 0 for x in (fees, slip)):
        raise ValueError("Use a positive lot and nonnegative costs")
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
        scan_end = min(SCAN_END, max(MORNING_END, (last_spot - start) // MINUTE - 10))

    def bar(series, i):
        t = start + i * MINUTE
        if t not in series:
            raise ValueError(f"Missing required candle at {t}")
        return series[t]

    if as_of is not None and as_of < start + 15 * MINUTE:
        return {name: Session(status="Waiting for the 09:15–09:29 opening range") for name in instruments}
    days = {name: Session() for name in instruments}
    ranges = {}
    for name, (spot, _, _, _) in instruments.items():
        opening = [bar(spot, i) for i in range(15)]
        high = max(b[1] for b in opening)
        low = min(b[2] for b in opening)
        ranges[name] = high, low, (high - low) * BREAKOUT_BUFFER
        # Count market events independently of open trades and risk filters.
        # A sustained move counts once, even when it spans two time windows.
        ready = True
        for window, (left, right) in enumerate(WINDOWS):
            for minute in range(left, min(right, scan_end)):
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

    def evaluate(i, side, option, lot, cash, remaining, metadata):
        entry_time = start + (i + 1) * MINUTE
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
        stop, target = exit_levels(entry, risk, reward)
        if stop <= 0:
            return dict(status=f"Skipped: entry too low for a {risk:g}-point stop",
                        side=side, net_inr=0, ending_inr=cash)
        # Entry includes slippage. Allow another adverse fill and all round-trip charges.
        planned_gain = (reward - slip) * lot - fees
        planned_loss = (risk + slip) * lot + fees
        ratio = planned_gain / planned_loss
        if not fixed and ratio < MIN_NET_RATIO:
            return dict(status=f"Skipped: net reward/risk {ratio:.2f} below {MIN_NET_RATIO:g}",
                        side=side, net_inr=0, ending_inr=cash)
        risk_cap = min(cash, capital) * RISK_FRACTION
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
        for j in range(i + 1, i + 11):
            if as_of is not None and as_of < start + (j + 1) * MINUTE:
                # Intrabar highs and lows are provisional.
                return dict(trade, status="Open simulation")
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
                if guarded and j < i + 10 and close >= entry + risk:
                    cost_recovery = entry + slip + fees / lot
                    distance = risk
                    if enhanced:
                        recent = [bar(option, k) for k in range(j-2, j+1)]
                        distance = min(risk, max(risk/2, 1.5*median(b[1]-b[2] for b in recent)))
                    candidate = math.ceil(round(max(cost_recovery, close - distance) * 100, 8)) / 100
                    if active_stop < candidate < close:
                        active_stop = candidate
                        trade["active_stop"] = active_stop
                        changes.append((start + (j + 1) * MINUTE, active_stop))
                    # Extend only an untouched target, once, starting next minute.
                    if (momentum and not trade["target_changes"] and j <= i + 8
                            and close >= entry + 0.8 * reward and close > o
                            and close >= floor + 0.75 * (h - floor) and active_stop >= cost_recovery):
                        target = round(target + risk / 2, 10)
                        trade["target"] = target
                        trade["target_changes"].append((start + (j + 1) * MINUTE, target))
                continue
            break
        else:
            j = i + 11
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
    i = 15
    while i < scan_end:
        window = next(n for n, (first, end) in enumerate(WINDOWS) if first <= i < end)
        if as_of is not None and as_of < start + (i + 1) * MINUTE:
            for name, day in days.items():
                high, low, buffer = ranges[name]
                if i < resume:
                    day.status = f"Cooldown until {start + resume*MINUTE:%H:%M} IST"
                elif name in pending:
                    day.status = "Waiting for a confirmed retest"
                elif window in used:
                    day.status = "Window filled. Waiting for the next scheduled opportunity."
                else:
                    day.status = (f"Waiting for a close above {high+buffer:,.2f} or below {low-buffer:,.2f}"
                                  if armed[name] else "Waiting for a close back inside the opening range")
            break
        # Rank simultaneous candidates using completed bars only.
        candidates = []
        for name, (spot, ce, pe, lot) in instruments.items():
            day = days[name]
            high, low, buffer = ranges[name]
            close = bar(spot, i)[3]
            if i < resume:
                day.status = "Cooldown after losing stop"
                continue
            if low <= close <= high:
                pending.pop(name, None)
                armed[name] = True
                continue
            side = breakout_side(close, high, low, buffer)
            first = i
            if name in pending:
                first, expected, slot = pending[name]
                if i-first > 5 or slot != window or (side and expected != side):
                    pending.pop(name)
                    continue
                if not side:
                    continue
                _, top, bottom, _ = bar(spot, i)
                level = high+buffer if side == "CE" else low-buffer
                if (bottom > level if side == "CE" else top < level):
                    continue
                pending.pop(name)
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
            option = ce if side == "CE" else pe
            boundary = high+buffer if side == "CE" else low-buffer
            metadata = {}
            if filtered:
                indicators = {}
                reason = entry_filter(spot, option, start, i, side, indicators)
                if enhanced and not reason:
                    check = assess(instruments, name, side, start+i*MINUTE, boundary, lot, indicators)
                    if isinstance(check, str):
                        reason = check
                        if reason.startswith("Waiting") and i-first < 5:
                            pending[name] = first, side, window
                    else:
                        metadata = check
                if reason:
                    day.skipped.append(dict(status="Skipped: " + reason, window=window,
                                            side=side, net_inr=0, ending_inr=capital+portfolio.net))
                    continue
            candidates.append((name, side, option, lot, metadata))
        candidates.sort(key=lambda c: c[-1].get("score", 0), reverse=True)
        for name, side, option, lot, metadata in candidates:
            day = days[name]
            result = evaluate(i, side, option, lot, capital + portfolio.net,
                              daily_loss - portfolio.losses, metadata)
            result["window"] = window
            if "entry" in result:
                if not morning_only:
                    used.add(window)
                result["signal_no"] = len(portfolio.trades) + 1
                day.trades.append(result)
                portfolio.trades.append(result)
                if enhanced and "exit" in result:
                    streak, pause = loss_controls(streak, result)
                    resume = (result["exit_bar"] - start) // MINUTE + 1 + pause
                    pending.clear()
                halt = ""
                if portfolio.losses >= daily_loss:
                    halt = "Daily loss limit reached"
                elif streak >= 3:
                    halt = "Daily loss limit reached after three losing stops"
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
