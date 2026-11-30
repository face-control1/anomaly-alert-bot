"""
Оплата через ЮKassa (карты + СБП).

Env:
  YUKASSA_SHOP_ID         — ShopID магазина
  YUKASSA_SECRET          — секретный ключ API
  YUKASSA_RECEIPT_EMAIL   — email для чека 54-ФЗ (если подключена касса)
  YUKASSA_VAT_CODE        — код НДС в чеке, по умолчанию 1 (без НДС)
"""
from __future__ import annotations

import base64
import json
import logging
import os
import uuid
from typing import Optional
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from database.db import (
    activate_paid,
    get_ruble_plans,
    record_payment,
    upsert_user,
)

logger = logging.getLogger(__name__)

YUKASSA_SHOP_ID: str = os.getenv("YUKASSA_SHOP_ID", "").strip()
YUKASSA_SECRET: str = os.getenv("YUKASSA_SECRET", "").strip()
YUKASSA_RECEIPT_EMAIL: str = os.getenv("YUKASSA_RECEIPT_EMAIL", "").strip()
YUKASSA_VAT_CODE: int = int(os.getenv("YUKASSA_VAT_CODE", "1") or "1")
YUKASSA_AVAILABLE = bool(YUKASSA_SHOP_ID and YUKASSA_SECRET)

API_BASE = "https://api.yookassa.ru/v3"


def plan_months(plan: dict) -> int:
    days = int(plan.get("days") or 30)
    return max(1, round(days / 30))


def find_plan(plan_key: str) -> Optional[dict]:
    return next((item for item in get_ruble_plans() if item["key"] == plan_key), None)


def _auth_header() -> str:
    token = base64.b64encode(f"{YUKASSA_SHOP_ID}:{YUKASSA_SECRET}".encode()).decode()
    return f"Basic {token}"


def _api_headers(*, idempotent: bool = False) -> dict:
    headers = {
        "Authorization": _auth_header(),
        "Content-Type": "application/json",
    }
    if idempotent:
        headers["Idempotence-Key"] = str(uuid.uuid4())
    return headers


def _receipt(plan: dict) -> Optional[dict]:
    if not YUKASSA_RECEIPT_EMAIL:
        return None
    amount = f"{int(plan['price'])}.00"
    return {
        "customer": {"email": YUKASSA_RECEIPT_EMAIL},
        "items": [{
            "description": f"Подписка MOEX HELP, {plan['label']}"[:128],
            "quantity": "1.00",
            "amount": {"value": amount, "currency": "RUB"},
            "vat_code": YUKASSA_VAT_CODE,
            "payment_subject": "service",
            "payment_mode": "full_payment",
        }],
    }


async def create_payment(user_id: int, plan_key: str, return_url: str) -> Optional[dict]:
    """Создаёт платёж в ЮKassa, возвращает payment_id и confirmation_url."""
    if not YUKASSA_AVAILABLE:
        logger.error("ЮKassa не настроена (YUKASSA_SHOP_ID/YUKASSA_SECRET)")
        return None

    plan = find_plan(plan_key)
    if not plan:
        return None

    import aiohttp

    payload = {
        "amount": {"value": f"{int(plan['price'])}.00", "currency": "RUB"},
        "confirmation": {"type": "redirect", "return_url": return_url},
        "capture": True,
        "description": f"MOEX HELP {plan['label']} #{user_id}"[:128],
        "metadata": {
            "user_id": str(user_id),
            "plan": plan_key,
            "months": str(plan_months(plan)),
        },
    }
    receipt = _receipt(plan)
    if receipt:
        payload["receipt"] = receipt

    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                f"{API_BASE}/payments",
                json=payload,
                headers=_api_headers(idempotent=True),
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                data = await resp.json()
                if resp.status in (200, 201):
                    return {
                        "payment_id": data["id"],
                        "confirmation_url": data.get("confirmation", {}).get("confirmation_url", ""),
                    }
                logger.error("ЮKassa create_payment error %d: %s", resp.status, data)
    except Exception:
        logger.exception("ЮKassa create_payment failed")
    return None


def fetch_payment(payment_id: str) -> Optional[dict]:
    if not YUKASSA_AVAILABLE or not payment_id:
        return None
    req = Request(
        f"{API_BASE}/payments/{payment_id}",
        headers=_api_headers(),
        method="GET",
    )
    try:
        with urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError) as exc:
        logger.error("ЮKassa fetch_payment failed: %s", exc)
        return None


def apply_succeeded_payment(payment: dict) -> Optional[dict]:
    """Активирует подписку по подтверждённому платежу. Идемпотентно."""
    if payment.get("status") != "succeeded" or not payment.get("paid"):
        return None

    metadata = payment.get("metadata") or {}
    user_id_raw = metadata.get("user_id")
    plan_key = metadata.get("plan")
    if not user_id_raw or not plan_key:
        logger.warning("ЮKassa payment %s без metadata", payment.get("id"))
        return None

    user_id = int(user_id_raw)
    plan = find_plan(plan_key)
    if not plan:
        logger.error("ЮKassa неизвестный тариф %s", plan_key)
        return None

    months = int(metadata.get("months") or plan_months(plan))
    amount = int(float((payment.get("amount") or {}).get("value") or plan["price"]))
    payment_id = str(payment["id"])
    is_new = record_payment(user_id, payment_id, amount, "RUB", user_id)
    if is_new:
        upsert_user(user_id)
        activate_paid(user_id, months)
        logger.info("ЮKassa подписка: user_id=%s plan=%s months=%s", user_id, plan_key, months)
    else:
        logger.info("ЮKassa повторное уведомление проигнорировано: %s", payment_id)

    return {
        "user_id": user_id,
        "plan": plan,
        "months": months,
        "amount": amount,
        "is_new": is_new,
        "payment_id": payment_id,
    }


def process_webhook_body(body: bytes) -> Optional[dict]:
    try:
        event = json.loads(body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        logger.warning("ЮKassa webhook: невалидный JSON")
        return None

    if event.get("event") != "payment.succeeded":
        return None

    payment_id = str((event.get("object") or {}).get("id") or "")
    payment = fetch_payment(payment_id)
    if not payment:
        payment = event.get("object") if isinstance(event.get("object"), dict) else None
    if not payment:
        return None
    return apply_succeeded_payment(payment)
