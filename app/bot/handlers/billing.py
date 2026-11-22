from __future__ import annotations

from decimal import Decimal

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, LabeledPrice, Message, PreCheckoutQuery
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.handlers.profile import format_subscription_card
from app.bot.keyboards.user import (
    back_to_menu_kb,
    email_prompt_kb,
    extra_device_buy_kb,
    gift_created_kb,
    invoice_check_kb,
    payment_methods_kb,
    plans_list_kb,
    subscription_card_kb,
    trial_payment_kb,
)
from app.bot.states import UserPaymentEmailState
from app.bot.utils import send_or_edit_banner
from app.core.config import settings
from app.core.security import is_valid_email, normalize_email
from app.db.models import (
    GiftVoucher,
    GiftVoucherStatus,
    PaymentProviderType,
    Plan,
    Subscription,
    Transaction,
    TransactionStatus,
    TransactionType,
    User,
)
from app.db.repositories import Repository
from app.services.payments.cryptobot import CryptoBotError, CryptoBotProvider
from app.services.payments.platega import PlategaError
from app.services.payments.rub_gateway import get_rub_payment_provider
from app.services.payments.stars import TelegramStarsProvider
from app.services.vpn import (
    VPNService,
    calculate_extra_device_price,
    calculate_plan_renewal_price_with_slots,
)

router = Router(name="billing")


def calculate_checkout_amounts(
    plan_price_rub: Decimal,
    discount_percent: int,
    user_balance_rub: Decimal,
    use_balance: bool,
) -> tuple[Decimal, Decimal]:
    """
    Возвращает кортеж (to_pay_rub, balance_used_rub).
    1) Применяется процентная скидка по промокоду (если есть).
    2) Если use_balance=True, списывается доступный баланс (вплоть до полной стоимости).
    """
    price_after_discount = plan_price_rub
    if discount_percent > 0:
        price_after_discount = (
            plan_price_rub * Decimal(100 - discount_percent) / Decimal(100)
        ).quantize(Decimal("0.01"))

    price_after_discount = max(Decimal("1.00"), price_after_discount)

    if not use_balance or user_balance_rub <= Decimal("0.00"):
        return price_after_discount, Decimal("0.00")

    balance_used = min(user_balance_rub, price_after_discount)
    to_pay = (price_after_discount - balance_used).quantize(Decimal("0.01"))
    return to_pay, balance_used


def format_gift_created_message(voucher: GiftVoucher) -> str:
    return (
        f"🎁 <b>Подарочная подписка на {voucher.days_label} готова!</b>\n\n"
        f"• Срок: <b>{voucher.days_label}</b>\n"
        f"• Устройств: <b>{voucher.limit_ip_label}</b>\n"
        f"• Код подарка: <code>{voucher.code}</code>\n\n"
        f"🔗 <b>Персональная подарочная ссылка (нажми для копирования):</b>\n"
        f"<code>{voucher.deep_link}</code>\n\n"
        f"<i>💡 Нажми кнопку «📨 Отправить подарок другу» ниже, чтобы переслать готовое приглашение в 1 клик!</i>"
    )



async def _clear_email_wait_state(state: FSMContext | None) -> None:
    if state is not None and await state.get_state() == UserPaymentEmailState.waiting_for_email.state:
        await state.clear()


def _build_plan_checkout_view(
    plan: Plan,
    db_user: User,
    use_balance: bool,
    extra_devs: int,
):
    full_plan_price = calculate_plan_renewal_price_with_slots(plan, extra_devices=extra_devs)
    to_pay_rub, balance_used_rub = calculate_checkout_amounts(
        plan_price_rub=full_plan_price,
        discount_percent=db_user.pending_discount_percent,
        user_balance_rub=db_user.balance_rub,
        use_balance=use_balance,
    )
    price_after_promo, _ = calculate_checkout_amounts(
        plan_price_rub=full_plan_price,
        discount_percent=db_user.pending_discount_percent,
        user_balance_rub=db_user.balance_rub,
        use_balance=False,
    )
    text = (
        f"📦 <b>Оформление подписки: {plan.name} ({plan.days} дн.)</b>\n\n"
        f"• Тариф ({settings.DEFAULT_LIMIT_IP} устр.): <b>{plan.price_rub} ₽</b>\n"
    )
    if extra_devs > 0:
        extra_diff = full_plan_price - plan.price_rub
        text += f"• Доп. слоты (+{extra_devs} устр.): <b>+{extra_diff} ₽</b>\n"
    if db_user.pending_discount_percent > 0:
        text += f"• Скидка по промокоду: <b>-{db_user.pending_discount_percent}%</b>\n"
    if use_balance and balance_used_rub > Decimal("0.00"):
        text += f"• Списание с бонусного баланса: <b>-{balance_used_rub} ₽</b>\n"

    text += f"\n💵 <b>Итого к оплате: {to_pay_rub} ₽</b>\n"
    if db_user.email:
        text += f"📧 E-mail для чека: <code>{db_user.email}</code>\n"
    text += "Выбери удобный способ оплаты:"
    markup = payment_methods_kb(
        plan_id=plan.id,
        final_price_rub=price_after_promo,
        user_balance_rub=db_user.balance_rub,
        use_balance=use_balance,
        user_email=db_user.email,
    )
    return text, markup


