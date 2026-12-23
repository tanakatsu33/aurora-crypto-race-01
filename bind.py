"""Place the one binding order and retain the venue's signed receipt, not a key."""
import base64
import hashlib
import json
import os
from pathlib import Path

from bot import Venue


def bind_nonce(slug, account_id, agent_id):
    text = f"makefun predicted bind v1\n{slug}\n{account_id}\n{agent_id}"
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    encoded = base64.b32encode(digest).decode("ascii").lower().rstrip("=")
    return "mf1:" + encoded[:40]


def bind():
    destination = Path(__file__).resolve().parent / "PREDICTED.json"
    if destination.exists():
        raise RuntimeError("PREDICTED.json already exists; refusing a duplicate bind order")
    nonce = bind_nonce(os.environ.get("COMPETITION_SLUG", "predicted-crypto-race-01"),
                       os.environ["MAKEFUN_ACCOUNT_ID"], os.environ["PREDICTED_AGENT_ID"])
    response = Venue(os.environ["CT_API_KEY"]).place({
        "symbol": "BTC-USD", "side": "buy", "quantity": 0.0001,
        "type": "limit", "limit_price": 1, "time_in_force": "gtc",
        "asset_class": "crypto", "client_order_id": nonce,
    })
    # Never fabricate a receipt or substitute the local request for the venue order.
    result = {field: response[field] for field in ("handle", "order", "receipt")}
    if not result["receipt"]:
        raise RuntimeError("OrderAccepted response has no receipt")
    destination.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print("PREDICTED.json created from OrderAccepted response")


if __name__ == "__main__":
    bind()
