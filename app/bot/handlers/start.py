from __future__ import annotations

from decimal import Decimal

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandStart
from aiogram.filters.command import CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.handlers.profile import format_subscription_card
from app.bot.keyboards.user import (
    about_doc_back_kb,
    about_service_kb,
    admin_granted_subscription_kb,
    faq_menu_kb,
    instructions_kb,
    main_menu_kb,
    subscription_card_kb,
)
from app.bot.utils import format_dt_msk, send_or_edit_banner
from app.core.config import settings
from app.core.i18n import t
from app.db.models import GiftVoucherStatus, User
from app.db.repositories import Repository
from app.db.session import DEFAULT_PLANS
from app.services.vpn import VPNService

router = Router(name="start")


def build_welcome_text(user: User) -> str:
    lang = user.language or "ru"
    sub = user.subscription
    if sub and sub.is_currently_valid:
        status_line = f"<b>{t('status_active', lang)}</b>"
    elif sub:
        status_line = f"<b>{t('status_expired', lang)}</b>"
    else:
        status_line = f"<b>{t('status_none', lang)}</b>"

    return t(
        "welcome_title",
        lang,
        limit_ip=settings.DEFAULT_LIMIT_IP,
        status_line=status_line,
        balance=user.balance_rub,
        terms_url=settings.TERMS_URL,
    )


