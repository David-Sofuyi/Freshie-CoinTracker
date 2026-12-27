"""FastAPI app: REST + WebSocket under /api, with Django mounted at "/"."""
import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from decimal import Decimal, InvalidOperation
import json
import logging
import os
import secrets
import uuid

from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth.hashers import check_password, make_password
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.db import IntegrityError, OperationalError
from django.db.models import Q, Sum
from django.utils import timezone
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

log = logging.getLogger("api")

from market.models import (
    ApiToken,
    CoinTransaction,
    Holding,
    PasswordResetCode,
    PaystackDedicatedAccount,
    PriceAlert,
    PriceSnapshot,
    UserProfile,
    WalletAccount,
    WalletLedgerEntry,
    WalletTransaction,
    WatchlistItem,
)

from . import payments, schemas
from .deps import current_admin_user, current_user
from .poller import hub, poll_forever
from .portfolio import valuate
from .price_client import PriceUnavailable, price_client
from .wallet import (
    approve_deposit,
    balance as wallet_balance,
    buy_coin,
    fail_deposit,
    finalize_withdrawal,
    get_wallet,
    make_receive_address,
    post_deposit,
    reject_deposit,
    reserve_withdrawal,
    resolve_recipient_user,
    reverse_withdrawal,
    sell_coin,
    submit_bank_transfer_deposit,
    transfer_between_users,
    transfer_coin_between_users,
)

router = APIRouter(prefix="/api")


@router.get("/coins", tags=["prices"])
async def coin_markets(
    page: int = Query(1, ge=1),
    per_page: int = Query(100, ge=1, le=250),
    q: str = Query(default="", max_length=100),
    vs: str | None = None,
):
    """Browse all CoinGecko-listed coins in live, paginated market-cap order, or search by name/symbol."""
    try:
        if q.strip():
            return await price_client.search_markets(q, vs)
        return await price_client.get_market_page(page, per_page, vs)
    except PriceUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, f"CoinGecko unavailable: {exc}")


@router.get("/health")
async def health():
    return {"status": "ok"}


# ---------- Live prices ----------
@router.get("/prices", response_model=list[schemas.Price], tags=["prices"])
async def prices(
    ids: str = Query(default="", description="Comma separated CoinGecko ids, e.g. bitcoin,ethereum"),
    vs: str = Query(default=None, description="Quote currency, e.g. usd, eur, ngn"),
):
    coin_ids = [i for i in ids.split(",") if i.strip()] or settings.DEFAULT_COINS
    try:
        data = await price_client.get_prices(coin_ids, vs)
    except PriceUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, f"Price provider unavailable: {exc}")
    return list(data.values())


@router.get("/prices/{coin_id}", response_model=schemas.Price, tags=["prices"])
async def price(coin_id: str, vs: str | None = None):
    try:
        data = await price_client.get_prices([coin_id], vs)
    except PriceUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, f"Price provider unavailable: {exc}")
    if coin_id.lower() not in data:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown coin id")
    return data[coin_id.lower()]


@router.get("/prices/{coin_id}/history", response_model=list[schemas.SnapshotOut], tags=["prices"])
async def history(coin_id: str, limit: int = Query(100, ge=1, le=1000)):
    qs = PriceSnapshot.objects.filter(coin_id=coin_id.lower()).order_by("-captured_at")[:limit]
    return [s async for s in qs]


@router.websocket("/ws/prices")
async def ws_prices(ws: WebSocket):
    await ws.accept()
    hub.clients.add(ws)
    try:
        if hub.latest:
            await ws.send_json({"type": "prices", "data": list(hub.latest.values())})
        while True:
            await ws.receive_text()  # keep the connection open; ignore client messages
    except WebSocketDisconnect:
        pass
    finally:
        hub.clients.discard(ws)


# ---------- Auth ----------
@router.post("/auth/register", response_model=schemas.TokenOut, status_code=201, tags=["auth"])
async def register(body: schemas.RegisterIn):
    User = get_user_model()
    username = body.username.strip()
    email = (body.email or "").strip()
    if len(username) < 3:
        raise HTTPException(422, "Username must be at least 3 characters.")
    if " " in username:
        raise HTTPException(422, "Username cannot contain spaces.")
    if await User.objects.filter(username__iexact=username).aexists():
        raise HTTPException(status.HTTP_409_CONFLICT, "Username already taken.")
    if not email or "@" not in email or "." not in email.split("@")[-1]:
        raise HTTPException(422, "A valid email address is required.")
    if await User.objects.filter(email__iexact=email).aexists():
        raise HTTPException(status.HTTP_409_CONFLICT, "Email address already registered.")

    def _create():
        user = User(username=username, email=email)
        validate_password(body.password, user)  # Django's configured password rules
        user.set_password(body.password)
        user.save()
        get_wallet(user, "NGN")
        get_wallet(user, "USD")
        UserProfile.objects.get_or_create(user=user)
        return user

    try:
        user = await sync_to_async(_create, thread_sensitive=True)()
    except ValidationError as exc:
        raise HTTPException(422, " ".join(exc.messages))
    except IntegrityError:
        raise HTTPException(status.HTTP_409_CONFLICT, "Username or email is already registered.")
    token, _ = await ApiToken.objects.aget_or_create(user=user)
    email_sent = False
    try:
        await sync_to_async(send_mail)(
            "Welcome to Freshie CoinTracker!",
            (
                f"Hello {user.username},\n\n"
                "Welcome to Freshie CoinTracker! Your account has been created successfully.\n"
                "You can now fund your NGN or USD wallet via Paystack or Bank Transfer, "
                "buy and sell cryptocurrencies, track your portfolio, and send coins to other users.\n\n"
                "If you did not create this account, please contact Freshie CoinTracker support immediately."
            ),
            settings.DEFAULT_FROM_EMAIL,
            [user.email],
            fail_silently=False,
        )
        email_sent = True
    except Exception:
        email_sent = False
    return {
        "token": token.key,
        "username": user.username,
        "is_staff": user.is_staff,
        "is_superuser": user.is_superuser,
        "email_notification_sent": email_sent,
    }


