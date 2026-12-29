"""Offline NIFTY spot Gann research. Run python gann_levels.py for saved sessions.

The first five minutes establish the reference range. Confirmation uses either
one- or five-minute bars, always closed. No broker, journal or alert writes.
"""
import csv
import math
from datetime import datetime
from pathlib import Path

from nifty import IST, MINUTE, MAX_SETUPS, PACED_MAX_ATR, read, simulate_indices


def gann_angle(price):
    if not math.isfinite(price) or price < 0:
        raise ValueError("Expected a finite non-negative spot price")
    return (math.sqrt(price) * 180 - 225) % 360


def compute_candle_gann_levels(high, low):
    if not 0 < low <= high or not math.isfinite(high):
        raise ValueError("Expected finite positive low <= high")
    midpoint = (high + low) / 2
    base = math.floor((math.sqrt(low)*180 - 225) / 360)
    top = math.floor((math.sqrt(high)*180 - 225) / 360)
    # Each 360-degree boundary is the following cycle's zero. Count it once.
    levels = []
    for total in range((base-1)*360, (top+2)*360+1, 90):
        root = (total + 225) / 180
        if root >= 0:
            levels.append(dict(cycle=total//360, angle=total % 360,
                               total_angle=total, price=round(root*root, 2)))
    return dict(high=high, low=low, midpoint=midpoint, base_cycle=base, levels=levels,
                high_angle=round(gann_angle(high), 2), low_angle=round(gann_angle(low), 2),
                midpoint_angle=round(gann_angle(midpoint), 2))


def confirmations(spot, start, minutes=1, *, at_minute=None):
    """Yield (final minute index, side, level) on first retest within five minutes."""
    if minutes not in (1, 5):
        raise ValueError("Use 1 or 5 minutes")
    opening = [spot.get(start+i*MINUTE) for i in range(5)]
    if not all(opening):
        return
    report = compute_candle_gann_levels(max(b[1] for b in opening), min(b[2] for b in opening))
    levels = [row["price"] for row in report["levels"]]
    first, stop = 5, 375
    if at_minute is not None:
        if minutes != 1 or not 5 <= at_minute < stop:
            raise ValueError("Single-minute lookup requires a valid 1m session offset")
        first, stop = max(5, at_minute - 5), at_minute + 1
    prior = spot.get(start + (first-1)*MINUTE)
    previous = prior[3] if prior else None
    pending = {}
    for left in range(first, stop, minutes):
        i = left + minutes - 1
        group = [spot.get(start+j*MINUTE) for j in range(left, i+1)]
        if not all(group):
            previous = None
            pending.clear()
            continue
        high, low, close = max(b[1] for b in group), min(b[2] for b in group), group[-1][3]
        for level, (side, expiry) in list(pending.items()):
            held = close > level if side == "CE" else close < level
            if i > expiry or not held:
                del pending[level]
            elif low <= level <= high:
                del pending[level]
                if at_minute is None or i == at_minute:
                    yield i, side, level
        if previous is not None:
            for level in levels:
                if previous <= level < close:
                    pending[level] = ("CE", i+5)
                elif previous >= level > close:
                    pending[level] = ("PE", i+5)
        previous = close


class GannResearch:
    """Use the existing offline idea hook. Reuse the rolling exit profile."""
    weighted = adaptive = False
    sensex_atr = PACED_MAX_ATR

    def __init__(self, spot, events, minutes, strict=False):
        self.spot, self.minutes = spot, minutes
        self.range_fade = not strict
        self.events = {}
        for i, side, level in events:
            self.events.setdefault(i, []).append((side, level))

    def fade(self, spot, start, i):
        if spot is not self.spot:
            return []
        return [(side, level, None, None, dict(
                    strategy_version="rolling-v1", setup="gann_retest", lookback=self.minutes,
                    breakout_level=level, entry_reason=f"Gann {self.minutes}m retest {level:.2f}"))
                for side, level in self.events.get(i, ())]

    def screen(self, spot, option, opposite, start, i, side, setup, metadata):
        if spot is self.spot and not self.range_fade:
            if not any(s == side for s, _ in self.events.get(i, ())):
                return "No matching Gann retest"


def compare(folder):
    from upstox_dashboard import STRATEGIES
    with (folder/"sessions.csv").open(encoding="utf-8-sig") as f:
        row = next(csv.DictReader(f))
    inputs = {}
    for name, prefix in (("NIFTY", ""), ("SENSEX", "sensex_")):
        bars = [read(folder/row[prefix+k]) for k in ("spot", "ce", "pe")]
        inputs[name] = (*bars, int(row[prefix+"lot"]))
    start = datetime.fromisoformat(folder.name).replace(hour=9, minute=15, tzinfo=IST)
    spot = inputs["NIFTY"][0]
    cases = [("baseline", None, 0)]
    for minutes in (1, 5):
        events = list(confirmations(spot, start, minutes))
        for strict in (False, True):
            label = ("confirm" if strict else "add") + f"_{minutes}m"
            cases.append((label, GannResearch(spot, events, minutes, strict), len(events)))
    for label, research, count in cases:
        sessions = simulate_indices(inputs, float(row["fees"]), float(row["slip"]),
                                    rolling=True, paced=True, strategies=STRATEGIES,
                                    research=research)
        trades = [t for day in sessions.values() for t in day.trades]
        yield dict(day=folder.name, mode=label, raw_retests=count,
                   nifty=len(sessions["NIFTY"].trades), sensex=len(sessions["SENSEX"].trades),
                   entries=len(trades), target=MAX_SETUPS, shortfall=max(0, MAX_SETUPS-len(trades)),
                   gann_entries=sum(t["setup"] == "gann_retest" for t in trades),
                   net_inr=round(sum(t["net_inr"] for t in trades), 2))


if __name__ == "__main__":
    import sys
    root = Path(__file__).resolve().parent / "paper_history"
    writer = None
    for manifest in sorted(root.glob("*/sessions.csv")):
        for result in compare(manifest.parent):
            if writer is None:
                writer = csv.DictWriter(sys.stdout, fieldnames=result.keys(), lineterminator="\n")
                writer.writeheader()
            writer.writerow(result)
    if writer is None:
        raise SystemExit("No archived sessions found")
