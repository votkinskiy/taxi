import asyncio
import json
import logging
import math
import os
import random
import re
import time
import aiohttp
from vkbottle import (
    BaseStateGroup,
    Bot,
    Callback,
    DocMessagesUploader,
    GroupEventType,
    GroupTypes,
    Keyboard,
    KeyboardButtonColor,
    Location,
    Text,
)
from vkbottle.bot import Message

import database as db

# ================= НАСТРОЙКИ ИЗ ПЕРЕМЕННЫХ ОКРУЖЕНИЯ (ENV) =================
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("vk_taxi_bot")

VK_TOKEN = os.getenv("VK_TOKEN", "").strip()
ADMIN_IDS = [
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
]
PAYMENT_REQUISITES = os.getenv(
    "PAYMENT_REQUISITES",
    "Реквизиты уточняйте у администратора",
).strip()

if not VK_TOKEN:
    raise RuntimeError("Не задана переменная окружения VK_TOKEN в настройках хостинга!")
if not ADMIN_IDS:
    logger.warning("Переменная ADMIN_IDS не задана или пуста — админ-панель будет скрыта.")
else:
    logger.info("Загружены ADMIN_IDS: %s", ADMIN_IDS)

NOMINATIM_HEADERS = {"User-Agent": "TaxoletVotkinskBot/1.0 (https://vk.com)"}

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

bot = Bot(token=VK_TOKEN)

LAST_UI_MSG: dict[int, int] = {}
ORDER_BROADCASTS: dict[int, list[tuple[int, int]]] = {}
ACTIVE_DRIVER_MSG: dict[int, tuple[int, int]] = {}
USER_CTX: dict[int, dict] = {}
USER_NAMES: dict[int, str] = {}


# ================= СОСТОЯНИЯ (FSM) =================
class PassengerVerifyState(BaseStateGroup):
    WAITING_PHONE = "pass_wait_phone"


class OrderState(BaseStateGroup):
    FROM_LOC = "ord_from"
    TO_LOC = "ord_to"
    COMMENT = "ord_comment"
    CONFIRM = "ord_confirm"


class ChatState(BaseStateGroup):
    WRITING = "chat_writing"


class DriverRegState(BaseStateGroup):
    FULL_NAME = "drv_name"
    PHONE = "drv_phone"
    CAR_MODEL = "drv_model"
    CAR_COLOR = "drv_color"
    CAR_PLATE = "drv_plate"


class ShiftPayState(BaseStateGroup):
    WAITING_RECEIPT = "shift_receipt"


class AdminState(BaseStateGroup):
    SET_KM_PRICE = "adm_km"
    SET_BASE_FARE = "adm_base"
    SET_SHIFT_PRICE = "adm_shift"
    SET_CITY = "adm_city"
    ADD_DRIVER_MANUAL = "adm_add_drv"
    TOGGLE_BAN_PASSENGER = "adm_ban_pass"


# ================= УТИЛИТЫ ВК И ЧИСТОГО ЧАТА =================
async def get_user_name(user_id: int) -> str:
    if user_id in USER_NAMES:
        return USER_NAMES[user_id]
    try:
        users = await bot.api.users.get(user_ids=[user_id])
        if users:
            name = f"{users[0].first_name} {users[0].last_name}".strip()
            USER_NAMES[user_id] = name
            return name
    except Exception:
        pass
    return f"Пользователь {user_id}"


async def clear_state(user_id: int):
    try:
        await bot.state_dispenser.delete(user_id)
    except Exception:
        pass


async def safe_delete(peer_id: int, msg_id: int | None):
    if not msg_id:
        return
    try:
        await bot.api.messages.delete(message_ids=[msg_id], delete_for_all=True)
    except Exception:
        pass


async def delete_later(peer_id: int, msg_id: int, delay: float = 5.0):
    await asyncio.sleep(delay)
    await safe_delete(peer_id, msg_id)


async def send_temp_alert(user_id: int, text: str, delay: float = 5.0):
    try:
        msg_id = await bot.api.messages.send(
            peer_id=user_id, message=text, random_id=0, dont_parse_links=True
        )
        asyncio.create_task(delete_later(user_id, msg_id, delay))
    except Exception:
        logger.exception("Ошибка отправки send_temp_alert для user_id=%s", user_id)


async def answer_event(event: GroupTypes.MessageEvent, text: str | None = None):
    event_data = json.dumps({"type": "show_snackbar", "text": text[:90]}) if text else None
    try:
        await bot.api.messages.send_message_event_answer(
            event_id=event.object.event_id,
            user_id=event.object.user_id,
            peer_id=event.object.peer_id,
            event_data=event_data,
        )
    except Exception:
        pass


async def show_screen(
    user_id: int,
    text: str,
    keyboard: str | None = None,
    force_new: bool = False,
    is_reply_kb: bool = False,
) -> int | None:
    prev_id = LAST_UI_MSG.get(user_id)
    if not force_new and not is_reply_kb and prev_id:
        try:
            await bot.api.messages.edit(
                peer_id=user_id,
                message_id=prev_id,
                message=text,
                keyboard=keyboard,
                dont_parse_links=True,
            )
            return prev_id
        except Exception as e:
            logger.warning("Не удалось отредактировать сообщение %s: %s", prev_id, e)

    await safe_delete(user_id, prev_id)
    try:
        msg_id = await bot.api.messages.send(
            peer_id=user_id,
            message=text,
            keyboard=keyboard,
            random_id=0,
            dont_parse_links=True,
        )
        LAST_UI_MSG[user_id] = msg_id
        return msg_id
    except Exception:
        logger.exception("Ошибка отправки сообщения в show_screen для user_id=%s", user_id)
        return None


async def cleanup_order_broadcasts(order_id: int, keep_driver_id: int | None = None):
    sent_list = ORDER_BROADCASTS.pop(order_id, [])
    for drv_id, msg_id in sent_list:
        if drv_id != keep_driver_id:
            await safe_delete(drv_id, msg_id)


# ================= ГЕОКОДИРОВАНИЕ И МАРШРУТЫ =================
def extract_geo_coords(message: Message) -> tuple[float, float] | None:
    if not message.geo or not message.geo.coordinates:
        return None
    coords = message.geo.coordinates
    if isinstance(coords, dict):
        return float(coords["latitude"]), float(coords["longitude"])
    return float(coords.latitude), float(coords.longitude)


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
    except Exception as e:
        logger.warning("Ошибка reverse_geocode (%s, %s): %s", lat, lon, e)
    return f"{round(lat, 5)}, {round(lon, 5)}", ""


async def forward_geocode(query: str, city_hint: str) -> tuple[float, float, str, str] | None:
    queries_to_try = [query] if "," in query else [f"{city_hint}, {query}", query]

    async with aiohttp.ClientSession(headers=NOMINATIM_HEADERS) as session:
        # 1. Основной поиск через Nominatim
        for q in queries_to_try:
            try:
                params = {"q": q, "format": "json", "addressdetails": 1, "limit": 1, "accept-language": "ru"}
                async with session.get(
                    "https://nominatim.openstreetmap.org/search",
                    params=params,
                    timeout=aiohttp.ClientTimeout(total=6),
                ) as resp:
                    if resp.status == 200:
                        items = await resp.json()
                        if items:
                            item = items[0]
                            short_addr, detected_city = _format_osm_address(item)
                            return float(item["lat"]), float(item["lon"]), short_addr, detected_city
            except Exception as e:
                logger.warning("Ошибка Nominatim (%s): %s", q, e)

        # 2. Резервный поиск через Photon (OpenStreetMap)
        for q in queries_to_try:
            try:
                async with session.get(
                    "https://photon.komoot.io/api/",
                    params={"q": q, "limit": 1},
                    timeout=aiohttp.ClientTimeout(total=6),
                ) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        features = data.get("features") or []
                        if features:
                            feat = features[0]
                            lon, lat = feat["geometry"]["coordinates"]
                            props = feat.get("properties", {})
                            city = props.get("city") or props.get("town") or props.get("county") or city_hint
                            street = props.get("street") or props.get("name") or ""
                            house = props.get("housenumber") or ""
                            parts = [p for p in [city, street, house] if p]
                            return float(lat), float(lon), ", ".join(parts) or q, city
            except Exception as e:
                logger.warning("Ошибка Photon (%s): %s", q, e)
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
    except Exception as e:
        logger.warning("Ошибка OSRM: %s", e)
    dist = haversine_km(lat1, lon1, lat2, lon2)
    return dist, max(2, round(dist * 2))


