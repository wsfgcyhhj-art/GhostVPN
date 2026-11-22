from __future__ import annotations

from decimal import Decimal

import httpx

from app.core.config import settings
from app.core.security import is_valid_email, normalize_email
from app.services.payments.base import BasePaymentProvider, InvoiceResult


class PlategaError(Exception):
    """Ошибка взаимодействия с API платёжного шлюза Platega."""


class PlategaProvider(BasePaymentProvider):
    """
    Платёжный провайдер Platega (СБП QR и карты РФ).
    Создаёт транзакции через POST https://app.platega.io/transaction/process
    с передачей X-MerchantId, X-Secret и обязательного e-mail плательщика.
    """

    def __init__(
        self,
        merchant_id: str | None = None,
        secret_key: str | None = None,
        api_url: str | None = None,
        payment_method: int | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.merchant_id = (
            merchant_id if merchant_id is not None else settings.PLATEGA_MERCHANT_ID
        ).strip()
        self.secret_key = (
            secret_key if secret_key is not None else settings.PLATEGA_SECRET_KEY
        ).strip()
        self.api_url = (api_url or settings.PLATEGA_API_URL).rstrip("/")
        self.payment_method = (
            payment_method if payment_method is not None else settings.PLATEGA_PAYMENT_METHOD
        )
        self._http_client = http_client

    async def create_invoice(
        self,
        *,
        transaction_id: int,
        amount_rub: Decimal,
        description: str,
        user_telegram_id: int,
        email: str | None = None,
        payment_method: int | None = None,
    ) -> InvoiceResult:
        if not self.merchant_id or not self.secret_key:
            raise PlategaError("Учётные данные PLATEGA_MERCHANT_ID / PLATEGA_SECRET_KEY не заданы.")
        if not is_valid_email(email):
            raise PlategaError("Для оплаты через Platega требуется корректный e-mail плательщика.")

        clean_email = normalize_email(email or "")
        bot_username = (settings.BOT_USERNAME or "Ghost_Face_VPN_bot").lstrip("@")
        bot_link = f"https://t.me/{bot_username}"
        amount_dec = Decimal(str(amount_rub)).quantize(Decimal("0.01"))

        body = {
            "paymentMethod": payment_method if payment_method is not None else self.payment_method,
            "paymentDetails": {
                "amount": float(amount_dec),
                "currency": "RUB",
            },
            "description": description,
            "return": bot_link,
            "failedUrl": bot_link,
            "payload": str(transaction_id),
            "email": clean_email,
            "customer": {"email": clean_email},
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-MerchantId": self.merchant_id,
            "X-Secret": self.secret_key,
        }

        owns_client = self._http_client is None
        client = self._http_client or httpx.AsyncClient(timeout=12.0)
        try:
            resp = await client.post(
                f"{self.api_url}/transaction/process",
                json=body,
                headers=headers,
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            raise PlategaError(f"Ошибка создания платежа Platega: {exc}") from exc
        finally:
            if owns_client:
                await client.aclose()

        if not isinstance(data, dict):
            raise PlategaError(f"Некорректный ответ Platega: {data}")

        pay_url = data.get("redirect") or data.get("url") or data.get("paymentUrl")
        if not pay_url:
            raise PlategaError(f"Platega не вернул ссылку на оплату: {data}")

        ext_id = str(data.get("transactionId") or data.get("id") or f"platega_{transaction_id}")
        return InvoiceResult(external_id=ext_id, payment_url=str(pay_url))

    async def check_payment_status(self, external_id: str) -> bool:
        if not self.merchant_id or not self.secret_key or not external_id:
            return False

        headers = {
            "Accept": "application/json",
            "X-MerchantId": self.merchant_id,
            "X-Secret": self.secret_key,
        }
        owns_client = self._http_client is None
        client = self._http_client or httpx.AsyncClient(timeout=10.0)
        try:
            resp = await client.get(
                f"{self.api_url}/transaction/{external_id}",
                headers=headers,
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception:
            return False
        finally:
            if owns_client:
                await client.aclose()

        if not isinstance(data, dict):
            return False
        return str(data.get("status", "")).strip().upper() == "CONFIRMED"
