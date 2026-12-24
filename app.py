import asyncio
import csv
import io
import os
import random
import threading
from datetime import datetime
from functools import wraps
from pathlib import Path
from typing import Optional

import openpyxl
import psycopg
from psycopg.rows import dict_row
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup,
    KeyboardButton, Message, ReplyKeyboardMarkup,
)
from flask import Flask, jsonify, request, send_file, send_from_directory, session
from werkzeug.security import check_password_hash, generate_password_hash

BASE_DIR = Path(__file__).resolve().parent
DATABASE_URL = os.getenv("DATABASE_URL", "")
SECRET_KEY = os.getenv("FLASK_SECRET_KEY", "change-this-secret")
BOOTSTRAP_ADMIN_PHONE = os.getenv("ADMIN_PHONE", "")
BOOTSTRAP_ADMIN_PASS = os.getenv("ADMIN_PASSWORD", "")
CLIENT_TOKEN = os.getenv("CLIENT_BOT_TOKEN", "")
WORKER_TOKEN = os.getenv("WORKER_BOT_TOKEN", "")
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()}
RUN_BOTS = os.getenv("RUN_BOTS", "1") == "1"

if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL majburiy.")

PRODUCTS = {
    1: {"name": "Klassik To‘plam", "price": 120_000, "upsell": 2},
    2: {"name": "Qo‘shimcha Modul", "price": 45_000, "upsell": 3},
    3: {"name": "VIP Qadoq + Tez Yetkazish", "price": 30_000, "upsell": None},
}

app = Flask(__name__)
app.secret_key = SECRET_KEY
db = psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=True)


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def init_db():
    db.execute("""
        CREATE TABLE IF NOT EXISTS users (
            tg_id BIGINT PRIMARY KEY, full_name TEXT, phone TEXT,
            last_lat DOUBLE PRECISION, last_lon DOUBLE PRECISION,
            orders_count INT DEFAULT 0, total_spent BIGINT DEFAULT 0, updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS orders (
            id SERIAL PRIMARY KEY, code TEXT UNIQUE, client_id BIGINT, worker_id BIGINT,
            items_text TEXT, total_price BIGINT, comment TEXT,
            lat DOUBLE PRECISION, lon DOUBLE PRECISION, status TEXT DEFAULT 'NEW', created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS relay_messages (
            id SERIAL PRIMARY KEY, order_code TEXT, sender_role TEXT,
            sender_id BIGINT, text TEXT, created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS staff_accounts (
            id SERIAL PRIMARY KEY, full_name TEXT NOT NULL, phone TEXT UNIQUE NOT NULL,
            role TEXT NOT NULL CHECK (role IN ('admin', 'worker', 'client')),
            password_hash TEXT NOT NULL, tg_id BIGINT, is_active BOOLEAN DEFAULT TRUE, created_at TEXT
        );
    """)
    if BOOTSTRAP_ADMIN_PHONE and BOOTSTRAP_ADMIN_PASS:
        if not db.execute("SELECT 1 FROM staff_accounts WHERE phone = %s", (BOOTSTRAP_ADMIN_PHONE,)).fetchone():
            db.execute(
                "INSERT INTO staff_accounts (full_name, phone, role, password_hash, created_at) VALUES (%s,%s,'admin',%s,%s)",
                ("Bosh Admin", BOOTSTRAP_ADMIN_PHONE, generate_password_hash(BOOTSTRAP_ADMIN_PASS), now_str()),
            )


init_db()


def login_required(roles=None):
    def dec(fn):
        @wraps(fn)
        def wrap(*args, **kwargs):
            u = session.get("user")
            if not u:
                return jsonify({"error": "Unauthorized"}), 401
            if roles and u.get("role") not in roles:
                return jsonify({"error": "Forbidden"}), 403
            return fn(*args, **kwargs)
        return wrap
    return dec


@app.get("/")
def root():
    return send_from_directory(BASE_DIR, "index.html")


