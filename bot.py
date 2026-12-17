import asyncio
import logging
import math
import os
import random
import time
import aiohttp
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message,
    CallbackQuery,
    ReplyKeyboardMarkup,
    KeyboardButton,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ReplyKeyboardRemove,
    FSInputFile,
)

import database as db

# ================= НАСТРОЙКИ =================
BOT_TOKEN = os.getenv("BOT_TOKEN", "ВСТАВЬТЕ_ВАШ_ТОКЕН_БОТА")
ADMIN_IDS = [977311156]  # Замените на ваш числовой Telegram ID (без кавычек!)
PAYMENT_REQUISITES = "Перевод на карту: 2200 0000 0000 0000 (Иван И.)"
NOMINATIM_HEADERS = {"User-Agent": "TelegramTaxiBot/1.0"}

PASSENGER_CANCEL_REASONS = [
    "Изменились планы",
    "Долго ждать машину",
    "Ошибся с адресом",
    "Уехал на другом такси",
]

DRIVER_CANCEL_REASONS = [
    "Пассажир не вышел (ложный вызов)",  # индекс 0 -> выдаёт страйк пассажиру
    "Не могу дозвониться до пассажира",
    "Поломка авто / форс-мажор",
    "Некорректный адрес подачи",
]

STATUS_LABELS = {
    "searching": "🔎 Поиск водителя",
    "accepted": "🚕 Водитель едет к вам",
    "arrived": "📍 Водитель на месте",
    "in_progress": "🛣 Поездка в пути",
}

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
router = Router()
dp.include_router(router)

LAST_UI_MSG: dict[int, int] = {}
ORDER_BROADCASTS: dict[int, list[tuple[int, int]]] = {}
ACTIVE_DRIVER_MSG: dict[int, tuple[int, int]] = {}


# ================= СОСТОЯНИЯ (FSM) =================
class PassengerVerifyState(StatesGroup):
    waiting_contact = State()


class OrderState(StatesGroup):
    from_loc = State()
    to_loc = State()
    comment = State()
    confirm = State()


class ChatState(StatesGroup):
    writing = State()


class DriverRegState(StatesGroup):
    full_name = State()
    phone = State()
    car_model = State()
    car_color = State()
    car_plate = State()


class ShiftPayState(StatesGroup):
    waiting_receipt = State()


class AdminState(StatesGroup):
    set_km_price = State()
    set_base_fare = State()
    set_shift_price = State()
    set_city = State()
    add_driver_manual = State()
    toggle_ban_passenger = State()


# ================= УТИЛИТЫ ЧИСТОГО ЧАТА =================
async def safe_delete(chat_id: int, msg_id: int | None):
    if not msg_id:
        return
    try:
        await bot.delete_message(chat_id, msg_id)
    except Exception:
        pass


async def delete_later(msg: Message, delay: float = 4.5):
    await asyncio.sleep(delay)
    await safe_delete(msg.chat.id, msg.message_id)


async def send_temp_alert(chat_id: int, text: str, delay: float = 5.0):
    msg = await bot.send_message(chat_id, text, parse_mode="Markdown")
    asyncio.create_task(delete_later(msg, delay))


async def hide_reply_kb(chat_id: int):
    msg = await bot.send_message(chat_id, "⏳", reply_markup=ReplyKeyboardRemove())
    asyncio.create_task(delete_later(msg, 0.5))


async def show_screen(
    user_id: int,
    text: str,
    reply_markup=None,
    force_new: bool = False,
    parse_mode: str = "Markdown",
):
    prev_id = LAST_UI_MSG.get(user_id)
    can_edit = (
        not force_new
        and prev_id is not None
        and not isinstance(reply_markup, ReplyKeyboardMarkup)
    )

    if can_edit:
        try:
            await bot.edit_message_text(
                chat_id=user_id,
                message_id=prev_id,
                text=text,
                parse_mode=parse_mode,
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )
            return prev_id
        except Exception:
            pass

    await safe_delete(user_id, prev_id)
    sent = await bot.send_message(
        chat_id=user_id,
        text=text,
        parse_mode=parse_mode,
        reply_markup=reply_markup,
        disable_web_page_preview=True,
    )
    LAST_UI_MSG[user_id] = sent.message_id
    return sent.message_id


async def cleanup_order_broadcasts(order_id: int, keep_driver_id: int | None = None):
    sent_list = ORDER_BROADCASTS.pop(order_id, [])
    for drv_id, msg_id in sent_list:
        if drv_id != keep_driver_id:
            await safe_delete(drv_id, msg_id)


# ================= ГЕОКОДИРОВАНИЕ И МАРШРУТЫ =================
def _format_osm_address(data: dict) -> tuple[str, str]:
    addr = data.get("address", {})
    city = (
        addr.get("city")
        or addr.get("town")
        or addr.get("village")
        or addr.get("municipality")
        or addr.get("state")
        or ""
    )
    road = addr.get("road") or addr.get("pedestrian") or addr.get("suburb") or ""
    house = addr.get("house_number") or ""
    parts = [p for p in [city, road, house] if p]
    short_addr = ", ".join(parts) if parts else data.get("display_name", "Точка на карте")[:65]
    return short_addr, city


async def reverse_geocode(lat: float, lon: float) -> tuple[str, str]:
    url = "https://nominatim.openstreetmap.org/reverse"
    params = {"lat": lat, "lon": lon, "format": "json", "addressdetails": 1, "accept-language": "ru"}
    try:
        async with aiohttp.ClientSession(headers=NOMINATIM_HEADERS) as session:
            async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=6)) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    if "error" not in data:
                        return _format_osm_address(data)
    except Exception:
        pass
    return f"{round(lat, 5)}, {round(lon, 5)}", ""


async def forward_geocode(query: str, city_hint: str) -> tuple[float, float, str, str] | None:
    url = "https://nominatim.openstreetmap.org/search"
    queries_to_try = [query] if "," in query else [f"{city_hint}, {query}", query]
    try:
        async with aiohttp.ClientSession(headers=NOMINATIM_HEADERS) as session:
            for q in queries_to_try:
                params = {"q": q, "format": "json", "addressdetails": 1, "limit": 1, "accept-language": "ru"}
                async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=6)) as resp:
                    if resp.status == 200:
                        items = await resp.json()
                        if items:
                            item = items[0]
                            short_addr, detected_city = _format_osm_address(item)
                            return float(item["lat"]), float(item["lon"]), short_addr, detected_city
    except Exception:
        pass
    return None


def haversine_km(lat1, lon1, lat2, lon2) -> float:
    R = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    )
    return round(R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a)) * 1.25, 2)


async def get_route_info(lat1, lon1, lat2, lon2) -> tuple[float, int]:
    url = f"http://router.project-osrm.org/route/v1/driving/{lon1},{lat1};{lon2},{lat2}?overview=false"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    if data.get("routes"):
                        route = data["routes"][0]
                        return round(route["distance"] / 1000, 2), max(1, round(route["duration"] / 60))
    except Exception:
        pass
    dist = haversine_km(lat1, lon1, lat2, lon2)
    return dist, max(2, round(dist * 2))


# ================= КЛАВИАТУРЫ =================
def main_menu_kb(user_id: int) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text="🚕 Вызвать такси", callback_data="menu_order")],
        [InlineKeyboardButton(text="📋 Мой активный заказ", callback_data="pass_active_order")],
        [InlineKeyboardButton(text="🚘 Кабинет водителя", callback_data="menu_driver")],
    ]
    if user_id in ADMIN_IDS:
        rows.append([InlineKeyboardButton(text="⚙️ Админ-панель", callback_data="menu_admin")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def back_to_main_kb(text="◀️ В главное меню") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=text, callback_data="menu_main")]]
    )


def contact_reply_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📱 Подтвердить номер телефона", request_contact=True)],
            [KeyboardButton(text="❌ Отмена")],
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


def location_reply_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📍 Отправить текущую геолокацию", request_location=True)],
            [KeyboardButton(text="❌ Отмена")],
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


