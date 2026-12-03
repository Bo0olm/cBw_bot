import os
import time
import random
import asyncio
import datetime
from pathlib import Path
from aiogram import Router, F, Bot
from aiogram.enums import ChatType, ChatMemberStatus
from aiogram.types import (
    Message, CallbackQuery, ChatMemberUpdated,
    InlineKeyboardMarkup, InlineKeyboardButton, FSInputFile
)
from aiogram.filters import (
    CommandStart, Command,
    ChatMemberUpdatedFilter, IS_NOT_MEMBER, IS_MEMBER
)
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.base import BaseStorage, StorageKey
from aiogram.exceptions import TelegramBadRequest

from database import (
    add_or_update_user, get_user, get_all_user_ids,
    get_all_members, get_payout_day, set_payout_day,
    get_obshak_deadline_day, set_obshak_deadline_day,
    generate_unique_ref_code, get_user_by_ref_code, get_referrals_count,
    add_ref_bonus, get_active_members, log_transaction, get_user_transactions,
    add_obshak_contribution, create_payment_request, get_payment_request,
    complete_latest_request, get_latest_pending_request,
    open_support_dialog, assign_admin_to_dialog,
    get_open_dialog_by_user, get_open_dialog_by_admin, close_support_dialog,
    get_obshak_stats, reset_obshak_balance, is_former_member, reset_user,
    get_transfer_fee, set_transfer_fee
)
from tron_checker import process_incoming_transfers

router = Router()
BASE_DIR = Path(__file__).resolve().parent.parent
MEDIA_DIR = BASE_DIR / "media"

MIN_OBSHAK_DEPOSIT = 1.0
MAX_OBSHAK_DEPOSIT = 1_000_000.0
FULL_OBSHAK_PRICE = 20.0


class BotStates(StatesGroup):
    waiting_ready = State()
    waiting_code = State()
    waiting_entry_amount = State()
    waiting_nickname = State()
    changing_nickname = State()
    changing_wallet = State()
    waiting_obshak_amount = State()
    waiting_support_message = State()
    admin_reply_user = State()
    admin_broadcast = State()
    admin_payout_day = State()
    admin_obshak_deadline = State()
    admin_manual_obshak_amount = State()
    admin_search_request = State()
    admin_transfer_fee = State()
    admin_cycle_profit = State()



def get_admin_ids() -> list[int]:
    raw_ids = os.getenv("ADMIN_IDS", "")
    return [int(x.strip()) for x in raw_ids.split(",") if x.strip().isdigit()]


def is_admin(user_id: int) -> bool:
    return user_id in get_admin_ids()


async def has_club_access(user_id: int) -> bool:
    user = await get_user(user_id)
    if not user:
        return False
    return bool(user["is_member"] == 1 and user["payment_status"] == "paid")

async def get_club_rules_text() -> str:
    deadline_day = await get_obshak_deadline_day()
    payout_day = await get_payout_day()
    return (
        f"📜 <b>ПРАВИЛА И УСЛОВИЯ КЛУБА</b>\n\n"
        f"<b>1. Вход и расчёт твоей доли</b>\n"
        f"• Полноценная доля (<b>100%</b>) равна взносу <b>20 USDT</b> в месяц.\n"
        f"• При <b>первом входе</b> можно внести от <b>1 до 20 USDT</b> — бот автоматически закрепит пропорциональный процент доли.\n"
        f"• При выходе и повторном возвращении льготный вход отключается — вернуться можно только на полную долю <b>20 USDT (100%)</b>.\n\n"
        f"<b>2. Ежемесячный взнос и дедлайн</b>\n"
        f"• Каждый месяц до <b>{deadline_day}-го числа</b> необходимо подтвердить долю пополнением общака.\n"
        f"• После дедлайна счётчики обнуляются. Если внесено меньше 20 USDT, бот предложит остаться на новый цикл или выйти с аннулированием профиля.\n\n"
        f"<b>3. Формирование и деление банка</b>\n"
        f"• Банк складывается из взносов участников и профита цикла (за вычетом реф. начислений 12% и сетевой комиссии Trust Wallet за переводы).\n"
        f"• В день выплат весь чистый банк делится между участниками пропорционально их долям.\n\n"
        f"<b>4. Выплаты</b>\n"
        f"• Заявка на вывод доли подаётся в профиле <b>{payout_day}-го числа</b> (нужен привязанный кошелёк <b>USDT TRC-20</b>).\n"
        f"• Реферальные бонусы (<b>12%</b>) можно выводить в любой день.\n\n"
        f"<b>5. Честные риски и порядок</b>\n"
        f"• Мы работаем общим банком: прибыль и риски общие, фиксированных «гарантий» нет.\n"
        f"• Запрещены мультиаккаунты (ввод своего реф. кода), спам и оскорбления — за нарушение профиль аннулируется без возврата взноса."
    )


async def build_profile_view(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    """Формирует актуальный текст и клавиатуру для панели /profile (без никнейма)."""
    ref_code = await generate_unique_ref_code(user_id)
    user = await get_user(user_id)
    deadline_day = await get_obshak_deadline_day()

    wallet = user["wallet_address"] or "Не привязан"
    ref_balance = user["ref_balance"] or 0.0
    monthly_paid = user["monthly_obshak_paid"] or 0.0
    share_pct = user["share_percent"] if user["share_percent"] is not None else 100.0
    ref_count = await get_referrals_count(user_id)

    status_icon = "✅" if monthly_paid >= FULL_OBSHAK_PRICE else "⚠️"

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💳 Пополнить общак", callback_data="prof_obshak")],
        [
            InlineKeyboardButton(text="📊 Общий банк клуба", callback_data="prof_bank"),
            InlineKeyboardButton(text="👛 Кошелек", callback_data="prof_wallet")
        ],
        [
            InlineKeyboardButton(text="💰 Забрать долю", callback_data="prof_share"),
            InlineKeyboardButton(text="📜 История", callback_data="prof_history")
        ],
        [InlineKeyboardButton(text=f"🤝 Вывести реф. баланс ({ref_balance} USDT)", callback_data="prof_ref_withdraw")],
        [
            InlineKeyboardButton(text="🎰 Казики", callback_data="prof_kaziki"),
            InlineKeyboardButton(text="📚 Гайд по кошельку", callback_data="prof_guide")
        ],
        [
            InlineKeyboardButton(text="📜 Правила клуба", callback_data="prof_rules"),
            InlineKeyboardButton(text="🆘 Помощь / Админ", callback_data="prof_support")
        ]
    ])

    text = (
        f"<b>Твой профиль:</b>\n"
        f"Кошелек (USDT TRC-20): <code>{wallet}</code>\n"
        f"📊 Твоя доля от общака: <b>{share_pct}%</b>\n\n"
        f"<b>Общак (полная доля 20$ до {deadline_day}-го числа):</b>\n"
        f"{status_icon} Внесено в этом месяце: <b>{monthly_paid} / 20.0 USDT</b>\n\n"
        f"<b>Рефералка (12%):</b>\n"
        f"Твой личный код: <code>{ref_code}</code>\n"
        f"Приглашено в семью: <b>{ref_count} чел.</b>\n"
        f"Реферальный баланс: <b>{ref_balance} USDT</b>"
    )
    return text, kb

# --- АДМИН-КОМАНДЫ ---

@router.message(F.chat.type == ChatType.PRIVATE, Command("admin"))
async def cmd_admin(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await message.answer("❌ Нет прав админа.")
        return

    await state.clear()
    current_payout_day = await get_payout_day()
    current_deadline_day = await get_obshak_deadline_day()
    current_fee = await get_transfer_fee()
    total_users_count = len(await get_all_user_ids())
    active_members_count = len(await get_all_members())

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="💰 Баланс общака", callback_data="adm_obshak_balance"),
            InlineKeyboardButton(text="🧮 Рассчитать доли", callback_data="adm_calc_shares")
        ],
        [
            InlineKeyboardButton(text="📈 Внести профит цикла", callback_data="adm_add_profit"),
            InlineKeyboardButton(text="🔄 Сбросить баланс", callback_data="adm_reset_obshak")
        ],
        [InlineKeyboardButton(text="📢 Сделать рассылку", callback_data="adm_broadcast")],
        [InlineKeyboardButton(text="🔎 Найти заявку по ID", callback_data="adm_find_req")],
        [InlineKeyboardButton(text=f"📅 День выплаты доли ({current_payout_day}-е число)", callback_data="adm_payout_day")],
        [InlineKeyboardButton(text=f"⏳ Дедлайн общака 20$ (до {current_deadline_day}-го числа)", callback_data="adm_obshak_deadline")],
        [InlineKeyboardButton(text=f"⛽️ Комиссия Trust Wallet ({current_fee}$ / перевод)", callback_data="adm_transfer_fee")],
        [InlineKeyboardButton(text="📋 Участники, кошельки и взносы", callback_data="adm_wallets_list")]
    ])


    await message.answer(
        f"<b>Админ-панель</b>\n"
        f"Всего запустили бота: <b>{total_users_count}</b> | Активных участников клуба: <b>{active_members_count}</b>\n"
        f"День выплаты доли: <b>{current_payout_day}-е число</b>\n"
        f"Пополнение общака (полная доля 20$): <b>до {current_deadline_day}-го числа</b>\n"
        f"Комиссия Trust Wallet: <b>{current_fee} USDT</b> за перевод",
        reply_markup=kb
    )



# --- Событие вступления нового участника в закрытую группу ---



# --- Сценарий 1: /start и гайд по криптокошельку ---

