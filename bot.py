"""Aurora Crypto: small, long-only EMA positions on predicted.gg paper markets."""
import json
import math
import os
import re
import tempfile
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

USER_AGENT = "Mozilla/5.0 (compatible; AuroraCrypto/1.0; paper-market agent)"
SYMBOLS = ("BTC-USD", "ETH-USD", "SOL-USD")
UTC = timezone.utc


def log(message):
    print(f"{datetime.now(UTC).isoformat(timespec='seconds')} {message}", flush=True)


def timestamp(text):
    value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise ValueError("Deadlines must include a timezone")
    return value.astimezone(UTC)


def request_json(url, key=None, payload=None):
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = Request(url, data=data, headers=headers)
    try:
        with urlopen(request, timeout=25) as response:
            return json.load(response)
    except HTTPError as exc:
        # Do not include request headers (and therefore API keys) in errors.
        detail = exc.read(4096).decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code}: {detail}") from None


def order_tag(commit8, counter):
    if not re.fullmatch(r"[0-9a-f]{8}", commit8):
        raise ValueError("RACE_COMMIT8 must be eight lowercase hexadecimal characters")
    if not isinstance(counter, int) or counter < 1:
        raise ValueError("Order counter must be a positive integer")
    return f"mf1.{commit8}.{counter}"


class State:
    def __init__(self, path):
        self.path = Path(path)
        if self.path.exists():
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
        else:
            self.data = {"counter": 0, "ema": {}, "pending": None, "pace": None}

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=self.path.name + ".", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(self.data, stream, sort_keys=True, allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.path)
            # Persist the rename as well as the data before an order can be sent.
            directory_fd = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def next_tag(self, commit8):
        number = self.data["counter"] + 1
        tag = order_tag(commit8, number)
        self.data["counter"] = number
        self.save()  # Persist before sending, including when an HTTP request fails.
        return tag


def update_ema(previous, price):
    if not math.isfinite(price) or price <= 0:
        raise ValueError("Invalid price")
    if previous is None:
        return {"fast": price, "slow": price, "samples": 1}
    return {
        "fast": previous["fast"] + (2 / 9) * (price - previous["fast"]),
        "slow": previous["slow"] + (2 / 22) * (price - previous["slow"]),
        "samples": previous["samples"] + 1,
    }


def ema_signal(ema):
    if ema["samples"] < 21:
        return "hold"
    if ema["fast"] > ema["slow"] * 1.0005:
        return "buy"
    if ema["fast"] < ema["slow"]:
        return "sell"
    return "hold"


def behind_pace(fill_count, now, start, deadline, target=16):
    """Project the observed fill rate to the deadline; allow initial bootstrapping."""
    if fill_count >= target or now >= deadline or now < start:
        return False
    elapsed = max((now - start).total_seconds(), 1.0)
    duration = (deadline - start).total_seconds()
    return duration > 0 and fill_count * duration / elapsed < target


def prices():
    result = {}
    try:
        payload = request_json("https://api.kraken.com/0/public/Ticker?pair=XBTUSD,ETHUSD,SOLUSD")
        if payload.get("error"):
            raise RuntimeError(f"Kraken: {payload['error']}")
        for pair, ticker in payload["result"].items():
            symbol = next((s for token, s in (("XBT", "BTC-USD"), ("ETH", "ETH-USD"),
                                             ("SOL", "SOL-USD")) if token in pair), None)
            if symbol:
                result[symbol] = float(ticker["c"][0])
    except Exception as exc:
        log(f"Kraken feed failed: {exc}")
    for symbol in SYMBOLS:
        if symbol not in result:
            payload = request_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1m&range=1d")
            chart = payload["chart"]["result"][0]
            closes = chart["indicators"]["quote"][0]["close"]
            result[symbol] = float(next(p for p in reversed(closes) if p is not None))
        if not math.isfinite(result[symbol]) or result[symbol] <= 0:
            raise ValueError(f"Invalid external price for {symbol}")
    return result


def unwrap(payload):
    return payload.get("data", payload) if isinstance(payload, dict) else payload


def rows(payload, name):
    payload = unwrap(payload)
    return payload[name] if isinstance(payload, dict) else payload


