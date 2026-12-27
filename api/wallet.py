from decimal import Decimal, ROUND_HALF_UP
from django.db import transaction
from django.db.models import Q, Sum
from django.contrib.auth import get_user_model
from market.models import (
    CoinTransaction,
    Holding,
    WalletAccount,
    WalletLedgerEntry,
    WalletTransaction,
)

ZERO = Decimal("0")
TWO_DP = Decimal("0.01")
EIGHT_DP = Decimal("0.00000001")


def get_wallet(user, currency):
    wallet, _ = WalletAccount.objects.get_or_create(user=user, currency=currency)
    return wallet


def balance(wallet):
    total = WalletLedgerEntry.objects.filter(account=wallet).aggregate(total=Sum("amount"))["total"]
    return total or ZERO


def post_deposit(user, currency, amount, reference, provider="paystack", provider_reference="", description="Confirmed wallet deposit"):
    amount = Decimal(str(amount)).quantize(TWO_DP, rounding=ROUND_HALF_UP)
    if amount <= ZERO:
        raise ValueError("Deposit amount must be greater than zero")
    with transaction.atomic():
        existing = WalletTransaction.objects.select_for_update().filter(reference=reference).first()
        if existing and existing.status == "success":
            return existing, False
        wallet = get_wallet(user, currency)
        if existing:
            if existing.status != "pending" or existing.amount != amount or existing.user_id != user.pk:
                raise ValueError("Deposit reference does not match a pending wallet payment")
            tx = existing
            tx.status = "success"
            tx.provider = provider
            tx.provider_reference = provider_reference or reference
            tx.description = description
            tx.save(update_fields=["status", "provider", "provider_reference", "description", "updated_at"])
        else:
            tx = WalletTransaction.objects.create(
                user=user,
                transaction_type="deposit",
                currency=currency,
                amount=amount,
                reference=reference,
                status="success",
                provider=provider,
                provider_reference=provider_reference or reference,
                description=description,
            )
        if not tx.entries.exists():
            WalletLedgerEntry.objects.create(transaction=tx, account=wallet, user=user, currency=currency, amount=amount)
            WalletLedgerEntry.objects.create(transaction=tx, currency=currency, amount=-amount)
        return tx, True


def submit_bank_transfer_deposit(user, currency, amount, sender_name, bank_reference, reference):
    amount = Decimal(str(amount)).quantize(TWO_DP, rounding=ROUND_HALF_UP)
    if amount <= ZERO:
        raise ValueError("Deposit amount must be greater than zero")
    with transaction.atomic():
        get_wallet(user, currency)
        tx = WalletTransaction.objects.create(
            user=user,
            transaction_type="deposit",
            currency=currency,
            amount=amount,
            reference=reference,
            status="pending",
            provider="bank_transfer",
            provider_reference=bank_reference.strip(),
            description=f"Bank transfer from {sender_name.strip()} (Ref: {bank_reference.strip()})",
            metadata={
                "sender_name": sender_name.strip(),
                "bank_reference": bank_reference.strip(),
            },
        )
        return tx


def approve_deposit(reference):
    with transaction.atomic():
        tx = WalletTransaction.objects.select_for_update().select_related("user").filter(
            reference=reference, transaction_type="deposit"
        ).first()
        if not tx:
            raise ValueError("Deposit transaction not found")
        if tx.status == "success":
            return tx, False
        if tx.status != "pending":
            raise ValueError(f"Cannot approve deposit with status '{tx.status}'")
        wallet = get_wallet(tx.user, tx.currency)
        tx.status = "success"
        if tx.provider == "bank_transfer":
            tx.description = f"Approved bank transfer ({tx.metadata.get('sender_name', 'user')})"
        else:
            tx.description = "Confirmed wallet deposit"
        tx.save(update_fields=["status", "description", "updated_at"])
        if not tx.entries.exists():
            WalletLedgerEntry.objects.create(transaction=tx, account=wallet, user=tx.user, currency=tx.currency, amount=tx.amount)
            WalletLedgerEntry.objects.create(transaction=tx, currency=tx.currency, amount=-tx.amount)
        return tx, True


def reject_deposit(reference, reason=""):
    with transaction.atomic():
        tx = WalletTransaction.objects.select_for_update().filter(
            reference=reference, transaction_type="deposit"
        ).first()
        if not tx:
            raise ValueError("Deposit transaction not found")
        if tx.status != "pending":
            raise ValueError(f"Cannot reject deposit with status '{tx.status}'")
        tx.status = "failed"
        tx.description = f"Rejected by admin: {reason}" if reason else "Rejected by admin"
        tx.save(update_fields=["status", "description", "updated_at"])
        return tx


