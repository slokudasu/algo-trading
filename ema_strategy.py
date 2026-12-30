"""One-minute EMA 200 paper engine. All decisions use regular-session bars."""
from dataclasses import dataclass
from math import floor

from nifty import (Session, MINUTE, SESSION_MINUTES, MAX_SETUPS, MAX_PURCHASE, DAILY_LOSS_LIMIT,
                   MAX_TRADE_LOSS, WINDOWS, rupee_levels)

ALPHA = 2 / 201
TICK = .05
FIRST_ENTRY = 16
END_ENTRY = 365
HOLD = 10


@dataclass
class Curve:
    bars: list
    ema: list
    above: list
    prior: int

    @classmethod
    def build(cls, bars, times, seed):
        value = seed[0] if seed else None
        values, above, rows = [], [], []
        for t in times:
            row = bars[t]
            close = row[3]
            value = close if value is None else value + (close-value)*ALPHA
            rows.append(row)
            values.append(value)
            above.append(close > value)
        return cls(rows, values, above, seed[2] if seed else 0)

    def steady(self, i, direction):
        # Require 0.005% movement over five closes and at most two flips in ten.
        move = (self.ema[i] - self.ema[i-5]) * direction
        flips = sum(self.above[k] != self.above[k-1] for k in range(i-9, i+1))
        return move > self.ema[i-5]*.00005 and flips <= 2


def five_minute_bias(index, seed):
    """One bias per closed 5m candle, aligned to the 09:15 open."""
    value, count = (seed[0], seed[2]) if seed else (None, 0)
    bias = []
    for row in index.bars[4::5]:
        close = row[3]
        value = close if value is None else value+(close-value)*ALPHA
        count += 1
        bias.append(0 if count < 200 else int(close > value)-int(close < value))
    return bias