@router.message(CommandStart())
async def cmd_start(
    message: Message,
    command: CommandObject,
    bot: Bot,
    session: AsyncSession,
    repo: Repository,
    state: FSMContext,
) -> None:
    await state.clear()
    tg_user = message.from_user
    if tg_user is None:
        return

    ref_tg_id: int | None = None
    ref_user_id: int | None = None
    gift_code: str | None = None

    args = (command.args or "").strip()
    if args.startswith("ref_"):
        raw_id = args.replace("ref_", "", 1)
        if raw_id.isdigit():
            ref_tg_id = int(raw_id)
    elif args.startswith("gift_"):
        gift_code = args.replace("gift_", "", 1).strip()
        if gift_code:
            voucher_preview = await repo.get_gift_voucher_by_code(gift_code)
            if (
                voucher_preview is not None
                and voucher_preview.status == GiftVoucherStatus.ACTIVE
                and not voucher_preview.is_admin_gift
                and voucher_preview.creator_user_id
            ):
                ref_user_id = voucher_preview.creator_user_id

    user, created_now = await repo.get_or_create_user(
        telegram_id=tg_user.id,
        username=tg_user.username,
        full_name=tg_user.full_name,
        referrer_telegram_id=ref_tg_id,
        language_code=tg_user.language_code,
        referrer_user_id=ref_user_id,
    )
    is_admin = tg_user.id in settings.ADMIN_IDS

    # 1. Проверяем наличие отложенных подписок, выданных администратором по @username
    if tg_user.username:
        clean_username = tg_user.username.lstrip("@").strip().lower()
        pending_grants = await repo.get_unclaimed_pending_gifts_by_username(clean_username)
        if pending_grants:
            vpn_service = VPNService(session)
            last_sub = None
            total_days = 0
            for grant in pending_grants:
                total_days += grant.days
                last_sub = await vpn_service.grant_or_extend_subscription(
                    user=user,
                    days=grant.days,
                    limit_ip=grant.limit_ip,
                    is_trial=False,
                )
                await repo.mark_pending_gift_claimed(grant.id)

            if last_sub is not None:
                is_unlimited = (last_sub.limit_ip == 0 or total_days >= 18250 or last_sub.days_left >= 18000)
                if is_unlimited:
                    grant_msg = (
                        "👑 <b>Вам выдана безлимитная подписка GhostFaceVPN!</b>\n\n"
                        "Администратор активировал для вас максимальный доступ без ограничений по времени, скорости и количеству устройств.\n\n"
                        f"📋 <b>Ваша ссылка подписки:</b>\n<code>{last_sub.subscription_url}</code>\n\n"
                        "Нажмите кнопку ниже, чтобы подключиться в 1 клик 👇"
                    )
                else:
                    expiry_date_str = format_dt_msk(last_sub.expires_at)
                    limit_text = "♾ Без ограничений" if last_sub.limit_ip == 0 else f"{last_sub.limit_ip} устр."
                    grant_msg = (
                        "🎉 <b>Вам выдана полноценная подписка GhostFaceVPN!</b>\n\n"
                        f"Администратор активировал для вас доступ на <b>{total_days} дн.</b> (до <b>{expiry_date_str} МСК</b>).\n"
                        f"📱 Лимит устройств: <b>{limit_text}</b>\n\n"
                        f"📋 <b>Ваша ссылка подписки:</b>\n<code>{last_sub.subscription_url}</code>\n\n"
                        "Нажмите кнопку ниже, чтобы подключиться в 1 клик 👇"
                    )
                await send_or_edit_banner(
                    message,
                    banner_key="profile",
                    caption=grant_msg,
                    reply_markup=admin_granted_subscription_kb(last_sub, user.language),
                    lang=user.language,
                    repo=repo,
                )
                return

    # 2. Если пользователь уже был создан админом заранее и у него есть активная подписка
    if user.subscription and user.subscription.is_active and not user.subscription.is_trial:
        sub = user.subscription
        is_unlimited = (sub.limit_ip == 0 or sub.days_left >= 18000)
        if is_unlimited:
            admin_sub_msg = (
                "👑 <b>Вам выдана безлимитная подписка GhostFaceVPN!</b>\n\n"
                "Администратор активировал для вас максимальный доступ без ограничений по времени, скорости и количеству устройств.\n\n"
                f"📋 <b>Ваша ссылка подписки:</b>\n<code>{sub.subscription_url}</code>\n\n"
                "Нажмите кнопку ниже, чтобы подключиться в 1 клик 👇"
            )
        else:
            expiry_date_str = format_dt_msk(sub.expires_at)
            limit_text = "♾ Без ограничений" if sub.limit_ip == 0 else f"{sub.limit_ip} устр."
            admin_sub_msg = (
                "🎉 <b>Вам выдана полноценная подписка GhostFaceVPN!</b>\n\n"
                f"Администратор активировал для вас доступ (до <b>{expiry_date_str} МСК</b>).\n"
                f"📱 Лимит устройств: <b>{limit_text}</b>\n\n"
                f"📋 <b>Ваша ссылка подписки:</b>\n<code>{sub.subscription_url}</code>\n\n"
                "Нажмите кнопку ниже, чтобы подключиться в 1 клик 👇"
            )
        await send_or_edit_banner(
            message,
            banner_key="profile",
            caption=admin_sub_msg,
            reply_markup=admin_granted_subscription_kb(sub, user.language),
            lang=user.language,
            repo=repo,
        )
        return

    if gift_code:
        vpn_service = VPNService(session)
        try:
            redeemed_voucher, sub = await vpn_service.redeem_gift_voucher(
                user=user,
                raw_code=gift_code,
                bot=bot,
            )
            card = await format_subscription_card(sub, user=user)
            await send_or_edit_banner(
                message,
                banner_key="profile",
                caption=(
                    f"🎁 <b>Подарочная подписка ({redeemed_voucher.days_label}) успешно активирована!</b>\n\n"
                    f"{card}"
                ),
                reply_markup=subscription_card_kb(user, sub),
                lang=user.language,
                repo=repo,
            )
            return
        except ValueError as exc:
            await send_or_edit_banner(
                message,
                banner_key="main",
                caption=f"⚠️ <b>{exc}</b>\n\n{build_welcome_text(user)}",
                reply_markup=main_menu_kb(user, is_admin=is_admin),
                lang=user.language,
                repo=repo,
            )
            return
        except Exception:
            await send_or_edit_banner(
                message,
                banner_key="main",
                caption=(
                    "⚠️ <b>Сервер 3X-UI временно обновляется. Нажмите на подарочную ссылку ещё раз через минуту!</b>\n\n"
                    f"{build_welcome_text(user)}"
                ),
                reply_markup=main_menu_kb(user, is_admin=is_admin),
                lang=user.language,
                repo=repo,
            )
            return

    await send_or_edit_banner(
        message,
        banner_key="main",
        caption=build_welcome_text(user),
        reply_markup=main_menu_kb(user, is_admin=is_admin),
        lang=user.language,
        repo=repo,
    )


@router.callback_query(F.data.in_({"menu:home", "menu:main"}))
async def cb_menu_home(
    callback: CallbackQuery,
    repo: Repository,
    db_user: User,
    state: FSMContext,
) -> None:
    await state.clear()
    is_admin = db_user.telegram_id in settings.ADMIN_IDS
    await send_or_edit_banner(
        callback,
        banner_key="main",
        caption=build_welcome_text(db_user),
        reply_markup=main_menu_kb(db_user, is_admin=is_admin),
        lang=db_user.language,
        repo=repo,
    )
    await callback.answer()


