"""Opt-in paper experiment. Run as a separate process, never as a second feed.

python gann_paper.py --replay 2026-12-28
python gann_paper.py --compare
python gann_paper.py --paper
"""
import argparse
import csv
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path

import paper_history
import signal_strategies as strategies
import upstox_dashboard as dashboard
from gann_levels import confirmations
from nifty import IST, MAX_SETUPS, MINUTE, read, simulate_indices

EXPERIMENT = "gann_retest"
INDICES = ("NIFTY", "SENSEX")
LABEL = "Gann paper test · NIFTY + SENSEX 5m levels / 1m retest"
HISTORY = Path(__file__).with_name("logs") / "gann_paper_history"


def gann_events(instruments, name, start, i):
    if name not in INDICES or i < 15:
        return []
    spot = instruments[name][0]
    return [dict(side=side, boundary=level, meta=dict(
        strategy_version="rolling-v1", setup=EXPERIMENT, lookback=1,
        breakout_level=level, entry_reason=f"{name} Gann 5m level {level:.2f}, 1m {side} retest"))
        for _, side, level in confirmations(spot, start, at_minute=i)]


class LocalOnly:
    def update(self, day, events):
        pass


@contextmanager
def paper_mode(indices=INDICES):
    """Register the extra candidate source only inside the test launcher."""
    original = strategies.events
    names, enabled = strategies.NAMES, dashboard.STRATEGIES
    root, notifier = paper_history.ROOT, dashboard.WhatsAppAlerts
    if EXPERIMENT in names or EXPERIMENT in strategies.PROFILES:
        raise RuntimeError("Gann strategy is already registered")

    def events(strategy, instruments, name, start, i, ranges, orb_done, last_fire):
        if strategy == EXPERIMENT:
            return gann_events(instruments, name, start, i) if name in indices else []
        return original(strategy, instruments, name, start, i, ranges, orb_done, last_fire)

    try:
        strategies.PROFILES[EXPERIMENT] = dict(strategies.PROFILES["rolling"], label=LABEL)
        strategies.NAMES = names + (EXPERIMENT,)
        strategies.events = events
        dashboard.STRATEGIES = enabled + (EXPERIMENT,)
        paper_history.ROOT = HISTORY
        dashboard.WhatsAppAlerts = LocalOnly
        yield
    finally:
        dashboard.WhatsAppAlerts = notifier
        paper_history.ROOT = root
        dashboard.STRATEGIES = enabled
        strategies.events = original
        strategies.NAMES = names
        strategies.PROFILES.pop(EXPERIMENT, None)


def load_day(day):
    folder = paper_history.ROOT / day.isoformat()
    with (folder/"sessions.csv").open(encoding="utf-8-sig") as f:
        row = next(csv.DictReader(f))
    instruments = {}
    for name, prefix in (("NIFTY", ""), ("SENSEX", "sensex_")):
        bars = [read(folder/row[prefix+k]) for k in ("spot", "ce", "pe")]
        instruments[name] = (*bars, int(row[prefix+"lot"]))
    start = datetime.combine(day, datetime.min.time(), IST).replace(hour=9, minute=15)
    return instruments, start, float(row["fees"]), float(row["slip"])


def compare_day(day):
    """Keep the shared portfolio intact while changing only Gann eligibility."""
    instruments, start, fees, slip = load_day(day)
    counts = {name: len(list(confirmations(series[0], start)))
              for name, series in instruments.items()}
    for mode, enabled in (("baseline", ()), ("nifty_only", ("NIFTY",)),
                          ("sensex_only", ("SENSEX",)), ("both", INDICES)):
        with paper_mode(enabled):
            algos = dashboard.STRATEGIES if enabled else dashboard.STRATEGIES[:-1]
            sessions = simulate_indices(instruments, fees, slip, rolling=True, paced=True,
                                        strategies=algos)
        total = sum(len(session.trades) for session in sessions.values())
        for name in INDICES:
            trades = sessions[name].trades
            gann = [t for t in trades if t["setup"] == EXPERIMENT]
            yield dict(day=day.isoformat(), gann_enabled=mode, index=name,
                       raw_retests=counts[name] if name in enabled else 0,
                       gann_entries=len(gann), gann_net_inr=round(sum(t["net_inr"] for t in gann), 2),
                       entries=len(trades), wins=sum(t["net_inr"] > 0 for t in trades),
                       net_inr=round(sum(t["net_inr"] for t in trades), 2),
                       combined_entries=total, daily_target=MAX_SETUPS)


def compare():
    rows = []
    for manifest in sorted(paper_history.ROOT.glob("*/sessions.csv")):
        rows.extend(compare_day(date.fromisoformat(manifest.parent.name)))
        print("Compared", manifest.parent.name, flush=True)
    if not rows:
        raise SystemExit("No archived sessions found")
    path = Path(__file__).with_name("gann_index_comparison.csv")
    with path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)
    print(path)


def replay(day):
    instruments, start, fees, slip = load_day(day)
    print(day, "IST | archived fixed strikes | paper test")
    for name in INDICES:
        for i, side, level in confirmations(instruments[name][0], start):
            print(f"{start+(i+1)*MINUTE:%H:%M} {name} {side} {level:.2f} | raw retest")
    with paper_mode():
        sessions = simulate_indices(instruments, fees, slip,
                                    rolling=True, paced=True, strategies=dashboard.STRATEGIES)
    trades = sorted(((t["entry_bar"], name, t) for name, session in sessions.items()
                     for t in session.trades), key=lambda item: item[0])
    for stamp, name, trade in trades:
        print(f"{stamp:%H:%M} {name} {trade['side']} | {trade['setup']} | "
              f"entry {trade['entry']:.2f} | net INR {trade['net_inr']:+.2f}")
    count = sum(t["setup"] == EXPERIMENT for _, _, t in trades)
    print(f"Combined entries {len(trades)}/{MAX_SETUPS} | Gann entries {count}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--replay", type=date.fromisoformat, metavar="YYYY-MM-DD")
    mode.add_argument("--compare", action="store_true", help="Compare archived fixed strikes by index")
    mode.add_argument("--paper", action="store_true", help="Run the isolated paper dashboard on port 8899")
    args = parser.parse_args()
    if args.compare:
        compare()
        return
    if args.replay:
        replay(args.replay)
        return
    args.port, args.no_browser, args.confirmed = 8899, True, False
    args.fees, args.slip = 40, .05
    with paper_mode():
        try:
            dashboard.serve(dashboard.Market(dashboard.DEFAULT_TOKEN), args, journal=None)
        except OSError as exc:
            if exc.errno in (98, 10048) or getattr(exc, "winerror", None) == 10048:
                raise SystemExit("Port 8899 is occupied. The running dashboard was left unchanged.") from None
            raise


if __name__ == "__main__":
    main()
