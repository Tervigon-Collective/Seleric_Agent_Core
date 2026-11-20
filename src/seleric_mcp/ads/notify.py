"""Approval notifications (D-239): email the brand's named approvers when an
action waits for a human. The link opens the /ads/admin confirm page, which
approves only on POST after the approver signs in with their personal key
(mail scanners that open links must not approve)."""

from __future__ import annotations

import asyncio
import json
import smtplib
from email.message import EmailMessage

import structlog

logger = structlog.get_logger()


class Notifier:
    def __init__(self, settings):
        self.s = settings

    def link(self, action_id: str) -> str:
        base = self.s.ads_admin_base_url or self.s.mcp_public_base_url
        return f"{base.rstrip('/')}/ads/admin/actions/{action_id}"

    def message(self, action: dict) -> EmailMessage | None:
        to = action["verdict"].get("approvers") or []
        if not to or not self.s.smtp_host:
            return None
        m = EmailMessage()
        m["Subject"] = f"[Seleric ads] Approval needed: {action['tool']} (brand {action['brand_id']})"
        m["From"] = self.s.smtp_from or self.s.smtp_user
        m["To"] = ", ".join(to)
        m.set_content(
            f"{action['requester']} ({action['requester_role']}) asks to run {action['tool']}.\n\n"
            f"Brand {action['brand_id']}, account {action['account_id']}, entity {action['entity_id']}\n"
            f"Change: {json.dumps(action['payload'], indent=2)}\n\n"
            f"Review, approve or reject (sign-in required): {self.link(action['action_id'])}\n"
            f"Expires {action['expires_at']}. Nothing has changed yet.\n")
        return m

    def _send(self, m: EmailMessage) -> None:
        with smtplib.SMTP(self.s.smtp_host, self.s.smtp_port, timeout=20) as smtp:
            smtp.starttls()
            if self.s.smtp_user:
                smtp.login(self.s.smtp_user, self.s.smtp_password)
            smtp.send_message(m)

    async def pending(self, action: dict) -> None:
        m = self.message(action)
        if m is None:
            logger.warning("ads_approval_not_emailed", action_id=action["action_id"],
                           reason="no approvers or ADS_SMTP_HOST unset")
            return
        await asyncio.to_thread(self._send, m)
        logger.info("ads_approval_emailed", action_id=action["action_id"], to=m["To"])
