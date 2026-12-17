import os
import time
from datetime import datetime
import aiosqlite

DB_DIR = "data"
DB_PATH = os.path.join(DB_DIR, "taxi.db")


async def init_db():
    os.makedirs(DB_DIR, exist_ok=True)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                price_per_km REAL DEFAULT 25.0,
                base_fare REAL DEFAULT 100.0,
                shift_price REAL DEFAULT 500.0,
                default_city TEXT DEFAULT 'Москва'
            )
        """)
        await db.execute("INSERT OR IGNORE INTO settings (id) VALUES (1)")

        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                full_name TEXT,
                username TEXT,
                joined_at INTEGER DEFAULT 0
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS passengers (
                user_id INTEGER PRIMARY KEY,
                full_name TEXT,
                phone TEXT,
                completed_orders INTEGER DEFAULT 0,
                cancelled_orders INTEGER DEFAULT 0,
                strikes INTEGER DEFAULT 0,
                is_banned INTEGER DEFAULT 0
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS drivers (
                user_id INTEGER PRIMARY KEY,
                full_name TEXT,
                phone TEXT,
                car_model TEXT,
                car_color TEXT,
                car_plate TEXT,
                status TEXT DEFAULT 'pending',
                shift_until INTEGER DEFAULT 0,
                is_busy INTEGER DEFAULT 0,
                is_online INTEGER DEFAULT 1,
                rating_sum INTEGER DEFAULT 5,
                rating_count INTEGER DEFAULT 1
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS shift_payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                driver_id INTEGER,
                code TEXT,
                amount REAL,
                status TEXT DEFAULT 'pending',
                created_at INTEGER
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                passenger_id INTEGER,
                passenger_name TEXT,
                driver_id INTEGER,
                from_lat REAL,
                from_lon REAL,
                from_address TEXT,
                to_lat REAL,
                to_lon REAL,
                to_address TEXT,
                distance_km REAL,
                price REAL,
                comment TEXT,
                status TEXT DEFAULT 'searching',
                cancel_reason TEXT DEFAULT '',
                cancelled_by TEXT DEFAULT '',
                created_at INTEGER DEFAULT 0
            )
        """)

        # Мягкая миграция для уже существующей БД
        for sql in (
            "ALTER TABLE settings ADD COLUMN default_city TEXT DEFAULT 'Москва'",
            "ALTER TABLE drivers ADD COLUMN is_online INTEGER DEFAULT 1",
            "ALTER TABLE orders ADD COLUMN from_address TEXT DEFAULT ''",
            "ALTER TABLE orders ADD COLUMN to_address TEXT DEFAULT ''",
            "ALTER TABLE orders ADD COLUMN cancel_reason TEXT DEFAULT ''",
            "ALTER TABLE orders ADD COLUMN cancelled_by TEXT DEFAULT ''",
            "ALTER TABLE orders ADD COLUMN created_at INTEGER DEFAULT 0",
        ):
            try:
                await db.execute(sql)
            except Exception:
                pass

        # Переносим в таблицу users уже существующих пассажиров и водителей
        await db.execute("""
            INSERT OR IGNORE INTO users (user_id, full_name, username, joined_at)
            SELECT user_id, full_name, '', 0 FROM passengers
        """)
        await db.execute("""
            INSERT OR IGNORE INTO users (user_id, full_name, username, joined_at)
            SELECT user_id, full_name, '', 0 FROM drivers
        """)

        await db.commit()


async def create_backup() -> str:
    os.makedirs(DB_DIR, exist_ok=True)
    ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    backup_path = os.path.join(DB_DIR, f"taxi_backup_{ts}.db")
    async with aiosqlite.connect(DB_PATH) as src:
        async with aiosqlite.connect(backup_path) as dst:
            await src.backup(dst)
    return backup_path


