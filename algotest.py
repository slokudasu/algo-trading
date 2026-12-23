"""AlgoTest's documented exit rules, reimplemented from public documentation.

Every function here reproduces behaviour stated on docs.algotest.in. Rules are
labelled by the instrument they reference: Underlying Points and Underlying %
trigger on the index, everything else on the option's premium or delta.

Nothing in this module reads a market feed. Callers supply entry levels and the
current level, so the rules can be asserted against the worked examples in
AlgoTest's own documentation.
"""
import math
from datetime import time

VERSION = "algotest-rules-v1"

POINTS = "points"
UNDERLYING_POINTS = "underlying_points"
PERCENT = "percent"
UNDERLYING_PERCENT = "underlying_percent"
DELTA = "delta"
UNITS = (POINTS, UNDERLYING_POINTS, PERCENT, UNDERLYING_PERCENT, DELTA)

MTM = "mtm"
TOTAL_PREMIUM_PERCENT = "total_premium_percent"
OVERALL_UNITS = (MTM, TOTAL_PREMIUM_PERCENT)

ENTRY_EARLIEST = time(9, 16)
EXIT_LATEST = time(15, 44)
MAX_REENTRIES = 5


def premium_direction(position):
    """+1 when a position gains as its premium rises."""
    if position == "buy":
        return 1
    if position == "sell":
        return -1
    raise ValueError(f"position must be buy or sell, not {position!r}")


def underlying_direction(position, option_type):
    """+1 when a position gains as the index rises."""
    if option_type not in ("CE", "PE"):
        raise ValueError(f"option_type must be CE or PE, not {option_type!r}")
    return premium_direction(position) * (1 if option_type == "CE" else -1)


def _amount(base, unit, value):
    if not value >= 0:
        raise ValueError("rule value must be non-negative")
    if unit in (POINTS, UNDERLYING_POINTS):
        return float(value)
    if unit in (PERCENT, UNDERLYING_PERCENT):
        return base * value / 100.0
    raise ValueError(f"unknown unit {unit!r}")


def _level(entry, unit, value, position, option_type, spot, delta, *, stop):
    """Shared stop/target solve. Stops sit against the position, targets with it."""
    side = -1 if stop else 1
    if unit in (POINTS, PERCENT):
        return entry + side * premium_direction(position) * _amount(entry, unit, value)
    if unit in (UNDERLYING_POINTS, UNDERLYING_PERCENT):
        if spot is None:
            raise ValueError(f"{unit} requires the spot price at entry")
        return spot + side * underlying_direction(position, option_type) * _amount(spot, unit, value)
    if unit == DELTA:
        if delta is None:
            raise ValueError("delta rules require the delta at entry")
        return delta + side * premium_direction(position) * value
    raise ValueError(f"unknown unit {unit!r}")


def stop_level(entry, unit, value, *, position, option_type, spot=None, delta=None):
    """Premium, index or delta at which a leg's stop-loss triggers."""
    return _level(entry, unit, value, position, option_type, spot, delta, stop=True)


def target_level(entry, unit, value, *, position, option_type, spot=None, delta=None):
    """Premium, index or delta at which a leg's target triggers."""
    return _level(entry, unit, value, position, option_type, spot, delta, stop=False)


def stop_hit(level, current, position):
    """True once the stop side has been crossed."""
    if position == "buy":
        return current <= level
    if position == "sell":
        return current >= level
    raise ValueError(f"position must be buy or sell, not {position!r}")


def target_hit(level, current, position):
    """True once the target side has been crossed."""
    if position == "buy":
        return current >= level
    if position == "sell":
        return current <= level
    raise ValueError(f"position must be buy or sell, not {position!r}")


def trail_stop(initial, entry, best, unit, step, amount, *, position, delta_entry=None):
    """Ratcheted Trail SL: move the stop Y for every X of favourable movement.

    `best` is the most favourable level reached since entry -- the highest
    premium or delta for a buy, the lowest for a sell -- so the stop only ever
    tightens. Movement is counted in whole steps; a partial step does nothing.

    AlgoTest's percentage example quotes stops of 190 and 200 that match neither
    the rule it states nor its own points example, so the stated rule is what is
    implemented here.
    """
    if unit == DELTA:
        if delta_entry is None:
            raise ValueError("delta trail requires delta_entry")
        favourable = premium_direction(position) * (best - delta_entry)
        move, per = float(step), float(amount)
    elif unit == POINTS:
        favourable = premium_direction(position) * (best - entry)
        move, per = float(step), float(amount)
    elif unit == PERCENT:
        if not entry > 0:
            raise ValueError("percentage trail requires a positive entry price")
        favourable = premium_direction(position) * (best - entry)
        move, per = entry * step / 100.0, entry * amount / 100.0
    else:
        raise ValueError(f"unknown trail unit {unit!r}")
    if not move > 0:
        raise ValueError("trail step must be positive")
    if per < 0:
        raise ValueError("trail amount must be non-negative")
    steps = math.floor(max(favourable, 0.0) / move)
    return initial + premium_direction(position) * steps * per