@router.post("/auth/password/forgot", status_code=202, tags=["auth"])
async def request_password_reset(body: schemas.PasswordResetRequestIn):
    """Send a short-lived 6-digit reset code to the user's email without leaking account existence."""
    User = get_user_model()
    user = await User.objects.filter(email__iexact=body.email.strip()).afirst()
    if user and user.is_active:
        recent = await PasswordResetCode.objects.filter(
            user=user, created_at__gt=timezone.now() - timedelta(seconds=30)
        ).aexists()
        if recent:
            return {"message": "If an account exists for that email, a 6-digit reset code has been sent."}
        code = f"{secrets.randbelow(1_000_000):06d}"
        await PasswordResetCode.objects.filter(user=user, used_at__isnull=True).aupdate(used_at=timezone.now())
        await PasswordResetCode.objects.acreate(
            user=user,
            code_hash=make_password(code),
            expires_at=timezone.now() + timedelta(minutes=settings.PASSWORD_RESET_CODE_MINUTES),
        )
        try:
            await sync_to_async(send_mail)(
                "Your Freshie CoinTracker Password Reset Code",
                (
                    f"Hello {user.username},\n\n"
                    f"Your Freshie CoinTracker password reset code is: {code}\n\n"
                    f"This code expires in {settings.PASSWORD_RESET_CODE_MINUTES} minutes. "
                    "If you did not request a password reset, you can safely ignore this email."
                ),
                settings.DEFAULT_FROM_EMAIL,
                [user.email],
                fail_silently=False,
            )
        except Exception:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Unable to send reset email right now. Check SMTP configuration and try again.",
            )
    return {"message": "If an account exists for that email, a 6-digit reset code has been sent."}


@router.post("/auth/password/reset", status_code=200, tags=["auth"])
async def reset_password(body: schemas.PasswordResetConfirmIn):
    User = get_user_model()
    user = await User.objects.filter(email__iexact=body.email.strip()).afirst()
    if not user:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid or expired reset code")
    reset = await PasswordResetCode.objects.filter(
        user=user, used_at__isnull=True, expires_at__gt=timezone.now(), attempts__lt=5
    ).afirst()
    if not reset:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid or expired reset code")
    if not check_password(body.code, reset.code_hash):
        reset.attempts += 1
        await reset.asave(update_fields=["attempts"])
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid or expired reset code")
    try:
        await sync_to_async(validate_password)(body.new_password, user)
    except ValidationError as exc:
        raise HTTPException(422, " ".join(exc.messages))

    def _finish_reset():
        user.set_password(body.new_password)
        user.save(update_fields=["password"])
        reset.used_at = timezone.now()
        reset.save(update_fields=["used_at"])
        ApiToken.objects.filter(user=user).delete()

    await sync_to_async(_finish_reset, thread_sensitive=True)()
    return {"message": "Password reset successful. Please sign in with your new password."}


@router.post("/auth/token", response_model=schemas.TokenOut, tags=["auth"])
async def login(body: schemas.LoginIn):
    user = await sync_to_async(authenticate)(username=body.username, password=body.password)
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid credentials")
    token, _ = await ApiToken.objects.aget_or_create(user=user)
    return {
        "token": token.key,
        "username": user.username,
        "is_staff": user.is_staff,
        "is_superuser": user.is_superuser,
    }


@router.get("/auth/me", response_model=schemas.UserOut, tags=["auth"])
async def me(user=Depends(current_user)):
    return {
        "id": user.id,
        "username": user.username,
        "email": user.email,
        "receive_address": make_receive_address(user),
        "is_staff": user.is_staff,
        "is_superuser": user.is_superuser,
    }


@router.get("/users/lookup", tags=["auth"])
async def lookup_recipient(q: str = Query(min_length=2, max_length=254), user=Depends(current_user)):
    """Verify a recipient username, email, or Freshie receive address before sending coin or fiat."""
    found = await sync_to_async(resolve_recipient_user, thread_sensitive=True)(q)
    if not found:
        raise HTTPException(404, "No Freshie CoinTracker account matches that username, email, or receive address.")
    if found.pk == user.pk:
        raise HTTPException(400, "You cannot send funds or coins to your own account.")
    if not found.is_active:
        raise HTTPException(400, "This recipient account is currently suspended.")
    return {
        "username": found.username,
        "receive_address": make_receive_address(found),
        "full_name": f"{found.first_name} {found.last_name}".strip(),
    }


# ---------- Watchlist ----------
@router.get("/watchlist", response_model=list[schemas.WatchlistOut], tags=["watchlist"])
async def get_watchlist(user=Depends(current_user)):
    return [{"coin_id": w.coin_id} async for w in WatchlistItem.objects.filter(user=user)]


@router.post("/watchlist", response_model=schemas.WatchlistOut, status_code=201, tags=["watchlist"])
async def add_watchlist(body: schemas.WatchlistIn, user=Depends(current_user)):
    coin_id = body.coin_id.lower()
    try:
        known = await price_client.get_prices([coin_id])
    except PriceUnavailable:
        known = {coin_id: {}}  # provider down: accept, it will be validated on next poll
    if coin_id not in known:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown coin id")
    await WatchlistItem.objects.aget_or_create(user=user, coin_id=coin_id)
    return {"coin_id": coin_id}


@router.delete("/watchlist/{coin_id}", status_code=204, tags=["watchlist"])
async def remove_watchlist(coin_id: str, user=Depends(current_user)):
    await WatchlistItem.objects.filter(user=user, coin_id=coin_id.lower()).adelete()


# ---------- Alerts ----------
@router.get("/alerts", response_model=list[schemas.AlertOut], tags=["alerts"])
async def list_alerts(user=Depends(current_user)):
    return [a async for a in PriceAlert.objects.filter(user=user)]