@router.callback_query(F.data == "help:faq")
async def cb_help_faq(
    callback: CallbackQuery,
    repo: Repository,
    db_user: User,
) -> None:
    text = (
        "❓ <b>Центр помощи и заботы GhostFaceVPN</b>\n\n"
        "Мы собрали готовые ответы на самые частые вопросы для комфортной работы:\n\n"
        "• ⚙️ <b>Как выбрать оптимальный профиль подключения?</b>\n"
        "  Открой памятку ниже — в твоей подписке доступны основной и резервный профили для стабильного интернета без ограничений по скорости.\n\n"
        "• 📲 <b>Как установить на iPhone, Android или ноутбук?</b>\n"
        "  Всего 2 клика: скачай приложение и нажми «Подключить в 1 клик» в разделе подписки.\n\n"
        "• 💬 Если что-то не получается — напиши нашему живому специалисту @imran_wxz, мы поможем за пару минут!"
    )
    await send_or_edit_banner(
        callback,
        banner_key="support",
        caption=text,
        reply_markup=faq_menu_kb(db_user.language),
        lang=db_user.language,
        repo=repo,
    )
    await callback.answer()


@router.callback_query(F.data == "help:faq_billing")
async def cb_help_faq_billing(
    callback: CallbackQuery,
    repo: Repository,
    db_user: User,
) -> None:
    text = (
        "💳 <b>Вопросы по оплате, балансу и автопродлению</b>\n\n"
        "1. <b>Как работает тест за 1 ₽ / 10 ⭐️?</b>\n"
        "   Это символическая проверка от ботов. Сразу после оплаты тебе открывается полный безлимитный доступ на 3 дня.\n\n"
        "2. <b>Нужно ли менять ссылку в приложении при продлении?</b>\n"
        "   Нет! Твоя ссылка подписки остаётся навсегда. При оплате дни просто прибавляются автоматически.\n\n"
        "3. <b>Как работает Автопродление?</b>\n"
        "   За 12 часов до конца срока бот проверит твой бонусный баланс. Если средств достаточно — продлит подписку сам; если нет — пришлёт удобную кнопку оплаты в 1 клик."
    )
    await send_or_edit_banner(
        callback,
        banner_key="support",
        caption=text,
        reply_markup=faq_menu_kb(db_user.language),
        lang=db_user.language,
        repo=repo,
    )
    await callback.answer()


@router.callback_query(F.data == "help:instructions")
async def cb_instructions(
    callback: CallbackQuery,
    repo: Repository,
    db_user: User,
) -> None:
    text = (
        "📖 <b>Простая инструкция: подключение за 30 секунд</b>\n\n"
        "Никаких сложных настроек — всё работает через одну умную ссылку:\n\n"
        "<b>Шаг 1.</b> Скачай бесплатное приложение для своего устройства по кнопкам ниже:\n"
        "• <b>iPhone / iPad / Mac:</b> Happ или v2rayTun\n"
        "• <b>Android:</b> v2rayTun или Hiddify\n"
        "• <b>Windows:</b> Hiddify\n\n"
        "<b>Шаг 2.</b> Открой раздел <b>«🔑 Моя подписка»</b> и нажми кнопку "
        "<b>«📲 Happ / v2rayTun (1 клик)»</b> — приложение откроется и всё настроит само!"
    )
    await send_or_edit_banner(
        callback,
        banner_key="connect",
        caption=text,
        reply_markup=instructions_kb(db_user.language),
        lang=db_user.language,
        repo=repo,
    )
    await callback.answer()


def _format_tariff_lines(plans) -> list[str]:
    """Формирует список строк актуальных тарифов для раздела О сервисе и Соглашения."""
    items = plans if plans else DEFAULT_PLANS
    trial_rub = Decimal(str(settings.TRIAL_PRICE_RUB)).quantize(Decimal("0.01"))
    lines = [
        f"• Пробный период ({settings.TRIAL_DAYS} дн., до {settings.DEFAULT_LIMIT_IP} устр.) — <b>{trial_rub} ₽</b>"
    ]
    for p in items:
        p_name = p.name if hasattr(p, "name") else p["name"]
        p_days = p.days if hasattr(p, "days") else p["days"]
        p_price = Decimal(str(p.price_rub if hasattr(p, "price_rub") else p["price_rub"])).quantize(
            Decimal("0.01")
        )
        lines.append(f"• {p_name} ({int(p_days)} дн.) — <b>{p_price} ₽</b>")
    slot_price = Decimal(str(settings.EXTRA_DEVICE_PRICE_MONTH_RUB)).quantize(Decimal("0.01"))
    lines.append(f"• Доп. устройство (+1 слот, до {settings.MAX_LIMIT_IP}) — <b>{slot_price} ₽/мес.</b>")
    return lines