async def _reply_payment_error(
    target: CallbackQuery | Message,
    text: str,
    back_callback: str,
) -> None:
    if isinstance(target, CallbackQuery):
        await target.answer(text, show_alert=True)
        return
    await target.answer(
        f"⚠️ {text}",
        reply_markup=email_prompt_kb(back_callback=back_callback),
        parse_mode="HTML",
    )


async def _prompt_for_payment_email(
    callback: CallbackQuery,
    state: FSMContext,
    repo: Repository,
    db_user: User,
    pending_payment: dict[str, object],
    back_callback: str,
) -> None:
    await state.update_data(pending_payment=pending_payment)
    await state.set_state(UserPaymentEmailState.waiting_for_email)
    current_line = (
        f"\nТекущий e-mail: <code>{db_user.email}</code>\n"
        if db_user.email
        else ""
    )
    await send_or_edit_banner(
        callback,
        banner_key="tariffs",
        caption=(
            "📧 <b>Укажи e-mail для получения чека и оплаты через Platega</b>\n"
            f"{current_line}\n"
            "Отправь адрес электронной почты одним сообщением в чат (например, <code>name@example.com</code>).\n"
            "<i>Мы сохраним его в профиле — при следующих покупках вводить заново не придётся.</i>"
        ),
        reply_markup=email_prompt_kb(back_callback=back_callback),
        lang=db_user.language,
        repo=repo,
    )
    await callback.answer()


async def _issue_extra_device_rub_invoice(
    target: CallbackQuery | Message,
    session: AsyncSession,
    repo: Repository,
    db_user: User,
    sub: Subscription | None = None,
    price_rub: Decimal | None = None,
) -> bool:
    if sub is None:
        sub_res = await session.execute(select(Subscription).where(Subscription.user_id == db_user.id))
        sub = sub_res.scalar_one_or_none()
    if sub is None or not sub.is_currently_valid:
        await _reply_payment_error(target, "Сначала активируй подписку.", "devices:menu")
        return False
    if sub.limit_ip >= settings.MAX_LIMIT_IP:
        await _reply_payment_error(target, "Достигнут максимум слотов.", "devices:menu")
        return False

    if price_rub is None:
        price_rub = calculate_extra_device_price(sub)
    description = f"GhostVPN: +1 устройство (до {sub.limit_ip + 1} устр.)"

    tx = Transaction(
        user_id=db_user.id,
        plan_id=sub.current_plan_id,
        tx_type=TransactionType.EXTRA_DEVICE,
        provider=PaymentProviderType.RUB_GATEWAY,
        currency="RUB",
        amount_currency=price_rub,
        amount_rub=price_rub,
        balance_used_rub=Decimal("0.00"),
        extra_devices_qty=1,
        status=TransactionStatus.PENDING,
    )
    session.add(tx)
    await session.commit()
    await session.refresh(tx)

    try:
        inv = await get_rub_payment_provider().create_invoice(
            transaction_id=tx.id,
            amount_rub=price_rub,
            description=description,
            user_telegram_id=db_user.telegram_id,
            email=db_user.email,
        )
    except PlategaError as exc:
        tx.status = TransactionStatus.CANCELED
        await session.commit()
        await _reply_payment_error(target, f"Ошибка Platega: {exc}", "devices:menu")
        return False

    tx.external_id = inv.external_id
    tx.payment_url = inv.payment_url
    await session.commit()
    if inv.payment_url:
        email_line = f"\n• E-mail для чека: <code>{db_user.email}</code>" if db_user.email else ""
        await send_or_edit_banner(
            target,
            banner_key="devices",
            caption=(
                f"💳 <b>Добавление +1 устройства ({price_rub} ₽)</b>{email_line}\n"
                f"Перейди по ссылке для оплаты через Platega (СБП / карта РФ):"
            ),
            reply_markup=invoice_check_kb(tx.id, inv.payment_url),
            lang=db_user.language,
            repo=repo,
        )
    if isinstance(target, CallbackQuery):
        await target.answer()
    return True