@router.post("/alerts", response_model=schemas.AlertOut, status_code=201, tags=["alerts"])
async def create_alert(body: schemas.AlertIn, user=Depends(current_user)):
    return await PriceAlert.objects.acreate(
        user=user,
        coin_id=body.coin_id.lower(),
        vs_currency=body.vs_currency.lower(),
        direction=body.direction,
        target_price=body.target_price,
    )


@router.delete("/alerts/{alert_id}", status_code=204, tags=["alerts"])
async def delete_alert(alert_id: int, user=Depends(current_user)):
    deleted, _ = await PriceAlert.objects.filter(pk=alert_id, user=user).adelete()
    if not deleted:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Alert not found")


# ---------- Portfolio ----------
@router.get("/portfolio", response_model=schemas.PortfolioOut, tags=["portfolio"])
async def get_portfolio(user=Depends(current_user)):
    holdings = [h async for h in Holding.objects.filter(user=user)]
    prices_map = {}
    if holdings:
        try:
            prices_map = await price_client.get_prices([h.coin_id for h in holdings], "usd")
        except PriceUnavailable:
            prices_map = {}
    return valuate(holdings, prices_map, settings.DEFAULT_VS_CURRENCY)


@router.put("/portfolio", response_model=schemas.HoldingOut, tags=["portfolio"])
async def upsert_holding(body: schemas.HoldingIn, user=Depends(current_user)):
    """Create or replace your position in a coin."""
    holding, _ = await Holding.objects.aupdate_or_create(
        user=user,
        coin_id=body.coin_id.lower(),
        defaults={"amount": body.amount, "avg_buy_price": body.avg_buy_price},
    )
    return holding


@router.delete("/portfolio/{coin_id}", status_code=204, tags=["portfolio"])
async def delete_holding(coin_id: str, user=Depends(current_user)):
    deleted, _ = await Holding.objects.filter(user=user, coin_id=coin_id.lower()).adelete()
    if not deleted:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Holding not found")


# ---------- User profile ----------
@router.get("/profile", tags=["profile"])
async def get_profile(user=Depends(current_user)):
    profile, _ = await UserProfile.objects.aget_or_create(user=user)
    return {
        "username": user.username,
        "email": user.email,
        "first_name": user.first_name,
        "surname": user.last_name,
        "phone_number": profile.phone_number,
        "gender": profile.gender,
    }


@router.put("/profile", tags=["profile"])
async def update_profile(request: Request, user=Depends(current_user)):
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "A valid JSON body is required")
    first_name = str(body.get("first_name", "")).strip()
    surname = str(body.get("surname", "")).strip()
    phone_number = str(body.get("phone_number", "")).strip()
    gender = str(body.get("gender", "")).strip()
    allowed_genders = {"", "male", "female", "other", "prefer_not_to_say"}
    if len(first_name) > 150 or len(surname) > 150:
        raise HTTPException(422, "Names must be 150 characters or fewer")
    if len(phone_number) > 30:
        raise HTTPException(422, "Phone number must be 30 characters or fewer")
    if gender not in allowed_genders:
        raise HTTPException(422, "Select a valid gender option")

    def _save():
        user.first_name = first_name
        user.last_name = surname
        user.save(update_fields=["first_name", "last_name"])
        profile, _ = UserProfile.objects.get_or_create(user=user)
        profile.phone_number = phone_number
        profile.gender = gender
        profile.save(update_fields=["phone_number", "gender", "updated_at"])
        return profile

    profile = await sync_to_async(_save, thread_sensitive=True)()
    return {
        "message": "Profile updated successfully",
        "first_name": user.first_name,
        "surname": user.last_name,
        "phone_number": profile.phone_number,
        "gender": profile.gender,
    }


# ---------- Wallets & Funding (Paystack + Bank Transfer) ----------
def _paystack_live_ready() -> bool:
    return bool(os.getenv("PAYSTACK_SECRET_KEY")) and os.getenv("PAYMENTS_ENABLED", "0") == "1"


def _paystack_sandbox_enabled() -> bool:
    return bool(getattr(settings, "PAYSTACK_DEMO_MODE", settings.DEBUG))


@router.get("/wallets/funding-options", tags=["wallets"])
async def wallet_funding_options(user=Depends(current_user)):
    return {
        "paystack": {
            "mode": "live" if _paystack_live_ready() else ("sandbox" if _paystack_sandbox_enabled() else "disabled"),
            "public_key": os.getenv("PAYSTACK_PUBLIC_KEY", ""),
            "currencies": ["NGN"] if _paystack_live_ready() else ["NGN", "USD"],
        },
        "bank_transfer": {
            "enabled": True,
            "bank_name": settings.BANK_TRANSFER_BANK_NAME,
            "account_number": settings.BANK_TRANSFER_ACCOUNT_NUMBER,
            "account_name": settings.BANK_TRANSFER_ACCOUNT_NAME,
            "currencies": ["NGN", "USD"],
            "note": "Transfer to the account above and submit your transfer reference. Admin will verify and credit your wallet.",
        },
    }


@router.get("/wallets", tags=["wallets"])
async def wallets(user=Depends(current_user)):
    def _read():
        output = []
        for currency in ("NGN", "USD"):
            wallet = get_wallet(user, currency)
            output.append({"currency": currency, "balance": str(wallet_balance(wallet))})
        return output

    return await sync_to_async(_read, thread_sensitive=True)()


@router.get("/wallets/transactions", tags=["wallets"])
async def wallet_transactions(user=Depends(current_user), limit: int = Query(50, ge=1, le=200)):
    rows = (
        WalletTransaction.objects.filter(Q(user=user) | Q(entries__user=user))
        .distinct()
        .order_by("-created_at")[:limit]
    )
    return [
        {
            "reference": x.reference,
            "type": x.transaction_type,
            "currency": x.currency,
            "amount": str(x.amount),
            "status": x.status,
            "provider": x.provider,
            "description": x.description,
            "created_at": x.created_at.isoformat(),
        }
        async for x in rows
    ]


