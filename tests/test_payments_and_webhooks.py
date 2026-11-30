from __future__ import annotations

import hashlib
import hmac
import json
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.security import (
    build_freekassa_sci_sign,
    format_fk_amount,
    verify_cryptobot_signature,
    verify_freekassa_signature,
    verify_telegram_secret,
)
from app.db.models import PaymentProviderType, Transaction, TransactionStatus
from app.db.repositories import Repository
from app.db.session import get_db_session
from app.services.payments.rub_gateway import FreeKassaProvider
from app.services.payments.stars import rub_to_stars
from app.services.vpn import VPNService
from app.services.xui.client import XUIClient
from app.web.app import app


@pytest.mark.asyncio
async def test_security_signatures_freekassa_amount_format_and_stars() -> None:
    assert verify_telegram_secret("my_secret", "my_secret") is True
    assert verify_telegram_secret("wrong", "my_secret") is False

    token = "99999:AA_TEST_CRYPTO_TOKEN"
    body = b'{"update_type":"invoice_paid","payload":{"invoice_id":123,"status":"paid"}}'
    secret = hashlib.sha256(token.encode()).digest()
    valid_sig = hmac.new(secret, body, hashlib.sha256).hexdigest()

    assert verify_cryptobot_signature(body, valid_sig, token) is True
    assert verify_cryptobot_signature(body, "invalid_sig", token) is False

    # Проверка идентичного форматирования суммы FreeKassa (199 -> '199.00')
    assert format_fk_amount(199) == "199.00"
    assert format_fk_amount(Decimal("199")) == "199.00"
    assert format_fk_amount(Decimal("1.00")) == "1.00"

    fk_provider = FreeKassaProvider(merchant_id="12345", secret_1="sec1_test")
    inv = await fk_provider.create_invoice(
        transaction_id=42,
        amount_rub=Decimal("199"),
        description="Test 1m",
        user_telegram_id=100500,
    )
    expected_sci_sign = build_freekassa_sci_sign("12345", "199.00", "sec1_test", "RUB", "42")
    assert "oa=199.00" in (inv.payment_url or "")
    assert f"s={expected_sci_sign}" in (inv.payment_url or "")

    # Проверка MD5-подписи вебхука FreeKassa (Секретное слово №2)
    sec2 = "sec2_webhook_test"
    wh_sign = hashlib.md5(f"12345:199.00:{sec2}:42".encode("utf-8")).hexdigest()
    assert verify_freekassa_signature("12345", "199.00", "42", wh_sign.upper(), sec2) is True
    assert verify_freekassa_signature("12345", "199.00", "42", "bad_md5", sec2) is False

    stars = rub_to_stars(Decimal("199.00"), rate=2.0)
    assert stars == 100


