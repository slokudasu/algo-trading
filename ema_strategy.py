"""One-minute EMA 200 paper engine. All decisions use regular-session bars."""
from dataclasses import dataclass
from math import floor
from decimal import Decimal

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


INDEX_SETUPS = {'break_next':'B - Next candle break', 'reject_retest':'C - Retest rejection'}
RETEST_LIMIT = 3


def index_trigger(index, i, mode):
    """Use the most recent close-to-close index cross, never a premium cross."""
    if i < FIRST_ENTRY-1 or index.prior+i+1 < 200:
        return
    close = index.bars[i][3]
    direction = 1 if close > index.ema[i] else -1
    if close == index.ema[i]:
        return
    side = 'CE' if direction == 1 else 'PE'
    limit = 1 if mode == 'break_next' else RETEST_LIMIT
    extreme = 1 if direction == 1 else 2
    touch = 2 if direction == 1 else 1
    for k in range(i-1,i-limit-1,-1):
        if direction*(index.bars[k][3]-index.ema[k]) <= 0:
            return
        if index.bars[k-1][3] == index.ema[k-1]:
            return
        if direction*(index.bars[k-1][3]-index.ema[k-1]) < 0:
            if index.prior+k < 200:
                return
            if mode == 'break_next':
                if direction*(index.bars[i][extreme]-index.bars[k][extreme]) > 0:
                    return side,k
            elif (direction*(index.bars[i][touch]-index.ema[i]) <= 0 and
                  all(direction*(index.bars[j][touch]-index.ema[j]) > 0 for j in range(k+1,i))):
                return side,k
            return


def premium_support(curves, i, side):
    _, call, put = curves
    bought, opposite = (call, put) if side=='CE' else (put, call)
    return (min(bought.prior,opposite.prior)+i+1 >= 200 and bought.above[i]
            and opposite.bars[i][3] < opposite.ema[i])


EXPERIMENTS = {
    'index_cross': 'Index crossover',
    'index_retest': 'Index retest',
    'premium_confirm': 'Premium confirmation',
}