@app.post("/api/login")
def api_login():
    d = request.get_json(force=True)
    phone = (d.get("phone") or "").strip()
    acc = db.execute("SELECT * FROM staff_accounts WHERE phone = %s AND is_active = TRUE", (phone,)).fetchone()
    if not acc or not check_password_hash(acc["password_hash"], d.get("password") or ""):
        return jsonify({"error": "Telefon yoki parol noto‘g‘ri"}), 401
    session["user"] = {"id": acc["id"], "full_name": acc["full_name"], "phone": acc["phone"], "role": acc["role"], "tg_id": acc["tg_id"]}
    return jsonify({"ok": True, "user": session["user"]})


@app.post("/api/logout")
def api_logout():
    session.clear()
    return jsonify({"ok": True})


@app.get("/api/me")
def api_me():
    if "user" not in session:
        return jsonify({"authenticated": False}), 401
    return jsonify({"authenticated": True, "user": session["user"]})


@app.get("/api/staff")
@login_required(roles={"admin"})
def list_staff():
    rows = db.execute("SELECT id, full_name, phone, role, tg_id, is_active, created_at FROM staff_accounts ORDER BY id DESC").fetchall()
    return jsonify({"items": rows})


@app.post("/api/staff")
@login_required(roles={"admin"})
def create_staff():
    d = request.get_json(force=True)
    full_name = (d.get("full_name") or "").strip()
    phone = (d.get("phone") or "").strip()
    role = (d.get("role") or "worker").strip()
    password = (d.get("password") or "").strip()
    tg_val = int(d["tg_id"]) if str(d.get("tg_id") or "").strip().isdigit() else None
    if role not in {"admin", "worker", "client"} or not full_name or not phone or len(password) < 4:
        return jsonify({"error": "Ma'lumotlarni to‘liq kiriting"}), 400
    try:
        row = db.execute(
            "INSERT INTO staff_accounts (full_name, phone, role, password_hash, tg_id, created_at) VALUES (%s,%s,%s,%s,%s,%s) RETURNING id, full_name, phone, role, tg_id, is_active, created_at",
            (full_name, phone, role, generate_password_hash(password), tg_val, now_str()),
        ).fetchone()
        return jsonify({"ok": True, "item": row})
    except psycopg.errors.UniqueViolation:
        return jsonify({"error": "Telefon raqam band"}), 409


@app.get("/api/orders")
@login_required(roles={"admin", "worker", "client"})
def list_orders():
    df, dt, st = (request.args.get("date_from") or "").strip(), (request.args.get("date_to") or "").strip(), (request.args.get("status") or "").strip()
    u = session["user"]
    clauses, params = [], []
    if df: clauses.append("o.created_at >= %s"); params.append(f"{df} 00:00:00")
    if dt: clauses.append("o.created_at <= %s"); params.append(f"{dt} 23:59:59")
    if st: clauses.append("o.status = %s"); params.append(st)
    if u["role"] == "worker" and u.get("tg_id"): clauses.append("(o.worker_id = %s OR o.status = 'NEW')"); params.append(u["tg_id"])
    elif u["role"] == "client" and u.get("tg_id"): clauses.append("o.client_id = %s"); params.append(u["tg_id"])
    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = db.execute(
        f"""SELECT o.id, o.code, o.client_id, o.worker_id, o.items_text, o.total_price, o.comment, o.lat, o.lon, o.status, o.created_at,
                   u.full_name AS client_name, u.phone AS client_phone
            FROM orders o LEFT JOIN users u ON u.tg_id = o.client_id {where_sql} ORDER BY o.created_at DESC, o.id DESC""",
        params,
    ).fetchall()
    return jsonify({"items": rows})