# ---------- УЧАСТНИКИ БОТА ----------
async def register_user(user_id: int, full_name: str, username: str | None = None):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO users (user_id, full_name, username, joined_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                full_name=excluded.full_name,
                username=excluded.username
            """,
            (user_id, full_name or "", username or "", int(time.time())),
        )
        await db.commit()


async def get_users_count() -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT COUNT(*) FROM users") as cur:
            row = await cur.fetchone()
            return row[0] if row else 0


# ---------- НАСТРОЙКИ ----------
async def get_settings() -> tuple[float, float, float, str]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT price_per_km, base_fare, shift_price, default_city FROM settings WHERE id = 1"
        ) as cur:
            return await cur.fetchone()


async def update_setting(column: str, value):
    if column not in ("price_per_km", "base_fare", "shift_price", "default_city"):
        raise ValueError("Invalid setting column")
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(f"UPDATE settings SET {column} = ? WHERE id = 1", (value,))
        await db.commit()


# ---------- ПАССАЖИРЫ ----------
async def get_passenger(user_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """
            SELECT full_name, phone, completed_orders, cancelled_orders, strikes, is_banned
            FROM passengers WHERE user_id = ?
            """,
            (user_id,),
        ) as cur:
            return await cur.fetchone()


async def upsert_passenger_phone(user_id: int, full_name: str, phone: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO passengers (user_id, full_name, phone)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                full_name=excluded.full_name,
                phone=excluded.phone
            """,
            (user_id, full_name, phone),
        )
        await db.commit()


async def set_passenger_ban(user_id: int, is_banned: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO passengers (user_id, full_name, phone, is_banned)
            VALUES (?, 'Пользователь', '', ?)
            ON CONFLICT(user_id) DO UPDATE SET is_banned = ?
            """,
            (user_id, is_banned, is_banned),
        )
        await db.commit()


async def add_passenger_strike(user_id: int) -> tuple[int, bool]:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE passengers SET strikes = strikes + 1 WHERE user_id = ?", (user_id,))
        async with db.execute("SELECT strikes FROM passengers WHERE user_id = ?", (user_id,)) as cur:
            row = await cur.fetchone()
        strikes = row[0] if row else 1
        auto_banned = strikes >= 3
        if auto_banned:
            await db.execute("UPDATE passengers SET is_banned = 1 WHERE user_id = ?", (user_id,))
        await db.commit()
        return strikes, auto_banned


async def has_active_order(passenger_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT 1 FROM orders WHERE passenger_id = ? AND status IN ('searching', 'accepted', 'arrived', 'in_progress') LIMIT 1",
            (passenger_id,),
        ) as cur:
            return await cur.fetchone() is not None


# ---------- ВОДИТЕЛИ И СТАТИСТИКА СПРОСА ----------
async def get_driver(user_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """
            SELECT full_name, phone, car_model, car_color, car_plate,
                   status, shift_until, is_busy, is_online, rating_sum, rating_count
            FROM drivers WHERE user_id = ?
            """,
            (user_id,),
        ) as cur:
            return await cur.fetchone()


async def upsert_driver(
    user_id: int, full_name: str, phone: str, model: str, color: str, plate: str, status: str = "pending"
):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO drivers (user_id, full_name, phone, car_model, car_color, car_plate, status)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                full_name=excluded.full_name,
                phone=excluded.phone,
                car_model=excluded.car_model,
                car_color=excluded.car_color,
                car_plate=excluded.car_plate,
                status=excluded.status
            """,
            (user_id, full_name, phone, model, color, plate.upper(), status),
        )
        await db.commit()


async def get_all_drivers():
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """
            SELECT user_id, full_name, car_model, car_plate, status, is_busy
            FROM drivers
            ORDER BY status ASC, full_name ASC
            """
        ) as cur:
            return await cur.fetchall()


async def delete_driver(user_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("DELETE FROM drivers WHERE user_id = ?", (user_id,))
        await db.execute(
            "DELETE FROM shift_payments WHERE driver_id = ? AND status = 'pending'",
            (user_id,),
        )
        await db.commit()
        return cur.rowcount > 0


async def toggle_driver_online(user_id: int) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT is_online FROM drivers WHERE user_id = ?", (user_id,)) as cur:
            row = await cur.fetchone()
        new_val = 0 if (row and row[0] == 1) else 1
        await db.execute("UPDATE drivers SET is_online = ? WHERE user_id = ?", (new_val, user_id))
        await db.commit()
        return new_val


async def get_pending_drivers():
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT user_id, full_name, phone, car_model, car_color, car_plate FROM drivers WHERE status = 'pending'"
        ) as cur:
            return await cur.fetchall()


