"""Compare daily paper selection with and without candle votes on archived opening strikes."""
import csv
from pathlib import Path
from backtest_session_targets import ROOT, STRATEGIES, load_session, simulate_indices


def compare(folder):
    inputs, _, row = load_session(folder, None)
    for mode in (None, "rank", "require"):
        sessions = simulate_indices(inputs, float(row["fees"]), float(row["slip"]),
                                    rolling=True, paced=True, strategies=STRATEGIES,
                                    pattern_entries=mode)
        trades = sorted((t["entry_bar"], name, t) for name,s in sessions.items() for t in s.trades)
        yield [folder.name, mode or "Baseline", len(trades),
               sum(t["net_inr"] > 0 for _,_,t in trades),
               round(sum(t["net_inr"] for _,_,t in trades),2),
               " | ".join(f"{stamp:%H:%M} {name} {t['side']} {t['net_inr']:.2f} " +
                          ", ".join(t.get("pattern_support", [])) for stamp,name,t in trades)]


if __name__ == "__main__":
    with Path("daily_pattern_trades.csv").open("w", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(["day","mode","trades","wins","net_inr","opening_strike_fills_ist"])
        for path in sorted(ROOT.glob("*/sessions.csv")):
            for row in compare(path.parent):
                writer.writerow(row)
                output.flush()
                print(row[:5], flush=True)