# ================= КЛАВИАТУРЫ ВК =================
def main_menu_kb(user_id: int) -> str:
    kb = Keyboard(inline=True)
    kb.add(Callback("🚕 Вызвать такси", {"cmd": "menu_order"}), color=KeyboardButtonColor.POSITIVE)
    kb.row()
    kb.add(Callback("📋 Мой активный заказ", {"cmd": "pass_active_order"}))
    kb.row()
    kb.add(Callback("🚘 Кабинет водителя", {"cmd": "menu_driver"}), color=KeyboardButtonColor.PRIMARY)
    if user_id in ADMIN_IDS:
        kb.row()
        kb.add(Callback("⚙️ Админ-панель", {"cmd": "menu_admin"}))
    return kb.get_json()


def back_to_main_kb(text: str = "◀️ В главное меню") -> str:
    kb = Keyboard(inline=True)
    kb.add(Callback(text, {"cmd": "menu_main"}))
    return kb.get_json()


def location_reply_kb(show_back: bool = False) -> str:
    kb = Keyboard(one_time=True, inline=False)
    kb.add(Location())
    kb.row()
    if show_back:
        kb.add(Text("⬅️ Назад"), color=KeyboardButtonColor.PRIMARY)
    kb.add(Text("❌ Отмена"), color=KeyboardButtonColor.NEGATIVE)
    return kb.get_json()


def driver_menu_kb(shift_active: bool, is_online: bool) -> str:
    kb = Keyboard(inline=True)
    kb.add(Callback("🔥 Радар заказов (спрос)", {"cmd": "drv_radar"}), color=KeyboardButtonColor.PRIMARY)
    kb.row()
    kb.add(Callback("📋 Мой активный заказ", {"cmd": "drv_active_order"}))
    kb.row()
    if shift_active:
        label = "🟢 На линии (пауза)" if is_online else "⏸ Пауза (выйти на линию)"
        color = KeyboardButtonColor.POSITIVE if is_online else KeyboardButtonColor.SECONDARY
        kb.add(Callback(label, {"cmd": "drv_toggle_online"}), color=color)
        kb.row()
        kb.add(Callback("💳 Продлить смену (+24ч)", {"cmd": "pay_shift"}))
    else:
        kb.add(Callback("💳 Оплатить смену (24ч)", {"cmd": "pay_shift"}), color=KeyboardButtonColor.POSITIVE)
    kb.row()
    kb.add(Callback("✏️ Изменить авто", {"cmd": "reg_driver"}))
    kb.add(Callback("◀️ Меню", {"cmd": "menu_main"}))
    return kb.get_json()


def driver_active_order_kb(order_id: int, status: str) -> str:
    kb = Keyboard(inline=True)
    if status == "accepted":
        kb.add(Callback("📍 Я на месте", {"cmd": "st", "act": "arrived", "oid": order_id}), color=KeyboardButtonColor.POSITIVE)
        kb.row()
    elif status == "arrived":
        kb.add(Callback("▶️ Начать поездку", {"cmd": "st", "act": "start", "oid": order_id}), color=KeyboardButtonColor.POSITIVE)
        kb.row()
    elif status == "in_progress":
        kb.add(Callback("🏁 Завершить поездку", {"cmd": "st", "act": "done", "oid": order_id}), color=KeyboardButtonColor.POSITIVE)
        kb.row()

    kb.add(Callback("💬 Написать пассажиру", {"cmd": "chat_open", "oid": order_id}), color=KeyboardButtonColor.PRIMARY)
    kb.row()
    if status in ("accepted", "arrived"):
        kb.add(Callback("❌ Отменить заказ", {"cmd": "dcancel_menu", "oid": order_id}), color=KeyboardButtonColor.NEGATIVE)
        kb.row()
    kb.add(Callback("◀️ В кабинет водителя", {"cmd": "menu_driver"}))
    return kb.get_json()


def passenger_active_order_kb(order_id: int, status: str) -> str:
    kb = Keyboard(inline=True)
    if status == "searching":
        kb.add(Callback("❌ Отменить поиск", {"cmd": "pass_cancel", "oid": order_id}), color=KeyboardButtonColor.NEGATIVE)
        kb.row()
    elif status in ("accepted", "arrived"):
        kb.add(Callback("💬 Написать водителю", {"cmd": "chat_open", "oid": order_id}), color=KeyboardButtonColor.PRIMARY)
        kb.row()
        kb.add(Callback("❌ Отменить поездку", {"cmd": "pcancel_menu", "oid": order_id}), color=KeyboardButtonColor.NEGATIVE)
        kb.row()
    elif status == "in_progress":
        kb.add(Callback("💬 Написать водителю", {"cmd": "chat_open", "oid": order_id}), color=KeyboardButtonColor.PRIMARY)
        kb.row()
    kb.add(Callback("◀️ В главное меню", {"cmd": "menu_main"}))
    return kb.get_json()


def admin_menu_kb() -> str:
    kb = Keyboard(inline=True)
    kb.add(Callback("👥 Водители на смене / Онлайн", {"cmd": "adm_drivers_online"}), color=KeyboardButtonColor.PRIMARY)
    kb.row()
    kb.add(Callback("💰 Тарифы и город", {"cmd": "adm_tariffs"}))
    kb.row()
    kb.add(Callback("➕ Добавить", {"cmd": "adm_add_drv"}), color=KeyboardButtonColor.POSITIVE)
    kb.add(Callback("🗑 Удалить", {"cmd": "adm_del_drv_list", "p": 0}), color=KeyboardButtonColor.NEGATIVE)
    kb.row()
    kb.add(Callback("📋 Заявки", {"cmd": "adm_pending"}))
    kb.add(Callback("🚫 Бан пасс.", {"cmd": "adm_ban_pass"}))
    kb.row()
    kb.add(Callback("📦 Скачать бэкап БД", {"cmd": "adm_backup"}))
    kb.row()
    kb.add(Callback("◀️ В главное меню", {"cmd": "menu_main"}))
    return kb.get_json()


def admin_tariffs_kb() -> str:
    kb = Keyboard(inline=True)
    kb.add(Callback("💰 Цена за 1 км", {"cmd": "adm_edit", "f": "km"}))
    kb.add(Callback("🚦 Подача", {"cmd": "adm_edit", "f": "base"}))
    kb.row()
    kb.add(Callback("🕒 Смена 24ч", {"cmd": "adm_edit", "f": "shift"}))
    kb.add(Callback("🏙 Город", {"cmd": "adm_edit", "f": "city"}))
    kb.row()
    kb.add(Callback("◀️ В админ-панель", {"cmd": "menu_admin"}))
    return kb.get_json()


# ================= ЭКРАНЫ ИНТЕРФЕЙСА =================
async def _show_main_menu(user_id: int, prefix: str = "", force_new: bool = False):
    users_count = await db.get_users_count()
    _, _, _, _, online_free = await db.get_demand_stats()
    header = f"{prefix}\n\n" if prefix else ""
    await show_screen(
        user_id,
        f"{header}🚕 Таксолёт — сервис заказа такси\n"
        f"👥 Участников бота: {users_count} | 🟢 Свободных машин: {online_free}\n\n"
        f"Выберите нужный раздел:",
        keyboard=main_menu_kb(user_id),
        force_new=force_new,
    )


async def _render_passenger_order(user_id: int, order):
    o_id, _, drv_id, _, _, f_addr, _, _, t_addr, dist, price, comment, status = order
    st_label = STATUS_LABELS.get(status, status)

    if status == "searching" or not drv_id:
        text = (
            f"📋 Активный заказ #{o_id}\n"
            f"Статус: {st_label}\n\n"
            f"📍 Откуда: {f_addr}\n"
            f"🏁 Куда: {t_addr}\n"
            f"📏 Дистанция: {dist} км | 💵 {price} ₽\n"
            f"💬 Комментарий: {comment}"
        )
    else:
        drv = await db.get_driver(drv_id)
        d_name, d_phone, model, color, plate, _, _, _, _, r_sum, r_cnt = drv
        rating = round(r_sum / max(1, r_cnt), 2)
        text = (
            f"📋 Активный заказ #{o_id}\n"
            f"Статус: {st_label}\n\n"
            f"🚗 Авто: {color} {model} | {plate}\n"
            f"👤 Водитель: {d_name} (⭐ {rating})\n"
            f"📞 Телефон: {d_phone}\n"
            f"📍 {f_addr} → {t_addr}\n"
            f"💵 Стоимость: {price} ₽"
        )
    await show_screen(user_id, text, keyboard=passenger_active_order_kb(o_id, status))