def driver_menu_kb(shift_active: bool, is_online: bool) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text="🔥 Радар заказов (спрос)", callback_data="drv_radar")],
        [InlineKeyboardButton(text="📋 Мой активный заказ", callback_data="drv_active_order")],
    ]
    if shift_active:
        online_text = "🟢 Статус: На линии (поставить паузу)" if is_online else "⏸ Статус: Пауза (выйти на линию)"
        rows.append([InlineKeyboardButton(text=online_text, callback_data="drv_toggle_online")])
        rows.append([InlineKeyboardButton(text="💳 Продлить смену (+24ч)", callback_data="pay_shift")])
    else:
        rows.append([InlineKeyboardButton(text="💳 Оплатить смену (24 часа)", callback_data="pay_shift")])
    rows.append([InlineKeyboardButton(text="✏️ Изменить данные авто", callback_data="reg_driver")])
    rows.append([InlineKeyboardButton(text="◀️ В главное меню", callback_data="menu_main")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def driver_active_order_kb(order_id: int, status: str) -> InlineKeyboardMarkup:
    rows = []
    if status == "accepted":
        rows.append([InlineKeyboardButton(text="📍 Я на месте", callback_data=f"st_arrived_{order_id}")])
    elif status == "arrived":
        rows.append([InlineKeyboardButton(text="▶️ Начать поездку", callback_data=f"st_start_{order_id}")])
    elif status == "in_progress":
        rows.append([InlineKeyboardButton(text="🏁 Завершить поездку", callback_data=f"st_done_{order_id}")])

    rows.append([InlineKeyboardButton(text="💬 Написать пассажиру", callback_data=f"chat_open_{order_id}")])
    if status in ("accepted", "arrived"):
        rows.append([InlineKeyboardButton(text="❌ Отменить заказ", callback_data=f"dcancel_menu_{order_id}")])
    rows.append([InlineKeyboardButton(text="◀️ В кабинет водителя", callback_data="menu_driver")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def passenger_active_order_kb(order_id: int, status: str) -> InlineKeyboardMarkup:
    rows = []
    if status == "searching":
        rows.append([InlineKeyboardButton(text="❌ Отменить поиск", callback_data=f"pass_cancel_{order_id}")])
    elif status in ("accepted", "arrived"):
        rows.append([InlineKeyboardButton(text="💬 Написать водителю", callback_data=f"chat_open_{order_id}")])
        rows.append([InlineKeyboardButton(text="❌ Отменить поездку", callback_data=f"pcancel_menu_{order_id}")])
    elif status == "in_progress":
        rows.append([InlineKeyboardButton(text="💬 Написать водителю", callback_data=f"chat_open_{order_id}")])
    rows.append([InlineKeyboardButton(text="◀️ В главное меню", callback_data="menu_main")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="👥 Водители на смене / Онлайн", callback_data="adm_drivers_online")],
            [
                InlineKeyboardButton(text="💰 Цена за 1 км", callback_data="adm_km"),
                InlineKeyboardButton(text="🚦 Подача", callback_data="adm_base"),
            ],
            [
                InlineKeyboardButton(text="🕒 Смена 24ч", callback_data="adm_shift"),
                InlineKeyboardButton(text="🏙 Город", callback_data="adm_city"),
            ],
            [
                InlineKeyboardButton(text="➕ Добавить водителя", callback_data="adm_add_drv"),
                InlineKeyboardButton(text="🗑 Удалить водителя", callback_data="adm_del_drv_list"),
            ],
            [InlineKeyboardButton(text="📋 Заявки водителей", callback_data="adm_pending")],
            [InlineKeyboardButton(text="🚫 Бан / Разбан пассажира", callback_data="adm_ban_pass")],
            [InlineKeyboardButton(text="📦 Скачать бэкап БД", callback_data="adm_backup")],
            [InlineKeyboardButton(text="◀️ В главное меню", callback_data="menu_main")],
        ]
    )


# ================= СТАРТ И ГЛАВНОЕ МЕНЮ =================
async def _show_main_menu(user_id: int, prefix: str = "", force_new: bool = False):
    users_count = await db.get_users_count()
    _, _, _, _, online_free = await db.get_demand_stats()
    header = f"{prefix}\n\n" if prefix else ""
    await show_screen(
        user_id,
        f"{header}🚕 **Сервис заказа такси**\n"
        f"👥 Участников бота: **{users_count}** | 🟢 Свободных машин: **{online_free}**\n\n"
        f"Выберите нужный раздел:",
        reply_markup=main_menu_kb(user_id),
        force_new=force_new,
    )


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await safe_delete(message.chat.id, message.message_id)
    await db.register_user(
        message.from_user.id, message.from_user.full_name, message.from_user.username
    )
    await _show_main_menu(message.from_user.id, force_new=True)


@router.callback_query(F.data == "menu_main")
async def cb_main_menu(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await db.register_user(
        callback.from_user.id, callback.from_user.full_name, callback.from_user.username
    )
    await _show_main_menu(callback.from_user.id)
    await callback.answer()


@router.callback_query(F.data == "del_msg")
async def cb_delete_msg(callback: CallbackQuery):
    await safe_delete(callback.message.chat.id, callback.message.message_id)
    await callback.answer()


@router.message(F.text == "❌ Отмена")
async def msg_cancel(message: Message, state: FSMContext):
    await state.clear()
    await safe_delete(message.chat.id, message.message_id)
    await hide_reply_kb(message.from_user.id)
    await _show_main_menu(message.from_user.id, prefix="Действие отменено.", force_new=True)


# ================= ПРОСМОТР АКТИВНЫХ ЗАКАЗОВ (ПАССАЖИР И ВОДИТЕЛЬ) =================
async def _render_passenger_order(user_id: int, order):
    o_id, _, drv_id, _, _, f_addr, _, _, t_addr, dist, price, comment, status = order
    st_label = STATUS_LABELS.get(status, status)

    if status == "searching" or not drv_id:
        text = (
            f"📋 **Активный заказ #{o_id}**\n"
            f"Статус: **{st_label}**\n\n"
            f"📍 Откуда: {f_addr}\n"
            f"🏁 Куда: {t_addr}\n"
            f"📏 Дистанция: {dist} км | 💵 **{price} ₽**\n"
            f"💬 Комментарий: {comment}"
        )
    else:
        drv = await db.get_driver(drv_id)
        d_name, d_phone, model, color, plate, _, _, _, _, r_sum, r_cnt = drv
        rating = round(r_sum / max(1, r_cnt), 2)
        text = (
            f"📋 **Активный заказ #{o_id}**\n"
            f"Статус: **{st_label}**\n\n"
            f"🚗 Авто: **{color} {model}** | **{plate}**\n"
            f"👤 Водитель: {d_name} (⭐ {rating})\n"
            f"📞 Телефон: {d_phone}\n"
            f"📍 {f_addr} → {t_addr}\n"
            f"💵 Стоимость: **{price} ₽**"
        )
    await show_screen(user_id, text, reply_markup=passenger_active_order_kb(o_id, status))


async def _render_driver_order(driver_id: int, order):
    o_id, p_id, _, f_lat, f_lon, f_addr, t_lat, t_lon, t_addr, dist, price, comment, status = order
    p_info = await db.get_passenger(p_id)
    p_phone = p_info[1] if p_info else "Не указан"
    st_label = STATUS_LABELS.get(status, status)

    text = (
        f"📋 **Активный заказ #{o_id}** ({price} ₽)\n"
        f"Статус: **{st_label}**\n\n"
        f"📞 Телефон пассажира: **{p_phone}**\n"
        f"📍 Откуда: {f_addr}\n"
        f"🏁 Куда: {t_addr}\n"
        f"📏 Дистанция: {dist} км\n"
        f"💬 Комментарий: {comment}\n"
        f"🗺 [Навигатор до пассажира](https://maps.google.com/?q={f_lat},{f_lon}) | "
        f"[Точка Б](https://maps.google.com/?q={t_lat},{t_lon})"
    )
    msg_id = await show_screen(driver_id, text, reply_markup=driver_active_order_kb(o_id, status))
    ACTIVE_DRIVER_MSG[o_id] = (driver_id, msg_id)


@router.callback_query(F.data == "pass_active_order")
async def cb_passenger_active_order(callback: CallbackQuery):
    order = await db.get_passenger_active_order(callback.from_user.id)
    if not order:
        await callback.answer("У вас сейчас нет активных заказов.", show_alert=True)
        return
    await _render_passenger_order(callback.from_user.id, order)
    await callback.answer()


@router.callback_query(F.data == "drv_active_order")
async def cb_driver_active_order(callback: CallbackQuery):
    order = await db.get_driver_active_order(callback.from_user.id)
    if not order:
        await callback.answer("У вас сейчас нет активного заказа.", show_alert=True)
        return
    await _render_driver_order(callback.from_user.id, order)
    await callback.answer()


# ================= ВСТРОЕННЫЙ ЧАТ (ПАССАЖИР <-> ВОДИТЕЛЬ) =================
@router.callback_query(F.data.startswith("chat_open_"))
async def chat_open(callback: CallbackQuery, state: FSMContext):
    order_id = int(callback.data.split("_")[-1])
    order = await db.get_order(order_id)
    if not order or order[12] not in ("accepted", "arrived", "in_progress"):
        await callback.answer("Чат доступен только во время активной поездки.", show_alert=True)
        return

    uid = callback.from_user.id
    p_id, drv_id = order[1], order[2]
    if uid not in (p_id, drv_id):
        await callback.answer("Нет доступа к этому чату.", show_alert=True)
        return

    is_driver = uid == drv_id
    target_role = "пассажиру" if is_driver else "водителю"
    back_cb = "drv_active_order" if is_driver else "pass_active_order"

    await state.set_state(ChatState.writing)
    await state.update_data(chat_order_id=order_id, is_driver=is_driver)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="◀️ Вернуться к заказу", callback_data=back_cb)]]
    )
    await show_screen(
        uid,
        f"💬 **Чат по заказу #{order_id}**\n\nНапишите сообщение {target_role} — оно придёт ему прямо в бот:",
        reply_markup=kb,
    )
    await callback.answer()