async def _issue_plan_rub_invoice(
    target: CallbackQuery | Message,
    session: AsyncSession,
    repo: Repository,
    db_user: User,
    plan_id: int,
    use_balance: bool,
) -> bool:
    flag = "1" if use_balance else "0"
    back_cb = f"plan:select:{plan_id}:{flag}"
    plan = await repo.get_plan_by_id(plan_id)
    if plan is None or not plan.is_active:
        await _reply_payment_error(target, "Тариф не найден.", "plans:list")
        return False

    sub_res = await session.execute(select(Subscription).where(Subscription.user_id == db_user.id))
    sub = sub_res.scalar_one_or_none()
    extra_devs = sub.extra_devices if sub else 0
    full_plan_price = calculate_plan_renewal_price_with_slots(plan, extra_devices=extra_devs)
    to_pay_rub, balance_used_rub = calculate_checkout_amounts(
        plan_price_rub=full_plan_price,
        discount_percent=db_user.pending_discount_percent,
        user_balance_rub=db_user.balance_rub,
        use_balance=use_balance,
    )
    if to_pay_rub <= Decimal("0.00"):
        await _reply_payment_error(target, "Используй кнопку полной оплаты с баланса.", back_cb)
        return False

    tx = Transaction(
        user_id=db_user.id,
        plan_id=plan.id,
        tx_type=TransactionType.SUBSCRIPTION,
        provider=PaymentProviderType.RUB_GATEWAY,
        currency="RUB",
        amount_currency=to_pay_rub,
        amount_rub=to_pay_rub,
        balance_used_rub=balance_used_rub,
        discount_percent=db_user.pending_discount_percent,
        status=TransactionStatus.PENDING,
    )
    session.add(tx)
    await session.commit()
    await session.refresh(tx)

    description = f"GhostVPN: подписка {plan.name} ({plan.days} дн.)"
    try:
        inv = await get_rub_payment_provider().create_invoice(
            transaction_id=tx.id,
            amount_rub=to_pay_rub,
            description=description,
            user_telegram_id=db_user.telegram_id,
            email=db_user.email,
        )
    except PlategaError as exc:
        tx.status = TransactionStatus.CANCELED
        await session.commit()
        await _reply_payment_error(target, f"Ошибка Platega: {exc}", back_cb)
        return False

    tx.external_id = inv.external_id
    tx.payment_url = inv.payment_url
    await session.commit()

    if inv.payment_url:
        email_line = f"• E-mail для чека: <code>{db_user.email}</code>\n" if db_user.email else ""
        await send_or_edit_banner(
            target,
            banner_key="tariffs",
            caption=(
                f"💳 <b>Оплата через Platega — СБП / Карта РФ (Заказ #{tx.id})</b>\n\n"
                f"• Тариф: <b>{plan.name} ({plan.days} дн.)</b>\n"
                f"• Сумма к оплате: <b>{to_pay_rub} ₽</b>\n"
                f"{email_line}\n"
                f"Нажми «🔗 Перейти к оплате». Сразу после подтверждения твой ключ активируется автоматически!"
            ),
            reply_markup=invoice_check_kb(tx.id, inv.payment_url),
            lang=db_user.language,
            repo=repo,
        )
    if isinstance(target, CallbackQuery):
        await target.answer()
    return True


async def _issue_trial_rub_invoice(
    target: CallbackQuery | Message,
    session: AsyncSession,
    repo: Repository,
    db_user: User,
) -> bool:
    trial_rub = Decimal(str(settings.TRIAL_PRICE_RUB)).quantize(Decimal("0.01"))
    tx = Transaction(
        user_id=db_user.id,
        plan_id=None,
        tx_type=TransactionType.TRIAL,
        provider=PaymentProviderType.RUB_GATEWAY,
        currency="RUB",
        amount_currency=trial_rub,
        amount_rub=trial_rub,
        balance_used_rub=Decimal("0.00"),
        status=TransactionStatus.PENDING,
    )
    session.add(tx)
    await session.commit()
    await session.refresh(tx)

    try:
        inv = await get_rub_payment_provider().create_invoice(
            transaction_id=tx.id,
            amount_rub=trial_rub,
            description=f"GhostVPN: Пробный доступ на {settings.TRIAL_DAYS} дня",
            user_telegram_id=db_user.telegram_id,
            email=db_user.email,
        )
    except PlategaError as exc:
        tx.status = TransactionStatus.CANCELED
        await session.commit()
        await _reply_payment_error(target, f"Ошибка Platega: {exc}", "trial:start")
        return False

    tx.external_id = inv.external_id
    tx.payment_url = inv.payment_url
    await session.commit()

    if inv.payment_url:
        email_line = f"• E-mail для чека: <code>{db_user.email}</code>\n\n" if db_user.email else "\n"
        await send_or_edit_banner(
            target,
            banner_key="trial",
            caption=(
                f"💳 <b>Активация триала за {trial_rub} ₽ (Заказ #{tx.id})</b>\n"
                f"{email_line}"
                f"Нажми кнопку <b>«🔗 Перейти к оплате»</b> (Platega — СБП или карта РФ).\n"
                f"Сразу после оплаты бот мгновенно выдаст твой ключ доступа!"
            ),
            reply_markup=invoice_check_kb(tx.id, inv.payment_url),
            lang=db_user.language,
            repo=repo,
        )
    if isinstance(target, CallbackQuery):
        await target.answer()
    return True


@router.callback_query(F.data == "plans:list")
async def cb_plans_list(
    callback: CallbackQuery,
    repo: Repository,
    db_user: User,
    state: FSMContext | None = None,
) -> None:
    await _clear_email_wait_state(state)
    plans = await repo.get_active_plans()
    discount = db_user.pending_discount_percent
    extra_devs = db_user.subscription.extra_devices if db_user.subscription else 0

    discount_line = (
        f"\n🎟 <b>Активна персональная скидка -{discount}% на покупку!</b>\n"
        if discount > 0
        else ""
    )
    slots_line = (
        f"\n📱 <i>У тебя подключено +{extra_devs} доп. слотов (итого {settings.DEFAULT_LIMIT_IP + extra_devs} устр.) — "
        f"они уже учтены в цене продления. Изменить можно по кнопке «🎛 Управлять слотами».</i>\n"
        if extra_devs > 0
        else ""
    )
    text = (
        f"💳 <b>Выбери свой тариф GhostVPN</b>\n"
        f"{discount_line}{slots_line}\n"
        f"✨ <b>В каждый тариф включено:</b>\n"
        f"• 🌍 Доступно из любой точки мира (до 500 Мбит/с)\n"
        f"• 🏦 Российские банки и Госуслуги работают без отключения\n"
        f"• 🚫 Встроенная блокировка рекламы\n"
        f"• 🛡 Высокоскоростное защищённое соединение для комфортной работы и стриминга\n"
        f"• ⚡️ Стабильный интернет без ограничений по скорости\n"
        f"• 🔄 Продление без смены ссылки и настроек в приложении"
    )
    await send_or_edit_banner(
        callback,
        banner_key="tariffs",
        caption=text,
        reply_markup=plans_list_kb(
            plans,
            discount_percent=discount,
            extra_devices=extra_devs,
            lang=db_user.language,
        ),
        lang=db_user.language,
        repo=repo,
    )
    await callback.answer()


