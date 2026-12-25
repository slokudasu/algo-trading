"""Compare exit policies on locally saved opening strikes, without broker requests."""
from backtest_session_targets import ROOT, STRATEGIES, load_session
from nifty import simulate_indices


def metrics(rows):
    cash = high = drawdown = 0
    for net, _ in rows:
        cash += net
        high = max(high, cash)
        drawdown = max(drawdown, high-cash)
    peak = sum(p for _, p in rows)
    retained = sum(max(0, n) for n, _ in rows)
    return dict(trades=len(rows), net=round(cash, 2), closed_drawdown=round(drawdown, 2),
                win_pct=round(100*sum(n > 0 for n, _ in rows)/len(rows), 2) if rows else None,
                retained_pct=round(100*retained/peak, 2) if peak else None)


def compare():
    results = {"baseline": [], "adaptive": []}
    for path in sorted(ROOT.glob("*/sessions.csv")):
        inputs, _, row = load_session(path.parent, None)
        fees, slip = float(row["fees"]), float(row["slip"])
        for label, rows in results.items():
            days = simulate_indices(inputs, fees, slip, rolling=True, paced=True,
                                    dynamic_exits=True, strategies=STRATEGIES,
                                    baseline_exits=label == "baseline")
            trades = sorted((t["signal_no"], name, t) for name, day in days.items()
                            for t in day.trades)
            daily = []
            for _, name, t in trades:
                peak = t["max_unrealized_profit_inr"] - fees - slip*inputs[name][3]
                daily.append((t["net_inr"], max(0, peak, t["net_inr"])))
            print(path.parent.name, label, metrics(daily), flush=True)
            rows.extend(daily)
    for label, rows in results.items():
        print(label, metrics(rows))


if __name__ == "__main__":
    compare()