@router.message(F.chat.type == ChatType.PRIVATE, CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await add_or_update_user(message.from_user.id)

    if await has_club_access(message.from_user.id):
        text, kb = await build_profile_view(message.from_user.id)
        await message.answer(text, reply_markup=kb)
        return

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="Да", callback_data="wallet_yes"),
            InlineKeyboardButton(text="Нет", callback_data="wallet_no")
        ]
    ])
    await message.answer("Здарова братишка, помочь сделать криптокошелек ?", reply_markup=kb)


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "prof_guide")
async def cb_prof_guide(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="Да", callback_data="guide_yes"),
            InlineKeyboardButton(text="Нет", callback_data="guide_no")
        ],
        [InlineKeyboardButton(text="⬅️ В профиль", callback_data="back_to_profile")]
    ])
    await callback.message.edit_text("Помочь разобраться с криптокошельком ?", reply_markup=kb)
    await callback.answer()


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "wallet_no")
async def cb_wallet_no(callback: CallbackQuery):
    await callback.message.edit_text(
        "А чем тебе тогда помочь ? (Я просто больше нихуя не умею)\nПередумаешь пиши /start"
    )
    await callback.answer()


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "wallet_yes")
async def cb_wallet_yes(callback: CallbackQuery, state: FSMContext):
    await callback.message.edit_text(
        'Оооо, наш человек, щас у всех больших людей есть <a href="https://fkwallet.io">криптокошелек</a>)\nНе забудь подтвердить почту !',
        disable_web_page_preview=True
    )
    await callback.message.answer("Напиши 'Готово' как зарегистрируешься")
    await state.set_state(BotStates.waiting_ready)
    await callback.answer()


@router.message(F.chat.type == ChatType.PRIVATE, BotStates.waiting_ready, F.text.lower() == "готово")
async def msg_ready(message: Message, state: FSMContext):
    await state.clear()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="Да", callback_data="guide_yes"),
            InlineKeyboardButton(text="Нет", callback_data="guide_no")
        ]
    ])
    await message.answer("Помочь разобраться с криптокошельком ?", reply_markup=kb)
@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "guide_no")
async def cb_guide_no(callback: CallbackQuery):
    if await has_club_access(callback.from_user.id):
        text, kb = await build_profile_view(callback.from_user.id)
        await callback.message.edit_text(text, reply_markup=kb)
    else:
        await callback.message.edit_text("Ладно, если что — пиши /start")
    await callback.answer()


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "guide_yes")
async def cb_guide_yes(callback: CallbackQuery):
    buttons = [
        [
            InlineKeyboardButton(text="С телефона", callback_data="device_phone"),
            InlineKeyboardButton(text="С ПК(Ноутбука)", callback_data="device_pc")
        ]
    ]
    if await has_club_access(callback.from_user.id):
        buttons.append([InlineKeyboardButton(text="⬅️ В профиль", callback_data="back_to_profile")])

    await callback.message.edit_text(
        "С каким устройством тебе помочь ?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)
    )
    await callback.answer()


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "device_phone")
async def cb_device_phone(callback: CallbackQuery):
    buttons = [
        [InlineKeyboardButton(text="Как пополнять", callback_data="help_deposit_phone")],
        [InlineKeyboardButton(text="Переводы", callback_data="help_transfer_phone")],
        [InlineKeyboardButton(text="Вывести на карту", callback_data="help_withdraw_phone")]
    ]
    if await has_club_access(callback.from_user.id):
        buttons.append([InlineKeyboardButton(text="⬅️ В профиль", callback_data="back_to_profile")])

    await callback.message.edit_text(
        "Что конкретно интересует ?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)
    )
    await callback.answer()


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "device_pc")
async def cb_device_pc(callback: CallbackQuery):
    buttons = [
        [InlineKeyboardButton(text="Как пополнять", callback_data="help_deposit_pc")],
        [InlineKeyboardButton(text="Переводы", callback_data="help_transfer_pc")],
        [InlineKeyboardButton(text="Вывести на карту", callback_data="help_withdraw_pc")]
    ]
    if await has_club_access(callback.from_user.id):
        buttons.append([InlineKeyboardButton(text="⬅️ В профиль", callback_data="back_to_profile")])

    await callback.message.edit_text(
        "Что конкретно интересует ?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)
    )
    await callback.answer()


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data.startswith("help_"))
async def cb_send_media(callback: CallbackQuery):
    files_map = {
        "help_deposit_phone": "deposit_phone",
        "help_transfer_phone": "transfer_phone",
        "help_withdraw_phone": "withdraw_phone",
        "help_deposit_pc": "deposit_pc",
        "help_transfer_pc": "transfer_pc",
        "help_withdraw_pc": "withdraw_pc",
    }
    base_name = files_map.get(callback.data)
    if not base_name:
        await callback.answer()
        return

    found_file = None
    if MEDIA_DIR.exists():
        for file in MEDIA_DIR.iterdir():
            if file.is_file() and file.stem.lower() == base_name.lower():
                found_file = file
                break

    if found_file:
        media_file = FSInputFile(found_file)
        await callback.message.answer_video(video=media_file)
    else:
        existing = [f.name for f in MEDIA_DIR.iterdir()] if MEDIA_DIR.exists() else "папка media не существует"
        print(f"[MEDIA DEBUG] Искал '{base_name}.*' в '{MEDIA_DIR}'. Внутри: {existing}")
        await callback.message.answer(f"[Файл {base_name} не найден в папке media/]")
    await callback.answer()


# --- Сценарий 2: Секретный вход ---

@router.message(F.chat.type == ChatType.PRIVATE, F.text.lower().contains("деньги") | F.text.lower().contains("клуб"))
async def msg_secret_trigger(message: Message, state: FSMContext):
    await message.answer("Введи секретный код (или код пригласившего):")
    await state.set_state(BotStates.waiting_code)


@router.message(F.chat.type == ChatType.PRIVATE, BotStates.waiting_code)
async def msg_check_code(message: Message, state: FSMContext):
    if not message.text:
        await state.clear()
        await message.answer("Йоу бро, ты помоему чем-то ошибся.")
        return

    entered_code = message.text.strip()
    secret_code = os.getenv("SECRET_CODE", "")

    referrer = await get_user_by_ref_code(entered_code)

    if referrer and referrer["user_id"] == message.from_user.id:
        await state.clear()
        await message.answer("Йоу бро, свой же код вводить нельзя)")
        return

    if referrer:
        await add_or_update_user(message.from_user.id, referrer_id=referrer["user_id"])
        is_valid = True
    elif entered_code == secret_code:
        is_valid = True
    else:
        is_valid = False

    await state.clear()

    if is_valid:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="Да", callback_data="club_yes"),
                InlineKeyboardButton(text="Нет", callback_data="club_no")
            ]
        ])
        await message.answer("Йоу, ты в курсе, этот клуб не для простаков ?", reply_markup=kb)
    else:
        await message.answer("Йоу бро, ты помоему чем-то ошибся.")


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "club_no")
async def cb_club_no(callback: CallbackQuery):
    await callback.message.edit_text("Йоу бро, ты помоему чем-то ошибся")
    await callback.answer()
async def issue_entry_invoice(message_or_cb, user_id: int, base_amount: float, is_edit: bool = False):
    whole = int(base_amount)
    if whole >= 20:
        cents = random.randint(1, 99) / 100.0
        unique_price = round(20.0 + cents, 2)
        expected_pct = 100.0
    else:
        cents = random.randint(1, 99) / 100.0
        unique_price = round(whole + cents, 2)
        expected_pct = min(100.0, round((unique_price / FULL_OBSHAK_PRICE) * 100, 2))

    await add_or_update_user(
        user_id,
        custom_price=unique_price,
        payment_status="pending",
        payment_created_at=int(time.time())
    )
    req_id = await create_payment_request(user_id, "entry", unique_price)
    wallet = os.getenv("OBSHAK_WALLET")

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Я оплатил / Проверить транзакцию", callback_data="check_payment_now")],
        [InlineKeyboardButton(text="🆘 Проблема с оплатой / Админ", callback_data="prof_support")]
    ])
    text = (
        f"🧾 <b>Заявка на вход:</b> <code>#{req_id}</code>\n\n"
        f"Твоя индивидуальная сумма для входа: <b>{unique_price} USDT (TRC-20)</b>\n"
        f"Твоя стартовая доля в клубе: <b>{expected_pct}%</b> (от полной доли при входе 20$)\n"
        f"Кошелек для перевода: <code>{wallet}</code>\n\n"
        f"⏳ Переведи <b>ровно {unique_price} USDT</b> (с учетом комиссии сети). "
        f"Бот автоматически отследит транзакцию в сети TRON в течение 1–2 минут или можешь нажать кнопку ниже после перевода."
    )
    if is_edit:
        await message_or_cb.message.edit_text("Хорошо, когда человек знает зачем пришел)")
        await message_or_cb.message.answer(text, reply_markup=kb)
    else:
        await message_or_cb.answer(text, reply_markup=kb)


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "club_yes")
async def cb_club_yes(callback: CallbackQuery):
    rules_text = await get_club_rules_text()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Ознакомлен и согласен", callback_data="rules_agreed")],
        [InlineKeyboardButton(text="❌ Не согласен", callback_data="club_no")]
    ])
    await callback.message.edit_text(
        f"Хорошо, когда человек знает зачем пришел)\n\n"
        f"Перед входом ознакомься с правилами клуба:\n\n{rules_text}",
        reply_markup=kb
    )
    await callback.answer()


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "rules_agreed")
async def cb_rules_agreed(callback: CallbackQuery, state: FSMContext):
    user_id = callback.from_user.id

    if await is_former_member(user_id):
        await issue_entry_invoice(callback, user_id, 20.0, is_edit=True)
        await callback.answer()
        return

    await state.set_state(BotStates.waiting_entry_amount)
    await callback.message.edit_text(
        "Отлично, правила приняты 🤝\n\n"
        "Поскольку ты заходишь впервые, можешь выбрать сумму входа от <b>1</b> до <b>20 USDT</b>:\n"
        "• Полный вход <b>20 USDT</b> = <b>100%</b> доли от общака.\n"
        "• Меньшая сумма (например, <b>4 USDT</b>) = пропорциональный % доли (<b>20%</b>).\n\n"
        "Введи сумму в USDT (от <b>1</b> до <b>20</b>):"
    )
    await callback.answer()



