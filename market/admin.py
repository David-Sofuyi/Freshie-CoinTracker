from django.contrib import admin, messages
from django.db import transaction

from api.wallet import approve_deposit, balance as wallet_balance, get_wallet
from .models import (
    AccountRecovery,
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

admin.site.site_header = "Freshie CoinTracker Administration"
admin.site.site_title = "Freshie CoinTracker Admin"
admin.site.index_title = "Account & Platform Monitoring"


@admin.register(ApiToken)
class ApiTokenAdmin(admin.ModelAdmin):
    list_display = ("user", "created_at")
    search_fields = ("user__username", "user__email")
    readonly_fields = ("key",)


@admin.register(UserProfile)
class UserProfileAdmin(admin.ModelAdmin):
    list_display = ("user", "phone_number", "gender", "updated_at")
    search_fields = ("user__username", "user__email", "phone_number")


@admin.register(WatchlistItem)
class WatchlistItemAdmin(admin.ModelAdmin):
    list_display = ("user", "coin_id", "created_at")
    list_filter = ("coin_id",)
    search_fields = ("user__username", "coin_id")


@admin.register(PriceSnapshot)
class PriceSnapshotAdmin(admin.ModelAdmin):
    list_display = ("coin_id", "vs_currency", "price", "change_24h", "captured_at")
    list_filter = ("coin_id", "vs_currency")
    date_hierarchy = "captured_at"


@admin.register(PriceAlert)
class PriceAlertAdmin(admin.ModelAdmin):
    list_display = ("user", "coin_id", "direction", "target_price", "triggered", "triggered_at")
    list_filter = ("triggered", "direction", "coin_id")
    search_fields = ("user__username", "coin_id")


@admin.register(Holding)
class HoldingAdmin(admin.ModelAdmin):
    list_display = ("user", "coin_id", "amount", "avg_buy_price", "updated_at")
    list_filter = ("coin_id",)
    search_fields = ("user__username", "coin_id")


@admin.register(WalletAccount)
class WalletAccountAdmin(admin.ModelAdmin):
    list_display = ("user", "currency", "current_balance", "created_at")
    list_filter = ("currency",)
    search_fields = ("user__username", "user__email")

    @admin.display(description="Balance")
    def current_balance(self, obj):
        return f"{wallet_balance(obj):,.2f} {obj.currency}"


@admin.register(WalletTransaction)
class WalletTransactionAdmin(admin.ModelAdmin):
    list_display = ("reference", "user", "transaction_type", "currency", "amount", "provider", "status", "ledger_credited", "created_at")
    list_filter = ("transaction_type", "currency", "status", "provider")
    search_fields = ("reference", "user__username", "user__email", "provider_reference", "description")
    readonly_fields = ("reference", "created_at", "updated_at")
    actions = ["approve_pending_deposits"]

    @admin.display(boolean=True, description="Credited")
    def ledger_credited(self, obj):
        return obj.entries.exists()

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        # If an admin marks a deposit as 'success' directly on the change page,
        # automatically post the double-entry ledger credit (idempotently).
        if obj.transaction_type == WalletTransaction.DEPOSIT and obj.status == WalletTransaction.SUCCESS:
            with transaction.atomic():
                locked = WalletTransaction.objects.select_for_update().get(pk=obj.pk)
                if not locked.entries.exists():
                    wallet = get_wallet(locked.user, locked.currency)
                    WalletLedgerEntry.objects.create(
                        transaction=locked, account=wallet, user=locked.user, currency=locked.currency, amount=locked.amount
                    )
                    WalletLedgerEntry.objects.create(
                        transaction=locked, currency=locked.currency, amount=-locked.amount
                    )
                    self.message_user(
                        request,
                        f"Wallet credited: +{locked.amount:,.2f} {locked.currency} added to {locked.user.username}'s wallet.",
                        level=messages.SUCCESS,
                    )

    @admin.action(description="Approve and credit selected pending deposits")
    def approve_pending_deposits(self, request, queryset):
        approved = 0
        for tx in queryset.filter(transaction_type="deposit"):
            if tx.status == "pending":
                try:
                    _, credited = approve_deposit(tx.reference)
                    if credited:
                        approved += 1
                except ValueError as exc:
                    self.message_user(request, f"{tx.reference}: {exc}", level=messages.ERROR)
            elif tx.status == "success" and not tx.entries.exists():
                with transaction.atomic():
                    locked = WalletTransaction.objects.select_for_update().get(pk=tx.pk)
                    if not locked.entries.exists():
                        wallet = get_wallet(locked.user, locked.currency)
                        WalletLedgerEntry.objects.create(
                            transaction=locked, account=wallet, user=locked.user, currency=locked.currency, amount=locked.amount
                        )
                        WalletLedgerEntry.objects.create(
                            transaction=locked, currency=locked.currency, amount=-locked.amount
                        )
                        approved += 1
        self.message_user(request, f"Approved and credited {approved} deposit(s).", level=messages.SUCCESS)


@admin.register(WalletLedgerEntry)
class WalletLedgerEntryAdmin(admin.ModelAdmin):
    list_display = ("id", "transaction", "user", "currency", "amount", "created_at")
    list_filter = ("currency",)
    search_fields = ("user__username", "transaction__reference")


@admin.register(CoinTransaction)
class CoinTransactionAdmin(admin.ModelAdmin):
    list_display = ("reference", "user", "transaction_type", "coin_id", "amount", "quote_currency", "total_fiat", "counterparty", "status", "created_at")
    list_filter = ("transaction_type", "status", "quote_currency", "coin_id")
    search_fields = ("reference", "user__username", "counterparty__username", "coin_id")


@admin.register(PasswordResetCode)
class PasswordResetCodeAdmin(admin.ModelAdmin):
    list_display = ("user", "expires_at", "used_at", "attempts", "created_at")
    search_fields = ("user__username", "user__email")
    readonly_fields = ("code_hash",)


@admin.register(AccountRecovery)
class AccountRecoveryAdmin(admin.ModelAdmin):
    list_display = ("user", "created_at")
    readonly_fields = ("phrase_hash",)


@admin.register(PaystackDedicatedAccount)
class PaystackDedicatedAccountAdmin(admin.ModelAdmin):
    list_display = ("user", "bank_name", "account_number", "currency", "status", "created_at")
    search_fields = ("user__username", "user__email", "account_number", "customer_code")
    readonly_fields = (
        "customer_code",
        "account_name",
        "account_number",
        "bank_name",
        "bank_slug",
        "currency",
        "status",
        "consented_at",
        "provider_metadata",
        "created_at",
        "updated_at",
    )
