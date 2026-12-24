import asyncio
import csv
import io
import os
import threading

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)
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
_worker_bot_ref = None
_bot_loop_ref = None


class OrderForm(StatesGroup):
    item_name = State()
    quantity = State()
    price = State()
    phone = State()
    comment = State()
    location = State()


def normalize_phone(phone: str) -> str:
    raw = (phone or "").strip()
    if raw.startswith("+tg_"):
        return raw
    digits = "".join(ch for ch in raw if ch.isdigit())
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


def _serialize_dt(val):
    if val is None:
        return ""
    if hasattr(val, "isoformat"):
        return val.isoformat(sep=" ", timespec="seconds")
    return str(val)


def init_db():
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id SERIAL PRIMARY KEY,
                    full_name TEXT NOT NULL DEFAULT 'Foydalanuvchi',
                    phone TEXT,
                    password_hash TEXT NOT NULL DEFAULT '',
                    role TEXT NOT NULL DEFAULT 'client',
                    tg_id BIGINT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                """
            )
            # Eski bazada ustunlar yetishmasa, avtomatik qo'shamiz
            cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS full_name TEXT NOT NULL DEFAULT 'Foydalanuvchi';")
            cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS phone TEXT;")
            cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS password_hash TEXT NOT NULL DEFAULT '';")
            cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS role TEXT NOT NULL DEFAULT 'client';")
            cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS tg_id BIGINT;")
            cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP;")
            cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_phone_unique_idx ON users (phone) WHERE phone IS NOT NULL;")

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS orders (
                    id SERIAL PRIMARY KEY,
                    code TEXT NOT NULL DEFAULT '',
                    client_name TEXT NOT NULL DEFAULT 'Mijoz',
                    client_phone TEXT NOT NULL DEFAULT '',
                    client_tg_id BIGINT,
                    worker_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                    items_text TEXT NOT NULL DEFAULT '',
                    total_price NUMERIC(14, 2) NOT NULL DEFAULT 0,
                    comment TEXT,
                    lat DOUBLE PRECISION,
                    lon DOUBLE PRECISION,
                    status TEXT NOT NULL DEFAULT 'NEW',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                """
            )
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS code TEXT NOT NULL DEFAULT '';")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS client_name TEXT NOT NULL DEFAULT 'Mijoz';")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS client_phone TEXT NOT NULL DEFAULT '';")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS client_tg_id BIGINT;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS worker_id INTEGER REFERENCES users(id) ON DELETE SET NULL;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS items_text TEXT NOT NULL DEFAULT '';")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS total_price NUMERIC(14, 2) NOT NULL DEFAULT 0;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS comment TEXT;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS lat DOUBLE PRECISION;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS lon DOUBLE PRECISION;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'NEW';")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP;")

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
                "SELECT id, full_name, phone, role, tg_id FROM users WHERE id = %s",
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
    if not user:
        return jsonify({"error": "Avtorizatsiya talab qilinadi"}), 401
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

    if not user or not user.get("password_hash") or not check_password_hash(user["password_hash"], password):
        return jsonify({"error": "Telefon yoki parol noto'g'ri"}), 401

    session["user_id"] = user["id"]
    return jsonify(
        {
            "user": {
                "id": user["id"],
                "full_name": user["full_name"],
                "phone": user["phone"],
                "role": user["role"],
                "tg_id": user["tg_id"],
            }
        }
    )


@app.post("/api/logout")
def api_logout():
    session.clear()
    return jsonify({"ok": True})


@app.get("/api/staff")
def api_staff_list():
    _, err = require_auth(["admin"])
    if err:
        return err
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, full_name, phone, role, tg_id, created_at FROM users ORDER BY id DESC"
            )
            rows = cur.fetchall()
    items = [
        {
            "id": r["id"],
            "full_name": r["full_name"],
            "phone": r["phone"],
            "role": r["role"],
            "tg_id": r["tg_id"],
            "created_at": _serialize_dt(r["created_at"]),
        }
        for r in rows
    ]
    return jsonify({"items": items})


