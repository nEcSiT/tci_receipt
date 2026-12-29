import hashlib
import hmac
import json
import logging
import time
import urllib.error
import urllib.request
from typing import Any, Dict, Mapping, Optional

from django.conf import settings

from apps.core.utils.phone import clean_phone_number
from apps.notifications.providers.base import SmsProvider, SmsResult

logger = logging.getLogger(__name__)

DEFAULT_ARKESEL_API_URL = "https://sms.arkesel.com/api/v2/sms/send"
MAX_SENDER_ID_LENGTH = 11
DEFAULT_WEBHOOK_TOLERANCE_SECONDS = 300  # 5 minutes

_ARKESEL_STATUS_MAP: Dict[str, str] = {
    "DELIVERED": "DELIVERED",
    "SUBMITTED": "SENT",
    "QUEUED": "SENT",
    "UNDELIVERED": "FAILED",
    "NOT_DELIVERED": "FAILED",
    "PROHIBITED": "FAILED",
    "EXPIRED": "FAILED",
    "FAILED": "FAILED",
    "REJECTED": "FAILED",
}


def map_arkesel_delivery_status(raw_status: Optional[str]) -> Optional[str]:
    """
    Maps an Arkesel delivery report status to an internal NotificationStatus value.
    Returns None for unrecognized statuses.
    """
    if not raw_status:
        return None
    return _ARKESEL_STATUS_MAP.get(str(raw_status).strip().upper())


def verify_arkesel_webhook_signature(
    query_params: Mapping[str, Any],
    timestamp_header: Optional[str],
    signature_header: Optional[str],
    secret: Optional[str],
    max_age_seconds: int = DEFAULT_WEBHOOK_TOLERANCE_SECONDS,
    now: Optional[int] = None,
) -> tuple[bool, str]:
    """
    Verifies an Arkesel delivery report webhook signature (HMAC-SHA256).

    Header format:
      - X-Arkesel-Webhook-Timestamp: Unix timestamp (seconds)
      - X-Arkesel-Webhook-Signature: v1=<hex_digest>[,v1=<old_hex_digest>]

    Signed content:
      {timestamp}.{compact_json_of_sorted_query_params}
    """
    clean_secret = (secret or "").strip()
    if not clean_secret:
        return False, "ARKESEL_WEBHOOK_SECRET is not configured."

    ts_raw = (timestamp_header or "").strip()
    sig_raw = (signature_header or "").strip()
    if not ts_raw or not sig_raw:
        return False, "Missing webhook signature headers."

    try:
        timestamp = int(ts_raw)
    except ValueError:
        return False, "Invalid webhook timestamp header."

    current_ts = int(time.time()) if now is None else int(now)
    if abs(current_ts - timestamp) > max_age_seconds:
        return False, "Webhook timestamp outside allowed tolerance."

    candidate_sigs = []
    for part in sig_raw.split(","):
        token = part.strip()
        if token.startswith("v1="):
            digest = token[3:].strip().lower()
            if digest:
                candidate_sigs.append(digest)

    if not candidate_sigs:
        return False, "No v1 webhook signature found."

    sorted_params = {str(k): str(v) for k, v in sorted(query_params.items())}
    canonical_json = json.dumps(sorted_params, sort_keys=True, separators=(",", ":"))
    signed_content = f"{ts_raw}.{canonical_json}".encode("utf-8")

    expected = hmac.new(
        key=clean_secret.encode("utf-8"),
        msg=signed_content,
        digestmod=hashlib.sha256,
    ).hexdigest().lower()

    for candidate in candidate_sigs:
        if hmac.compare_digest(expected, candidate):
            return True, "ok"

    return False, "Webhook signature verification failed."


def normalize_arkesel_recipient(raw_phone: str) -> Optional[str]:
    """
    Normalizes a phone number into digits suitable for Arkesel SMS API v2
    (e.g. '0241234567' -> '233241234567', '+233241234567' -> '233241234567').
    Returns None if empty or outside valid 9-15 digit length.
    """
    cleaned = clean_phone_number(raw_phone).lstrip("+")
    if not cleaned or not cleaned.isdigit():
        return None

    if len(cleaned) == 10 and cleaned.startswith("0"):
        cleaned = f"233{cleaned[1:]}"
    elif len(cleaned) == 14 and cleaned.startswith("00233"):
        cleaned = f"233{cleaned[5:]}"
    elif cleaned.startswith("00"):
        cleaned = cleaned[2:]

    if not (9 <= len(cleaned) <= 15):
        return None
    return cleaned