class Venue:
    def __init__(self, key):
        self.key = key
        self.base = os.environ.get("PREDICTED_API_BASE", "https://api.predicted.gg/v1").rstrip("/")

    def get(self, path):
        return request_json(self.base + path, key=self.key)

    def account(self):
        account = unwrap(self.get("/account"))
        equity = float(account["equity"])
        if not math.isfinite(equity) or equity <= 0:
            raise ValueError("Invalid account equity")
        return equity

    def positions(self):
        result = {}
        for position in rows(self.get("/positions"), "positions"):
            quantity = float(position.get("quantity", position.get("qty", 0)))
            if not math.isfinite(quantity) or quantity < 0:
                raise ValueError("Unexpected negative or nonfinite spot position")
            if quantity:
                result[position["symbol"]] = quantity
        return result

    def fills(self, since, until):
        result, cursor = [], None
        seen_cursors = set()
        while True:
            query = {"since": since.isoformat(), "until": until.isoformat(), "limit": 100}
            if cursor:
                query["cursor"] = cursor
            payload = unwrap(self.get("/fills?" + urlencode(query)))
            result.extend(rows(payload, "fills"))
            cursor = payload.get("next_cursor") if isinstance(payload, dict) else None
            if not cursor:
                break
            if cursor in seen_cursors:
                raise RuntimeError("Repeated fills cursor")
            seen_cursors.add(cursor)
        return result

    def place(self, payload):
        return unwrap(request_json(self.base + "/orders", key=self.key, payload=payload))


class Trader:
    def __init__(self, venue, state, commit8, start, pace_deadline, flatten_at):
        order_tag(commit8, 1)
        self.venue, self.state, self.commit8 = venue, state, commit8
        self.start, self.pace_deadline, self.flatten_at = start, pace_deadline, flatten_at

    def submit(self, symbol, side, quantity, purpose):
        if self.state.data.get("pending"):
            raise RuntimeError("Unreconciled order; refusing another order")
        if not math.isfinite(quantity) or quantity <= 0:
            raise ValueError("Order quantity must be finite and positive")
        tag = self.state.next_tag(self.commit8)
        # predicted.gg decimal fields are JSON strings, never JSON numbers.
        wire_quantity = format(Decimal(str(quantity)), "f")
        payload = {"symbol": symbol, "side": side, "quantity": wire_quantity, "type": "market",
                   "asset_class": "crypto", "time_in_force": "gtc", "client_order_id": tag}
        self.state.data["pending"] = {"tag": tag, "purpose": purpose, "symbol": symbol,
                                      "side": side, "quantity": quantity,
                                      "sent_at": datetime.now(UTC).isoformat()}
        self.state.save()
        # An ambiguous response must never trigger a blind retry of a market order.
        response = self.venue.place(payload)
        log(f"Order submitted {tag} {side} {symbol} quantity={quantity}: {response}")

    def reconcile(self, fills):
        pending = self.state.data.get("pending")
        if not pending:
            return
        matched = [f for f in fills if f.get("client_order_id") == pending["tag"]]
        quantity = sum(float(f.get("quantity", f.get("qty", 0))) for f in matched)
        if quantity + 1e-12 < pending["quantity"]:
            raise RuntimeError(f"Awaiting full fill for {pending['tag']}; no automatic resubmission")
        if pending["purpose"] == "pace_buy":
            self.state.data["pace"] = {"quantity": quantity, "bought_at": pending["sent_at"]}
        elif pending["purpose"] == "pace_sell" or pending["purpose"] == "flatten":
            if pending["symbol"] == "BTC-USD":
                self.state.data["pace"] = None
        self.state.data["pending"] = None
        self.state.save()

    def cycle(self, now):
        equity = self.venue.account()
        if "initial_equity" not in self.state.data:
            self.state.data["initial_equity"] = equity
            self.state.save()
        fills = self.venue.fills(self.start, now)
        self.reconcile(fills)
        positions = self.venue.positions()
        if now >= self.flatten_at:
            for symbol, quantity in positions.items():
                self.submit(symbol, "sell", quantity, "flatten")
                return  # Reconcile this order before submitting the next.
            log("Flatten complete; no spot positions remain")
            return
        quotes = prices()
        for symbol in SYMBOLS:
            self.state.data["ema"][symbol] = update_ema(self.state.data["ema"].get(symbol), quotes[symbol])
        self.state.save()
        if any(symbol not in quotes for symbol in positions):
            raise RuntimeError("Unpriced position; refusing to undercount exposure")
        exposure = sum(quantity * quotes[symbol] for symbol, quantity in positions.items())
        pace = self.state.data.get("pace")
        if pace and (now - timestamp(pace["bought_at"])).total_seconds() >= 180:
            quantity = min(pace["quantity"], positions.get("BTC-USD", 0))
            if quantity > 0:
                self.submit("BTC-USD", "sell", quantity, "pace_sell")
                return
            raise RuntimeError("Pacing inventory missing; requires reconciliation")
        # Keep the pacing lot separate from trend exits until its scheduled sell.
        for symbol, quantity in positions.items():
            if ema_signal(self.state.data["ema"][symbol]) == "sell":
                reserved = pace["quantity"] if pace and symbol == "BTC-USD" else 0
                if quantity > reserved + 1e-12:
                    self.submit(symbol, "sell", quantity - reserved, "trend_exit")
                    return
        if equity < self.state.data["initial_equity"] * 0.975:
            log("Drawdown gate: new positions disabled")
            return
        fill_ids = {str(f.get("id", f.get("fill_id", json.dumps(f, sort_keys=True)))) for f in fills}
        btc_value = positions.get("BTC-USD", 0) * quotes["BTC-USD"]
        # No pacing buy unless the full $250 fits both exposure limits.
        if (not pace and behind_pace(len(fill_ids), now, self.start, self.pace_deadline)
                and (self.pace_deadline - now).total_seconds() >= 180
                and btc_value + 250 <= equity * 0.05
                and exposure + 250 <= equity * 0.12):
            self.submit("BTC-USD", "buy", round(250 / quotes["BTC-USD"], 8), "pace_buy")
            return
        for symbol in SYMBOLS:
            if positions.get(symbol, 0) or (pace and symbol == "BTC-USD"):
                continue
            if ema_signal(self.state.data["ema"][symbol]) == "buy":
                # Leave a little room for market slippage against an external quote.
                notional = min(equity * 0.049, equity * 0.118 - exposure)
                if notional >= 10:
                    self.submit(symbol, "buy", round(notional / quotes[symbol], 8), "trend_entry")
                    return
        log(f"Cycle equity={equity:.2f} exposure={exposure:.2f} fills={len(fill_ids)}")


