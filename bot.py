# bot.py — BLESS TEST: бот + веб-сервер (сайт и приём фото) в одном файле
# Python 3.10+, установка: pip install -U aiogram aiohttp-socks

import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import re
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl

from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramBadRequest, TelegramForbiddenError,
    TelegramNetworkError, TelegramUnauthorizedError,
)
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message, CallbackQuery, ErrorEvent,
    InlineKeyboardMarkup, InlineKeyboardButton,
    ReplyKeyboardMarkup, KeyboardButton, WebAppInfo, FSInputFile,
)

if sys.platform == "win32":
    for _s in (sys.stdout, sys.stderr):
        try:
            _s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

# ============================================================
#  КОНФИГ
# ============================================================
BOT_TOKEN  = os.getenv("BOT_TOKEN", "9078784944:AAEkwwvxHk17YL4KimQiA_uEqC43v87gFS8").strip()
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://whg130550.samp.date/index.html").strip()  # бот сам раздаёт сайт
PROXY      = ""          # если Telegram заблокирован: "socks5://127.0.0.1:10808" и т.п.
ADMIN_IDS  = [6309656889, 8471049849]

HTTP_HOST  = "0.0.0.0"
HTTP_PORT  = 8080
DEV_MODE   = False       # True — только для локального теста без Telegram (НЕ на сервере!)
MAX_PHOTO_MB = 10

BASE_DIR   = Path(__file__).parent
DB_PATH    = BASE_DIR / "orders.db"
SITE_DIR   = BASE_DIR / "site"      # сюда положить index.html и картинки
UPLOAD_DIR = BASE_DIR / "uploads"   # скриншоты (создастся сам)

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s")
log = logging.getLogger(__name__)


def check_config():
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", BOT_TOKEN):
        raise SystemExit("❌ BOT_TOKEN не задан! Вставьте токен от @BotFather.")
    if PROXY.startswith("socks"):
        try:
            import aiohttp_socks  # noqa
        except ImportError:
            raise SystemExit("❌ Для socks5-прокси: pip install aiohttp-socks")
    if "ваш-домен" in WEBAPP_URL:
        log.warning("⚠️ WEBAPP_URL — заглушка! Укажите реальный https-адрес.")
    SITE_DIR.mkdir(exist_ok=True)
    UPLOAD_DIR.mkdir(exist_ok=True)
    if not (SITE_DIR / "index.html").exists():
        log.warning("⚠️ Нет файла site/index.html — сайт не откроется!")


# ============================================================
#  БАЗА ДАННЫХ
# ============================================================
def get_conn():
    return sqlite3.connect(DB_PATH)


def _row(r):
    return {"id": r[0], "user_id": r[1], "username": r[2], "type": r[3],
            "data": r[4], "photo_id": r[5], "status": r[6], "created_at": r[7]}


def init_db():
    conn = get_conn(); c = conn.cursor()
    c.execute("""CREATE TABLE IF NOT EXISTS orders (
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, username TEXT,
        type TEXT, data TEXT, photo_id TEXT, status TEXT DEFAULT 'pending', created_at TEXT)""")
    conn.commit(); conn.close()
    log.info("База данных: %s", DB_PATH)


def add_order(user_id, username, order_type, data, photo_id=None):
    conn = get_conn(); c = conn.cursor()
    c.execute("INSERT INTO orders (user_id,username,type,data,photo_id,created_at) VALUES (?,?,?,?,?,?)",
              (user_id, username, order_type, json.dumps(data, ensure_ascii=False),
               photo_id, datetime.now().isoformat()))
    conn.commit(); oid = c.lastrowid; conn.close()
    return oid


def get_order(order_id):
    conn = get_conn(); c = conn.cursor()
    c.execute("SELECT * FROM orders WHERE id=?", (order_id,))
    r = c.fetchone(); conn.close()
    return _row(r) if r else None


