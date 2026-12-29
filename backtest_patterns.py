"""Replay locally archived opening strikes and pattern filters without modifying dashboard signals, alerts, or journals."""
import csv
from pathlib import Path

from candle_patterns import PATTERNS, analyze, evidence
from compare_filters import Filters, ROOT, STRATEGIES, load_session, simulate_indices


class Confirmation(Filters):
    def __init__(self, case, frames):
        super().__init__()
        self.case = case
        self.frames = frames
        self.seen = set()

    def screen(self, spot, option, opposite, start, i, side, setup, metadata):
        end = start.hour*60 + start.minute + i + 1
        _, patterns, confirmed = evidence(self.frames[id(spot)], end)
        if self.case == "Probe":
            if confirmed == side:
                self.seen.add("All aligned")
                self.seen.update(name for name, sign in patterns if sign == (1 if side == "CE" else -1))
            return "Probe"
        if self.case == "Doji":
            return "Doji veto" if ("Doji", 0) in patterns else None
        if confirmed == side and (self.case == "All aligned" or
                                  any(name == self.case and sign == (1 if side == "CE" else -1)
                                      for name, sign in patterns)):
            return None
        return "No aligned pattern"


def compare(folder):
    inputs, scan, row = load_session(folder, None)
    frames = {id(spot): analyze([(t.strftime("%H:%M"), *spot[t]) for t in sorted(spot)])
              for spot, *_ in inputs.values()}
    # With every entry vetoed the simulator encounters every possible first fill.
    # A filter that never passes here cannot open its first position.
    probe = Confirmation("Probe", frames)
    simulate_indices(inputs, float(row["fees"]), float(row["slip"]),
                     rolling=True, paced=True, strategies=STRATEGIES, research=probe)
    for case in ("Baseline", "All aligned", *PATTERNS):
        if case not in {"Baseline", "Doji"} and case not in probe.seen:
            yield [scan.day, case, 0, 0, 0, -baseline]
            continue
        screen = Confirmation(case, frames) if case != "Baseline" else None
        sessions = simulate_indices(inputs, float(row["fees"]), float(row["slip"]),
            rolling=True, paced=True, strategies=STRATEGIES, research=screen)
        trades = [t for session in sessions.values() for t in session.trades]
        net = round(sum(t["net_inr"] for t in trades), 2)
        if not screen:
            baseline = net
        yield [scan.day, case, len(trades), sum(t["net_inr"] > 0 for t in trades),
               net, round(net-baseline, 2)]



if __name__ == "__main__":
    results = []
    for path in sorted(ROOT.glob("*/sessions.csv")):
        results.extend(compare(path.parent))
        print(path.parent.name, results[-17:-15], flush=True)
    with Path("pattern_comparison.csv").open("w", newline="") as out:
        writer = csv.writer(out)
        writer.writerow(["session", "filter", "trades", "wins", "net_inr", "delta_vs_baseline_inr"])
        writer.writerows(results)
        for case in ("Baseline", "All aligned", *PATTERNS):
            values = [r[2:] for r in results if r[1] == case]
            writer.writerow(["Total", case, *(round(sum(col), 2) for col in zip(*values))])