def make_receive_address(user) -> str:
    """Deterministic Freshie CoinTracker internal receive tag for a user."""
    return f"FCT-{user.pk:05d}-{user.username.upper()}"


def resolve_recipient_user(identifier: str):
    """Find a user by username, email, or Freshie Receive Address (FCT-00001-USERNAME)."""
    raw = (identifier or "").strip()
    if not raw:
        return None
    if raw.startswith("@"):
        raw = raw[1:].strip()
    User = get_user_model()
    if raw.upper().startswith("FCT-"):
        parts = raw.split("-", 2)
        if len(parts) == 3 and parts[1].isdigit():
            by_id = User.objects.filter(pk=int(parts[1]), username__iexact=parts[2]).first()
            if by_id:
                return by_id
    return User.objects.filter(Q(username__iexact=raw) | Q(email__iexact=raw)).first()


def transfer_between_users(sender, recipient_username, currency, amount, reference):
    amount = Decimal(str(amount))
    if not amount.is_finite() or amount <= ZERO:
        raise ValueError("Transfer amount must be greater than zero")
    with transaction.atomic():
        found = resolve_recipient_user(recipient_username)
        if not found:
            raise ValueError("Recipient not found. Check the username, email, or Freshie receive tag.")
        User = get_user_model()
        recipient = User.objects.select_for_update().get(pk=found.pk)
        if recipient.pk == sender.pk:
            raise ValueError("You cannot transfer funds to yourself.")
        if not recipient.is_active:
            raise ValueError("Recipient account is currently disabled.")
        source = get_wallet(sender, currency)
        destination = get_wallet(recipient, currency)
        source = WalletAccount.objects.select_for_update().get(pk=source.pk)
        destination = WalletAccount.objects.select_for_update().get(pk=destination.pk)
        if balance(source) < amount:
            raise ValueError(f"Insufficient {currency} wallet balance. Available: {balance(source):,.2f} {currency}.")
        tx = WalletTransaction.objects.create(
            user=sender,
            transaction_type="transfer",
            currency=currency,
            amount=amount,
            reference=reference,
            status="success",
            description=f"Transfer to @{recipient.username}",
            metadata={"recipient_username": recipient.username},
        )
        WalletLedgerEntry.objects.create(transaction=tx, account=source, user=sender, currency=currency, amount=-amount)
        WalletLedgerEntry.objects.create(transaction=tx, account=destination, user=recipient, currency=currency, amount=amount)
        return tx


def buy_coin(user, coin_id, coin_amount, unit_price, quote_currency, usd_price, reference):
    coin_id = coin_id.strip().lower()
    coin_amount = Decimal(str(coin_amount))
    unit_price = Decimal(str(unit_price))
    usd_price = Decimal(str(usd_price))
    total_fiat = (coin_amount * unit_price).quantize(TWO_DP, rounding=ROUND_HALF_UP)

    if coin_amount <= ZERO or unit_price <= ZERO or total_fiat <= ZERO:
        raise ValueError("Trade amount and price must be positive")

    with transaction.atomic():
        wallet = get_wallet(user, quote_currency)
        wallet = WalletAccount.objects.select_for_update().get(pk=wallet.pk)
        current_bal = balance(wallet)
        if current_bal < total_fiat:
            raise ValueError(
                f"Insufficient {quote_currency} balance. Need {total_fiat:,.2f} {quote_currency}, available {current_bal:,.2f} {quote_currency}."
            )

        wtx = WalletTransaction.objects.create(
            user=user,
            transaction_type="trade",
            currency=quote_currency,
            amount=total_fiat,
            reference=reference,
            status="success",
            provider="internal_exchange",
            description=f"Bought {coin_amount.normalize()} {coin_id.upper()} @ {unit_price:,.4f} {quote_currency}",
            metadata={"side": "buy", "coin_id": coin_id, "coin_amount": str(coin_amount), "unit_price": str(unit_price)},
        )
        WalletLedgerEntry.objects.create(transaction=wtx, account=wallet, user=user, currency=quote_currency, amount=-total_fiat)
        WalletLedgerEntry.objects.create(transaction=wtx, currency=quote_currency, amount=total_fiat)

        holding = Holding.objects.select_for_update().filter(user=user, coin_id=coin_id).first()
        if holding:
            prev_cost = holding.amount * holding.avg_buy_price
            new_cost = coin_amount * usd_price
            new_amount = holding.amount + coin_amount
            holding.amount = new_amount
            holding.avg_buy_price = (prev_cost + new_cost) / new_amount
            holding.save(update_fields=["amount", "avg_buy_price", "updated_at"])
        else:
            holding = Holding.objects.create(
                user=user,
                coin_id=coin_id,
                amount=coin_amount,
                avg_buy_price=usd_price,
            )

        ctx = CoinTransaction.objects.create(
            user=user,
            transaction_type=CoinTransaction.BUY,
            coin_id=coin_id,
            amount=coin_amount,
            unit_price=unit_price,
            quote_currency=quote_currency,
            total_fiat=total_fiat,
            reference=reference,
            note=f"Bought {coin_amount.normalize()} {coin_id.upper()}",
            status=CoinTransaction.SUCCESS,
        )
        return ctx, holding, balance(wallet)