@app.get("/api/orders/export.xlsx")
@login_required(roles={"admin", "worker"})
def export_xlsx():
    df, dt = (request.args.get("date_from") or "").strip(), (request.args.get("date_to") or "").strip()
    clauses, params = [], []
    if df: clauses.append("o.created_at >= %s"); params.append(f"{df} 00:00:00")
    if dt: clauses.append("o.created_at <= %s"); params.append(f"{dt} 23:59:59")
    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = db.execute(
        f"""SELECT o.code, o.created_at, o.status, u.full_name, u.phone, o.items_text, o.total_price, o.comment, o.lat, o.lon, o.worker_id
            FROM orders o LEFT JOIN users u ON u.tg_id = o.client_id {where_sql} ORDER BY o.created_at DESC""",
        params,
    ).fetchall()
    wb = openpyxl.Workbook(); ws = wb.active; ws.title = "Buyurtmalar"
    ws.append(["Kod", "Sana/Vaqt", "Holat", "Mijoz", "Telefon", "Mahsulotlar", "Summa", "Izoh", "Lat", "Lon", "Worker TG ID"])
    for r in rows:
        ws.append([r["code"], r["created_at"], r["status"], r["full_name"] or "", r["phone"] or "", r["items_text"], r["total_price"], r["comment"] or "", r["lat"], r["lon"], r["worker_id"]])
    buf = io.BytesIO(); wb.save(buf); buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=f"buyurtmalar_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.get("/api/orders/export.csv")
@login_required(roles={"admin", "worker"})
def export_csv():
    rows = db.execute("SELECT o.code, o.created_at, o.status, u.full_name, u.phone, o.items_text, o.total_price, o.comment FROM orders o LEFT JOIN users u ON u.tg_id = o.client_id ORDER BY o.created_at DESC").fetchall()
    sio = io.StringIO(); w = csv.writer(sio)
    w.writerow(["Kod", "Sana/Vaqt", "Holat", "Mijoz", "Telefon", "Mahsulotlar", "Summa", "Izoh"])
    for r in rows:
        w.writerow([r["code"], r["created_at"], r["status"], r["full_name"] or "", r["phone"] or "", r["items_text"], r["total_price"], r["comment"] or ""])
    return send_file(io.BytesIO(sio.getvalue().encode("utf-8-sig")), as_attachment=True, download_name="buyurtmalar.csv", mimetype="text/csv")


# ================= BOTS =================
class ClientStates(StatesGroup):
    waiting_phone = State(); waiting_location = State(); waiting_comment = State(); relay_chat = State()

class WorkerStates(StatesGroup):
    relay_chat = State()


def gen_order_code() -> str:
    while True:
        code = f"ORD-{random.randint(1000, 9999)}"
        if not db.execute("SELECT 1 FROM orders WHERE code = %s", (code,)).fetchone():
            return code


def upsert_user(tg_id: int, full_name: str = "", phone: Optional[str] = None, lat: Optional[float] = None, lon: Optional[float] = None):
    db.execute(
        """INSERT INTO users (tg_id, full_name, phone, last_lat, last_lon, updated_at) VALUES (%s,%s,%s,%s,%s,%s)
           ON CONFLICT (tg_id) DO UPDATE SET
             full_name = COALESCE(NULLIF(EXCLUDED.full_name, ''), users.full_name),
             phone = COALESCE(EXCLUDED.phone, users.phone),
             last_lat = COALESCE(EXCLUDED.last_lat, users.last_lat),
             last_lon = COALESCE(EXCLUDED.last_lon, users.last_lon),
             updated_at = EXCLUDED.updated_at""",
        (tg_id, full_name, phone, lat, lon, now_str()),
    )