async def _render_driver_order(driver_id: int, order):
    o_id, p_id, _, f_lat, f_lon, f_addr, t_lat, t_lon, t_addr, dist, price, comment, status = order
    p_info = await db.get_passenger(p_id)
    p_phone = p_info[1] if p_info else "Не указан"
    st_label = STATUS_LABELS.get(status, status)

    text = (
        f"📋 Активный заказ #{o_id} ({price} ₽)\n"
        f"Статус: {st_label}\n\n"
        f"📞 Телефон пассажира: {p_phone}\n"
        f"📍 Откуда: {f_addr}\n"
        f"🏁 Куда: {t_addr}\n"
        f"📏 Дистанция: {dist} км\n"
        f"💬 Комментарий: {comment}\n"
        f"🗺 Точка А: https://maps.google.com/?q={f_lat},{f_lon}\n"
        f"🏁 Точка Б: https://maps.google.com/?q={t_lat},{t_lon}"
    )
    msg_id = await show_screen(driver_id, text, keyboard=driver_active_order_kb(o_id, status))
    if msg_id:
        ACTIVE_DRIVER_MSG[o_id] = (driver_id, msg_id)


async def _show_driver_cabinet(uid: int):
    drv = await db.get_driver(uid)
    if not drv:
        kb = Keyboard(inline=True)
        kb.add(Callback("📝 Зарегистрироваться", {"cmd": "reg_driver"}), color=KeyboardButtonColor.POSITIVE)
        kb.row()
        kb.add(Callback("◀️ В главное меню", {"cmd": "menu_main"}))
        await show_screen(uid, "Вы ещё не зарегистрированы как водитель.", keyboard=kb.get_json())
        return

    full_name, phone, model, color, plate, status, shift_until, is_busy, is_online, r_sum, r_cnt = drv
    rating = round(r_sum / max(1, r_cnt), 2)

    if status == "pending":
        await show_screen(uid, "⏳ Ваша заявка на рассмотрении у администратора.", keyboard=back_to_main_kb())
        return
    if status == "rejected":
        await show_screen(uid, "🚫 Ваша заявка отклонена или аккаунт заблокирован.", keyboard=back_to_main_kb())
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
    await show_screen(
        uid,
        f"🚘 Кабинет водителя\n\n"
        f"👤 {full_name} (⭐ {rating})\n"
        f"📞 {phone}\n"
        f"🚗 Авто: {color} {model} | {plate}\n"
        f"🕒 Смена: {shift_text}\n\n"
        f"📊 Спрос в городе:\n"
        f"• Ждут машину сейчас: {waiting_now}\n"
        f"• Заказов за час / 24ч: {last_hour} / {last_24h}\n"
        f"• Водителей на смене (свободных): {on_shift} ({online_free})",
        keyboard=driver_menu_kb(shift_active, bool(is_online)),
    )


async def _show_admin_panel(user_id: int):
    km, base, shift, city = await db.get_settings()
    users_count = await db.get_users_count()
    waiting_now, _, last_24h, on_shift, online_free = await db.get_demand_stats()
    await show_screen(
        user_id,
        f"⚙️ Админ-панель\n\n"
        f"• Участников бота: {users_count}\n"
        f"• Город по умолчанию: {city}\n"
        f"• Цена за 1 км: {km} ₽ | Подача: {base} ₽\n"
        f"• Смена 24ч: {shift} ₽\n\n"
        f"📊 На смене: {on_shift} (свободны: {online_free}) | Ждут такси: {waiting_now} | За 24ч: {last_24h}",
        keyboard=admin_menu_kb(),
    )


# ================= ШАГИ ОФОРМЛЕНИЯ ЗАКАЗА =================
async def _open_from_step(user_id: int):
    _, _, _, default_city = await db.get_settings()
    await bot.state_dispenser.set(user_id, OrderState.FROM_LOC)
    await show_screen(
        user_id,
        f"📍 Шаг 1/3 — Откуда вас забрать?\n\n"
        f"• Нажмите кнопку геолокации внизу экрана\n"
        f"• Или напишите адрес вручную (например: Ленина 15)\n\n"
        f"Город по умолчанию: {default_city}. Для другого города укажите его через запятую.",
        keyboard=location_reply_kb(show_back=False),
        is_reply_kb=True,
    )


async def _open_to_step(user_id: int):
    data = USER_CTX.get(user_id, {})
    address = data.get("from_address", "")
    city = data.get("detected_city", "")
    city_note = f" (город: {city})" if city else ""
    await bot.state_dispenser.set(user_id, OrderState.TO_LOC)
    await show_screen(
        user_id,
        f"📍 Откуда: {address}{city_note}\n\n"
        f"🏁 Шаг 2/3 — Куда поедем?\n"
        f"Напишите адрес текстом (например: Пушкина 10) или отправьте точку на карте.\n"
        f"Чтобы исправить адрес подачи, нажмите «⬅️ Назад».",
        keyboard=location_reply_kb(show_back=True),
        is_reply_kb=True,
    )


async def _open_comment_step(user_id: int):
    data = USER_CTX.get(user_id, {})
    await bot.state_dispenser.set(user_id, OrderState.COMMENT)
    kb = Keyboard(inline=True)
    kb.add(Callback("⏭ Пропустить комментарий", {"cmd": "skip_comment"}), color=KeyboardButtonColor.PRIMARY)
    kb.row()
    kb.add(Callback("⬅️ Назад (изменить Куда)", {"cmd": "back_to_to"}))
    kb.row()
    kb.add(Callback("❌ Отмена", {"cmd": "menu_main"}), color=KeyboardButtonColor.NEGATIVE)
    await show_screen(
        user_id,
        f"📍 Откуда: {data['from_address']}\n"
        f"🏁 Куда: {data['to_address']}\n"
        f"📏 Расстояние: {data['distance_km']} км (~{data['duration_min']} мин)\n"
        f"💵 Стоимость: {data['price']} ₽\n\n"
        f"💬 Шаг 3/3 — Напишите комментарий для водителя (подъезд, детское кресло) или нажмите «Пропустить»:",
        keyboard=kb.get_json(),
        force_new=True,
    )


async def _open_confirm_step(user_id: int, comment: str):
    data = USER_CTX.setdefault(user_id, {})
    data["comment"] = comment
    await bot.state_dispenser.set(user_id, OrderState.CONFIRM)
    kb = Keyboard(inline=True)
    kb.add(Callback("✅ Подтвердить и вызвать", {"cmd": "confirm_order"}), color=KeyboardButtonColor.POSITIVE)
    kb.row()
    kb.add(Callback("⬅️ Назад (к комментарию)", {"cmd": "back_to_comment"}))
    kb.row()
    kb.add(Callback("❌ Отмена", {"cmd": "menu_main"}), color=KeyboardButtonColor.NEGATIVE)
    await show_screen(
        user_id,
        f"📋 Проверьте заказ:\n"
        f"• Откуда: {data['from_address']}\n"
        f"• Куда: {data['to_address']}\n"
        f"• Дистанция: {data['distance_km']} км (~{data['duration_min']} мин)\n"
        f"• Комментарий: {comment}\n"
        f"• Итого: {data['price']} ₽",
        keyboard=kb.get_json(),
    )


async def _calc_and_go_comment(user_id: int, to_lat: float, to_lon: float, to_address: str):
    data = USER_CTX.setdefault(user_id, {})
    dist_km, duration_min = await get_route_info(data["from_lat"], data["from_lon"], to_lat, to_lon)
    price_per_km, base_fare, _, _ = await db.get_settings()
    total_price = round(base_fare + dist_km * price_per_km)

    data.update(
        to_lat=to_lat,
        to_lon=to_lon,
        to_address=to_address,
        distance_km=dist_km,
        duration_min=duration_min,
        price=total_price,
    )
    await _open_comment_step(user_id)


# ================= БАЗОВЫЕ КОМАНДЫ (СООБЩЕНИЯ) =================
@bot.on.private_message(text=["Начать", "начать", "/start", "старт", "Меню", "меню"])
async def cmd_start(message: Message):
    uid = message.from_id
    await clear_state(uid)
    name = await get_user_name(uid)
    await db.register_user(uid, name, "")
    await _show_main_menu(uid, force_new=True)


@bot.on.private_message(text="❌ Отмена")
async def cmd_cancel(message: Message):
    uid = message.from_id
    await clear_state(uid)
    await _show_main_menu(uid, prefix="Действие отменено.", force_new=True)


# ================= ОБРАБОТЧИКИ СОСТОЯНИЙ (FSM) =================
@bot.on.private_message(state=PassengerVerifyState.WAITING_PHONE)
async def st_verify_phone(message: Message):
    uid = message.from_id
    digits = re.sub(r"\D", "", message.text or "")
    if len(digits) < 10 or len(digits) > 12:
        await send_temp_alert(uid, "❌ Введите корректный номер телефона, например: +79991112233")
        return
    name = await get_user_name(uid)
    await db.upsert_passenger_phone(uid, name, message.text.strip())
    await send_temp_alert(uid, "✅ Номер телефона сохранён!", delay=2.5)
    await _open_from_step(uid)


