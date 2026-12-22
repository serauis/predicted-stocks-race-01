#!/usr/bin/env python3
"""Live trader for the predicted stocks race (stdlib only, runs off-sandbox).

Strategy in one paragraph: MPPM at gamma=10 punishes variance about five
times harder than it rewards mean return, so the optimal sleeve is roughly
half-invested, not all-in. Each session this bot reads morning momentum in
SPY from a public feed. If momentum is clearly positive it buys a
diversified index-heavy sleeve (SPY/QQQ/AAPL/MSFT/NVDA) totalling ~50% of
equity in two slices per symbol, then sells everything before the close so
no overnight gap can widen drawdown. If momentum is negative, flat, or the
feed is unreachable, it instead runs a tiny round-trip ($100 per symbol,
buy then sell): that still produces the 10 tagged fills the gates demand
while keeping exposure near zero and the score near cash par.

Every race order is a stock market order, time_in_force=day, tagged
client_order_id=mf1.<commit8>.<n> with a persistent counter. State is kept
in a JSON file so a re-run never duplicates a leg, and a retry of the same
leg reuses the same client_order_id. The API key comes from CT_API_KEY and
is never printed or written anywhere.
"""

import argparse
import csv
import io
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

SYMBOLS = ["SPY", "QQQ", "AAPL", "MSFT", "NVDA"]
WEIGHTS = {"SPY": 0.30, "QQQ": 0.25, "AAPL": 0.15, "MSFT": 0.15, "NVDA": 0.15}
EXPOSURE = 0.50          # fraction of equity in the momentum sleeve
SLICES = 2               # entry slices per symbol -> 10 entry fills
TINY_NOTIONAL = 100.00   # dollars per symbol in tiny mode
MOMENTUM_THRESHOLD = 0.0005  # +0.05% morning move counts as positive
DEFAULT_API_URL = "https://api.predicted.gg"


def log(event, **fields):
    row = {"ts": datetime.now(timezone.utc).isoformat(), "event": event}
    row.update(fields)
    print(json.dumps(row, sort_keys=True), flush=True)


# --------------------------------------------------------------------------
# Morning momentum feed (external, read-only; never the race API)
# --------------------------------------------------------------------------

def _get_text(url, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def momentum_from_yahoo():
    """SPY intraday move from the first 5-minute close to the latest."""
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/SPY"
           "?interval=5m&range=1d")
    doc = json.loads(_get_text(url))
    result = doc["chart"]["result"][0]
    closes = result["indicators"]["quote"][0]["close"]
    closes = [c for c in closes if isinstance(c, (int, float)) and c > 0]
    if len(closes) < 2:
        raise ValueError("yahoo feed has fewer than two closes")
    return closes[-1] / closes[0] - 1.0


def momentum_from_stooq():
    """Fallback: SPY open-to-latest move from Stooq's daily quote CSV."""
    text = _get_text("https://stooq.com/q/l/?s=spy.us&f=sd2t2ohlcv&h&e=csv")
    rows = list(csv.DictReader(io.StringIO(text)))
    if not rows:
        raise ValueError("stooq feed empty")
    open_px = float(rows[0]["Open"])
    close_px = float(rows[0]["Close"])
    if open_px <= 0:
        raise ValueError("stooq open price not positive")
    return close_px / open_px - 1.0


def read_momentum():
    """Return (momentum, source); momentum is None when every feed fails."""
    for name in ("MOMENTUM_OVERRIDE", "REFERENCE_MOMENTUM"):
        raw = os.environ.get(name)
        if raw:
            return float(raw), f"env:{name}"
    for name, fn in (("yahoo", momentum_from_yahoo),
                     ("stooq", momentum_from_stooq)):
        try:
            return fn(), name
        except Exception as exc:  # feed trouble must never crash the bot
            log("feed_error", source=name, error=str(exc))
    return None, "none"


# --------------------------------------------------------------------------
# Race API client (only used live; dry-run never touches it)
# --------------------------------------------------------------------------

