"""Async client for the CoinGecko live price API (with TTL caching and resilient fallback)."""
from datetime import datetime
import time

import httpx
from django.conf import settings


class PriceUnavailable(Exception):
    """Raised when live prices can't be fetched and no cached data exists."""


# Curated top-25 fallback market catalog used only if CoinGecko is rate-limited (429) or unreachable.
FALLBACK_CATALOG = [
    {"coin_id": "bitcoin", "name": "Bitcoin", "symbol": "btc", "price": 64350.0, "change_24h": -0.45, "market_cap": 1294000000000.0, "market_cap_rank": 1},
    {"coin_id": "ethereum", "name": "Ethereum", "symbol": "eth", "price": 1805.0, "change_24h": -0.32, "market_cap": 220500000000.0, "market_cap_rank": 2},
    {"coin_id": "tether", "name": "Tether", "symbol": "usdt", "price": 1.0, "change_24h": 0.01, "market_cap": 140000000000.0, "market_cap_rank": 3},
    {"coin_id": "ripple", "name": "XRP", "symbol": "xrp", "price": 0.963, "change_24h": 0.75, "market_cap": 61200000000.0, "market_cap_rank": 4},
    {"coin_id": "binancecoin", "name": "BNB", "symbol": "bnb", "price": 585.40, "change_24h": 1.12, "market_cap": 84500000000.0, "market_cap_rank": 5},
    {"coin_id": "solana", "name": "Solana", "symbol": "sol", "price": 72.85, "change_24h": 1.95, "market_cap": 43100000000.0, "market_cap_rank": 6},
    {"coin_id": "usd-coin", "name": "USDC", "symbol": "usdc", "price": 1.0, "change_24h": 0.00, "market_cap": 56000000000.0, "market_cap_rank": 7},
    {"coin_id": "dogecoin", "name": "Dogecoin", "symbol": "doge", "price": 0.0589, "change_24h": 0.15, "market_cap": 9230000000.0, "market_cap_rank": 8},
    {"coin_id": "tron", "name": "TRON", "symbol": "trx", "price": 0.242, "change_24h": 0.84, "market_cap": 20800000000.0, "market_cap_rank": 9},
    {"coin_id": "cardano", "name": "Cardano", "symbol": "ada", "price": 0.1535, "change_24h": 0.52, "market_cap": 5760000000.0, "market_cap_rank": 10},
    {"coin_id": "chainlink", "name": "Chainlink", "symbol": "link", "price": 14.20, "change_24h": 2.34, "market_cap": 9100000000.0, "market_cap_rank": 11},
    {"coin_id": "avalanche-2", "name": "Avalanche", "symbol": "avax", "price": 19.65, "change_24h": -1.18, "market_cap": 8150000000.0, "market_cap_rank": 12},
    {"coin_id": "stellar", "name": "Stellar", "symbol": "xlm", "price": 0.278, "change_24h": 1.40, "market_cap": 8500000000.0, "market_cap_rank": 13},
    {"coin_id": "shiba-inu", "name": "Shiba Inu", "symbol": "shib", "price": 0.0000128, "change_24h": -0.92, "market_cap": 7540000000.0, "market_cap_rank": 14},
    {"coin_id": "sui", "name": "Sui", "symbol": "sui", "price": 2.35, "change_24h": 3.45, "market_cap": 7450000000.0, "market_cap_rank": 15},
    {"coin_id": "toncoin", "name": "Toncoin", "symbol": "ton", "price": 3.62, "change_24h": 0.68, "market_cap": 9000000000.0, "market_cap_rank": 16},
    {"coin_id": "litecoin", "name": "Litecoin", "symbol": "ltc", "price": 86.40, "change_24h": 0.42, "market_cap": 6520000000.0, "market_cap_rank": 17},
    {"coin_id": "polkadot", "name": "Polkadot", "symbol": "dot", "price": 4.18, "change_24h": -0.75, "market_cap": 6350000000.0, "market_cap_rank": 18},
    {"coin_id": "bitcoin-cash", "name": "Bitcoin Cash", "symbol": "bch", "price": 318.50, "change_24h": 1.05, "market_cap": 6310000000.0, "market_cap_rank": 19},
    {"coin_id": "uniswap", "name": "Uniswap", "symbol": "uni", "price": 6.45, "change_24h": -1.42, "market_cap": 3880000000.0, "market_cap_rank": 20},
    {"coin_id": "pepe", "name": "Pepe", "symbol": "pepe", "price": 0.0000074, "change_24h": 4.15, "market_cap": 3110000000.0, "market_cap_rank": 21},
    {"coin_id": "near", "name": "NEAR Protocol", "symbol": "near", "price": 2.68, "change_24h": 1.88, "market_cap": 3190000000.0, "market_cap_rank": 22},
    {"coin_id": "aptos", "name": "Aptos", "symbol": "apt", "price": 5.34, "change_24h": -0.61, "market_cap": 3100000000.0, "market_cap_rank": 23},
    {"coin_id": "matic-network", "name": "Polygon", "symbol": "pol", "price": 0.245, "change_24h": 0.91, "market_cap": 2450000000.0, "market_cap_rank": 24},
    {"coin_id": "cosmos", "name": "Cosmos Hub", "symbol": "atom", "price": 4.42, "change_24h": 0.34, "market_cap": 1730000000.0, "market_cap_rank": 25},
]