@router.message(ChatState.writing, F.text)
async def chat_send_text(message: Message, state: FSMContext):
    await safe_delete(message.chat.id, message.message_id)
    data = await state.get_data()
    order_id = data.get("chat_order_id")
    is_driver = data.get("is_driver", False)
    await state.clear()

    order = await db.get_order(order_id)
    if not order or order[12] not in ("accepted", "arrived", "in_progress"):
        await send_temp_alert(message.from_user.id, "⚠️ Заказ уже завершён или отменён.")
        return

    recipient_id = order[1] if is_driver else order[2]
    sender_label = "Водитель" if is_driver else "Пассажир"

    reply_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="↩️ Ответить", callback_data=f"chat_open_{order_id}"),
                InlineKeyboardButton(text="✖️ Скрыть", callback_data="del_msg"),
            ]
        ]
    )
    try:
        await bot.send_message(
            recipient_id,
            f"💬 Сообщение от {sender_label} (заказ #{order_id}):\n\n{message.text}",
            reply_markup=reply_kb,
        )
        await send_temp_alert(message.from_user.id, "✅ Сообщение отправлено!", delay=3.0)
    except Exception:
        await send_temp_alert(message.from_user.id, "❌ Не удалось доставить сообщение.")

    if is_driver:
        await _render_driver_order(message.from_user.id, order)
    else:
        await _render_passenger_order(message.from_user.id, order)


# ================= ПАССАЖИР: ВЕРИФИКАЦИЯ И ЗАКАЗ (С КНОПКОЙ «НАЗАД») =================
async def _open_from_step(user_id: int, state: FSMContext):
    _, _, _, default_city = await db.get_settings()
    await state.set_state(OrderState.from_loc)
    await show_screen(
        user_id,
        f"📍 **Шаг 1/3 — Откуда вас забрать?**\n\n"
        f"• Нажмите кнопку ниже, чтобы отправить GPS\n"
        f"• Или **напишите адрес вручную** (например: `Ленина 15`)\n\n"
        f"_Город по умолчанию: {default_city}. Для другого города укажите его через запятую._",
        reply_markup=location_reply_kb(),
        force_new=True,
    )


async def _open_to_step(user_id: int, state: FSMContext):
    data = await state.get_data()
    address = data["from_address"]
    city = data.get("detected_city", "")
    city_note = f" (город: {city})" if city else ""
    await state.set_state(OrderState.to_loc)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Назад (изменить «Откуда»)", callback_data="back_to_from")],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="menu_main")],
        ]
    )
    await show_screen(
        user_id,
        f"📍 Откуда: **{address}**{city_note}\n\n"
        f"🏁 **Шаг 2/3 — Куда поедем?**\n"
        f"Напишите адрес текстом (например: `Пушкина 10`) или отправьте точку через **📎 → Геопозиция**.",
        reply_markup=kb,
        force_new=True,
    )


async def _open_comment_step(user_id: int, state: FSMContext):
    data = await state.get_data()
    await state.set_state(OrderState.comment)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⏭ Пропустить комментарий", callback_data="skip_comment")],
            [InlineKeyboardButton(text="⬅️ Назад (изменить «Куда»)", callback_data="back_to_to")],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="menu_main")],
        ]
    )
    await show_screen(
        user_id,
        f"📍 Откуда: **{data['from_address']}**\n"
        f"🏁 Куда: **{data['to_address']}**\n"
        f"📏 Расстояние: **{data['distance_km']} км** (~{data['duration_min']} мин)\n"
        f"💵 Стоимость: **{data['price']} ₽**\n\n"
        "💬 **Шаг 3/3 — Комментарий для водителя** (подъезд, детское кресло) или нажмите «Пропустить»:",
        reply_markup=kb,
    )


@router.callback_query(F.data == "menu_order")
async def start_order(callback: CallbackQuery, state: FSMContext):
    uid = callback.from_user.id
    await db.register_user(uid, callback.from_user.full_name, callback.from_user.username)
    passenger = await db.get_passenger(uid)

    if passenger and passenger[5] == 1:
        await callback.answer("🚫 Ваш аккаунт заблокирован за ложные вызовы.", show_alert=True)
        return

    if await db.has_active_order(uid):
        await callback.answer("⚠️ У вас уже есть активный заказ! Откройте «📋 Мой активный заказ».", show_alert=True)
        return

    if not passenger or not passenger[1]:
        await state.set_state(PassengerVerifyState.waiting_contact)
        await show_screen(
            uid,
            "🔒 **Подтверждение номера телефона**\n\n"
            "Для защиты водителей от ложных вызовов нажмите кнопку ниже и подтвердите свой номер. Это нужно сделать один раз.",
            reply_markup=contact_reply_kb(),
            force_new=True,
        )
        await callback.answer()
        return

    await _open_from_step(uid, state)
    await callback.answer()


@router.message(PassengerVerifyState.waiting_contact, F.contact)
async def verify_passenger_contact(message: Message, state: FSMContext):
    await safe_delete(message.chat.id, message.message_id)
    if message.contact.user_id != message.from_user.id:
        await send_temp_alert(message.from_user.id, "❌ Нужно отправить **свой** контакт кнопкой ниже, а не чужой.")
        return

    await hide_reply_kb(message.from_user.id)
    await db.upsert_passenger_phone(
        message.from_user.id, message.from_user.full_name, message.contact.phone_number
    )
    await send_temp_alert(message.from_user.id, "✅ Номер подтверждён!", delay=2.5)
    await _open_from_step(message.from_user.id, state)


@router.message(PassengerVerifyState.waiting_contact)
async def verify_passenger_invalid(message: Message):
    await safe_delete(message.chat.id, message.message_id)
    await send_temp_alert(message.from_user.id, "📱 Нажмите именно кнопку **«Подтвердить номер телефона»** внизу экрана.")


@router.callback_query(F.data == "back_to_from")
async def cb_back_to_from(callback: CallbackQuery, state: FSMContext):
    await _open_from_step(callback.from_user.id, state)
    await callback.answer()