@router.post("/wallets/deposit", status_code=201, tags=["wallets"])
async def initiate_wallet_deposit(body: schemas.WalletDepositIn, request: Request, user=Depends(current_user)):
    """Initiate a Paystack deposit (live Paystack checkout when configured, or interactive sandbox mode in dev)."""
    reference = "CTD-" + uuid.uuid4().hex[:18].upper()

    if _paystack_live_ready():
        if body.currency != "NGN":
            raise HTTPException(400, "Live Paystack checkout supports NGN deposits. Use Bank Transfer for USD.")
        tx = await WalletTransaction.objects.acreate(
            user=user,
            transaction_type="deposit",
            currency="NGN",
            amount=body.amount,
            reference=reference,
            status="pending",
            provider="paystack",
            description="Awaiting Paystack payment",
        )
        callback_url = str(request.base_url).rstrip("/") + f"/?paystack_ref={reference}"
        try:
            data = await sync_to_async(payments.request)(
                "POST",
                "/transaction/initialize",
                json={
                    "email": user.email or f"{user.username}@freshiecointracker.local",
                    "amount": int(body.amount * 100),
                    "currency": "NGN",
                    "reference": reference,
                    "callback_url": callback_url,
                    "metadata": {"user_id": user.pk, "wallet_transaction": reference},
                },
            )
        except Exception as exc:
            raise HTTPException(502, f"Could not initialize Paystack payment (ref {reference}): {exc}")
        tx.provider_reference = reference
        tx.metadata = {"authorization_url": data.get("authorization_url"), "access_code": data.get("access_code")}
        await tx.asave(update_fields=["provider_reference", "metadata", "updated_at"])
        return {
            "mode": "live",
            "reference": reference,
            "currency": "NGN",
            "amount": str(body.amount),
            "authorization_url": data.get("authorization_url"),
            "access_code": data.get("access_code"),
        }

    if _paystack_sandbox_enabled():
        await WalletTransaction.objects.acreate(
            user=user,
            transaction_type="deposit",
            currency=body.currency,
            amount=body.amount,
            reference=reference,
            status="pending",
            provider="paystack_sandbox",
            provider_reference=reference,
            description="Pending Paystack sandbox checkout",
            metadata={"mode": "sandbox"},
        )
        return {
            "mode": "sandbox",
            "reference": reference,
            "currency": body.currency,
            "amount": str(body.amount),
            "authorization_url": None,
            "message": "Paystack Sandbox checkout initialized. Complete payment in the checkout modal.",
        }

    raise HTTPException(503, "Paystack payments are not configured yet. Please use Bank Transfer.")


@router.post("/wallets/deposit/verify/{reference}", tags=["wallets"])
async def verify_wallet_deposit(reference: str, user=Depends(current_user)):
    """Verify a Paystack deposit (live API or sandbox) and credit the user's wallet."""
    tx = await WalletTransaction.objects.filter(
        reference=reference, user=user, transaction_type="deposit"
    ).afirst()
    if not tx:
        raise HTTPException(404, "Deposit reference not found")
    if tx.status == "success":
        return {"reference": tx.reference, "status": "success", "credited": False, "amount": str(tx.amount), "currency": tx.currency}

    if tx.provider == "paystack_sandbox" and _paystack_sandbox_enabled():
        tx, credited = await sync_to_async(post_deposit, thread_sensitive=True)(
            user, tx.currency, tx.amount, tx.reference, "paystack_sandbox", tx.reference, "Paystack Sandbox deposit confirmed"
        )
        return {"reference": tx.reference, "status": tx.status, "credited": credited, "amount": str(tx.amount), "currency": tx.currency}

    if tx.provider == "paystack" and _paystack_live_ready():
        try:
            verified = await sync_to_async(payments.request)("GET", f"/transaction/verify/{reference}")
        except Exception as exc:
            raise HTTPException(502, f"Paystack verification failed: {exc}")
        if verified.get("status") != "success" or verified.get("currency") != tx.currency:
            raise HTTPException(400, f"Payment is not completed yet (status: {verified.get('status')})")
        if int(verified.get("amount", 0)) != int(tx.amount * 100):
            raise HTTPException(400, "Verified payment amount does not match deposit request")
        tx, credited = await sync_to_async(post_deposit, thread_sensitive=True)(
            user, tx.currency, tx.amount, tx.reference, "paystack", reference, "Paystack payment verified"
        )
        return {"reference": tx.reference, "status": tx.status, "credited": credited, "amount": str(tx.amount), "currency": tx.currency}

    raise HTTPException(400, "This deposit must be approved by an administrator.")