def split_telegram_message(text: str, max_len: int = 4096) -> list[str]:
    """Разбивает длинный HTML-текст на части до max_len символов по абзацам/строкам."""
    if len(text) <= max_len:
        return [text]

    chunks: list[str] = []
    current = ""
    for para in text.split("\n\n"):
        sep = "\n\n" if current else ""
        if len(current) + len(sep) + len(para) <= max_len:
            current = f"{current}{sep}{para}"
            continue
        if current:
            chunks.append(current)
            current = ""
        if len(para) <= max_len:
            current = para
            continue
        for line in para.split("\n"):
            line_sep = "\n" if current else ""
            if len(current) + len(line_sep) + len(line) <= max_len:
                current = f"{current}{line_sep}{line}"
                continue
            if current:
                chunks.append(current)
                current = ""
            for i in range(0, len(line), max_len):
                part = line[i : i + max_len]
                if i + max_len < len(line):
                    chunks.append(part)
                else:
                    current = part
    if current:
        chunks.append(current)
    return chunks


def build_privacy_policy_text() -> str:
    """Формирует актуальный текст Политики конфиденциальности для отображения в Telegram."""
    doc_date = settings.DOCS_UPDATED_DATE
    return (
        f"📄 <b>Политика конфиденциальности сервиса GhostFaceVPN</b>\n"
        f"<i>Редакция от 21 ноября 2026 г. ({doc_date})</i>\n\n"
        f"Настоящая Политика конфиденциальности определяет порядок обработки и защиты "
        f"минимальных технических данных пользователей Telegram-бота <b>@Ghost_Face_VPN_bot</b> "
        f"(сервис <b>GhostFaceVPN</b>).\n\n"
        f"<b>1. Состав обрабатываемых данных</b>\n"
        f"Для автоматизированного предоставления доступа к цифровому сервису в боте "
        f"@Ghost_Face_VPN_bot обрабатывается строго минимальный набор данных:\n"
        f"• уникальный числовой идентификатор аккаунта Telegram (Telegram ID);\n"
        f"• публичное имя пользователя в Telegram (@username и имя профиля, если указаны);\n"
        f"• адрес электронной почты (e-mail), добровольно указываемый перед оплатой для "
        f"формирования и направления электронного чека и сведений о статусе платежа;\n"
        f"• сведения о статусе, сроке действия подписки, выбранном тарифе и лимите устройств;\n"
        f"• технический идентификатор транзакции, сумма и статус оплаты. Сервис не собирает и не "
        f"хранит реквизиты банковских карт — оплата проходит на стороне лицензированных платёжных агрегаторов.\n\n"
        f"<b>2. Цели обработки данных</b>\n"
        f"• автоматическая выдача, учёт и продление параметров сетевого подключения в @Ghost_Face_VPN_bot;\n"
        f"• отправка системных уведомлений о статусе подписки и оказание технической поддержки;\n"
        f"• исполнение обязательств перед пользователем в рамках Пользовательского соглашения.\n\n"
        f"<b>3. Хранение и защита информации</b>\n"
        f"Технические данные хранятся на защищённых серверах баз данных с ограниченным доступом. "
        f"Сервис не передаёт данные третьим лицам, за исключением случаев, установленных законом.\n\n"
        f"<b>4. Права пользователя и удаление данных</b>\n"
        f"Пользователь вправе запросить уточнение или удаление своих учётных данных из базы бота, "
        f"обратившись в службу поддержки.\n\n"
        f"<b>5. Контакты службы поддержки</b>\n"
        f"Ежедневная поддержка в Telegram: @imran_wxz (https://t.me/imran_wxz)\n\n"
        f"Код подтверждения проекта: пейпинг"
    )


