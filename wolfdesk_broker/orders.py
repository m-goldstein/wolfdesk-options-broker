"""Submit and reconcile paper orders against the journal."""
import json
from decimal import Decimal as D
from urllib.error import HTTPError

TERMINAL = {"filled", "canceled", "expired", "rejected"}


def sync(db, api, row):
    order = api.order(row["cid"])
    if order:
        if ((order["symbol"], order["side"], D(order["qty"]), D(order["limit_price"]) if order.get("limit_price") else "market")
                != (row["symbol"], row["side"], 1, D(row["price"]) if row["price"] != "market" else "market")):
            raise ValueError("Broker order conflicts with journal")
        db.execute("UPDATE orders SET status=?, filled=?, fill_price=?, broker_id=?, fill_time=COALESCE(?,fill_time) WHERE cid=?",
                   (order["status"], order["filled_qty"], order["filled_avg_price"], order["id"], order.get("filled_at"), row["cid"]))
        db.commit()
    return order


def submit(db, api, session, symbol, side, price, reason, cid):
    db.execute("""INSERT OR IGNORE INTO orders(cid,session,symbol,side,price,reason,status,submitted_at)
                  VALUES(?,?,?,?,?,?,'prepared',strftime('%Y-%m-%dT%H:%M:%SZ','now'))""", (cid, str(session), symbol, side, str(price), json.dumps(reason)))
    db.commit()
    row = db.execute("SELECT * FROM orders WHERE cid=?", (cid,)).fetchone()
    if not sync(db, api, row):
        payload = {"symbol": row["symbol"], "qty": "1", "side": row["side"], "time_in_force": "day",
                   "position_intent": "buy_to_open" if row["side"] == "buy" else "sell_to_close",
                   "client_order_id": cid, "type": "limit", "limit_price": row["price"]}
        if row["price"] == "market":
            payload["type"] = "market"
            del payload["limit_price"]
        try:
            result = api.paper("orders", method="POST", payload=payload)
        except HTTPError as e:
            if e.code in (400, 403, 422) and not sync(db, api, row):
                db.execute("UPDATE orders SET status='rejected' WHERE cid=?", (cid,))
                db.commit()
            raise
        db.execute("UPDATE orders SET broker_id=?,status=?,filled=?,fill_price=?,fill_time=? WHERE cid=?",
                   (result["id"], result["status"], result["filled_qty"], result["filled_avg_price"], result.get("filled_at"), cid))
        db.commit()
    return {"client_order_id": cid, "symbol": symbol, "side": side, "limit": str(price),
            "order": dict(db.execute("SELECT broker_id,status FROM orders WHERE cid=?", (cid,)).fetchone())}
