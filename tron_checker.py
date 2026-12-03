import asyncio
import datetime
import logging
import os
import aiohttp
from aiogram import Bot
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import BaseStorage, StorageKey
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from database import (
    get_pending_payments, is_tx_used, mark_tx_used,
    add_or_update_user, add_ref_bonus,
    get_user_by_wallet, add_obshak_contribution, get_user,
    get_active_members, get_obshak_deadline_day,
    get_setting, set_setting, reset_all_monthly_obshak,
    log_transaction, complete_latest_request
)

USDT_CONTRACT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
MIN_MONTHLY_OBSHAK = 20.0
MIN_OBSHAK_DEPOSIT = 1.0
MAX_OBSHAK_DEPOSIT = 1_000_000.0


def calc_share_percent(paid_amount: float) -> float:
    if paid_amount <= 0:
        return 0.0
    pct = round((paid_amount / MIN_MONTHLY_OBSHAK) * 100, 2)
    return min(100.0, pct)


async def fetch_trc20_transfers(wallet: str, api_key: str | None) -> list[dict]:
    url = "https://" + "api.trongrid.io/v1/accounts/" + wallet.strip() + "/transactions/trc20"
    params = {
        "only_to": "true",
        "only_confirmed": "true",
        "limit": 50,
        "contract_address": USDT_CONTRACT
    }
    headers = {"Accept": "application/json"}
    if api_key:
        headers["TRON-PRO-API-KEY"] = api_key

    connector = aiohttp.TCPConnector(ssl=False)
    async with aiohttp.ClientSession(connector=connector) as session:
        async with session.get(url, params=params, headers=headers, timeout=15) as resp:
            if resp.status != 200:
                logging.warning(f"TronGrid API вернул статус {resp.status} для URL: {resp.url}")
                return []
            data = await resp.json()
            return data.get("data", [])