def sell_coin(user, coin_id, coin_amount, unit_price, quote_currency, reference):
    coin_id = coin_id.strip().lower()
    coin_amount = Decimal(str(coin_amount))
    unit_price = Decimal(str(unit_price))
    total_fiat = (coin_amount * unit_price).quantize(TWO_DP, rounding=ROUND_HALF_UP)

    if coin_amount <= ZERO or unit_price <= ZERO or total_fiat <= ZERO:
        raise ValueError("Trade amount and price must be positive")

    with transaction.atomic():
        holding = Holding.objects.select_for_update().filter(user=user, coin_id=coin_id).first()
        if not holding or holding.amount < coin_amount:
            owned = holding.amount if holding else ZERO
            raise ValueError(f"Insufficient {coin_id.upper()} balance. You own {owned.normalize()} {coin_id.upper()}.")

        remaining = holding.amount - coin_amount
        if remaining <= Decimal("1e-12"):
            holding.delete()
            remaining_amount = ZERO
        else:
            holding.amount = remaining
            holding.save(update_fields=["amount", "updated_at"])
            remaining_amount = remaining

        wallet = get_wallet(user, quote_currency)
        wallet = WalletAccount.objects.select_for_update().get(pk=wallet.pk)

        wtx = WalletTransaction.objects.create(
            user=user,
            transaction_type="trade",
            currency=quote_currency,
            amount=total_fiat,
            reference=reference,
            status="success",
            provider="internal_exchange",
            description=f"Sold {coin_amount.normalize()} {coin_id.upper()} @ {unit_price:,.4f} {quote_currency}",
            metadata={"side": "sell", "coin_id": coin_id, "coin_amount": str(coin_amount), "unit_price": str(unit_price)},
        )
        WalletLedgerEntry.objects.create(transaction=wtx, account=wallet, user=user, currency=quote_currency, amount=total_fiat)
        WalletLedgerEntry.objects.create(transaction=wtx, currency=quote_currency, amount=-total_fiat)

        ctx = CoinTransaction.objects.create(
            user=user,
            transaction_type=CoinTransaction.SELL,
            coin_id=coin_id,
            amount=coin_amount,
            unit_price=unit_price,
            quote_currency=quote_currency,
            total_fiat=total_fiat,
            reference=reference,
            note=f"Sold {coin_amount.normalize()} {coin_id.upper()}",
            status=CoinTransaction.SUCCESS,
        )
        return ctx, remaining_amount, balance(wallet)