@router.message(F.chat.type == ChatType.PRIVATE, BotStates.waiting_entry_amount)
async def msg_waiting_entry_amount(message: Message, state: FSMContext):
    if not message.text:
        await message.answer("Введи сумму числом от 1 до 20:")
        return

    raw = message.text.strip().replace(",", ".").replace("$", "").strip()
    try:
        val = int(float(raw))
    except ValueError:
        await message.answer("Не понял сумму. Введи целое число от <b>1</b> до <b>20</b>:")
        return

    if not (1 <= val <= 20):
        await message.answer("Сумма для первого входа должна быть от <b>1</b> до <b>20 USDT</b>. Попробуй снова:")
        return

    await state.clear()
    await issue_entry_invoice(message, message.from_user.id, float(val), is_edit=False)


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "check_payment_now")
async def cb_check_payment_now(callback: CallbackQuery, bot: Bot, state: FSMContext):
    await callback.answer("Проверяю сеть TRON...", show_alert=False)
    storage: BaseStorage = state.storage
    found = await process_incoming_transfers(bot, storage, target_user_id=callback.from_user.id)

    if not found:
        kb = None
        if await has_club_access(callback.from_user.id):
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🔄 Проверить еще раз", callback_data="check_payment_now")],
                [InlineKeyboardButton(text="⬅️ В профиль", callback_data="back_to_profile")]
            ])
        await callback.message.answer(
            "⏳ Транзакция пока не обнаружена в сети TRON (обычно подтверждение занимает 1–2 минуты).\n"
            "Подожди немного и нажми кнопку еще раз, либо дождись автоматического уведомления.",
            reply_markup=kb
        )


@router.message(F.chat.type == ChatType.PRIVATE, BotStates.waiting_nickname)
async def msg_set_nickname(message: Message, state: FSMContext):
    if not message.text:
        await message.answer("Без стикеров и картинок, брат! Введи обычный текст до 16 символов.")
        return

    nickname = message.text.strip()
    if len(nickname) > 16:
        await message.answer("Слишком длинно! Максимум 16 символов. Попробуй еще раз:")
        return

    await add_or_update_user(message.from_user.id, nickname=nickname, is_member=1)
    personal_ref_code = await generate_unique_ref_code(message.from_user.id)
    await state.clear()

    deadline_day = await get_obshak_deadline_day()

    await message.answer(
        f"Поздравляю, все четко) Добро пожаловать в семью!\n\n"
        f"⚠️ <b>Правило семьи:</b> каждый месяц до <b>{deadline_day}-го числа</b> необходимо пополнять общак "
        f"(полная доля 100% = <b>20 USDT</b>; оплата за вход уже засчитана за этот месяц!).\n\n"
        f"🎟 Твой личный реферальный код: <code>{personal_ref_code}</code>\n"
        f"Передай его проверенному человеку — с каждого, кто введет его при входе, тебе капает <b>12%</b> от стоимости входа!"
    )
    await message.answer("Братиш, рады видеть тебя). Перейти в личный кабинет - /profile")


# --- Выбор участника после дедлайна (Да / Нет) ---

@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "stay_club_yes")
async def cb_stay_club_yes(callback: CallbackQuery):
    if not await has_club_access(callback.from_user.id):
        await callback.answer("Ты уже не состоишь в клубе.", show_alert=True)
        return

    deadline_day = await get_obshak_deadline_day()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💳 Пополнить общак сейчас", callback_data="prof_obshak")],
        [InlineKeyboardButton(text="⬅️ В профиль", callback_data="back_to_profile")]
    ])
    await callback.message.edit_text(
        f"✅ <b>Отлично, ты остаешься в семье!</b>\n\n"
        f"⚠️ <b>Напоминание:</b> цена на полноценную долю (<b>100%</b>) составляет <b>20 USDT</b> в месяц.\n"
        f"До <b>{deadline_day}-го числа</b> пополни общак (от 1 до 20+ USDT): итоговый процент твоей доли в следующем месяце будет рассчитан пропорционально внесенной сумме.",
        reply_markup=kb
    )
    await callback.answer()


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "stay_club_no")
async def cb_stay_club_no(callback: CallbackQuery):
    uid = callback.from_user.id
    await reset_user(uid)

    await callback.message.edit_text(
        "❌ Ты вышел из клуба, а все данные твоего профиля аннулированы.\n"
        "Если захочешь вернуться позже через /start — вход будет доступен только по полной стоимости <b>20 USDT (100%)</b>."
    )
    await callback.answer("Выход выполнен")

# --- Сценарий 3: Команда /profile, общак и история ---

@router.message(F.chat.type == ChatType.PRIVATE, Command("profile"))
async def cmd_profile(message: Message, state: FSMContext):
    await state.clear()
    if not await has_club_access(message.from_user.id):
        await message.answer("Вот щас не понял, ты о чем ?")
        return

    text, kb = await build_profile_view(message.from_user.id)
    await message.answer(text, reply_markup=kb)


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "back_to_profile")
async def cb_back_to_profile(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    if not await has_club_access(callback.from_user.id):
        await callback.answer("Нет доступа!", show_alert=True)
        return

    text, kb = await build_profile_view(callback.from_user.id)
    await callback.message.edit_text(text, reply_markup=kb)
    await callback.answer()


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "prof_obshak")
async def cb_prof_obshak(callback: CallbackQuery, state: FSMContext):
    if not await has_club_access(callback.from_user.id):
        await callback.answer("Нет доступа!", show_alert=True)
        return

    await state.clear()
    deadline_day = await get_obshak_deadline_day()
    user = await get_user(callback.from_user.id)
    monthly_paid = user["monthly_obshak_paid"] or 0.0

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="👛 Со своего кошелька", callback_data="obshak_from_wallet")],
        [InlineKeyboardButton(text="🏦 С биржи (Bybit, Binance и др.)", callback_data="obshak_from_exchange")],
        [InlineKeyboardButton(text="⬅️ В профиль", callback_data="back_to_profile")]
    ])

    await callback.message.edit_text(
        f"<b>Пополнение общака (USDT TRC-20):</b>\n"
        f"Внесено в этом месяце: <b>{monthly_paid} / 20.0 USDT</b> (дедлайн: <b>{deadline_day}-е число</b>)\n"
        f"Полная доля (100%) начисляется при взносе от <b>20 USDT</b>.\n\n"
        f"Откуда будешь переводить?",
        reply_markup=kb
    )
    await callback.answer()


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "obshak_from_wallet")
async def cb_obshak_from_wallet(callback: CallbackQuery):
    if not await has_club_access(callback.from_user.id):
        await callback.answer("Нет доступа!", show_alert=True)
        return

    user = await get_user(callback.from_user.id)
    if not user or not user["wallet_address"]:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Привязать кошелек", callback_data="prof_wallet")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="prof_obshak")]
        ])
        await callback.message.edit_text(
            "⚠️ У тебя еще не привязан личный кошелек!\n"
            "Сначала привяжи адрес USDT TRC-20 в профиле или выбери пополнение «С биржи».",
            reply_markup=kb
        )
        await callback.answer()
        return

    req_id = await create_payment_request(callback.from_user.id, "obshak", None)
    wallet = os.getenv("OBSHAK_WALLET")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Я оплатил / Проверить транзакцию", callback_data="check_payment_now")],
        [InlineKeyboardButton(text="🆘 Проблема с оплатой / Админ", callback_data="prof_support")],
        [InlineKeyboardButton(text="⬅️ В профиль", callback_data="back_to_profile")]
    ])
    await callback.message.edit_text(
        f"🧾 <b>Заявка на пополнение общака:</b> <code>#{req_id}</code>\n\n"
        f"Кошелек общака: <code>{wallet}</code>\n"
        f"Твой привязанный адрес: <code>{user['wallet_address']}</code>\n\n"
        f"Отправь <b>любую сумму от 1 до 1 000 000 USDT</b> со своего привязанного кошелька — "
        f"бот автоматически определит тебя по адресу и зачислит взнос.",
        reply_markup=kb
    )
    await callback.answer()


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "obshak_from_exchange")
async def cb_obshak_from_exchange(callback: CallbackQuery, state: FSMContext):
    if not await has_club_access(callback.from_user.id):
        await callback.answer("Нет доступа!", show_alert=True)
        return

    await state.set_state(BotStates.waiting_obshak_amount)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Отмена", callback_data="back_to_profile")]
    ])
    await callback.message.edit_text(
        "Введи сумму в <b>USDT</b>, которую хочешь внести в общак (от <b>1</b> до <b>1 000 000</b>):\n"
        "<i>Бот добавит к ней случайные копейки, чтобы распознать твой перевод с биржи.</i>",
        reply_markup=kb
    )
    await callback.answer()


