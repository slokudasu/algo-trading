"""Single-instrument, long-only historical simulation. No broker connection."""
import argparse
import csv
import math
from datetime import date, timedelta
from statistics import fmean


def sample():
    for i in range(120):
        price = 100 + 8 * math.sin(i / 7) + 3 * math.sin(i / 2)
        yield date(2025, 1, 1) + timedelta(days=i), round(price, 2), round(price + math.cos(i), 2)


def load(path):
    with open(path, newline="", encoding="utf-8-sig") as source:
        reader = csv.DictReader(source)
        if not {"Date", "Open", "Close"}.issubset(reader.fieldnames or []):
            raise ValueError("Expected CSV columns Date,Open,Close")
        for row in reader:
            yield date.fromisoformat(row["Date"]), float(row["Open"]), float(row["Close"])


def simulate(bars, fast=5, slow=20, cash=10000, fee_bps=10, allocation=0.25):
    if not 0 < fast < slow:
        raise ValueError("Require 0 < fast < slow")
    if not (math.isfinite(cash) and cash > 0 and 0 <= fee_bps < 10000 and 0 < allocation <= 1):
        raise ValueError("Check cash, fees and allocation")
    fee = fee_bps / 10000
    closes = []
    trades = []
    previous = None
    target_long = False
    shares = 0
    peak = initial = cash
    drawdown = 0
    for day, opening, close in bars:
        if previous is not None and day <= previous:
            raise ValueError("Dates must be unique and increasing")
        previous = day
        if not all(math.isfinite(p) and p > 0 for p in (opening, close)):
            raise ValueError(f"Invalid price on {day}")

        # Only yesterday's completed signal is available at this open.
        quantity = 0
        if target_long and not shares:
            quantity = math.floor(cash * allocation / (opening * (1 + fee)))
        elif not target_long and shares:
            quantity = -shares
        if quantity:
            cost = abs(quantity) * opening * fee
            cash -= quantity * opening + cost
            shares += quantity
            trades.append((day, "BUY" if quantity > 0 else "SELL", abs(quantity), opening, cost))

        equity = cash + shares * close
        peak = max(peak, equity)
        drawdown = max(drawdown, 1 - equity / peak)
        closes.append(close)
        if len(closes) >= slow:
            target_long = fmean(closes[-fast:]) > fmean(closes[-slow:])

    if len(closes) <= slow:
        raise ValueError(f"Need at least {slow + 1} bars")
    return dict(equity=equity, change=equity / initial - 1, drawdown=drawdown,
                shares=shares, trades=trades)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv", nargs="?", help="Daily Date,Open,Close CSV (default synthetic demo)")
    parser.add_argument("--fast", type=int, default=5)
    parser.add_argument("--slow", type=int, default=20)
    parser.add_argument("--cash", type=float, default=10000)
    parser.add_argument("--fee-bps", type=float, default=10)
    parser.add_argument("--allocation", type=float, default=0.25)
    args = parser.parse_args()
    path = vars(args).pop("csv")
    try:
        result = simulate(load(path) if path else sample(), **vars(args))
    except (OSError, ValueError, TypeError, csv.Error) as error:
        parser.error(str(error))
    print("Backtest |", path or "Synthetic demo")
    for day, side, count, price, fee in result["trades"]:
        print(f"{day} {side:4} {count} @ {price:.4f}  fee {fee:.2f}")
    print(f"Ending equity {result['equity']:,.2f} | Open shares {result['shares']}")
    print(f"Total return {result['change']:.2%} | Max close-to-close drawdown {result['drawdown']:.2%}")


if __name__ == "__main__":
    main()
