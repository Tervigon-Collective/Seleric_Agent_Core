"""Per-brand ad platform credentials from Postgres ``core.brand_envs`` (D-239):
the same rows the mage-ai loaders use. Active rows only, cached 5 minutes.
Token values are never logged or returned to callers.
"""

from __future__ import annotations

import asyncio
import time

import psycopg2
from psycopg2.extras import RealDictCursor

TTL_S = 300


def norm_meta_account(account_id: str | None) -> str | None:
    if not account_id:
        return None
    a = str(account_id).strip()
    return a if a.startswith("act_") else f"act_{a}"


def norm_google_customer(customer_id: str | None) -> str | None:
    return str(customer_id).replace("-", "").strip() if customer_id else None


class BrandEnvs:
    def __init__(self, settings, loader=None):
        self._settings = settings
        self._loader = loader or self._query  # tests inject rows
        self._cache: dict[str, tuple[float, list[dict]]] = {}

    def _dsn(self) -> str:
        s = self._settings
        return s.pg_dsn or f"postgresql://{s.pg_user}:{s.pg_password}@{s.pg_host}:{s.pg_port}/{s.pg_dbname}"

    def _query(self, platform: str) -> list[dict]:
        schema = getattr(self._settings, "pg_schema", "") or "core"
        conn = psycopg2.connect(self._dsn(), connect_timeout=self._settings.pg_connect_timeout)
        try:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    f"SELECT brand_id, company_id, account_id, access_token, refresh_token, extra_data "
                    f"FROM {schema}.brand_envs WHERE platform = %s AND is_active = true "
                    f"ORDER BY updated_at DESC", (platform,))
                return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    async def rows(self, platform: str) -> list[dict]:
        hit = self._cache.get(platform)
        if hit and time.monotonic() - hit[0] < TTL_S:
            return hit[1]
        rows = await asyncio.to_thread(self._loader, platform)
        norm = norm_meta_account if platform == "meta" else norm_google_customer
        for r in rows:
            r["account_id"] = norm(r.get("account_id"))
            r["brand_id"] = None if r.get("brand_id") is None else str(r["brand_id"])
        self._cache[platform] = (time.monotonic(), rows)
        return rows

    async def by_account(self, platform: str, account_id: str | None) -> dict | None:
        norm = norm_meta_account if platform == "meta" else norm_google_customer
        acc = norm(account_id)
        return next((r for r in await self.rows(platform) if acc and r["account_id"] == acc), None)

    async def by_brand(self, platform: str, brand_id: str | None) -> dict | None:
        return next((r for r in await self.rows(platform) if brand_id and r["brand_id"] == str(brand_id)), None)

    async def accounts(self, platform: str) -> dict[str, str]:
        """account_id -> brand_id for every active row."""
        return {r["account_id"]: r["brand_id"] for r in await self.rows(platform) if r["account_id"]}