def confirmed_pair(curves, i, side, bias, require_five):
    """Require the index and both premiums to agree on two finished bars."""
    index, call, put = curves
    leg, other = (call, put) if side == 'CE' else (put, call)
    sign = 1 if side == 'CE' else -1
    if i < 1 or min(c.prior+i for c in curves) < 200:
        return False
    for j in (i-1, i):
        if (sign*(index.bars[j][3]-index.ema[j]) <= 0 or
                leg.bars[j][3] <= leg.ema[j] or other.bars[j][3] >= other.ema[j]):
            return False
        if require_five and (j < 4 or bias[(j+1)//5-1] != sign):
            return False
    return True


def experiment_setup(curves, i, side, mode, bias):
    index, call, put = curves
    direction = 1 if side == 'CE' else -1
    leg, other = (call, put) if side == 'CE' else (put, call)
    if i < FIRST_ENTRY-1 or index.prior+i+1 < 200:
        return

    def aligned(j):
        return direction*(index.bars[j][3]-index.ema[j]) > 0

    def touched(j):
        extreme = index.bars[j][2 if direction == 1 else 1]
        return direction*(extreme-index.ema[j]) <= 0

    if not aligned(i):
        return
    if mode == 'index_cross':
        return EXPERIMENTS[mode] if not aligned(i-1) else None
    if mode == 'index_retest':
        if not touched(i):
            return
        for j in range(i-1, i-11, -1):
            if not aligned(j):
                return
            if not aligned(j-1):
                return EXPERIMENTS[mode]
            if touched(j):
                return
        return

    # Signal once when all three closes and the latest finished 5m bar agree.
    def confirmed(j):
        return (min(leg.prior, other.prior)+j+1 >= 200 and aligned(j)
                and bias[(j+1)//5-1] == direction and leg.above[j]
                and other.bars[j][3] < other.ema[j])
    if confirmed(i) and not confirmed(i-1):
        return EXPERIMENTS[mode]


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
    trigger = 0 if kind in (*EXPERIMENTS.values(), *INDEX_SETUPS.values()) else round(leg.bars[i-1][1]+TICK, 8)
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


def raise_trail(trade, leg, i, when):
    trail = round(floor(leg.ema[i]/TICK)*TICK, 2)
    if 'trail_trigger' in trade:
        if leg.bars[i][3] < trade['trail_trigger'] and not trade['stop_changes']:
            return
        trail = max(trail, trade['breakeven'])
    if trail > trade['active_stop']:
        trade['active_stop'] = trail
        trade['stop_changes'].append((when, trail))


def candle_stop(bars, i):
    """Use only the current completed minute and last fully closed 5m body."""
    end = (i + 1) // 5 * 5
    if not end:
        return
    open5, close5 = bars[end-5][0], bars[end-1][3]
    open1, close1 = bars[i][0], bars[i][3]
    if close5 <= open5 or close1 <= open1:
        return
    tick = Decimal(str(TICK))
    base = (Decimal(str(open1)) + Decimal(str(open5))) / 2
    return float((base // tick - 1) * tick)


def swing_stop(bars, i):
    """Confirm a strict five-minute pivot only at the close of its right neighbor."""
    end = i + 1  # minute zero is 09:15 IST
    if end < 15 or end % 5:
        return
    left, pivot, right = (min(row[2] for row in bars[j:j+5])
                          for j in range(end-15, end, 5))
    if pivot < min(left, right):
        tick = Decimal(str(TICK))
        return float((Decimal(str(pivot)) // tick - 1) * tick)


def dynamic_exit(trade, leg, index, i, when):
    opening, high, low, close = leg.bars[i]
    stop = trade['active_stop']
    if opening <= stop or (not trade.get('pending_exit') and low <= stop):
        return min(opening,stop), 'trailing' if stop>trade['stop'] else 'stop'
    if trade.get('pending_exit'):
        return opening, 'reversal'
    if (when.hour,when.minute)==(15,29):
        trade['session_close'] = True
        return close,'timeout'
    direction = 1 if trade['side']=='CE' else -1
    if direction*(index.bars[i][3]-index.ema[i]) <= 0 or close <= leg.ema[i]:
        # Treat a close across either EMA as confirmation, fill at the following open.
        trade['pending_exit'] = 'index' if direction*(index.bars[i][3]-index.ema[i]) <= 0 else 'premium'
        return
    # A completed bar can only change the stop for subsequent bars.
    if trade.get('swing_trail'):
        if when - 9*MINUTE < trade['entry_bar']:
            return
        protected = swing_stop(leg.bars, i)
    else:
        protected = candle_stop(leg.bars, i)
    if protected is not None and stop < protected < close:
        trade['active_stop'] = protected
        trade['stop_changes'].append((when,protected))


def manage(trade, leg, i, when, fees, slip, index=None):
    opening, high, low, close = leg.bars[i]
    stop, target = trade['active_stop'], trade['target']
    trade['alert_price'] = close
    # A gap precedes intrabar extremes. Otherwise resolve ambiguous ranges against us.
    if trade.get('dynamic_exit'):
        decision = dynamic_exit(trade,leg,index,i,when)
        if decision is None:
            return False
        fill, reason = decision
    elif opening >= target:
        fill, reason = target, 'target'
    elif low <= stop:
        fill = stop if when == trade['entry_bar'] else min(stop, opening)
        reason = 'trailing' if stop > trade['stop'] else 'stop'
        trade['ambiguous'] = high >= target or ('mode' not in trade and when == trade['entry_bar'])
    elif high >= target:
        fill, reason = target, 'target'
    elif (index is not None and trade.get('mode') in ('index_cross','index_retest',*INDEX_SETUPS)):
        # Index entries may start below the premium EMA. Exit on index invalidation.
        direction = 1 if trade['side']=='CE' else -1
        if direction*(index.bars[i][3]-index.ema[i]) <= 0:
            fill, reason = close, 'reversal'
        elif when+MINUTE-trade['entry_bar'] >= HOLD*MINUTE:
            fill, reason = close, 'timeout'
        else:
            if close > leg.ema[i]:
                raise_trail(trade,leg,i,when)
            return False
    elif close <= leg.ema[i]:
        fill, reason = close, 'reversal'
    elif when+MINUTE-trade['entry_bar'] >= HOLD*MINUTE or (when.hour, when.minute) == (15,29):
        fill, reason = close, 'timeout'
    else:
        # Only the next bar can hit a stop calculated from this close.
        raise_trail(trade,leg,i,when)
        return False
    sold = max(0, round(fill-slip, 8))
    trade.update(exit=sold, exit_bar=when, reason=reason,
                 net_inr=round((sold-trade['entry'])*trade['lot']-fees, 2))
    return True


def simulate(inputs, strikes, seeds, cutoff, fees, slip, mode='combined', *, higher=None, wings=None, protected=True, dynamic=True, swing_trail=False):
    if mode not in INDEX_SETUPS and mode not in EXPERIMENTS and mode not in ('combined','crossover','retest','mtf'):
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

    guarded = protected and (mode in EXPERIMENTS or mode == 'mtf')
    exited = {}

    def candidates(name, i):
        levels = markets[name]
        if mode in INDEX_SETUPS:
            index = levels[strikes[name]][0]
            trigger = index_trigger(index,i,mode)
            if not trigger:
                return
            side,k = trigger
            if days[name].trades and times[k] <= days[name].trades[-1]['exit_bar']:
                return
            spot = index.bars[i][3]
            # Choose once from data available at confirmation, before seeing the fill.
            ranked = sorted(levels,key=lambda strike:(
                not premium_support(levels[strike],i,side), abs(strike-spot), strike))
            for strike in ranked:
                if protected and not premium_support(levels[strike],i,side):
                    continue
                leg = levels[strike][1 if side=='CE' else 2]
                if leg.bars[i][3]*inputs[name][3]+fees <= MAX_PURCHASE:
                    yield strike,side,leg,INDEX_SETUPS[mode]
                    return
            return
        if mode in EXPERIMENTS:
            spot = markets[name][strikes[name]][0].bars[i][3]
            levels = sorted(levels,key=lambda k:(abs(k-spot),k))
        for strike in levels:
            curves = markets[name][strike]
            for side, leg in zip(('CE','PE'), curves[1:]):
                if guarded and not confirmed_pair(curves,i,side,biases[name],mode in ('premium_confirm','mtf')):
                    continue
                # A new experiment trigger must precede the confirming close.
                trigger_index = i-1 if guarded and mode in EXPERIMENTS else i
                if guarded and trigger_index <= exited.get((name,side),-1):
                    continue
                if mode in EXPERIMENTS:
                    kind = experiment_setup(curves,trigger_index,side,mode,biases[name])
                    if leg.bars[i][3]*inputs[name][3]+fees > MAX_PURCHASE:
                        continue
                else:
                    kind = setup(curves, i, side, mode, biases[name])
                if kind and guarded and (name,side) in exited and mode in ('mtf','index_retest'):
                    # A retest of a breakout from before the last exit is stale.
                    last = exited[name,side]
                    if mode == 'mtf':
                        fresh = any(leg.above[k] and not leg.above[k-1]
                                    for k in range(max(last+1,i-10),i))
                    else:
                        direction = 1 if side=='CE' else -1
                        index = curves[0]
                        fresh = any(direction*(index.bars[k][3]-index.ema[k]) <= 0
                                    for k in range(max(last,trigger_index-11),trigger_index))
                    if not fresh:
                        continue
                if kind:
                    yield strike, side, leg, kind

    active = None
    # B and C have no daily quota. Legacy experiments retain their original cap.
    entry_limit = None if mode in INDEX_SETUPS else MAX_SETUPS
    losses = count = 0
    for i, stamp in enumerate(times):
        if active:
            name, trade, leg = active
            if manage(trade, leg, i, stamp, fees, slip, markets[name][trade["strike"]][0]):
                losses += max(0, -trade['net_inr'])
                exited[name,trade['side']] = i
                active = None
            continue
        if (entry_limit is not None and count >= entry_limit) or losses+MAX_TRADE_LOSS > DAILY_LOSS_LIMIT or i < FIRST_ENTRY or i >= END_ENTRY:
            continue
        window = next(n for n,(a,b) in enumerate(WINDOWS) if a <= i < b)
        for name in markets:
            for strike, side, leg, kind in candidates(name, i-1):
                days[name].breakouts.append((window, side))
                trade = open_trade(side, strike, leg, i, stamp, inputs[name][3],
                                   fees, slip, kind, count+1, window)
                if not trade and mode in (*EXPERIMENTS,*INDEX_SETUPS):
                    break
                if trade:
                    if mode in (*EXPERIMENTS,*INDEX_SETUPS):
                        bias = biases[name][i//5-1]
                        trend = 'neutral' if not bias else 'aligned' if (side=='CE') == (bias>0) else 'opposed'
                        trade.update(mode=mode, signal_bar=times[i-1], five_minute=trend)
                    if mode in INDEX_SETUPS:
                        curves = markets[name][strike]
                        _,k = index_trigger(curves[0],i-1,mode)
                        trade.update(cross_bar=times[k],premium_confirmed=premium_support(curves,i-1,side))
                    if dynamic and mode in INDEX_SETUPS:
                        trade.update(dynamic_exit=True,swing_trail=swing_trail,target=None,initial_target=None,
                                     hold_seconds=(start+SESSION_MINUTES*MINUTE-stamp).total_seconds())
                        for field in ('planned_gain','net_ratio','target_points'):
                            trade.pop(field)
                    elif guarded or mode in INDEX_SETUPS:
                        # Net +1R and break-even, rounded up to a tradable price.
                        _, trigger = rupee_levels(trade['entry'],trade['lot'],fees,slip,gain=Decimal(str(round(trade['planned_loss'], 8))))
                        _, flat = rupee_levels(trade['entry'],trade['lot'],fees,slip,gain=0)
                        trade.update(trail_trigger=trigger,breakeven=flat)
                    days[name].trades.append(trade)
                    count += 1
                    if manage(trade, leg, i, stamp, fees, slip, markets[name][trade["strike"]][0]):
                        losses += max(0, -trade['net_inr'])
                        exited[name,side] = i
                    else:
                        active = name, trade, leg
                    break
            else:
                continue
            break
    for name, day in days.items():
        if losses+MAX_TRADE_LOSS > DAILY_LOSS_LIMIT:
            day.status = 'Daily loss limit · halted'
        elif (entry_limit is not None and count >= entry_limit) or size >= END_ENTRY:
            day.status = 'Entry period ended'
        elif active:
            day.status = 'Monitoring open paper position'
        elif mode == 'mtf' and not any(biases[name]):
            day.status = 'Waiting for 5m EMA 200 direction or history'
        elif all(min(c.prior+size for c in pair) < 200 for pair in markets[name].values()):
            day.status = 'EMA 200 warming up · insufficient prior closes'
        else:
            for strike, side, leg, kind in candidates(name, size-1):
                if mode in INDEX_SETUPS:
                    day.watch = (side,start+size*MINUTE)
                    day.watch_strike = strike
                    day.watch_note = f'{kind} | {strike:g} {side} at next open'
                    break
                if mode in EXPERIMENTS:
                    day.watch_note = f'{kind} | {strike:g} {side} at next open'
                    break
                day.watch = (side, start+size*MINUTE)
                day.watch_strike = strike
                day.watch_note = f'EMA 200 {kind} | watch {strike:g} {side} above {leg.bars[-1][1]:.2f} for one minute'
                break
    return days