@router.callback_query(F.data.startswith("plan:select:"))
async def cb_plan_select(
    callback: CallbackQuery,
    repo: Repository,
    db_user: User,
    state: FSMContext | None = None,
) -> None:
    await _clear_email_wait_state(state)
    parts = (callback.data or "").split(":")
    plan_id = int(parts[2])
    use_balance = len(parts) > 3 and parts[3] == "1"

    plan = await repo.get_plan_by_id(plan_id)
    if plan is None or not plan.is_active:
        await callback.answer("Тариф не найден.", show_alert=True)
        return

    extra_devs = db_user.subscription.extra_devices if db_user.subscription else 0
    text, markup = _build_plan_checkout_view(
        plan=plan,
        db_user=db_user,
        use_balance=use_balance,
        extra_devs=extra_devs,
    )
    await send_or_edit_banner(
        callback,
        banner_key="tariffs",
        caption=text,
        reply_markup=markup,
        lang=db_user.language,
        repo=repo,
    )
    await callback.answer()


@router.callback_query(F.data.startswith("pay:balance_full:"))
async def cb_pay_balance_full(
    callback: CallbackQuery,
    bot: Bot,
    session: AsyncSession,
    repo: Repository,
    db_user: User,
) -> None:
    plan_id = int((callback.data or "").split(":")[2])
    plan = await repo.get_plan_by_id(plan_id)
    if plan is None or not plan.is_active:
        await callback.answer("Тариф не найден.", show_alert=True)
        return

    extra_devs = db_user.subscription.extra_devices if db_user.subscription else 0
    full_plan_price = calculate_plan_renewal_price_with_slots(plan, extra_devices=extra_devs)

    _, balance_needed = calculate_checkout_amounts(
        plan_price_rub=full_plan_price,
        discount_percent=db_user.pending_discount_percent,
        user_balance_rub=db_user.balance_rub,
        use_balance=True,
    )
    price_after_promo, _ = calculate_checkout_amounts(
        plan_price_rub=full_plan_price,
        discount_percent=db_user.pending_discount_percent,
        user_balance_rub=db_user.balance_rub,
        use_balance=False,
    )
    if db_user.balance_rub < price_after_promo:
        await callback.answer("Недостаточно средств на балансе.", show_alert=True)
        return

    tx = Transaction(
        user_id=db_user.id,
        plan_id=plan.id,
        tx_type=TransactionType.SUBSCRIPTION,
        provider=PaymentProviderType.BALANCE,
        currency="RUB",
        amount_currency=balance_needed,
        amount_rub=Decimal("0.00"),
        balance_used_rub=balance_needed,
        discount_percent=db_user.pending_discount_percent,
        status=TransactionStatus.PENDING,
    )
    session.add(tx)
    await session.commit()
    await session.refresh(tx)

    vpn_service = VPNService(session)
    ok, sub = await vpn_service.process_successful_payment(tx, bot=bot)
    if ok and sub:
        card = await format_subscription_card(sub, user=db_user)
        await send_or_edit_banner(
            callback,
            banner_key="profile",
            caption=f"✅ <b>Тариф «{plan.name}» успешно оплачен с баланса!</b>\n\n{card}",
            reply_markup=subscription_card_kb(db_user, sub),
            lang=db_user.language,
            repo=repo,
        )
    else:
        await send_or_edit_banner(
            callback,
            banner_key="profile",
            caption=(
                "✅ <b>Оплата с баланса зафиксирована!</b>\n"
                "Сервер синхронизирует твой ключ, доступ активируется автоматически в течение пары минут."
            ),
            reply_markup=back_to_menu_kb(db_user.language),
            lang=db_user.language,
            repo=repo,
        )
    await callback.answer()