@router.message(F.chat.type == ChatType.PRIVATE, BotStates.waiting_obshak_amount)
async def msg_obshak_exchange_amount(message: Message, state: FSMContext):
    if not await has_club_access(message.from_user.id):
        await state.clear()
        return

    cancel_kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Отмена", callback_data="back_to_profile")]
    ])
    if not message.text:
        await message.answer("Введи сумму числом (например, 20 или 50):", reply_markup=cancel_kb)
        return

    raw = message.text.strip().replace(",", ".").replace("$", "").strip()
    try:
        base_amount = float(raw)
    except ValueError:
        await message.answer("Не понял сумму. Введи число от 1 до 1000000 (например, 20):", reply_markup=cancel_kb)
        return

    if not (MIN_OBSHAK_DEPOSIT <= base_amount <= MAX_OBSHAK_DEPOSIT):
        await message.answer("Сумма должна быть от <b>1</b> до <b>1 000 000 USDT</b>. Попробуй еще раз:", reply_markup=cancel_kb)
        return

    whole = int(base_amount)
    if whole >= int(MAX_OBSHAK_DEPOSIT):
        whole = int(MAX_OBSHAK_DEPOSIT) - 1

    active_members = await get_active_members()
    taken_prices = {
        round(m["obshak_unique_price"], 2)
        for m in active_members
        if m["obshak_unique_price"] and m["user_id"] != message.from_user.id
    }

    unique_obshak = None
    for _ in range(100):
        cents = random.randint(1, 99) / 100.0
        candidate = round(whole + cents, 2)
        if candidate not in taken_prices:
            unique_obshak = candidate
            break

    if unique_obshak is None:
        unique_obshak = round(whole + random.randint(1, 99) / 100.0, 2)

    await add_or_update_user(
        message.from_user.id,
        obshak_unique_price=unique_obshak,
        obshak_price_created_at=int(time.time())
    )
    await state.clear()

    req_id = await create_payment_request(message.from_user.id, "obshak", unique_obshak)
    wallet = os.getenv("OBSHAK_WALLET")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Я оплатил / Проверить транзакцию", callback_data="check_payment_now")],
        [InlineKeyboardButton(text="🆘 Проблема с оплатой / Админ", callback_data="prof_support")],
        [InlineKeyboardButton(text="⬅️ В профиль", callback_data="back_to_profile")]
    ])

    await message.answer(
        f"🧾 <b>Заявка на пополнение общака:</b> <code>#{req_id}</code>\n\n"
        f"Кошелек общака: <code>{wallet}</code>\n"
        f"Сумма к переводу: <code>{unique_obshak}</code> <b>USDT</b>\n\n"
        f"⏳ Отправь <b>ровно {unique_obshak} USDT</b> (с учетом комиссии биржи, чтобы на кошелек пришло ровно столько). "
        f"Бот автоматически зачислит пополнение или можешь нажать кнопку проверки ниже.",
        reply_markup=kb
    )


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "prof_bank")
async def cb_prof_bank(callback: CallbackQuery):
    if not await has_club_access(callback.from_user.id):
        await callback.answer("Нет доступа!", show_alert=True)
        return

    stats = await get_obshak_stats()
    members = await get_all_members()
    members_count = len(members)
    fee_per_tx = await get_transfer_fee()
    user = await get_user(callback.from_user.id)
    my_pct = user["share_percent"] if user and user["share_percent"] is not None else 100.0

    total_weight = sum(((m["share_percent"] if m["share_percent"] is not None else 100.0) / 100.0) for m in members)
    total_fees = round(members_count * fee_per_tx, 2)
    distributable = max(0.0, round(stats["total_net"] - total_fees, 2))

    my_est_payout = 0.0
    if total_weight > 0 and distributable > 0:
        my_est_payout = round(distributable * ((my_pct / 100.0) / total_weight), 2)

    wallet = (os.getenv("OBSHAK_WALLET") or "").strip()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔍 Проверить кошелёк на TronScan", url=f"https://tronscan.org{wallet}")],
        [InlineKeyboardButton(text="⬅️ В профиль", callback_data="back_to_profile")]
    ])

    await callback.message.edit_text(
        f"📊 <b>Открытый банк клуба (текущий цикл):</b>\n\n"
        f"👥 Активных участников: <b>{members_count} чел.</b>\n"
        f"🎟 Взносы участников: <b>{round(stats['entry_sum'] + stats['obshak_sum'], 2)} USDT</b>\n"
        f"📈 Заработанный профит цикла: <b>+{stats['profit_sum']} USDT</b>\n"
        f"💵 Чистый банк (за вычетом реф. 12%): <b>{stats['total_net']} USDT</b>\n"
        f"💰 К распределению (за вычетом комиссии сети): <b>{distributable} USDT</b>\n\n"
        f"👤 <b>Твой прогноз:</b>\n"
        f"Твоя доля: <b>{my_pct}%</b> → ориентировочно <b>~{my_est_payout} USDT</b>\n\n"
        f"Кошелёк общака: <code>{wallet}</code>",
        reply_markup=kb
    )
    await callback.answer()


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "prof_rules")
async def cb_prof_rules(callback: CallbackQuery):
    if not await has_club_access(callback.from_user.id):
        await callback.answer("Нет доступа!", show_alert=True)
        return

    rules_text = await get_club_rules_text()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ В профиль", callback_data="back_to_profile")]
    ])
    await callback.message.edit_text(rules_text, reply_markup=kb)
    await callback.answer()

# --- Двусторонний диалог с администрацией ---

def get_user_dialog_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔒 Вопрос решен (завершить диалог)", callback_data="close_dialog_user")]
    ])


def get_admin_dialog_kb(user_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Подтвердить вход", callback_data=f"quick_entry_{user_id}"),
            InlineKeyboardButton(text="➕ В общак", callback_data=f"quick_obshak_{user_id}")
        ],
        [InlineKeyboardButton(text="🔒 Завершить диалог", callback_data=f"close_dialog_adm_{user_id}")]
    ])


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "prof_support")
async def cb_prof_support(callback: CallbackQuery, state: FSMContext):
    existing = await get_open_dialog_by_user(callback.from_user.id)
    await state.set_state(BotStates.waiting_support_message)

    if existing:
        await callback.message.answer(
            "💬 <b>У тебя уже открыт диалог с поддержкой!</b>\n"
            "Просто напиши следующее сообщение — оно сразу уйдет администратору.",
            reply_markup=get_user_dialog_kb()
        )
        await callback.answer()
        return

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_support")]
    ])
    await callback.message.answer(
        "🆘 <b>Связь с администрацией:</b>\n\n"
        "Опиши свой вопрос или проблему — откроется прямой диалог с админом.\n"
        "Если вопрос по переводу — прикрепи <b>скриншот чека</b> или <b>хэш (TxID)</b> транзакции.",
        reply_markup=kb
    )
    await callback.answer()


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "cancel_support")
async def cb_cancel_support(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    if await has_club_access(callback.from_user.id):
        text, kb = await build_profile_view(callback.from_user.id)
        await callback.message.edit_text(text, reply_markup=kb)
    else:
        await callback.message.edit_text("Обращение отменено.")
    await callback.answer()
@router.message(F.chat.type == ChatType.PRIVATE, BotStates.waiting_support_message, ~F.text.startswith("/"))
async def msg_support_forward(message: Message, bot: Bot):
    user_id = message.from_user.id
    dialog = await get_open_dialog_by_user(user_id)
    is_first_message = dialog is None

    if is_first_message:
        await open_support_dialog(user_id)
        dialog = await get_open_dialog_by_user(user_id)

    user = await get_user(user_id)
    nickname = user["nickname"] if user and user["nickname"] else "Гость (не в клубе)"
    username = f"@{message.from_user.username}" if message.from_user.username else "нет юзернейма"

    if dialog and dialog["admin_id"]:
        target_admin = dialog["admin_id"]
        try:
            await bot.send_message(
                chat_id=target_admin,
                text=f"💬 <b>Сообщение от {nickname}</b> (<code>{user_id}</code>):"
            )
            await message.copy_to(chat_id=target_admin, reply_markup=get_admin_dialog_kb(user_id))
            await message.answer("✉️ Отправлено администратору.", reply_markup=get_user_dialog_kb())
        except Exception:
            await message.answer("⚠️ Не удалось доставить сообщение админу.")
        return

    user_wallet = f"<code>{user['wallet_address']}</code>" if user and user["wallet_address"] else "<i>не привязан</i>"
    pending_req = await get_latest_pending_request(user_id)
    req_block = ""
    if pending_req:
        r_type = "Вход в клуб" if pending_req["req_type"] == "entry" else "Пополнение общака"
        r_amount = (
            f"<b>{pending_req['expected_amount']} USDT</b>"
            if pending_req["expected_amount"]
            else "любая сумма (со своего кошелька)"
        )
        req_block = (
            f"\n🧾 Активная заявка: <code>#{pending_req['request_id']}</code>\n"
            f"📌 Тип: <b>{r_type}</b>\n"
            f"💵 Сумма пополнения: {r_amount}\n"
        )

    header = (
        f"🆘 <b>Новое обращение в поддержку!</b>\n"
        f"От: <b>{nickname}</b> ({username})\n"
        f"ID: <code>{user_id}</code>\n"
        f"Кошелек: {user_wallet}"
        f"{req_block}"
        f"────────────────────"
    )
    connect_kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💬 Подключиться к диалогу", callback_data=f"reply_user_{user_id}")],
        [
            InlineKeyboardButton(text="✅ Подтвердить вход", callback_data=f"quick_entry_{user_id}"),
            InlineKeyboardButton(text="➕ В общак", callback_data=f"quick_obshak_{user_id}")
        ],
        [InlineKeyboardButton(text="🔒 Закрыть обращение", callback_data=f"close_dialog_adm_{user_id}")]
    ])

    for adm_id in get_admin_ids():
        try:
            await bot.send_message(chat_id=adm_id, text=header)
            await message.copy_to(chat_id=adm_id, reply_markup=connect_kb)
        except Exception:
            pass

    if is_first_message:
        await message.answer(
            "✅ <b>Диалог с поддержкой открыт!</b>\n"
            "Ожидай ответа администратора здесь. Можешь дописать детали, пока админ подключается.",
            reply_markup=get_user_dialog_kb()
        )
    else:
        await message.answer("✉️ Дополнено к обращению.", reply_markup=get_user_dialog_kb())