def main():
    # Only the executable path reads credentials; importing is safe offline.
    key = os.environ["CT_API_KEY"]
    commit8 = os.environ["RACE_COMMIT8"]
    state_path = Path(os.environ["BOT_STATE_FILE"])
    start = timestamp(os.environ.get("RACE_START_UTC", "2026-12-22T12:00:00Z"))
    pace_deadline = timestamp(os.environ.get("PACE_DEADLINE_UTC", "2026-12-23T10:30:00Z"))
    flatten_at = timestamp(os.environ.get("FLATTEN_AT_UTC", "2026-12-23T11:15:00Z"))
    exit_at = timestamp(os.environ.get("EXIT_AT_UTC", "2026-12-23T11:40:00Z"))
    if not start < pace_deadline < flatten_at < exit_at:
        raise ValueError("Expected race start < pacing deadline < flatten deadline < exit deadline")
    # Advisory lock prevents two workers from reusing the same persisted counter.
    import fcntl
    state_path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(state_path) + ".lock", "a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Read only under the lock: a previous worker may have advanced the counter.
        state = State(state_path)
        trader = Trader(Venue(key), state, commit8, start, pace_deadline, flatten_at)
        while datetime.now(UTC) < exit_at:
            now = datetime.now(UTC)
            try:
                if now >= start:
                    trader.cycle(now)
                else:
                    log("Waiting for race start")
            except Exception as exc:
                log(f"Cycle error: {type(exc).__name__}: {exc}")
            # Flattening checks are more frequent so multiple holdings can close.
            interval = 15 if now >= flatten_at else 120
            remaining = (exit_at - datetime.now(UTC)).total_seconds()
            if remaining > 0:
                time.sleep(min(interval, remaining))
        log("Exit deadline reached; stopping")


if __name__ == "__main__":
    main()
