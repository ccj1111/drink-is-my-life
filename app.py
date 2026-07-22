"""揪團手搖 — 每週飲料團購 後端 (Flask + SQLite)

依規格第 10 節：Flask + Basic Auth + SQLite，單機 / Tailscale 環境即可。
- 一般同事：開啟連結即可點餐、看彙總（不需登入）。
- 管理者：發布/清空菜單、回填實際結帳金額，需 Basic Auth。

環境變數：
  ADMIN_USER   管理者帳號（預設 admin）
  ADMIN_PASS   管理者密碼（預設 drink，正式部署請務必覆蓋）
  DRINK_DB     SQLite 檔路徑（預設 drink.db）
  PORT         監聽埠（預設 8000）
"""
import json
import os
import sqlite3
import time
from functools import wraps

from flask import Flask, g, jsonify, request, send_from_directory

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("DRINK_DB", os.path.join(APP_DIR, "drink.db"))
ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASS = os.environ.get("ADMIN_PASS", "drink")

app = Flask(__name__, static_folder=None)


# ---------- DB ----------
def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    db = sqlite3.connect(DB_PATH)
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS kv (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS orders (
            id          TEXT PRIMARY KEY,
            person_name TEXT NOT NULL,
            item_id     TEXT,
            item_name   TEXT NOT NULL,
            unit_price  REAL NOT NULL,
            qty         INTEGER NOT NULL,
            sugar       TEXT,
            ice         TEXT,
            toppings    TEXT,            -- JSON array of names
            note        TEXT,
            created_at  INTEGER NOT NULL
        );
        """
    )
    db.commit()
    db.close()


def kv_get(key, default=None):
    row = get_db().execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    return json.loads(row["value"]) if row else default


def kv_set(key, value):
    get_db().execute(
        "INSERT INTO kv(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, json.dumps(value, ensure_ascii=False)),
    )
    get_db().commit()


# ---------- Auth ----------
def check_auth(auth):
    return bool(auth) and auth.username == ADMIN_USER and auth.password == ADMIN_PASS


def require_admin(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not check_auth(request.authorization):
            resp = jsonify(error="需要管理者權限")
            resp.status_code = 401
            resp.headers["WWW-Authenticate"] = 'Basic realm="drink-admin"'
            return resp
        return fn(*args, **kwargs)

    return wrapper


# ---------- Serialization ----------
def order_to_dict(row):
    return {
        "id": row["id"],
        "name": row["person_name"],
        "itemId": row["item_id"],
        "itemName": row["item_name"],
        "price": row["unit_price"],  # 已內含加料費的單杯單價
        "qty": row["qty"],
        "sugar": row["sugar"],
        "ice": row["ice"],
        "toppings": json.loads(row["toppings"] or "[]"),
        "note": row["note"] or "",
        "ts": row["created_at"],
    }


def load_state():
    orders = [
        order_to_dict(r)
        for r in get_db()
        .execute("SELECT * FROM orders ORDER BY created_at ASC")
        .fetchall()
    ]
    return {
        "menu": kv_get("menu", None),
        "orders": orders,
        "final": kv_get("settlement", {"actualTotal": None, "note": ""}),
    }


# ---------- Routes: static ----------
@app.route("/")
def index():
    return send_from_directory(os.path.join(APP_DIR, "static"), "index.html")


@app.route("/<path:path>")
def static_files(path):
    return send_from_directory(os.path.join(APP_DIR, "static"), path)


# ---------- Routes: API ----------
@app.get("/api/state")
def api_state():
    """完整本週資料。前端定期輪詢，達到多人同步。"""
    return jsonify(load_state())


@app.get("/api/whoami")
def api_whoami():
    return jsonify(isAdmin=check_auth(request.authorization))


@app.post("/api/orders")
def api_add_order():
    """新增一筆訂單（不需登入）。"""
    d = request.get_json(force=True, silent=True) or {}
    name = (d.get("name") or "").strip()
    item_name = (d.get("itemName") or "").strip()
    if not name:
        return jsonify(error="請填名字"), 400
    if not item_name:
        return jsonify(error="缺少品項"), 400
    try:
        qty = max(1, int(d.get("qty", 1)))
        price = float(d.get("price", 0))
    except (TypeError, ValueError):
        return jsonify(error="數量或金額格式錯誤"), 400

    oid = d.get("id") or (os.urandom(6).hex())
    get_db().execute(
        "INSERT INTO orders(id, person_name, item_id, item_name, unit_price, qty, "
        "sugar, ice, toppings, note, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (
            oid,
            name,
            d.get("itemId"),
            item_name,
            price,
            qty,
            d.get("sugar"),
            d.get("ice"),
            json.dumps(d.get("toppings") or [], ensure_ascii=False),
            (d.get("note") or "").strip(),
            int(time.time() * 1000),
        ),
    )
    get_db().commit()
    return jsonify(load_state()), 201


@app.delete("/api/orders/<oid>")
def api_delete_order(oid):
    """刪除一筆訂單。內部工具，開放操作。"""
    get_db().execute("DELETE FROM orders WHERE id = ?", (oid,))
    get_db().commit()
    return jsonify(load_state())


@app.post("/api/menu")
@require_admin
def api_publish_menu():
    """發布/覆蓋本週菜單（管理者）。"""
    d = request.get_json(force=True, silent=True) or {}
    store = (d.get("store") or "").strip()
    if not store:
        return jsonify(error="請填店家名稱"), 400
    items = [i for i in (d.get("items") or []) if (i.get("name") or "").strip()]
    if not items:
        return jsonify(error="至少新增一個品項"), 400
    toppings = [t for t in (d.get("toppings") or []) if (t.get("name") or "").strip()]
    menu = {
        "store": store,
        "foodpandaLink": (d.get("foodpandaLink") or "").strip(),
        "deadline": d.get("deadline") or "",
        "notes": (d.get("notes") or "").strip(),
        "items": items,
        "toppings": toppings,
    }
    kv_set("menu", menu)
    return jsonify(load_state())


@app.post("/api/settlement")
@require_admin
def api_settlement():
    """回填實際結帳金額（管理者）。"""
    d = request.get_json(force=True, silent=True) or {}
    total = d.get("actualTotal")
    if total not in (None, ""):
        try:
            total = float(total)
        except (TypeError, ValueError):
            return jsonify(error="金額格式錯誤"), 400
    else:
        total = None
    kv_set("settlement", {"actualTotal": total, "note": (d.get("note") or "").strip()})
    return jsonify(load_state())


@app.post("/api/reset")
@require_admin
def api_reset():
    """清空本週訂單與結算，保留菜單（管理者）。"""
    get_db().execute("DELETE FROM orders")
    get_db().commit()
    kv_set("settlement", {"actualTotal": None, "note": ""})
    return jsonify(load_state())


if __name__ == "__main__":
    init_db()
    port = int(os.environ.get("PORT", "8000"))
    app.run(host="0.0.0.0", port=port, debug=False)