@app.post("/api/staff")
def api_staff_create():
    _, err = require_auth(["admin"])
    if err:
        return err
    data = request.get_json(silent=True) or {}
    full_name = str(data.get("full_name", "")).strip()
    phone = normalize_phone(str(data.get("phone", "")))
    role = str(data.get("role", "worker")).strip()
    password = str(data.get("password", "")).strip()
    tg_raw = str(data.get("tg_id", "")).strip()
    tg_id = int(tg_raw) if tg_raw.isdigit() else None

    if role not in ("admin", "worker", "client"):
        role = "worker"
    if not full_name or not phone or len(password) < 4:
        return jsonify({"error": "Ism, telefon va kamida 4 belgili parol kiriting"}), 400

    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO users (full_name, phone, password_hash, role, tg_id)
                    VALUES (%s, %s, %s, %s, %s)
                    RETURNING id, full_name, phone, role, tg_id, created_at
                    """,
                    (full_name, phone, generate_password_hash(password), role, tg_id),
                )
                created = cur.fetchone()
            conn.commit()
    except psycopg.errors.UniqueViolation:
        return jsonify({"error": "Bu telefon raqam allaqachon mavjud"}), 409

    created["created_at"] = _serialize_dt(created["created_at"])
    return jsonify({"item": created}), 201


def _fetch_orders(user, date_from="", date_to="", status=""):
    sql = """
        SELECT o.id, o.code, o.client_name, o.client_phone, o.client_tg_id,
               o.worker_id, o.items_text, o.total_price, o.comment,
               o.lat, o.lon, o.status, o.created_at
        FROM orders o
        WHERE 1=1
    """
    params = []

    if user["role"] == "worker":
        sql += " AND (o.worker_id = %s OR o.status = 'NEW')"
        params.append(user["id"])
    elif user["role"] == "client":
        sql += " AND o.client_phone = %s"
        params.append(user["phone"])

    if status:
        sql += " AND o.status = %s"
        params.append(status)

    if date_from:
        sql += " AND o.created_at::date >= %s::date"
        params.append(date_from)

    if date_to:
        sql += " AND o.created_at::date <= %s::date"
        params.append(date_to)

    sql += " ORDER BY o.id DESC"

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()

    return [
        {
            "id": r["id"],
            "code": r["code"] or f"ORD-{r['id']:04d}",
            "client_name": r["client_name"],
            "client_phone": r["client_phone"],
            "client_tg_id": r["client_tg_id"],
            "worker_id": r["worker_id"],
            "items_text": r["items_text"],
            "total_price": float(r["total_price"] or 0),
            "comment": r["comment"] or "",
            "lat": r["lat"],
            "lon": r["lon"],
            "status": r["status"],
            "created_at": _serialize_dt(r["created_at"]),
        }
        for r in rows
    ]


@app.get("/api/orders")
def api_orders():
    user, err = require_auth(["admin", "worker", "client"])
    if err:
        return err

    items = _fetch_orders(
        user,
        date_from=(request.args.get("date_from") or "").strip(),
        date_to=(request.args.get("date_to") or "").strip(),
        status=(request.args.get("status") or "").strip(),
    )
    return jsonify({"items": items})


@app.get("/api/orders/export.csv")
def api_export_csv():
    user, err = require_auth(["admin", "worker"])
    if err:
        return err

    items = _fetch_orders(
        user,
        date_from=(request.args.get("date_from") or "").strip(),
        date_to=(request.args.get("date_to") or "").strip(),
        status=(request.args.get("status") or "").strip(),
    )

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        ["Kod", "Sana/Vaqt", "Holat", "Mijoz", "Telefon", "Mahsulotlar", "Summa", "Izoh"]
    )
    for o in items:
        writer.writerow(
            [
                o["code"],
                o["created_at"],
                o["status"],
                o["client_name"],
                o["client_phone"],
                o["items_text"],
                o["total_price"],
                o["comment"],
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


@app.get("/api/orders/export.xlsx")
def api_export_xlsx():
    user, err = require_auth(["admin", "worker"])
    if err:
        return err

    items = _fetch_orders(
        user,
        date_from=(request.args.get("date_from") or "").strip(),
        date_to=(request.args.get("date_to") or "").strip(),
        status=(request.args.get("status") or "").strip(),
    )

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Orders"
    ws.append(
        ["Kod", "Sana/Vaqt", "Holat", "Mijoz", "Telefon", "Mahsulotlar", "Summa", "Izoh"]
    )
    for o in items:
        ws.append(
            [
                o["code"],
                o["created_at"],
                o["status"],
                o["client_name"],
                o["client_phone"],
                o["items_text"],
                o["total_price"],
                o["comment"],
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


def _parse_price(raw: str) -> float:
    cleaned = "".join(ch for ch in (raw or "") if ch.isdigit() or ch == ".")
    if not cleaned:
        return 0.0
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def _notify_workers_sync(text: str):
    if not _worker_bot_ref or not _bot_loop_ref or _bot_loop_ref.is_closed():
        return
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT tg_id FROM users WHERE role IN ('worker', 'admin') AND tg_id IS NOT NULL")
                rows = cur.fetchall()
        tg_ids = [r["tg_id"] for r in rows if r["tg_id"]]
        if not tg_ids:
            return

        async def _send_all():
            for chat_id in tg_ids:
                try:
                    await _worker_bot_ref.send_message(chat_id, text)
                except Exception as exc:
                    app.logger.warning("Worker xabar yuborilmadi (%s): %s", chat_id, exc)

        asyncio.run_coroutine_threadsafe(_send_all(), _bot_loop_ref)
    except Exception as exc:
        app.logger.warning("Worker notify xatosi: %s", exc)


def _save_full_bot_order(data: dict) -> tuple[int, str]:
    tg_id = data["tg_id"]
    full_name = data.get("full_name") or "Mijoz"
    phone = normalize_phone(data.get("phone") or "") or f"+tg_{tg_id}"
    items_text = f"{data['item_name']} x {data['quantity']}"
    total_price = _parse_price(str(data.get("price") or "0"))
    comment = data.get("comment") or ""
    lat = data.get("lat")
    lon = data.get("lon")

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO orders (
                    code, client_name, client_phone, client_tg_id,
                    items_text, total_price, comment, lat, lon, status
                )
                VALUES ('', %s, %s, %s, %s, %s, %s, %s, %s, 'NEW')
                RETURNING id
                """,
                (full_name, phone, tg_id, items_text, total_price, comment, lat, lon),
            )
            order_id = cur.fetchone()["id"]
            code = f"ORD-{order_id:04d}"
            cur.execute("UPDATE orders SET code = %s WHERE id = %s", (code, order_id))
        conn.commit()

    _notify_workers_sync(
        f"Yangi buyurtma {code}!\n"
        f"Mijoz: {full_name} ({phone})\n"
        f"Mahsulot: {items_text}\n"
        f"Summa: {total_price:,.0f}\n"
        f"Izoh: {comment or '-'}"
    )
    return order_id, code