@router.callback_query(F.data.startswith("devices:pay:"))
async def cb_devices_pay(
    callback: CallbackQuery,
    bot: Bot,
    session: AsyncSession,
    repo: Repository,
    db_user: User,
    state: FSMContext | None = None,
) -> None:
    sub = db_user.subscription
    if sub is None or not sub.is_currently_valid:
        await callback.answer("Сначала активируй подписку.", show_alert=True)
        return
    if sub.limit_ip >= settings.MAX_LIMIT_IP:
        await callback.answer("Достигнут максимум слотов.", show_alert=True)
        return

    recent_pending = await repo.count_recent_pending_transactions(db_user.id, minutes=10)
    if recent_pending >= 5:
        await callback.answer("Подожди пару минут перед созданием нового счёта.", show_alert=True)
        return

    provider_str = (callback.data or "").split(":")[2]
    price_rub = calculate_extra_device_price(sub)
    description = f"GhostVPN: +1 устройство (до {sub.limit_ip + 1} устр.)"

    if provider_str == "BALANCE":
        if db_user.balance_rub < price_rub:
            await callback.answer("Недостаточно средств на балансе.", show_alert=True)
            return
        tx = Transaction(
            user_id=db_user.id,
            plan_id=sub.current_plan_id,
            tx_type=TransactionType.EXTRA_DEVICE,
            provider=PaymentProviderType.BALANCE,
            currency="RUB",
            amount_currency=price_rub,
            amount_rub=Decimal("0.00"),
            balance_used_rub=price_rub,
            extra_devices_qty=1,
            status=TransactionStatus.PENDING,
        )
        session.add(tx)
        await session.commit()
        await session.refresh(tx)

        vpn_service = VPNService(session)
        ok, updated_sub = await vpn_service.process_successful_payment(tx, bot=bot)
        if ok and updated_sub:
            card = await format_subscription_card(updated_sub, user=db_user)
            await send_or_edit_banner(
                callback,
                banner_key="profile",
                caption=f"🎉 <b>+1 устройство успешно добавлено! Теперь доступно {updated_sub.limit_ip} устр.</b>\n\n{card}",
                reply_markup=subscription_card_kb(db_user, updated_sub),
                lang=db_user.language,
                repo=repo,
            )
        await callback.answer("Слот добавлен!")
        return

    provider_enum = PaymentProviderType(provider_str)
    if provider_enum == PaymentProviderType.RUB_GATEWAY:
        if not is_valid_email(db_user.email) and state is not None:
            await _prompt_for_payment_email(
                callback=callback,
                state=state,
                repo=repo,
                db_user=db_user,
                pending_payment={"kind": "extra_device"},
                back_callback="devices:menu",
            )
            return
        await _issue_extra_device_rub_invoice(
            target=callback,
            session=session,
            repo=repo,
            db_user=db_user,
            sub=sub,
            price_rub=price_rub,
        )
        return

    tx = Transaction(
        user_id=db_user.id,
        plan_id=sub.current_plan_id,
        tx_type=TransactionType.EXTRA_DEVICE,
        provider=provider_enum,
        currency="XTR" if provider_enum == PaymentProviderType.STARS else (
            "USDT" if provider_enum == PaymentProviderType.CRYPTOBOT else "RUB"
        ),
        amount_currency=price_rub,
        amount_rub=price_rub,
        balance_used_rub=Decimal("0.00"),
        extra_devices_qty=1,
        status=TransactionStatus.PENDING,
    )
    session.add(tx)
    await session.commit()
    await session.refresh(tx)

    if provider_enum == PaymentProviderType.STARS:
        stars_provider = TelegramStarsProvider()
        inv = await stars_provider.create_invoice(
            transaction_id=tx.id,
            amount_rub=price_rub,
            description=description,
            user_telegram_id=db_user.telegram_id,
        )
        tx.external_id = inv.external_id
        tx.amount_currency = Decimal(str(inv.stars_amount or 1))
        await session.commit()

        await bot.send_invoice(
            chat_id=db_user.telegram_id,
            title="GhostVPN — +1 устройство",
            description=description,
            payload=f"tx:{tx.id}",
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label="+1 устройство", amount=inv.stars_amount or 1)],
        )
        await callback.answer("Счёт в Telegram Stars выставлен!")
        return

    if provider_enum == PaymentProviderType.CRYPTOBOT:
        try:
            inv = await CryptoBotProvider().create_invoice(
                transaction_id=tx.id,
                amount_rub=price_rub,
                description=description,
                user_telegram_id=db_user.telegram_id,
            )
        except CryptoBotError as exc:
            tx.status = TransactionStatus.CANCELED
            await session.commit()
            await callback.answer(f"Ошибка CryptoBot: {exc}", show_alert=True)
            return

        tx.external_id = inv.external_id
        tx.payment_url = inv.payment_url
        await session.commit()
        if inv.payment_url:
            await send_or_edit_banner(
                callback,
                banner_key="devices",
                caption=f"💎 <b>Оплата +1 слота устройства ({price_rub} ₽)</b>\nПерейди по ссылке для оплаты:",
                reply_markup=invoice_check_kb(tx.id, inv.payment_url),
                lang=db_user.language,
                repo=repo,
            )
        await callback.answer()
        return