class PriceClient:
    FALLBACK_PRICES = {c["coin_id"]: c for c in FALLBACK_CATALOG}
    SYMBOL_TO_ID = {c["symbol"].lower(): c["coin_id"] for c in FALLBACK_CATALOG}

    def __init__(self):
        self._cache: dict[tuple, tuple[float, dict]] = {}
        self._single_cache: dict[tuple[str, str], dict] = {}
        self._market_cache: dict[tuple, tuple[float, list[dict]]] = {}
        self._search_cache: dict[tuple, tuple[float, list[dict]]] = {}

    def _fx_multiplier(self, vs: str) -> float:
        vs = vs.lower()
        if vs == "ngn":
            return float(getattr(settings, "NGN_USD_FALLBACK_RATE", 1600.0))
        return 1.0

    def _headers(self) -> dict[str, str]:
        headers = {"accept": "application/json"}
        if settings.COINGECKO_API_KEY:
            headers["x-cg-demo-api-key"] = settings.COINGECKO_API_KEY
        return headers

    def _format_market_row(self, row: dict, vs: str) -> dict:
        last_updated = None
        if row.get("last_updated"):
            try:
                last_updated = int(datetime.fromisoformat(row["last_updated"].replace("Z", "+00:00")).timestamp())
            except ValueError:
                last_updated = int(time.time())
        coin = {
            "coin_id": row["id"],
            "name": row.get("name") or row["id"].title(),
            "symbol": row.get("symbol") or row["id"][:4],
            "image": row.get("image"),
            "vs_currency": vs,
            "price": row.get("current_price"),
            "change_24h": row.get("price_change_percentage_24h"),
            "market_cap": row.get("market_cap"),
            "market_cap_rank": row.get("market_cap_rank"),
            "last_updated_at": last_updated,
        }
        if coin["price"] is not None:
            self._single_cache[(coin["coin_id"], vs)] = {
                "coin_id": coin["coin_id"],
                "vs_currency": vs,
                "price": float(coin["price"]),
                "change_24h": float(coin["change_24h"]) if coin["change_24h"] is not None else 0.0,
                "market_cap": float(coin["market_cap"]) if coin["market_cap"] is not None else 0.0,
                "last_updated_at": last_updated or int(time.time()),
            }
        return coin

    def _fallback_market_rows(self, vs: str, page: int = 1, per_page: int = 100) -> list[dict]:
        mult = self._fx_multiplier(vs)
        now = int(time.time())
        start = (max(page, 1) - 1) * per_page
        end = start + per_page
        rows = []
        for item in FALLBACK_CATALOG[start:end]:
            cached = self._single_cache.get((item["coin_id"], vs))
            price = cached["price"] if cached else round(item["price"] * mult, 8)
            change_24h = cached["change_24h"] if cached else item["change_24h"]
            market_cap = cached["market_cap"] if cached else round(item["market_cap"] * mult, 2)
            rows.append({
                "coin_id": item["coin_id"],
                "name": item["name"],
                "symbol": item["symbol"],
                "image": None,
                "vs_currency": vs,
                "price": price,
                "change_24h": change_24h,
                "market_cap": market_cap,
                "market_cap_rank": item["market_cap_rank"],
                "last_updated_at": now,
            })
        return rows

    async def get_prices(self, coin_ids, vs: str | None = None) -> dict[str, dict]:
        vs = (vs or settings.DEFAULT_VS_CURRENCY).lower()
        ids = sorted({self.SYMBOL_TO_ID.get(c.strip().lower(), c.strip().lower()) for c in coin_ids if c.strip()})
        if not ids:
            return {}

        key = (tuple(ids), vs)
        cached = self._cache.get(key)
        if cached and time.monotonic() - cached[0] < settings.PRICE_CACHE_TTL:
            return cached[1]

        params = {
            "ids": ",".join(ids),
            "vs_currencies": vs,
            "include_market_cap": "true",
            "include_24hr_change": "true",
            "include_last_updated_at": "true",
        }
        raw = None
        http_failed = False
        try:
            async with httpx.AsyncClient(
                base_url=settings.COINGECKO_BASE_URL, headers=self._headers(), timeout=10
            ) as client:
                resp = await client.get("/simple/price", params=params)
                resp.raise_for_status()
                raw = resp.json()
        except (httpx.HTTPError, ValueError):
            http_failed = True
            raw = None

        if raw is not None and not http_failed:
            data = {}
            now = int(time.time())
            for coin_id, v in raw.items():
                if v.get(vs) is None:
                    continue
                coin_data = {
                    "coin_id": coin_id,
                    "vs_currency": vs,
                    "price": float(v.get(vs)),
                    "change_24h": float(v.get(f"{vs}_24h_change")) if v.get(f"{vs}_24h_change") is not None else 0.0,
                    "market_cap": float(v.get(f"{vs}_market_cap")) if v.get(f"{vs}_market_cap") is not None else 0.0,
                    "last_updated_at": v.get("last_updated_at") or now,
                }
                data[coin_id] = coin_data
                self._single_cache[(coin_id, vs)] = coin_data

            if data or not any(c in self.FALLBACK_PRICES for c in ids):
                self._cache[key] = (time.monotonic(), data)
                return data

        # Fallback 1: stale cache for the exact key
        if cached:
            return cached[1]

        # Fallback 2: individual coin cache, DB snapshots, or baseline reference
        fallback_data = {}
        now = int(time.time())
        mult = self._fx_multiplier(vs)
        for coin in ids:
            single_key = (coin, vs)
            if single_key in self._single_cache:
                fallback_data[coin] = self._single_cache[single_key]
                continue
            if (coin, "usd") in self._single_cache and vs != "usd":
                usd_item = self._single_cache[(coin, "usd")]
                fallback_data[coin] = {
                    **usd_item,
                    "vs_currency": vs,
                    "price": round(usd_item["price"] * mult, 8),
                    "market_cap": round((usd_item["market_cap"] or 0.0) * mult, 2),
                }
                continue
            try:
                from market.models import PriceSnapshot
                latest_snap = await PriceSnapshot.objects.filter(coin_id=coin, vs_currency=vs).order_by("-captured_at").afirst()
                if latest_snap:
                    fallback_data[coin] = {
                        "coin_id": coin,
                        "vs_currency": vs,
                        "price": float(latest_snap.price),
                        "change_24h": float(latest_snap.change_24h) if latest_snap.change_24h is not None else 0.0,
                        "market_cap": float(latest_snap.market_cap) if latest_snap.market_cap is not None else 0.0,
                        "last_updated_at": int(latest_snap.captured_at.timestamp()),
                    }
                    continue
            except Exception:
                pass
            if coin in self.FALLBACK_PRICES:
                fb = self.FALLBACK_PRICES[coin]
                fallback_data[coin] = {
                    "coin_id": coin,
                    "vs_currency": vs,
                    "price": round(fb["price"] * mult, 8),
                    "change_24h": fb["change_24h"],
                    "market_cap": round(fb["market_cap"] * mult, 2),
                    "last_updated_at": now,
                }

        if fallback_data:
            self._cache[key] = (time.monotonic(), fallback_data)
            return fallback_data

        if not http_failed:
            return {}
        raise PriceUnavailable("Price provider currently unavailable and no cached data exists.")

    async def get_market_page(self, page: int = 1, per_page: int = 100, vs: str | None = None):
        """Return one live, market-cap-ranked page from CoinGecko with TTL cache and resilient fallback."""
        vs = (vs or settings.DEFAULT_VS_CURRENCY).lower()
        page = max(page, 1)
        per_page = min(max(per_page, 1), 250)
        cache_key = (page, per_page, vs)
        cached = self._market_cache.get(cache_key)
        ttl = max(settings.PRICE_CACHE_TTL, 45)
        if cached and time.monotonic() - cached[0] < ttl:
            return cached[1]

        params = {
            "vs_currency": vs,
            "order": "market_cap_desc",
            "per_page": per_page,
            "page": page,
            "sparkline": "false",
            "price_change_percentage": "24h",
        }
        try:
            async with httpx.AsyncClient(base_url=settings.COINGECKO_BASE_URL, headers=self._headers(), timeout=15) as client:
                response = await client.get("/coins/markets", params=params)
                response.raise_for_status()
                rows = response.json()
            formatted = [self._format_market_row(row, vs) for row in rows if row.get("id")]
            if formatted:
                self._market_cache[cache_key] = (time.monotonic(), formatted)
                return formatted
        except (httpx.HTTPError, ValueError):
            pass

        if cached:
            return cached[1]
        return self._fallback_market_rows(vs, page=page, per_page=per_page)

    async def search_markets(self, query: str, vs: str | None = None):
        """Search CoinGecko's complete coin catalogue with caching and local fallback."""
        q = query.strip()
        if not q:
            return []
        vs = (vs or settings.DEFAULT_VS_CURRENCY).lower()
        cache_key = (q.lower(), vs)
        cached = self._search_cache.get(cache_key)
        if cached and time.monotonic() - cached[0] < 60:
            return cached[1]

        try:
            async with httpx.AsyncClient(base_url=settings.COINGECKO_BASE_URL, headers=self._headers(), timeout=15) as client:
                search_response = await client.get("/search", params={"query": q})
                search_response.raise_for_status()
                coins = search_response.json().get("coins", [])[:50]
                ids = [coin["id"] for coin in coins]
                if not ids:
                    return []
                market_response = await client.get("/coins/markets", params={
                    "vs_currency": vs,
                    "ids": ",".join(ids),
                    "order": "market_cap_desc",
                    "per_page": 50,
                    "page": 1,
                    "sparkline": "false",
                    "price_change_percentage": "24h",
                })
                market_response.raise_for_status()
                rows = market_response.json()
            formatted = [self._format_market_row(row, vs) for row in rows if row.get("id")]
            self._search_cache[cache_key] = (time.monotonic(), formatted)
            return formatted
        except (httpx.HTTPError, ValueError):
            pass

        if cached:
            return cached[1]

        # Local fallback: filter any cached market pages + fallback catalog
        ql = q.lower()
        pool: dict[str, dict] = {}
        for item in self._fallback_market_rows(vs, page=1, per_page=100):
            pool[item["coin_id"]] = item
        for (_, _, cached_vs), (_, items) in self._market_cache.items():
            if cached_vs == vs:
                for item in items:
                    pool[item["coin_id"]] = item

        matches = [
            item for item in pool.values()
            if ql in item["coin_id"].lower()
            or ql in (item.get("name") or "").lower()
            or ql in (item.get("symbol") or "").lower()
        ]
        matches.sort(key=lambda x: x.get("market_cap_rank") or 999999)
        return matches


price_client = PriceClient()