@router.callback_query(F.data == "back_to_to")
async def cb_back_to_to(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if "from_address" not in data:
        await _open_from_step(callback.from_user.id, state)
    else:
        await _open_to_step(callback.from_user.id, state)
    await callback.answer()


@router.callback_query(F.data == "back_to_comment")
async def cb_back_to_comment(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if "to_address" not in data:
        await _open_from_step(callback.from_user.id, state)
    else:
        await _open_comment_step(callback.from_user.id, state)
    await callback.answer()


@router.message(OrderState.from_loc, F.location)
async def order_from_gps(message: Message, state: FSMContext):
    await safe_delete(message.chat.id, message.message_id)
    await hide_reply_kb(message.from_user.id)
    lat, lon = message.location.latitude, message.location.longitude
    address, city = await reverse_geocode(lat, lon)
    await state.update_data(from_lat=lat, from_lon=lon, from_address=address, detected_city=city)
    await _open_to_step(message.from_user.id, state)


@router.message(OrderState.from_loc, F.text)
async def order_from_text(message: Message, state: FSMContext):
    await safe_delete(message.chat.id, message.message_id)
    _, _, _, default_city = await db.get_settings()
    res = await forward_geocode(message.text.strip(), default_city)
    if not res:
        await send_temp_alert(
            message.from_user.id,
            "❌ Адрес не найден. Напишите точнее, например: `ул. Ленина 15` или `Город, улица дом`.",
        )
        return
    await hide_reply_kb(message.from_user.id)
    lat, lon, address, city = res
    await state.update_data(
        from_lat=lat, from_lon=lon, from_address=address, detected_city=city or default_city
    )
    await _open_to_step(message.from_user.id, state)


async def _calc_and_go_comment(user_id: int, state: FSMContext, to_lat: float, to_lon: float, to_address: str):
    data = await state.get_data()
    dist_km, duration_min = await get_route_info(data["from_lat"], data["from_lon"], to_lat, to_lon)
    price_per_km, base_fare, _, _ = await db.get_settings()
    total_price = round(base_fare + dist_km * price_per_km)

    await state.update_data(
        to_lat=to_lat,
        to_lon=to_lon,
        to_address=to_address,
        distance_km=dist_km,
        duration_min=duration_min,
        price=total_price,
    )
    await _open_comment_step(user_id, state)


@router.message(OrderState.to_loc, F.location)
async def order_to_gps(message: Message, state: FSMContext):
    await safe_delete(message.chat.id, message.message_id)
    lat, lon = message.location.latitude, message.location.longitude
    address, _ = await reverse_geocode(lat, lon)
    await _calc_and_go_comment(message.from_user.id, state, lat, lon, address)


@router.message(OrderState.to_loc, F.text)
async def order_to_text(message: Message, state: FSMContext):
    await safe_delete(message.chat.id, message.message_id)
    data = await state.get_data()
    _, _, _, default_city = await db.get_settings()
    city_hint = data.get("detected_city") or default_city

    res = await forward_geocode(message.text.strip(), city_hint)
    if not res:
        await send_temp_alert(
            message.from_user.id,
            f"❌ Адрес не найден (ищем в г. {city_hint}). Уточните улицу и дом или отправьте точку на карте.",
        )
        return
    lat, lon, address, _ = res
    await _calc_and_go_comment(message.from_user.id, state, lat, lon, address)


async def show_order_confirm(user_id: int, state: FSMContext, comment: str):
    await state.update_data(comment=comment)
    data = await state.get_data()
    await state.set_state(OrderState.confirm)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ Подтвердить и вызвать", callback_data="confirm_order")],
            [InlineKeyboardButton(text="⬅️ Назад (изменить комментарий)", callback_data="back_to_comment")],
            [InlineKeyboardButton(text="❌ Отменить", callback_data="menu_main")],
        ]
    )
    await show_screen(
        user_id,
        f"📋 **Проверьте заказ:**\n"
        f"• Откуда: {data['from_address']}\n"
        f"• Куда: {data['to_address']}\n"
        f"• Дистанция: {data['distance_km']} км (~{data['duration_min']} мин)\n"
        f"• Комментарий: {comment}\n"
        f"• Итого: **{data['price']} ₽**",
        reply_markup=kb,
    )


@router.callback_query(OrderState.comment, F.data == "skip_comment")
async def order_skip_comment(callback: CallbackQuery, state: FSMContext):
    await show_order_confirm(callback.from_user.id, state, "Без комментария")
    await callback.answer()


@router.message(OrderState.comment, F.text)
async def order_text_comment(message: Message, state: FSMContext):
    await safe_delete(message.chat.id, message.message_id)
    await show_order_confirm(message.from_user.id, state, message.text)


@router.callback_query(OrderState.confirm, F.data == "confirm_order")
async def confirm_order(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    await state.clear()

    if await db.has_active_order(callback.from_user.id):
        await callback.answer("У вас уже есть активный заказ.", show_alert=True)
        return

    order_id = await db.create_order(callback.from_user.id, callback.from_user.full_name, data)
    active_drivers = await db.get_active_free_drivers()

    await show_screen(
        callback.from_user.id,
        f"🔎 Заказ **#{order_id}** создан!\n"
        f"📍 {data['from_address']} → {data['to_address']}\n"
        + (
            "Ищем свободную машину поблизости..."
            if active_drivers
            else "⏳ Свободных машин на смене пока нет, мы оповестили водителей. Ожидайте или отмените поиск."
        ),
        reply_markup=passenger_active_order_kb(order_id, "searching"),
    )
    await callback.answer()

    p_info = await db.get_passenger(callback.from_user.id)
    p_comp, p_canc, p_strikes = (p_info[2], p_info[3], p_info[4]) if p_info else (0, 0, 0)

    if active_drivers:
        order_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="✅ Принять заказ", callback_data=f"accept_{order_id}"),
                    InlineKeyboardButton(text="❌ Отказаться", callback_data=f"decline_{order_id}"),
                ]
            ]
        )
        text = (
            f"🔔 **Новый заказ #{order_id}**\n"
            f"📍 Откуда: {data['from_address']}\n"
            f"🏁 Куда: {data['to_address']}\n"
            f"📏 Расстояние: {data['distance_km']} км | 💵 **{data['price']} ₽**\n"
            f"💬 Комментарий: {data['comment']}\n"
            f"👤 Пассажир: поездок {p_comp} | отмен {p_canc} | страйков {p_strikes}\n"
            f"🗺 [Точка А](https://maps.google.com/?q={data['from_lat']},{data['from_lon']}) → "
            f"[Точка Б](https://maps.google.com/?q={data['to_lat']},{data['to_lon']})"
        )
        ORDER_BROADCASTS[order_id] = []
        for drv_id in active_drivers:
            try:
                sent = await bot.send_message(
                    drv_id, text, parse_mode="Markdown", reply_markup=order_kb, disable_web_page_preview=True
                )
                ORDER_BROADCASTS[order_id].append((drv_id, sent.message_id))
            except Exception:
                pass
    else:
        unpaid_drivers = await db.get_unpaid_approved_drivers()
        teaser_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="💳 Оплатить смену и взять работу", callback_data="pay_shift")],
                [InlineKeyboardButton(text="✖️ Скрыть", callback_data="del_msg")],
            ]
        )
        for drv_id in unpaid_drivers:
            try:
                await bot.send_message(
                    drv_id,
                    f"🔥 **Есть заказ без водителя!**\n"
                    f"📏 Дистанция: {data['distance_km']} км | 💵 Цена: **{data['price']} ₽**\n"
                    f"Свободных машин на линии нет — откройте смену, чтобы принимать заказы.",
                    parse_mode="Markdown",
                    reply_markup=teaser_kb,
                )
            except Exception:
                pass


@router.callback_query(F.data.startswith("pass_cancel_"))
async def passenger_cancel_searching(callback: CallbackQuery):
    order_id = int(callback.data.split("_")[-1])
    if await db.cancel_searching_order(order_id):
        await cleanup_order_broadcasts(order_id)
        await _show_main_menu(callback.from_user.id, prefix=f"❌ Заказ **#{order_id}** отменён.")
    else:
        await callback.answer("Заказ уже принят водителем или завершён.", show_alert=True)


# ================= ОТМЕНА АКТИВНОГО ЗАКАЗА С ПРИЧИНОЙ =================
@router.callback_query(F.data.startswith("pcancel_menu_"))
async def passenger_cancel_menu(callback: CallbackQuery):
    order_id = int(callback.data.split("_")[-1])
    rows = [
        [InlineKeyboardButton(text=reason, callback_data=f"pcancel_do_{order_id}_{i}")]
        for i, reason in enumerate(PASSENGER_CANCEL_REASONS)
    ]
    rows.append([InlineKeyboardButton(text="◀️ Не отменять", callback_data=f"pcancel_back_{order_id}")])
    await callback.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await callback.answer("Выберите причину отмены")


@router.callback_query(F.data.startswith("pcancel_back_"))
async def passenger_cancel_back(callback: CallbackQuery):
    order_id = int(callback.data.split("_")[-1])
    order = await db.get_order(order_id)
    if order:
        await callback.message.edit_reply_markup(reply_markup=passenger_active_order_kb(order_id, order[12]))
    await callback.answer()