@router.post("/wallets/deposit/bank-transfer", status_code=201, tags=["wallets"])
async def bank_transfer_deposit(body: schemas.BankTransferDepositIn, user=Depends(current_user)):
    """Submit a manual Bank Transfer deposit request for admin verification and crediting."""
    reference = "BTD-" + uuid.uuid4().hex[:16].upper()
    try:
        tx = await sync_to_async(submit_bank_transfer_deposit, thread_sensitive=True)(
            user, body.currency, body.amount, body.sender_name, body.bank_reference, reference
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {
        "reference": tx.reference,
        "status": tx.status,
        "currency": tx.currency,
        "amount": str(tx.amount),
        "provider": tx.provider,
        "message": "Bank transfer submitted! An administrator will verify and credit your wallet shortly.",
    }


@router.post("/wallets/transfer", status_code=201, tags=["wallets"])
async def wallet_transfer(body: schemas.WalletTransferIn, user=Depends(current_user)):
    reference = "CTT-" + uuid.uuid4().hex[:16].upper()
    try:
        tx = await sync_to_async(transfer_between_users, thread_sensitive=True)(
            user, body.recipient_username, body.currency, body.amount, reference
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"reference": tx.reference, "status": tx.status, "amount": str(tx.amount), "currency": tx.currency}


@router.post("/wallets/withdraw", status_code=202, tags=["wallets"])
async def wallet_withdraw(body: schemas.WalletWithdrawalIn, user=Depends(current_user)):
    if not _paystack_live_ready():
        raise HTTPException(503, "Live bank withdrawals require Paystack business configuration.")
    reference = "CTW-" + uuid.uuid4().hex[:16].upper()
    try:
        resolved = await sync_to_async(payments.request)(
            "GET",
            "/bank/resolve",
            params={"account_number": body.account_number, "bank_code": body.bank_code},
        )
        resolved_name = (resolved.get("account_name") or "").strip()
        if not resolved_name or resolved_name.casefold() != body.account_name.strip().casefold():
            raise ValueError("The account name does not match the bank's verified account name")
        recipient = await sync_to_async(payments.request)(
            "POST",
            "/transferrecipient",
            json={
                "type": "nuban",
                "name": resolved_name,
                "account_number": body.account_number,
                "bank_code": body.bank_code,
                "currency": "NGN",
            },
        )
        tx = await sync_to_async(reserve_withdrawal, thread_sensitive=True)(
            user,
            "NGN",
            body.amount,
            reference,
            {"recipient_code": recipient["recipient_code"], "account_number": body.account_number, "bank_code": body.bank_code},
        )
        transfer = await sync_to_async(payments.request)(
            "POST",
            "/transfer",
            json={
                "source": "balance",
                "amount": int(body.amount * 100),
                "recipient": recipient["recipient_code"],
                "reason": "Freshie CoinTracker wallet withdrawal",
                "reference": reference,
            },
        )
        tx.provider_reference = transfer.get("transfer_code") or reference
        tx.metadata = {**tx.metadata, "transfer_code": transfer.get("transfer_code"), "transfer_id": transfer.get("id")}
        await tx.asave(update_fields=["provider_reference", "metadata", "updated_at"])
        return {"reference": reference, "status": "pending", "message": "Withdrawal submitted to Paystack for processing"}
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:
        raise HTTPException(502, f"Paystack withdrawal could not be submitted: {exc}")


@router.get("/wallets/ngn/virtual-account", tags=["wallets"])
async def get_ngn_virtual_account(user=Depends(current_user)):
    account = await PaystackDedicatedAccount.objects.filter(user=user).afirst()
    if not account:
        return {"status": "not_created", "message": "No dedicated NGN account has been assigned."}
    return {
        "status": account.status,
        "account_name": account.account_name,
        "account_number": account.account_number,
        "bank_name": account.bank_name,
        "currency": account.currency,
    }


@router.post("/wallets/ngn/virtual-account", status_code=202, tags=["wallets"])
async def create_ngn_virtual_account(body: schemas.DedicatedAccountRequestIn, user=Depends(current_user)):
    """Create a Paystack DVA when Paystack DVA is enabled."""
    if not body.consent:
        raise HTTPException(400, "Customer consent is required before requesting a dedicated account")
    paystack_secret = os.getenv("PAYSTACK_SECRET_KEY", "")
    test_mode = os.getenv("PAYSTACK_DVA_TEST_MODE", "0") == "1" and paystack_secret.startswith("sk_test_")
    if not paystack_secret:
        raise HTTPException(503, "Paystack is not configured")
    if not test_mode:
        if os.getenv("BUSINESS_REGISTERED", "0") != "1":
            raise HTTPException(503, "Dedicated accounts require business registration approval")
        if os.getenv("PAYSTACK_DVA_ENABLED", "0") != "1":
            raise HTTPException(503, "Paystack has not approved dedicated virtual accounts for this business")
        if os.getenv("PAYSTACK_DVA_VALIDATION_REQUIRED", "1") == "1":
            raise HTTPException(503, "Paystack customer identity validation is required before account assignment")
    account = await PaystackDedicatedAccount.objects.filter(user=user).afirst()
    if account and account.account_number:
        return {"status": account.status, "account_number": account.account_number, "bank_name": account.bank_name, "account_name": account.account_name}
    try:
        if account:
            customer_code = account.customer_code
            customer_metadata = account.provider_metadata
        else:
            customer = await sync_to_async(payments.request)(
                "POST",
                "/customer",
                json={"email": user.email, "first_name": body.first_name, "last_name": body.last_name, "phone": body.phone},
            )
            customer_code = customer["customer_code"]
            customer_metadata = {"customer_id": customer.get("id")}
            account = await PaystackDedicatedAccount.objects.acreate(
                user=user,
                customer_code=customer_code,
                status="pending",
                consented_at=timezone.now(),
                provider_metadata=customer_metadata,
            )
        dva = await sync_to_async(payments.request)(
            "POST",
            "/dedicated_account",
            json={"customer": customer_code, "preferred_bank": "test-bank" if test_mode else body.preferred_bank},
        )
    except Exception as exc:
        raise HTTPException(502, f"Paystack account assignment failed: {exc}")
    bank = dva.get("bank") or {}
    account.account_name = dva.get("account_name", "")
    account.account_number = dva.get("account_number", "")
    account.bank_name = bank.get("name", "")
    account.bank_slug = bank.get("slug", "")
    account.status = "active" if dva.get("active") else "pending"
    account.provider_metadata = customer_metadata
    await account.asave(
        update_fields=["account_name", "account_number", "bank_name", "bank_slug", "status", "provider_metadata", "updated_at"]
    )
    return {
        "status": account.status,
        "account_name": account.account_name,
        "account_number": account.account_number,
        "bank_name": account.bank_name,
        "currency": "NGN",
    }


@router.post("/payments/paystack/webhook", include_in_schema=False)
async def paystack_webhook(request: Request):
    raw = await request.body()
    signature = request.headers.get("paystack-signature") or request.headers.get("x-paystack-signature", "")
    if not payments.verify_webhook(raw, signature):
        raise HTTPException(401, "Invalid webhook signature")
    try:
        event = json.loads(raw)
    except ValueError:
        raise HTTPException(400, "Invalid webhook payload")
    event_type = event.get("event")
    data = event.get("data") or {}
    if event_type == "charge.failed":
        await sync_to_async(fail_deposit, thread_sensitive=True)(data.get("reference"))
    elif event_type == "charge.success":
        reference = data.get("reference")
        pending = await WalletTransaction.objects.filter(
            reference=reference, transaction_type="deposit", status="pending", currency="NGN"
        ).afirst()
        try:
            verified = await sync_to_async(payments.request)("GET", f"/transaction/verify/{reference}")
            if verified.get("status") != "success" or verified.get("currency") != "NGN":
                return {"received": True, "credited": False}
            if pending:
                if int(verified.get("amount", 0)) == int(pending.amount * 100):
                    await sync_to_async(post_deposit, thread_sensitive=True)(
                        pending.user, "NGN", pending.amount, reference, "paystack", reference
                    )
            else:
                customer = verified.get("customer") or {}
                customer_code = customer.get("customer_code")
                dva = (
                    await PaystackDedicatedAccount.objects.filter(customer_code=customer_code, status="active")
                    .select_related("user")
                    .afirst()
                    if customer_code
                    else None
                )
                amount_kobo = int(verified.get("amount", 0))
                if dva and amount_kobo > 0 and verified.get("reference") == reference:
                    amount = Decimal(amount_kobo) / Decimal("100")
                    await sync_to_async(post_deposit, thread_sensitive=True)(
                        dva.user, "NGN", amount, reference, "paystack_dva", reference
                    )
        except Exception:
            raise HTTPException(503, "Payment verification temporarily unavailable")
    elif event_type in ("transfer.success", "transfer.failed"):
        transfer_code = data.get("transfer_code") or data.get("reference")
        await sync_to_async(finalize_withdrawal, thread_sensitive=True)(transfer_code, event_type == "transfer.success")
    elif event_type == "transfer.reversed":
        transfer_code = data.get("transfer_code") or data.get("reference")
        await sync_to_async(reverse_withdrawal, thread_sensitive=True)(transfer_code)
    return {"received": True}


# ---------- Crypto Buy, Sell & Coin Transfers ----------
@router.get("/trading/status", tags=["trading"])
async def trading_status():
    return {
        "trading_enabled": True,
        "supported_currencies": ["USD", "NGN"],
        "message": "Instant buy, sell, and peer-to-peer coin transfers are enabled using your Freshie CoinTracker wallet.",
    }


@router.post("/trades", status_code=201, tags=["trading"])
async def create_trade(body: schemas.TradeRequestIn, user=Depends(current_user)):
    """Buy or sell any cryptocurrency using the user's NGN or USD wallet at live market prices."""
    coin_id = price_client.SYMBOL_TO_ID.get(body.coin_id.strip().lower(), body.coin_id.strip().lower())
    quote_cur = body.quote_currency.upper()

    if body.amount is None and body.fiat_amount is None:
        raise HTTPException(422, "Provide either coin amount or fiat_amount.")

    try:
        quote_prices = await price_client.get_prices([coin_id], quote_cur.lower())
        usd_prices = quote_prices if quote_cur == "USD" else await price_client.get_prices([coin_id], "usd")
    except PriceUnavailable as exc:
        raise HTTPException(503, f"Unable to fetch live price for {coin_id}: {exc}")

    if coin_id not in quote_prices or quote_prices[coin_id].get("price") is None:
        raise HTTPException(404, f"Coin '{coin_id}' not found or currently has no live price.")

    unit_price = Decimal(str(quote_prices[coin_id]["price"]))
    usd_price = Decimal(str(usd_prices[coin_id]["price"])) if coin_id in usd_prices else unit_price
    if unit_price <= 0:
        raise HTTPException(400, "Invalid coin market price")

    if body.amount is not None:
        coin_amount = body.amount
    else:
        coin_amount = (body.fiat_amount / unit_price).quantize(Decimal("0.00000001"))
        if coin_amount <= 0:
            raise HTTPException(400, "Fiat amount is too small for this coin")

    reference = f"TRD-{body.side.upper()}-{uuid.uuid4().hex[:12].upper()}"
    try:
        if body.side == "buy":
            ctx, holding, new_wallet_bal = await sync_to_async(buy_coin, thread_sensitive=True)(
                user, coin_id, coin_amount, unit_price, quote_cur, usd_price, reference
            )
            remaining_coin = holding.amount
        else:
            ctx, remaining_coin, new_wallet_bal = await sync_to_async(sell_coin, thread_sensitive=True)(
                user, coin_id, coin_amount, unit_price, quote_cur, reference
            )
    except ValueError as exc:
        raise HTTPException(400, str(exc))

    return {
        "reference": ctx.reference,
        "side": ctx.transaction_type,
        "coin_id": ctx.coin_id,
        "amount": str(ctx.amount),
        "unit_price": str(ctx.unit_price),
        "quote_currency": ctx.quote_currency,
        "total_fiat": str(ctx.total_fiat),
        "wallet_balance": str(new_wallet_bal),
        "coin_balance": str(remaining_coin),
        "status": ctx.status,
        "created_at": ctx.created_at.isoformat(),
    }


@router.post("/crypto/transfer", status_code=201, tags=["trading"])
async def transfer_coin(body: schemas.CoinTransferIn, user=Depends(current_user)):
    """Transfer a cryptocurrency holding from the current user to another user by username or email."""
    coin_id = price_client.SYMBOL_TO_ID.get(body.coin_id.strip().lower(), body.coin_id.strip().lower())
    usd_price = None
    try:
        price_map = await price_client.get_prices([coin_id], "usd")
        if coin_id in price_map and price_map[coin_id].get("price") is not None:
            usd_price = price_map[coin_id]["price"]
    except PriceUnavailable:
        pass

    reference = "CTR-" + uuid.uuid4().hex[:14].upper()
    try:
        ctx, recipient = await sync_to_async(transfer_coin_between_users, thread_sensitive=True)(
            user, body.recipient, coin_id, body.amount, reference, usd_price, body.note
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))

    if recipient.email:
        try:
            await sync_to_async(send_mail)(
                f"You received {ctx.amount.normalize()} {coin_id.upper()} on Freshie CoinTracker",
                (
                    f"Hello {recipient.username},\n\n"
                    f"{user.username} sent you {ctx.amount.normalize()} {coin_id.upper()}.\n"
                    f"Reference: {ctx.reference}\n"
                    f"Note: {ctx.note}\n\n"
                    "Sign in to Freshie CoinTracker to view your updated portfolio."
                ),
                settings.DEFAULT_FROM_EMAIL,
                [recipient.email],
                fail_silently=True,
            )
        except Exception:
            pass

    return {
        "reference": ctx.reference,
        "coin_id": ctx.coin_id,
        "amount": str(ctx.amount),
        "recipient_username": recipient.username,
        "status": ctx.status,
        "note": ctx.note,
        "created_at": ctx.created_at.isoformat(),
    }