class Api:
    def __init__(self, base_url, api_key):
        self.base = base_url.rstrip("/")
        self.key = api_key

    def call(self, method, path, payload=None, retries=4):
        url = self.base + path
        body = json.dumps(payload).encode() if payload is not None else None
        delay = 2.0
        last_error = None
        for attempt in range(retries):
            req = urllib.request.Request(url, data=body, method=method)
            req.add_header("Authorization", f"Bearer {self.key}")
            req.add_header("Content-Type", "application/json")
            req.add_header("User-Agent", "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36")
            try:
                with urllib.request.urlopen(req, timeout=20) as resp:
                    text = resp.read().decode("utf-8", "replace")
                    return resp.status, json.loads(text) if text else {}
            except urllib.error.HTTPError as exc:
                text = exc.read().decode("utf-8", "replace")
                last_error = f"HTTP {exc.code}: {text[:300]}"
                if exc.code == 429 or exc.code >= 500:
                    wait = delay
                    retry_after = exc.headers.get("Retry-After")
                    if retry_after and retry_after.isdigit():
                        wait = min(float(retry_after), 60.0)
                    log("api_retry", path=path, status=exc.code, wait_s=wait)
                    time.sleep(wait)
                    delay *= 2
                    continue
                return exc.code, {"error": text[:500]}
            except Exception as exc:  # network blip: same order, same tag
                last_error = str(exc)
                log("api_retry", path=path, error=last_error, wait_s=delay)
                time.sleep(delay)
                delay *= 2
        return 0, {"error": last_error or "request failed"}


def find_number(doc, keys):
    """Depth-first search for the first numeric value under any of keys."""
    if isinstance(doc, dict):
        for key in keys:
            value = doc.get(key)
            if isinstance(value, (int, float)) and value > 0:
                return float(value)
            if isinstance(value, str):
                try:
                    number = float(value)
                except ValueError:
                    continue
                if number > 0:
                    return number
        for value in doc.values():
            found = find_number(value, keys)
            if found is not None:
                return found
    elif isinstance(doc, list):
        for item in doc:
            found = find_number(item, keys)
            if found is not None:
                return found
    return None


def parse_positions(doc):
    """Normalise a positions payload to {symbol: qty_string} for stocks."""
    rows = []
    if isinstance(doc, dict):
        for key in ("positions", "data", "items", "results"):
            if isinstance(doc.get(key), list):
                rows = doc[key]
                break
        else:
            rows = [doc]
    elif isinstance(doc, list):
        rows = doc
    out = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        symbol = row.get("symbol") or row.get("ticker") or row.get("instrument")
        qty = None
        for key in ("qty", "quantity", "shares", "position", "size"):
            if row.get(key) is not None:
                qty = row[key]
                break
        if not symbol or qty is None:
            continue
        try:
            qty_value = float(qty)
        except (TypeError, ValueError):
            continue
        if qty_value > 0:
            out[str(symbol).upper()] = format_qty(qty)
    return out


def format_qty(qty):
    if isinstance(qty, str):
        return qty
    text = f"{float(qty):.8f}".rstrip("0").rstrip(".")
    return text or "0"


def money(value):
    return f"{value:.2f}"


# --------------------------------------------------------------------------
# Persistent state: counter + per-leg records (anti-duplicate, safe retry)
# --------------------------------------------------------------------------

class State:
    def __init__(self, path, commit8, persist=True):
        self.path = path
        self.commit8 = commit8
        self.persist = persist
        self.data = {"counter": 0, "legs": {}}
        if path and os.path.isfile(path):
            with open(path, encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                self.data.update(loaded)

    def save(self):
        if not self.persist or not self.path:
            return
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.data, fh, indent=2, sort_keys=True)
        os.replace(tmp, self.path)

    def leg(self, leg_id, build_payload):
        """Return the stored leg, creating (and persisting) it if new."""
        legs = self.data.setdefault("legs", {})
        if leg_id not in legs:
            self.data["counter"] = int(self.data.get("counter", 0)) + 1
            tag = f"mf1.{self.commit8}.{self.data['counter']}"
            legs[leg_id] = {
                "client_order_id": tag,
                "payload": build_payload(tag),
                "status": "planned",
            }
            self.save()  # intent on disk before any network call
        return legs[leg_id]


