"""Experimental one-minute scalp signals for offline paper replays."""
from statistics import median
from market_flow import sweep, latest_sweep
from strategy import MINUTE, assess

SETUPS = ("ema", "vwap", "sweep", "burst")


def ema_pair(prices, period):
    """Previous and current EMA, seeded with a full simple moving average."""
    value = sum(prices[:period]) / period
    for price in prices[period:]:
        previous = value
        value += 2 * (price - value) / (period + 1)
    return previous, value


def triggers(spot, option, times, side):
    """Only times through the just-closed candle participate."""
    matches = []
    sign = 1 if side == "CE" else -1
    prices = [spot[t][3] for t in times]
    if len(prices) >= 22:
        fast0, fast = ema_pair(prices, 9)
        slow0, slow = ema_pair(prices, 21)
        if sign*(fast0-slow0) <= 0 < sign*(fast-slow):
            matches.append("ema")

    # VWAP belongs to the purchased option. Cash indices lack traded volume.
    volume = option.volume
    prev, now = times[-2:]
    total = sum(volume[t] for t in times[:-1])
    if total:
        vwap = sum(sum(option[t][1:])/3*volume[t] for t in times[:-1]) / total
        if (option[times[-3]][3] > vwap and option[prev][2] <= vwap <= option[prev][3]
                and option[now][3] > option[prev][1]):
            matches.append("vwap")

    event = sweep(spot, prev)
    edge = 1 if sign == 1 else 2
    if event and event["side"] == side and sign*(prices[-1]-spot[prev][edge]) > 0:
        matches.append("sweep")

    typical = median(spot[t][1]-spot[t][2] for t in times[-16:-1])
    if (typical > 0 and sign*(prices[-1]-prices[-2]) >= 1.5*typical
            and volume[now] >= 2*sum(volume[t] for t in times[-6:-1])/5):
        matches.append("burst")
    return matches


def candidates(inputs, name, start, i, mode, entry_filter):
    spot, ce, pe, lot = inputs[name]
    times = [start + k*MINUTE for k in range(i+1)]
    stamp = times[-1]
    event = latest_sweep(spot, stamp)
    for side, option in (("CE", ce), ("PE", pe)):
        if event and event["side"] != side:
            continue
        indicators = {}
        if entry_filter(spot, option, start, i, side, indicators):
            continue
        matches = triggers(spot, option, times, side)
        if not matches or (mode != "all" and mode not in matches):
            continue
        edge = 1 if side == "CE" else 2
        boundary = (max if side == "CE" else min)(spot[t][edge] for t in times[-11:-1])
        metadata = assess(inputs, name, side, stamp, boundary, lot, indicators, option=option)
        if isinstance(metadata, str):
            continue
        label = mode if mode != "all" else "+".join(matches)
        metadata["score_parts"]["breakout"] = metadata["score_parts"].pop("retest")
        metadata.update(strategy_version="scalp-"+label, entry_reason=label, setups=matches)
        yield name, side, option, lot, metadata