@router.callback_query(F.data.startswith("pcancel_do_"))
async def passenger_cancel_confirm(callback: CallbackQuery):
    parts = callback.data.split("_")
    order_id, idx = int(parts[2]), int(parts[3])
    reason = PASSENGER_CANCEL_REASONS[idx]

    order = await db.get_order(order_id)
    if not order or not await db.cancel_active_order(order_id, "passenger", reason):
        await callback.answer("Невозможно отменить: поездка уже началась или завершена.", show_alert=True)
        return

    drv_id = order[2]
    if drv_id:
        drv_msg = ACTIVE_DRIVER_MSG.pop(order_id, None)
        if drv_msg:
            await safe_delete(drv_msg[0], drv_msg[1])
        await send_temp_alert(
            drv_id,
            f"❌ Пассажир отменил заказ **#{order_id}**.\nПричина: _{reason}_\nВы снова свободны для заказов.",
            delay=12,
        )

    await _show_main_menu(
        callback.from_user.id, prefix=f"❌ Заказ **#{order_id}** отменён.\nПричина: _{reason}_"
    )
    await callback.answer()


@router.callback_query(F.data.startswith("dcancel_menu_"))
async def driver_cancel_menu(callback: CallbackQuery):
    order_id = int(callback.data.split("_")[-1])
    rows = [
        [InlineKeyboardButton(text=reason, callback_data=f"dcancel_do_{order_id}_{i}")]
        for i, reason in enumerate(DRIVER_CANCEL_REASONS)
    ]
    rows.append([InlineKeyboardButton(text="◀️ Назад к заказу", callback_data=f"dcancel_back_{order_id}")])
    await callback.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await callback.answer("Укажите причину отказа")


@router.callback_query(F.data.startswith("dcancel_back_"))
async def driver_cancel_back(callback: CallbackQuery):
    order_id = int(callback.data.split("_")[-1])
    order = await db.get_order(order_id)
    if order:
        await callback.message.edit_reply_markup(reply_markup=driver_active_order_kb(order_id, order[12]))
    await callback.answer()


@router.callback_query(F.data.startswith("dcancel_do_"))
async def driver_cancel_confirm(callback: CallbackQuery):
    parts = callback.data.split("_")
    order_id, idx = int(parts[2]), int(parts[3])
    reason = DRIVER_CANCEL_REASONS[idx]

    order = await db.get_order(order_id)
    if not order or not await db.cancel_active_order(order_id, "driver", reason):
        await callback.answer("Заказ уже завершён или отменён.", show_alert=True)
        return

    p_id = order[1]
    ACTIVE_DRIVER_MSG.pop(order_id, None)
    await safe_delete(callback.message.chat.id, callback.message.message_id)

    strike_msg = ""
    if idx == 0:
        strikes, auto_banned = await db.add_passenger_strike(p_id)
        strike_msg = f"\n⚠️ Пассажиру выдан страйк ({strikes}/3)."
        if auto_banned:
            strike_msg += " Аккаунт автоматически заблокирован."
            for adm in ADMIN_IDS:
                try:
                    await bot.send_message(
                        adm,
                        f"🚫 Пассажир ID `{p_id}` автоматически забанен (3/3 страйка за ложные вызовы).",
                        parse_mode="Markdown",
                    )
                except Exception:
                    pass

    await send_temp_alert(
        callback.from_user.id,
        f"❌ Вы отменили заказ **#{order_id}**.\nПричина: _{reason}_{strike_msg}",
        delay=10,
    )
    await _show_driver_cabinet(callback.from_user.id)
    await _show_main_menu(
        p_id, prefix=f"❌ Водитель отменил заказ **#{order_id}**.\nПричина: _{reason}_"
    )
    await callback.answer()


# ================= ВОДИТЕЛЬ: КАБИНЕТ, РАДАР СПРОСА И ОНЛАЙН =================
async def _show_driver_cabinet(uid: int):
    drv = await db.get_driver(uid)
    if not drv:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="📝 Зарегистрироваться водителем", callback_data="reg_driver")],
                [InlineKeyboardButton(text="◀️ В главное меню", callback_data="menu_main")],
            ]
        )
        await show_screen(uid, "Вы ещё не зарегистрированы как водитель.", reply_markup=kb)
        return

    full_name, phone, model, color, plate, status, shift_until, is_busy, is_online, r_sum, r_cnt = drv
    rating = round(r_sum / max(1, r_cnt), 2)

    if status == "pending":
        await show_screen(uid, "⏳ Ваша заявка на рассмотрении у администратора.", reply_markup=back_to_main_kb())
        return
    if status == "rejected":
        await show_screen(uid, "🚫 Ваша заявка отклонена или аккаунт заблокирован.", reply_markup=back_to_main_kb())
        return

    now = int(time.time())
    shift_active = shift_until > now
    rem_h = max(0, (shift_until - now) // 3600)
    rem_m = max(0, ((shift_until - now) % 3600) // 60)

    if shift_active:
        line_status = "🚕 На заказе" if is_busy else ("🟢 На линии" if is_online else "⏸ На паузе")
        shift_text = f"{line_status} (осталось {rem_h}ч {rem_m}м)"
    else:
        shift_text = "🔴 Не оплачена (заказы не приходят)"

    waiting_now, last_hour, last_24h, on_shift, online_free = await db.get_demand_stats()
    demand_block = (
        f"📊 **Спрос в городе:**\n"
        f"• Ждут машину сейчас: **{waiting_now}**\n"
        f"• Заказов за час / 24ч: **{last_hour} / {last_24h}**\n"
        f"• Водителей на смене (свободных): **{on_shift} ({online_free})**"
    )

    await show_screen(
        uid,
        f"🚘 **Кабинет водителя**\n\n"
        f"👤 {full_name} (⭐ {rating})\n"
        f"📞 {phone}\n"
        f"🚗 Авто: {color} {model} | **{plate}**\n"
        f"🕒 Смена: {shift_text}\n\n"
        f"{demand_block}",
        reply_markup=driver_menu_kb(shift_active, bool(is_online)),
    )


@router.callback_query(F.data == "menu_driver")
async def driver_cabinet(callback: CallbackQuery):
    await db.register_user(
        callback.from_user.id, callback.from_user.full_name, callback.from_user.username
    )
    await _show_driver_cabinet(callback.from_user.id)
    await callback.answer()


@router.callback_query(F.data == "drv_toggle_online")
async def drv_toggle_online(callback: CallbackQuery):
    new_val = await db.toggle_driver_online(callback.from_user.id)
    await _show_driver_cabinet(callback.from_user.id)
    await callback.answer("Вы на линии!" if new_val else "Вы на паузе (заказы не приходят).")


@router.callback_query(F.data == "drv_radar")
async def drv_radar(callback: CallbackQuery):
    uid = callback.from_user.id
    drv = await db.get_driver(uid)
    if not drv or drv[5] != "approved":
        await callback.answer("Доступно только одобренным водителям.", show_alert=True)
        return

    shift_active = drv[6] > int(time.time())
    is_busy = drv[7] == 1
    waiting_now, last_hour, last_24h, on_shift, online_free = await db.get_demand_stats()
    open_orders = await db.get_searching_orders(limit=8)

    lines = [
        "🔥 **Радар заказов и спроса**\n",
        f"• Сейчас ждут такси: **{waiting_now}**",
        f"• За последний час: **{last_hour}** | За 24ч: **{last_24h}**",
        f"• Конкуренция (свободных на линии): **{online_free}** из {on_shift}\n",
    ]
    rows = []

    if not open_orders:
        lines.append("_Свободных заказов прямо сейчас нет. Нажмите «Обновить» чуть позже._")
    else:
        lines.append("**Открытые заказы прямо сейчас:**")
        for o_id, dist, price, f_addr, t_addr in open_orders:
            if shift_active:
                lines.append(f"• **#{o_id}** | {dist} км | **{price} ₽** ({f_addr} → {t_addr})")
                if not is_busy:
                    rows.append([InlineKeyboardButton(text=f"✅ Взять заказ #{o_id} ({price} ₽)", callback_data=f"accept_{o_id}")])
            else:
                lines.append(f"• **#{o_id}** | {dist} км | **{price} ₽** _(адрес откроется после оплаты смены)_")

    if not shift_active:
        rows.append([InlineKeyboardButton(text="💳 Оплатить смену (24 часа)", callback_data="pay_shift")])
    rows.append([InlineKeyboardButton(text="🔄 Обновить радар", callback_data="drv_radar")])
    rows.append([InlineKeyboardButton(text="◀️ В кабинет водителя", callback_data="menu_driver")])

    await show_screen(uid, "\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await callback.answer()


@router.callback_query(F.data == "reg_driver")
async def reg_driver_start(callback: CallbackQuery, state: FSMContext):
    await state.set_state(DriverRegState.full_name)
    await show_screen(
        callback.from_user.id,
        "📝 **Регистрация водителя (1/5)**\nВведите ваше **ФИО**:",
        reply_markup=back_to_main_kb("❌ Отмена"),
    )
    await callback.answer()


@router.message(DriverRegState.full_name)
async def reg_drv_name(message: Message, state: FSMContext):
    await safe_delete(message.chat.id, message.message_id)
    await state.update_data(full_name=message.text)
    await state.set_state(DriverRegState.phone)
    await show_screen(
        message.from_user.id,
        "📝 **Регистрация водителя (2/5)**\nВведите ваш **номер телефона**:",
        reply_markup=back_to_main_kb("❌ Отмена"),
    )


@router.message(DriverRegState.phone)
async def reg_drv_phone(message: Message, state: FSMContext):
    await safe_delete(message.chat.id, message.message_id)
    await state.update_data(phone=message.text)
    await state.set_state(DriverRegState.car_model)
    await show_screen(
        message.from_user.id,
        "📝 **Регистрация водителя (3/5)**\nВведите **марку и модель** авто (например: Kia Rio):",
        reply_markup=back_to_main_kb("❌ Отмена"),
    )


@router.message(DriverRegState.car_model)
async def reg_drv_model(message: Message, state: FSMContext):
    await safe_delete(message.chat.id, message.message_id)
    await state.update_data(car_model=message.text)
    await state.set_state(DriverRegState.car_color)
    await show_screen(
        message.from_user.id,
        "📝 **Регистрация водителя (4/5)**\nВведите **цвет** автомобиля:",
        reply_markup=back_to_main_kb("❌ Отмена"),
    )


@router.message(DriverRegState.car_color)
async def reg_drv_color(message: Message, state: FSMContext):
    await safe_delete(message.chat.id, message.message_id)
    await state.update_data(car_color=message.text)
    await state.set_state(DriverRegState.car_plate)
    await show_screen(
        message.from_user.id,
        "📝 **Регистрация водителя (5/5)**\nВведите **госномер** авто (например: А123ВС77):",
        reply_markup=back_to_main_kb("❌ Отмена"),
    )


@router.message(DriverRegState.car_plate)
async def reg_drv_finish(message: Message, state: FSMContext):
    await safe_delete(message.chat.id, message.message_id)
    data = await state.get_data()
    plate = message.text.upper()
    uid = message.from_user.id
    await state.clear()

    await db.upsert_driver(
        uid, data["full_name"], data["phone"], data["car_model"], data["car_color"], plate, "pending"
    )
    await _show_main_menu(
        uid, prefix="✅ Анкета отправлена администратору на проверку. Мы уведомим вас о решении."
    )

    adm_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Одобрить", callback_data=f"drv_ok_{uid}"),
                InlineKeyboardButton(text="❌ Отклонить", callback_data=f"drv_no_{uid}"),
            ]
        ]
    )
    for adm in ADMIN_IDS:
        try:
            await bot.send_message(
                adm,
                f"🆕 **Заявка водителя**\n"
                f"ID: `{uid}`\n"
                f"ФИО: {data['full_name']}\n"
                f"Тел: {data['phone']}\n"
                f"Авто: {data['car_color']} {data['car_model']} ({plate})",
                parse_mode="Markdown",
                reply_markup=adm_kb,
            )
        except Exception:
            pass