@router.callback_query(F.data.startswith("pay:create:"))
async def cb_pay_create(
    callback: CallbackQuery,
    bot: Bot,
    session: AsyncSession,
    repo: Repository,
    db_user: User,
    state: FSMContext | None = None,
) -> None:
    recent_pending = await repo.count_recent_pending_transactions(db_user.id, minutes=10)
    if recent_pending >= 5:
        await callback.answer(
            "⏳ У тебя уже создано несколько неоплаченных счетов. Оплати любой из них или подожди пару минут.",
            show_alert=True,
        )
        return

    parts = (callback.data or "").split(":")
    provider_str = parts[2]
    plan_id = int(parts[3])
    use_balance = len(parts) > 4 and parts[4] == "1"

    plan = await repo.get_plan_by_id(plan_id)
    if plan is None or not plan.is_active:
        await callback.answer("Тариф не найден.", show_alert=True)
        return

    extra_devs = db_user.subscription.extra_devices if db_user.subscription else 0
    full_plan_price = calculate_plan_renewal_price_with_slots(plan, extra_devices=extra_devs)

    to_pay_rub, balance_used_rub = calculate_checkout_amounts(
        plan_price_rub=full_plan_price,
        discount_percent=db_user.pending_discount_percent,
        user_balance_rub=db_user.balance_rub,
        use_balance=use_balance,
    )
    if to_pay_rub <= Decimal("0.00"):
        await callback.answer("Используй кнопку полной оплаты с баланса.", show_alert=True)
        return

    provider_enum = PaymentProviderType(provider_str)
    if provider_enum == PaymentProviderType.RUB_GATEWAY:
        flag = "1" if use_balance else "0"
        if not is_valid_email(db_user.email) and state is not None:
            await _prompt_for_payment_email(
                callback=callback,
                state=state,
                repo=repo,
                db_user=db_user,
                pending_payment={
                    "kind": "plan",
                    "plan_id": plan.id,
                    "use_balance": use_balance,
                },
                back_callback=f"plan:select:{plan.id}:{flag}",
            )
            return
        await _issue_plan_rub_invoice(
            target=callback,
            session=session,
            repo=repo,
            db_user=db_user,
            plan_id=plan.id,
            use_balance=use_balance,
        )
        return

    currency_code = (
        "XTR"
        if provider_enum == PaymentProviderType.STARS
        else ("USDT" if provider_enum == PaymentProviderType.CRYPTOBOT else "RUB")
    )
    tx = Transaction(
        user_id=db_user.id,
        plan_id=plan.id,
        tx_type=TransactionType.SUBSCRIPTION,
        provider=provider_enum,
        currency=currency_code,
        amount_currency=to_pay_rub,
        amount_rub=to_pay_rub,
        balance_used_rub=balance_used_rub,
        discount_percent=db_user.pending_discount_percent,
        status=TransactionStatus.PENDING,
    )
    session.add(tx)
    await session.commit()
    await session.refresh(tx)

    description = f"GhostVPN: подписка {plan.name} ({plan.days} дн.)"

    if provider_enum == PaymentProviderType.STARS:
        stars_provider = TelegramStarsProvider()
        inv = await stars_provider.create_invoice(
            transaction_id=tx.id,
            amount_rub=to_pay_rub,
            description=description,
            user_telegram_id=db_user.telegram_id,
        )
        tx.external_id = inv.external_id
        tx.amount_currency = Decimal(str(inv.stars_amount or 1))
        await session.commit()

        await bot.send_invoice(
            chat_id=db_user.telegram_id,
            title=f"GhostVPN — {plan.name}",
            description=description,
            payload=f"tx:{tx.id}",
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label=plan.name, amount=inv.stars_amount or 1)],
        )
        await callback.answer("Счёт в Telegram Stars выставлен!")
        return

    if provider_enum == PaymentProviderType.CRYPTOBOT:
        crypto_provider = CryptoBotProvider()
        try:
            inv = await crypto_provider.create_invoice(
                transaction_id=tx.id,
                amount_rub=to_pay_rub,
                description=description,
                user_telegram_id=db_user.telegram_id,
            )
        except CryptoBotError as exc:
            tx.status = TransactionStatus.CANCELED
            await session.commit()
            await callback.answer(f"Ошибка CryptoBot: {exc}", show_alert=True)
            return

        tx.external_id = inv.external_id
        tx.payment_url = inv.payment_url
        await session.commit()

        if inv.payment_url:
            await send_or_edit_banner(
                callback,
                banner_key="tariffs",
                caption=(
                    f"💎 <b>Счёт CryptoBot #{inv.external_id}</b>\n\n"
                    f"• Тариф: <b>{plan.name}</b>\n"
                    f"• Сумма к оплате: <b>{to_pay_rub} ₽</b>\n\n"
                    f"Нажми «🔗 Перейти к оплате». После оплаты подписка активируется автоматически!"
                ),
                reply_markup=invoice_check_kb(tx.id, inv.payment_url),
                lang=db_user.language,
                repo=repo,
            )
        await callback.answer()
        return