async def _run_client_bot():
    if not CLIENT_BOT_TOKEN:
        return
    bot = Bot(token=CLIENT_BOT_TOKEN)
    dp = Dispatcher()

    @dp.message(CommandStart())
    async def cmd_start(message: Message, state: FSMContext):
        await state.clear()
        await state.set_state(OrderForm.item_name)
        await message.answer(
            "Assalomu alaykum! Buyurtma berish uchun 1-savol:\n"
            "Qaysi mahsulot kerak? (masalan: Eva SP, Izalon, Baxmal)",
            reply_markup=ReplyKeyboardRemove(),
        )

    @dp.message(OrderForm.item_name, F.text)
    async def step_item(message: Message, state: FSMContext):
        await state.update_data(item_name=message.text.strip())
        await state.set_state(OrderForm.quantity)
        await message.answer("2-savol: Necha dona (yoki qancha) kerak?")

    @dp.message(OrderForm.quantity, F.text)
    async def step_qty(message: Message, state: FSMContext):
        await state.update_data(quantity=message.text.strip())
        await state.set_state(OrderForm.price)
        kb = ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text="Keyin kelishiladi")]],
            resize_keyboard=True,
            one_time_keyboard=True,
        )
        await message.answer("3-savol: Taxminiy summa (yoki 'Keyin kelishiladi').", reply_markup=kb)

    @dp.message(OrderForm.price, F.text)
    async def step_price(message: Message, state: FSMContext):
        txt = message.text.strip()
        price = 0.0 if txt == "Keyin kelishiladi" else _parse_price(txt)
        await state.update_data(price=price)
        await state.set_state(OrderForm.phone)
        kb = ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text="Raqamni yuborish", request_contact=True)]],
            resize_keyboard=True,
            one_time_keyboard=True,
        )
        await message.answer(
            "4-savol: Telefon raqamingizni yuboring (yoki tugmani bosing).",
            reply_markup=kb,
        )

    @dp.message(OrderForm.phone)
    async def step_phone(message: Message, state: FSMContext):
        phone = message.contact.phone_number if message.contact else (message.text or "").strip()
        await state.update_data(phone=phone)
        await state.set_state(OrderForm.comment)
        kb = ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text="Izohsiz davom etish")]],
            resize_keyboard=True,
            one_time_keyboard=True,
        )
        await message.answer(
            "5-savol: Sana, vaqt yoki qo'shimcha izoh yozing.",
            reply_markup=kb,
        )

    @dp.message(OrderForm.comment, F.text)
    async def step_comment(message: Message, state: FSMContext):
        txt = message.text.strip()
        comment = "" if txt == "Izohsiz davom etish" else txt
        await state.update_data(comment=comment)
        await state.set_state(OrderForm.location)
        kb = ReplyKeyboardMarkup(
            keyboard=[
                [KeyboardButton(text="Lokatsiyani yuborish", request_location=True)],
                [KeyboardButton(text="Lokatsiyasiz yuborish")],
            ],
            resize_keyboard=True,
            one_time_keyboard=True,
        )
        await message.answer(
            "6-savol: Yetkazib berish lokatsiyasini yuboring.",
            reply_markup=kb,
        )

    @dp.message(OrderForm.location)
    async def step_location(message: Message, state: FSMContext):
        lat = lon = None
        if message.location:
            lat = message.location.latitude
            lon = message.location.longitude

        data = await state.get_data()
        data.update(
            {
                "tg_id": message.from_user.id,
                "full_name": message.from_user.full_name,
                "lat": lat,
                "lon": lon,
            }
        )
        _, code = _save_full_bot_order(data)
        await state.clear()
        await message.answer(
            f"Rahmat! Buyurtmangiz qabul qilindi.\nKod: <b>{code}</b>",
            parse_mode="HTML",
            reply_markup=ReplyKeyboardRemove(),
        )

    @dp.message(F.text)
    async def fallback_start(message: Message, state: FSMContext):
        await state.set_state(OrderForm.quantity)
        await state.update_data(item_name=message.text.strip())
        await message.answer("2-savol: Necha dona (yoki qancha) kerak?")

    await dp.start_polling(bot, handle_signals=False)