# ================= ВОДИТЕЛЬ: ОПЛАТА СМЕНЫ 24 ЧАСА =================
@router.callback_query(F.data == "pay_shift")
async def pay_shift_start(callback: CallbackQuery, state: FSMContext):
    uid = callback.from_user.id
    if await db.has_pending_shift_payment(uid):
        await callback.answer("⏳ Ваш предыдущий чек ещё проверяется администратором.", show_alert=True)
        return

    _, _, shift_price, _ = await db.get_settings()
    waiting_now, last_hour, _, on_shift, _ = await db.get_demand_stats()
    pay_code = f"TAXI-{random.randint(1000, 9999)}"
    await state.set_state(ShiftPayState.waiting_receipt)
    await state.update_data(pay_code=pay_code, amount=shift_price)

    await show_screen(
        uid,
        f"💳 **Оплата смены на 24 часа**\n\n"
        f"📊 Сейчас ждут такси: **{waiting_now}** | За час: **{last_hour}** | На смене: **{on_shift}**\n\n"
        f"• Сумма: **{int(shift_price)} ₽**\n"
        f"• Реквизиты: {PAYMENT_REQUISITES}\n"
        f"• **Обязательный комментарий к переводу:** `{pay_code}`\n\n"
        "После перевода отправьте сюда **скриншот чека** (фото). Смена откроется только после проверки оплаты администратором.",
        reply_markup=back_to_main_kb("❌ Отмена"),
    )
    await callback.answer()


@router.message(ShiftPayState.waiting_receipt, F.photo)
async def pay_shift_receipt(message: Message, state: FSMContext):
    photo_id = message.photo[-1].file_id
    uid = message.from_user.id
    data = await state.get_data()
    pay_code = data.get("pay_code", "N/A")
    amount = data.get("amount", 0)
    await safe_delete(message.chat.id, message.message_id)
    await state.clear()

    pay_id = await db.create_shift_payment(uid, pay_code, amount)

    await _show_main_menu(
        uid,
        prefix=f"⏳ Чек с кодом `{pay_code}` отправлен на проверку администратору.\nСмена активируется сразу после подтверждения поступления средств.",
    )

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Активировать 24ч", callback_data=f"shift_ok_{pay_id}_{uid}"),
                InlineKeyboardButton(text="❌ Отклонить", callback_data=f"shift_no_{pay_id}_{uid}"),
            ],
            [InlineKeyboardButton(text="🚫 Фейк-чек (забанить)", callback_data=f"shift_ban_{pay_id}_{uid}")],
        ]
    )
    for adm in ADMIN_IDS:
        try:
            await bot.send_photo(
                adm,
                photo=photo_id,
                caption=(
                    f"💰 **Проверка оплаты смены 24ч**\n"
                    f"Водитель: {message.from_user.full_name} (ID `{uid}`)\n"
                    f"Ожидаемая сумма: **{int(amount)} ₽**\n"
                    f"Ожидаемый код в комментарии: `{pay_code}`"
                ),
                parse_mode="Markdown",
                reply_markup=kb,
            )
        except Exception:
            pass


@router.message(ShiftPayState.waiting_receipt)
async def pay_shift_invalid(message: Message):
    await safe_delete(message.chat.id, message.message_id)
    await send_temp_alert(message.from_user.id, "📷 Отправьте именно **фото/скриншот** чека об оплате.")


# ================= ВОДИТЕЛЬ: ПРИНЯТИЕ, ОТКАЗ И ВЫПОЛНЕНИЕ ЗАКАЗА =================
@router.callback_query(F.data.startswith("accept_"))
async def driver_accept_order(callback: CallbackQuery):
    order_id = int(callback.data.split("_")[1])
    drv_id = callback.from_user.id

    drv = await db.get_driver(drv_id)
    if not drv or drv[5] != "approved" or drv[6] <= int(time.time()):
        await callback.answer("❌ Ваша смена не активна. Оплатите смену в кабинете.", show_alert=True)
        return
    if drv[7] == 1:
        await callback.answer("❌ Вы уже выполняете другой заказ.", show_alert=True)
        return

    if not await db.accept_order_atomic(order_id, drv_id):
        await safe_delete(callback.message.chat.id, callback.message.message_id)
        await callback.answer("❌ Заказ уже забрал другой водитель или он отменён.", show_alert=True)
        return

    await cleanup_order_broadcasts(order_id, keep_driver_id=drv_id)
    order = await db.get_order(order_id)
    p_id = order[1]

    await _render_passenger_order(p_id, order)
    if callback.message.message_id != LAST_UI_MSG.get(drv_id):
        await safe_delete(callback.message.chat.id, callback.message.message_id)
    await _render_driver_order(drv_id, order)
    await callback.answer("Заказ принят!")


@router.callback_query(F.data.startswith("decline_"))
async def driver_decline_order(callback: CallbackQuery):
    order_id = int(callback.data.split("_")[1])
    drv_id = callback.from_user.id
    msg_id = callback.message.message_id

    await safe_delete(callback.message.chat.id, msg_id)
    if order_id in ORDER_BROADCASTS:
        ORDER_BROADCASTS[order_id] = [
            (d_id, m_id) for d_id, m_id in ORDER_BROADCASTS[order_id] if d_id != drv_id
        ]
    await callback.answer("Вы отказались от заказа.")