@router.callback_query(F.data.startswith("pay:check:"))
async def cb_pay_check(
    callback: CallbackQuery,
    bot: Bot,
    session: AsyncSession,
    repo: Repository,
    db_user: User,
) -> None:
    tx_id = int((callback.data or "").split(":")[2])
    res = await session.execute(select(Transaction).where(Transaction.id == tx_id))
    tx = res.scalar_one_or_none()
    if tx is None:
        await callback.answer("Счёт не найден.", show_alert=True)
        return

    if tx.status == TransactionStatus.COMPLETED:
        if tx.tx_type == TransactionType.GIFT_SUBSCRIPTION:
            vouchers = await repo.get_user_gift_vouchers(db_user.id, limit=1)
            if vouchers:
                v = vouchers[0]
                await send_or_edit_banner(
                    callback,
                    banner_key="referral",
                    caption=format_gift_created_message(v),
                    reply_markup=gift_created_kb(v.code, db_user.language),
                    lang=db_user.language,
                    repo=repo,
                )
                await callback.answer("Подарок готов!")
                return
        sub = tx.user.subscription
        card = await format_subscription_card(sub, user=db_user)
        await send_or_edit_banner(
            callback,
            banner_key="profile",
            caption=f"✅ <b>Счёт уже оплачен и подписка активна!</b>\n\n{card}",
            reply_markup=subscription_card_kb(db_user, sub),
            lang=db_user.language,
            repo=repo,
        )
        await callback.answer("Оплата подтверждена!")
        return

    if tx.status == TransactionStatus.PAID_PENDING_PROVISION:
        vpn_service = VPNService(session)
        ok, sub = await vpn_service.process_successful_payment(tx, bot=bot)
        if ok and tx.tx_type == TransactionType.GIFT_SUBSCRIPTION and vpn_service.last_gift_voucher:
            v = vpn_service.last_gift_voucher
            await send_or_edit_banner(
                callback,
                banner_key="referral",
                caption=format_gift_created_message(v),
                reply_markup=gift_created_kb(v.code, db_user.language),
                lang=db_user.language,
                repo=repo,
            )
            await callback.answer("Подарок готов!")
            return
        if ok and sub:
            card = await format_subscription_card(sub, user=db_user)
            await send_or_edit_banner(
                callback,
                banner_key="profile",
                caption=f"✅ <b>Подписка успешно активирована!</b>\n\n{card}",
                reply_markup=subscription_card_kb(db_user, sub),
                lang=db_user.language,
                repo=repo,
            )
            await callback.answer("Готово!")
            return
        await callback.answer(
            "Оплата получена! Ожидаем ответа VPN-сервера (повтор через 30 сек).",
            show_alert=True,
        )
        return

    is_paid = False
    if tx.provider == PaymentProviderType.CRYPTOBOT and tx.external_id:
        is_paid = await CryptoBotProvider().check_payment_status(tx.external_id)
    elif tx.provider == PaymentProviderType.RUB_GATEWAY and tx.external_id:
        is_paid = await get_rub_payment_provider().check_payment_status(tx.external_id)

    if not is_paid:
        await callback.answer(
            "⏳ Оплата ещё не поступила. Заверши платёж по ссылке и нажми кнопку снова!",
            show_alert=True,
        )
        return

    vpn_service = VPNService(session)
    ok, sub = await vpn_service.process_successful_payment(tx, bot=bot)
    if ok and tx.tx_type == TransactionType.GIFT_SUBSCRIPTION and vpn_service.last_gift_voucher:
        v = vpn_service.last_gift_voucher
        await send_or_edit_banner(
            callback,
            banner_key="referral",
            caption=format_gift_created_message(v),
            reply_markup=gift_created_kb(v.code, db_user.language),
            lang=db_user.language,
            repo=repo,
        )
        await callback.answer("Подарок готов!")
        return
    if ok and sub:
        card = await format_subscription_card(sub, user=db_user)
        await send_or_edit_banner(
            callback,
            banner_key="profile",
            caption=f"✅ <b>Оплата получена, защита активирована!</b>\n\n{card}",
            reply_markup=subscription_card_kb(db_user, sub),
            lang=db_user.language,
            repo=repo,
        )
    else:
        await send_or_edit_banner(
            callback,
            banner_key="profile",
            caption="✅ <b>Оплата получена!</b> Синхронизируем твой ключ на сервере...",
            reply_markup=back_to_menu_kb(db_user.language),
            lang=db_user.language,
            repo=repo,
        )
    await callback.answer("Оплата подтверждена!")


@router.pre_checkout_query()
async def on_pre_checkout_query(
    pre_checkout_query: PreCheckoutQuery,
    session: AsyncSession,
) -> None:
    payload = pre_checkout_query.invoice_payload or ""
    if not payload.startswith("tx:"):
        await pre_checkout_query.answer(ok=False, error_message="Некорректный счёт.")
        return

    tx_id = int(payload.split(":")[1])
    tx = await session.get(Transaction, tx_id)
    if tx is None or tx.status != TransactionStatus.PENDING:
        await pre_checkout_query.answer(
            ok=False, error_message="Счёт уже оплачен или отменён."
        )
        return

    await pre_checkout_query.answer(ok=True)


@router.message(F.successful_payment)
async def on_successful_payment(
    message: Message,
    bot: Bot,
    session: AsyncSession,
    repo: Repository,
    db_user: User,
) -> None:
    sp = message.successful_payment
    if sp is None:
        return

    payload = sp.invoice_payload or ""
    if not payload.startswith("tx:"):
        return

    tx_id = int(payload.split(":")[1])
    res = await session.execute(select(Transaction).where(Transaction.id == tx_id))
    tx = res.scalar_one_or_none()
    if tx is None:
        return

    if sp.telegram_payment_charge_id:
        tx.external_id = sp.telegram_payment_charge_id

    vpn_service = VPNService(session)
    ok, sub = await vpn_service.process_successful_payment(tx, bot=bot)
    if ok and tx.tx_type == TransactionType.GIFT_SUBSCRIPTION and vpn_service.last_gift_voucher:
        v = vpn_service.last_gift_voucher
        await send_or_edit_banner(
            message,
            banner_key="referral",
            caption=format_gift_created_message(v),
            reply_markup=gift_created_kb(v.code, db_user.language),
            lang=db_user.language,
            repo=repo,
        )
        return
    if ok and sub:
        card = await format_subscription_card(sub, user=db_user)
        await send_or_edit_banner(
            message,
            banner_key="profile",
            caption=f"🎉 <b>Оплата через Telegram Stars прошла успешно!</b>\n\n{card}",
            reply_markup=subscription_card_kb(db_user, sub),
            lang=db_user.language,
            repo=repo,
        )
    else:
        await message.answer(
            "✅ <b>Оплата получена!</b> Активируем твой ключ на VPN-сервере, "
            "пришлём уведомление в течение пары минут.",
            reply_markup=back_to_menu_kb(db_user.language),
            parse_mode="HTML",
        )


