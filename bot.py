import asyncio
import logging
import math
import os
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
ADMIN_IDS = [123456789]  # Замените на ваш Telegram ID
PAYMENT_REQUISITES = "Перевод на карту: 2200 0000 0000 0000 (Иван И.)"
NOMINATIM_HEADERS = {"User-Agent": "TelegramTaxiBot/1.0"}

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
router = Router()
dp.include_router(router)

LAST_UI_MSG: dict[int, int] = {}
ORDER_BROADCASTS: dict[int, list[tuple[int, int]]] = {}


# ================= СОСТОЯНИЯ (FSM) =================
class OrderState(StatesGroup):
    from_loc = State()
    to_loc = State()
    comment = State()
    confirm = State()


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


# ================= УТИЛИТЫ ЧИСТОГО ЧАТА =================
async def safe_delete(chat_id: int, msg_id: int | None):
    if not msg_id:
        return
    try:
        await bot.delete_message(chat_id, msg_id)
    except Exception:
        pass


async def delete_later(msg: Message, delay: float = 4.0):
    await asyncio.sleep(delay)
    await safe_delete(msg.chat.id, msg.message_id)


async def send_temp_alert(chat_id: int, text: str, delay: float = 4.5):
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
    """Извлекает (короткий_адрес, город) из ответа Nominatim."""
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
    """По координатам GPS определяет (адрес, город)."""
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
    """
    Ищет координаты по текстовому адресу.
    Сначала пробует с учётом города (если пользователь не указал другой город через запятую),
    затем делает резервный общий поиск.
    """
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
        [InlineKeyboardButton(text="🚘 Кабинет водителя", callback_data="menu_driver")],
    ]
    if user_id in ADMIN_IDS:
        rows.append([InlineKeyboardButton(text="⚙️ Админ-панель", callback_data="menu_admin")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def back_to_main_kb(text="◀️ В главное меню") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=text, callback_data="menu_main")]]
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


def driver_menu_kb(shift_active: bool) -> InlineKeyboardMarkup:
    shift_text = (
        "🟢 Смена активна (продлить +24ч)"
        if shift_active
        else "💳 Оплатить смену (24 часа)"
    )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=shift_text, callback_data="pay_shift")],
            [InlineKeyboardButton(text="✏️ Изменить данные авто", callback_data="reg_driver")],
            [InlineKeyboardButton(text="◀️ В главное меню", callback_data="menu_main")],
        ]
    )


def admin_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="💰 Цена за 1 км", callback_data="adm_km"),
                InlineKeyboardButton(text="🚦 Подача", callback_data="adm_base"),
            ],
            [
                InlineKeyboardButton(text="🕒 Смена 24ч", callback_data="adm_shift"),
                InlineKeyboardButton(text="🏙 Город", callback_data="adm_city"),
            ],
            [InlineKeyboardButton(text="➕ Добавить водителя вручную", callback_data="adm_add_drv")],
            [InlineKeyboardButton(text="📋 Заявки водителей", callback_data="adm_pending")],
            [InlineKeyboardButton(text="📦 Скачать бэкап БД", callback_data="adm_backup")],
            [InlineKeyboardButton(text="◀️ В главное меню", callback_data="menu_main")],
        ]
    )


# ================= СТАРТ И ГЛАВНОЕ МЕНЮ =================
@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await safe_delete(message.chat.id, message.message_id)
    await show_screen(
        message.from_user.id,
        "🚕 **Сервис заказа такси**\n\nВыберите нужный раздел:",
        reply_markup=main_menu_kb(message.from_user.id),
        force_new=True,
    )