def update_order_status(order_id, status):
    conn = get_conn(); c = conn.cursor()
    c.execute("UPDATE orders SET status=? WHERE id=?", (status, order_id))
    conn.commit(); conn.close()


def update_order_data(order_id, data):
    conn = get_conn(); c = conn.cursor()
    c.execute("UPDATE orders SET data=? WHERE id=?", (json.dumps(data, ensure_ascii=False), order_id))
    conn.commit(); conn.close()


def attach_photo(order_id, file_id):
    conn = get_conn(); c = conn.cursor()
    c.execute("UPDATE orders SET photo_id=?, status='pending' WHERE id=? AND status='waiting_photo'",
              (file_id, order_id))
    conn.commit(); ok = c.rowcount > 0; conn.close()
    return ok


def reject_order(order_id, reason):
    order = get_order(order_id)
    data = json.loads(order["data"]); data["reject_reason"] = reason
    update_order_data(order_id, data)
    update_order_status(order_id, "rejected")


def get_latest_waiting_order(user_id):
    conn = get_conn(); c = conn.cursor()
    c.execute("SELECT * FROM orders WHERE user_id=? AND status='waiting_photo' ORDER BY id DESC LIMIT 1",
              (user_id,))
    r = c.fetchone(); conn.close()
    return _row(r) if r else None


def get_user_orders(user_id):
    conn = get_conn(); c = conn.cursor()
    c.execute("SELECT * FROM orders WHERE user_id=? ORDER BY id DESC", (user_id,))
    rows = c.fetchall(); conn.close()
    return [_row(r) for r in rows]


# ============================================================
#  ВСПОМОГАТЕЛЬНОЕ
# ============================================================
def esc(v):
    return "—" if v is None or v == "" else html.escape(str(v))


STATUS_META = {
    "waiting_photo": ("📷", "ожидает скриншот"), "pending": ("⏳", "на проверке"),
    "checking": ("🔎", "проверяется админом"), "delivered": ("✅", "выдано"),
    "rejected": ("❌", "отказ"), "rejected_no_check": ("❌", "отклонена без проверки"),
}
OPEN_STATUSES = {"pending", "checking"}

check_config()
session = AiohttpSession(proxy=PROXY) if PROXY else AiohttpSession()
bot = Bot(token=BOT_TOKEN, session=session)
dp = Dispatcher(storage=MemoryStorage())
router = Router()
dp.include_router(router)


class OrderFSM(StatesGroup):
    waiting_photo = State()
    waiting_reason = State()


def main_menu_kb():
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="🛒 Открыть магазин BLESS TEST",
                                  web_app=WebAppInfo(url=WEBAPP_URL))]],
        resize_keyboard=True, input_field_placeholder="Нажмите, чтобы открыть магазин")


def back_to_menu_kb():
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="🛒 Открыть магазин", web_app=WebAppInfo(url=WEBAPP_URL))],
                  [KeyboardButton(text="📋 Мои заказы")]], resize_keyboard=True)


def confirm_kb(oid):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Да, проверить", callback_data=f"confirm_yes_{oid}"),
        InlineKeyboardButton(text="❌ Нет, отклонить", callback_data=f"confirm_no_{oid}")]])


def decision_kb(oid):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="📦 Выдано", callback_data=f"deliver_{oid}"),
        InlineKeyboardButton(text="🚫 Отказ", callback_data=f"reject_{oid}")]])


def cancel_reject_kb(oid):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="⏹ Отменить отказ", callback_data=f"cancel_reject_{oid}")]])


def extract_image_file_id(message):
    if message.photo:
        return message.photo[-1].file_id
    if message.document:
        mime = (message.document.mime_type or "").lower()
        name = (message.document.file_name or "").lower()
        if mime.startswith("image/") or name.endswith((".png", ".jpg", ".jpeg", ".webp")):
            return message.document.file_id
    return None


