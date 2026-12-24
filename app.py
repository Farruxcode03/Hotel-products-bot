import asyncio
import csv
import io
import json
import os
import threading
from datetime import datetime

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import Message
from flask import (
    Flask,
    jsonify,
    request,
    send_file,
    send_from_directory,
    session,
)
import openpyxl
import psycopg
from psycopg.rows import dict_row
from werkzeug.security import check_password_hash, generate_password_hash

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

CLIENT_BOT_TOKEN = os.getenv("CLIENT_BOT_TOKEN", "").strip()
WORKER_BOT_TOKEN = os.getenv("WORKER_BOT_TOKEN", "").strip()
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
FLASK_SECRET_KEY = os.getenv("FLASK_SECRET_KEY", "dev-secret-change-me").strip()
ADMIN_PHONE = os.getenv("ADMIN_PHONE", "+998901234567").strip()
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "admin12345").strip()
RUN_BOTS = os.getenv("RUN_BOTS", "0").strip() == "1"

app = Flask(__name__, static_folder=None)
app.secret_key = FLASK_SECRET_KEY

_bots_started = False
_bots_lock = threading.Lock()


def normalize_phone(phone: str) -> str:
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    if not digits:
        return ""
    if not digits.startswith("998") and len(digits) == 9:
        digits = "998" + digits
    return "+" + digits


def get_conn():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL sozlanmagan.")
    conn_str = DATABASE_URL
    if "sslmode=" not in conn_str:
        sep = "&" if "?" in conn_str else "?"
        conn_str = f"{conn_str}{sep}sslmode=require"
    return psycopg.connect(conn_str, row_factory=dict_row)


def init_db():
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id SERIAL PRIMARY KEY,
                    full_name TEXT NOT NULL,
                    phone TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'client',
                    telegram_id BIGINT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS orders (
                    id SERIAL PRIMARY KEY,
                    client_name TEXT NOT NULL,
                    client_phone TEXT NOT NULL,
                    client_tg_id BIGINT,
                    worker_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                    item_name TEXT NOT NULL,
                    quantity INTEGER NOT NULL DEFAULT 1,
                    delivery_date TEXT,
                    notes TEXT,
                    status TEXT NOT NULL DEFAULT 'new',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                """
            )
            admin_phone_norm = normalize_phone(ADMIN_PHONE) or "+998901234567"
            cur.execute("SELECT id FROM users WHERE phone = %s", (admin_phone_norm,))
            if not cur.fetchone():
                cur.execute(
                    """
                    INSERT INTO users (full_name, phone, password_hash, role)
                    VALUES (%s, %s, %s, 'admin')
                    """,
                    (
                        "Bosh Admin",
                        admin_phone_norm,
                        generate_password_hash(ADMIN_PASSWORD),
                    ),
                )
        conn.commit()


def current_user():
    uid = session.get("user_id")
    if not uid:
        return None
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, full_name, phone, role, telegram_id FROM users WHERE id = %s",
                (uid,),
            )
            return cur.fetchone()


def require_auth(roles=None):
    user = current_user()
    if not user:
        return None, (jsonify({"error": "Avtorizatsiya talab qilinadi"}), 401)
    if roles and user["role"] not in roles:
        return None, (jsonify({"error": "Ruxsat yo'q"}), 403)
    return user, None


@app.get("/")
def index():
    index_path = os.path.join(BASE_DIR, "index.html")
    if os.path.exists(index_path):
        return send_from_directory(BASE_DIR, "index.html")
    return jsonify({"status": "ok", "message": "index.html topilmadi"}), 200


@app.get("/health")
def health():
    return jsonify({"ok": True, "bots": RUN_BOTS})


@app.get("/api/me")
def api_me():
    user = current_user()
    return jsonify({"user": user})


@app.post("/api/login")
def api_login():
    data = request.get_json(silent=True) or {}
    phone = normalize_phone(str(data.get("phone", "")))
    password = str(data.get("password", ""))
    if not phone or not password:
        return jsonify({"error": "Telefon va parol kiriting"}), 400

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM users WHERE phone = %s", (phone,))
            user = cur.fetchone()

    if not user or not check_password_hash(user["password_hash"], password):
        return jsonify({"error": "Telefon yoki parol noto'g'ri"}), 401

    session["user_id"] = user["id"]
    return jsonify(
        {
            "user": {
                "id": user["id"],
                "full_name": user["full_name"],
                "phone": user["phone"],
                "role": user["role"],
                "telegram_id": user["telegram_id"],
            }
        }
    )


@app.post("/api/logout")
def api_logout():
    session.clear()
    return jsonify({"ok": True})


@app.get("/api/staff")
def api_staff():
    _, err = require_auth(["admin"])
    if err:
        return err
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, full_name, phone, role, telegram_id, created_at FROM users ORDER BY id DESC"
            )
            rows = cur.fetchall()
    return jsonify({"users": rows})


@app.post("/api/users")
def api_create_user():
    _, err = require_auth(["admin"])
    if err:
        return err
    data = request.get_json(silent=True) or {}
    full_name = str(data.get("full_name", "")).strip()
    phone = normalize_phone(str(data.get("phone", "")))
    password = str(data.get("password", "")).strip()
    role = str(data.get("role", "worker")).strip()

    if role not in ("admin", "worker", "client"):
        role = "worker"
    if not full_name or not phone or len(password) < 4:
        return jsonify({"error": "Ism, telefon va kamida 4 belgili parol kiriting"}), 400

    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO users (full_name, phone, password_hash, role)
                    VALUES (%s, %s, %s, %s)
                    RETURNING id, full_name, phone, role
                    """,
                    (full_name, phone, generate_password_hash(password), role),
                )
                created = cur.fetchone()
            conn.commit()
    except psycopg.errors.UniqueViolation:
        return jsonify({"error": "Bu telefon raqam allaqachon mavjud"}), 409

    return jsonify({"user": created}), 201