def transfer_coin_between_users(sender, recipient_identifier, coin_id, amount, reference, usd_price=None, note=""):
    coin_id = coin_id.strip().lower()
    if not coin_id:
        raise ValueError("Please select a valid cryptocurrency to transfer.")
    amount = Decimal(str(amount))
    if not amount.is_finite() or amount <= ZERO:
        raise ValueError("Transfer amount must be greater than zero.")

    User = get_user_model()
    with transaction.atomic():
        found = resolve_recipient_user(recipient_identifier)
        if not found:
            raise ValueError("Recipient not found. Enter a valid username, email, or Freshie receive address (FCT-...).")
        recipient = User.objects.select_for_update().get(pk=found.pk)
        if recipient.pk == sender.pk:
            raise ValueError("You cannot transfer coins to your own account.")
        if not recipient.is_active:
            raise ValueError("Recipient account is currently disabled.")

        sender_holding = Holding.objects.select_for_update().filter(user=sender, coin_id=coin_id).first()
        if not sender_holding or sender_holding.amount < amount:
            owned = sender_holding.amount if sender_holding else ZERO
            raise ValueError(f"Insufficient {coin_id.upper()} balance. Available: {owned.normalize()} {coin_id.upper()}.")

        remaining = sender_holding.amount - amount
        if remaining <= Decimal("1e-12"):
            sender_holding.delete()
        else:
            sender_holding.amount = remaining
            sender_holding.save(update_fields=["amount", "updated_at"])

        ref_price = Decimal(str(usd_price)) if usd_price is not None else sender_holding.avg_buy_price
        recipient_holding = Holding.objects.select_for_update().filter(user=recipient, coin_id=coin_id).first()
        if recipient_holding:
            prev_cost = recipient_holding.amount * recipient_holding.avg_buy_price
            new_cost = amount * ref_price
            new_amount = recipient_holding.amount + amount
            recipient_holding.amount = new_amount
            recipient_holding.avg_buy_price = (prev_cost + new_cost) / new_amount if new_amount > ZERO else ZERO
            recipient_holding.save(update_fields=["amount", "avg_buy_price", "updated_at"])
        else:
            Holding.objects.create(
                user=recipient,
                coin_id=coin_id,
                amount=amount,
                avg_buy_price=ref_price,
            )

        ctx = CoinTransaction.objects.create(
            user=sender,
            counterparty=recipient,
            transaction_type=CoinTransaction.TRANSFER,
            coin_id=coin_id,
            amount=amount,
            unit_price=ref_price,
            quote_currency="USD",
            total_fiat=(amount * ref_price).quantize(TWO_DP, rounding=ROUND_HALF_UP) if ref_price > ZERO else ZERO,
            reference=reference,
            note=note.strip() or f"Transferred {amount.normalize()} {coin_id.upper()} to {recipient.username}",
            status=CoinTransaction.SUCCESS,
        )
        return ctx, recipient


def reserve_withdrawal(user, currency, amount, reference, metadata):
    amount = Decimal(str(amount))
    with transaction.atomic():
        wallet = get_wallet(user, currency)
        wallet = WalletAccount.objects.select_for_update().get(pk=wallet.pk)
        if balance(wallet) < amount:
            raise ValueError("Insufficient wallet balance")
        tx = WalletTransaction.objects.create(
            user=user,
            transaction_type="withdrawal",
            currency=currency,
            amount=amount,
            reference=reference,
            status="pending",
            provider="paystack",
            provider_reference=reference,
            metadata=metadata,
            description="Bank withdrawal processing",
        )
        WalletLedgerEntry.objects.create(transaction=tx, account=wallet, user=user, currency=currency, amount=-amount)
        WalletLedgerEntry.objects.create(transaction=tx, currency=currency, amount=amount)
        return tx


def finalize_withdrawal(provider_reference, success):
    with transaction.atomic():
        tx = WalletTransaction.objects.select_for_update().filter(
            provider_reference=provider_reference, transaction_type="withdrawal"
        ).first()
        if not tx or tx.status != "pending":
            return False
        if success:
            tx.status = "success"
        else:
            wallet = get_wallet(tx.user, tx.currency)
            WalletLedgerEntry.objects.create(transaction=tx, account=wallet, user=tx.user, currency=tx.currency, amount=tx.amount)
            WalletLedgerEntry.objects.create(transaction=tx, currency=tx.currency, amount=-tx.amount)
            tx.status = "failed"
        tx.save(update_fields=["status", "updated_at"])
        return True


def reverse_withdrawal(provider_reference):
    """Restore funds if Paystack reverses a previously completed payout."""
    with transaction.atomic():
        tx = WalletTransaction.objects.select_for_update().filter(
            provider_reference=provider_reference, transaction_type="withdrawal", status="success"
        ).first()
        if not tx:
            return False
        wallet = get_wallet(tx.user, tx.currency)
        WalletLedgerEntry.objects.create(transaction=tx, account=wallet, user=tx.user, currency=tx.currency, amount=tx.amount)
        WalletLedgerEntry.objects.create(transaction=tx, currency=tx.currency, amount=-tx.amount)
        tx.status = "failed"
        tx.description = "Paystack reversed the bank withdrawal; funds returned to wallet"
        tx.save(update_fields=["status", "description", "updated_at"])
        return True


def fail_deposit(reference):
    with transaction.atomic():
        tx = WalletTransaction.objects.select_for_update().filter(
            reference=reference, transaction_type="deposit", status="pending"
        ).first()
        if not tx:
            return False
        tx.status = "failed"
        tx.description = "Paystack payment failed"
        tx.save(update_fields=["status", "description", "updated_at"])
        return True