@bot.on.private_message(state=OrderState.FROM_LOC)
async def st_order_from(message: Message):
    uid = message.from_id
    coords = extract_geo_coords(message)
    if coords:
        lat, lon = coords
        address, city = await reverse_geocode(lat, lon)
        USER_CTX[uid] = {
            "from_lat": lat, "from_lon": lon, "from_address": address, "detected_city": city
        }
        await _open_to_step(uid)
        return

    text = (message.text or "").strip()
    if not text:
        await send_temp_alert(uid, "📍 Отправьте геолокацию или напишите адрес текстом.")
        return

    _, _, _, default_city = await db.get_settings()
    res = await forward_geocode(text, default_city)
    if not res:
        await send_temp_alert(
            uid, "❌ Адрес не найден. Напишите точнее, например: ул. Ленина 15 или Город, улица дом."
        )
        return
    lat, lon, address, city = res
    USER_CTX[uid] = {
        "from_lat": lat,
        "from_lon": lon,
        "from_address": address,
        "detected_city": city or default_city,
    }
    await _open_to_step(uid)


@bot.on.private_message(state=OrderState.TO_LOC)
async def st_order_to(message: Message):
    uid = message.from_id
    if (message.text or "").strip() == "⬅️ Назад":
        await _open_from_step(uid)
        return

    coords = extract_geo_coords(message)
    if coords:
        lat, lon = coords
        address, _ = await reverse_geocode(lat, lon)
        await _calc_and_go_comment(uid, lat, lon, address)
        return

    text = (message.text or "").strip()
    if not text:
        await send_temp_alert(uid, "🏁 Напишите адрес назначения или отправьте точку на карте.")
        return

    data = USER_CTX.get(uid, {})
    _, _, _, default_city = await db.get_settings()
    city_hint = data.get("detected_city") or default_city
    res = await forward_geocode(text, city_hint)
    if not res:
        await send_temp_alert(
            uid, f"❌ Адрес не найден (ищем в г. {city_hint}). Уточните улицу и дом или отправьте точку на карте."
        )
        return
    lat, lon, address, _ = res
    await _calc_and_go_comment(uid, lat, lon, address)


@bot.on.private_message(state=OrderState.COMMENT)
async def st_order_comment(message: Message):
    uid = message.from_id
    text = (message.text or "").strip() or "Без комментария"
    await _open_confirm_step(uid, text)


@bot.on.private_message(state=ChatState.WRITING)
async def st_chat_writing(message: Message):
    uid = message.from_id
    text = (message.text or "").strip()
    if not text:
        await send_temp_alert(uid, "💬 Напишите текстовое сообщение.")
        return

    data = USER_CTX.get(uid, {})
    order_id = data.get("chat_order_id")
    is_driver = data.get("is_driver", False)
    await clear_state(uid)

    order = await db.get_order(order_id)
    if not order or order[12] not in ("accepted", "arrived", "in_progress"):
        await send_temp_alert(uid, "⚠️ Заказ уже завершён или отменён.")
        return

    recipient_id = order[1] if is_driver else order[2]
    sender_label = "Водитель" if is_driver else "Пассажир"

    kb = Keyboard(inline=True)
    kb.add(Callback("↩️ Ответить", {"cmd": "chat_open", "oid": order_id}), color=KeyboardButtonColor.PRIMARY)
    kb.add(Callback("✖️ Скрыть", {"cmd": "del_msg"}))

    try:
        await bot.api.messages.send(
            peer_id=recipient_id,
            message=f"💬 Сообщение от {sender_label} (заказ #{order_id}):\n\n{text}",
            keyboard=kb.get_json(),
            random_id=0,
        )
        await send_temp_alert(uid, "✅ Сообщение отправлено!", delay=3.0)
    except Exception:
        await send_temp_alert(uid, "❌ Не удалось доставить сообщение.")

    if is_driver:
        await _render_driver_order(uid, order)
    else:
        await _render_passenger_order(uid, order)


# --- Регистрация водителя ---
@bot.on.private_message(state=DriverRegState.FULL_NAME)
async def st_drv_name(message: Message):
    uid = message.from_id
    USER_CTX[uid] = {"full_name": (message.text or "").strip()}
    await bot.state_dispenser.set(uid, DriverRegState.PHONE)
    await show_screen(uid, "📝 Регистрация водителя (2/5)\nВведите ваш номер телефона:", keyboard=back_to_main_kb("❌ Отмена"))


@bot.on.private_message(state=DriverRegState.PHONE)
async def st_drv_phone(message: Message):
    uid = message.from_id
    USER_CTX.setdefault(uid, {})["phone"] = (message.text or "").strip()
    await bot.state_dispenser.set(uid, DriverRegState.CAR_MODEL)
    await show_screen(uid, "📝 Регистрация водителя (3/5)\nВведите марку и модель авто (например: Kia Rio):", keyboard=back_to_main_kb("❌ Отмена"))


@bot.on.private_message(state=DriverRegState.CAR_MODEL)
async def st_drv_model(message: Message):
    uid = message.from_id
    USER_CTX.setdefault(uid, {})["car_model"] = (message.text or "").strip()
    await bot.state_dispenser.set(uid, DriverRegState.CAR_COLOR)
    await show_screen(uid, "📝 Регистрация водителя (4/5)\nВведите цвет автомобиля:", keyboard=back_to_main_kb("❌ Отмена"))


@bot.on.private_message(state=DriverRegState.CAR_COLOR)
async def st_drv_color(message: Message):
    uid = message.from_id
    USER_CTX.setdefault(uid, {})["car_color"] = (message.text or "").strip()
    await bot.state_dispenser.set(uid, DriverRegState.CAR_PLATE)
    await show_screen(uid, "📝 Регистрация водителя (5/5)\nВведите госномер авто (например: А123ВС18):", keyboard=back_to_main_kb("❌ Отмена"))


@bot.on.private_message(state=DriverRegState.CAR_PLATE)
async def st_drv_plate(message: Message):
    uid = message.from_id
    data = USER_CTX.pop(uid, {})
    plate = (message.text or "").strip().upper()
    await clear_state(uid)

    await db.upsert_driver(
        uid, data.get("full_name", ""), data.get("phone", ""), data.get("car_model", ""), data.get("car_color", ""), plate, "pending"
    )
    await _show_main_menu(uid, prefix="✅ Анкета отправлена администратору на проверку. Мы уведомим вас о решении.")

    kb = Keyboard(inline=True)
    kb.add(Callback("✅ Одобрить", {"cmd": "drv_dec", "act": "ok", "uid": uid}), color=KeyboardButtonColor.POSITIVE)
    kb.add(Callback("❌ Отклонить", {"cmd": "drv_dec", "act": "no", "uid": uid}), color=KeyboardButtonColor.NEGATIVE)
    for adm in ADMIN_IDS:
        try:
            await bot.api.messages.send(
                peer_id=adm,
                message=(
                    f"🆕 Заявка водителя\n"
                    f"ID: {uid}\n"
                    f"ФИО: {data.get('full_name')}\n"
                    f"Тел: {data.get('phone')}\n"
                    f"Авто: {data.get('car_color')} {data.get('car_model')} ({plate})"
                ),
                keyboard=kb.get_json(),
                random_id=0,
            )
        except Exception:
            pass


# --- Оплата смены (фото чека) ---
@bot.on.private_message(state=ShiftPayState.WAITING_RECEIPT)
async def st_shift_receipt(message: Message):
    uid = message.from_id
    photos = [att.photo for att in (message.attachments or []) if att.photo]
    if not photos:
        await send_temp_alert(uid, "📷 Прикрепите именно фото/скриншот чека об оплате.")
        return

    p = photos[0]
    attachment = f"photo{p.owner_id}_{p.id}_{p.access_key}" if p.access_key else f"photo{p.owner_id}_{p.id}"
    data = USER_CTX.pop(uid, {})
    pay_code = data.get("pay_code", "N/A")
    amount = data.get("amount", 0)
    await clear_state(uid)

    pay_id = await db.create_shift_payment(uid, pay_code, amount)
    name = await get_user_name(uid)

    await _show_main_menu(
        uid,
        prefix=f"⏳ Чек с кодом {pay_code} отправлен на проверку администратору.\nСмена активируется сразу после подтверждения оплаты.",
    )

    kb = Keyboard(inline=True)
    kb.add(Callback("✅ Активировать 24ч", {"cmd": "shift_dec", "act": "ok", "pid": pay_id, "uid": uid}), color=KeyboardButtonColor.POSITIVE)
    kb.add(Callback("❌ Отклонить", {"cmd": "shift_dec", "act": "no", "pid": pay_id, "uid": uid}))
    kb.row()
    kb.add(Callback("🚫 Фейк-чек (забанить)", {"cmd": "shift_dec", "act": "ban", "pid": pay_id, "uid": uid}), color=KeyboardButtonColor.NEGATIVE)

    for adm in ADMIN_IDS:
        try:
            await bot.api.messages.send(
                peer_id=adm,
                message=(
                    f"💰 Проверка оплаты смены 24ч\n"
                    f"Водитель: {name} (ID {uid})\n"
                    f"Ожидаемая сумма: {int(amount)} ₽\n"
                    f"Ожидаемый код в комментарии: {pay_code}"
                ),
                attachment=attachment,
                keyboard=kb.get_json(),
                random_id=0,
            )
        except Exception:
            pass


