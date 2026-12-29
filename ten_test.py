"""After-close research only. No live orders, alerts or production ledger writes."""
import csv
import json
from datetime import datetime, time, date
from candle_patterns import analyze, pattern_priority
from nifty import IST, MINUTE, read, rupee_levels, DAILY_SESSIONS
from rolling import classify

RULE = "ten-test-v1"
FIELDS = "slot index strike side setup patterns entry_time entry sl target exit_time exit result net_inr both_hit".split()


def outcome(option, stamp, lot, fees, slip):
    entry = round(option[stamp][0] + slip, 4)
    stop, target = rupee_levels(entry, lot, fees, slip)
    if stop <= 0:
        return None
    both = False
    for offset in range(10):
        at = stamp + offset * MINUTE
        if at not in option:
            return {"result": "UNKNOWN"}
        o, high, low, close = option[at]
        if o >= target:
            price, result = target, "TARGET"
        elif low <= stop:
            both = o > stop and high >= target
            price, result = min(o, stop), "SL"
        elif high >= target:
            price, result = target, "TARGET"
        else:
            continue
        break
    else:
        price, result = close, "TIME"
    fill = round(max(0, price - slip), 4)
    return dict(entry=entry, sl=stop, target=target, exit_time=at.strftime("%H:%M"),
                exit=fill, result=result, net_inr=round((fill-entry)*lot-fees, 2), both_hit=both)


def replay(folder):
    start = datetime.combine(date.fromisoformat(folder.name), time(9,15), IST)
    with (folder/"sessions.csv").open(encoding="utf-8-sig") as src:
        row = next(csv.DictReader(src))
    data = {}
    for name, prefix in (("NIFTY",""), ("SENSEX","sensex_")):
        spot, ce, pe = [read(folder/row[prefix+k]) for k in ("spot","ce","pe")]
        contract, = folder.glob(name+"-????-??-??-*.json")
        frames = analyze([(t.strftime("%H:%M"), *spot[t]) for t in sorted(spot)])
        data[name] = spot, {"CE":ce,"PE":pe}, int(row[prefix+"lot"]), contract.stem.split("-")[-1], frames
    trades = []
    slot = 0
    for left, right, count in DAILY_SESSIONS:
        left = max(left, 16)
        for part in range(count):
            slot += 1
            first = left + (right-left)*part//count
            last = left + (right-left)*(part+1)//count - 10
            for i in range(first, last+1):
                stamp = start + i*MINUTE
                choices = []
                for name, (spot, options, lot, strike, frames) in data.items():
                    bars = [spot.get(stamp-k*MINUTE) for k in range(16,0,-1)]
                    if None in bars:
                        continue
                    raw, _, _ = classify(bars[:-1], bars[-1], i-1)
                    if not raw and i < last-2:
                        continue
                    move = bars[-1][3]-bars[-6][3]
                    if not raw and not move:
                        continue
                    side = raw.side if raw else ("CE" if move > 0 else "PE")
                    option = options[side]
                    if stamp not in option or option.volume.get(stamp-MINUTE) == 0:
                        continue
                    score, labels, _ = pattern_priority(frames, side, 555+i)
                    rank = (bool(raw), score, raw.period if raw else 0, abs(move)/bars[-6][3])
                    choices.append((rank, name, side, strike, labels, option, lot))
                for rank, name, side, strike, labels, option, lot in sorted(choices, reverse=True):
                    result = outcome(option, stamp, lot, float(row["fees"]), float(row["slip"]))
                    if result is None:
                        continue
                    trades.append(dict(slot=slot,index=name,strike=strike,side=side,
                        setup=f"{rank[2]}m breakout" if rank[0] else "5m momentum",
                        patterns=" | ".join(labels), entry_time=stamp.strftime("%H:%M"), **result))
                    break
                else:
                    continue
                break
    return trades


def report(folder, journal=None):
    trades = replay(folder)
    with (folder/"ten_test.csv").open("w", newline="", encoding="utf8") as out:
        writer = csv.DictWriter(out, FIELDS)
        writer.writeheader()
        writer.writerows(trades)
    if journal:
        def save(cur):
            cur.execute("""CREATE TABLE IF NOT EXISTS paper_test_trades (
                trade_date DATE NOT NULL, ruleset VARCHAR(40) NOT NULL, slot INT NOT NULL,
                result VARCHAR(10) NOT NULL, net_inr DECIMAL(12,2), details JSON NOT NULL,
                PRIMARY KEY(trade_date,ruleset,slot)) ENGINE=InnoDB""")
            cur.execute("DELETE FROM paper_test_trades WHERE trade_date=%s AND ruleset=%s",
                        (folder.name, RULE))
            for t in trades:
                cur.execute("INSERT INTO paper_test_trades VALUES (%s,%s,%s,%s,%s,%s)",
                    (folder.name,RULE,t["slot"],t["result"],t.get("net_inr"),json.dumps(t)))
        journal._run(save)
    return trades