def overall_level(value, unit, *, total_premium=None):
    """Strategy-level stop or target, expressed as a rupee threshold."""
    if unit == MTM:
        if not value >= 0:
            raise ValueError("MTM level must be non-negative")
        return float(value)
    if unit == TOTAL_PREMIUM_PERCENT:
        if total_premium is None:
            raise ValueError("total premium percent requires total_premium")
        if total_premium <= 0:
            raise ValueError("total_premium must be positive")
        if not 0 <= value <= 100:
            raise ValueError("premium percent must be between 0 and 100")
        return total_premium * value / 100.0
    raise ValueError(f"unknown overall unit {unit!r}")


def profit_floor(profit, start, amount, *, step=0, per=0):
    """Locked profit once `profit` reaches `start`, or None while below.

    Lock:             start=Y, amount=X, step=0       -> flat X
    Lock and Trail:   start=Y, amount=X, step=Z, per=W -> X plus W every Z
    """
    if profit < start:
        return None
    if step == 0:
        return amount
    if not step > 0:
        raise ValueError("trail step must be positive")
    if per < 0:
        raise ValueError("trail amount must be non-negative")
    return amount + math.floor((profit - start) / step) * per


def overall_stop(initial_loss, profit, *, step, per):
    """Overall Trail SL: tighten a loss limit by `per` for every `step` of profit.

    Returns the rupee loss still tolerated; the strategy exits once the MTM
    falls to or below its negative.
    """
    if initial_loss < 0:
        raise ValueError("initial_loss must be non-negative")
    if not step > 0:
        raise ValueError("trail step must be positive")
    if per < 0:
        raise ValueError("trail amount must be non-negative")
    return initial_loss - math.floor(max(profit, 0.0) / step) * per


def total_premium(entries, quantities):
    """Combined entry premium across legs, which sets percentage-based levels."""
    if not len(entries) == len(quantities):
        raise ValueError("entries and quantities must align")
    return sum(e * q for e, q in zip(entries, quantities))


def mtm(entries, current, positions, quantities):
    """Unrealised MTM across legs, in rupees."""
    if not len(entries) == len(current) == len(positions) == len(quantities):
        raise ValueError("legs must align")
    return sum(q * premium_direction(p) * (c - e)
               for e, c, p, q in zip(entries, current, positions, quantities))


def momentum(entry_at, current, amount, unit, *, position):
    """Simple Momentum: wait for the premium to move `amount` after the condition."""
    if unit not in (POINTS, PERCENT):
        raise ValueError(f"momentum unit must be points or percent, not {unit!r}")
    step = amount if unit == POINTS else entry_at * amount / 100.0
    if not step > 0:
        raise ValueError("momentum amount must be positive")
    return premium_direction(position) * (current - entry_at) >= step


def breakeven_stops(stops, entries, *, scope="legs"):
    """Trail SL to Breakeven, applied once any leg's stop has been hit.

    scope "legs" moves only legs that already carry a stop; scope "all" moves
    every leg to its own entry price.
    """
    if scope not in ("legs", "all"):
        raise ValueError(f"scope must be legs or all, not {scope!r}")
    if not stops.keys() <= entries.keys():
        raise ValueError("every stopped leg needs an entry price")
    return {leg: (entries[leg] if scope == "all" or stops.get(leg) is not None else None)
            for leg in entries}


def reenter(count, *, max_reentries=MAX_REENTRIES):
    """True while AlgoTest would re-enter after an exit, at most 5 times."""
    if count < 0:
        raise ValueError("re-entry count cannot be negative")
    return count < max_reentries


def check_times(entry_time, exit_time):
    """Validate the session window AlgoTest enforces for index F&O."""
    if entry_time < ENTRY_EARLIEST:
        raise ValueError(f"entry cannot be before {ENTRY_EARLIEST.strftime('%H:%M')}")
    if exit_time > EXIT_LATEST:
        raise ValueError(f"exit cannot be after {EXIT_LATEST.strftime('%H:%M')}")
    if exit_time <= entry_time:
        raise ValueError("exit must be after entry")


def entry_allowed(stamp, entry_time, stop_monitoring=None):
    """Enter at `entry_time`, and never once `stop_monitoring` has passed."""
    now = stamp.time()
    if now < entry_time:
        return False
    if stop_monitoring is not None and now > stop_monitoring:
        return False
    return True


def exit_due(stamp, exit_time):
    """Force-close any open position at the configured exit time."""
    return stamp.time() >= exit_time