class ArkeselSmsProvider(SmsProvider):
    """
    Production SMS provider integration for Arkesel SMS API v2.
    Uses Python's standard library (urllib) to avoid extra runtime dependencies.
    """

    @property
    def provider_code(self) -> str:
        return "ARKESEL"

    def _get_config(self) -> tuple[str, str, str, bool, int, str]:
        api_key = (getattr(settings, "ARKESEL_API_KEY", "") or "").strip()
        sender_id = (getattr(settings, "ARKESEL_SENDER_ID", "") or "").strip()
        api_url = (getattr(settings, "ARKESEL_API_URL", "") or DEFAULT_ARKESEL_API_URL).strip()
        sandbox = bool(getattr(settings, "ARKESEL_SANDBOX", False))
        timeout = int(getattr(settings, "ARKESEL_TIMEOUT_SECONDS", 15))
        callback_url = (getattr(settings, "ARKESEL_CALLBACK_URL", "") or "").strip()
        return api_key, sender_id, api_url, sandbox, timeout, callback_url

    @staticmethod
    def _parse_json_bytes(raw: bytes) -> Dict[str, Any]:
        if not raw:
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8", errors="replace"))
            return parsed if isinstance(parsed, dict) else {"raw": parsed}
        except ValueError:
            return {"raw": raw.decode("utf-8", errors="replace")[:500]}

    def send_sms(self, recipient_phone: str, message: str) -> SmsResult:
        api_key, sender_id, api_url, sandbox, timeout, callback_url = self._get_config()

        if not api_key:
            return SmsResult(
                success=False,
                status="FAILED",
                failure_code="CONFIG_ERROR",
                failure_reason="ARKESEL_API_KEY is not configured.",
            )
        if not sender_id:
            return SmsResult(
                success=False,
                status="FAILED",
                failure_code="CONFIG_ERROR",
                failure_reason="ARKESEL_SENDER_ID is not configured.",
            )
        if len(sender_id) > MAX_SENDER_ID_LENGTH:
            return SmsResult(
                success=False,
                status="FAILED",
                failure_code="CONFIG_ERROR",
                failure_reason=f"ARKESEL_SENDER_ID must be {MAX_SENDER_ID_LENGTH} characters or fewer.",
            )
        if not message or not message.strip():
            return SmsResult(
                success=False,
                status="FAILED",
                failure_code="EMPTY_MESSAGE",
                failure_reason="SMS message body cannot be empty.",
            )

        recipient = normalize_arkesel_recipient(recipient_phone)
        if not recipient:
            return SmsResult(
                success=False,
                status="FAILED",
                failure_code="INVALID_PHONE",
                failure_reason=f"Invalid recipient phone number: {recipient_phone}",
            )

        payload: Dict[str, Any] = {
            "sender": sender_id,
            "message": message,
            "recipients": [recipient],
        }
        if sandbox:
            payload["sandbox"] = True
        if callback_url:
            payload["callback_url"] = callback_url

        body = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            api_url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "TCI-HLC-Finance/1.0",
                "api-key": api_key,
            },
            method="POST",
        )

        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                http_status = getattr(response, "status", 200)
                data = self._parse_json_bytes(response.read())
        except urllib.error.HTTPError as exc:
            error_data = self._parse_json_bytes(exc.read())
            error_msg = (
                error_data.get("message")
                or error_data.get("detail")
                or error_data.get("title")
                or str(exc.reason or f"HTTP {exc.code}")
            )
            logger.warning("Arkesel SMS HTTP error %s for recipient %s: %s", exc.code, recipient, error_msg)
            return SmsResult(
                success=False,
                status="FAILED",
                failure_code=f"HTTP_{exc.code}",
                failure_reason=str(error_msg),
                provider_response=error_data,
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", None) or str(exc)
            logger.warning("Arkesel SMS network error for recipient %s: %s", recipient, reason)
            return SmsResult(
                success=False,
                status="FAILED",
                failure_code="NETWORK_ERROR",
                failure_reason=str(reason),
            )

        api_status = str(data.get("status", "")).lower()
        if 200 <= http_status < 300 and api_status == "success":
            ref: Optional[str] = None
            items = data.get("data")
            if isinstance(items, list) and items and isinstance(items[0], dict):
                raw_id = items[0].get("id")
                if raw_id is not None:
                    ref = str(raw_id)
            return SmsResult(
                success=True,
                provider_reference=ref,
                status="SENT",
                provider_response=data,
            )

        failure_reason = data.get("message") or f"Arkesel returned unexpected status: {data.get('status') or http_status}"
        failure_code = str(data.get("code") or f"HTTP_{http_status}")
        return SmsResult(
            success=False,
            status="FAILED",
            failure_code=failure_code,
            failure_reason=str(failure_reason),
            provider_response=data,
        )
