"""Compare fixed and adaptive paper exits on independent saved sessions."""
import argparse
import csv
import math
from pathlib import Path

from nifty import MAX_SETUPS, Session, read, simulate_indices


def compare(manifest, *, daily=False, scalps=False):
    modes = {"Fixed 10/12": {"fixed": True}, "Previous adaptive": {"guarded": False},
             "Risk controls only": {"momentum": False}, "Morning only": {"morning_only": True}, "Adaptive": {}}
    if daily:
        modes["Trend, volume and momentum"] = {"filtered": True}
        modes["Rolling 5/10/15m"] = {"rolling": True}
        modes["Retest v2"] = {"enhanced": True}
        modes["Retest INR 500 SL / 700-1000 TR"] = {"enhanced": True, "rupee_exits": True}
        modes["Confirmed option breakout"] = {"confirmed": True}
    if scalps:
        from scalping import SETUPS
        modes = {"Retest baseline": dict(enhanced=True, rupee_exits=True)}
        for setup in (*SETUPS, "all"):
            for minutes in (1, 2, 3):
                modes[f"{setup} {minutes}m"] = dict(scalp=setup, hold_minutes=minutes)
    results = {name: [] for name in modes}
    days = set()
    files = sorted(manifest.glob("*/sessions.csv")) if manifest.is_dir() else [manifest]
    for path in files:
        folder = path.parent
        with path.open(encoding="utf-8-sig", newline="") as source:
            rows = list(csv.DictReader(source))
        for row in rows:
            def load_index(prefix):
                bars = [read(folder / row[prefix+k]) for k in ("spot", "ce", "pe")]
                return (*bars, int(row[prefix+"lot"]))

            instruments = {"NIFTY": load_index("")}
            if any(k.startswith("sensex_") for k in row if k):
                instruments["SENSEX"] = load_index("sensex_")
            if any(not bars for inputs in instruments.values() for bars in inputs[:3]):
                raise ValueError("Each session needs spot, CE and PE candles")
            day = min(instruments["NIFTY"][0]).date()
            if day in days:
                raise ValueError(f"Duplicate session {day}")
            if days and day < max(days):
                raise ValueError("Use chronological session order for drawdown")
            days.add(day)
            if (scalps or "Retest v2" in modes) and (len(instruments) != 2 or any(
                    not getattr(spot, "previous_close", None) or not all(any(0 < bid <= ask for bid, ask in series.quotes.values())
                            for series in (ce, pe))
                    for spot, ce, pe, _ in instruments.values())):
                if scalps:
                    raise ValueError(f"{day}: scalp replay requires paired quotes and prior closes")
                print(f"{day}: incomplete paired quote or prior close data; Retest v2 unavailable")
                modes.pop("Rolling 5/10/15m", None)
                results.pop("Rolling 5/10/15m", None)
                modes.pop("Retest v2", None)
                results.pop("Retest v2", None)
                modes.pop("Retest INR 500 SL / 700-1000 TR", None)
                results.pop("Retest INR 500 SL / 700-1000 TR", None)
            for name, settings in modes.items():
                indices = simulate_indices(instruments, float(row["fees"]), float(row["slip"]), **settings)
                trades = [trade for index in indices.values() for trade in index.trades]
                session = Session(trades=sorted(trades, key=lambda t: t["entry_bar"]))
                if daily:
                    results[name].append(session)
                else:
                    results[name].extend(t["net_inr"] for t in session.trades)
    if not days:
        raise ValueError("No sessions supplied")
    return len(days), results


def report(count, results):
    print(f"{count} sessions | Paper results after modeled costs | Independent daily budgets")
    for name, sessions in results.items():
        trades = [t for day in sessions for t in day.trades]
        pnl = [t["net_inr"] for t in trades]
        daily = [day.net for day in sessions]
        total = math.fsum(daily)
        equity = peak = drawdown = 0
        for amount in pnl:
            equity += amount
            peak = max(peak, equity)
            drawdown = max(drawdown, peak-equity)
        n = len(pnl)
        wins = sum(p > 0 for p in pnl)
        losses = sum(p < 0 for p in pnl)
        rate = f"{wins/n:.1%}" if n else "unknown"
        average = f"{total/n:,.2f}" if n else "unknown"
        stops = sum(t["reason"] == "stop" for t in trades)
        trails = sum(t["reason"] == "trailing" for t in trades)
        stop_rate = f"{(stops+trails)/n:.1%}" if n else "unknown"
        losing_stops = sum(t["reason"] in ("stop", "trailing") and t["net_inr"] < 0 for t in trades)
        losing_stop_rate = f"{losing_stops/n:.1%}" if n else "unknown"
        targets = sum(t["reason"] == "target" for t in trades)
        target_rate = f"{targets/n:.1%}" if n else "unknown"
        perfect = sum(len(day.trades) == MAX_SETUPS and
                      all(t["reason"] == "target" for t in day.trades) for day in sessions)
        full_days = sum(len(day.trades) == MAX_SETUPS for day in sessions)
        print(f"{name} | {n} trades | {wins} wins | {losses} losses | "
              f"{n-wins-losses} flat | observed win rate {rate} | net INR {total:,.2f}")
        print(f"  Max closed-trade drawdown INR {drawdown:,.2f}")
        print(f"  Target first {targets}/{n} ({target_rate}) | All {MAX_SETUPS} targets on {perfect}/{count} days")
        print(f"  Mean per trade INR {average} | Initial stops {stops} | Raised stops {trails} | "
              f"Any stop hit {stop_rate}")
        print(f"  Losing stop exits {losing_stops} ({losing_stop_rate} of trades) | "
              f"Days with {MAX_SETUPS} trades {full_days}/{count} | Mean trades per day {n/count:.2f}")
        print(f"  Mean per day INR {total/count:,.2f} | Worst day INR {min(daily):,.2f} | "
              f"Losing days {sum(x < 0 for x in daily)} | No-trade days {sum(not day.trades for day in sessions)}")
    print("Past outcomes do not establish a future win probability.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--holdout", type=int, default=0, help="Reserve the last N sessions for a separate report")
    parser.add_argument("--scalps", action="store_true", help="Compare four scalp setups and combined signals over 1-3 minutes")
    args = parser.parse_args()
    try:
        count, results = compare(args.manifest, daily=True, scalps=args.scalps)
        if not 0 <= args.holdout < count:
            parser.error("Holdout must leave at least one earlier session")
        split = count - args.holdout
        report(split, {name: sessions[:split] for name, sessions in results.items()})
        if args.holdout:
            print("Reserved later sessions")
            report(args.holdout, {name: sessions[split:] for name, sessions in results.items()})
    except (ValueError, TypeError, KeyError, OSError, csv.Error) as exc:
        parser.error(str(exc))