@pytest.mark.asyncio
async def test_web_endpoints_health_deep_links_and_webhooks(
    db_session: AsyncSession,
) -> None:
    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db_session] = override_get_db
    transport = ASGITransport(app=app)

    repo = Repository(db_session)
    user, _ = await repo.get_or_create_user(telegram_id=888111, username="crypto_buyer")
    mock_xui = AsyncMock(spec=XUIClient)
    vpn = VPNService(db_session, xui_client_override=mock_xui)
    active_sub = await vpn.grant_or_extend_subscription(user, days=30)

    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. Проверка /health и /ping (GET и HEAD для UptimeRobot)
        resp_health = await client.get("/health")
        assert resp_health.status_code == 200
        assert resp_health.json()["status"] == "ok"

        resp_ping = await client.get("/ping")
        assert resp_ping.status_code == 200

        resp_head_health = await client.head("/health")
        assert resp_head_health.status_code == 200

        resp_head_ping = await client.head("/ping")
        assert resp_head_ping.status_code == 200

        # 2. Проверка Deep Link /connect/{app}/{sub_id} для активной, несуществующей и забаненной подписки
        resp_connect = await client.get(f"/connect/happ/{active_sub.sub_id}")
        assert resp_connect.status_code == 200
        assert "happ://add/" in resp_connect.text

        resp_not_found = await client.get("/connect/happ/nonexistent12345")
        assert resp_not_found.status_code == 404

        resp_invalid_app = await client.get(f"/connect/unknownapp/{active_sub.sub_id}")
        assert resp_invalid_app.status_code == 404

        # 3. Проверка защиты вебхука Telegram
        resp_tg_bad = await client.post("/webhook/telegram", json={})
        assert resp_tg_bad.status_code == 403

        # 4. Проверка полного цикла вебхука CryptoBot с подписью HMAC-SHA256
        plans = await repo.get_active_plans()
        tx = Transaction(
            user_id=user.id,
            plan_id=plans[0].id,
            provider=PaymentProviderType.CRYPTOBOT,
            amount_rub=plans[0].price_rub,
            balance_used_rub=Decimal("0.00"),
            external_id="777888",
            status=TransactionStatus.PENDING,
        )
        db_session.add(tx)
        await db_session.commit()
        await db_session.refresh(tx)

        test_token = "12345:CRYPTO_TEST_TOKEN"
        object.__setattr__(settings, "CRYPTOBOT_API_TOKEN", test_token)

        webhook_payload = {
            "update_type": "invoice_paid",
            "payload": {
                "invoice_id": 777888,
                "status": "paid",
                "payload": str(tx.id),
            },
        }
        raw_bytes = json.dumps(webhook_payload).encode("utf-8")
        secret_key = hashlib.sha256(test_token.encode("utf-8")).digest()
        sig = hmac.new(secret_key, raw_bytes, hashlib.sha256).hexdigest()

        with patch("app.services.vpn.XUIClient.from_server", return_value=mock_xui), patch(
            "app.web.app.bot.send_message", new_callable=AsyncMock
        ):
            resp_cb = await client.post(
                "/webhooks/cryptobot",
                content=raw_bytes,
                headers={
                    "Content-Type": "application/json",
                    "crypto-pay-api-signature": sig,
                },
            )
            assert resp_cb.status_code == 200
            assert resp_cb.json() == {"ok": True}

        await db_session.refresh(tx)
        assert tx.status == TransactionStatus.COMPLETED

        # 5. Проверка вебхука FreeKassa SCI (/webhooks/rub_gateway) с ответом PlainTextResponse("YES")
        tx_fk = Transaction(
            user_id=user.id,
            plan_id=plans[0].id,
            provider=PaymentProviderType.RUB_GATEWAY,
            amount_rub=Decimal("199.00"),
            balance_used_rub=Decimal("0.00"),
            status=TransactionStatus.PENDING,
        )
        db_session.add(tx_fk)
        await db_session.commit()
        await db_session.refresh(tx_fk)

        fk_sec2 = "fk_test_secret_2"
        object.__setattr__(settings, "FREEKASSA_SECRET_2", fk_sec2)
        fk_sign = hashlib.md5(f"999:199.00:{fk_sec2}:{tx_fk.id}".encode("utf-8")).hexdigest()

        with patch("app.services.vpn.XUIClient.from_server", return_value=mock_xui), patch(
            "app.web.app.bot.send_message", new_callable=AsyncMock
        ):
            resp_fk = await client.post(
                "/webhooks/rub_gateway",
                data={
                    "MERCHANT_ID": "999",
                    "AMOUNT": "199.00",
                    "intid": "555444",
                    "MERCHANT_ORDER_ID": str(tx_fk.id),
                    "SIGN": fk_sign,
                },
            )
            assert resp_fk.status_code == 200
            assert resp_fk.text == "YES"

            # Повторный вызов того же вебхука идемпотентно возвращает YES
            resp_fk_dup = await client.post(
                "/webhooks/rub_gateway",
                data={
                    "MERCHANT_ID": "999",
                    "AMOUNT": "199.00",
                    "intid": "555444",
                    "MERCHANT_ORDER_ID": str(tx_fk.id),
                    "SIGN": fk_sign,
                },
            )
            assert resp_fk_dup.status_code == 200
            assert resp_fk_dup.text == "YES"

        await db_session.refresh(tx_fk)
        assert tx_fk.status == TransactionStatus.COMPLETED
        assert tx_fk.external_id == "fk_555444"

    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_vps_deployment_settings_and_polling_fallback() -> None:
    from app.core.config import Settings
    from app.services.xui.client import XUIClient
    from app.web.app import lifespan

    # 1. Проверяем корректную поддержку локального 3X-UI и XUI_VERIFY_SSL=False
    vps_settings = Settings(
        XUI_HOST="https://127.0.0.1:2053",
        XUI_VERIFY_SSL="false",
        WEBHOOK_BASE_URL="",
    )
    assert vps_settings.XUI_HOST == "https://127.0.0.1:2053"
    assert vps_settings.XUI_VERIFY_SSL is False
    assert vps_settings.WEBHOOK_BASE_URL == ""

    client = XUIClient(
        host="https://127.0.0.1:2053",
        web_base_path="/sub",
        username="admin",
        password="pwd",
        verify_ssl=False,
    )
    assert client.verify_ssl is False
    await client.close()

    # 2. Проверяем переключение lifespan в режим polling при пустом WEBHOOK_BASE_URL
    with patch("app.web.app.settings.WEBHOOK_BASE_URL", ""), \
         patch("app.web.app.init_db_with_retry", new_callable=AsyncMock), \
         patch("app.web.app.bot.delete_webhook", new_callable=AsyncMock) as mock_del_wh, \
         patch("app.web.app.bot.set_webhook", new_callable=AsyncMock) as mock_set_wh, \
         patch("app.web.app.dp.start_polling", new_callable=AsyncMock), \
         patch("app.web.app.create_scheduler") as mock_sched:
        mock_sched.return_value.start = MagicMock()
        mock_sched.return_value.shutdown = MagicMock()

        async with lifespan(app):
            mock_del_wh.assert_awaited_once()
            mock_set_wh.assert_not_awaited()

    # 3. Проверяем установку вебхука при заданном WEBHOOK_BASE_URL
    with patch("app.web.app.settings.WEBHOOK_BASE_URL", "https://ghostfacevpn.duckdns.org:8443"), \
         patch("app.web.app.init_db_with_retry", new_callable=AsyncMock), \
         patch("app.web.app.bot.delete_webhook", new_callable=AsyncMock), \
         patch("app.web.app.bot.set_webhook", new_callable=AsyncMock) as mock_set_wh, \
         patch("app.web.app.dp.start_polling", new_callable=AsyncMock), \
         patch("app.web.app.create_scheduler") as mock_sched:
        mock_sched.return_value.start = MagicMock()
        mock_sched.return_value.shutdown = MagicMock()

        async with lifespan(app):
            mock_set_wh.assert_awaited_once()
            assert "https://ghostfacevpn.duckdns.org:8443/webhook/telegram" in mock_set_wh.await_args.kwargs["url"]