@router.get("/crypto/receive-info", tags=["trading"])
async def crypto_receive_info(user=Depends(current_user)):
    """Return the user's unique Freshie CoinTracker receive address and incoming coin transfers."""
    received_rows = (
        CoinTransaction.objects.filter(counterparty=user, transaction_type=CoinTransaction.TRANSFER)
        .select_related("user")
        .order_by("-created_at")[:50]
    )
    received = [
        {
            "reference": tx.reference,
            "coin_id": tx.coin_id,
            "amount": str(tx.amount.normalize()),
            "sender": tx.user.username,
            "note": tx.note,
            "status": tx.status,
            "created_at": tx.created_at.isoformat(),
        }
        async for tx in received_rows
    ]
    return {
        "username": user.username,
        "email": user.email,
        "receive_address": make_receive_address(user),
        "received_transactions": received,
    }


@router.get("/crypto/transactions", tags=["trading"])
async def crypto_transactions(user=Depends(current_user), limit: int = Query(50, ge=1, le=200)):
    rows = (
        CoinTransaction.objects.filter(Q(user=user) | Q(counterparty=user))
        .select_related("user", "counterparty")
        .order_by("-created_at")[:limit]
    )
    output = []
    async for tx in rows:
        direction = "in" if (tx.transaction_type == "transfer" and tx.counterparty_id == user.pk) else "out"
        output.append(
            {
                "reference": tx.reference,
                "type": tx.transaction_type,
                "direction": direction if tx.transaction_type == "transfer" else tx.transaction_type,
                "coin_id": tx.coin_id,
                "amount": str(tx.amount),
                "unit_price": str(tx.unit_price) if tx.unit_price is not None else None,
                "quote_currency": tx.quote_currency,
                "total_fiat": str(tx.total_fiat) if tx.total_fiat is not None else None,
                "sender": tx.user.username,
                "recipient": tx.counterparty.username if tx.counterparty else None,
                "note": tx.note,
                "status": tx.status,
                "created_at": tx.created_at.isoformat(),
            }
        )
    return output


