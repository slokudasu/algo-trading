"""Offline only. Run python smart_replay.py to compare archived sessions."""
from collections import Counter
from statistics import median
from compare_filters import Filters, ROOT, load_session, simulate_indices, STRATEGIES, MINUTE
from signal_strategies import ema_series


def regime(bars):
    """16 completed candles, including the signal minute."""
    widths = [b[1] - b[2] for b in bars]
    if max(widths[-3:]) > 3 * median(widths[:-3]):
        return "volatile"
    path = sum(abs(b[3] - a[3]) for a, b in zip(bars, bars[1:]))
    move = bars[-1][3] - bars[0][3]
    if not path or abs(move) < 0.45 * path:
        return "sideways"
    return "up" if move > 0 else "down"


def quality(spot, option, opposite, start, i, side, setup, meta):
    times = [start + k * MINUTE for k in range(i + 1)]
    recent = times[-16:]
    state = (regime([spot[t] for t in recent])
             if len(recent) == 16 and all(t in spot for t in recent) else "unknown")
    direction = 1 if side == "CE" else -1
    five = times[4::5]
    aligned = False
    if len(five) >= 21 and all(t in spot for t in times[:5*len(five)]):
        closes = [spot[t][3] for t in five]
        aligned = direction * (ema_series(closes, 9)[-1] - ema_series(closes, 21)[-1]) > 0
    last = times[-1]
    prior = times[-6:-1]
    strong = (len(prior) == 5 and last in option and all(t in option for t in prior)
              and option[last][3] > max(option[t][1] for t in prior))
    # Archived opening strike is a directional proxy, possibly a different strike.
    weak = (len(prior) == 5 and last in opposite and prior[0] in opposite
            and opposite[last][3] < opposite[prior[0]][3])
    bid, ask = meta.get("bid", 0), meta.get("ask", 0)
    points = dict(trend=20 * aligned, retest=20 * (getattr(setup, "kind", "") == "retest"),
                  premium=15 * strong, volume=15 * (meta.get("relative_volume", 0) > 1.5),
                  regime=15 * (state == ("up" if direction == 1 else "down")),
                  opposite=10 * weak, liquidity=5 * (0 < bid <= ask <= bid * 1.01))
    return state, points


class Experiment(Filters):
    def __init__(self, mode):
        super().__init__()
        self.mode = mode
        self.counts = Counter()
        self.passed = 0

    def screen(self, *args):
        state, points = quality(*args)
        score = sum(points.values())
        args[-1].update(market_regime=state, quality_score=score,
                        confirmations=",".join(k for k, v in points.items() if v))
        self.counts[state, score] += 1
        if self.mode in ("regime", "combined") and not points["regime"]:
            return "trend missing or opposed"
        if self.mode in ("premium", "combined") and not (points["premium"] and points["opposite"]):
            return "premium pair unconfirmed"
        if self.mode in ("score", "combined") and score < 80:
            return "quality below 80"
        self.passed += 1


def report():
    print("Offline opening strikes only. Uses archived quotes and session costs.")
    totals = {key: [] for key in ("baseline", "regime", "premium", "score", "combined")}
    for path in sorted(ROOT.glob("*/sessions.csv")):
        inputs, scan, row = load_session(path.parent, None)
        for mode, results in totals.items():
            trial = Experiment(mode)
            sessions = simulate_indices(inputs, float(row["fees"]), float(row["slip"]),
                rolling=True, paced=True, strategies=STRATEGIES, research=trial)
            trades = sorted((dict(t, index=name) for name, s in sessions.items() for t in s.trades),
                            key=lambda t: t["entry_bar"])
            results.extend(t["net_inr"] for t in trades)
            print(scan.day, mode, "candidates",
                  sum(trial.counts.values()), "passed", trial.passed, "entries", len(trades), flush=True)
            for t in trades:
                print(" ", t["entry_bar"], t["index"], t["side"], t["market_regime"],
                      t["quality_score"], t["confirmations"], t["net_inr"])
    print("case entries net_INR mean_INR win_pct profit_factor realized_drawdown_INR")
    for mode, values in totals.items():
        net = high = drawdown = 0
        for value in values:
            net += value
            high = max(high, net)
            drawdown = max(drawdown, high - net)
        losses = -sum(min(v, 0) for v in values)
        n = len(values)
        print(mode, n, round(net, 2), round(net/n, 2) if n else "-",
              round(100*sum(v > 0 for v in values)/n, 1) if n else "-",
              round(1+net/losses, 2) if losses else "-", round(drawdown, 2))


if __name__ == "__main__":
    report()
