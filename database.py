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
                rating_sum INTEGER DEFAULT 5,
                rating_count INTEGER DEFAULT 1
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
                status TEXT DEFAULT 'searching'
            )
        """)

        # Мягкая миграция, если файл taxi.db уже существовал ранее
        for sql in (
            "ALTER TABLE settings ADD COLUMN default_city TEXT DEFAULT 'Москва'",
            "ALTER TABLE orders ADD COLUMN from_address TEXT DEFAULT ''",
            "ALTER TABLE orders ADD COLUMN to_address TEXT DEFAULT ''",
        ):
            try:
                await db.execute(sql)
            except Exception:
                pass

        await db.commit()


async def create_backup() -> str:
    """Создаёт безопасную копию БД через встроенный SQLite backup API."""
    os.makedirs(DB_DIR, exist_ok=True)
    ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    backup_path = os.path.join(DB_DIR, f"taxi_backup_{ts}.db")
    async with aiosqlite.connect(DB_PATH) as src:
        async with aiosqlite.connect(backup_path) as dst:
            await src.backup(dst)
    return backup_path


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


# ---------- ВОДИТЕЛИ ----------
async def get_driver(user_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """
            SELECT full_name, phone, car_model, car_color, car_plate,
                   status, shift_until, is_busy, rating_sum, rating_count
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
        await db.execute("UPDATE drivers SET shift_until = ? WHERE user_id = ?", (new_until, user_id))
        await db.commit()
        return new_until


async def get_active_free_drivers() -> list[int]:
    now = int(time.time())
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT user_id FROM drivers WHERE status = 'approved' AND shift_until > ? AND is_busy = 0",
            (now,),
        ) as cur:
            return [row[0] for row in await cur.fetchall()]


async def add_driver_rating(driver_id: int, stars: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE drivers SET rating_sum = rating_sum + ?, rating_count = rating_count + 1 WHERE user_id = ?",
            (stars, driver_id),
        )
        await db.commit()


# ---------- ЗАКАЗЫ ----------
async def create_order(passenger_id: int, passenger_name: str, data: dict) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """
            INSERT INTO orders (
                passenger_id, passenger_name,
                from_lat, from_lon, from_address,
                to_lat, to_lon, to_address,
                distance_km, price, comment
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
            ),
        )
        await db.commit()
        return cur.lastrowid


async def cancel_searching_order(order_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "UPDATE orders SET status = 'cancelled' WHERE id = ? AND status = 'searching'",
            (order_id,),
        )
        await db.commit()
        return cur.rowcount > 0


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
            SELECT passenger_id, driver_id, from_lat, from_lon, from_address,
                   to_lat, to_lon, to_address, distance_km, price, comment, status
            FROM orders WHERE id = ?
            """,
            (order_id,),
        ) as cur:
            return await cur.fetchone()


async def set_order_status(order_id: int, status: str, free_driver_id: int | None = None):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE orders SET status = ? WHERE id = ?", (status, order_id))
        if free_driver_id is not None:
            await db.execute("UPDATE drivers SET is_busy = 0 WHERE user_id = ?", (free_driver_id,))
        await db.commit()