async def send_order_message(chat_id, text, kb, photo_id=None, photo_path=None):
    """Фото: либо file_id (из чата), либо путь к файлу (с сайта)."""
    if photo_path:
        await bot.send_photo(chat_id, photo=FSInputFile(photo_path), caption=text,
                             reply_markup=kb, parse_mode=ParseMode.HTML)
        return
    if photo_id:
        try:
            await bot.send_photo(chat_id, photo=photo_id, caption=text,
                                 reply_markup=kb, parse_mode=ParseMode.HTML)
            return
        except TelegramBadRequest:
            await bot.send_document(chat_id, document=photo_id, caption=text,
                                    reply_markup=kb, parse_mode=ParseMode.HTML)
            return
    await bot.send_message(chat_id, text, reply_markup=kb, parse_mode=ParseMode.HTML)


async def edit_admin_message(msg, text, kb=None):
    try:
        if msg.photo or msg.document:
            await msg.edit_caption(caption=text, reply_markup=kb, parse_mode=ParseMode.HTML)
        else:
            await msg.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
    except TelegramBadRequest as e:
        if "message is not modified" in str(e):
            return
        await msg.answer(text, reply_markup=kb, parse_mode=ParseMode.HTML)


def order_photo(order):
    """(photo_id, photo_path) для заказа — из чата или с сайта."""
    if order.get("photo_id"):
        return order["photo_id"], None
    p = json.loads(order["data"]).get("photo_path")
    if p and (UPLOAD_DIR / p).exists():
        return None, str(UPLOAD_DIR / p)
    return None, None


async def notify_admins(order_id, order, photo_id=None, photo_path=None):
    nickname, server = esc(order.get("nick")), esc(order.get("server"))
    if order.get("type") == "admin":
        text = (f"🛒 <b>Новая заявка #{order_id}</b>\n\n"
                f"👤 Ник: <code>{nickname}</code>\n🌐 Сервер: {server}\n"
                f"🔑 Услуга: <b>Админка {esc(order.get('level','?'))} уровня</b>\n"
                f"💰 Сумма: <b>{esc(order.get('price',0))} ₽</b>\n"
                f"💳 Перевод от: {esc(order.get('from'))}\n\nПроверить оплату?")
    else:
        text = (f"🛒 <b>Новая заявка #{order_id}</b>\n\n"
                f"👤 Ник: <code>{nickname}</code>\n📛 Имя: {esc(order.get('realname'))}\n"
                f"🌐 Сервер: {server}\n🚗 ТС: <b>{esc(order.get('carName'))}</b>\n"
                f"💰 Сумма: <b>{esc(order.get('price',199))} ₽</b>\n\nПроверить оплату?")
    kb = confirm_kb(order_id)
    sent = 0
    for aid in ADMIN_IDS:
        try:
            await send_order_message(aid, text, kb, photo_id, photo_path)
            sent += 1
            log.info("Заявка #%d отправлена админу %d", order_id, aid)
        except TelegramForbiddenError:
            log.warning("⚠️ Админ %d не нажал /start — бот не может ему писать!", aid)
        except Exception as e:
            log.error("Ошибка отправки админу %d: %s", aid, e)
    return sent


async def finalize_order_with_photo(message, state, order_id, file_id):
    if not attach_photo(order_id, file_id):
        await state.clear()
        return await message.answer(f"ℹ️ Заявка #{order_id} уже отправлена или обработана.",
                                    reply_markup=main_menu_kb())
    order = get_order(order_id)
    sent = await notify_admins(order_id, json.loads(order["data"]), photo_id=file_id)
    if sent:
        await message.answer(f"📎 Скриншот получен. Заявка <b>#{order_id}</b> отправлена администратору.",
                             reply_markup=main_menu_kb(), parse_mode=ParseMode.HTML)
    else:
        await message.answer("⚠️ Скриншот сохранён, но админы недоступны (должны нажать /start).",
                             reply_markup=main_menu_kb())
    await state.clear()