def setup(curves, i, side, mode, bias=None):
    index, call, put = curves
    direction = 1 if side == 'CE' else -1
    leg, other = (call, put) if side == 'CE' else (put, call)
    if i < FIRST_ENTRY-1 or any(c.prior+i+1 < 200 for c in curves) or not leg.above[i]:
        return
    cross = not leg.above[i-1]
    if mode == 'crossover':
        return 'Crossover' if cross else None
    if (other.bars[i][3] >= other.ema[i] or
            direction*(index.bars[i][3]-index.ema[i]) <= 0 or
            not index.steady(i, direction) or not leg.steady(i, 1) or
            leg.ema[i] <= leg.ema[i-1] or not other.steady(i, -1)):
        return
    touched = leg.bars[i][2] <= leg.ema[i]
    if mode == 'mtf':
        # Never use the partially formed 5m candle or the trigger bar.
        if bias[(i+1)//5-1] != direction or not touched or cross:
            return
        # First return to the EMA within ten candles of a closed upward cross.
        for k in range(i-1, i-11, -1):
            if leg.above[k] and not leg.above[k-1]:
                return 'Breakout + retest (1m / 5m)'
            if not leg.above[k] or leg.bars[k][2] <= leg.ema[k]:
                return
        return
    recent = not all(leg.above[i-10:i])
    if not cross and touched and recent:
        return 'Retest'
    if mode == 'retest':
        return
    if index.above[i-1] != index.above[i]:
        return 'Reversal'
    if cross:
        return 'Breakout'
    if touched:
        return 'Bounce'
    if direction < 0 and index.bars[i][1] >= index.ema[i]:
        return 'Rejection'
    if direction > 0 and index.bars[i][2] <= index.ema[i]:
        return 'Bounce'


def open_trade(side, strike, leg, i, when, lot, fees, slip, kind, number, window):
    trigger = round(leg.bars[i-1][1]+TICK, 8)
    opening, high, _, _ = leg.bars[i]
    if high < trigger:
        return
    entry = round(max(opening, trigger)+slip, 8)
    stop, target = rupee_levels(entry, lot, fees, slip)
    risk = (entry-stop+slip)*lot+fees
    reward = (target-entry-slip)*lot-fees
    if entry*lot+fees > MAX_PURCHASE or not 0 < stop < entry-slip or risk > MAX_TRADE_LOSS+1e-6:
        return
    return dict(side=side, strike=strike, signal_no=number, window=window,
                setup='EMA 200 '+kind, entry_bar=when, entry=entry, lot=lot,
                stop=stop, active_stop=stop, target=target, initial_target=target,
                stop_changes=[], target_changes=[], stop_points=round(entry-stop, 4),
                target_points=round(target-entry, 4), exposure_inr=entry*lot+fees,
                planned_loss=risk, planned_gain=reward, net_ratio=reward/risk,
                ema=leg.ema[i-1], hold_seconds=HOLD*60)


def manage(trade, leg, i, when, fees, slip):
    opening, high, low, close = leg.bars[i]
    stop, target = trade['active_stop'], trade['target']
    trade['alert_price'] = close
    # A gap precedes intrabar extremes. Otherwise resolve ambiguous ranges against us.
    if opening >= target:
        fill, reason = target, 'target'
    elif low <= stop:
        fill = stop if when == trade['entry_bar'] else min(stop, opening)
        reason = 'trailing' if stop > trade['stop'] else 'stop'
        trade['ambiguous'] = high >= target or when == trade['entry_bar']
    elif high >= target:
        fill, reason = target, 'target'
    elif close <= leg.ema[i]:
        fill, reason = close, 'reversal'
    elif when+MINUTE-trade['entry_bar'] >= HOLD*MINUTE or (when.hour, when.minute) == (15,29):
        fill, reason = close, 'timeout'
    else:
        # Only the next bar can hit a stop calculated from this close.
        trail = round(floor(leg.ema[i]/TICK)*TICK, 2)
        if trail > stop:
            trade['active_stop'] = trail
            trade['stop_changes'].append((when, trail))
        return False
    sold = max(0, round(fill-slip, 8))
    trade.update(exit=sold, exit_bar=when, reason=reason,
                 net_inr=round((sold-trade['entry'])*trade['lot']-fees, 2))
    return True


def simulate(inputs, strikes, seeds, cutoff, fees, slip, mode='combined', *, higher=None, wings=None):
    if mode not in ('combined','crossover','retest','mtf'):
        raise ValueError(mode)
    start = cutoff.replace(hour=9, minute=15, second=0, microsecond=0)
    size = min(SESSION_MINUTES, max(0, (cutoff-start)//MINUTE))
    times = [start+k*MINUTE for k in range(size)]
    days = {n:Session(status='Waiting for EMA 200 confirmation') for n in inputs}
    if size < FIRST_ENTRY:
        return days
    markets, biases = {}, {}
    for name, (spot, ce, pe, lot) in inputs.items():
        index = Curve.build(spot, times, seeds[name][0])
        biases[name] = five_minute_bias(index, (higher or {}).get(name))
        markets[name] = {}
        pairs = [(strikes[name], ce, pe, seeds[name][1:]), *(wings or {}).get(name, [])]
        for strike, calls, puts, initial in pairs:
            markets[name][strike] = (index, Curve.build(calls, times, initial[0]),
                                     Curve.build(puts, times, initial[1]))

    def candidates(name, i):
        for strike, curves in markets[name].items():
            for side, leg in zip(('CE','PE'), curves[1:]):
                kind = setup(curves, i, side, mode, biases[name])
                if kind:
                    yield strike, side, leg, kind

    active = None
    losses = count = 0
    for i, stamp in enumerate(times):
        if active:
            name, trade, leg = active
            if manage(trade, leg, i, stamp, fees, slip):
                losses += max(0, -trade['net_inr'])
                active = None
            continue
        if count >= MAX_SETUPS or losses+MAX_TRADE_LOSS > DAILY_LOSS_LIMIT or i < FIRST_ENTRY or i >= END_ENTRY:
            continue
        window = next(n for n,(a,b) in enumerate(WINDOWS) if a <= i < b)
        for name in markets:
            for strike, side, leg, kind in candidates(name, i-1):
                days[name].breakouts.append((window, side))
                trade = open_trade(side, strike, leg, i, stamp, inputs[name][3],
                                   fees, slip, kind, count+1, window)
                if trade:
                    days[name].trades.append(trade)
                    count += 1
                    if manage(trade, leg, i, stamp, fees, slip):
                        losses += max(0, -trade['net_inr'])
                    else:
                        active = name, trade, leg
                    break
            else:
                continue
            break
    for name, day in days.items():
        if losses+MAX_TRADE_LOSS > DAILY_LOSS_LIMIT:
            day.status = 'Daily loss limit · halted'
        elif count >= MAX_SETUPS or size >= END_ENTRY:
            day.status = 'Entry period ended'
        elif active:
            day.status = 'Monitoring open paper position'
        elif mode == 'mtf' and not any(biases[name]):
            day.status = 'Waiting for 5m EMA 200 direction or history'
        elif all(min(c.prior+size for c in pair) < 200 for pair in markets[name].values()):
            day.status = 'EMA 200 warming up · insufficient prior closes'
        else:
            for strike, side, leg, kind in candidates(name, size-1):
                day.watch = (side, start+size*MINUTE)
                day.watch_strike = strike
                day.watch_note = f'EMA 200 {kind} | watch {strike:g} {side} above {leg.bars[-1][1]:.2f} for one minute'
                break
    return days
