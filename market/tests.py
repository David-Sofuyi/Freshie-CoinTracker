from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, TransactionTestCase

from api import poller
from api.portfolio import valuate
from api.price_client import PriceClient
from market.models import PriceAlert, PriceSnapshot

User = get_user_model()


def price(coin, value, vs="usd"):
    return {"coin_id": coin, "vs_currency": vs, "price": value, "change_24h": 1.234567, "market_cap": 1e9}


class PortfolioTests(SimpleTestCase):
    def test_profit_and_loss(self):
        holdings = [
            SimpleNamespace(coin_id="bitcoin", amount=Decimal("2"), avg_buy_price=Decimal("100")),
            SimpleNamespace(coin_id="ethereum", amount=Decimal("10"), avg_buy_price=Decimal("5")),
        ]
        result = valuate(holdings, {"bitcoin": price("bitcoin", 150)}, "usd")
        btc, eth = result["holdings"]
        self.assertEqual(btc["value"], Decimal("300"))
        self.assertEqual(btc["pnl"], Decimal("100"))
        self.assertEqual(btc["pnl_pct"], Decimal("50.00"))
        self.assertIsNone(eth["value"])  # no live price -> excluded from totals
        self.assertEqual(result["total_value"], Decimal("300"))
        self.assertEqual(result["total_cost"], Decimal("200"))


class PollerTests(TestCase):
    async def test_alert_above_triggers(self):
        user = await User.objects.acreate(username="alice")
        alert = await PriceAlert.objects.acreate(
            user=user, coin_id="bitcoin", direction="above", target_price=Decimal("100")
        )
        await poller.check_alerts({"bitcoin": price("bitcoin", 101.5)})
        await alert.arefresh_from_db()
        self.assertTrue(alert.triggered)
        self.assertIsNotNone(alert.triggered_at)

    async def test_alert_not_triggered_below_target(self):
        user = await User.objects.acreate(username="bob")
        alert = await PriceAlert.objects.acreate(
            user=user, coin_id="bitcoin", direction="above", target_price=Decimal("100")
        )
        await poller.check_alerts({"bitcoin": price("bitcoin", 99)})
        await alert.arefresh_from_db()
        self.assertFalse(alert.triggered)

    async def test_snapshots_are_stored(self):
        await poller.store_snapshots({"bitcoin": price("bitcoin", 65000.5)})
        snap = await PriceSnapshot.objects.aget(coin_id="bitcoin")
        self.assertEqual(snap.price, Decimal("65000.5"))
        self.assertEqual(snap.change_24h, Decimal("1.2346"))


class FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class FakeAsyncClient:
    payload = {}

    def __init__(self, *a, **kw):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, path, params=None):
        return FakeResponse(self.payload)


class PriceClientTests(SimpleTestCase):
    async def test_parses_coingecko_response(self):
        FakeAsyncClient.payload = {
            "bitcoin": {"usd": 65000, "usd_24h_change": 2.5, "usd_market_cap": 1.2e12, "last_updated_at": 1700000000}
        }
        with patch("api.price_client.httpx.AsyncClient", FakeAsyncClient):
            data = await PriceClient().get_prices(["Bitcoin"], "usd")
        self.assertEqual(data["bitcoin"]["price"], 65000)
        self.assertEqual(data["bitcoin"]["change_24h"], 2.5)

    async def test_unknown_coin_is_omitted(self):
        FakeAsyncClient.payload = {}
        with patch("api.price_client.httpx.AsyncClient", FakeAsyncClient):
            data = await PriceClient().get_prices(["notacoin"], "usd")
        self.assertEqual(data, {})