# ============================================================
#  КОМАНДЫ
# ============================================================
@router.message(Command("start"))
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "👋 <b>Добро пожаловать в BLESS TEST!</b>\n\n"
        "Нажмите кнопку ниже, откройте магазин, заполните анкету и загрузите скриншот оплаты — "
        "заявка сразу уйдёт администратору.",
        reply_markup=main_menu_kb(), parse_mode=ParseMode.HTML)


@router.message(Command("help"))
async def cmd_help(message: Message):
    await message.answer(
        "📖 <b>Как это работает:</b>\n\n"
        "1️⃣ Откройте магазин кнопкой ниже\n2️⃣ Выберите товар\n"
        "3️⃣ Заполните анкету, оплатите и загрузите скриншот\n"
        "4️⃣ Нажмите «Отправить» — заявка уйдёт админу\n5️⃣ Ответ придёт сюда, в чат\n\n"
        "/start — меню\n/orders — мои заказы\n/cancel — отмена",
        reply_markup=main_menu_kb(), parse_mode=ParseMode.HTML)


@router.message(Command("orders"))
async def cmd_orders(message: Message):
    orders = get_user_orders(message.from_user.id)
    if not orders:
        return await message.answer("📭 У вас пока нет заказов.", reply_markup=main_menu_kb())
    text = f"📋 <b>Ваши заказы ({len(orders)}):</b>\n\n"
    for o in orders[:15]:
        emoji, label = STATUS_META.get(o["status"], ("❓", o["status"]))
        data = json.loads(o["data"])
        item = f"Админка {data.get('level','?')} ур." if o["type"] == "admin" else data.get("carName", "ТС")
        text += f"{emoji} <b>#{o['id']}</b> — {esc(item)} — {label}\n"
    if len(orders) > 15:
        text += f"\n…и ещё {len(orders)-15}"
    await message.answer(text, reply_markup=main_menu_kb(), parse_mode=ParseMode.HTML)


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("⏹ Текущее действие отменено.", reply_markup=main_menu_kb())