@router.callback_query(F.data.startswith("st_"))
async def order_status_flow(callback: CallbackQuery):
    _, action, order_id_str = callback.data.split("_")
    order_id = int(order_id_str)
    order = await db.get_order(order_id)
    if not order or order[12] == "cancelled":
        await callback.answer("Заказ уже отменён.", show_alert=True)
        return
    _, p_id, drv_id, _, _, _, _, _, _, _, price, _, _ = order

    if action == "arrived":
        await db.set_order_status(order_id, "arrived")
        updated = await db.get_order(order_id)
        await send_temp_alert(p_id, f"📍 Водитель по заказу **#{order_id}** на месте и ждёт вас!", delay=15)
        await _render_passenger_order(p_id, updated)
        await _render_driver_order(drv_id, updated)

    elif action == "start":
        await db.set_order_status(order_id, "in_progress")
        updated = await db.get_order(order_id)
        await send_temp_alert(p_id, f"🛣 Поездка **#{order_id}** началась. Приятной дороги!", delay=10)
        await _render_passenger_order(p_id, updated)
        await _render_driver_order(drv_id, updated)

    elif action == "done":
        await db.set_order_status(order_id, "completed", free_driver_id=drv_id, complete_passenger_id=p_id)
        ACTIVE_DRIVER_MSG.pop(order_id, None)
        await send_temp_alert(drv_id, f"🏁 Заказ **#{order_id}** завершён. К оплате: **{price} ₽**.", delay=8)
        await _show_driver_cabinet(drv_id)

        rate_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text=f"{i} ⭐", callback_data=f"rate_{drv_id}_{i}") for i in range(1, 6)]
            ]
        )
        await show_screen(
            p_id,
            f"🏁 Поездка **#{order_id}** завершена! Итого: **{price} ₽**.\nОцените работу водителя:",
            reply_markup=rate_kb,
        )
    await callback.answer()


@router.callback_query(F.data.startswith("rate_"))
async def rate_driver(callback: CallbackQuery):
    _, drv_id, stars = callback.data.split("_")
    await db.add_driver_rating(int(drv_id), int(stars))
    await _show_main_menu(callback.from_user.id, prefix=f"Спасибо за вашу оценку ({stars} ⭐)!")
    await callback.answer()


# ================= АДМИН-ПАНЕЛЬ, МОНИТОРИНГ, УДАЛЕНИЕ И БЭКАП =================
async def _show_admin_panel(user_id: int):
    km, base, shift, city = await db.get_settings()
    users_count = await db.get_users_count()
    waiting_now, _, last_24h, on_shift, online_free = await db.get_demand_stats()
    await show_screen(
        user_id,
        f"⚙️ **Админ-панель**\n\n"
        f"• Участников бота: **{users_count}**\n"
        f"• Город по умолчанию: **{city}**\n"
        f"• Цена за 1 км: **{km} ₽** | Подача: **{base} ₽**\n"
        f"• Смена 24ч: **{shift} ₽**\n\n"
        f"📊 На смене: **{on_shift}** (свободны: **{online_free}**) | Ждут такси: **{waiting_now}** | За 24ч: **{last_24h}**",
        reply_markup=admin_menu_kb(),
    )


@router.callback_query(F.data == "menu_admin")
async def admin_panel(callback: CallbackQuery):
    if callback.from_user.id not in ADMIN_IDS:
        return
    await _show_admin_panel(callback.from_user.id)
    await callback.answer()


@router.callback_query(F.data == "adm_drivers_online")
async def adm_drivers_online(callback: CallbackQuery):
    if callback.from_user.id not in ADMIN_IDS:
        return
    drivers = await db.get_all_approved_drivers()
    now = int(time.time())

    if not drivers:
        await callback.answer("Одобренных водителей пока нет.", show_alert=True)
        return

    on_shift_lines = []
    off_shift_lines = []
    for uid, name, model, plate, shift_until, is_online, is_busy in drivers:
        if shift_until > now:
            rem_h = (shift_until - now) // 3600
            rem_m = ((shift_until - now) % 3600) // 60
            icon = "🚕 На заказе" if is_busy else ("🟢 Онлайн" if is_online else "⏸ Пауза")
            on_shift_lines.append(f"{icon} | **{name}** ({model}, {plate}) — _{rem_h}ч {rem_m}м_")
        else:
            off_shift_lines.append(f"⚪ {name} ({model}, {plate}) — ID `{uid}`")

    parts = ["👥 **Мониторинг водителей**\n"]
    parts.append(f"**На активной смене ({len(on_shift_lines)}):**")
    parts.extend(on_shift_lines if on_shift_lines else ["_Никого нет на смене_"])
    parts.append(f"\n**Без смены ({len(off_shift_lines)}):**")
    parts.extend(off_shift_lines[:15] if off_shift_lines else ["_Нет_"])

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔄 Обновить список", callback_data="adm_drivers_online")],
            [InlineKeyboardButton(text="◀️ В админ-панель", callback_data="menu_admin")],
        ]
    )
    await show_screen(callback.from_user.id, "\n".join(parts), reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data == "adm_del_drv_list")
async def adm_del_drv_list(callback: CallbackQuery):
    if callback.from_user.id not in ADMIN_IDS:
        return
    drivers = await db.get_all_drivers()
    if not drivers:
        await callback.answer("В базе нет ни одного водителя.", show_alert=True)
        return

    status_icons = {"approved": "🟢", "pending": "⏳", "rejected": "🚫"}
    rows = []
    for uid, name, model, plate, status, _ in drivers:
        icon = status_icons.get(status, "⚪")
        rows.append(
            [InlineKeyboardButton(text=f"🗑 {icon} {name} ({plate})", callback_data=f"adm_del_ask_{uid}")]
        )
    rows.append([InlineKeyboardButton(text="◀️ В админ-панель", callback_data="menu_admin")])

    await show_screen(
        callback.from_user.id,
        "🗑 **Удаление водителя**\n\nВыберите водителя, которого нужно удалить из базы:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm_del_ask_"))
