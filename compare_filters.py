"""Compare archived paper entries. No journal, order or alert writes."""
import csv
from dataclasses import dataclass
from backtest_session_targets import load_session, ReplayFeed, ROOT, STRATEGIES
from nifty import MINUTE, simulate_indices, PACED_MAX_ATR
from rolling import Setup


@dataclass(frozen=True)
class Filters:
    sensex_atr: float = PACED_MAX_ATR
    adaptive: bool = False
    weighted: bool = False
    range_fade: bool = False

    @staticmethod
    def fade(spot, start, i):
        """Require a failed 15-minute range break and a close back inside."""
        if i < 15:
            return []
        bars = [spot.get(start+k*MINUTE) for k in range(i-15, i+1)]
        if not all(bars):
            return []
        high = max(b[1] for b in bars[:-1])
        low = min(b[2] for b in bars[:-1])
        o, h, l, c = bars[-1]
        if not low < c < high or abs(bars[-2][3]-bars[0][0]) > .4*(high-low):
            return []
        if l < low and c > o and h <= high:
            side, level = "CE", low
        elif h > high and c < o and l >= low:
            side, level = "PE", high
        else:
            return []
        setup = Setup(side, level, 15, "reversal", i)
        return [(side, level, setup, None, dict(strategy_version="rolling-v1",
                setup="range_fade", lookback=15, entry_reason="15m failed range break"))]


CASES = dict(current=None, adaptive=Filters(adaptive=True), weighted=Filters(weighted=True),
             sensex10=Filters(10), sensex15=Filters(15), fade=Filters(range_fade=True),
             combined=Filters(10, True, True, True))


def coverage(contracts, entries):
    if not contracts:
        return "No verified contracts evaluated"
    return "Trades simulated" if entries else "No qualifying entries"


def compare(folder, feed):
    inputs, scan, row = load_session(folder, feed)
    for label, filters in CASES.items():
        sessions = simulate_indices(inputs, float(row["fees"]), float(row["slip"]),
            scan=scan, rolling=True, paced=True, strategies=STRATEGIES, research=filters)
        trades = sorted((t["entry_bar"], name, t) for name, s in sessions.items() for t in s.trades)
        yield [scan.day, label, len(scan.decisions), len(trades),
               round(sum(t["net_inr"] for _, _, t in trades), 2),
               round(sum(min(0, t["net_inr"]) for _, _, t in trades), 2),
               " | ".join(f"{stamp:%H:%M} {name} {t['strike']:g} {t['side']} {t['setup']} {t['net_inr']:.2f}"
                          for stamp, name, t in trades), coverage(len(scan.decisions), len(trades))]
    scan.choices.cache_clear()


if __name__ == "__main__":
    feed = ReplayFeed()
    with open("filter_comparison.csv", "w", newline="") as out:
        writer = csv.writer(out)
        writer.writerow(["day", "case", "contracts_seen_cumulative", "entries", "net_inr", "losses_inr", "fills", "coverage"])
        for path in sorted(ROOT.glob("*/sessions.csv"), reverse=True):
            for result in compare(path.parent, feed):
                writer.writerow(result)
                out.flush()
                print(*result[:6], flush=True)