# --- Состояния админки ---
@bot.on.private_message(state=AdminState.SET_CITY)
async def st_adm_city(message: Message):
    uid = message.from_id
    if uid not in ADMIN_IDS:
        return
    city = (message.text or "").strip()
    await db.update_setting("default_city", city)
    await clear_state(uid)
    await send_temp_alert(uid, f"✅ Город по умолчанию обновлён: {city}")
    await _show_admin_panel(uid)


@bot.on.private_message(state=AdminState.SET_KM_PRICE)
async def st_adm_km(message: Message):
    await _save_adm_number(message, "price_per_km")


@bot.on.private_message(state=AdminState.SET_BASE_FARE)
async def st_adm_base(message: Message):
    await _save_adm_number(message, "base_fare")


@bot.on.private_message(state=AdminState.SET_SHIFT_PRICE)
async def st_adm_shift(message: Message):
    await _save_adm_number(message, "shift_price")


async def _save_adm_number(message: Message, col: str):
    uid = message.from_id
    if uid not in ADMIN_IDS:
        return
    try:
        val = float((message.text or "").replace(",", ".").strip())
    except ValueError:
        await send_temp_alert(uid, "❌ Введите корректное число.")
        return
    await db.update_setting(col, val)
    await clear_state(uid)
    await send_temp_alert(uid, f"✅ Настройка обновлена: {val} ₽")
    await _show_admin_panel(uid)


@bot.on.private_message(state=AdminState.ADD_DRIVER_MANUAL)
async def st_adm_add_drv(message: Message):
    uid = message.from_id
    if uid not in ADMIN_IDS:
        return
    parts = [p.strip() for p in (message.text or "").split(";")]
    if len(parts) != 6 or not parts[0].isdigit():
        await send_temp_alert(uid, "❌ Нужно ровно 6 полей через ; и числовой VK ID.")
        return

    drv_id, name, phone, model, color, plate = int(parts[0]), parts[1], parts[2], parts[3], parts[4], parts[5].upper()
    await db.upsert_driver(drv_id, name, phone, model, color, plate, status="approved")
    await clear_state(uid)
    await send_temp_alert(uid, f"✅ Водитель {name} ({plate}) добавлен и одобрен!")
    await _show_admin_panel(uid)
    await send_temp_alert(drv_id, "🎉 Администратор зарегистрировал вас как водителя! Откройте «🚘 Кабинет водителя».", delay=12)


@bot.on.private_message(state=AdminState.TOGGLE_BAN_PASSENGER)
async def st_adm_ban_pass(message: Message):
    uid = message.from_id
    if uid not in ADMIN_IDS:
        return
    text = (message.text or "").strip()
    if not text.isdigit():
        await send_temp_alert(uid, "❌ Введите числовой VK ID пассажира.")
        return
    target_id = int(text)
    p = await db.get_passenger(target_id)
    new_ban = 0 if (p and p[5] == 1) else 1
    await db.set_passenger_ban(target_id, new_ban)
    await clear_state(uid)
    await send_temp_alert(uid, f"Пассажир ID {target_id} {'🚫 заблокирован' if new_ban else '✅ разблокирован'}.")
    await _show_admin_panel(uid)