# ---------- Admin Monitoring Endpoints ----------
@router.get("/admin/overview", tags=["admin"])
async def admin_overview(admin_user=Depends(current_admin_user)):
    def _build():
        User = get_user_model()
        total_users = User.objects.count()
        active_users = User.objects.filter(is_active=True).count()
        staff_users = User.objects.filter(Q(is_staff=True) | Q(is_superuser=True)).count()
        ngn_total = (
            WalletLedgerEntry.objects.filter(account__isnull=False, currency="NGN").aggregate(t=Sum("amount"))["t"]
            or Decimal("0")
        )
        usd_total = (
            WalletLedgerEntry.objects.filter(account__isnull=False, currency="USD").aggregate(t=Sum("amount"))["t"]
            or Decimal("0")
        )
        pending_deposits = WalletTransaction.objects.filter(transaction_type="deposit", status="pending").count()
        total_trades = CoinTransaction.objects.filter(transaction_type__in=["buy", "sell"]).count()
        total_coin_transfers = CoinTransaction.objects.filter(transaction_type="transfer").count()
        total_holdings = Holding.objects.count()
        return {
            "total_users": total_users,
            "active_users": active_users,
            "staff_users": staff_users,
            "total_ngn_balance": str(ngn_total),
            "total_usd_balance": str(usd_total),
            "pending_deposits": pending_deposits,
            "total_trades": total_trades,
            "total_coin_transfers": total_coin_transfers,
            "total_holdings": total_holdings,
        }

    return await sync_to_async(_build, thread_sensitive=True)()


@router.get("/admin/accounts", tags=["admin"])
async def admin_accounts(q: str = Query(default="", max_length=100), admin_user=Depends(current_admin_user)):
    def _list():
        User = get_user_model()
        qs = User.objects.all().order_by("-date_joined")
        if q.strip():
            qs = qs.filter(
                Q(username__icontains=q.strip())
                | Q(email__icontains=q.strip())
                | Q(first_name__icontains=q.strip())
                | Q(last_name__icontains=q.strip())
            )
        results = []
        for u in qs[:200]:
            ngn_wallet = WalletAccount.objects.filter(user=u, currency="NGN").first()
            usd_wallet = WalletAccount.objects.filter(user=u, currency="USD").first()
            ngn_bal = wallet_balance(ngn_wallet) if ngn_wallet else Decimal("0")
            usd_bal = wallet_balance(usd_wallet) if usd_wallet else Decimal("0")
            holdings = [
                {"coin_id": h.coin_id, "amount": str(h.amount.normalize())}
                for h in Holding.objects.filter(user=u)
            ]
            profile = UserProfile.objects.filter(user=u).first()
            results.append(
                {
                    "id": u.id,
                    "username": u.username,
                    "email": u.email,
                    "full_name": f"{u.first_name} {u.last_name}".strip(),
                    "phone_number": profile.phone_number if profile else "",
                    "is_active": u.is_active,
                    "is_staff": u.is_staff,
                    "is_superuser": u.is_superuser,
                    "date_joined": u.date_joined.isoformat(),
                    "last_login": u.last_login.isoformat() if u.last_login else None,
                    "ngn_balance": str(ngn_bal),
                    "usd_balance": str(usd_bal),
                    "holdings": holdings,
                    "alerts_count": PriceAlert.objects.filter(user=u).count(),
                    "watchlist_count": WatchlistItem.objects.filter(user=u).count(),
                    "trades_count": CoinTransaction.objects.filter(user=u).count(),
                }
            )
        return results

    return await sync_to_async(_list, thread_sensitive=True)()