@router.callback_query(F.data == "menu_main")
async def cb_main_menu(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await show_screen(
        callback.from_user.id,
        "🚕 **Сервис заказа такси**\n\nВыберите нужный раздел:",
        reply_markup=main_menu_kb(callback.from_user.id),
    )
    await callback.answer()


@router.message(F.text == "❌ Отмена")
async def msg_cancel(message: Message, state: FSMContext):
    await state.clear()
    await safe_delete(message.chat.id, message.message_id)
    await hide_reply_kb(message.from_user.id)
    await show_screen(
        message.from_user.id,
        "🚕 **Сервис заказа такси**\n\nДействие отменено. Выберите раздел:",
        reply_markup=main_menu_kb(message.from_user.id),
        force_new=True,
    )


# ================= ПАССАЖИР: ЗАКАЗ ТАКСИ (GPS + РУЧНОЙ ВВОД) =================
@router.callback_query(F.data == "menu_order")
async def start_order(callback: CallbackQuery, state: FSMContext):
    _, _, _, default_city = await db.get_settings()
    await state.set_state(OrderState.from_loc)
    await show_screen(
        callback.from_user.id,
        f"📍 **Откуда вас забрать?**\n\n"
        f"• Нажмите кнопку ниже, чтобы отправить GPS\n"
        f"• Или **напишите адрес вручную** (например: `Ленина 15`)\n\n"
        f"_Город по умолчанию: {default_city}. Для другого города укажите его через запятую._",
        reply_markup=location_reply_kb(),
        force_new=True,
    )
    await callback.answer()


async def _proceed_to_destination(user_id: int, state: FSMContext, lat: float, lon: float, address: str, city: str):
    await state.update_data(
        from_lat=lat, from_lon=lon, from_address=address, detected_city=city
    )
    await state.set_state(OrderState.to_loc)
    city_note = f" (город: {city})" if city else ""
    await show_screen(
        user_id,
        f"📍 Откуда: **{address}**{city_note}\n\n"
        f"🏁 **Куда поедем?**\n"
        f"Напишите адрес текстом (например: `Пушкина 10`) или отправьте точку через **📎 → Геопозиция**.",
        reply_markup=back_to_main_kb("❌ Отмена"),
        force_new=True,
    )


@router.message(OrderState.from_loc, F.location)
async def order_from_gps(message: Message, state: FSMContext):
    await safe_delete(message.chat.id, message.message_id)
    await hide_reply_kb(message.from_user.id)
    lat, lon = message.location.latitude, message.location.longitude
    address, city = await reverse_geocode(lat, lon)
    await _proceed_to_destination(message.from_user.id, state, lat, lon, address, city)


@router.message(OrderState.from_loc, F.text)
async def order_from_text(message: Message, state: FSMContext):
    await safe_delete(message.chat.id, message.message_id)
    _, _, _, default_city = await db.get_settings()
    res = await forward_geocode(message.text.strip(), default_city)
    if not res:
        await send_temp_alert(
            message.from_user.id,
            "❌ Адрес не найден. Попробуйте написать точнее, например: `ул. Ленина 15` или `Город, улица дом`.",
        )
        return
    await hide_reply_kb(message.from_user.id)
    lat, lon, address, city = res
    await _proceed_to_destination(message.from_user.id, state, lat, lon, address, city or default_city)


async def _proceed_to_comment(user_id: int, state: FSMContext, to_lat: float, to_lon: float, to_address: str):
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
    await state.set_state(OrderState.comment)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⏭ Пропустить комментарий", callback_data="skip_comment")],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="menu_main")],
        ]
    )
    await show_screen(
        user_id,
        f"📍 Откуда: **{data['from_address']}**\n"
        f"🏁 Куда: **{to_address}**\n"
        f"📏 Расстояние: **{dist_km} км** (~{duration_min} мин)\n"
        f"💵 Стоимость: **{total_price} ₽**\n\n"
        "Напишите комментарий для водителя (подъезд, детское кресло) или нажмите «Пропустить»:",
        reply_markup=kb,
    )


@router.message(OrderState.to_loc, F.location)
async def order_to_gps(message: Message, state: FSMContext):
    await safe_delete(message.chat.id, message.message_id)
    lat, lon = message.location.latitude, message.location.longitude
    address, _ = await reverse_geocode(lat, lon)
    await _proceed_to_comment(message.from_user.id, state, lat, lon, address)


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
            f"❌ Адрес не найден (ищем в г. {city_hint}). Попробуйте уточнить улицу и дом или отправьте точку на карте.",
        )
        return
    lat, lon, address, _ = res
    await _proceed_to_comment(message.from_user.id, state, lat, lon, address)


