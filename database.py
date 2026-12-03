import aiosqlite
import os
import shutil
import time
import secrets

DB_NAME = os.getenv("DB_PATH", "bot_database.db")

if DB_NAME != "bot_database.db":
    os.makedirs(os.path.dirname(DB_NAME), exist_ok=True)



async def init_db():
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                nickname TEXT,
                wallet_address TEXT,
                custom_price REAL,
                payment_status TEXT DEFAULT 'none',
                payment_created_at INTEGER DEFAULT 0,
                is_member INTEGER DEFAULT 0,
                last_payout_claim TEXT DEFAULT '',
                ref_code TEXT UNIQUE,
                referrer_id INTEGER DEFAULT NULL,
                ref_balance REAL DEFAULT 0.0,
                monthly_obshak_paid REAL DEFAULT 0.0,
                obshak_unique_price REAL DEFAULT NULL,
                obshak_price_created_at INTEGER DEFAULT 0,
                last_reminder_date TEXT DEFAULT '',
                share_percent REAL DEFAULT 100.0
            )
        """)

        cursor = await db.execute("PRAGMA table_info(users)")
        columns = [row[1] for row in await cursor.fetchall()]

        migrations = {
            "payment_status": "TEXT DEFAULT 'none'",
            "payment_created_at": "INTEGER DEFAULT 0",
            "is_member": "INTEGER DEFAULT 0",
            "last_payout_claim": "TEXT DEFAULT ''",
            "ref_code": "TEXT",
            "referrer_id": "INTEGER DEFAULT NULL",
            "ref_balance": "REAL DEFAULT 0.0",
            "monthly_obshak_paid": "REAL DEFAULT 0.0",
            "obshak_unique_price": "REAL DEFAULT NULL",
            "obshak_price_created_at": "INTEGER DEFAULT 0",
            "last_reminder_date": "TEXT DEFAULT ''",
            "share_percent": "REAL DEFAULT 100.0"
        }
        for col, col_type in migrations.items():
            if col not in columns:
                await db.execute(f"ALTER TABLE users ADD COLUMN {col} {col_type}")

        await db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_ref_code ON users(ref_code)")

        await db.execute("""
            CREATE TABLE IF NOT EXISTS used_txs (
                tx_id TEXT PRIMARY KEY
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                tx_type TEXT,
                amount REAL,
                description TEXT,
                created_at INTEGER
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS payment_requests (
                request_id TEXT PRIMARY KEY,
                user_id INTEGER,
                req_type TEXT,
                expected_amount REAL,
                status TEXT DEFAULT 'pending',
                created_at INTEGER
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS support_dialogs (
                user_id INTEGER PRIMARY KEY,
                admin_id INTEGER DEFAULT NULL,
                status TEXT DEFAULT 'open',
                created_at INTEGER
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS former_members (
                user_id INTEGER PRIMARY KEY,
                left_at INTEGER
            )
        """)

        default_payout_day = os.getenv("PAYOUT_DAY", "15")
        await db.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES ('payout_day', ?)",
            (default_payout_day,)
        )
        await db.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES ('obshak_deadline_day', '25')"
        )
        await db.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES ('last_obshak_reset_ym', '')"
        )
        await db.commit()


# --- Работа с заявками на вход и пополнение общака ---

async def create_payment_request(user_id: int, req_type: str, expected_amount: float | None = None) -> str:
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "UPDATE payment_requests SET status = 'cancelled' WHERE user_id = ? AND req_type = ? AND status = 'pending'",
            (user_id, req_type)
        )
        while True:
            req_id = f"REQ-{secrets.token_hex(3).upper()}"
            cursor = await db.execute("SELECT request_id FROM payment_requests WHERE request_id = ?", (req_id,))
            if not await cursor.fetchone():
                await db.execute(
                    "INSERT INTO payment_requests (request_id, user_id, req_type, expected_amount, status, created_at) VALUES (?, ?, ?, ?, 'pending', ?)",
                    (req_id, user_id, req_type, expected_amount, int(time.time()))
                )
                await db.commit()
                return req_id


async def get_payment_request(req_id: str):
    clean_id = req_id.strip().upper().lstrip("#")
    if not clean_id.startswith("REQ-"):
        clean_id = f"REQ-{clean_id}"
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM payment_requests WHERE request_id = ?", (clean_id,))
        return await cursor.fetchone()


async def get_latest_pending_request(user_id: int):
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM payment_requests WHERE user_id = ? AND status = 'pending' ORDER BY created_at DESC LIMIT 1",
            (user_id,)
        )
        return await cursor.fetchone()


async def complete_latest_request(user_id: int, req_type: str) -> str | None:
    async with aiosqlite.connect(DB_NAME) as db:
        cursor = await db.execute(
            "SELECT request_id FROM payment_requests WHERE user_id = ? AND req_type = ? AND status = 'pending' ORDER BY created_at DESC LIMIT 1",
            (user_id, req_type)
        )
        row = await cursor.fetchone()
        if row:
            req_id = row[0]
            await db.execute("UPDATE payment_requests SET status = 'paid' WHERE request_id = ?", (req_id,))
            await db.commit()
            return req_id
        return None
# --- История операций и статистика общака ---

async def log_transaction(user_id: int, tx_type: str, amount: float, description: str):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "INSERT INTO transactions (user_id, tx_type, amount, description, created_at) VALUES (?, ?, ?, ?, ?)",
            (user_id, tx_type, amount, description, int(time.time()))
        )
        await db.commit()


async def get_user_transactions(user_id: int, limit: int = 10):
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM transactions WHERE user_id = ? ORDER BY id DESC LIMIT ?",
            (user_id, limit)
        )
        return await cursor.fetchall()


async def get_obshak_stats() -> dict:
    """Возвращает статистику пополнений и профита общака с момента последнего сброса."""
    reset_ts = int(await get_setting("obshak_reset_at", "0"))

    async with aiosqlite.connect(DB_NAME) as db:
        cursor = await db.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM transactions WHERE tx_type = 'entry' AND created_at > ?",
            (reset_ts,)
        )
        entry_sum = (await cursor.fetchone())[0]

        cursor = await db.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM transactions WHERE tx_type = 'obshak' AND created_at > ?",
            (reset_ts,)
        )
        obshak_sum = (await cursor.fetchone())[0]

        cursor = await db.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM transactions WHERE tx_type = 'cycle_profit' AND created_at > ?",
            (reset_ts,)
        )
        profit_sum = (await cursor.fetchone())[0]

        cursor = await db.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM transactions WHERE tx_type = 'ref_bonus' AND created_at > ?",
            (reset_ts,)
        )
        ref_sum = (await cursor.fetchone())[0]

        total_gross = round(entry_sum + obshak_sum + profit_sum, 2)
        total_net = round(total_gross - ref_sum, 2)

        return {
            "entry_sum": round(entry_sum, 2),
            "obshak_sum": round(obshak_sum, 2),
            "profit_sum": round(profit_sum, 2),
            "ref_sum": round(ref_sum, 2),
            "total_gross": total_gross,
            "total_net": total_net,
            "reset_ts": reset_ts
        }

async def reset_obshak_balance():
    """Фиксирует время сброса баланса общака для нового расчетного периода."""
    await set_setting("obshak_reset_at", str(int(time.time())))


# --- Пользователи, бывшие участники, общак и рефералы ---

async def mark_as_former_member(user_id: int):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "INSERT OR REPLACE INTO former_members (user_id, left_at) VALUES (?, ?)",
            (user_id, int(time.time()))
        )
        await db.commit()


async def is_former_member(user_id: int) -> bool:
    async with aiosqlite.connect(DB_NAME) as db:
        cursor = await db.execute("SELECT user_id FROM former_members WHERE user_id = ?", (user_id,))
        return (await cursor.fetchone()) is not None


async def generate_unique_ref_code(user_id: int) -> str:
    user = await get_user(user_id)
    if user and user["ref_code"]:
        return user["ref_code"]

    async with aiosqlite.connect(DB_NAME) as db:
        while True:
            code = f"FAM-{secrets.token_hex(3).upper()}"
            cursor = await db.execute("SELECT user_id FROM users WHERE ref_code = ?", (code,))
            if not await cursor.fetchone():
                await db.execute("UPDATE users SET ref_code = ? WHERE user_id = ?", (code, user_id))
                await db.commit()
                return code


async def get_user_by_ref_code(code: str):
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM users WHERE UPPER(ref_code) = ? AND is_member = 1",
            (code.strip().upper(),)
        )
        return await cursor.fetchone()


async def get_user_by_wallet(wallet: str):
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM users WHERE LOWER(wallet_address) = ? AND is_member = 1",
            (wallet.strip().lower(),)
        )
        return await cursor.fetchone()


async def add_obshak_contribution(user_id: int, amount: float):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "UPDATE users SET monthly_obshak_paid = ROUND(COALESCE(monthly_obshak_paid, 0) + ?, 2) WHERE user_id = ?",
            (amount, user_id)
        )
        await db.commit()


async def get_active_members():
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM users WHERE is_member = 1")
        return await cursor.fetchall()


async def reset_all_monthly_obshak():
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "UPDATE users SET monthly_obshak_paid = 0.0, obshak_unique_price = NULL, obshak_price_created_at = 0, last_reminder_date = ''"
        )
        await db.commit()


async def add_ref_bonus(referrer_id: int, bonus_amount: float):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "UPDATE users SET ref_balance = ROUND(COALESCE(ref_balance, 0) + ?, 2) WHERE user_id = ?",
            (bonus_amount, referrer_id)
        )
        await db.commit()


async def get_referrals_count(referrer_id: int) -> int:
    async with aiosqlite.connect(DB_NAME) as db:
        cursor = await db.execute(
            "SELECT COUNT(*) FROM users WHERE referrer_id = ? AND is_member = 1",
            (referrer_id,)
        )
        row = await cursor.fetchone()
        return row[0] if row else 0
async def add_or_update_user(user_id: int, **kwargs):
    async with aiosqlite.connect(DB_NAME) as db:
        cursor = await db.execute("SELECT user_id FROM users WHERE user_id = ?", (user_id,))
        if not await cursor.fetchone():
            await db.execute("INSERT INTO users (user_id) VALUES (?)", (user_id,))

        for key, value in kwargs.items():
            await db.execute(f"UPDATE users SET {key} = ? WHERE user_id = ?", (value, user_id))
        await db.commit()


async def reset_user(user_id: int):
    await mark_as_former_member(user_id)
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("DELETE FROM users WHERE user_id = ?", (user_id,))
        await db.execute("DELETE FROM transactions WHERE user_id = ?", (user_id,))
        await db.execute("DELETE FROM payment_requests WHERE user_id = ?", (user_id,))
        await db.execute("DELETE FROM support_dialogs WHERE user_id = ?", (user_id,))
        await db.commit()


async def get_user(user_id: int):
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
        return await cursor.fetchone()


async def get_all_members():
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("""
            SELECT 
                u.user_id,
                u.nickname,
                u.wallet_address,
                u.ref_balance,
                u.monthly_obshak_paid,
                u.share_percent,
                COALESCE((
                    SELECT SUM(t.amount) 
                    FROM transactions t 
                    WHERE t.user_id = u.user_id AND t.tx_type = 'ref_bonus'
                ), 0.0) AS total_ref_earned
            FROM users u
            WHERE u.is_member = 1
        """)
        return await cursor.fetchall()


async def get_pending_payments():
    cutoff = int(time.time()) - 43200
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM users WHERE payment_status = 'pending' AND payment_created_at > ?",
            (cutoff,)
        )
        return await cursor.fetchall()


async def is_tx_used(tx_id: str) -> bool:
    async with aiosqlite.connect(DB_NAME) as db:
        cursor = await db.execute("SELECT tx_id FROM used_txs WHERE tx_id = ?", (tx_id,))
        return (await cursor.fetchone()) is not None


async def mark_tx_used(tx_id: str):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("INSERT OR IGNORE INTO used_txs (tx_id) VALUES (?)", (tx_id,))
        await db.commit()


async def get_all_user_ids() -> list[int]:
    async with aiosqlite.connect(DB_NAME) as db:
        cursor = await db.execute("SELECT user_id FROM users")
        rows = await cursor.fetchall()
        return [row[0] for row in rows]


async def get_setting(key: str, default: str = "") -> str:
    async with aiosqlite.connect(DB_NAME) as db:
        cursor = await db.execute("SELECT value FROM settings WHERE key = ?", (key,))
        row = await cursor.fetchone()
        return row[0] if row else default


async def set_setting(key: str, value: str):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
            (key, str(value))
        )
        await db.commit()


async def get_payout_day() -> int:
    val = await get_setting("payout_day", os.getenv("PAYOUT_DAY", "15"))
    return int(val)


async def set_payout_day(day: int):
    await set_setting("payout_day", str(day))


async def get_obshak_deadline_day() -> int:
    val = await get_setting("obshak_deadline_day", "25")
    return int(val)


async def set_obshak_deadline_day(day: int):
    await set_setting("obshak_deadline_day", str(day))


# --- Диалоги с поддержкой ---

async def open_support_dialog(user_id: int):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "INSERT OR REPLACE INTO support_dialogs (user_id, admin_id, status, created_at) VALUES (?, NULL, 'open', ?)",
            (user_id, int(time.time()))
        )
        await db.commit()


async def assign_admin_to_dialog(user_id: int, admin_id: int):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "UPDATE support_dialogs SET admin_id = ?, status = 'open' WHERE user_id = ?",
            (admin_id, user_id)
        )
        await db.commit()


async def get_open_dialog_by_user(user_id: int):
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM support_dialogs WHERE user_id = ? AND status = 'open'",
            (user_id,)
        )
        return await cursor.fetchone()


async def get_open_dialog_by_admin(admin_id: int):
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM support_dialogs WHERE admin_id = ? AND status = 'open'",
            (admin_id,)
        )
        return await cursor.fetchone()


async def close_support_dialog(user_id: int):
    async with aiosqlite.connect(DB_NAME) as db:
        row = await get_open_dialog_by_user(user_id)
        await db.execute("DELETE FROM support_dialogs WHERE user_id = ?", (user_id,))
        await db.commit()
        return row
async def get_transfer_fee() -> float:
    val = await get_setting("transfer_fee_usdt", "3.5")
    return float(val)


async def set_transfer_fee(fee: float):
    await set_setting("transfer_fee_usdt", str(round(fee, 2)))