class AuthApiTests(TransactionTestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        from config.asgi import application
        self.client = TestClient(application)

    def test_register_and_get_me(self):
        res = self.client.post("/api/auth/register", json={
            "username": "charlie",
            "password": "StrongPassword789!",
            "email": "charlie@example.com"
        })
        self.assertEqual(res.status_code, 201)
        data = res.json()
        self.assertIn("token", data)
        self.assertEqual(data["username"], "charlie")
        token = data["token"]

        # Test auth/me
        res_me = self.client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(res_me.status_code, 200)
        self.assertEqual(res_me.json()["username"], "charlie")

        # Test login
        res_login = self.client.post("/api/auth/token", json={
            "username": "charlie",
            "password": "StrongPassword789!"
        })
        self.assertEqual(res_login.status_code, 200)
        self.assertEqual(res_login.json()["token"], token)

    def test_register_email_and_forgot_password_code_flow(self):
        import re
        from django.core import mail
        from django.test import override_settings

        with override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"):
            mail.outbox.clear()
            res = self.client.post("/api/auth/register", json={
                "username": "emailuser",
                "password": "InitialPassword123!",
                "email": "emailuser@example.com",
            })
            self.assertEqual(res.status_code, 201)
            self.assertTrue(res.json()["email_notification_sent"])
            self.assertEqual(len(mail.outbox), 1)
            self.assertIn("Freshie CoinTracker", mail.outbox[0].subject)

            # Request forgot-password reset code
            res_forgot = self.client.post("/api/auth/password/forgot", json={"email": "emailuser@example.com"})
            self.assertEqual(res_forgot.status_code, 202)
            self.assertEqual(len(mail.outbox), 2)
            match = re.search(r"\b(\d{6})\b", mail.outbox[1].body)
            self.assertIsNotNone(match)
            code = match.group(1)

            # Reset password using the 6-digit code
            res_reset = self.client.post("/api/auth/password/reset", json={
                "email": "emailuser@example.com",
                "code": code,
                "new_password": "BrandNewPassword456!",
            })
            self.assertEqual(res_reset.status_code, 200)

            # Login with new password succeeds
            res_login = self.client.post("/api/auth/token", json={
                "username": "emailuser",
                "password": "BrandNewPassword456!",
            })
            self.assertEqual(res_login.status_code, 200)

    def test_funding_trading_coin_transfer_and_admin_monitor(self):
        from django.test import override_settings
        from api.price_client import price_client

        # Create admin user + two regular users
        admin_user = User.objects.create_superuser("superadmin", "admin@example.com", "AdminPass123!")
        admin_token = self.client.post("/api/auth/token", json={"username": "superadmin", "password": "AdminPass123!"}).json()["token"]
        admin_headers = {"Authorization": f"Bearer {admin_token}"}

        alice_res = self.client.post("/api/auth/register", json={
            "username": "alice_trader",
            "password": "TraderPassword123!",
            "email": "alice_trader@example.com",
        })
        alice_token = alice_res.json()["token"]
        alice_headers = {"Authorization": f"Bearer {alice_token}"}

        bob_res = self.client.post("/api/auth/register", json={
            "username": "bob_receiver",
            "password": "TraderPassword123!",
            "email": "bob_receiver@example.com",
        })
        bob_token = bob_res.json()["token"]
        bob_headers = {"Authorization": f"Bearer {bob_token}"}

        # 1. Fund via Paystack sandbox
        with override_settings(PAYSTACK_DEMO_MODE=True):
            dep = self.client.post("/api/wallets/deposit", json={"amount": "1000.00", "currency": "USD"}, headers=alice_headers)
            self.assertEqual(dep.status_code, 201)
            dep_ref = dep.json()["reference"]
            ver = self.client.post(f"/api/wallets/deposit/verify/{dep_ref}", headers=alice_headers)
            self.assertEqual(ver.status_code, 200)
            self.assertEqual(ver.json()["status"], "success")

        # 2. Fund via Bank Transfer + Admin Approval
        bt = self.client.post("/api/wallets/deposit/bank-transfer", json={
            "amount": "500.00",
            "currency": "USD",
            "sender_name": "Alice Trader",
            "bank_reference": "NIP-998877",
        }, headers=alice_headers)
        self.assertEqual(bt.status_code, 201)
        bt_ref = bt.json()["reference"]
        self.assertEqual(bt.json()["status"], "pending")

        # Regular user cannot access admin endpoints
        self.assertEqual(self.client.get("/api/admin/overview", headers=alice_headers).status_code, 403)

        # Admin approves bank transfer
        approve = self.client.post(f"/api/admin/deposits/{bt_ref}/approve", headers=admin_headers)
        self.assertEqual(approve.status_code, 200)
        self.assertEqual(approve.json()["status"], "success")

        # Verify Alice USD wallet balance is now 1500.00
        wallets = {w["currency"]: Decimal(w["balance"]) for w in self.client.get("/api/wallets", headers=alice_headers).json()}
        self.assertEqual(wallets["USD"], Decimal("1500.00"))

        # 3. Buy coin (mock price = $50,000 for bitcoin)
        async def fake_prices(ids, vs=None):
            return {"bitcoin": {"coin_id": "bitcoin", "vs_currency": (vs or "usd"), "price": 50000.0, "change_24h": 1.5, "market_cap": 1e12, "last_updated_at": 1700000000}}

        with patch.object(price_client, "get_prices", side_effect=fake_prices):
            buy = self.client.post("/api/trades", json={
                "side": "buy",
                "coin_id": "bitcoin",
                "fiat_amount": "1000.00",
                "quote_currency": "USD",
            }, headers=alice_headers)
            self.assertEqual(buy.status_code, 201)
            self.assertEqual(Decimal(buy.json()["coin_balance"]), Decimal("0.02000000"))

            # 4. Transfer 0.005 BTC from Alice to Bob
            tr = self.client.post("/api/crypto/transfer", json={
                "recipient": "bob_receiver",
                "coin_id": "bitcoin",
                "amount": "0.005",
                "note": "Payment",
            }, headers=alice_headers)
            self.assertEqual(tr.status_code, 201)

            # 5. Sell 0.005 BTC from Alice
            sell = self.client.post("/api/trades", json={
                "side": "sell",
                "coin_id": "bitcoin",
                "amount": "0.005",
                "quote_currency": "USD",
            }, headers=alice_headers)
            self.assertEqual(sell.status_code, 201)
            self.assertEqual(Decimal(sell.json()["coin_balance"]), Decimal("0.01000000"))

            # Verify Bob received 0.005 BTC
            bob_port = self.client.get("/api/portfolio", headers=bob_headers).json()
            self.assertEqual(len(bob_port["holdings"]), 1)
            self.assertEqual(Decimal(bob_port["holdings"][0]["amount"]), Decimal("0.005"))

        # 6. Admin monitor overview & accounts list
        overview = self.client.get("/api/admin/overview", headers=admin_headers).json()
        self.assertGreaterEqual(overview["total_users"], 3)
        self.assertEqual(overview["total_trades"], 2)
        self.assertEqual(overview["total_coin_transfers"], 1)

        accounts = self.client.get("/api/admin/accounts", headers=admin_headers).json()
        usernames = [a["username"] for a in accounts]
        self.assertIn("alice_trader", usernames)
        self.assertIn("bob_receiver", usernames)

        # 7. Admin monitor page renders HTML
        res_adm_page = self.client.get("/admin-monitor/")
        self.assertEqual(res_adm_page.status_code, 200)
        self.assertIn("Admin Account Monitor", res_adm_page.text)

    def test_receive_coin_address_edge_cases_and_clean_dashboard(self):
        from django.test import override_settings
        from api.price_client import price_client

        # Verify main app HTML has NO admin or API docs links and HAS theme toggle
        dash = self.client.get("/")
        self.assertEqual(dash.status_code, 200)
        self.assertNotIn("/api/docs", dash.text)
        self.assertNotIn("/admin/", dash.text)
        self.assertNotIn("/admin-monitor/", dash.text)
        self.assertIn("toggleTheme()", dash.text)
        self.assertIn("openReceiveModal()", dash.text)

        # Register two users
        r1 = self.client.post("/api/auth/register", json={
            "username": "sender_one", "password": "StrongPassword123!", "email": "sender1@example.com"
        })
        r2 = self.client.post("/api/auth/register", json={
            "username": "receiver_two", "password": "StrongPassword123!", "email": "receiver2@example.com"
        })
        h1 = {"Authorization": f"Bearer {r1.json()['token']}"}
        h2 = {"Authorization": f"Bearer {r2.json()['token']}"}

        # Check receive address & lookup
        rec_info = self.client.get("/api/crypto/receive-info", headers=h2).json()
        rec_addr = rec_info["receive_address"]
        self.assertTrue(rec_addr.startswith("FCT-"))

        lookup = self.client.get(f"/api/users/lookup?q={rec_addr}", headers=h1)
        self.assertEqual(lookup.status_code, 200)
        self.assertEqual(lookup.json()["username"], "receiver_two")

        # Edge case: self lookup rejected
        self_lookup = self.client.get("/api/users/lookup?q=sender_one", headers=h1)
        self.assertEqual(self_lookup.status_code, 400)

        # Edge case: invalid/negative deposit returns clean string detail (not raw Pydantic object array)
        bad_dep = self.client.post("/api/wallets/deposit", json={"amount": "-50", "currency": "USD"}, headers=h1)
        self.assertEqual(bad_dep.status_code, 422)
        self.assertIsInstance(bad_dep.json()["detail"], str)

        # Fund sender via Paystack sandbox, buy BTC, transfer via FCT receive address
        with override_settings(PAYSTACK_DEMO_MODE=True):
            dep = self.client.post("/api/wallets/deposit", json={"amount": "500.00", "currency": "USD"}, headers=h1)
            self.client.post(f"/api/wallets/deposit/verify/{dep.json()['reference']}", headers=h1)

        async def fake_prices(ids, vs=None):
            return {"bitcoin": {"coin_id": "bitcoin", "vs_currency": (vs or "usd"), "price": 50000.0, "change_24h": 1.0, "market_cap": 1e12, "last_updated_at": 1700000000}}

        with patch.object(price_client, "get_prices", side_effect=fake_prices):
            buy = self.client.post("/api/trades", json={"side": "buy", "coin_id": "bitcoin", "fiat_amount": "500.00", "quote_currency": "USD"}, headers=h1)
            self.assertEqual(buy.status_code, 201)

            # Edge case: self-transfer rejected
            bad_self = self.client.post("/api/crypto/transfer", json={"recipient": "sender_one", "coin_id": "bitcoin", "amount": "0.001"}, headers=h1)
            self.assertEqual(bad_self.status_code, 400)

            # Edge case: over-balance transfer rejected
            bad_over = self.client.post("/api/crypto/transfer", json={"recipient": rec_addr, "coin_id": "bitcoin", "amount": "99"}, headers=h1)
            self.assertEqual(bad_over.status_code, 400)

            # Valid transfer using FCT receive address
            ok_tx = self.client.post("/api/crypto/transfer", json={"recipient": rec_addr, "coin_id": "bitcoin", "amount": "0.004", "note": "Gift"}, headers=h1)
            self.assertEqual(ok_tx.status_code, 201)

        # Receiver sees incoming coin in /api/crypto/receive-info
        rec_after = self.client.get("/api/crypto/receive-info", headers=h2).json()
        self.assertEqual(len(rec_after["received_transactions"]), 1)
        self.assertEqual(rec_after["received_transactions"][0]["sender"], "sender_one")
        self.assertEqual(Decimal(rec_after["received_transactions"][0]["amount"]), Decimal("0.004"))

    def test_django_admin_save_model_credits_deposit_idempotently(self):
        from django.contrib.admin.sites import AdminSite
        from django.contrib.messages.storage.fallback import FallbackStorage
        from django.test import RequestFactory
        from market.admin import WalletTransactionAdmin
        from market.models import WalletTransaction
        from api.wallet import balance, get_wallet, submit_bank_transfer_deposit

        u = User.objects.create_user("manual_admin_user", "mau@example.com", "StrongPassword123!")
        tx = submit_bank_transfer_deposit(u, "NGN", Decimal("12345.00"), "Manual User", "NIP-123", "BTD-MANUAL-1")
        self.assertEqual(balance(get_wallet(u, "NGN")), Decimal("0"))

        req = RequestFactory().post("/admin/market/wallettransaction/1/change/")
        req.user = u
        setattr(req, "session", "session")
        setattr(req, "_messages", FallbackStorage(req))

        ma = WalletTransactionAdmin(WalletTransaction, AdminSite())
        tx.status = WalletTransaction.SUCCESS
        ma.save_model(req, tx, None, True)
        self.assertEqual(balance(get_wallet(u, "NGN")), Decimal("12345.00"))

        # Saving again must NOT double-credit
        ma.save_model(req, tx, None, True)
        self.assertEqual(balance(get_wallet(u, "NGN")), Decimal("12345.00"))