async def show_order_confirm(user_id: int, state: FSMContext, comment: str):
    await state.update_data(comment=comment)
    data = await state.get_data()
    await state.set_state(OrderState.confirm)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ Подтвердить и вызвать", callback_data="confirm_order")],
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

    order_id = await db.create_order(callback.from_user.id, callback.from_user.full_name, data)
    active_drivers = await db.get_active_free_drivers()

    if not active_drivers:
        await db.cancel_searching_order(order_id)
        await show_screen(
            callback.from_user.id,
            "⚠️ Сейчас нет свободных водителей на линии. Попробуйте чуть позже.",
            reply_markup=main_menu_kb(callback.from_user.id),
        )
        await callback.answer()
        return

    cancel_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отменить поиск", callback_data=f"pass_cancel_{order_id}")]
        ]
    )
    await show_screen(
        callback.from_user.id,
        f"🔎 Заказ **#{order_id}** создан!\n"
        f"📍 {data['from_address']} → {data['to_address']}\n"
        f"Ищем свободную машину поблизости...",
        reply_markup=cancel_kb,
    )
    await callback.answer()

    order_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ Принять заказ", callback_data=f"accept_{order_id}")]
        ]
    )
    text = (
        f"🔔 **Новый заказ #{order_id}**\n"
        f"📍 Откуда: {data['from_address']}\n"
        f"🏁 Куда: {data['to_address']}\n"
        f"📏 Расстояние: {data['distance_km']} км | 💵 **{data['price']} ₽**\n"
        f"💬 Комментарий: {data['comment']}\n"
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


@router.callback_query(F.data.startswith("pass_cancel_"))
async def passenger_cancel(callback: CallbackQuery):
    order_id = int(callback.data.split("_")[-1])
    if await db.cancel_searching_order(order_id):
        await cleanup_order_broadcasts(order_id)
        await show_screen(
            callback.from_user.id,
            f"❌ Заказ **#{order_id}** отменён.",
            reply_markup=main_menu_kb(callback.from_user.id),
        )
    else:
        await callback.answer("Заказ уже принят водителем или завершён.", show_alert=True)


# ================= ВОДИТЕЛЬ: КАБИНЕТ И РЕГИСТРАЦИЯ =================
@router.callback_query(F.data == "menu_driver")
async def driver_cabinet(callback: CallbackQuery):
    uid = callback.from_user.id
    drv = await db.get_driver(uid)

    if not drv:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="📝 Зарегистрироваться водителем", callback_data="reg_driver")],
                [InlineKeyboardButton(text="◀️ В главное меню", callback_data="menu_main")],
            ]
        )
        await show_screen(uid, "Вы ещё не зарегистрированы как водитель.", reply_markup=kb)
        await callback.answer()
        return

    full_name, phone, model, color, plate, status, shift_until, _, r_sum, r_cnt = drv
    rating = round(r_sum / max(1, r_cnt), 2)

    if status == "pending":
        await show_screen(uid, "⏳ Ваша заявка на рассмотрении у администратора.", reply_markup=back_to_main_kb())
        await callback.answer()
        return
    if status == "rejected":
        await show_screen(uid, "🚫 Ваша заявка отклонена администратором.", reply_markup=back_to_main_kb())
        await callback.answer()
        return

    now = int(time.time())
    shift_active = shift_until > now
    rem_h = max(0, (shift_until - now) // 3600)
    rem_m = max(0, ((shift_until - now) % 3600) // 60)
    shift_text = (
        f"🟢 Активна (осталось {rem_h}ч {rem_m}м)"
        if shift_active
        else "🔴 Не оплачена (заказы не приходят)"
    )

    await show_screen(
        uid,
        f"🚘 **Кабинет водителя**\n\n"
        f"👤 {full_name} (⭐ {rating})\n"
        f"📞 {phone}\n"
        f"🚗 Авто: {color} {model} | **{plate}**\n"
        f"🕒 Смена: {shift_text}",
        reply_markup=driver_menu_kb(shift_active),
    )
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
    await show_screen(
        uid,
        "✅ Анкета отправлена администратору на проверку. Мы уведомим вас о решении.",
        reply_markup=main_menu_kb(uid),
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
    _, _, shift_price, _ = await db.get_settings()
    await state.set_state(ShiftPayState.waiting_receipt)
    await show_screen(
        callback.from_user.id,
        f"💳 **Оплата смены на 24 часа**\n"
        f"Сумма: **{int(shift_price)} ₽**\n"
        f"{PAYMENT_REQUISITES}\n\n"
        "После перевода отправьте сюда **скриншот чека** (фото) для активации смены:",
        reply_markup=back_to_main_kb("❌ Отмена"),
    )
    await callback.answer()


@router.message(ShiftPayState.waiting_receipt, F.photo)
async def pay_shift_receipt(message: Message, state: FSMContext):
    photo_id = message.photo[-1].file_id
    uid = message.from_user.id
    await safe_delete(message.chat.id, message.message_id)
    await state.clear()

    await show_screen(
        uid,
        "⏳ Чек отправлен администратору. После подтверждения смена активируется на 24 часа.",
        reply_markup=main_menu_kb(uid),
    )

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Активировать 24ч", callback_data=f"shift_ok_{uid}"),
                InlineKeyboardButton(text="❌ Отклонить", callback_data=f"shift_no_{uid}"),
            ]
        ]
    )
    for adm in ADMIN_IDS:
        try:
            await bot.send_photo(
                adm,
                photo=photo_id,
                caption=f"💰 Оплата смены 24ч от водителя ID `{uid}` ({message.from_user.full_name})",
                parse_mode="Markdown",
                reply_markup=kb,
            )
        except Exception:
            pass