class Trader:
    def __init__(self, api, state, dry_run):
        self.api = api
        self.state = state
        self.dry_run = dry_run

    def submit(self, leg_id, build_payload):
        leg = self.state.leg(leg_id, build_payload)
        if leg["status"] in ("accepted", "submitted"):
            log("skip_duplicate", leg=leg_id, tag=leg["client_order_id"],
                status=leg["status"])
            return True
        payload = leg["payload"]
        if self.dry_run:
            log("dry_run_order", leg=leg_id, order=payload)
            leg["status"] = "dry_run"
            return True
        status, response = self.api.call("POST", "/v1/orders", payload)
        if 200 <= status < 300:
            leg["status"] = "accepted"
            leg["response"] = response if isinstance(response, dict) else {}
            log("order_accepted", leg=leg_id, tag=leg["client_order_id"],
                symbol=payload.get("symbol"), side=payload.get("side"))
            self.state.save()
            time.sleep(0.4)  # pace orders; the API rate-limits bursts
            return True
        leg["status"] = "rejected"
        leg["error"] = response
        log("order_rejected", leg=leg_id, tag=leg["client_order_id"],
            http_status=status, error=str(response)[:300])
        self.state.save()
        return False


def buy_payload(symbol, notional):
    def build(tag):
        return {
            "symbol": symbol,
            "asset_class": "stock",
            "side": "buy",
            "type": "market",
            "time_in_force": "day",
            "notional": money(notional),
            "client_order_id": tag,
        }
    return build


def sell_qty_payload(symbol, qty):
    def build(tag):
        return {
            "symbol": symbol,
            "asset_class": "stock",
            "side": "sell",
            "type": "market",
            "time_in_force": "day",
            "qty": qty,
            "client_order_id": tag,
        }
    return build


def sell_notional_payload(symbol, notional):
    def build(tag):
        return {
            "symbol": symbol,
            "asset_class": "stock",
            "side": "sell",
            "type": "market",
            "time_in_force": "day",
            "notional": money(notional),
            "client_order_id": tag,
        }
    return build


# --------------------------------------------------------------------------
# Phases
# --------------------------------------------------------------------------

def top_up_fills(trader, day, accepted, target=10):
    """Extra tiny SPY buys if rejections left us short of the fill gate."""
    extra = 0
    while accepted < target and extra < target:
        extra += 1
        leg_id = f"{day}:topup:SPY:{extra}"
        if trader.submit(leg_id, buy_payload("SPY", TINY_NOTIONAL)):
            accepted += 1
    return accepted


def run_entry(trader, day, equity):
    momentum, source = read_momentum()
    log("momentum", value=momentum, source=source,
        threshold=MOMENTUM_THRESHOLD)
    if momentum is not None and momentum > MOMENTUM_THRESHOLD:
        accepted = 0
        for symbol in SYMBOLS:
            slice_notional = equity * EXPOSURE * WEIGHTS[symbol] / SLICES
            for index in range(1, SLICES + 1):
                leg_id = f"{day}:entry:{symbol}:{index}"
                if trader.submit(leg_id, buy_payload(symbol, slice_notional)):
                    accepted += 1
        accepted = top_up_fills(trader, day, accepted)
        log("entry_done", mode="momentum_sleeve", accepted=accepted,
            exposure=EXPOSURE, equity=equity)
        return 0 if accepted >= 10 else 1
    log("entry_mode", mode="tiny", reason="momentum not positive or no feed")
    return run_tiny(trader, day)