@app.get("/api/orders")
def api_orders():
    user, err = require_auth(["admin", "worker", "client"])
    if err:
        return err

    status = (request.args.get("status") or "").strip()
    date_filter = (request.args.get("date") or "").strip()

    sql = """
        SELECT o.id, o.client_name, o.client_phone, o.client_tg_id,
               o.worker_id, u.full_name AS worker_name,
               o.item_name, o.quantity, o.delivery_date, o.notes,
               o.status, o.created_at
        FROM orders o
        LEFT JOIN users u ON u.id = o.worker_id
        WHERE 1=1
    """
    params = []

    if user["role"] == "worker":
        sql += " AND (o.worker_id = %s OR o.status = 'new')"
        params.append(user["id"])
    elif user["role"] == "client":
        sql += " AND o.client_phone = %s"
        params.append(user["phone"])

    if status and status != "all":
        sql += " AND o.status = %s"
        params.append(status)

    if date_filter:
        sql += " AND o.delivery_date = %s"
        params.append(date_filter)

    sql += " ORDER BY o.id DESC"

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()

    return jsonify({"orders": rows})


@app.post("/api/orders")
def api_create_order():
    user, err = require_auth(["admin", "worker", "client"])
    if err:
        return err

    data = request.get_json(silent=True) or {}
    item_name = str(data.get("item_name", "")).strip()
    quantity = int(data.get("quantity") or 1)
    delivery_date = str(data.get("delivery_date") or "").strip() or None
    notes = str(data.get("notes") or "").strip() or None
    client_name = str(data.get("client_name") or user["full_name"]).strip()
    client_phone = normalize_phone(str(data.get("client_phone") or user["phone"]))

    if not item_name or quantity <= 0:
        return jsonify({"error": "Mahsulot nomi va sonini kiriting"}), 400

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO orders (client_name, client_phone, item_name, quantity, delivery_date, notes, status)
                VALUES (%s, %s, %s, %s, %s, %s, 'new')
                RETURNING *
                """,
                (client_name, client_phone, item_name, quantity, delivery_date, notes),
            )
            order = cur.fetchone()
        conn.commit()

    return jsonify({"order": order}), 201


@app.patch("/api/orders/<int:order_id>")
def api_update_order(order_id: int):
    user, err = require_auth(["admin", "worker"])
    if err:
        return err

    data = request.get_json(silent=True) or {}
    status = data.get("status")
    worker_id = data.get("worker_id")

    sets = []
    params = []

    if status in ("new", "in_progress", "done", "cancelled"):
        sets.append("status = %s")
        params.append(status)

    if user["role"] == "admin" and worker_id is not None:
        sets.append("worker_id = %s")
        params.append(int(worker_id) if worker_id != "" else None)
    elif user["role"] == "worker" and status == "in_progress":
        sets.append("worker_id = COALESCE(worker_id, %s)")
        params.append(user["id"])

    if not sets:
        return jsonify({"error": "Yangilash uchun maydon yo'q"}), 400

    params.append(order_id)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE orders SET {', '.join(sets)} WHERE id = %s RETURNING *",
                params,
            )
            order = cur.fetchone()
        conn.commit()

    if not order:
        return jsonify({"error": "Buyurtma topilmadi"}), 404
    return jsonify({"order": order})


@app.get("/api/export.csv")
def api_export_csv():
    _, err = require_auth(["admin", "worker"])
    if err:
        return err

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM orders ORDER BY id DESC")
            rows = cur.fetchall()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        ["ID", "Mijoz", "Telefon", "Mahsulot", "Soni", "Sana", "Holat", "Izoh"]
    )
    for r in rows:
        writer.writerow(
            [
                r["id"],
                r["client_name"],
                r["client_phone"],
                r["item_name"],
                r["quantity"],
                r["delivery_date"] or "",
                r["status"],
                r["notes"] or "",
            ]
        )

    mem = io.BytesIO(buf.getvalue().encode("utf-8-sig"))
    mem.seek(0)
    return send_file(
        mem,
        mimetype="text/csv; charset=utf-8",
        as_attachment=True,
        download_name="orders.csv",
    )


@app.get("/api/export.xlsx")
def api_export_xlsx():
    _, err = require_auth(["admin", "worker"])
    if err:
        return err

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM orders ORDER BY id DESC")
            rows = cur.fetchall()

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Orders"
    ws.append(
        ["ID", "Mijoz", "Telefon", "Mahsulot", "Soni", "Sana", "Holat", "Izoh"]
    )
    for r in rows:
        ws.append(
            [
                r["id"],
                r["client_name"],
                r["client_phone"],
                r["item_name"],
                r["quantity"],
                r["delivery_date"] or "",
                r["status"],
                r["notes"] or "",
            ]
        )

    mem = io.BytesIO()
    wb.save(mem)
    mem.seek(0)
    return send_file(
        mem,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True,
        download_name="orders.xlsx",
    )


def _save_bot_order(tg_id: int, full_name: str, text: str) -> int:
    item_name = text.strip()
    quantity = 1
    if "*" in item_name:
        parts = item_name.rsplit("*", 1)
        item_name = parts[0].strip()
        try:
            quantity = max(1, int(parts[1].strip()))
        except ValueError:
            quantity = 1

    phone = f"+tg_{tg_id}"
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO orders (client_name, client_phone, client_tg_id, item_name, quantity, delivery_date, status)
                VALUES (%s, %s, %s, %s, %s, %s, 'new')
                RETURNING id
                """,
                (
                    full_name or "Mijoz",
                    phone,
                    tg_id,
                    item_name or "Mehmonxona mahsuloti",
                    quantity,
                    datetime.utcnow().strftime("%Y-%m-%d"),
                ),
            )
            order_id = cur.fetchone()["id"]
        conn.commit()
    return order_id