@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data.startswith("reply_user_"))
async def cb_admin_reply_user(callback: CallbackQuery, state: FSMContext, bot: Bot):
    if not is_admin(callback.from_user.id):
        return

    target_id = int(callback.data.split("_")[2])
    dialog = await get_open_dialog_by_user(target_id)
    if not dialog:
        await open_support_dialog(target_id)

    await assign_admin_to_dialog(target_id, callback.from_user.id)
    await state.update_data(reply_target_id=target_id)
    await state.set_state(BotStates.admin_reply_user)

    user = await get_user(target_id)
    nick = user["nickname"] if user and user["nickname"] else "Гость"

    await callback.message.answer(
        f"🟢 <b>Ты подключился к диалогу с {nick}</b> (ID: <code>{target_id}</code>).\n"
        f"Все твои сообщения и скриншоты теперь напрямую пересылаются участнику.\n"
        f"Чтобы закончить — нажми кнопку ниже.",
        reply_markup=get_admin_dialog_kb(target_id)
    )
    try:
        await bot.send_message(
            chat_id=target_id,
            text="🟢 <b>Администратор подключился к диалогу!</b>",
            reply_markup=get_user_dialog_kb()
        )
    except Exception:
        pass
    await callback.answer()


@router.message(F.chat.type == ChatType.PRIVATE, BotStates.admin_reply_user, ~F.text.startswith("/"))
async def msg_admin_send_reply(message: Message, state: FSMContext, bot: Bot):
    if not is_admin(message.from_user.id):
        return

    data = await state.get_data()
    target_id = data.get("reply_target_id")

    if not target_id:
        dialog = await get_open_dialog_by_admin(message.from_user.id)
        target_id = dialog["user_id"] if dialog else None

    if not target_id:
        await state.clear()
        await message.answer("Активный диалог не найден или уже закрыт.")
        return

    dialog = await get_open_dialog_by_user(target_id)
    if not dialog:
        await state.clear()
        await message.answer("🔒 Пользователь уже завершил этот диалог.")
        return

    try:
        await bot.send_message(chat_id=target_id, text="📩 <b>Администратор:</b>")
        await message.copy_to(chat_id=target_id, reply_markup=get_user_dialog_kb())
        await message.answer("✓ Доставлено", reply_markup=get_admin_dialog_kb(target_id))
    except Exception as e:
        await message.answer(f"❌ Не удалось доставить сообщение: {e}")
@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "close_dialog_user")
async def cb_close_dialog_user(callback: CallbackQuery, state: FSMContext, bot: Bot):
    user_id = callback.from_user.id
    dialog = await close_support_dialog(user_id)
    await state.clear()

    kb = None
    if await has_club_access(user_id):
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ В профиль", callback_data="back_to_profile")]
        ])

    await callback.message.answer(
        "🔒 <b>Диалог с поддержкой завершен.</b> Спасибо за обращение!",
        reply_markup=kb
    )
    await callback.answer("Диалог закрыт")

    if dialog and dialog["admin_id"]:
        adm_id = dialog["admin_id"]
        adm_state = FSMContext(
            storage=state.storage,
            key=StorageKey(bot_id=bot.id, chat_id=adm_id, user_id=adm_id)
        )
        await adm_state.clear()
        try:
            await bot.send_message(
                chat_id=adm_id,
                text=f"🔒 Пользователь <code>{user_id}</code> отметил вопрос как решенный и <b>завершил диалог</b>."
            )
        except Exception:
            pass


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data.startswith("close_dialog_adm_"))
async def cb_close_dialog_adm(callback: CallbackQuery, state: FSMContext, bot: Bot):
    if not is_admin(callback.from_user.id):
        return

    target_id = int(callback.data.split("_")[3])
    await close_support_dialog(target_id)
    await state.clear()

    user_state = FSMContext(
        storage=state.storage,
        key=StorageKey(bot_id=bot.id, chat_id=target_id, user_id=target_id)
    )
    await user_state.clear()

    await callback.message.answer(f"🔒 <b>Диалог с пользователем <code>{target_id}</code> завершен.</b>")
    await callback.answer("Диалог закрыт")

    kb = None
    if await has_club_access(target_id):
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ В профиль", callback_data="back_to_profile")]
        ])

    try:
        await bot.send_message(
            chat_id=target_id,
            text="🔒 <b>Администратор завершил диалог.</b> Если появятся новые вопросы — пиши снова!",
            reply_markup=kb
        )
    except Exception:
        pass
# --- Управление профилем: никнейм и кошелек ---

@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "prof_nick")
async def cb_prof_nick(callback: CallbackQuery, state: FSMContext):
    if not await has_club_access(callback.from_user.id):
        await callback.answer("Нет доступа!", show_alert=True)
        return

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Отмена", callback_data="back_to_profile")]
    ])
    await callback.message.edit_text(
        "Введи новый никнейм (без стикеров и до 16 символов):",
        reply_markup=kb
    )
    await state.set_state(BotStates.changing_nickname)
    await callback.answer()


@router.message(F.chat.type == ChatType.PRIVATE, BotStates.changing_nickname)
async def msg_change_nick(message: Message, state: FSMContext):
    if not await has_club_access(message.from_user.id):
        await state.clear()
        return

    cancel_kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Отмена", callback_data="back_to_profile")]
    ])
    if not message.text or len(message.text.strip()) > 16:
        await message.answer(
            "Нужен текст без стикеров и не длиннее 16 символов. Попробуй снова:",
            reply_markup=cancel_kb
        )
        return

    new_nick = message.text.strip()
    await add_or_update_user(message.from_user.id, nickname=new_nick)
    await state.clear()

    back_kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ В профиль", callback_data="back_to_profile")]
    ])
    await message.answer(
        f"Никнейм обновлен на: <b>{new_nick}</b>",
        reply_markup=back_kb
    )

@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "prof_wallet")
async def cb_prof_wallet(callback: CallbackQuery, state: FSMContext):
    if not await has_club_access(callback.from_user.id):
        await callback.answer("Нет доступа!", show_alert=True)
        return

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Отмена", callback_data="back_to_profile")]
    ])
    await callback.message.edit_text(
        "Введи свой адрес криптокошелька (USDT TRC-20):",
        reply_markup=kb
    )
    await state.set_state(BotStates.changing_wallet)
    await callback.answer()


@router.message(F.chat.type == ChatType.PRIVATE, BotStates.changing_wallet)
async def msg_change_wallet(message: Message, state: FSMContext):
    if not await has_club_access(message.from_user.id):
        await state.clear()
        return

    cancel_kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Отмена", callback_data="back_to_profile")]
    ])
    if not message.text:
        await message.answer("Отправь адрес текстом:", reply_markup=cancel_kb)
        return

    wallet = message.text.strip()
    if not (wallet.startswith("T") and len(wallet) == 34):
        await message.answer(
            "Это не похоже на корректный адрес USDT TRC-20 (должен начинаться с 'T' и содержать 34 символа). Попробуй еще раз:",
            reply_markup=cancel_kb
        )
        return

    await add_or_update_user(message.from_user.id, wallet_address=wallet)
    await state.clear()

    back_kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ В профиль", callback_data="back_to_profile")]
    ])
    await message.answer(f"Кошелек сохранен: <code>{wallet}</code>", reply_markup=back_kb)
# --- Вывод доли и реферального баланса ---

@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "prof_share")
async def cb_prof_share(callback: CallbackQuery, bot: Bot):
    if not await has_club_access(callback.from_user.id):
        await callback.answer("Нет доступа!", show_alert=True)
        return

    payout_day = await get_payout_day()
    tz = datetime.timezone(datetime.timedelta(hours=5))
    today_date = datetime.datetime.now(tz).date()

    if today_date.day == payout_day:
        user = await get_user(callback.from_user.id)
        wallet = user["wallet_address"] if user and user["wallet_address"] else None
        nickname = user["nickname"] if user and user["nickname"] else "Без никнейма"
        share_pct = user["share_percent"] if user and user["share_percent"] is not None else 100.0
        last_claim = user["last_payout_claim"] if user else ""
        today_str = today_date.isoformat()

        if not wallet:
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="👛 Привязать кошелек", callback_data="prof_wallet")],
                [InlineKeyboardButton(text="⬅️ В профиль", callback_data="back_to_profile")]
            ])
            await callback.message.edit_text(
                "Сначала привяжи свой кошелек через кнопку «Кошелек»!",
                reply_markup=kb
            )
        elif last_claim == today_str:
            await callback.answer("Ты уже подал заявку на вывод доли в этом месяце!", show_alert=True)
        else:
            await add_or_update_user(callback.from_user.id, last_payout_claim=today_str)
            await log_transaction(callback.from_user.id, "share_claim", 0.0, f"Заявка на долю {share_pct}% ({wallet[:6]}...{wallet[-4:]})")

            back_kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="⬅️ В профиль", callback_data="back_to_profile")]
            ])
            await callback.message.edit_text(
                f"Заявка на вывод доли (<b>{share_pct}%</b>) на кошелек <code>{wallet}</code> принята!",
                reply_markup=back_kb
            )

            username = f"@{callback.from_user.username}" if callback.from_user.username else "нет юзернейма"
            admin_text = (
                f"💸 <b>Новая заявка на вывод доли!</b>\n\n"
                f"Участник: <b>{nickname}</b> ({username})\n"
                f"ID: <code>{callback.from_user.id}</code>\n"
                f"Процент доли: <b>{share_pct}%</b>\n"
                f"Кошелек (USDT TRC-20): <code>{wallet}</code>"
            )
            admin_kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="✅ Выплачено", callback_data=f"paid_share_{callback.from_user.id}")]
            ])
            for adm_id in get_admin_ids():
                try:
                    await bot.send_message(chat_id=adm_id, text=admin_text, reply_markup=admin_kb)
                except Exception:
                    pass
    else:
        await callback.answer(
            f"Бро, еще рано! Забрать долю можно только {payout_day}-го числа каждого месяца.",
            show_alert=True
        )
