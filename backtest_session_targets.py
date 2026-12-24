"""Read-only comparison on saved, verified adjacent strikes with current costs and limits."""
import csv
from datetime import date
from functools import lru_cache

from nifty import read, simulate_indices
from replay_indices import ReplayFeed, ROOT
from signal_strategies import RESEARCH
from strike_scan import StrikeScan
from upstox_dashboard import STRATEGIES


class ResearchScan(StrikeScan):
    @lru_cache(maxsize=2048)
    def choices(self, name, stamp, side):
        return super().choices(name, stamp, side)

    def tick_reader(self, identity, as_of):
        # Recorded tick exits belong to the original paper position.
        return None


def load_session(folder, feed):
    day = date.fromisoformat(folder.name)
    with (folder / "sessions.csv").open(encoding="utf-8-sig") as source:
        row = next(csv.DictReader(source))
    scan = ResearchScan(folder, feed, day, require_verified=True)
    inputs = {}
    for name, prefix in (("NIFTY", ""), ("SENSEX", "sensex_")):
        bars = [read(folder / row[prefix+k]) for k in ("spot", "ce", "pe")]
        inputs[name] = (*bars, int(row[prefix+"lot"]))
        file, = folder.glob(name+"-????-??-??-*.json")
        expiry, strike = file.stem.removeprefix(name+"-").rsplit("-", 1)
        scan.sources[name] = expiry, float(strike), inputs[name]

    return inputs, scan, row


def compare(folder, feed):
    inputs, scan, row = load_session(folder, feed)
    day = scan.day
    for extra in ((), *((s,) for s in RESEARCH)):
        scan.choices.cache_clear()
        scan.decisions.clear()
        sessions = simulate_indices(inputs, float(row["fees"]), float(row["slip"]),
                                    scan=scan, dynamic_exits=True, rolling=True, paced=True,
                                    strategies=STRATEGIES+extra)
        trades = [t for s in sessions.values() for t in s.trades]
        print(day, extra[0] if extra else "baseline", "entries", len(trades),
              "additional strategy fills", sum(t["setup"] in extra for t in trades),
              "net INR", round(sum(t["net_inr"] for t in trades), 2),
              "verified contracts evaluated", len(scan.decisions), flush=True)
    scan.choices.cache_clear()


if __name__ == "__main__":
    feed = ReplayFeed()
    for path in sorted(ROOT.glob("*/sessions.csv")):
        compare(path.parent, feed)