async def adm_del_drv_ask(callback: CallbackQuery):
    if callback.from_user.id not in ADMIN_IDS:
        return
    uid = int(callback.data.split("_")[-1])
    drv = await db.get_driver(uid)
    if not drv:
        await callback.answer("Водитель уже удалён.", show_alert=True)
        return

    name, phone, model, color, plate, _, _, is_busy, _, _, _ = drv
    busy_warn = "\n⚠️ **Внимание:** водитель сейчас на активном заказе!" if is_busy else ""

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ Да, удалить навсегда", callback_data=f"adm_del_do_{uid}")],
            [InlineKeyboardButton(text="◀️ Назад к списку", callback_data="adm_del_drv_list")],
        ]
    )
    await show_screen(
        callback.from_user.id,
        f"❓ **Удалить этого водителя?**\n\n"
        f"👤 {name} (ID `{uid}`)\n"
        f"📞 {phone}\n"
        f"🚗 {color} {model} | **{plate}**{busy_warn}",
        reply_markup=kb,
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm_del_do_"))
async def adm_del_drv_confirm(callback: CallbackQuery):
    if callback.from_user.id not in ADMIN_IDS:
        return
    uid = int(callback.data.split("_")[-1])
    deleted = await db.delete_driver(uid)

    if deleted:
        await send_temp_alert(callback.from_user.id, f"🗑 Водитель ID `{uid}` удалён из базы.")
        try:
            await send_temp_alert(
                uid,
                "ℹ️ Администратор удалил вашу анкету водителя из базы. При необходимости вы можете зарегистрироваться заново.",
                delay=12,
            )
        except Exception:
            pass
    else:
        await callback.answer("Водитель уже был удалён.", show_alert=True)

    await _show_admin_panel(callback.from_user.id)
    await callback.answer()


@router.callback_query(F.data == "adm_backup")
async def adm_backup(callback: CallbackQuery):
    if callback.from_user.id not in ADMIN_IDS:
        return
    await callback.answer("Создаю бэкап базы данных...")
    backup_path = await db.create_backup()
    try:
        await bot.send_document(
            callback.from_user.id,
            document=FSInputFile(backup_path),
            caption=f"📦 Резервная копия БД (`{os.path.basename(backup_path)}`)",
            parse_mode="Markdown",
        )
    finally:
        if os.path.exists(backup_path):
            os.remove(backup_path)


@router.callback_query(F.data == "adm_ban_pass")
async def adm_ban_pass_start(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id not in ADMIN_IDS:
        return
    await state.set_state(AdminState.toggle_ban_passenger)
    await show_screen(
        callback.from_user.id,
        "Введите **Telegram ID** пассажира, чтобы заблокировать или разблокировать его:",
        reply_markup=back_to_main_kb("❌ Отмена"),
    )
    await callback.answer()


@router.message(AdminState.toggle_ban_passenger)
async def adm_ban_pass_save(message: Message, state: FSMContext):
    await safe_delete(message.chat.id, message.message_id)
    if not message.text.strip().isdigit():
        await send_temp_alert(message.from_user.id, "❌ Введите числовой Telegram ID.")
        return
    uid = int(message.text.strip())
    p = await db.get_passenger(uid)
    new_ban = 0 if (p and p[5] == 1) else 1
    await db.set_passenger_ban(uid, new_ban)
    await state.clear()
    status_txt = "🚫 заблокирован" if new_ban else "✅ разблокирован"
    await send_temp_alert(message.from_user.id, f"Пассажир ID `{uid}` {status_txt}.")
    await _show_admin_panel(message.from_user.id)


@router.callback_query(F.data.in_(["adm_km", "adm_base", "adm_shift", "adm_city"]))
async def adm_edit_settings(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id not in ADMIN_IDS:
        return
    mapping = {
        "adm_km": (AdminState.set_km_price, "Введите новую цену за **1 км** (число):"),
        "adm_base": (AdminState.set_base_fare, "Введите новую стоимость **подачи** (число):"),
        "adm_shift": (AdminState.set_shift_price, "Введите новую стоимость **смены 24ч** (число):"),
        "adm_city": (AdminState.set_city, "Введите название **города по умолчанию** (например: Казань):"),
    }
    st, prompt = mapping[callback.data]
    await state.set_state(st)
    await show_screen(callback.from_user.id, prompt, reply_markup=back_to_main_kb("❌ Отмена"))
    await callback.answer()


@router.message(AdminState.set_city)
async def adm_save_city(message: Message, state: FSMContext):
    await safe_delete(message.chat.id, message.message_id)
    city = message.text.strip()
    await db.update_setting("default_city", city)
    await state.clear()
    await send_temp_alert(message.from_user.id, f"✅ Город по умолчанию обновлён: **{city}**")
    await _show_admin_panel(message.from_user.id)


@router.message(AdminState.set_km_price)
@router.message(AdminState.set_base_fare)
@router.message(AdminState.set_shift_price)
async def adm_save_tariff(message: Message, state: FSMContext):
    await safe_delete(message.chat.id, message.message_id)
    try:
        val = float(message.text.replace(",", "."))
    except ValueError:
        await send_temp_alert(message.from_user.id, "❌ Введите корректное число.")
        return

    cur_state = await state.get_state()
    col = {
        AdminState.set_km_price.state: "price_per_km",
        AdminState.set_base_fare.state: "base_fare",
        AdminState.set_shift_price.state: "shift_price",
    }[cur_state]

    await db.update_setting(col, val)
    await state.clear()
    await send_temp_alert(message.from_user.id, f"✅ Настройка обновлена: **{val} ₽**")
    await _show_admin_panel(message.from_user.id)


@router.callback_query(F.data == "adm_add_drv")
async def adm_add_drv_start(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id not in ADMIN_IDS:
        return
    await state.set_state(AdminState.add_driver_manual)
    await show_screen(
        callback.from_user.id,
        "Отправьте данные водителя одной строкой через `;`:\n"
        "`TelegramID; ФИО; Телефон; Марка; Цвет; Госномер`\n\n"
        "Пример: `987654321; Иван Иванов; +79991112233; Kia Rio; Белый; А123ВС77`",
        reply_markup=back_to_main_kb("❌ Отмена"),
    )
    await callback.answer()


@router.message(AdminState.add_driver_manual)
async def adm_add_drv_save(message: Message, state: FSMContext):
    await safe_delete(message.chat.id, message.message_id)
    parts = [p.strip() for p in message.text.split(";")]
    if len(parts) != 6 or not parts[0].isdigit():
        await send_temp_alert(message.from_user.id, "❌ Нужно ровно 6 полей через `;` и числовой TelegramID.")
        return

    uid, name, phone, model, color, plate = int(parts[0]), parts[1], parts[2], parts[3], parts[4], parts[5].upper()
    await db.upsert_driver(uid, name, phone, model, color, plate, status="approved")
    await state.clear()
    await send_temp_alert(message.from_user.id, f"✅ Водитель **{name}** ({plate}) добавлен и одобрен!")
    await _show_admin_panel(message.from_user.id)
    try:
        await send_temp_alert(uid, "🎉 Администратор зарегистрировал вас как водителя! Откройте «🚘 Кабинет водителя».", delay=12)
    except Exception:
        pass


@router.callback_query(F.data == "adm_pending")
async def adm_list_pending(callback: CallbackQuery):
    if callback.from_user.id not in ADMIN_IDS:
        return
    rows = await db.get_pending_drivers()
    if not rows:
        await callback.answer("Новых заявок нет.", show_alert=True)
        return

    for uid, name, phone, model, color, plate in rows:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="✅ Одобрить", callback_data=f"drv_ok_{uid}"),
                    InlineKeyboardButton(text="❌ Отклонить", callback_data=f"drv_no_{uid}"),
                ]
            ]
        )
        await bot.send_message(
            callback.from_user.id,
            f"👤 {name} (ID `{uid}`)\n📞 {phone}\n🚗 {color} {model} ({plate})",
            parse_mode="Markdown",
            reply_markup=kb,
        )
    await callback.answer()


@router.callback_query(F.data.startswith(("drv_ok_", "drv_no_")))
async def adm_driver_decision(callback: CallbackQuery):
    if callback.from_user.id not in ADMIN_IDS:
        return
    action, uid = callback.data.split("_")[1], int(callback.data.split("_")[2])
    new_status = "approved" if action == "ok" else "rejected"
    await db.set_driver_status(uid, new_status)
    await safe_delete(callback.message.chat.id, callback.message.message_id)

    if new_status == "approved":
        await send_temp_alert(callback.from_user.id, f"✅ Водитель ID `{uid}` одобрен.")
        await send_temp_alert(uid, "🎉 Ваша анкета одобрена! Оплатите смену в «🚘 Кабинет водителя».", delay=12)
    else:
        await send_temp_alert(callback.from_user.id, f"❌ Заявка водителя ID `{uid}` отклонена.")
        await send_temp_alert(uid, "🚫 К сожалению, ваша заявка отклонена.", delay=12)
    await callback.answer()


@router.callback_query(F.data.startswith(("shift_ok_", "shift_no_", "shift_ban_")))
async def adm_shift_decision(callback: CallbackQuery):
    if callback.from_user.id not in ADMIN_IDS:
        return
    _, action, pay_id_str, uid_str = callback.data.split("_")
    pay_id, uid = int(pay_id_str), int(uid_str)

    new_status = "approved" if action == "ok" else "rejected"
    if not await db.resolve_shift_payment(pay_id, new_status):
        await safe_delete(callback.message.chat.id, callback.message.message_id)
        await callback.answer("Эта оплата уже обработана.", show_alert=True)
        return

    await safe_delete(callback.message.chat.id, callback.message.message_id)

    if action == "ok":
        await db.extend_driver_shift(uid, hours=24)
        await send_temp_alert(callback.from_user.id, f"✅ Смена на 24ч активирована для ID `{uid}`.")
        await send_temp_alert(uid, "🟢 Оплата подтверждена! Ваша смена активна **24 часа**.", delay=12)
    elif action == "no":
        await send_temp_alert(callback.from_user.id, f"❌ Оплата смены отклонена для ID `{uid}`.")
        await send_temp_alert(uid, "❌ Оплата смены не подтверждена (перевод не найден или неверный код).", delay=12)
    elif action == "ban":
        await db.set_driver_status(uid, "rejected")
        await send_temp_alert(callback.from_user.id, f"🚫 Водитель ID `{uid}` заблокирован за фейковый чек.")
        await send_temp_alert(uid, "🚫 Ваш аккаунт водителя заблокирован за попытку обмана с оплатой смены.", delay=15)
    await callback.answer()


# ================= ЗАПУСК =================
async def main():
    await db.init_db()
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())