async def _run_worker_bot():
    global _worker_bot_ref, _bot_loop_ref
    if not WORKER_BOT_TOKEN:
        return
    bot = Bot(token=WORKER_BOT_TOKEN)
    _worker_bot_ref = bot
    _bot_loop_ref = asyncio.get_running_loop()
    dp = Dispatcher()

    @dp.message(CommandStart())
    async def cmd_start(message: Message):
        tg_id = message.from_user.id
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE users SET tg_id = %s WHERE tg_id = %s",
                    (tg_id, tg_id),
                )
            conn.commit()
        await message.answer(
            f"Bajaruvchi boti faol. Sizning TG ID: <code>{tg_id}</code>\n"
            "Yangi buyurtmalar uchun /orders yozing.",
            parse_mode="HTML",
        )

    @dp.message(F.text == "/orders")
    async def list_new_orders(message: Message):
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT code, client_name, items_text, total_price, status FROM orders WHERE status = 'NEW' ORDER BY id DESC LIMIT 15"
                )
                rows = cur.fetchall()
        if not rows:
            await message.answer("Hozircha yangi buyurtmalar yo'q.")
            return
        lines = [
            f"{r['code']} — {r['items_text']} ({float(r['total_price'] or 0):,.0f}) | {r['client_name']}"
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
        if WORKER_BOT_TOKEN:
            threading.Thread(
                target=_bot_thread_target, args=(_run_worker_bot,), daemon=True
            ).start()
        if CLIENT_BOT_TOKEN:
            threading.Thread(
                target=_bot_thread_target, args=(_run_client_bot,), daemon=True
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