async def process_incoming_transfers(bot: Bot, storage: BaseStorage, target_user_id: int | None = None) -> bool:
    """Проверяет входящие транзакции USDT TRC-20 с подробным логированием."""
    from handlers.routes import BotStates

    wallet = (os.getenv("OBSHAK_WALLET") or "").strip()
    api_key = (os.getenv("TRONGRID_API_KEY") or "").strip()
    if not wallet:
        logging.warning("[TRON] Переменная OBSHAK_WALLET не задана в настройках!")
        return False

    transfers = await fetch_trc20_transfers(wallet, api_key)
    pending_users = await get_pending_payments()
    active_members = await get_active_members()
    found_for_target = False

    for tx in transfers:
        tx_id = tx.get("transaction_id")
        if not tx_id or await is_tx_used(tx_id):
            continue

        to_address = (tx.get("to") or "").strip()
        if to_address != wallet:
            continue

        raw_value = int(tx.get("value", 0))
        amount = round(raw_value / 1_000_000, 2)
        from_address = (tx.get("from") or "").strip()
        tx_timestamp_sec = int(tx.get("block_timestamp", 0)) // 1000
        # Игнорируем старые транзакции старше 24 часов, чтобы не засорять логи
        if tx_timestamp_sec < (int(datetime.datetime.now().timestamp()) - 86400):
            continue

        logging.info(f"[TRON NEW TX] id={tx_id[:10]}... | сумма={amount} USDT | от={from_address} | ts={tx_timestamp_sec}")

        matched = False

        # 1. Проверка оплаты за вход -> засчитывается в общак и рассчитывается % доли
        for user in pending_users:
            expected_price = round(user["custom_price"], 2)
            if abs(amount - expected_price) <= 0.01 and tx_timestamp_sec >= (user["payment_created_at"] - 600):
                await mark_tx_used(tx_id)
                share_pct = calc_share_percent(amount)
                await add_or_update_user(user["user_id"], payment_status="paid", share_percent=share_pct)
                await add_obshak_contribution(user["user_id"], amount)

                req_id = await complete_latest_request(user["user_id"], "entry")
                req_tag = f" (#{req_id})" if req_id else ""
                await log_transaction(user["user_id"], "entry", amount, f"Оплата входа (доля {share_pct}%){req_tag}")

                logging.info(f"[TRON MATCH ENTRY] Зачислен вход {amount} USDT (доля {share_pct}%) для user_id={user['user_id']}")

                if target_user_id == user["user_id"]:
                    found_for_target = True

                referrer_id = user["referrer_id"]
                if referrer_id and referrer_id != user["user_id"]:
                    bonus = round(amount * 0.12, 2)
                    await add_ref_bonus(referrer_id, bonus)
                    await log_transaction(referrer_id, "ref_bonus", bonus, f"Реф. бонус 12% (вход {amount} USDT)")
                    try:
                        await bot.send_message(
                            chat_id=referrer_id,
                            text=(
                                f"💰 <b>Реферальное начисление!</b>\n"
                                f"По твоему коду зашел новый участник (оплата {amount} USDT).\n"
                                f"Тебе начислено <b>+{bonus} USDT</b> (12%) на баланс в /profile!"
                            )
                        )
                    except Exception:
                        pass

                state_key = StorageKey(
                    bot_id=bot.id,
                    chat_id=user["user_id"],
                    user_id=user["user_id"]
                )
                fsm_context = FSMContext(storage=storage, key=state_key)
                await fsm_context.set_state(BotStates.waiting_nickname)

                await bot.send_message(
                    chat_id=user["user_id"],
                    text=(
                        f"✅ Заявка <code>#{req_id or 'ВХОД'}</code>: оплата <b>{amount} USDT</b> подтверждена и засчитана в общак этого месяца!\n"
                        f"📊 Твоя стартовая доля в клубе: <b>{share_pct}%</b>.\n\n"
                        "Как тебя представить ?\n"
                        "(Введи никнейм, по которому будут к тебе обращаться.\n"
                        "Без стикеров и до 16 символов)"
                    )
                )
                matched = True
                break

        if matched:
            continue

        if not (MIN_OBSHAK_DEPOSIT <= amount <= MAX_OBSHAK_DEPOSIT):
            continue
        # 2. Пополнение общака по привязанному кошельку
        sender_user = await get_user_by_wallet(from_address) if from_address else None
        if sender_user:
            await mark_tx_used(tx_id)
            await add_obshak_contribution(sender_user["user_id"], amount)

            updated = await get_user(sender_user["user_id"])
            total_paid = updated["monthly_obshak_paid"] or 0.0
            new_pct = calc_share_percent(total_paid)
            await add_or_update_user(sender_user["user_id"], share_percent=new_pct)

            req_id = await complete_latest_request(sender_user["user_id"], "obshak")
            req_tag = f" (#{req_id})" if req_id else ""
            await log_transaction(sender_user["user_id"], "obshak", amount, f"Пополнение общака (кошелек){req_tag}")

            logging.info(f"[TRON MATCH WALLET] Зачислено в общак {amount} USDT с кошелька для user_id={sender_user['user_id']}")

            if target_user_id == sender_user["user_id"]:
                found_for_target = True

            header_req = f" по заявке <code>#{req_id}</code>" if req_id else ""
            try:
                await bot.send_message(
                    chat_id=sender_user["user_id"],
                    text=(
                        f"✅ Пополнение общака{header_req} на <b>{amount} USDT</b> засчитано!\n"
                        f"Всего внесено в этом месяце: <b>{total_paid} / {MIN_MONTHLY_OBSHAK} USDT</b> (доля: <b>{new_pct}%</b>)."
                    )
                )
            except Exception:
                pass
            continue

        # 3. Пополнение общака по уникальной сумме с копейками (переводы с биржи)
        for m in active_members:
            u_price = m["obshak_unique_price"]
            created_at = m["obshak_price_created_at"] or 0
            if u_price and abs(round(u_price, 2) - amount) <= 0.01 and tx_timestamp_sec >= (created_at - 600):
                await mark_tx_used(tx_id)
                await add_obshak_contribution(m["user_id"], amount)

                updated = await get_user(m["user_id"])
                total_paid = updated["monthly_obshak_paid"] or 0.0
                new_pct = calc_share_percent(total_paid)

                await add_or_update_user(
                    m["user_id"],
                    obshak_unique_price=None,
                    obshak_price_created_at=0,
                    share_percent=new_pct
                )
                req_id = await complete_latest_request(m["user_id"], "obshak")
                req_tag = f" (#{req_id})" if req_id else ""
                await log_transaction(m["user_id"], "obshak", amount, f"Пополнение общака (биржа){req_tag}")

                logging.info(f"[TRON MATCH EXCHANGE] Зачислено в общак {amount} USDT (биржа) для user_id={m['user_id']}")

                if target_user_id == m["user_id"]:
                    found_for_target = True

                header_req = f" по заявке <code>#{req_id}</code>" if req_id else ""
                try:
                    await bot.send_message(
                        chat_id=m["user_id"],
                        text=(
                            f"✅ Пополнение общака{header_req} на <b>{amount} USDT</b> засчитано!\n"
                            f"Всего внесено в этом месяце: <b>{total_paid} / {MIN_MONTHLY_OBSHAK} USDT</b> (доля: <b>{new_pct}%</b>)."
                        )
                    )
                except Exception:
                    pass
                matched = True
                break

        if not matched:
            logging.info(f"[TRON UNMATCHED] Транзакция {amount} USDT (от {from_address}) не совпала ни с одной активной заявкой (pending={len(pending_users)}).")

    return found_for_target


