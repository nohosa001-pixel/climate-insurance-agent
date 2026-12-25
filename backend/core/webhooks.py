"""
Non-blocking Webhook Alert Dispatcher for Trade Climate Oracle.
Pushes HMAC-SHA256 signed alerts to registered trade consumers (EUDR, Minerals Oracle)
whenever an asset enters REROUTE or HOLD_COMPLIANCE.
"""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import hmac
import json
import logging
import threading
import uuid
from typing import Any, Callable, Dict, List, Optional
import requests

logger = logging.getLogger("trade_climate_oracle.webhooks")

ALERT_TRIGGER_ACTIONS = {"REROUTE", "HOLD_COMPLIANCE"}


class WebhookDispatcher:
    """Manages webhook subscriptions and non-blocking signed alert delivery."""

    def __init__(self, timeout_seconds: float = 3.0, sender: Optional[Callable[..., Any]] = None):
        self.timeout_seconds = timeout_seconds
        self._sender = sender or requests.post
        self._lock = threading.Lock()
        self._webhooks: Dict[str, Dict[str, Any]] = {}
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="oracle-webhook")
        self.dispatched_count = 0
        self.failed_count = 0

    def register(self, url: str, events: Optional[List[str]] = None, secret: Optional[str] = None) -> Dict[str, Any]:
        webhook_id = f"WH-{uuid.uuid4().hex[:8].upper()}"
        target_events = [e.upper() for e in (events or list(ALERT_TRIGGER_ACTIONS))]
        record = {
            "webhook_id": webhook_id,
            "url": url,
            "events": target_events,
            "has_secret": bool(secret),
            "_secret": secret or "",
        }
        with self._lock:
            self._webhooks[webhook_id] = record
        return self._public_view(record)

    def list_webhooks(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [self._public_view(w) for w in self._webhooks.values()]

    def delete(self, webhook_id: str) -> bool:
        with self._lock:
            return self._webhooks.pop(webhook_id, None) is not None

    def notify_if_needed(self, assessment: Dict[str, Any], sync: bool = False) -> int:
        """Dispatch alert to matching webhooks if trade_action is critical."""
        action = assessment.get("trade_action", "CLEAR")
        with self._lock:
            targets = [w for w in self._webhooks.values() if action in w["events"]]

        if not targets:
            return 0

        payload = {
            "event": f"TRADE_ORACLE_{action}",
            "subsystem": assessment.get("subsystem"),
            "asset_id": assessment.get("asset_id"),
            "commodity": assessment.get("commodity"),
            "hazard_type": assessment.get("hazard_type"),
            "severity_score": assessment.get("severity_score"),
            "trade_action": action,
            "eudr_compliant": assessment.get("eudr_compliant"),
            "oracle_proof": assessment.get("oracle_proof"),
            "timestamp": assessment.get("timestamp"),
        }

        for target in targets:
            if sync:
                self._deliver(target, payload)
            else:
                self._pool.submit(self._deliver, target, payload)
        return len(targets)

    def _deliver(self, target: Dict[str, Any], payload: Dict[str, Any]) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        secret = target.get("_secret", "")
        if secret:
            sig = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
            headers["X-Oracle-Signature"] = f"sha256={sig}"
        try:
            self._sender(target["url"], data=body, headers=headers, timeout=self.timeout_seconds)
            with self._lock:
                self.dispatched_count += 1
        except Exception as exc:
            with self._lock:
                self.failed_count += 1
            logger.warning("webhook_delivery_failed id=%s url=%s err=%s", target["webhook_id"], target["url"], exc)

    @staticmethod
    def _public_view(record: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "webhook_id": record["webhook_id"],
            "url": record["url"],
            "events": record["events"],
            "has_secret": record["has_secret"],
        }
