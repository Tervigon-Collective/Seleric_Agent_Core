"""Ads v2 composition root (D-239): store, brand_envs, platform adapters,
gateway and notifier, built once per server."""

from __future__ import annotations

import structlog

from ..gateway.auth import request_caller
from .brand_envs import BrandEnvs
from .gateway import AdsGateway, Caller
from .google import tools as google_tools
from .meta import tools as meta_tools
from .meta.vendor import api as meta_api
from .notify import Notifier
from .store import AdsStore

logger = structlog.get_logger()


class AdsService:
    def __init__(self, settings, db, audit, brand_loader=None):
        self.settings = settings
        self.store = AdsStore(db)
        self.envs = BrandEnvs(settings, loader=brand_loader)
        meta_api.META_GRAPH_API_VERSION = settings.meta_api_version
        meta_api.META_GRAPH_API_BASE = f"https://graph.facebook.com/{settings.meta_api_version}"
        self.meta = meta_tools.MetaAdapter(self.envs, settings.ads_default_brand)
        self.google = google_tools.GoogleAdapter(self.envs, settings)
        self.notifier = Notifier(settings)
        self.gateway = AdsGateway(
            store=self.store, audit=audit, adapters={"meta": self.meta, "google": self.google},
            kill_env=not settings.write_enabled, dry_run_env=settings.ads_dry_run,
            notify=self.notifier.pending)
        from .meta import extra as meta_extra

        for spec in [*meta_tools.write_specs().values(), *meta_extra.write_specs(meta_tools._created_id).values(),
                     *google_tools.write_specs().values()]:
            self.gateway.register(spec)

    def caller(self) -> Caller:
        c = request_caller(self.settings)
        return Caller(id=c["id"], role=c["role"], scopes=frozenset(c["scopes"]), email=c.get("email"))
