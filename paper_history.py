"""Local paper replay inputs. Never substitute a later quote for a past minute."""
import json
import math
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).with_name("paper_history")


def save_json(path, data):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, allow_nan=False), encoding="utf8")
    temp.replace(path)


def capture(folder, name, expiry, strike, series, rows, observed):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}-{expiry}-{strike:g}.json"
    history = json.loads(path.read_text(encoding="utf8")) if path.exists() else {}
    minute = observed.replace(second=0, microsecond=0)
    row = next((r for r in rows if float(r["strike_price"]) == strike), {})
    quotes = []
    for key in ("call_options", "put_options"):
        data = (row.get(key) or {}).get("market_data") or {}
        bid, ask = (float(data.get(k) or 0) for k in ("bid_price", "ask_price"))
        quotes.append([bid, ask] if 0 < bid <= ask and math.isfinite(ask) else [0, 0])
    history[minute.isoformat()] = quotes
    save_json(path, history)
    for stamp, pair in history.items():
        for option, quote in zip(series[1:3], pair):
            if hasattr(option, "quotes"):
                option.quotes[datetime.fromisoformat(stamp)] = quote
    return all(q[0] for q in quotes)


def archive(folder, inputs, fees, slip):
    """One manifest per completed session, including quote and gap inputs."""
    columns, values = [], []
    for name, series in inputs.items():
        prefix = "" if name == "NIFTY" else "sensex_"
        for kind, bars in zip(("spot", "ce", "pe"), series):
            filename = prefix + kind + ".json"
            rows = [[t.isoformat(), *bars[t], bars.volume.get(t)] for t in sorted(bars)]
            save_json(folder / filename, {"data": {"candles": rows,
                      "quotes": {t.isoformat(): q for t, q in bars.quotes.items()},
                      "previous_close": getattr(bars, "previous_close", None)}})
            columns.append(prefix + kind)
            values.append(filename)
        columns.append(prefix + "lot")
        values.append(str(series[3]))
    (folder / "sessions.csv").write_text(",".join(columns + ["fees", "slip"]) + "\n" +
        ",".join(values + [str(fees), str(slip)]) + "\n", encoding="utf8")