async def set_driver_status(user_id: int, status: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE drivers SET status = ? WHERE user_id = ?", (status, user_id))
        await db.commit()


async def extend_driver_shift(user_id: int, hours: int = 24) -> int:
    now = int(time.time())
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT shift_until FROM drivers WHERE user_id = ?", (user_id,)) as cur:
            row = await cur.fetchone()
        base = max(now, row[0] if row else now)
        new_until = base + hours * 3600
        await db.execute(
            "UPDATE drivers SET shift_until = ?, is_online = 1 WHERE user_id = ?",
            (new_until, user_id),
        )
        await db.commit()
        return new_until


async def get_active_free_drivers() -> list[int]:
    now = int(time.time())
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT user_id FROM drivers WHERE status = 'approved' AND shift_until > ? AND is_busy = 0 AND is_online = 1",
            (now,),
        ) as cur:
            return [row[0] for row in await cur.fetchall()]


async def get_unpaid_approved_drivers() -> list[int]:
    now = int(time.time())
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT user_id FROM drivers WHERE status = 'approved' AND shift_until <= ?",
            (now,),
        ) as cur:
            return [row[0] for row in await cur.fetchall()]


async def get_all_approved_drivers():
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """
            SELECT user_id, full_name, car_model, car_plate, shift_until, is_online, is_busy
            FROM drivers
            WHERE status = 'approved'
            ORDER BY shift_until DESC
            """
        ) as cur:
            return await cur.fetchall()


async def get_demand_stats() -> tuple[int, int, int, int, int]:
    """Возвращает: (ждут_сейчас, за_час, за_24ч, на_смене, свободны_онлайн)."""
    now = int(time.time())
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT COUNT(*) FROM orders WHERE status = 'searching'") as c:
            waiting_now = (await c.fetchone())[0]
        async with db.execute("SELECT COUNT(*) FROM orders WHERE created_at >= ?", (now - 3600,)) as c:
            last_hour = (await c.fetchone())[0]
        async with db.execute("SELECT COUNT(*) FROM orders WHERE created_at >= ?", (now - 86400,)) as c:
            last_24h = (await c.fetchone())[0]
        async with db.execute(
            "SELECT COUNT(*) FROM drivers WHERE status = 'approved' AND shift_until > ?", (now,)
        ) as c:
            on_shift = (await c.fetchone())[0]
        async with db.execute(
            "SELECT COUNT(*) FROM drivers WHERE status = 'approved' AND shift_until > ? AND is_online = 1 AND is_busy = 0",
            (now,),
        ) as c:
            online_free = (await c.fetchone())[0]
    return waiting_now, last_hour, last_24h, on_shift, online_free


async def add_driver_rating(driver_id: int, stars: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE drivers SET rating_sum = rating_sum + ?, rating_count = rating_count + 1 WHERE user_id = ?",
            (stars, driver_id),
        )
        await db.commit()


# ---------- ОПЛАТЫ СМЕН ----------
async def has_pending_shift_payment(driver_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT 1 FROM shift_payments WHERE driver_id = ? AND status = 'pending' LIMIT 1",
            (driver_id,),
        ) as cur:
            return await cur.fetchone() is not None


async def create_shift_payment(driver_id: int, code: str, amount: float) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "INSERT INTO shift_payments (driver_id, code, amount, status, created_at) VALUES (?, ?, ?, 'pending', ?)",
            (driver_id, code, amount, int(time.time())),
        )
        await db.commit()
        return cur.lastrowid


async def resolve_shift_payment(payment_id: int, new_status: str) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "UPDATE shift_payments SET status = ? WHERE id = ? AND status = 'pending'",
            (new_status, payment_id),
        )
        await db.commit()
        return cur.rowcount > 0


