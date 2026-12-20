"""Check a NIFTY quote and diagnose access denials with a read-only profile check."""
import json
import math
import sys
import warnings
from getpass import GetPassWarning, getpass
from http.client import HTTPSConnection, HTTPException

QUOTE = "/v1/live-data/quote?exchange=NSE&segment=CASH&trading_symbol=NIFTY"
PROFILE = "/v1/user/detail"


class GrowwError(Exception):
    def __init__(self, status, data):
        self.status = status
        error = data.get("error") if isinstance(data, dict) else None
        code = error.get("code") if isinstance(error, dict) else None
        # Only display known codes. Free-form messages can include private data.
        self.code = code if code in ("GA000", "GA001", "GA003", "GA004", "GA005", "GA006", "GA007") else None
        super().__init__(f"HTTP {status}" + (f" ({self.code})" if self.code else ""))


def _request(token, path):
    if not token or not token.isascii() or not token.isprintable() or " " in token:
        raise ValueError("Invalid token format")
    conn = HTTPSConnection("api.groww.in", timeout=12)
    try:
        conn.request("GET", path, headers={"Accept": "application/json", "X-API-VERSION": "1.0",
                                           "Authorization": "Bearer " + token})
        response = conn.getresponse()
        try:
            data = json.load(response)
        except ValueError:
            raise GrowwError(response.status, None) from None
        if response.status != 200 or not isinstance(data, dict) or data.get("status") != "SUCCESS":
            raise GrowwError(response.status, data)
        if not isinstance(data.get("payload"), dict) or not data["payload"]:
            raise ValueError("Missing payload")
        return data["payload"]
    finally:
        conn.close()


def nifty_quote(token):
    price = _request(token, QUOTE)["last_price"]
    if type(price) not in (float, int) or not math.isfinite(price) or price <= 0:
        raise ValueError("Invalid quote")
    return price


def check_access(token):
    try:
        return nifty_quote(token)
    except GrowwError as quote:
        print(f"NIFTY quote failed: {quote}", flush=True)
        if quote.status == 401:
            raise SystemExit("Check that you entered a current Access Token without the Bearer prefix.") from None
        if quote.status != 403 and quote.code != "GA005":
            raise SystemExit("Quote unavailable. Check Groww API status and retry later.") from None
    try:
        _request(token, PROFILE)
    except GrowwError as profile:
        raise SystemExit(
            f"Profile check failed: {profile}. Authentication unconfirmed. "
            "Check Access Token type, expiry and Trading API activation before changing plans."
        ) from None
    raise SystemExit(
        "Profile OK. Groww accepted the token for your profile. "
        "Check Live Data access in your plan. The free trial excludes quotes. "
        "If already enabled, contact Groww support with the quote error code."
    )


def main():
    if not sys.stdin.isatty():
        raise SystemExit("Run in an interactive terminal with hidden input.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            token = getpass("Groww access token (hidden): ").strip()
        price = check_access(token)
    except (EOFError, GetPassWarning, KeyboardInterrupt):
        raise SystemExit("Hidden input unavailable or cancelled.") from None
    except (OSError, HTTPException):
        raise SystemExit("Could not reach Groww. Check the network and retry.") from None
    except (KeyError, TypeError, ValueError, OverflowError):
        raise SystemExit("Check token format (no Bearer prefix) and Groww API availability.") from None
    print(f"Groww quote verified. NIFTY last price {price:,.2f} (snapshot only).")


if __name__ == "__main__":
    main()
