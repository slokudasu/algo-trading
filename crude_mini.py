"""MCX mini crude futures and options. Independent of the index signal ledger."""
from datetime import datetime, timezone
from functools import lru_cache
import gzip
import json
import math
from urllib.parse import urlencode
from urllib.request import urlopen

SYMBOL = "CRUDEOILM"
MASTER = "https://assets.upstox.com/market-quote/instruments/exchange/MCX.json.gz"


def select_contracts(rows, day):
    options = []
    for row in rows:
        if (row.get("segment") != "MCX_FO" or row.get("underlying_symbol") != SYMBOL
                or row.get("instrument_type") not in ("CE", "PE")):
            continue
        expiry = datetime.fromtimestamp(row["expiry"]/1000, timezone.utc).date()
        if expiry >= day:
            options.append((expiry, row))
    if not options:
        raise ValueError("No active MCX mini option expiry")
    expiry = min(date for date, _ in options)
    contracts = [row for date, row in options if date == expiry]
    future, = {row["underlying_key"] for row in contracts}
    return expiry, future, contracts


@lru_cache(maxsize=1)
def contracts_for(day):
    with urlopen(MASTER, timeout=12) as response:
        return select_contracts(json.loads(gzip.decompress(response.read())), day)


def quotes(market, keys):
    result = {}
    for start in range(0, len(keys), 100):
        query = urlencode({"instrument_key": ",".join(keys[start:start+100])})
        batch = market._get("/v2/market-quote/quotes?" + query)
        result.update((q["instrument_token"], q) for q in batch.values())
    return result


def reference(quote):
    price, move = quote.get("last_price"), quote.get("net_change")
    if all(isinstance(n, (float, int)) and math.isfinite(n) for n in (price, move)):
        return price - move


def option_rows(contracts, values):
    strikes = {}
    for contract in contracts:
        strike = float(contract["strike_price"])
        row = strikes.setdefault(strike, dict(strike_price=strike))
        quote = values.get(contract["instrument_key"], {})
        field = "call_options" if contract["instrument_type"] == "CE" else "put_options"
        row[field] = dict(market_data=dict(ltp=quote.get("last_price"),
                                           close_price=reference(quote), oi=quote.get("oi")))
    return list(strikes.values())