@router.message(Command("admins"))
async def cmd_admins(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        return
    await message.answer("👥 <b>Администраторы:</b>\n\n" +
                         "\n".join(f"• <code>{a}</code>" for a in ADMIN_IDS),
                         parse_mode=ParseMode.HTML)


@router.message(Command("stats"))
async def cmd_stats(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        return await message.answer("⛔ Нет прав.")
    conn = get_conn(); c = conn.cursor()
    c.execute("SELECT status, COUNT(*) FROM orders GROUP BY status")
    rows = c.fetchall()
    c.execute("SELECT COUNT(*) FROM orders"); total = c.fetchone()[0]
    conn.close()
    text = f"📊 <b>Статистика заказов</b>\n\nВсего: <b>{total}</b>\n\n"
    for status, count in rows:
        emoji, label = STATUS_META.get(status, ("❓", status))
        text += f"{emoji} {label}: <b>{count}</b>\n"
    await message.answer(text, parse_mode=ParseMode.HTML)


@router.message(F.text == "📋 Мои заказы")
async def my_orders_button(message: Message):
    await cmd_orders(message)


# ============================================================
#  ДАННЫЕ ИЗ MINI APP (текстовые действия; заказ с фото идёт через /api/order)
# ============================================================
@router.message(F.web_app_data)
async def handle_webapp_data(message: Message, state: FSMContext):
    raw = message.web_app_data.data
    log.info("web_app_data от %d: %s", message.from_user.id, raw)
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("ожидался JSON-объект")
    except Exception as e:
        log.error("Ошибка парсинга web_app_data: %s", e)
        return await message.answer("⚠️ Не удалось прочитать данные из магазина.")

    action = data.get("action")
    if action == "new_order":  # запасной путь: заказ без фото, фото попросят в чате
        order = data.get("order")
        if not isinstance(order, dict):
            return await message.answer("⚠️ В заявке нет данных заказа.")
        uid = message.from_user.id
        oid = add_order(uid, order.get("nick") or message.from_user.full_name,
                        order.get("type", "car"), order)
        update_order_status(oid, "waiting_photo")
        await state.set_state(OrderFSM.waiting_photo)
        await state.update_data(order_id=oid, user_id=uid)
        return await message.answer(
            f"✅ Заявка <b>#{oid}</b> создана.\n\n📷 Отправьте скриншот оплаты в этот чат.",
            reply_markup=back_to_menu_kb(), parse_mode=ParseMode.HTML)
    if action == "chat":
        return await message.answer("💬 Сообщение получено. Администратор ответит в боте.")
    await message.answer("⚠️ Неизвестное действие.")


# ============================================================
#  ФОТО В ЧАТЕ (запасной путь)
# ============================================================
@router.message(OrderFSM.waiting_photo, F.photo | F.document)
async def handle_payment_photo(message: Message, state: FSMContext):
    fsm = await state.get_data()
    oid = fsm.get("order_id")
    order = get_order(oid) if oid else None
    if not order or order["user_id"] != message.from_user.id or order["status"] != "waiting_photo":
        order = get_latest_waiting_order(message.from_user.id)
    if not order:
        await state.clear()
        return await message.answer("⚠️ Заявка не найдена. Оформите заказ заново.",
                                    reply_markup=main_menu_kb())
    fid = extract_image_file_id(message)
    if not fid:
        return await message.answer("⚠️ Отправьте скриншот изображением.", parse_mode=ParseMode.HTML)
    await finalize_order_with_photo(message, state, order["id"], fid)


@router.message(OrderFSM.waiting_photo)
async def handle_not_photo(message: Message):
    await message.answer("⚠️ Это не изображение. Отправьте скриншот фото или файлом-картинкой.",
                         parse_mode=ParseMode.HTML)


@router.message(OrderFSM.waiting_reason, F.text)
async def handle_reject_reason(message: Message, state: FSMContext):
    fsm = await state.get_data()
    oid = fsm.get("reject_order_id")
    if message.from_user.id != fsm.get("admin_id"):
        return
    reason = message.text.strip()
    order = get_order(oid) if oid else None
    if not order:
        await state.clear()
        return await message.answer("❌ Заказ не найден.")
    if order["status"] not in OPEN_STATUSES:
        await state.clear()
        return await message.answer("ℹ️ Заявка уже обработана другим админом.")
    reject_order(oid, reason)
    try:
        await bot.edit_message_reply_markup(chat_id=fsm.get("decision_chat_id"),
                                            message_id=fsm.get("decision_msg_id"), reply_markup=None)
    except Exception:
        pass
    await message.answer(f"✅ Заявка #{oid} отклонена. Причина сохранена.")
    try:
        await bot.send_message(order["user_id"],
                               f"Ваша заявка #{oid} на выдачу была отклонена.\n\nПричина: {reason}")
    except Exception as e:
        log.error("Не удалось отправить отказ %d: %s", order["user_id"], e)
    await state.clear()


@router.message(OrderFSM.waiting_reason)
async def reason_not_text(message: Message):
    await message.answer("✍️ Нужна текстовая причина отказа (или /cancel).")


@router.message(F.photo | F.document)
async def handle_photo_without_state(message: Message, state: FSMContext):
    fid = extract_image_file_id(message)
    if not fid:
        return await message.answer("📷 Если это скриншот оплаты — отправьте его изображением.",
                                    reply_markup=main_menu_kb())
    order = get_latest_waiting_order(message.from_user.id)
    if not order:
        return await message.answer("⚠️ Нет заявки, ожидающей оплату. Оформите заказ в магазине.",
                                    reply_markup=main_menu_kb())
    await finalize_order_with_photo(message, state, order["id"], fid)


# ============================================================
#  КНОПКИ АДМИНОВ
# ============================================================
@router.callback_query(F.data.startswith("confirm_yes_"))
async def admin_confirm_yes(cb: CallbackQuery):
    if cb.from_user.id not in ADMIN_IDS:
        return await cb.answer("⛔ У вас нет прав.", show_alert=True)
    if not isinstance(cb.message, Message):
        return await cb.answer("Сообщение устарело.", show_alert=True)
    oid = int(cb.data.split("_")[-1])
    order = get_order(oid)
    if not order:
        return await cb.answer("❌ Заказ не найден.", show_alert=True)
    if order["status"] not in OPEN_STATUSES:
        return await cb.answer("ℹ️ Заявка уже закрыта другим админом.", show_alert=True)
    update_order_status(oid, "checking")
    data = json.loads(order["data"])
    nick = esc(order["username"])
    if order["type"] == "admin":
        text = (f"📋 <b>Анкета заказа #{oid}</b>\n\n👤 Ник: <code>{nick}</code>\n"
                f"🌐 Сервер: {esc(data.get('server'))}\n"
                f"🔑 Админка — <b>{esc(data.get('level','?'))} уровень</b>\n"
                f"💳 Перевод от: {esc(data.get('from'))}\n\nВыдать товар?")
    else:
        text = (f"📋 <b>Анкета заказа #{oid}</b>\n\n👤 Ник: <code>{nick}</code>\n"
                f"📛 Имя: {esc(data.get('realname'))}\n🌐 Сервер: {esc(data.get('server'))}\n"
                f"🚗 ТС: <b>{esc(data.get('carName'))}</b>\n\nВыдать товар?")
    pid, ppath = order_photo(order)
    try:
        await send_order_message(cb.message.chat.id, text, decision_kb(oid), pid, ppath)
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception as e:
        log.error("confirm_yes #%d: %s", oid, e)
        return await cb.answer("Ошибка, подробности в логах.", show_alert=True)
    await cb.answer("✅ Анкета ниже ⬇️")


@router.callback_query(F.data.startswith("confirm_no_"))
async def admin_confirm_no(cb: CallbackQuery):
    if cb.from_user.id not in ADMIN_IDS:
        return await cb.answer("⛔ Нет прав.", show_alert=True)
    if not isinstance(cb.message, Message):
        return await cb.answer("Сообщение устарело.", show_alert=True)
    oid = int(cb.data.split("_")[-1])
    order = get_order(oid)
    if not order:
        return await cb.answer("❌ Заказ не найден.", show_alert=True)
    if order["status"] not in OPEN_STATUSES:
        return await cb.answer("ℹ️ Заявка уже закрыта другим админом.", show_alert=True)
    update_order_status(oid, "rejected_no_check")
    await edit_admin_message(cb.message, f"❌ Заявка #{oid} отклонена на этапе проверки.")
    await cb.answer()
    try:
        await bot.send_message(order["user_id"],
                               f"⚠️ Ваша заявка #{oid} отклонена. Обратитесь в поддержку.")
    except Exception:
        pass


@router.callback_query(F.data.startswith("deliver_"))
async def admin_deliver(cb: CallbackQuery):
    if cb.from_user.id not in ADMIN_IDS:
        return await cb.answer("⛔ Нет прав.", show_alert=True)
    if not isinstance(cb.message, Message):
        return await cb.answer("Сообщение устарело.", show_alert=True)
    oid = int(cb.data.split("_")[-1])
    order = get_order(oid)
    if not order:
        return await cb.answer("❌ Заказ не найден.", show_alert=True)
    if order["status"] not in OPEN_STATUSES:
        return await cb.answer("ℹ️ Заявка уже закрыта другим админом.", show_alert=True)
    update_order_status(oid, "delivered")
    await edit_admin_message(cb.message, f"✅ Заявка #{oid} помечена как <b>ВЫДАННАЯ</b>.")
    await cb.answer("Товар выдан!")
    data = json.loads(order["data"])
    nick = order["username"]
    if order["type"] == "admin":
        text = (f"Доброго времени суток, {nick}!\n\nВаш товар (админка {data.get('level','?')} уровня) "
                f"был выдан.\nСпасибо, что вы с нами!")
    else:
        text = (f"Доброго времени суток, {nick}!\n\nТС {data.get('carName','—')} был выдан "
                f"на ваш аккаунт!\nСпасибо, что вы с нами!")
    try:
        await bot.send_message(order["user_id"], text)
    except Exception as e:
        log.error("Не удалось уведомить %d: %s", order["user_id"], e)


@router.callback_query(F.data.startswith("reject_"))
async def admin_reject(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id not in ADMIN_IDS:
        return await cb.answer("⛔ Нет прав.", show_alert=True)
    if not isinstance(cb.message, Message):
        return await cb.answer("Сообщение устарело.", show_alert=True)
    oid = int(cb.data.split("_")[-1])
    order = get_order(oid)
    if not order:
        return await cb.answer("❌ Заказ не найден.", show_alert=True)
    if order["status"] not in OPEN_STATUSES:
        return await cb.answer("ℹ️ Заявка уже закрыта другим админом.", show_alert=True)
    await state.set_state(OrderFSM.waiting_reason)
    await state.update_data(reject_order_id=oid, admin_id=cb.from_user.id,
                            decision_chat_id=cb.message.chat.id,
                            decision_msg_id=cb.message.message_id)
    await cb.message.answer(f"✍️ Введите <b>причину отказа</b> по заявке #{oid}:\n\n(или /cancel)",
                            reply_markup=cancel_reject_kb(oid), parse_mode=ParseMode.HTML)
    await cb.answer()


@router.callback_query(F.data.startswith("cancel_reject_"))
async def cancel_reject(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    if isinstance(cb.message, Message):
        try:
            await cb.message.edit_text("⏹ Отказ отменён. Кнопки решения остались выше.")
        except TelegramBadRequest:
            pass
    await cb.answer()


@router.message()
async def fallback(message: Message):
    await message.answer("Откройте магазин кнопкой ниже 🛒 или напишите /help.",
                         reply_markup=main_menu_kb())


@router.errors()
async def on_error(event: ErrorEvent):
    log.error("Необработанная ошибка в обработчике", exc_info=event.exception)
    return True


# ============================================================
#  ВЕБ-СЕРВЕР: сайт + приём заявок с фото
# ============================================================
def validate_init_data(init_data: str):
    """Проверка подписи Telegram initData → доверенный user_id."""
    try:
        parsed = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = parsed.pop("hash", None)
        if not received_hash:
            return None
        check = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, received_hash):
            return None
        if time.time() - int(parsed.get("auth_date", 0)) > 86400:
            return None
        return json.loads(parsed.get("user", "{}"))
    except Exception:
        return None


@web.middleware
async def cors_mw(request, handler):
    if request.method == "OPTIONS":
        resp = web.Response()
    else:
        resp = await handler(request)
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "POST, GET, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return resp


async def api_order(request: web.Request):
    data = await request.post()

    user = validate_init_data(data.get("initData", ""))
    if user:
        user_id = int(user["id"])
    elif DEV_MODE:
        user_id = int(data.get("uid") or 0)
        log.warning("DEV_MODE: заявка без проверки initData")
    else:
        return web.json_response(
            {"ok": False, "error": "Откройте магазин через кнопку в боте"}, status=403)

    try:
        order = json.loads(data.get("order", "{}"))
        if not isinstance(order, dict):
            raise ValueError
    except Exception:
        return web.json_response({"ok": False, "error": "Некорректные данные заказа"}, status=400)

    photo = data.get("photo")
    if photo is None or not hasattr(photo, "file"):
        return web.json_response({"ok": False, "error": "Нет скриншота оплаты"}, status=400)
    ctype = (getattr(photo, "content_type", "") or "").lower()
    if not ctype.startswith("image/"):
        return web.json_response({"ok": False, "error": "Скриншот должен быть изображением"}, status=400)
    raw = photo.file.read()
    if len(raw) > MAX_PHOTO_MB * 1024 * 1024:
        return web.json_response({"ok": False, "error": f"Фото больше {MAX_PHOTO_MB} МБ"}, status=413)

    nick = order.get("nick") or (user.get("username") if user else None) or "—"
    oid = add_order(user_id, nick, order.get("type", "car"), order)

    ext = ".png" if "png" in ctype else ".jpg"
    path = UPLOAD_DIR / f"order_{oid}{ext}"
    path.write_bytes(raw)
    order["photo_path"] = path.name
    update_order_data(oid, order)
    update_order_status(oid, "pending")

    sent = await notify_admins(oid, order, photo_path=str(path))

    if user_id:
        try:
            if sent:
                await bot.send_message(
                    user_id, f"✅ Заявка <b>#{oid}</b> со скриншотом отправлена администратору!\n"
                             f"Ожидайте — ответ придёт в этот чат.", parse_mode=ParseMode.HTML)
            else:
                await bot.send_message(
                    user_id, f"⚠️ Заявка #{oid} сохранена, но админы пока недоступны. "
                             f"Мы уже разбираемся.", parse_mode=ParseMode.HTML)
        except Exception as e:
            log.error("Не удалось уведомить пользователя %d: %s", user_id, e)

    log.info("Заявка #%d с сайта: uid=%s, фото=%s, админов=%d", oid, user_id, path.name, sent)
    return web.json_response({"ok": True, "order_id": oid, "delivered": sent})


async def index_page(request):
    return web.FileResponse(SITE_DIR / "index.html")


def build_web_app():
    app = web.Application(client_max_size=(MAX_PHOTO_MB + 2) * 1024 * 1024,
                          middlewares=[cors_mw])
    app.router.add_get("/", index_page)
    app.router.add_get("/api/health", lambda r: web.json_response({"ok": True}))
    app.router.add_post("/api/order", api_order)
    app.router.add_options("/api/order", lambda r: web.Response())
    app.router.add_static("/", SITE_DIR)   # только папка site — bot.py и БД наружу не видны
    return app


# ============================================================
#  ЗАПУСК
# ============================================================
async def on_startup():
    init_db()
    log.info("✅ Бот запущен. Админы: %s", ADMIN_IDS)
    for aid in ADMIN_IDS:
        try:
            await bot.send_message(aid, "🟢 <b>Бот BLESS TEST запущен.</b>", parse_mode=ParseMode.HTML)
        except TelegramForbiddenError:
            log.warning("⚠️ Админ %d не нажал /start — заявки ему не дойдут!", aid)
        except Exception as e:
            log.error("Не удалось уведомить админа %d: %s", aid, e)


async def on_shutdown():
    log.info("🔴 Бот остановлен.")


async def main():
    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)

    for attempt in range(1, 4):
        try:
            await bot.delete_webhook(drop_pending_updates=False)
            me = await bot.get_me()
            log.info("✅ Связь с Telegram есть. Бот: @%s", me.username)
            break
        except TelegramUnauthorizedError:
            log.error("❌ Токен НЕВЕРНЫЙ. Скопируйте его заново из @BotFather.")
            await bot.session.close()
            return
        except TelegramNetworkError:
            log.warning("Попытка %d/3: нет соединения с api.telegram.org...", attempt)
            if attempt == 3:
                log.error("❌ Таймаут Telegram. Включите VPN / укажите PROXY / используйте VPS.")
                await bot.session.close()
                return
            await asyncio.sleep(5)

    runner = web.AppRunner(build_web_app())
    await runner.setup()
    await web.TCPSite(runner, HTTP_HOST, HTTP_PORT).start()
    log.info("🌐 Сайт и API запущены на порту %d (папка site/)", HTTP_PORT)

    log.info("Запуск polling...")
    try:
        await dp.start_polling(bot)
    finally:
        await runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Остановлено вручную.")