@router.post("/admin/accounts/{user_id}/toggle-active", tags=["admin"])
async def admin_toggle_user_active(user_id: int, admin_user=Depends(current_admin_user)):
    def _toggle():
        User = get_user_model()
        target = User.objects.filter(pk=user_id).first()
        if not target:
            raise ValueError("User not found")
        if target.pk == admin_user.pk:
            raise ValueError("You cannot disable your own admin account")
        target.is_active = not target.is_active
        target.save(update_fields=["is_active"])
        return target

    try:
        target = await sync_to_async(_toggle, thread_sensitive=True)()
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"id": target.id, "username": target.username, "is_active": target.is_active}


@router.get("/admin/deposits", tags=["admin"])
async def admin_deposits(status_filter: str = Query(default="", alias="status"), admin_user=Depends(current_admin_user)):
    def _list():
        qs = WalletTransaction.objects.filter(transaction_type="deposit").select_related("user").order_by("-created_at")
        if status_filter in ("pending", "success", "failed"):
            qs = qs.filter(status=status_filter)
        return [
            {
                "reference": d.reference,
                "username": d.user.username,
                "email": d.user.email,
                "currency": d.currency,
                "amount": str(d.amount),
                "status": d.status,
                "provider": d.provider,
                "provider_reference": d.provider_reference,
                "description": d.description,
                "metadata": d.metadata,
                "created_at": d.created_at.isoformat(),
            }
            for d in qs[:100]
        ]

    return await sync_to_async(_list, thread_sensitive=True)()


@router.post("/admin/deposits/{reference}/approve", tags=["admin"])
async def admin_approve_deposit(reference: str, admin_user=Depends(current_admin_user)):
    try:
        tx, credited = await sync_to_async(approve_deposit, thread_sensitive=True)(reference)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {
        "reference": tx.reference,
        "status": tx.status,
        "credited": credited,
        "username": tx.user.username,
        "amount": str(tx.amount),
        "currency": tx.currency,
    }


@router.post("/admin/deposits/{reference}/reject", tags=["admin"])
async def admin_reject_deposit(reference: str, body: schemas.AdminRejectDepositIn, admin_user=Depends(current_admin_user)):
    try:
        tx = await sync_to_async(reject_deposit, thread_sensitive=True)(reference, body.reason)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"reference": tx.reference, "status": tx.status, "description": tx.description}


@router.get("/admin/transactions", tags=["admin"])
async def admin_transactions(admin_user=Depends(current_admin_user)):
    def _list():
        wallet_txs = [
            {
                "reference": t.reference,
                "category": "wallet",
                "type": t.transaction_type,
                "username": t.user.username,
                "currency": t.currency,
                "amount": str(t.amount),
                "status": t.status,
                "provider": t.provider,
                "description": t.description,
                "created_at": t.created_at.isoformat(),
            }
            for t in WalletTransaction.objects.select_related("user").order_by("-created_at")[:60]
        ]
        coin_txs = [
            {
                "reference": c.reference,
                "category": "crypto",
                "type": c.transaction_type,
                "username": c.user.username,
                "counterparty": c.counterparty.username if c.counterparty else None,
                "coin_id": c.coin_id,
                "amount": str(c.amount.normalize()),
                "quote_currency": c.quote_currency,
                "total_fiat": str(c.total_fiat) if c.total_fiat is not None else None,
                "status": c.status,
                "note": c.note,
                "created_at": c.created_at.isoformat(),
            }
            for c in CoinTransaction.objects.select_related("user", "counterparty").order_by("-created_at")[:60]
        ]
        return {"wallet_transactions": wallet_txs, "coin_transactions": coin_txs}

    return await sync_to_async(_list, thread_sensitive=True)()


def create_app(django_asgi_app) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        task = asyncio.create_task(poll_forever())
        try:
            yield
        finally:
            task.cancel()

    app = FastAPI(
        title="Freshie CoinTracker API",
        lifespan=lifespan,
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
    )

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError):
        messages = []
        for err in exc.errors():
            loc = [str(x) for x in err.get("loc", []) if x not in ("body", "query", "path")]
            field = ".".join(loc)
            msg = err.get("msg", "Invalid input")
            messages.append(f"{field}: {msg}" if field else msg)
        return JSONResponse(status_code=422, content={"detail": "; ".join(messages) or "Invalid request input."})

    @app.exception_handler(InvalidOperation)
    async def decimal_exception_handler(request: Request, exc: InvalidOperation):
        return JSONResponse(status_code=400, content={"detail": "Invalid numeric amount provided."})

    @app.exception_handler(IntegrityError)
    async def integrity_exception_handler(request: Request, exc: IntegrityError):
        log.warning("Integrity error on %s: %s", request.url.path, exc)
        return JSONResponse(status_code=409, content={"detail": "A duplicate or conflicting record prevented this action."})

    @app.exception_handler(OperationalError)
    async def db_operational_handler(request: Request, exc: OperationalError):
        log.error("Database operational error on %s: %s", request.url.path, exc)
        return JSONResponse(status_code=503, content={"detail": "Database is temporarily busy. Please try again in a moment."})

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception):
        log.exception("Unhandled error on %s", request.url.path)
        return JSONResponse(status_code=500, content={"detail": "An unexpected error occurred. Please try again."})

    app.include_router(router)
    app.mount("/", django_asgi_app)  # everything else -> Django
    return app
