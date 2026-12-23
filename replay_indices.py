"""Compare saved index signals with overlapping alternatives. Read-only broker data."""
import csv
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path

from nifty import IST, read, simulate_indices
from paper_history import ROOT
from strike_scan import StrikeScan
from upstox_dashboard import Market, DEFAULT_TOKEN


class ReplayFeed:
    def __init__(self):
        self.market = Market(DEFAULT_TOKEN)
        self.market.reload_credentials()
        self.scan_history = {}

    @lru_cache(maxsize=512)
    def candles(self, key, day):
        return self.market.candles(key, day, historical=day < datetime.now(IST).date())


def replay(folder, feed, *, dynamic_exits=False):
    day = date.fromisoformat(folder.name)
    with (folder / "sessions.csv").open(encoding="utf-8-sig") as source:
        row = next(csv.DictReader(source))
    scan = StrikeScan(folder, feed, day)
    inputs = {}
    for name, prefix in (("NIFTY", ""), ("SENSEX", "sensex_")):
        bars = [read(folder / row[prefix+k]) for k in ("spot", "ce", "pe")]
        inputs[name] = (*bars, int(row[prefix+"lot"]))
        file, = folder.glob(name+"-????-??-??-*.json")
        expiry, strike = file.stem.removeprefix(name+"-").rsplit("-", 1)
        scan.sources[name] = expiry, float(strike), inputs[name]

    def run(**settings):
        sessions = simulate_indices(inputs, float(row["fees"]), float(row["slip"]),
                                    scan=scan, dynamic_exits=dynamic_exits, **settings)
        return {(name, t["entry_bar"], t["side"], t["strike"]): t
                for name, session in sessions.items() for t in session.trades}

    selected = run(rolling=True)
    alternatives = run(rolling=True, independent_replay=True)
    for key, trade in sorted(alternatives.items(), key=lambda item: item[0][1]):
        name, stamp, side, strike = key
        yield dict(index=name, entry_ist=stamp.strftime("%Y-%m-%d %H:%M"),
                   selected=key in selected, strike=strike, side=side, setup=trade["setup"],
                   lookback=trade["lookback"], score=trade["score"], entry=round(trade["entry"], 2),
                   stop=trade["stop"], target=trade["target"], exit=round(trade["exit"], 2),
                   exit_ist=trade["exit_bar"].strftime("%H:%M"), outcome=trade["reason"],
                   net_inr=round(trade["net_inr"], 2))


if __name__ == "__main__":
    feed = ReplayFeed()
    rows = [r for path in sorted(ROOT.glob("*/sessions.csv")) for r in replay(path.parent, feed)]
    if not rows:
        raise SystemExit("No qualifying signals")
    with Path("index_replay.csv").open("w", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)
    for name in ("NIFTY", "SENSEX"):
        for selected in (True, False):
            group = [r for r in rows if r["index"] == name and (r["selected"] or not selected)]
            if group:
                print(name, "portfolio" if selected else "all alternatives", len(group),
                      "targets", sum(r["outcome"] == "target" for r in group),
                      "best", max(group, key=lambda r: r["net_inr"]))