# ================= ОБРАБОТЧИК ВСЕХ INLINE-КНОПОК (CALLBACK) =================
@bot.on.raw_event(GroupEventType.MESSAGE_EVENT, dataclass=GroupTypes.MessageEvent)
async def handle_callback(event: GroupTypes.MessageEvent):
    uid = event.object.user_id
    peer_id = event.object.peer_id
    payload = event.object.payload or {}
    cmd = payload.get("cmd", "")

    if cmd == "menu_main":
        await clear_state(uid)
        await db.register_user(uid, await get_user_name(uid), "")
        await _show_main_menu(uid)
        await answer_event(event)

    elif cmd == "del_msg":
        try:
            await bot.api.messages.delete(
                peer_id=peer_id,
                cmids=[event.object.conversation_message_id],
                delete_for_all=True,
            )
        except Exception:
            pass
        await answer_event(event)

    # --- Пассажир: заказ и навигация «Назад» ---
    elif cmd == "menu_order":
        await db.register_user(uid, await get_user_name(uid), "")
        p = await db.get_passenger(uid)
        if p and p[5] == 1:
            await answer_event(event, "🚫 Ваш аккаунт заблокирован за ложные вызовы.")
            return
        if await db.has_active_order(uid):
            await answer_event(event, "⚠️ У вас уже есть активный заказ! Откройте «Мой активный заказ».")
            return
        if not p or not p[1]:
            await bot.state_dispenser.set(uid, PassengerVerifyState.WAITING_PHONE)
            await show_screen(
                uid,
                "🔒 Подтверждение номера телефона\n\n"
                "Для защиты водителей от ложных вызовов напишите ваш номер телефона (например: +79991112233). Это нужно сделать один раз.",
                keyboard=back_to_main_kb("❌ Отмена"),
            )
            await answer_event(event)
            return
        await _open_from_step(uid)
        await answer_event(event)

    elif cmd == "back_to_to":
        if "from_address" not in USER_CTX.get(uid, {}):
            await _open_from_step(uid)
        else:
            await _open_to_step(uid)
        await answer_event(event)

    elif cmd == "back_to_comment":
        if "to_address" not in USER_CTX.get(uid, {}):
            await _open_from_step(uid)
        else:
            await _open_comment_step(uid)
        await answer_event(event)

    elif cmd == "skip_comment":
        await _open_confirm_step(uid, "Без комментария")
        await answer_event(event)

    elif cmd == "confirm_order":
        data = USER_CTX.pop(uid, None)
        await clear_state(uid)
        if not data or "to_lat" not in data:
            await answer_event(event, "Данные заказа устарели, начните заново.")
            await _show_main_menu(uid)
            return
        if await db.has_active_order(uid):
            await answer_event(event, "У вас уже есть активный заказ.")
            return

        name = await get_user_name(uid)
        order_id = await db.create_order(uid, name, data)
        active_drivers = await db.get_active_free_drivers()

        await show_screen(
            uid,
            f"🔎 Заказ #{order_id} создан!\n"
            f"📍 {data['from_address']} → {data['to_address']}\n"
            + (
                "Ищем свободную машину поблизости..."
                if active_drivers
                else "⏳ Свободных машин на смене пока нет, мы оповестили водителей. Ожидайте или отмените поиск."
            ),
            keyboard=passenger_active_order_kb(order_id, "searching"),
        )
        await answer_event(event, "Заказ создан!")

        p_info = await db.get_passenger(uid)
        p_comp, p_canc, p_strikes = (p_info[2], p_info[3], p_info[4]) if p_info else (0, 0, 0)

        if active_drivers:
            kb = Keyboard(inline=True)
            kb.add(Callback("✅ Принять заказ", {"cmd": "accept", "oid": order_id}), color=KeyboardButtonColor.POSITIVE)
            kb.add(Callback("❌ Отказаться", {"cmd": "decline", "oid": order_id}), color=KeyboardButtonColor.NEGATIVE)
            text = (
                f"🔔 Новый заказ #{order_id}\n"
                f"📍 Откуда: {data['from_address']}\n"
                f"🏁 Куда: {data['to_address']}\n"
                f"📏 Расстояние: {data['distance_km']} км | 💵 {data['price']} ₽\n"
                f"💬 Комментарий: {data['comment']}\n"
                f"👤 Пассажир: поездок {p_comp} | отмен {p_canc} | страйков {p_strikes}\n"
                f"🗺 Точка А: https://maps.google.com/?q={data['from_lat']},{data['from_lon']}"
            )
            ORDER_BROADCASTS[order_id] = []
            for drv_id in active_drivers:
                try:
                    mid = await bot.api.messages.send(
                        peer_id=drv_id, message=text, keyboard=kb.get_json(), random_id=0, dont_parse_links=True
                    )
                    ORDER_BROADCASTS[order_id].append((drv_id, mid))
                except Exception:
                    pass
        else:
            unpaid = await db.get_unpaid_approved_drivers()
            tkb = Keyboard(inline=True)
            tkb.add(Callback("💳 Оплатить смену", {"cmd": "pay_shift"}), color=KeyboardButtonColor.POSITIVE)
            tkb.add(Callback("✖️ Скрыть", {"cmd": "del_msg"}))
            for drv_id in unpaid:
                try:
                    await bot.api.messages.send(
                        peer_id=drv_id,
                        message=(
                            f"🔥 Есть заказ без водителя!\n"
                            f"📏 Дистанция: {data['distance_km']} км | 💵 Цена: {data['price']} ₽\n"
                            f"Свободных машин на линии нет — откройте смену, чтобы принимать заказы."
                        ),
                        keyboard=tkb.get_json(),
                        random_id=0,
                    )
                except Exception:
                    pass

    elif cmd == "pass_active_order":
        order = await db.get_passenger_active_order(uid)
        if not order:
            await answer_event(event, "У вас сейчас нет активных заказов.")
            return
        await _render_passenger_order(uid, order)
        await answer_event(event)

    elif cmd == "pass_cancel":
        order_id = payload["oid"]
        if await db.cancel_searching_order(order_id):
            await cleanup_order_broadcasts(order_id)
            await _show_main_menu(uid, prefix=f"❌ Заказ #{order_id} отменён.")
            await answer_event(event, "Поиск отменён.")
        else:
            await answer_event(event, "Заказ уже принят водителем или завершён.")

    # --- Отмена активного заказа с причиной ---
    elif cmd == "pcancel_menu":
        order_id = payload["oid"]
        kb = Keyboard(inline=True)
        for i, reason in enumerate(PASSENGER_CANCEL_REASONS):
            kb.add(Callback(reason, {"cmd": "pcancel_do", "oid": order_id, "i": i}))
            kb.row()
        kb.add(Callback("◀️ Не отменять", {"cmd": "pass_active_order"}), color=KeyboardButtonColor.PRIMARY)
        await show_screen(uid, f"❌ Отмена заказа #{order_id}\nВыберите обязательную причину отмены:", keyboard=kb.get_json())
        await answer_event(event)

    elif cmd == "pcancel_do":
        order_id, idx = payload["oid"], payload["i"]
        reason = PASSENGER_CANCEL_REASONS[idx]
        order = await db.get_order(order_id)
        if not order or not await db.cancel_active_order(order_id, "passenger", reason):
            await answer_event(event, "Поездка уже началась или завершена.")
            return
        drv_id = order[2]
        if drv_id:
            drv_msg = ACTIVE_DRIVER_MSG.pop(order_id, None)
            if drv_msg:
                await safe_delete(drv_msg[0], drv_msg[1])
            await send_temp_alert(
                drv_id, f"❌ Пассажир отменил заказ #{order_id}.\nПричина: {reason}\nВы снова свободны.", delay=12
            )
            await _show_driver_cabinet(drv_id)
        await _show_main_menu(uid, prefix=f"❌ Заказ #{order_id} отменён.\nПричина: {reason}")
        await answer_event(event, "Заказ отменён.")

    elif cmd == "dcancel_menu":
        order_id = payload["oid"]
        kb = Keyboard(inline=True)
        for i, reason in enumerate(DRIVER_CANCEL_REASONS):
            kb.add(Callback(reason, {"cmd": "dcancel_do", "oid": order_id, "i": i}))
            kb.row()
        kb.add(Callback("◀️ Назад к заказу", {"cmd": "drv_active_order"}), color=KeyboardButtonColor.PRIMARY)
        await show_screen(uid, f"❌ Отмена заказа #{order_id}\nУкажите обязательную причину отказа:", keyboard=kb.get_json())
        await answer_event(event)

    elif cmd == "dcancel_do":
        order_id, idx = payload["oid"], payload["i"]
        reason = DRIVER_CANCEL_REASONS[idx]
        order = await db.get_order(order_id)
        if not order or not await db.cancel_active_order(order_id, "driver", reason):
            await answer_event(event, "Заказ уже завершён или отменён.")
            return
        p_id = order[1]
        ACTIVE_DRIVER_MSG.pop(order_id, None)

        strike_msg = ""
        if idx == 0:
            strikes, auto_banned = await db.add_passenger_strike(p_id)
            strike_msg = f"\n⚠️ Пассажиру выдан страйк ({strikes}/3)."
            if auto_banned:
                strike_msg += " Аккаунт забанен."
                for adm in ADMIN_IDS:
                    try:
                        await bot.api.messages.send(
                            peer_id=adm,
                            message=f"🚫 Пассажир ID {p_id} автоматически забанен (3/3 страйка за ложные вызовы).",
                            random_id=0,
                        )
                    except Exception:
                        pass

        await send_temp_alert(uid, f"❌ Вы отменили заказ #{order_id}.\nПричина: {reason}{strike_msg}", delay=10)
        await _show_driver_cabinet(uid)
        await _show_main_menu(p_id, prefix=f"❌ Водитель отменил заказ #{order_id}.\nПричина: {reason}")
        await answer_event(event, "Заказ отменён.")

    # --- Чат ---
    elif cmd == "chat_open":
        order_id = payload["oid"]
        order = await db.get_order(order_id)
        if not order or order[12] not in ("accepted", "arrived", "in_progress"):
            await answer_event(event, "Чат доступен только во время активной поездки.")
            return
        p_id, drv_id = order[1], order[2]
        if uid not in (p_id, drv_id):
            await answer_event(event, "Нет доступа к чату.")
            return
        is_driver = uid == drv_id
        USER_CTX[uid] = {"chat_order_id": order_id, "is_driver": is_driver}
        await bot.state_dispenser.set(uid, ChatState.WRITING)
        kb = Keyboard(inline=True)
        kb.add(Callback("◀️ Вернуться к заказу", {"cmd": "drv_active_order" if is_driver else "pass_active_order"}))
        await show_screen(
            uid,
            f"💬 Чат по заказу #{order_id}\n\nНапишите сообщение {'пассажиру' if is_driver else 'водителю'} — оно придёт ему прямо в бот:",
            keyboard=kb.get_json(),
        )
        await answer_event(event)

    # --- Водитель: кабинет, радар, регистрация, оплата ---
    elif cmd == "menu_driver":
        await db.register_user(uid, await get_user_name(uid), "")
        await _show_driver_cabinet(uid)
        await answer_event(event)

    elif cmd == "drv_toggle_online":
        new_val = await db.toggle_driver_online(uid)
        await _show_driver_cabinet(uid)
        await answer_event(event, "Вы на линии!" if new_val else "Вы на паузе.")

    elif cmd == "drv_active_order":
        order = await db.get_driver_active_order(uid)
        if not order:
            await answer_event(event, "У вас сейчас нет активного заказа.")
            return
        await _render_driver_order(uid, order)
        await answer_event(event)

    elif cmd == "drv_radar":
        drv = await db.get_driver(uid)
        if not drv or drv[5] != "approved":
            await answer_event(event, "Доступно только одобренным водителям.")
            return
        shift_active = drv[6] > int(time.time())
        is_busy = drv[7] == 1
        waiting_now, last_hour, last_24h, on_shift, online_free = await db.get_demand_stats()
        open_orders = await db.get_searching_orders(limit=6)

        lines = [
            "🔥 Радар заказов и спроса\n",
            f"• Сейчас ждут такси: {waiting_now}",
            f"• За час: {last_hour} | За 24ч: {last_24h}",
            f"• Свободных водителей: {online_free} из {on_shift}\n",
        ]
        kb = Keyboard(inline=True)
        if not open_orders:
            lines.append("Свободных заказов прямо сейчас нет. Нажмите «Обновить» позже.")
        else:
            lines.append("Открытые заказы прямо сейчас:")
            for o_id, dist, price, f_addr, t_addr in open_orders:
                if shift_active:
                    lines.append(f"• #{o_id} | {dist} км | {price} ₽ ({f_addr} → {t_addr})")
                    if not is_busy:
                        kb.add(Callback(f"✅ Взять #{o_id} ({price} ₽)", {"cmd": "accept", "oid": o_id}), color=KeyboardButtonColor.POSITIVE)
                        kb.row()
                else:
                    lines.append(f"• #{o_id} | {dist} км | {price} ₽ (адрес после оплаты смены)")

        if not shift_active:
            kb.add(Callback("💳 Оплатить смену (24ч)", {"cmd": "pay_shift"}), color=KeyboardButtonColor.POSITIVE)
            kb.row()
        kb.add(Callback("🔄 Обновить", {"cmd": "drv_radar"}), color=KeyboardButtonColor.PRIMARY)
        kb.add(Callback("◀️ Кабинет", {"cmd": "menu_driver"}))
        await show_screen(uid, "\n".join(lines), keyboard=kb.get_json())
        await answer_event(event)

    elif cmd == "reg_driver":
        await bot.state_dispenser.set(uid, DriverRegState.FULL_NAME)
        await show_screen(uid, "📝 Регистрация водителя (1/5)\nВведите ваше ФИО:", keyboard=back_to_main_kb("❌ Отмена"))
        await answer_event(event)

    elif cmd == "pay_shift":
        if await db.has_pending_shift_payment(uid):
            await answer_event(event, "⏳ Ваш предыдущий чек ещё проверяется админом.")
            return
        _, _, shift_price, _ = await db.get_settings()
        waiting_now, last_hour, _, on_shift, _ = await db.get_demand_stats()
        pay_code = f"TAXI-{random.randint(1000, 9999)}"
        USER_CTX[uid] = {"pay_code": pay_code, "amount": shift_price}
        await bot.state_dispenser.set(uid, ShiftPayState.WAITING_RECEIPT)
        await show_screen(
            uid,
            f"💳 Оплата смены на 24 часа\n\n"
            f"📊 Сейчас ждут такси: {waiting_now} | За час: {last_hour} | На смене: {on_shift}\n\n"
            f"• Сумма: {int(shift_price)} ₽\n"
            f"• Реквизиты: {PAYMENT_REQUISITES}\n"
            f"• Обязательный комментарий к переводу: {pay_code}\n\n"
            f"После перевода отправьте сюда фото/скриншот чека. Смена откроется после проверки администратором.",
            keyboard=back_to_main_kb("❌ Отмена"),
        )
        await answer_event(event)

    # --- Принятие, отказ и статусы заказа ---
    elif cmd == "accept":
        order_id = payload["oid"]
        drv = await db.get_driver(uid)
        if not drv or drv[5] != "approved" or drv[6] <= int(time.time()):
            await answer_event(event, "❌ Ваша смена не активна. Оплатите смену в кабинете.")
            return
        if drv[7] == 1:
            await answer_event(event, "❌ Вы уже выполняете другой заказ.")
            return
        if not await db.accept_order_atomic(order_id, uid):
            try:
                await bot.api.messages.delete(
                    peer_id=peer_id, cmids=[event.object.conversation_message_id], delete_for_all=True
                )
            except Exception:
                pass
            await answer_event(event, "❌ Заказ уже забрал другой водитель или он отменён.")
            return

        await cleanup_order_broadcasts(order_id, keep_driver_id=uid)
        try:
            await bot.api.messages.delete(
                peer_id=peer_id, cmids=[event.object.conversation_message_id], delete_for_all=True
            )
        except Exception:
            pass

        order = await db.get_order(order_id)
        await _render_passenger_order(order[1], order)
        await _render_driver_order(uid, order)
        await answer_event(event, "Заказ принят!")

    elif cmd == "decline":
        order_id = payload["oid"]
        try:
            await bot.api.messages.delete(
                peer_id=peer_id, cmids=[event.object.conversation_message_id], delete_for_all=True
            )
        except Exception:
            pass
        if order_id in ORDER_BROADCASTS:
            ORDER_BROADCASTS[order_id] = [
                (d_id, m_id) for d_id, m_id in ORDER_BROADCASTS[order_id] if d_id != uid
            ]
        await answer_event(event, "Вы отказались от заказа.")

    elif cmd == "st":
        act, order_id = payload["act"], payload["oid"]
        order = await db.get_order(order_id)
        if not order or order[12] == "cancelled":
            await answer_event(event, "Заказ уже отменён.")
            return
        _, p_id, drv_id, _, _, _, _, _, _, _, price, _, _ = order

        if act == "arrived":
            await db.set_order_status(order_id, "arrived")
            updated = await db.get_order(order_id)
            await send_temp_alert(p_id, f"📍 Водитель по заказу #{order_id} на месте и ждёт вас!", delay=15)
            await _render_passenger_order(p_id, updated)
            await _render_driver_order(drv_id, updated)
        elif act == "start":
            await db.set_order_status(order_id, "in_progress")
            updated = await db.get_order(order_id)
            await send_temp_alert(p_id, f"🛣 Поездка #{order_id} началась. Приятной дороги!", delay=10)
            await _render_passenger_order(p_id, updated)
            await _render_driver_order(drv_id, updated)
        elif act == "done":
            await db.set_order_status(order_id, "completed", free_driver_id=drv_id, complete_passenger_id=p_id)
            ACTIVE_DRIVER_MSG.pop(order_id, None)
            await send_temp_alert(drv_id, f"🏁 Заказ #{order_id} завершён. К оплате: {price} ₽.", delay=8)
            await _show_driver_cabinet(drv_id)

            rkb = Keyboard(inline=True)
            for i in range(1, 6):
                rkb.add(Callback(f"{i} ⭐", {"cmd": "rate", "did": drv_id, "s": i}))
            await show_screen(
                p_id,
                f"🏁 Поездка #{order_id} завершена! Итого: {price} ₽.\nОцените работу водителя:",
                keyboard=rkb.get_json(),
            )
        await answer_event(event)

    elif cmd == "rate":
        await db.add_driver_rating(payload["did"], payload["s"])
        await _show_main_menu(uid, prefix=f"Спасибо за вашу оценку ({payload['s']} ⭐)!")
        await answer_event(event, "Оценка сохранена!")

    # --- Админ-панель ---
    elif cmd == "menu_admin" and uid in ADMIN_IDS:
        await _show_admin_panel(uid)
        await answer_event(event)

    elif cmd == "adm_tariffs" and uid in ADMIN_IDS:
        km, base, shift, city = await db.get_settings()
        await show_screen(
            uid,
            f"💰 Настройки тарифов и города\n\n"
            f"• Город: {city}\n• 1 км: {km} ₽\n• Подача: {base} ₽\n• Смена 24ч: {shift} ₽",
            keyboard=admin_tariffs_kb(),
        )
        await answer_event(event)

    elif cmd == "adm_edit" and uid in ADMIN_IDS:
        f = payload["f"]
        mapping = {
            "km": (AdminState.SET_KM_PRICE, "Введите новую цену за 1 км (число):"),
            "base": (AdminState.SET_BASE_FARE, "Введите новую стоимость подачи (число):"),
            "shift": (AdminState.SET_SHIFT_PRICE, "Введите новую стоимость смены 24ч (число):"),
            "city": (AdminState.SET_CITY, "Введите название города по умолчанию (например: Воткинск):"),
        }
        st, prompt = mapping[f]
        await bot.state_dispenser.set(uid, st)
        await show_screen(uid, prompt, keyboard=back_to_main_kb("❌ Отмена"))
        await answer_event(event)

    elif cmd == "adm_drivers_online" and uid in ADMIN_IDS:
        drivers = await db.get_all_approved_drivers()
        now = int(time.time())
        if not drivers:
            await answer_event(event, "Одобренных водителей пока нет.")
            return
        on_shift, off_shift = [], []
        for d_id, name, model, plate, shift_until, is_online, is_busy in drivers:
            if shift_until > now:
                rem_h = (shift_until - now) // 3600
                rem_m = ((shift_until - now) % 3600) // 60
                icon = "🚕 На заказе" if is_busy else ("🟢 Онлайн" if is_online else "⏸ Пауза")
                on_shift.append(f"{icon} | {name} ({model}, {plate}) — {rem_h}ч {rem_m}м")
            else:
                off_shift.append(f"⚪ {name} ({model}, {plate}) — ID {d_id}")

        parts = ["👥 Мониторинг водителей\n", f"На активной смене ({len(on_shift)}):"]
        parts.extend(on_shift if on_shift else ["Никого нет на смене"])
        parts.append(f"\nБез смены ({len(off_shift)}):")
        parts.extend(off_shift[:15] if off_shift else ["Нет"])

        kb = Keyboard(inline=True)
        kb.add(Callback("🔄 Обновить", {"cmd": "adm_drivers_online"}), color=KeyboardButtonColor.PRIMARY)
        kb.add(Callback("◀️ Админка", {"cmd": "menu_admin"}))
        await show_screen(uid, "\n".join(parts), keyboard=kb.get_json())
        await answer_event(event)

    elif cmd == "adm_del_drv_list" and uid in ADMIN_IDS:
        page = payload.get("p", 0)
        drivers = await db.get_all_drivers()
        if not drivers:
            await answer_event(event, "В базе нет ни одного водителя.")
            return
        per_page = 6
        chunk = drivers[page * per_page : (page + 1) * per_page]
        icons = {"approved": "🟢", "pending": "⏳", "rejected": "🚫"}

        kb = Keyboard(inline=True)
        for d_id, name, _, plate, status, _ in chunk:
            label = f"🗑 {icons.get(status, '⚪')} {name[:18]} ({plate})"[:40]
            kb.add(Callback(label, {"cmd": "adm_del_ask", "uid": d_id}))
            kb.row()
        if page > 0:
            kb.add(Callback("⬅️ Пред.", {"cmd": "adm_del_drv_list", "p": page - 1}))
        if (page + 1) * per_page < len(drivers):
            kb.add(Callback("След. ➡️", {"cmd": "adm_del_drv_list", "p": page + 1}))
        if page > 0 or (page + 1) * per_page < len(drivers):
            kb.row()
        kb.add(Callback("◀️ В админ-панель", {"cmd": "menu_admin"}))

        await show_screen(uid, "🗑 Удаление водителя\n\nВыберите водителя для удаления:", keyboard=kb.get_json())
        await answer_event(event)

    elif cmd == "adm_del_ask" and uid in ADMIN_IDS:
        target_id = payload["uid"]
        drv = await db.get_driver(target_id)
        if not drv:
            await answer_event(event, "Водитель уже удалён.")
            return
        name, phone, model, color, plate, _, _, is_busy, _, _, _ = drv
        warn = "\n⚠️ Внимание: водитель сейчас на активном заказе!" if is_busy else ""
        kb = Keyboard(inline=True)
        kb.add(Callback("✅ Да, удалить навсегда", {"cmd": "adm_del_do", "uid": target_id}), color=KeyboardButtonColor.NEGATIVE)
        kb.row()
        kb.add(Callback("◀️ Назад к списку", {"cmd": "adm_del_drv_list", "p": 0}))
        await show_screen(
            uid,
            f"❓ Удалить этого водителя?\n\n👤 {name} (ID {target_id})\n📞 {phone}\n🚗 {color} {model} | {plate}{warn}",
            keyboard=kb.get_json(),
        )
        await answer_event(event)

    elif cmd == "adm_del_do" and uid in ADMIN_IDS:
        target_id = payload["uid"]
        if await db.delete_driver(target_id):
            await send_temp_alert(uid, f"🗑 Водитель ID {target_id} удалён из базы.")
            await send_temp_alert(target_id, "ℹ️ Администратор удалил вашу анкету водителя из базы.", delay=12)
        await _show_admin_panel(uid)
        await answer_event(event, "Водитель удалён.")

    elif cmd == "adm_add_drv" and uid in ADMIN_IDS:
        await bot.state_dispenser.set(uid, AdminState.ADD_DRIVER_MANUAL)
        await show_screen(
            uid,
            "Отправьте данные водителя одной строкой через ;\n"
            "VK_ID; ФИО; Телефон; Марка; Цвет; Госномер\n\n"
            "Пример: 987654321; Иван Иванов; +79991112233; Kia Rio; Белый; А123ВС18",
            keyboard=back_to_main_kb("❌ Отмена"),
        )
        await answer_event(event)

    elif cmd == "adm_ban_pass" and uid in ADMIN_IDS:
        await bot.state_dispenser.set(uid, AdminState.TOGGLE_BAN_PASSENGER)
        await show_screen(
            uid,
            "Введите числовой VK ID пассажира, чтобы заблокировать или разблокировать его:",
            keyboard=back_to_main_kb("❌ Отмена"),
        )
        await answer_event(event)

    elif cmd == "adm_pending" and uid in ADMIN_IDS:
        rows = await db.get_pending_drivers()
        if not rows:
            await answer_event(event, "Новых заявок нет.")
            return
        for d_id, name, phone, model, color, plate in rows:
            kb = Keyboard(inline=True)
            kb.add(Callback("✅ Одобрить", {"cmd": "drv_dec", "act": "ok", "uid": d_id}), color=KeyboardButtonColor.POSITIVE)
            kb.add(Callback("❌ Отклонить", {"cmd": "drv_dec", "act": "no", "uid": d_id}), color=KeyboardButtonColor.NEGATIVE)
            await bot.api.messages.send(
                peer_id=uid,
                message=f"👤 {name} (ID {d_id})\n📞 {phone}\n🚗 {color} {model} ({plate})",
                keyboard=kb.get_json(),
                random_id=0,
            )
        await answer_event(event)

    elif cmd == "drv_dec" and uid in ADMIN_IDS:
        act, target_id = payload["act"], payload["uid"]
        new_status = "approved" if act == "ok" else "rejected"
        await db.set_driver_status(target_id, new_status)
        try:
            await bot.api.messages.delete(
                peer_id=peer_id, cmids=[event.object.conversation_message_id], delete_for_all=True
            )
        except Exception:
            pass
        if new_status == "approved":
            await send_temp_alert(uid, f"✅ Водитель ID {target_id} одобрен.")
            await send_temp_alert(target_id, "🎉 Ваша анкета одобрена! Оплатите смену в «🚘 Кабинет водителя».", delay=12)
        else:
            await send_temp_alert(uid, f"❌ Заявка водителя ID {target_id} отклонена.")
            await send_temp_alert(target_id, "🚫 К сожалению, ваша заявка отклонена.", delay=12)
        await answer_event(event)

    elif cmd == "shift_dec" and uid in ADMIN_IDS:
        act, pay_id, target_id = payload["act"], payload["pid"], payload["uid"]
        new_status = "approved" if act == "ok" else "rejected"
        try:
            await bot.api.messages.delete(
                peer_id=peer_id, cmids=[event.object.conversation_message_id], delete_for_all=True
            )
        except Exception:
            pass
        if not await db.resolve_shift_payment(pay_id, new_status):
            await answer_event(event, "Эта оплата уже обработана.")
            return

        if act == "ok":
            await db.extend_driver_shift(target_id, hours=24)
            await send_temp_alert(uid, f"✅ Смена на 24ч активирована для ID {target_id}.")
            await send_temp_alert(target_id, "🟢 Оплата подтверждена! Ваша смена активна 24 часа.", delay=12)
        elif act == "no":
            await send_temp_alert(uid, f"❌ Оплата смены отклонена для ID {target_id}.")
            await send_temp_alert(target_id, "❌ Оплата смены не подтверждена (перевод не найден или неверный код).", delay=12)
        elif act == "ban":
            await db.set_driver_status(target_id, "rejected")
            await send_temp_alert(uid, f"🚫 Водитель ID {target_id} заблокирован за фейковый чек.")
            await send_temp_alert(target_id, "🚫 Ваш аккаунт водителя заблокирован за попытку обмана с оплатой смены.", delay=15)
        await answer_event(event)

    elif cmd == "adm_backup" and uid in ADMIN_IDS:
        await answer_event(event, "Создаю и отправляю бэкап БД...")
        backup_path = await db.create_backup()
        try:
            uploader = DocMessagesUploader(bot.api)
            doc = await uploader.upload(
                title=os.path.basename(backup_path),
                file_source=backup_path,
                peer_id=uid,
            )
            await bot.api.messages.send(
                peer_id=uid,
                message=f"📦 Резервная копия БД ({os.path.basename(backup_path)})",
                attachment=doc,
                random_id=0,
            )
        except Exception as e:
            await send_temp_alert(uid, f"❌ Ошибка отправки бэкапа: {e}")
        finally:
            if os.path.exists(backup_path):
                os.remove(backup_path)
    else:
        await answer_event(event)


# ================= РЕЗЕРВНЫЙ ОБРАБОТЧИК (ЗАЩИТА ОТ МОЛЧАНИЯ) =================
@bot.on.private_message()
async def fallback_message(message: Message):
    uid = message.from_id
    state_peer = await bot.state_dispenser.get(uid)
    logger.info(
        "Необработанное сообщение от %s (state=%s): text=%r, geo=%s",
        uid,
        state_peer,
        message.text,
        bool(message.geo),
    )
    await db.register_user(uid, await get_user_name(uid), "")
    await _show_main_menu(uid, prefix="ℹ️ Выберите действие с помощью кнопок ниже:", force_new=True)


# ================= ЗАПУСК =================
if __name__ == "__main__":
    bot.loop_wrapper.on_startup.append(db.init_db())
    bot.run_forever()