@router.message(ShiftPayState.waiting_receipt)
async def pay_shift_invalid(message: Message):
    await safe_delete(message.chat.id, message.message_id)
    await send_temp_alert(message.from_user.id, "📷 Отправьте именно **фото/скриншот** чека об оплате.")


# ================= ВОДИТЕЛЬ: ВЫПОЛНЕНИЕ ЗАКАЗА =================
@router.callback_query(F.data.startswith("accept_"))
async def driver_accept_order(callback: CallbackQuery):
    order_id = int(callback.data.split("_")[1])
    drv_id = callback.from_user.id

    if not await db.accept_order_atomic(order_id, drv_id):
        await safe_delete(callback.message.chat.id, callback.message.message_id)
        await callback.answer("❌ Заказ уже забрал другой водитель или он отменён.", show_alert=True)
        return

    # Удаляем карточку заказа у всех остальных водителей
    await cleanup_order_broadcasts(order_id, keep_driver_id=drv_id)

    order = await db.get_order(order_id)
    p_id, _, f_lat, f_lon, f_addr, t_lat, t_lon, t_addr, _, price, comment, _ = order
    drv = await db.get_driver(drv_id)
    d_name, d_phone, model, color, plate, _, _, _, r_sum, r_cnt = drv
    rating = round(r_sum / max(1, r_cnt), 2)

    await show_screen(
        p_id,
        f"🚕 **Машина найдена! Заказ #{order_id}**\n\n"
        f"🚗 Авто: **{color} {model}**\n"
        f"🔢 Госномер: **{plate}**\n"
        f"👤 Водитель: {d_name} (⭐ {rating})\n"
        f"📞 Телефон: {d_phone}\n"
        f"💵 Стоимость: **{price} ₽**",
        reply_markup=None,
    )

    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="📍 Я на месте", callback_data=f"st_arrived_{order_id}")]]
    )
    await callback.message.edit_text(
        f"✅ Вы приняли заказ **#{order_id}** ({price} ₽)\n"
        f"📍 Откуда: {f_addr}\n"
        f"🏁 Куда: {t_addr}\n"
        f"💬 Комментарий: {comment}\n"
        f"🗺 [Навигатор до пассажира](https://maps.google.com/?q={f_lat},{f_lon}) | "
        f"[Точка Б](https://maps.google.com/?q={t_lat},{t_lon})",
        parse_mode="Markdown",
        reply_markup=kb,
        disable_web_page_preview=True,
    )
    await callback.answer()