@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "prof_ref_withdraw")
async def cb_prof_ref_withdraw(callback: CallbackQuery, bot: Bot):
    if not await has_club_access(callback.from_user.id):
        await callback.answer("Нет доступа!", show_alert=True)
        return

    user = await get_user(callback.from_user.id)
    balance = user["ref_balance"] if user and user["ref_balance"] else 0.0
    wallet = user["wallet_address"] if user and user["wallet_address"] else None
    nickname = user["nickname"] if user and user["nickname"] else "Без никнейма"

    if balance <= 0:
        await callback.answer("На реферальном балансе пока 0 USDT.", show_alert=True)
        return

    if not wallet:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="👛 Привязать кошелек", callback_data="prof_wallet")],
            [InlineKeyboardButton(text="⬅️ В профиль", callback_data="back_to_profile")]
        ])
        await callback.message.edit_text(
            "Сначала привяжи свой кошелек через кнопку «Кошелек»!",
            reply_markup=kb
        )
        await callback.answer()
        return

    await add_or_update_user(callback.from_user.id, ref_balance=0.0)
    await log_transaction(callback.from_user.id, "ref_withdraw", balance, f"Вывод реферальных ({wallet[:6]}...{wallet[-4:]})")

    back_kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ В профиль", callback_data="back_to_profile")]
    ])
    await callback.message.edit_text(
        f"✅ Заявка на вывод реферальных <b>{balance} USDT</b> на кошелек <code>{wallet}</code> отправлена!",
        reply_markup=back_kb
    )

    username = f"@{callback.from_user.username}" if callback.from_user.username else "нет юзернейма"
    admin_text = (
        f"🤝 <b>Заявка на вывод реферального баланса!</b>\n\n"
        f"Участник: <b>{nickname}</b> ({username})\n"
        f"ID: <code>{callback.from_user.id}</code>\n"
        f"Сумма: <b>{balance} USDT</b>\n"
        f"Кошелек (USDT TRC-20): <code>{wallet}</code>"
    )
    admin_kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Выплачено", callback_data=f"paid_ref_{callback.from_user.id}_{balance}")]
    ])
    for adm_id in get_admin_ids():
        try:
            await bot.send_message(chat_id=adm_id, text=admin_text, reply_markup=admin_kb)
        except Exception:
            pass
    await callback.answer()
# --- Раздел "Казики" ---

@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "prof_kaziki")
async def cb_prof_kaziki(callback: CallbackQuery):
    if not await has_club_access(callback.from_user.id):
        await callback.answer("Нет доступа!", show_alert=True)
        return

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="Доллары", callback_data="kazik_usd"),
            InlineKeyboardButton(text="Рубли", callback_data="kazik_rub"),
            InlineKeyboardButton(text="Криптовалюта", callback_data="kazik_crypto")
        ],
        [InlineKeyboardButton(text="⬅️ В профиль", callback_data="back_to_profile")]
    ])

    await callback.message.edit_text(
        "Йоу йоу йоу, на что хочешь поиграть ?",
        reply_markup=kb
    )
    await callback.answer()


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "kazik_usd")
async def cb_kazik_usd(callback: CallbackQuery):
    if not await has_club_access(callback.from_user.id):
        await callback.answer("Нет доступа!", show_alert=True)
        return

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Play2x", url="https://p2x.im/nYXQQ")],
        [InlineKeyboardButton(text="Polygon", callback_data="kazik_polygon")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="prof_kaziki")]
    ])
    await callback.message.edit_text("Выбрана игра на <b>Доллары</b>. Выбирай площадку:", reply_markup=kb)
    await callback.answer()


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "kazik_rub")
async def cb_kazik_rub(callback: CallbackQuery):
    if not await has_club_access(callback.from_user.id):
        await callback.answer("Нет доступа!", show_alert=True)
        return

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="MONEY-X", url="https://money-x.direct/r/klebo01xbi")],
        [InlineKeyboardButton(text="Play2x", url="https://p2x.im/nYXQQ")],
        [InlineKeyboardButton(text="Trix", url="https://trixref.live/?ref=b058ba1d800e117c398055a1bb513ad8&referral=public")],
        [InlineKeyboardButton(text="Wilder", url="https://wilder.black/czXAZy")],
        [InlineKeyboardButton(text="Polygon", callback_data="kazik_polygon")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="prof_kaziki")]
    ])
    await callback.message.edit_text("Выбрана игра на <b>Рубли</b>. Выбирай площадку:", reply_markup=kb)
    await callback.answer()


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "kazik_crypto")
async def cb_kazik_crypto(callback: CallbackQuery):
    if not await has_club_access(callback.from_user.id):
        await callback.answer("Нет доступа!", show_alert=True)
        return

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Play2x", url="https://p2x.im")],
        [InlineKeyboardButton(text="Polygon", callback_data="kazik_polygon")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="prof_kaziki")]
    ])
    await callback.message.edit_text("Выбрана игра на <b>Криптовалюту</b>. Выбирай площадку:", reply_markup=kb)
    await callback.answer()


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "kazik_polygon")
async def cb_kazik_polygon(callback: CallbackQuery):
    if not await has_club_access(callback.from_user.id):
        await callback.answer("Нет доступа!", show_alert=True)
        return

    await callback.message.answer(
        "Polygon:\n"
        "https://plgv2.com (Если ввести промокод: <code>CLUBWIN999</code>, можно плучить плюшки)",
        disable_web_page_preview=True
    )
    await callback.answer()
# --- Подтверждение выплат админом ---

@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data.startswith("paid_share_"))
async def cb_admin_paid_share(callback: CallbackQuery, bot: Bot):
    if not is_admin(callback.from_user.id):
        return

    target_user_id = int(callback.data.split("_")[2])
    await callback.message.edit_text(callback.message.text + "\n\n✅ <b>Статус: Выплачено админом</b>")
    try:
        await bot.send_message(
            chat_id=target_user_id,
            text="💸 Братиш, твоя доля отправлена на привязанный криптокошелек! Проверяй баланс."
        )
    except Exception:
        pass
    await callback.answer("Участник уведомлен о выплате!")


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data.startswith("paid_ref_"))
async def cb_admin_paid_ref(callback: CallbackQuery, bot: Bot):
    if not is_admin(callback.from_user.id):
        return

    parts = callback.data.split("_")
    target_user_id = int(parts[2])
    amount = parts[3]

    await callback.message.edit_text(callback.message.text + "\n\n✅ <b>Статус: Выплачено админом</b>")
    try:
        await bot.send_message(
            chat_id=target_user_id,
            text=f"🤝 Братиш, реферальные <b>{amount} USDT</b> отправлены на твой кошелек!"
        )
    except Exception:
        pass
    await callback.answer("Участник уведомлен о выплате!")
# --- Баланс общака, расчет долей и сброс ---

