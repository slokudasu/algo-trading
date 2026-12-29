"""Compare closed-bar selection on paired opening strikes with archived costs."""
import csv
import json
from pathlib import Path
from backtest_session_targets import ROOT, STRATEGIES, load_session, simulate_indices


def compare(folder, modes):
    inputs, _, row = load_session(folder, None)
    for mode in modes:
        sessions = simulate_indices(inputs, float(row["fees"]), float(row["slip"]),
            rolling=True, paced=True, strategies=STRATEGIES, pattern_entries="rank",
            new_schedule=mode in ("schedule","both","confirmed"), recheck_breakouts=mode in ("recheck","both","confirmed"),
            confirm_rechecks=mode=="confirmed")
        trades = sorted((t["entry_bar"], n, t) for n,s in sessions.items() for t in s.trades)
        pnl = [t["net_inr"] for _,_,t in trades]
        net = peak = drawdown = 0
        for amount in pnl:
            net += amount
            peak = max(net, peak)
            drawdown = max(drawdown, peak-net)
        yield [folder.name,mode,len(pnl),sum(v>0 for v in pnl),round(net,2),round(drawdown,2),
               " | ".join(f"{stamp:%H:%M} {n} {t['side']} {t['setup']} {t['net_inr']:.2f}"
                          for stamp,n,t in trades)]


def coverage(folder, name):
    """Count recorded quote availability only. Missing bid/ask cannot establish a fill."""
    checked = original = expanded = 0
    for path in (folder / "chain").glob(name + "-????-??-??-????.json"):
        if not "0930" <= path.stem[-4:] < "1519":
            continue
        snapshot = json.loads(path.read_text(encoding="utf8"))
        near = snapshot.get("adjacent_strikes", {})
        if len(near) != 2:
            continue
        strikes = sorted({float(k.split("-")[0]) for k in snapshot["flow"]})
        ladder = [k for k in strikes if near["CE"] <= k <= near["PE"]]
        if len(ladder) != 3:
            continue
        for side in ("CE", "PE"):
            checked += 1
            verified = [k for k in ladder if snapshot["flow"].get(f"{k:g}-{side}", {}).get("source")
                        in ("Upstox WS", "Kite WS", "Upstox REST")]
            original += near[side] in verified
            expanded += bool(verified)
    return [folder.name, name, checked, original, expanded]


def quote_report():
    with Path("selection_coverage.csv").open("w", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(["day","index","side_minutes_with_ladder","one_strike_verified","three_strikes_any_verified"])
        for path in sorted(ROOT.glob("*/sessions.csv"), reverse=True):
            for name in ("NIFTY","SENSEX"):
                writer.writerow(coverage(path.parent, name))


if __name__ == "__main__":
    modes = ("baseline", "schedule", "recheck", "both", "confirmed")
    with Path("selection_replay.csv").open("w", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(["day","mode","entries","wins","net_inr","max_intraday_drawdown_inr","opening_strike_fills"])
        for path in sorted(ROOT.glob("*/sessions.csv"), reverse=True):
            for record in compare(path.parent, modes):
                writer.writerow(record)
                file.flush()
                print(record[:6], flush=True)
    quote_report()