def build_terms_of_service_text(plans) -> str:
    """Формирует актуальный текст Пользовательского соглашения с тарифами для Telegram."""
    doc_date = settings.DOCS_UPDATED_DATE
    tariffs_lines = "\n".join(_format_tariff_lines(plans))
    return (
        f"📜 <b>Пользовательское соглашение сервиса GhostFaceVPN</b>\n"
        f"<i>Редакция от 21 ноября 2026 г. ({doc_date})</i>\n\n"
        f"Настоящее Пользовательское соглашение регулирует условия предоставления цифровых услуг "
        f"сервисом <b>GhostFaceVPN</b> (Telegram-бот <b>@Ghost_Face_VPN_bot</b>).\n\n"
        f"<b>1. Предмет соглашения</b>\n"
        f"Сервис предоставляет пользователю автоматизированный доступ к цифровым услугам "
        f"удалённого сетевого подключения по подписке. Услуги обеспечивают стабильный интернет "
        f"без ограничений по скорости и доступность подключения из любой точки мира.\n\n"
        f"<b>2. Стоимость услуг и актуальная тарифная сетка</b>\n"
        f"Оплата осуществляется в рублях РФ (СБП, карты РФ) либо иными доступными в боте способами:\n"
        f"{tariffs_lines}\n\n"
        f"<b>3. Порядок оформления и предоставления доступа</b>\n"
        f"• доступ предоставляется автоматически сразу после подтверждения оплаты в @Ghost_Face_VPN_bot;\n"
        f"• перед оплатой картой или через СБП пользователь указывает e-mail для направления электронного чека;\n"
        f"• продление подписки увеличивает оплаченный период без повторной настройки клиентского приложения.\n\n"
        f"<b>4. Правила допустимого использования</b>\n"
        f"• пользователь обязуется использовать сетевое подключение исключительно в законных целях;\n"
        f"• запрещены рассылка спама, сетевые атаки (DDoS, сканирование портов), вредоносное ПО и торрент-трафик;\n"
        f"• при нарушении лимита устройств или правил использования доступ может быть приостановлен.\n\n"
        f"<b>5. Условия возврата средств</b>\n"
        f"Если по техническим причинам со стороны сервиса оказание услуги невозможно и проблема "
        f"не устранена поддержкой в течение 48 часов с момента обращения, выполняется возврат средств "
        f"за неиспользованный период подписки по обращению в поддержку.\n\n"
        f"<b>6. Контакты службы поддержки</b>\n"
        f"Поддержка пользователей в Telegram: @imran_wxz (https://t.me/imran_wxz)\n\n"
        f"Код подтверждения проекта: пейпинг"
    )


async def _send_legal_document(callback: CallbackQuery, text: str, lang: str) -> None:
    msg = callback.message
    if msg is None:
        await callback.answer()
        return

    chunks = split_telegram_message(text, max_len=4096)
    kb = about_doc_back_kb(lang)
    has_media = bool(getattr(msg, "photo", None))

    if len(chunks) == 1 and not has_media:
        try:
            await msg.edit_text(
                chunks[0],
                reply_markup=kb,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            await callback.answer()
            return
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                await callback.answer()
                return
        except Exception:
            pass

    for idx, chunk in enumerate(chunks):
        await msg.answer(
            chunk,
            reply_markup=kb if idx == len(chunks) - 1 else None,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
    await callback.answer()


@router.callback_query(F.data == "help:about")
async def cb_about_service(
    callback: CallbackQuery,
    repo: Repository,
    db_user: User,
) -> None:
    doc_date = settings.DOCS_UPDATED_DATE
    plans = await repo.get_active_plans()
    tariff_lines = _format_tariff_lines(plans)

    text = t(
        "about_service_text",
        db_user.language,
        limit_ip=settings.DEFAULT_LIMIT_IP,
        tariffs_block="\n".join(tariff_lines),
        doc_date=doc_date,
    )
    await send_or_edit_banner(
        callback,
        banner_key="support",
        caption=text,
        reply_markup=about_service_kb(db_user.language),
        lang=db_user.language,
        repo=repo,
    )
    await callback.answer()


@router.callback_query(F.data == "about:privacy")
async def cb_about_privacy(
    callback: CallbackQuery,
    db_user: User,
) -> None:
    await _send_legal_document(callback, build_privacy_policy_text(), db_user.language)


@router.callback_query(F.data == "about:terms")
async def cb_about_terms(
    callback: CallbackQuery,
    repo: Repository,
    db_user: User,
) -> None:
    plans = await repo.get_active_plans()
    await _send_legal_document(callback, build_terms_of_service_text(plans), db_user.language)