@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "adm_obshak_balance")
async def cb_adm_obshak_balance(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return

    stats = await get_obshak_stats()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🧮 Рассчитать доли", callback_data="adm_calc_shares")],
        [InlineKeyboardButton(text="📈 Внести профит цикла", callback_data="adm_add_profit")]
    ])

    await callback.message.answer(
        f"💰 <b>Баланс общака (текущий расчетный период):</b>\n\n"
        f"🎟 Оплаты входов: <b>{stats['entry_sum']} USDT</b>\n"
        f"💳 Пополнения общака: <b>{stats['obshak_sum']} USDT</b>\n"
        f"📈 Заработанный профит цикла: <b>+{stats['profit_sum']} USDT</b>\n"
        f"────────────────────\n"
        f"📊 Общая сумма банка: <b>{stats['total_gross']} USDT</b>\n"
        f"🤝 Начислено реф. бонусов (12%): <b>-{stats['ref_sum']} USDT</b>\n"
        f"💵 Чистый остаток в общаке: <b>{stats['total_net']} USDT</b>",
        reply_markup=kb
    )
    await callback.answer()


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "adm_add_profit")
async def cb_adm_add_profit(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return

    await state.set_state(BotStates.admin_cycle_profit)
    await callback.message.answer(
        "📈 <b>Фиксация профита цикла</b>\n\n"
        "Введи сумму чистой прибыли в <b>USDT</b>, заработанной сверх взносов участников (например, <code>150</code> или <code>42.5</code>):\n"
        "<i>(Эта сумма прибавится к общему банку при расчёте долей и отобразится у участников в разделе «📊 Общий банк клуба». Для отмены напиши /admin)</i>"
    )
    await callback.answer()


@router.message(F.chat.type == ChatType.PRIVATE, BotStates.admin_cycle_profit)
async def msg_adm_cycle_profit(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return

    if not message.text:
        await message.answer("Введи сумму прибыли числом (например, 150):")
        return

    raw = message.text.strip().replace(",", ".").replace("$", "").strip()
    try:
        profit = round(float(raw), 2)
    except ValueError:
        await message.answer("Не понял сумму. Введи число больше 0 (например, 120.5):")
        return

    if not (0.01 <= profit <= 10_000_000):
        await message.answer("Сумма должна быть от 0.01 до 10 000 000 USDT. Попробуй снова:")
        return

    await log_transaction(message.from_user.id, "cycle_profit", profit, "Профит цикла (добавлено админом)")
    await state.clear()

    stats = await get_obshak_stats()
    await message.answer(
        f"✅ <b>Профит +{profit} USDT добавлен в общий банк цикла!</b>\n"
        f"Всего профита за цикл: <b>+{stats['profit_sum']} USDT</b>\n"
        f"Новый чистый банк общака: <b>{stats['total_net']} USDT</b>."
    )

@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "adm_transfer_fee")
async def cb_adm_transfer_fee(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return

    current_fee = await get_transfer_fee()
    await state.set_state(BotStates.admin_transfer_fee)
    await callback.message.answer(
        f"⛽️ Текущая комиссия за 1 перевод (Trust Wallet TRC-20): <b>{current_fee} USDT</b>\n\n"
        f"Введи новую сумму комиссии в <b>USDT</b> за один перевод (например, <code>3.5</code> если у всех есть USDT на балансе, "
        f"или <code>7</code> если кошельки пустые; <code>0</code> — без вычета комиссии):"
    )
    await callback.answer()


@router.message(F.chat.type == ChatType.PRIVATE, BotStates.admin_transfer_fee)
async def msg_adm_transfer_fee(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return

    if not message.text:
        await message.answer("Введи сумму числом (например, 3.5):")
        return

    raw = message.text.strip().replace(",", ".").replace("$", "").strip()
    try:
        fee = round(float(raw), 2)
    except ValueError:
        await message.answer("Не понял сумму. Введи число (например, 0, 1.5 или 3.5):")
        return

    if not (0 <= fee <= 100):
        await message.answer("Комиссия должна быть от 0 до 100 USDT. Попробуй снова:")
        return

    await set_transfer_fee(fee)
    await state.clear()
    await message.answer(f"✅ Комиссия Trust Wallet за 1 перевод установлена: <b>{fee} USDT</b>.")


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "adm_calc_shares")
async def cb_adm_calc_shares(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return

    stats = await get_obshak_stats()
    members = await get_all_members()
    members_count = len(members)

    if members_count == 0:
        await callback.message.answer("❌ В клубе пока 0 активных участников.")
        await callback.answer()
        return

    total_weight = 0.0
    for m in members:
        pct = m["share_percent"] if m["share_percent"] is not None else 100.0
        total_weight += (pct / 100.0)

    if total_weight <= 0:
        await callback.message.answer("❌ Сумма долей участников равна 0% — делить не на кого.")
        await callback.answer()
        return

    fee_per_tx = await get_transfer_fee()
    net_bank = stats["total_net"]
    total_transfer_fees = round(members_count * fee_per_tx, 2)
    distributable_bank = round(net_bank - total_transfer_fees, 2)

    if distributable_bank <= 0:
        await callback.message.answer(
            f"❌ Банка (<b>{net_bank} USDT</b>) не хватает на покрытие комиссии Trust Wallet за {members_count} переводов (<b>{total_transfer_fees} USDT</b>)."
        )
        await callback.answer()
        return

    full_share_value = round(distributable_bank / total_weight, 2)

    lines = [
        f"🧮 <b>Расчет долей (учет комиссии Trust Wallet):</b>\n",
        f"👥 Участников в клубе: <b>{members_count} чел.</b> (сумма весов: <b>{round(total_weight, 2)}</b>)",
        f"💵 Чистый банк общака: <b>{net_bank} USDT</b>",
        f"⛽️ Комиссия Trust Wallet ({members_count} × {fee_per_tx}$): <b>-{total_transfer_fees} USDT</b>",
        f"💰 Банк к распределению: <b>{distributable_bank} USDT</b>",
        f"🔹 Полная доля (100%): <b>{full_share_value} USDT</b>\n",
        f"<b>К выплате по участникам:</b>"
    ]

    total_to_pay = 0.0
    for i, m in enumerate(members, 1):
        nick = m["nickname"] or "Без никнейма"
        pct = m["share_percent"] if m["share_percent"] is not None else 100.0
        payout = round(distributable_bank * ((pct / 100.0) / total_weight), 2)
        total_to_pay = round(total_to_pay + payout, 2)
        lines.append(f"{i}. <b>{nick}</b> ({pct}%) — <b>{payout} USDT</b>")

    lines.append(f"\n📤 Итого к отправке участникам: <b>{total_to_pay} USDT</b>")
    lines.append(f"⛽️ Остается на покупку TRX (комиссия): <b>{total_transfer_fees} USDT</b>")

    await callback.message.answer("\n".join(lines))
    await callback.answer()

@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "adm_reset_obshak")
async def cb_adm_reset_obshak(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return

    stats = await get_obshak_stats()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Да, обнулить баланс", callback_data="adm_reset_obshak_confirm"),
            InlineKeyboardButton(text="❌ Отмена", callback_data="adm_reset_obshak_cancel")
        ]
    ])

    await callback.message.answer(
        f"⚠️ <b>Подтверждение сброса баланса общака</b>\n\n"
        f"Текущий чистый остаток: <b>{stats['total_net']} USDT</b> (всего пополнено: <b>{stats['total_gross']} USDT</b>).\n"
        f"После нажатия «Да» счетчик общака обнулится для нового месяца (личная история операций у участников сохранится).\n\n"
        f"Точно обнулить баланс?",
        reply_markup=kb
    )
    await callback.answer()


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "adm_reset_obshak_confirm")
async def cb_adm_reset_obshak_confirm(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return

    await reset_obshak_balance()
    tz = datetime.timezone(datetime.timedelta(hours=5))
    now_str = datetime.datetime.now(tz).strftime("%d.%m.%Y %H:%M")

    await callback.message.edit_text(
        f"✅ <b>Баланс общака успешно обнулен!</b>\n"
        f"Новый расчетный период начат с <code>{now_str}</code>. Текущий баланс: <b>0.0 USDT</b>."
    )
    await callback.answer("Баланс обнулен")


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "adm_reset_obshak_cancel")
async def cb_adm_reset_obshak_cancel(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return

    await callback.message.edit_text("❌ Сброс баланса общака отменён.")
    await callback.answer()
# --- Поиск заявки по ID и быстрое подтверждение из диалогов ---

@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "adm_find_req")
async def cb_adm_find_req(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return

    await state.set_state(BotStates.admin_search_request)
    await callback.message.answer(
        "Введи <b>ID заявки</b> (например, <code>REQ-8A4F12</code> или <code>8A4F12</code>):\n"
        "<i>(Для отмены напиши /admin)</i>"
    )
    await callback.answer()


@router.message(F.chat.type == ChatType.PRIVATE, BotStates.admin_search_request)
async def msg_adm_find_req(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return

    if not message.text:
        await message.answer("Отправь номер заявки текстом:")
        return

    req = await get_payment_request(message.text)
    await state.clear()

    if not req:
        await message.answer("❌ Заявка с таким номером не найдена.")
        return

    user = await get_user(req["user_id"])
    nick = user["nickname"] if user and user["nickname"] else "Без никнейма"
    dt = datetime.datetime.fromtimestamp(req["created_at"]).strftime("%d.%m.%Y %H:%M")
    type_name = "Вход в клуб" if req["req_type"] == "entry" else "Пополнение общака"
    amount_str = f"{req['expected_amount']} USDT" if req["expected_amount"] else "любая (со своего кошелька)"
    status_map = {"pending": "⏳ Ожидает оплаты", "paid": "✅ Оплачена", "cancelled": "❌ Отменена"}
    status_str = status_map.get(req["status"], req["status"])

    text = (
        f"🧾 <b>Карточка заявки #{req['request_id']}</b>\n\n"
        f"Тип: <b>{type_name}</b>\n"
        f"Пользователь: <b>{nick}</b> (ID: <code>{req['user_id']}</code>)\n"
        f"Сумма по заявке: <b>{amount_str}</b>\n"
        f"Создана: <code>{dt}</code>\n"
        f"Статус: <b>{status_str}</b>"
    )

    kb = None
    if req["status"] == "pending":
        if req["req_type"] == "entry":
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="✅ Подтвердить вход по заявке", callback_data=f"quick_entry_{req['user_id']}")]
            ])
        else:
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="➕ Зачислить в общак", callback_data=f"quick_obshak_{req['user_id']}")]
            ])

    await message.answer(text, reply_markup=kb)