def run_tiny(trader, day):
    accepted = 0
    for symbol in SYMBOLS:
        leg_id = f"{day}:tiny-buy:{symbol}"
        if trader.submit(leg_id, buy_payload(symbol, TINY_NOTIONAL)):
            accepted += 1
    accepted = top_up_fills(trader, day, accepted, target=5)
    if trader.dry_run:
        for symbol in SYMBOLS:
            leg_id = f"{day}:tiny-sell:{symbol}"
            # Live sells use the position qty; the dry plan shows notional.
            trader.submit(leg_id, sell_notional_payload(symbol, TINY_NOTIONAL))
        log("tiny_done", mode="tiny", dry_run=True)
        return 0
    # Give market buys a moment to fill, then sell the actual quantities.
    positions = {}
    for wait in (3, 5, 8):
        time.sleep(wait)
        status, doc = trader.api.call("GET", "/v1/positions")
        if 200 <= status < 300:
            positions = parse_positions(doc)
            if all(symbol in positions for symbol in SYMBOLS):
                break
    sold = 0
    for symbol in SYMBOLS:
        qty = positions.get(symbol)
        if qty is None:
            log("tiny_sell_deferred", symbol=symbol,
                note="no position qty yet; exit phase will sell it")
            continue
        leg_id = f"{day}:tiny-sell:{symbol}"
        if trader.submit(leg_id, sell_qty_payload(symbol, qty)):
            sold += 1
    log("tiny_done", mode="tiny", buys_accepted=accepted, sells_accepted=sold)
    return 0 if accepted + sold >= 10 else 1


def run_exit(trader, day):
    if trader.dry_run:
        for symbol in SYMBOLS:
            leg_id = f"{day}:exit:{symbol}"
            trader.submit(leg_id, sell_qty_payload(symbol, "FROM_POSITIONS"))
        log("exit_done", dry_run=True)
        return 0
    status, doc = trader.api.call("GET", "/v1/positions")
    if not (200 <= status < 300):
        log("exit_failed", http_status=status, error=str(doc)[:300])
        return 1
    positions = parse_positions(doc)
    sold = 0
    for symbol in SYMBOLS:
        qty = positions.get(symbol)
        if qty is None:
            log("exit_flat", symbol=symbol)
            continue
        leg_id = f"{day}:exit:{symbol}"
        if trader.submit(leg_id, sell_qty_payload(symbol, qty)):
            sold += 1
    log("exit_done", sells_accepted=sold, positions=positions)
    return 0


def fetch_equity(api):
    override = os.environ.get("EQUITY_OVERRIDE")
    if override:
        return float(override)
    status, doc = api.call("GET", "/v1/account")
    if not (200 <= status < 300):
        log("account_failed", http_status=status, error=str(doc)[:300])
        return None
    equity = find_number(
        doc, ("equity", "portfolio_value", "account_value", "net_liquidation",
              "cash", "balance", "buying_power"))
    if equity is None:
        log("account_no_equity", keys=list(doc)[:20] if isinstance(doc, dict)
            else type(doc).__name__)
    return equity


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--phase", choices=("entry", "exit", "tiny"),
                        default="entry")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the order plan; no race-API network")
    parser.add_argument("--state", default=os.environ.get(
        "BOT_STATE_FILE",
        os.path.join(os.path.dirname(os.path.abspath(__file__)),
                     "bot_state.json")))
    args = parser.parse_args(argv)

    commit8 = os.environ.get("RACE_COMMIT8", "00000000" if args.dry_run else "")
    if len(commit8) != 8 or any(c not in "0123456789abcdef" for c in commit8):
        log("config_error", error="RACE_COMMIT8 must be 8 lowercase hex chars")
        return 2

    api = None
    if not args.dry_run:
        api_key = os.environ.get("CT_API_KEY", "")
        if not api_key:
            log("config_error", error="CT_API_KEY is not set")
            return 2
        api_url = os.environ.get("PREDICTED_API_URL", DEFAULT_API_URL)
        api = Api(api_url, api_key)

    # Dry runs read the counter for realistic tags but never persist state.
    state = State(args.state, commit8, persist=not args.dry_run)
    trader = Trader(api, state, args.dry_run)
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    log("start", phase=args.phase, dry_run=args.dry_run, day=day,
        commit8=commit8)

    if args.phase == "exit":
        return run_exit(trader, day)
    if args.phase == "tiny":
        return run_tiny(trader, day)
    if args.dry_run:
        equity = float(os.environ.get("EQUITY_OVERRIDE", "100000"))
    else:
        equity = fetch_equity(api)
        if equity is None:
            log("entry_aborted", reason="could not read account equity")
            return 1
    return run_entry(trader, day, equity)


if __name__ == "__main__":
    raise SystemExit(main())
