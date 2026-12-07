from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

import httpx

from app.config import Settings

logger = logging.getLogger("order-middleware.salesforce")


@dataclass
class SalesforceToken:
    access_token: str
    instance_url: str
    expires_at: float


class SalesforceClient:
    """Minimal Salesforce client for server-to-server status push.

    Supports:
    - JWT Bearer OAuth token exchange
    - Platform Event publish (recommended)
    - Direct Order record update (simple alternative)

    This is intentionally lightweight for demo/middleware use.
    """

    def __init__(self, settings: Settings):
        self.settings = settings
        self._token: Optional[SalesforceToken] = None

    def is_configured_for_push(self) -> bool:
        mode = self.settings.salesforce_callback_mode
        if mode in ("none", "webhook"):
            return False
        return bool(self.settings.sf_client_id and self.settings.sf_username and self._get_private_key())

    def _get_private_key(self) -> str:
        key = (self.settings.sf_private_key or "").strip()
        if key:
            return key
        path = (self.settings.sf_private_key_file or "").strip()
        if path:
            p = Path(path)
            if p.exists():
                return p.read_text(encoding="utf-8")
        return ""

    def _build_jwt_assertion(self) -> str:
        private_key = self._get_private_key()
        if not private_key:
            raise ValueError("Salesforce private key is not configured (SF_PRIVATE_KEY or SF_PRIVATE_KEY_FILE)")

        try:
            import jwt  # PyJWT
        except ImportError as exc:
            raise RuntimeError(
                "PyJWT is required for Salesforce JWT Bearer auth. Install dependencies from requirements.txt."
            ) from exc

        now = int(time.time())
        payload = {
            "iss": self.settings.sf_client_id,
            "sub": self.settings.sf_username,
            "aud": self.settings.sf_login_url,
            "exp": now + 180,  # 3 minutes
        }
        return jwt.encode(payload, private_key, algorithm="RS256")

    def _get_access_token(self) -> SalesforceToken:
        if self._token and self._token.expires_at > time.time() + 30:
            return self._token

        assertion = self._build_jwt_assertion()
        token_url = f"{self.settings.sf_login_url}/services/oauth2/token"
        data = {
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": assertion,
        }
        with httpx.Client(timeout=self.settings.sf_timeout_seconds) as client:
            resp = client.post(token_url, data=data)

        if resp.status_code >= 400:
            raise RuntimeError(f"Salesforce token request failed ({resp.status_code}): {resp.text}")

        body = resp.json()
        access_token = body.get("access_token")
        instance_url = body.get("instance_url")
        if not access_token or not instance_url:
            raise RuntimeError(f"Salesforce token response missing access_token/instance_url: {body}")

        # Salesforce doesn't always return expires_in for JWT bearer; cache conservatively.
        self._token = SalesforceToken(
            access_token=access_token,
            instance_url=instance_url.rstrip("/"),
            expires_at=time.time() + 10 * 60,
        )
        return self._token

    def _auth_headers(self, token: SalesforceToken) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {token.access_token}",
            "Content-Type": "application/json",
        }

    def publish_platform_event(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        token = self._get_access_token()
        url = (
            f"{token.instance_url}/services/data/{self.settings.sf_api_version}/sobjects/"
            f"{self.settings.sf_platform_event_name}"
        )
        with httpx.Client(timeout=self.settings.sf_timeout_seconds) as client:
            resp = client.post(url, json=payload, headers=self._auth_headers(token))

        if resp.status_code >= 400:
            raise RuntimeError(f"Salesforce platform event publish failed ({resp.status_code}): {resp.text}")
        return resp.json() if resp.content else {"status_code": resp.status_code}

    def update_order_record(self, salesforce_order_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Direct update of an Order record (simple alternative to Platform Events)."""
        token = self._get_access_token()
        url = (
            f"{token.instance_url}/services/data/{self.settings.sf_api_version}/sobjects/"
            f"{self.settings.sf_order_object}/{salesforce_order_id}"
        )
        with httpx.Client(timeout=self.settings.sf_timeout_seconds) as client:
            resp = client.patch(url, json=payload, headers=self._auth_headers(token))

        if resp.status_code >= 400:
            raise RuntimeError(f"Salesforce order update failed ({resp.status_code}): {resp.text}")
        # PATCH often returns 204 No Content
        return {"status_code": resp.status_code, "success": True}

    def push_order_status_update(self, order: Dict[str, Any], correlation_id: str, event_type: str) -> Dict[str, Any]:
        """Push an order status update to Salesforce based on configured mode."""
        mode = self.settings.salesforce_callback_mode

        if mode in ("none", "webhook"):
            return {"skipped": True, "reason": f"salesforce_callback_mode={mode}"}

        if not self.is_configured_for_push():
            return {
                "skipped": True,
                "reason": "Salesforce push mode selected but SF_CLIENT_ID/SF_USERNAME/private key are not fully configured.",
            }

        if mode == "platform_event":
            # Default field names - adjust in Salesforce or extend mapping as needed.
            payload = {
                "External_Order_Id__c": order.get("external_order_id"),
                "Middleware_Order_Id__c": order.get("order_id"),
                "Status__c": order.get("status"),
                "Correlation_Id__c": correlation_id,
                "Event_Type__c": event_type,
                "Message__c": f"Order {order.get('order_id')} status changed to {order.get('status')}",
            }
            result = self.publish_platform_event(payload)
            return {"skipped": False, "mode": mode, "result": result}

        if mode == "direct_update":
            sf_order_id = order.get("external_order_id")
            if not sf_order_id:
                return {"skipped": True, "reason": "direct_update requires order.external_order_id (Salesforce Order Id)"}

            # Default field names - customize for your org.
            payload = {
                "Status": order.get("status"),
                "Description": f"Middleware status: {order.get('status')} (correlation={correlation_id})",
            }
            result = self.update_order_record(sf_order_id, payload)
            return {"skipped": False, "mode": mode, "result": result}

        return {"skipped": True, "reason": f"Unknown SALESFORCE_CALLBACK_MODE: {mode}"}