async def execute_manual_entry(bot: Bot, storage: BaseStorage, target_id: int) -> tuple[bool, str]:
    user = await get_user(target_id)
    if not user:
        return False, f"Пользователь с ID <code>{target_id}</code> не найден в базе (он еще не нажимал /start)."

    if user["is_member"] == 1 and user["payment_status"] == "paid":
        return False, f"Пользователь <code>{target_id}</code> уже состоит в клубе."

    amount = user["custom_price"] if user["custom_price"] else FULL_OBSHAK_PRICE
    share_pct = min(100.0, round((amount / FULL_OBSHAK_PRICE) * 100, 2))

    await add_or_update_user(target_id, payment_status="paid", share_percent=share_pct)
    await add_obshak_contribution(target_id, amount)

    req_id = await complete_latest_request(target_id, "entry")
    req_tag = f" (#{req_id})" if req_id else ""
    await log_transaction(target_id, "entry", amount, f"Оплата входа админом (доля {share_pct}%){req_tag}")

    referrer_id = user["referrer_id"]
    if referrer_id and referrer_id != target_id:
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

    state_key = StorageKey(bot_id=bot.id, chat_id=target_id, user_id=target_id)
    fsm_context = FSMContext(storage=storage, key=state_key)
    await fsm_context.set_state(BotStates.waiting_nickname)

    try:
        await bot.send_message(
            chat_id=target_id,
            text=(
                f"✅ Оплата входа (<b>{amount} USDT</b>) подтверждена администратором и засчитана в общак этого месяца!\n"
                f"📊 Твоя доля в клубе: <b>{share_pct}%</b>.\n\n"
                "Как тебя представить ?\n"
                "(Введи никнейм, по которому будут к тебе обращаться.\n"
                "Без стикеров и до 16 символов)"
            )
        )
    except Exception as e:
        return True, f"Вход подтвержден в БД (доля {share_pct}%), но не удалось отправить сообщение пользователю ({e})."

    return True, (
        f"✅ Вход для пользователя <code>{target_id}</code> подтвержден!\n"
        f"Засчитано в общак: <b>{amount} USDT</b> | Доля участника: <b>{share_pct}%</b>."
    )


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data.startswith("quick_entry_"))
async def cb_quick_entry(callback: CallbackQuery, state: FSMContext, bot: Bot):
    if not is_admin(callback.from_user.id):
        return

    target_id = int(callback.data.split("_")[2])
    ok, status_text = await execute_manual_entry(bot, state.storage, target_id)
    await callback.message.answer(status_text)
    await callback.answer("Выполнено" if ok else "Ошибка", show_alert=not ok)


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data.startswith("quick_obshak_"))
async def cb_quick_obshak(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return

    target_id = int(callback.data.split("_")[2])
    user = await get_user(target_id)
    if not user or user["is_member"] != 1:
        await callback.answer("Этот пользователь еще не является участником клуба!", show_alert=True)
        return

    await state.update_data(manual_obshak_target_id=target_id)
    await state.set_state(BotStates.admin_manual_obshak_amount)
    nick = user["nickname"] or "Без никнейма"
    await callback.message.answer(
        f"Участник: <b>{nick}</b> (ID: <code>{target_id}</code>)\n"
        f"Введи фактическую сумму в <b>USDT</b> для зачисления в общак (от 1 до 1 000 000):"
    )
    await callback.answer()


@router.message(F.chat.type == ChatType.PRIVATE, BotStates.admin_manual_obshak_amount)
async def msg_adm_manual_obshak_amount(message: Message, state: FSMContext, bot: Bot):
    if not is_admin(message.from_user.id):
        return

    if not message.text:
        await message.answer("Введи сумму числом:")
        return

    raw = message.text.strip().replace(",", ".").replace("$", "").strip()
    try:
        amount = round(float(raw), 2)
    except ValueError:
        await message.answer("Не понял сумму. Введи число от 1 до 1000000:")
        return

    if not (MIN_OBSHAK_DEPOSIT <= amount <= MAX_OBSHAK_DEPOSIT):
        await message.answer("Сумма должна быть от 1 до 1 000 000 USDT. Попробуй снова:")
        return

    data = await state.get_data()
    target_id = data.get("manual_obshak_target_id")
    await state.clear()

    if not target_id:
        await message.answer("Ошибка: потерян ID участника. Начни заново.")
        return

    await add_obshak_contribution(target_id, amount)

    updated = await get_user(target_id)
    total_paid = updated["monthly_obshak_paid"] or 0.0
    new_pct = min(100.0, round((total_paid / FULL_OBSHAK_PRICE) * 100, 2))

    await add_or_update_user(
        target_id,
        obshak_unique_price=None,
        obshak_price_created_at=0,
        share_percent=new_pct
    )

    req_id = await complete_latest_request(target_id, "obshak")
    req_tag = f" (#{req_id})" if req_id else ""
    await log_transaction(target_id, "obshak", amount, f"Пополнение общака (админом){req_tag}")

    try:
        await bot.send_message(
            chat_id=target_id,
            text=(
                f"✅ Администратор вручную зачислил пополнение общака на <b>{amount} USDT</b>!\n"
                f"Всего внесено в этом месяце: <b>{total_paid} / 20.0 USDT</b> (твоя доля: <b>{new_pct}%</b>)."
            )
        )
    except Exception:
        pass

    await message.answer(
        f"✅ Участнику <code>{target_id}</code> зачислено <b>{amount} USDT</b> в общак.\n"
        f"Итого за месяц: <b>{total_paid} / 20.0 USDT</b> | Актуальная доля: <b>{new_pct}%</b>."
    )
# --- Список участников, кошельков и взносов ---

@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "adm_wallets_list")
async def cb_adm_wallets_list(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return

    members = await get_all_members()
    if not members:
        await callback.message.answer("В клубе пока нет участников.")
        await callback.answer()
        return

    blocks = ["<b>📋 Участники, кошельки и взносы:</b>"]
    for i, m in enumerate(members, 1):
        nick = m["nickname"] or "Без никнейма"
        uid = m["user_id"]
        obshak_paid = round(m["monthly_obshak_paid"] or 0.0, 2)
        ref_earned = round(m["total_ref_earned"] or 0.0, 2)
        wallet = f"<code>{m['wallet_address']}</code>" if m["wallet_address"] else "<i>не привязан</i>"
        share_pct = round(m["share_percent"], 2) if m["share_percent"] is not None else 100.0

        blocks.append(
            f"<b>{i}.</b>\n"
            f"1) Никнейм: <b>{nick}</b>\n"
            f"2) ID: <code>{uid}</code>\n"
            f"3) Внесено в этом месяце: <b>{obshak_paid} / 20.0 USDT</b>\n"
            f"4) Заработано на реф. коде: <b>{ref_earned} USDT</b>\n"
            f"5) Криптокошелек: {wallet}\n"
            f"6) Процент доли: <b>{share_pct}%</b>"
        )

    current_msg = ""
    for block in blocks:
        if len(current_msg) + len(block) + 2 > 4000:
            await callback.message.answer(current_msg)
            current_msg = block
        else:
            current_msg = f"{current_msg}\n\n{block}" if current_msg else block

    if current_msg:
        await callback.message.answer(current_msg)

    await callback.answer()


# --- Рассылка ---

@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "adm_broadcast")
async def cb_adm_broadcast(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return

    await callback.message.answer(
        "Отправь сообщение для рассылки всем пользователям (поддерживается текст, фото, видео, кружки).\n"
        "Для отмены напиши /admin"
    )
    await state.set_state(BotStates.admin_broadcast)
    await callback.answer()


@router.message(F.chat.type == ChatType.PRIVATE, BotStates.admin_broadcast)
async def msg_adm_broadcast(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return

    user_ids = await get_all_user_ids()
    await state.clear()
    status_msg = await message.answer(f"Начинаю рассылку на {len(user_ids)} пользователей...")

    sent, failed = 0, 0
    for uid in user_ids:
        try:
            await message.copy_to(chat_id=uid)
            sent += 1
            await asyncio.sleep(0.05)
        except Exception:
            failed += 1

    await status_msg.edit_text(
        f"✅ Рассылка завершена!\n"
        f"Доставлено: <b>{sent}</b>\n"
        f"Не доставлено (заблокировали бота): <b>{failed}</b>"
    )
# --- Настройки дат выплат и дедлайна ---

@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "adm_payout_day")
async def cb_adm_payout_day(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return

    await callback.message.answer("Введи новое число месяца для выплаты доли (от 1 до 31):")
    await state.set_state(BotStates.admin_payout_day)
    await callback.answer()


@router.message(F.chat.type == ChatType.PRIVATE, BotStates.admin_payout_day)
async def msg_adm_payout_day(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return

    if not message.text or not message.text.strip().isdigit():
        await message.answer("Введи число от 1 до 31:")
        return

    day = int(message.text.strip())
    if not (1 <= day <= 31):
        await message.answer("Число должно быть от 1 до 31. Попробуй снова:")
        return

    await set_payout_day(day)
    await state.clear()
    await message.answer(f"✅ День выплаты доли изменен на <b>{day}-е число</b> каждого месяца.")


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "adm_obshak_deadline")
async def cb_adm_obshak_deadline(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return

    await callback.message.answer(
        "Введи число месяца (от 1 до 28), до которого участники обязаны пополнить общак (полная доля 20$):\n"
        "<i>(На следующий день после этого числа бот обнулит счетчики и спросит у тех, кто внес меньше 20$, остаются ли они в клубе)</i>"
    )
    await state.set_state(BotStates.admin_obshak_deadline)
    await callback.answer()


@router.message(F.chat.type == ChatType.PRIVATE, BotStates.admin_obshak_deadline)
async def msg_adm_obshak_deadline(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return

    if not message.text or not message.text.strip().isdigit():
        await message.answer("Введи число от 1 до 28:")
        return

    day = int(message.text.strip())
    if not (1 <= day <= 28):
        await message.answer("Число должно быть от 1 до 28 (чтобы срабатывало в любом месяце, включая февраль). Попробуй снова:")
        return

    await set_obshak_deadline_day(day)
    await state.clear()
    await message.answer(f"✅ Дедлайн пополнения общака (полная доля 20$) установлен: <b>до {day}-го числа</b> каждого месяца.")


# --- Обработка любых других сообщений ---

@router.message(F.chat.type == ChatType.PRIVATE)
async def fallback_message(message: Message):
    await message.answer("Бро, напиши /start для начала)")
