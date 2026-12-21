"""Validate a separate Upstox quote credential before replacing the local file."""
from getpass import getpass
from http.client import HTTPException
from pathlib import Path
import os
import sys
import tempfile
from urllib.parse import urlencode

from upstox_dashboard import (DEFAULT_TOKEN, QUOTE_TOKEN_FILE, DataError,
                              INDICES, IST, Market, datetime)


def verify_and_save(token, destination):
    if os.getenv("UPSTOX_QUOTE_TOKEN"):
        raise DataError("UPSTOX_QUOTE_TOKEN overrides the local file. Update that setting instead.")
    token = token.strip().removeprefix("Bearer ").strip()
    if token == DEFAULT_TOKEN:
        raise DataError("This is the candle token. Use a separate access token from your Upstox app.")
    quotes = Market(token)
    candles = Market(DEFAULT_TOKEN)
    day = datetime.now(IST).date()
    for name, index in INDICES.items():
        expiry, contracts = candles.contracts(day, index)
        rows = quotes._get("/v2/option/chain?" + urlencode(
            dict(instrument_key=index, expiry_date=expiry.isoformat())))
        if not rows:
            raise DataError(f"No {name} chain available for validation.")
        spot = float(rows[0]["underlying_spot_price"])
        strike = min((r["strike_price"] for r in contracts), key=lambda x: abs(x-spot))
        keys = {r["instrument_key"] for r in contracts if r["strike_price"] == strike}
        depth = quotes._get("/v2/market-quote/quotes?" + urlencode(dict(instrument_key=",".join(sorted(keys)))))
        if len(keys) != 2 or not keys.issubset({v.get("instrument_token") for v in depth.values()}):
            raise DataError(f"Incomplete {name} call and put quote response.")
    with tempfile.TemporaryDirectory(dir=destination.parent) as folder:
        temporary = Path(folder) / "upstox.quotes.token.local"
        temporary.write_text(token, encoding="utf8")
        temporary.replace(destination)


if __name__ == "__main__":
    if not sys.stdin.isatty():
        sys.exit("Run this command in a private interactive terminal.")
    try:
        verify_and_save(getpass("Upstox app access token (hidden): "), QUOTE_TOKEN_FILE)
        print("Both indices passed chain and quote checks. Token saved for automatic reload.")
    except DataError as exc:
        sys.exit(f"Token not saved. {exc}")
    except (OSError, HTTPException, ValueError, KeyError, TypeError, IndexError):
        sys.exit("Token not saved. Could not validate the response or write the file.")