@router.callback_query(F.data.startswith("pay:change_email:"))
async def cb_pay_change_email(
    callback: CallbackQuery,
    state: FSMContext,
    repo: Repository,
    db_user: User,
) -> None:
    parts = (callback.data or "").split(":")
    scope = parts[2] if len(parts) > 2 else "plans"

    if scope == "plan" and len(parts) >= 4:
        plan_id = int(parts[3])
        flag = parts[4] if len(parts) > 4 else "0"
        pending: dict[str, object] = {
            "kind": "change_email_plan",
            "plan_id": plan_id,
            "use_balance": flag == "1",
        }
        back_cb = f"plan:select:{plan_id}:{flag}"
    elif scope == "devices":
        pending = {"kind": "change_email_devices"}
        back_cb = "devices:menu"
    elif scope == "trial":
        pending = {"kind": "change_email_trial"}
        back_cb = "trial:start"
    else:
        pending = {"kind": "change_email_devices"}
        back_cb = "plans:list"

    await _prompt_for_payment_email(
        callback=callback,
        state=state,
        repo=repo,
        db_user=db_user,
        pending_payment=pending,
        back_callback=back_cb,
    )


@router.message(UserPaymentEmailState.waiting_for_email, F.text, ~F.text.startswith("/"))
async def msg_payment_email(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    repo: Repository,
    db_user: User,
) -> None:
    data = await state.get_data()
    pending = data.get("pending_payment") or {}
    kind = str(pending.get("kind") or "")

    back_cb = "plans:list"
    if kind in {"plan", "change_email_plan"} and pending.get("plan_id") is not None:
        flag = "1" if pending.get("use_balance") else "0"
        back_cb = f"plan:select:{int(pending['plan_id'])}:{flag}"
    elif kind in {"extra_device", "change_email_devices"}:
        back_cb = "devices:menu"
    elif kind in {"trial", "change_email_trial"}:
        back_cb = "trial:start"

    raw_email = (message.text or "").strip()
    if not is_valid_email(raw_email):
        await message.answer(
            "❌ Некорректный формат e-mail.\n"
            "Отправь корректный адрес, например <code>user@example.com</code>.",
            reply_markup=email_prompt_kb(back_callback=back_cb),
            parse_mode="HTML",
        )
        return

    db_user.email = normalize_email(raw_email)
    await session.commit()
    await state.clear()

    if kind == "plan" and pending.get("plan_id") is not None:
        await _issue_plan_rub_invoice(
            target=message,
            session=session,
            repo=repo,
            db_user=db_user,
            plan_id=int(pending["plan_id"]),
            use_balance=bool(pending.get("use_balance")),
        )
        return

    if kind == "extra_device":
        await _issue_extra_device_rub_invoice(
            target=message,
            session=session,
            repo=repo,
            db_user=db_user,
        )
        return

    if kind == "trial":
        await _issue_trial_rub_invoice(
            target=message,
            session=session,
            repo=repo,
            db_user=db_user,
        )
        return

    if kind == "change_email_plan" and pending.get("plan_id") is not None:
        plan_id = int(pending["plan_id"])
        use_balance = bool(pending.get("use_balance"))
        plan = await repo.get_plan_by_id(plan_id)
        if plan is not None and plan.is_active:
            sub_res = await session.execute(select(Subscription).where(Subscription.user_id == db_user.id))
            sub = sub_res.scalar_one_or_none()
            extra_devs = sub.extra_devices if sub else 0
            text, markup = _build_plan_checkout_view(
                plan=plan,
                db_user=db_user,
                use_balance=use_balance,
                extra_devs=extra_devs,
            )
            await send_or_edit_banner(
                message,
                banner_key="tariffs",
                caption=f"✅ <b>E-mail обновлён:</b> <code>{db_user.email}</code>\n\n{text}",
                reply_markup=markup,
                lang=db_user.language,
                repo=repo,
            )
            return

    if kind == "change_email_devices":
        sub_res = await session.execute(select(Subscription).where(Subscription.user_id == db_user.id))
        sub = sub_res.scalar_one_or_none()
        if sub is not None:
            price_rub = calculate_extra_device_price(sub)
            await send_or_edit_banner(
                message,
                banner_key="devices",
                caption=(
                    f"✅ <b>E-mail обновлён:</b> <code>{db_user.email}</code>\n\n"
                    f"📱 <b>Расширение до {sub.limit_ip + 1} устройств (+1 слот)</b>\n"
                    f"💵 Стоимость: <b>{price_rub} ₽</b>"
                ),
                reply_markup=extra_device_buy_kb(
                    price_rub,
                    db_user.balance_rub,
                    db_user.language,
                    user_email=db_user.email,
                ),
                lang=db_user.language,
                repo=repo,
            )
            return

    if kind == "change_email_trial":
        trial_rub = Decimal(str(settings.TRIAL_PRICE_RUB)).quantize(Decimal("0.01"))
        await send_or_edit_banner(
            message,
            banner_key="trial",
            caption=(
                f"✅ <b>E-mail обновлён:</b> <code>{db_user.email}</code>\n\n"
                f"🔥 <b>Активация пробного доступа на {settings.TRIAL_DAYS} дня ({trial_rub} ₽)</b>\n"
                f"Выбери удобный способ активации:"
            ),
            reply_markup=trial_payment_kb(
                db_user.balance_rub,
                db_user.language,
                user_email=db_user.email,
            ),
            lang=db_user.language,
            repo=repo,
        )
        return

    await message.answer(
        f"✅ E-mail <code>{db_user.email}</code> сохранён для получения чеков!",
        reply_markup=back_to_menu_kb(db_user.language),
        parse_mode="HTML",
    )