@pytest.mark.asyncio
async def test_sub_mobile_endpoint_no_missing_greenlet(db_session: AsyncSession) -> None:
    from datetime import timedelta
    from app.db.models import Server, Subscription, User, utcnow
    from app.services.vpn import VPNService

    # 1. Создаем пользователя, сервер и подписку
    user = User(
        telegram_id=987654321,
        username="greenlet_user",
        full_name="Greenlet Test",
        language="ru",
        is_banned=False,
    )
    db_session.add(user)
    server = Server(
        name="Test NL",
        host="https://nl.example.com",
        web_base_path="/sub",
        username="admin",
        password="pwd",
        sub_base_url="https://nl.example.com/sub",
        inbound_id=1,
    )
    db_session.add(server)
    await db_session.commit()
    await db_session.refresh(user)
    await db_session.refresh(server)

    sub = Subscription(
        user_id=user.id,
        server_id=server.id,
        xui_client_uuid="uuid-greenlet-test",
        xui_email="tg_987654321",
        sub_id="greenlettestsub123",
        limit_ip=3,
        expires_at=utcnow() + timedelta(days=30),
        is_active=True,
    )
    db_session.add(sub)
    await db_session.commit()

    test_sub_id = sub.sub_id
    repo = Repository(db_session)
    # Имитируем сброс кэша / истечение атрибутов после коммита (expire_all)
    db_session.expire_all()

    # 2. Вызываем GET /sub/mobile/{sub_id} через AsyncClient
    app.dependency_overrides[get_db_session] = lambda: db_session
    mock_xui = AsyncMock(spec=XUIClient)
    mock_xui.get_inbound_reality_info = AsyncMock(return_value=None)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        with patch("app.services.vpn.XUIClient.from_server", return_value=mock_xui), \
             patch("app.services.vpn.VPNService._make_xui_client", return_value=mock_xui):
            resp = await client.get(f"/sub/mobile/{test_sub_id}")
            assert resp.status_code == 200
            data = resp.json()
            assert isinstance(data, list) and len(data) >= 2
            assert "remarks" in data[0]
            assert "inbounds" in data[0]
            assert "outbounds" in data[0]
            assert "routing" in data[0]

    # 3. Проверяем прямой вызов fetch_live_mobile_profile на объекте
    refreshed_sub = await repo.get_subscription_by_sub_id(test_sub_id)
    assert refreshed_sub is not None
    vpn_service = VPNService(db_session)
    with patch.object(vpn_service, "_make_xui_client", return_value=mock_xui):
        profile = await vpn_service.fetch_live_mobile_profile(refreshed_sub)
        assert profile is not None
        assert "profiles" in profile

    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_platega_provider_create_invoice_and_check_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx
    from app.services.payments.base import InvoiceResult
    from app.services.payments.platega import PlategaError, PlategaProvider
    from app.services.payments.rub_gateway import FreeKassaProvider, get_rub_payment_provider

    captured_requests: list[tuple[str, str, dict[str, str], dict | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        captured_requests.append((request.method, str(request.url), dict(request.headers), body))
        if request.method == "POST" and request.url.path == "/transaction/process":
            return httpx.Response(
                200,
                json={
                    "transactionId": "pl-uuid-77",
                    "redirect": "https://pay.platega.io/pay/77",
                    "status": "PENDING",
                },
            )
        if request.method == "GET" and request.url.path == "/transaction/pl-uuid-77":
            return httpx.Response(200, json={"id": "pl-uuid-77", "status": "CONFIRMED"})
        if request.method == "GET" and request.url.path == "/transaction/pl-pending":
            return httpx.Response(200, json={"id": "pl-pending", "status": "PENDING"})
        return httpx.Response(404, json={"error": "not found"})

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        provider = PlategaProvider(
            merchant_id="merchant-1",
            secret_key="secret-1",
            api_url="https://app.platega.io",
            payment_method=2,
            http_client=mock_client,
        )

        with pytest.raises(PlategaError):
            await provider.create_invoice(
                transaction_id=77,
                amount_rub=Decimal("499.00"),
                description="GhostVPN: тест без e-mail",
                user_telegram_id=100500,
                email="bad-email",
            )

        inv = await provider.create_invoice(
            transaction_id=77,
            amount_rub=Decimal("499.00"),
            description="GhostVPN: подписка 3 мес",
            user_telegram_id=100500,
            email="  User@Example.COM ",
        )
        assert inv == InvoiceResult(
            external_id="pl-uuid-77",
            payment_url="https://pay.platega.io/pay/77",
        )
        assert await provider.check_payment_status("pl-uuid-77") is True
        assert await provider.check_payment_status("pl-pending") is False
    finally:
        await mock_client.aclose()

    post_method, post_url, post_headers, post_body = captured_requests[0]
    assert post_method == "POST"
    assert post_url == "https://app.platega.io/transaction/process"
    assert post_headers.get("x-merchantid") == "merchant-1"
    assert post_headers.get("x-secret") == "secret-1"
    assert post_body is not None
    assert post_body["paymentMethod"] == 2
    assert post_body["paymentDetails"] == {"amount": 499.0, "currency": "RUB"}
    assert post_body["email"] == "user@example.com"
    assert post_body["customer"] == {"email": "user@example.com"}
    assert post_body["payload"] == "77"
    assert post_body["return"].startswith("https://t.me/")
    assert post_body["failedUrl"].startswith("https://t.me/")

    monkeypatch.setattr(settings, "PLATEGA_MERCHANT_ID", "")
    monkeypatch.setattr(settings, "PLATEGA_SECRET_KEY", "")
    assert isinstance(get_rub_payment_provider(), FreeKassaProvider)

    monkeypatch.setattr(settings, "PLATEGA_MERCHANT_ID", "m_live")
    monkeypatch.setattr(settings, "PLATEGA_SECRET_KEY", "s_live")
    assert isinstance(get_rub_payment_provider(), PlategaProvider)


@pytest.mark.asyncio
async def test_platega_webhook_auth_idempotency_subscription_topup_and_extra_device(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy import select
    from app.db.models import Subscription, TransactionType
    from app.services.vpn import calculate_extra_device_price

    monkeypatch.setattr(settings, "XUI_INBOUND_ID", 1)
    monkeypatch.setattr(settings, "XUI_MOBILE_INBOUND_ID", None)
    monkeypatch.setattr(settings, "XUI_EXTRA_INBOUND_IDS", "")
    monkeypatch.setattr(settings, "PLATEGA_MERCHANT_ID", "pl_merch_test")
    monkeypatch.setattr(settings, "PLATEGA_SECRET_KEY", "pl_sec_test")

    from app.db.session import seed_initial_data

    repo = Repository(db_session)
    await seed_initial_data(db_session)
    plans = await repo.get_active_plans()
    plan_1m = plans[0]

    user, _ = await repo.get_or_create_user(
        telegram_id=881001,
        username="platega_buyer",
        full_name="Platega Buyer",
    )
    user.email = "platega.buyer@example.com"
    await db_session.commit()

    tx_sub = Transaction(
        user_id=user.id,
        plan_id=plan_1m.id,
        tx_type=TransactionType.SUBSCRIPTION,
        provider=PaymentProviderType.RUB_GATEWAY,
        external_id="pl-tx-sub-1",
        currency="RUB",
        amount_currency=plan_1m.price_rub,
        amount_rub=plan_1m.price_rub,
        balance_used_rub=Decimal("0.00"),
        status=TransactionStatus.PENDING,
    )
    tx_topup = Transaction(
        user_id=user.id,
        plan_id=None,
        tx_type=TransactionType.TOPUP,
        provider=PaymentProviderType.RUB_GATEWAY,
        external_id="pl-tx-topup-2",
        currency="RUB",
        amount_currency=Decimal("250.00"),
        amount_rub=Decimal("250.00"),
        balance_used_rub=Decimal("0.00"),
        status=TransactionStatus.PENDING,
    )
    tx_cancel = Transaction(
        user_id=user.id,
        plan_id=plan_1m.id,
        tx_type=TransactionType.SUBSCRIPTION,
        provider=PaymentProviderType.RUB_GATEWAY,
        external_id="pl-tx-cancel-3",
        currency="RUB",
        amount_currency=plan_1m.price_rub,
        amount_rub=plan_1m.price_rub,
        balance_used_rub=Decimal("0.00"),
        status=TransactionStatus.PENDING,
    )
    db_session.add_all([tx_sub, tx_topup, tx_cancel])
    await db_session.commit()
    for tx_item in (tx_sub, tx_topup, tx_cancel):
        await db_session.refresh(tx_item)

    mock_xui = AsyncMock(spec=XUIClient)
    mock_xui.add_client = AsyncMock(return_value="created")
    mock_xui.update_client = AsyncMock(return_value="updated")
    mock_bot = AsyncMock()
    mock_bot.send_message = AsyncMock()

    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db_session] = override_get_db
    headers_ok = {"X-MerchantId": "pl_merch_test", "X-Secret": "pl_sec_test"}
    transport = ASGITransport(app=app)
    try:
        with patch("app.services.vpn.XUIClient.from_server", return_value=mock_xui), \
             patch("app.services.vpn.VPNService._make_xui_client", return_value=mock_xui), \
             patch("app.web.app.bot", new=mock_bot):
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                # 1. Плохая авторизация -> 401
                resp_bad = await client.post(
                    "/webhooks/platega",
                    headers={"X-MerchantId": "wrong", "X-Secret": "bad"},
                    json={"id": tx_sub.external_id, "status": "CONFIRMED", "payload": str(tx_sub.id)},
                )
                assert resp_bad.status_code == 401

                # 2. Пустой ping от кабинета Platega при сохранении webhook URL -> 200
                resp_ping = await client.post("/webhooks/platega", headers=headers_ok, json={})
                assert resp_ping.status_code == 200

                # 3. Оплата подписки CONFIRMED + повторный вебхук (идемпотентность)
                sub_payload = {
                    "id": tx_sub.external_id,
                    "amount": float(tx_sub.amount_rub),
                    "currency": "RUB",
                    "status": "CONFIRMED",
                    "paymentMethod": 2,
                    "payload": str(tx_sub.id),
                }
                resp_sub_1 = await client.post("/webhooks/platega", headers=headers_ok, json=sub_payload)
                assert resp_sub_1.status_code == 200
                await db_session.refresh(tx_sub)
                assert tx_sub.status == TransactionStatus.COMPLETED

                sub_obj = (
                    await db_session.execute(
                        select(Subscription).where(Subscription.user_id == user.id)
                    )
                ).scalar_one_or_none()
                assert sub_obj is not None
                assert sub_obj.is_active is True
                first_expiry = sub_obj.expires_at

                resp_sub_2 = await client.post("/webhooks/platega", headers=headers_ok, json=sub_payload)
                assert resp_sub_2.status_code == 200
                await db_session.refresh(sub_obj)
                assert sub_obj.expires_at == first_expiry

                # 4. Пополнение баланса TOPUP + проверка отсутствия двойного зачисления
                topup_payload = {
                    "id": tx_topup.external_id,
                    "amount": 250.0,
                    "currency": "RUB",
                    "status": "CONFIRMED",
                    "paymentMethod": 2,
                    "payload": str(tx_topup.id),
                }
                resp_topup_1 = await client.post("/webhooks/platega", headers=headers_ok, json=topup_payload)
                assert resp_topup_1.status_code == 200
                await db_session.refresh(tx_topup)
                await db_session.refresh(user)
                assert tx_topup.status == TransactionStatus.COMPLETED
                assert user.balance_rub == Decimal("250.00")

                resp_topup_2 = await client.post("/webhooks/platega", headers=headers_ok, json=topup_payload)
                assert resp_topup_2.status_code == 200
                await db_session.refresh(user)
                assert user.balance_rub == Decimal("250.00")

                # 5. Покупка +1 слота устройства (EXTRA_DEVICE)
                extra_price = calculate_extra_device_price(sub_obj)
                tx_dev = Transaction(
                    user_id=user.id,
                    plan_id=sub_obj.current_plan_id,
                    tx_type=TransactionType.EXTRA_DEVICE,
                    provider=PaymentProviderType.RUB_GATEWAY,
                    external_id="pl-tx-dev-4",
                    currency="RUB",
                    amount_currency=extra_price,
                    amount_rub=extra_price,
                    balance_used_rub=Decimal("0.00"),
                    extra_devices_qty=1,
                    status=TransactionStatus.PENDING,
                )
                db_session.add(tx_dev)
                await db_session.commit()
                await db_session.refresh(tx_dev)

                resp_dev = await client.post(
                    "/webhooks/platega",
                    headers=headers_ok,
                    json={
                        "id": tx_dev.external_id,
                        "amount": float(extra_price),
                        "currency": "RUB",
                        "status": "CONFIRMED",
                        "paymentMethod": 2,
                        "payload": str(tx_dev.id),
                    },
                )
                assert resp_dev.status_code == 200
                await db_session.refresh(tx_dev)
                await db_session.refresh(sub_obj)
                assert tx_dev.status == TransactionStatus.COMPLETED
                assert sub_obj.extra_devices == 1
                assert sub_obj.limit_ip == settings.DEFAULT_LIMIT_IP + 1

                # 6. Отмена CANCELED
                resp_cancel = await client.post(
                    "/webhooks/platega",
                    headers=headers_ok,
                    json={
                        "id": tx_cancel.external_id,
                        "amount": float(tx_cancel.amount_rub),
                        "currency": "RUB",
                        "status": "CANCELED",
                        "paymentMethod": 2,
                        "payload": str(tx_cancel.id),
                    },
                )
                assert resp_cancel.status_code == 200
                await db_session.refresh(tx_cancel)
                assert tx_cancel.status == TransactionStatus.CANCELED
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_bot_email_collection_fsm_and_reuse_for_platega(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    from app.bot.handlers.billing import cb_pay_change_email, cb_pay_create, msg_payment_email
    from app.bot.states import UserPaymentEmailState
    from app.services.payments.base import InvoiceResult

    monkeypatch.setattr(settings, "PLATEGA_MERCHANT_ID", "pl_fsm_merch")
    monkeypatch.setattr(settings, "PLATEGA_SECRET_KEY", "pl_fsm_sec")

    from app.db.session import seed_initial_data

    repo = Repository(db_session)
    await seed_initial_data(db_session)
    plans = await repo.get_active_plans()
    plan = plans[0]

    user, _ = await repo.get_or_create_user(
        telegram_id=881002,
        username="fsm_email_user",
        full_name="FSM Email User",
    )
    assert user.email is None

    storage = MemoryStorage()
    fsm_ctx = FSMContext(
        storage=storage,
        key=StorageKey(bot_id=1, chat_id=user.telegram_id, user_id=user.telegram_id),
    )

    mock_bot = AsyncMock()
    cb_pay = MagicMock()
    cb_pay.data = f"pay:create:RUB_GATEWAY:{plan.id}:0"
    cb_pay.from_user = MagicMock(id=user.telegram_id)
    cb_pay.answer = AsyncMock()
    cb_pay.message = MagicMock()

    mock_banner = AsyncMock()
    mock_create_inv = AsyncMock(
        side_effect=[
            InvoiceResult(external_id="pl-fsm-1", payment_url="https://pay.platega.io/fsm-1"),
            InvoiceResult(external_id="pl-fsm-2", payment_url="https://pay.platega.io/fsm-2"),
        ]
    )

    with patch("app.bot.handlers.billing.send_or_edit_banner", new=mock_banner), \
         patch("app.services.payments.platega.PlategaProvider.create_invoice", new=mock_create_inv):
        # 1. Без e-mail бот переводит в FSM waiting_for_email, не создавая лишнюю транзакцию
        await cb_pay_create(cb_pay, mock_bot, db_session, repo, user, state=fsm_ctx)
        assert await fsm_ctx.get_state() == UserPaymentEmailState.waiting_for_email.state
        assert mock_create_inv.await_count == 0

        # 2. Некорректный e-mail отклоняется без сохранения и с сохранением состояния FSM
        bad_msg = MagicMock()
        bad_msg.text = "not-an-email"
        bad_msg.answer = AsyncMock()
        await msg_payment_email(bad_msg, fsm_ctx, db_session, repo, user)
        assert user.email is None
        assert await fsm_ctx.get_state() == UserPaymentEmailState.waiting_for_email.state
        bad_msg.answer.assert_awaited_once()

        # 3. Корректный e-mail сохраняется, сбрасывает FSM и сразу создаёт счёт Platega
        ok_msg = MagicMock()
        ok_msg.text = "  Client.Test@Example.ORG "
        ok_msg.answer = AsyncMock()
        await msg_payment_email(ok_msg, fsm_ctx, db_session, repo, user)
        await db_session.refresh(user)
        assert user.email == "client.test@example.org"
        assert await fsm_ctx.get_state() is None
        assert mock_create_inv.await_count == 1
        assert mock_create_inv.await_args_list[0].kwargs["email"] == "client.test@example.org"

        # 4. Повторная покупка не запрашивает e-mail заново и сразу создаёт второй счёт
        await cb_pay_create(cb_pay, mock_bot, db_session, repo, user, state=fsm_ctx)
        assert await fsm_ctx.get_state() is None
        assert mock_create_inv.await_count == 2
        assert mock_create_inv.await_args_list[1].kwargs["email"] == "client.test@example.org"

        # 5. Смена e-mail через pay:change_email:plan:{plan_id}:0 обновляет сохранённый адрес
        cb_chg = MagicMock()
        cb_chg.data = f"pay:change_email:plan:{plan.id}:0"
        cb_chg.answer = AsyncMock()
        cb_chg.message = MagicMock()
        await cb_pay_change_email(cb_chg, fsm_ctx, repo, user)
        assert await fsm_ctx.get_state() == UserPaymentEmailState.waiting_for_email.state

        new_msg = MagicMock()
        new_msg.text = "updated.user@mail.ru"
        new_msg.answer = AsyncMock()
        await msg_payment_email(new_msg, fsm_ctx, db_session, repo, user)
        await db_session.refresh(user)
        assert user.email == "updated.user@mail.ru"
        assert await fsm_ctx.get_state() is None