@router.callback_query(F.data.startswith("st_"))
async def order_status_flow(callback: CallbackQuery):
    _, action, order_id_str = callback.data.split("_")
    order_id = int(order_id_str)
    order = await db.get_order(order_id)
    if not order:
        return
    p_id, drv_id, _, _, _, _, _, _, _, price, _, _ = order

    if action == "arrived":
        await db.set_order_status(order_id, "arrived")
        await send_temp_alert(p_id, f"📍 Водитель по заказу **#{order_id}** на месте и ждёт вас!", delay=15)
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="▶️ Начать поездку", callback_data=f"st_start_{order_id}")]]
        )
        await callback.message.edit_reply_markup(reply_markup=kb)

    elif action == "start":
        await db.set_order_status(order_id, "in_progress")
        await send_temp_alert(p_id, f"🛣 Поездка **#{order_id}** началась. Приятной дороги!", delay=10)
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🏁 Завершить поездку", callback_data=f"st_done_{order_id}")]]
        )
        await callback.message.edit_reply_markup(reply_markup=kb)

    elif action == "done":
        await db.set_order_status(order_id, "completed", free_driver_id=drv_id)
        await safe_delete(callback.message.chat.id, callback.message.message_id)
        await send_temp_alert(drv_id, f"🏁 Заказ **#{order_id}** завершён. К оплате: **{price} ₽**.", delay=8)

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
    await show_screen(
        callback.from_user.id,
        f"Спасибо за вашу оценку ({stars} ⭐)!\n\n🚕 **Сервис заказа такси**",
        reply_markup=main_menu_kb(callback.from_user.id),
    )
    await callback.answer()


# ================= АДМИН-ПАНЕЛЬ И БЭКАП БД =================
async def _show_admin_panel(user_id: int):
    km, base, shift, city = await db.get_settings()
    await show_screen(
        user_id,
        f"⚙️ **Админ-панель**\n\n"
        f"• Город по умолчанию: **{city}**\n"
        f"• Цена за 1 км: **{km} ₽**\n"
        f"• Подача: **{base} ₽**\n"
        f"• Смена 24ч: **{shift} ₽**",
        reply_markup=admin_menu_kb(),
    )


@router.callback_query(F.data == "menu_admin")
async def admin_panel(callback: CallbackQuery):
    if callback.from_user.id not in ADMIN_IDS:
        return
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
            caption=f"📦 Резервная копия базы данных (`{os.path.basename(backup_path)}`)",
            parse_mode="Markdown",
        )
    finally:
        if os.path.exists(backup_path):
            os.remove(backup_path)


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


@router.callback_query(F.data.startswith(("shift_ok_", "shift_no_")))
async def adm_shift_decision(callback: CallbackQuery):
    if callback.from_user.id not in ADMIN_IDS:
        return
    action, uid = callback.data.split("_")[1], int(callback.data.split("_")[2])
    await safe_delete(callback.message.chat.id, callback.message.message_id)

    if action == "ok":
        await db.extend_driver_shift(uid, hours=24)
        await send_temp_alert(callback.from_user.id, f"✅ Смена на 24ч активирована для ID `{uid}`.")
        await send_temp_alert(uid, "🟢 Оплата подтверждена! Ваша смена активна **24 часа**.", delay=12)
    else:
        await send_temp_alert(callback.from_user.id, f"❌ Оплата смены отклонена для ID `{uid}`.")
        await send_temp_alert(uid, "❌ Оплата смены не подтверждена. Свяжитесь с администратором.", delay=12)
    await callback.answer()


# ================= ЗАПУСК =================
async def main():
    await db.init_db()
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())