async def _run_client_bot():
    if not CLIENT_BOT_TOKEN:
        return
    bot = Bot(token=CLIENT_BOT_TOKEN)
    dp = Dispatcher()

    @dp.message(CommandStart())
    async def cmd_start(message: Message):
        await message.answer(
            "Assalomu alaykum! Buyurtma berish uchun mahsulot nomini yozing "
            "(masalan: <code>Eva SP * 50</code>).",
            parse_mode="HTML",
        )

    @dp.message(F.text)
    async def handle_order(message: Message):
        order_id = _save_bot_order(
            message.from_user.id,
            message.from_user.full_name,
            message.text,
        )
        await message.answer(f"Buyurtma #{order_id} qabul qilindi!")

    await dp.start_polling(bot, handle_signals=False)


async def _run_worker_bot():
    if not WORKER_BOT_TOKEN:
        return
    bot = Bot(token=WORKER_BOT_TOKEN)
    dp = Dispatcher()

    @dp.message(CommandStart())
    async def cmd_start(message: Message):
        await message.answer(
            "Bajaruvchi boti faol. Yangi buyurtmalarni ko'rish uchun /orders yozing."
        )

    @dp.message(F.text == "/orders")
    async def list_new_orders(message: Message):
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, client_name, item_name, quantity, status FROM orders WHERE status = 'new' ORDER BY id DESC LIMIT 15"
                )
                rows = cur.fetchall()
        if not rows:
            await message.answer("Hozircha yangi buyurtmalar yo'q.")
            return
        lines = [
            f"#{r['id']} — {r['item_name']} ({r['quantity']} dona) | {r['client_name']}"
            for r in rows
        ]
        await message.answer("\n".join(lines))

    await dp.start_polling(bot, handle_signals=False)


def _bot_thread_target(coro_factory):
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(coro_factory())
    except Exception as exc:
        app.logger.error("Bot polling xatosi: %s", exc)
    finally:
        loop.close()


def start_bots_once():
    global _bots_started
    if not RUN_BOTS:
        return
    with _bots_lock:
        if _bots_started:
            return
        if CLIENT_BOT_TOKEN:
            threading.Thread(
                target=_bot_thread_target, args=(_run_client_bot,), daemon=True
            ).start()
        if WORKER_BOT_TOKEN:
            threading.Thread(
                target=_bot_thread_target, args=(_run_worker_bot,), daemon=True
            ).start()
        _bots_started = True


try:
    init_db()
    start_bots_once()
except Exception as exc:
    app.logger.error("Startup xatosi: %s", exc)


if __name__ == "__main__":
    port = int(os.getenv("PORT", "10000"))
    app.run(host="0.0.0.0", port=port)