async def check_obshak_deadlines(bot: Bot):
    """Проверяет дедлайн взноса 20$, рассылает напоминания и предлагает выбор после дедлайна."""
    from handlers.routes import is_admin

    tz = datetime.timezone(datetime.timedelta(hours=5))
    now = datetime.datetime.now(tz)
    today_str = now.date().isoformat()

    deadline_day = await get_obshak_deadline_day()
    members = await get_active_members()
    days_left = deadline_day - now.day

    cycle_key = f"{now.strftime('%Y-%m')}_d{deadline_day}"
    last_reset_cycle = await get_setting("last_obshak_reset_ym", "")

    # 1. Наступил день ПОСЛЕ дедлайна (например, 26-е число)
    if now.day > deadline_day and last_reset_cycle != cycle_key:
        for m in members:
            uid = m["user_id"]
            if is_admin(uid):
                continue

            paid = m["monthly_obshak_paid"] or 0.0
            current_pct = calc_share_percent(paid)

            if paid >= MIN_MONTHLY_OBSHAK:
                await add_or_update_user(uid, share_percent=100.0)
                try:
                    await bot.send_message(
                        chat_id=uid,
                        text=(
                            f"✅ <b>Новый расчетный месяц начат!</b>\n"
                            f"В прошлом периоде ты внес <b>{paid} USDT</b> — твоя доля в клубе: <b>100%</b>.\n"
                            f"Счетчик общака обнулен (0 / 20 USDT до {deadline_day}-го числа)."
                        )
                    )
                except Exception:
                    pass
            else:
                await add_or_update_user(uid, share_percent=current_pct)
                kb = InlineKeyboardMarkup(inline_keyboard=[
                    [
                        InlineKeyboardButton(text="✅ Да, остаюсь в клубе", callback_data="stay_club_yes"),
                        InlineKeyboardButton(text="❌ Нет, выйти", callback_data="stay_club_no")
                    ]
                ])
                try:
                    await bot.send_message(
                        chat_id=uid,
                        text=(
                            f"⏳ <b>Дедлайн общака ({deadline_day}-е число) прошел!</b>\n"
                            f"Ты внес <b>{paid} / {MIN_MONTHLY_OBSHAK} USDT</b> (твоя доля на ближайшую выплату: <b>{current_pct}%</b>).\n\n"
                            f"Хочешь остаться в клубе на следующий месяц?\n"
                            f"<i>(Если нажмешь «Нет» — бот исключит тебя из группы и удалит профиль без права повторного льготного входа).</i>"
                        ),
                        reply_markup=kb
                    )
                except Exception:
                    pass

        await reset_all_monthly_obshak()
        await set_setting("last_obshak_reset_ym", cycle_key)
        logging.info(f"Цикл {cycle_key} закрыт: счетчики обнулены, запросы отправлены.")
        return

    # 2. Напоминания за 3 дня и в день дедлайна
    if now.day <= deadline_day and days_left in (3, 0):
        for m in members:
            uid = m["user_id"]
            if is_admin(uid):
                continue

            paid = m["monthly_obshak_paid"] or 0.0
            if paid >= MIN_MONTHLY_OBSHAK:
                continue

            last_rem = m["last_reminder_date"] or ""
            if last_rem == today_str:
                continue

            remaining = round(MIN_MONTHLY_OBSHAK - paid, 2)
            cur_pct = calc_share_percent(paid)
            await add_or_update_user(uid, last_reminder_date=today_str)
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="💳 Пополнить общак", callback_data="prof_obshak")]
            ])
            rem_text = (
                f"⏳ <b>Напоминание о дедлайне ({deadline_day}-е число)!</b>\n"
                f"Внесено: <b>{paid} / {MIN_MONTHLY_OBSHAK} USDT</b> (текущая доля: <b>{cur_pct}%</b>).\n"
                f"Чтобы получить <b>100% доли</b>, осталось докинуть <b>{remaining} USDT</b>."
            )
            try:
                await bot.send_message(chat_id=uid, text=rem_text, reply_markup=kb)
            except Exception:
                pass


async def payment_watcher_loop(bot: Bot, storage: BaseStorage):
    """Фоновая проверка входящих USDT TRC-20 и контроль дедлайна."""
    last_deadline_check = 0

    while True:
        try:
            now_ts = int(datetime.datetime.now().timestamp())

            if now_ts - last_deadline_check >= 600:
                await check_obshak_deadlines(bot)
                last_deadline_check = now_ts

            await process_incoming_transfers(bot, storage)

        except Exception as e:
            logging.error(f"Ошибка в фоновой проверке платежей TRON: {e}")

        await asyncio.sleep(15)