def start_bots_background():
    if not RUN_BOTS or not CLIENT_TOKEN or not WORKER_TOKEN:
        return

    def runner():
        async def _run():
            c_bot, w_bot = Bot(CLIENT_TOKEN), Bot(WORKER_TOKEN)
            c_dp, w_dp = Dispatcher(), Dispatcher()
            c_kb = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="🛍 Katalog"), KeyboardButton(text="📦 Buyurtmalarim")], [KeyboardButton(text="💬 Yopiq chat")]], resize_keyboard=True)
            w_kb = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="📥 Yangi"), KeyboardButton(text="🚚 Ishlarim")]], resize_keyboard=True)

            @c_dp.message(CommandStart())
            async def cs(m: Message, state: FSMContext):
                await state.clear(); upsert_user(m.from_user.id, m.from_user.full_name)
                await m.answer("Katalog va yopiq chat boti.", reply_markup=c_kb)

            @c_dp.message(F.text == "🛍 Katalog")
            async def cc(m: Message):
                rows = [[InlineKeyboardButton(text=f"{p['name']} — {p['price']:,}", callback_data=f"buy:{pid}")] for pid, p in PRODUCTS.items()]
                await m.answer("Tanlang:", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))

            @c_dp.callback_query(F.data.startswith("buy:"))
            async def cb(cq: CallbackQuery, state: FSMContext):
                pid = int(cq.data.split(":")[1]); prod = PRODUCTS[pid]
                await state.update_data(cart=[pid], total=prod["price"])
                kb = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="📱 Telefon", request_contact=True)]], resize_keyboard=True, one_time_keyboard=True)
                await state.set_state(ClientStates.waiting_phone)
                await cq.message.answer(f"<b>{prod['name']}</b>. Telefon yuboring:", parse_mode="HTML", reply_markup=kb); await cq.answer()

            @c_dp.message(ClientStates.waiting_phone, F.contact)
            async def cp(m: Message, state: FSMContext):
                upsert_user(m.from_user.id, m.from_user.full_name, phone=m.contact.phone_number)
                kb = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="📍 Lokatsiya", request_location=True)]], resize_keyboard=True, one_time_keyboard=True)
                await state.set_state(ClientStates.waiting_location); await m.answer("Lokatsiya yuboring:", reply_markup=kb)

            @c_dp.message(ClientStates.waiting_location, F.location)
            async def cl(m: Message, state: FSMContext):
                upsert_user(m.from_user.id, m.from_user.full_name, lat=m.location.latitude, lon=m.location.longitude)
                await state.update_data(lat=m.location.latitude, lon=m.location.longitude)
                await state.set_state(ClientStates.waiting_comment); await m.answer("Izoh yozing (yoki '-'):", reply_markup=c_kb)

            @c_dp.message(ClientStates.waiting_comment)
            async def ccm(m: Message, state: FSMContext):
                d = await state.get_data(); code = gen_order_code()
                items = ", ".join(PRODUCTS[i]["name"] for i in d.get("cart", []))
                total = d.get("total", 0); comment = "" if m.text.strip() == "-" else m.text.strip()
                db.execute("INSERT INTO orders (code,client_id,items_text,total_price,comment,lat,lon,status,created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,'NEW',%s)",
                           (code, m.from_user.id, items, total, comment, d.get("lat"), d.get("lon"), now_str()))
                db.execute("UPDATE users SET orders_count=orders_count+1, total_spent=total_spent+%s WHERE tg_id=%s", (total, m.from_user.id))
                await state.clear()
                await m.answer(f"✅ Kod: <b>{code}</b> ({total:,})", parse_mode="HTML")
                for aid in ADMIN_IDS:
                    try:
                        await w_bot.send_message(aid, f"🆕 <b>{code}</b> — {items} ({total:,})\nIzoh: {comment or '-'}", parse_mode="HTML",
                                               reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✅ Qabul", callback_data=f"acc:{code}")]]))
                    except Exception: pass

            @c_dp.message(F.text == "📦 Buyurtmalarim")
            async def co(m: Message):
                rows = db.execute("SELECT code, status, total_price FROM orders WHERE client_id=%s ORDER BY id DESC LIMIT 10", (m.from_user.id,)).fetchall()
                await m.answer("\n".join(f"• {r['code']} — {r['status']} — {r['total_price']:,}" for r in rows) or "Yo‘q")

            @c_dp.message(F.text == "💬 Yopiq chat")
            async def cr(m: Message, state: FSMContext):
                r = db.execute("SELECT code FROM orders WHERE client_id=%s AND worker_id IS NOT NULL AND status!='DONE' ORDER BY id DESC LIMIT 1", (m.from_user.id,)).fetchone()
                if not r: await m.answer("Faol chat yo‘q."); return
                await state.set_state(ClientStates.relay_chat); await state.update_data(code=r["code"])
                await m.answer(f"🔒 {r['code']} (/exit — chiqish)")

            @c_dp.message(ClientStates.relay_chat)
            async def crs(m: Message, state: FSMContext):
                if m.text == "/exit": await state.clear(); await m.answer("Chiqildi.", reply_markup=c_kb); return
                code = (await state.get_data()).get("code")
                o = db.execute("SELECT worker_id FROM orders WHERE code=%s AND client_id=%s", (code, m.from_user.id)).fetchone()
                if o and o["worker_id"]:
                    db.execute("INSERT INTO relay_messages (order_code,sender_role,sender_id,text,created_at) VALUES (%s,'client',%s,%s,%s)", (code, m.from_user.id, m.text, now_str()))
                    await w_bot.send_message(o["worker_id"], f"🔒 [{code}] Mijoz: {m.text}"); await m.answer("Yuborildi.")

            @w_dp.message(CommandStart())
            async def ws(m: Message, state: FSMContext):
                await state.clear(); await m.answer("Bajaruvchi paneli.", reply_markup=w_kb)

            @w_dp.message(F.text == "📥 Yangi")
            async def wn(m: Message):
                rows = db.execute("SELECT code, items_text, total_price FROM orders WHERE status='NEW' ORDER BY id DESC LIMIT 10").fetchall()
                for r in rows:
                    await m.answer(f"{r['code']} — {r['items_text']} ({r['total_price']:,})",
                                   reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✅ Qabul", callback_data=f"acc:{r['code']}")]]))

            @w_dp.callback_query(F.data.startswith("acc:"))
            async def wa(cq: CallbackQuery):
                code = cq.data.split(":")[1]
                o = db.execute("SELECT client_id, status FROM orders WHERE code=%s", (code,)).fetchone()
                if not o or o["status"] != "NEW": await cq.answer("Olingan.", show_alert=True); return
                db.execute("UPDATE orders SET worker_id=%s, status='ACCEPTED' WHERE code=%s", (cq.from_user.id, code))
                await cq.message.edit_text(f"✅ {code} biriktirildi.")
                await c_bot.send_message(o["client_id"], f"🚚 {code} qabul qilindi."); await cq.answer()

            @w_dp.message(F.text == "🚚 Ishlarim")
            async def wm(m: Message):
                rows = db.execute("SELECT code, status FROM orders WHERE worker_id=%s AND status!='DONE' ORDER BY id DESC LIMIT 10", (m.from_user.id,)).fetchall()
                for r in rows:
                    await m.answer(f"{r['code']} — {r['status']}", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(text="💬 Chat", callback_data=f"wchat:{r['code']}"),
                        InlineKeyboardButton(text="🏁 Yakun", callback_data=f"done:{r['code']}"),
                    ]]))

            @w_dp.callback_query(F.data.startswith("done:"))
            async def wd(cq: CallbackQuery):
                code = cq.data.split(":")[1]
                o = db.execute("SELECT client_id FROM orders WHERE code=%s", (code,)).fetchone()
                db.execute("UPDATE orders SET status='DONE' WHERE code=%s", (code,))
                await cq.message.edit_text(f"🏁 {code} yakunlandi.")
                if o: await c_bot.send_message(o["client_id"], f"✅ {code} yakunlandi.")
                await cq.answer()

            @w_dp.callback_query(F.data.startswith("wchat:"))
            async def wcp(cq: CallbackQuery, state: FSMContext):
                code = cq.data.split(":")[1]
                await state.set_state(WorkerStates.relay_chat); await state.update_data(code=code)
                await cq.message.answer(f"🔒 {code} (/exit — chiqish)"); await cq.answer()

            @w_dp.message(WorkerStates.relay_chat)
            async def wcs(m: Message, state: FSMContext):
                if m.text == "/exit": await state.clear(); await m.answer("Chiqildi.", reply_markup=w_kb); return
                code = (await state.get_data()).get("code")
                o = db.execute("SELECT client_id FROM orders WHERE code=%s AND worker_id=%s", (code, m.from_user.id)).fetchone()
                if o:
                    db.execute("INSERT INTO relay_messages (order_code,sender_role,sender_id,text,created_at) VALUES (%s,'worker',%s,%s,%s)", (code, m.from_user.id, m.text, now_str()))
                    await c_bot.send_message(o["client_id"], f"🔒 [{code}] Bajaruvchi: {m.text}"); await m.answer("Yuborildi.")

            await asyncio.gather(c_dp.start_polling(c_bot), w_dp.start_polling(w_bot))

        asyncio.run(_run())

    threading.Thread(target=runner, daemon=True).start()


start_bots_background()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")))