# ---------- ЗАКАЗЫ ----------
async def create_order(passenger_id: int, passenger_name: str, data: dict) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """
            INSERT INTO orders (
                passenger_id, passenger_name,
                from_lat, from_lon, from_address,
                to_lat, to_lon, to_address,
                distance_km, price, comment, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                passenger_id,
                passenger_name,
                data["from_lat"],
                data["from_lon"],
                data["from_address"],
                data["to_lat"],
                data["to_lon"],
                data["to_address"],
                data["distance_km"],
                data["price"],
                data["comment"],
                int(time.time()),
            ),
        )
        await db.commit()
        return cur.lastrowid


async def get_searching_orders(limit: int = 10):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT id, distance_km, price, from_address, to_address FROM orders WHERE status = 'searching' ORDER BY id DESC LIMIT ?",
            (limit,),
        ) as cur:
            return await cur.fetchall()


async def cancel_searching_order(order_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "UPDATE orders SET status = 'cancelled', cancelled_by = 'passenger', cancel_reason = 'Отменено во время поиска' WHERE id = ? AND status = 'searching'",
            (order_id,),
        )
        await db.commit()
        return cur.rowcount > 0


async def cancel_active_order(order_id: int, cancelled_by: str, reason: str) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT passenger_id, driver_id FROM orders WHERE id = ? AND status IN ('accepted', 'arrived')",
            (order_id,),
        ) as cur:
            row = await cur.fetchone()
        if not row:
            return False

        p_id, drv_id = row
        await db.execute(
            "UPDATE orders SET status = 'cancelled', cancelled_by = ?, cancel_reason = ? WHERE id = ?",
            (cancelled_by, reason, order_id),
        )
        if drv_id:
            await db.execute("UPDATE drivers SET is_busy = 0 WHERE user_id = ?", (drv_id,))
        if cancelled_by == "passenger":
            await db.execute("UPDATE passengers SET cancelled_orders = cancelled_orders + 1 WHERE user_id = ?", (p_id,))
        await db.commit()
        return True


async def accept_order_atomic(order_id: int, driver_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "UPDATE orders SET driver_id = ?, status = 'accepted' WHERE id = ? AND status = 'searching'",
            (driver_id, order_id),
        )
        if cur.rowcount == 0:
            return False
        await db.execute("UPDATE drivers SET is_busy = 1 WHERE user_id = ?", (driver_id,))
        await db.commit()
        return True


async def get_order(order_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """
            SELECT id, passenger_id, driver_id, from_lat, from_lon, from_address,
                   to_lat, to_lon, to_address, distance_km, price, comment, status
            FROM orders WHERE id = ?
            """,
            (order_id,),
        ) as cur:
            return await cur.fetchone()


async def get_passenger_active_order(passenger_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """
            SELECT id, passenger_id, driver_id, from_lat, from_lon, from_address,
                   to_lat, to_lon, to_address, distance_km, price, comment, status
            FROM orders
            WHERE passenger_id = ? AND status IN ('searching', 'accepted', 'arrived', 'in_progress')
            ORDER BY id DESC LIMIT 1
            """,
            (passenger_id,),
        ) as cur:
            return await cur.fetchone()


async def get_driver_active_order(driver_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """
            SELECT id, passenger_id, driver_id, from_lat, from_lon, from_address,
                   to_lat, to_lon, to_address, distance_km, price, comment, status
            FROM orders
            WHERE driver_id = ? AND status IN ('accepted', 'arrived', 'in_progress')
            ORDER BY id DESC LIMIT 1
            """,
            (driver_id,),
        ) as cur:
            return await cur.fetchone()


async def set_order_status(
    order_id: int, status: str, free_driver_id: int | None = None, complete_passenger_id: int | None = None
):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE orders SET status = ? WHERE id = ?", (status, order_id))
        if free_driver_id is not None:
            await db.execute("UPDATE drivers SET is_busy = 0 WHERE user_id = ?", (free_driver_id,))
        if complete_passenger_id is not None:
            await db.execute(
                "UPDATE passengers SET completed_orders = completed_orders + 1 WHERE user_id = ?",
                (complete_passenger_id,),
            )
        await db.commit()