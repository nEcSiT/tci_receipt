import hashlib
import hmac
import io
import json
import time
import urllib.error
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings

from apps.notifications.models import Notification, NotificationStatus
from apps.notifications.providers.arkesel import (
    ArkeselSmsProvider,
    map_arkesel_delivery_status,
    normalize_arkesel_recipient,
    verify_arkesel_webhook_signature,
)
from apps.notifications.providers.factory import get_sms_provider, set_sms_provider_instance
from apps.notifications.services import NotificationService


def _mock_http_response(payload: dict, status: int = 200) -> MagicMock:
    resp = MagicMock()
    resp.status = status
    resp.read.return_value = json.dumps(payload).encode("utf-8")
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    return resp


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("0241234567", "233241234567"),
        ("+233 24 123 4567", "233241234567"),
        ("233-24-123-4567", "233241234567"),
        ("00233241234567", "233241234567"),
        ("00447911123456", "447911123456"),
        ("12345", None),
        ("", None),
        ("abc", None),
    ],
)
def test_normalize_arkesel_recipient(raw, expected):
    assert normalize_arkesel_recipient(raw) == expected


@override_settings(ARKESEL_API_KEY="", ARKESEL_SENDER_ID="TCIHLC")
def test_arkesel_missing_api_key():
    result = ArkeselSmsProvider().send_sms("0241234567", "Hello")
    assert result.success is False
    assert result.failure_code == "CONFIG_ERROR"


@override_settings(ARKESEL_API_KEY="secret-key", ARKESEL_SENDER_ID="")
def test_arkesel_missing_sender_id():
    result = ArkeselSmsProvider().send_sms("0241234567", "Hello")
    assert result.success is False
    assert result.failure_code == "CONFIG_ERROR"


@override_settings(ARKESEL_API_KEY="secret-key", ARKESEL_SENDER_ID="WAYTOOLONGSENDER")
def test_arkesel_sender_id_too_long():
    result = ArkeselSmsProvider().send_sms("0241234567", "Hello")
    assert result.success is False
    assert result.failure_code == "CONFIG_ERROR"


@override_settings(ARKESEL_API_KEY="secret-key", ARKESEL_SENDER_ID="TCIHLC")
def test_arkesel_empty_message_and_invalid_phone():
    provider = ArkeselSmsProvider()
    assert provider.send_sms("0241234567", "   ").failure_code == "EMPTY_MESSAGE"
    assert provider.send_sms("bad", "Hello").failure_code == "INVALID_PHONE"


@override_settings(
    ARKESEL_API_KEY="test-arkesel-key",
    ARKESEL_SENDER_ID="TCIHLC",
    ARKESEL_API_URL="https://sms.arkesel.com/api/v2/sms/send",
    ARKESEL_SANDBOX=True,
    ARKESEL_TIMEOUT_SECONDS=10,
)
def test_arkesel_send_success():
    payload = {
        "status": "success",
        "message": "Message(s) sent successfully",
        "data": [{"id": "msg_abc123", "recipient": "233241234567"}],
    }
    with patch("apps.notifications.providers.arkesel.urllib.request.urlopen", return_value=_mock_http_response(payload)) as mock_open:
        result = ArkeselSmsProvider().send_sms("024 123 4567", "Test SMS")

    assert result.success is True
    assert result.status == "SENT"
    assert result.provider_reference == "msg_abc123"

    req, = mock_open.call_args[0]
    assert mock_open.call_args.kwargs["timeout"] == 10
    assert req.full_url == "https://sms.arkesel.com/api/v2/sms/send"
    assert req.get_method() == "POST"
    assert req.headers["Api-key"] == "test-arkesel-key"
    assert req.headers["Content-type"] == "application/json"
    assert req.headers["User-agent"] == "TCI-HLC-Finance/1.0"

    sent_body = json.loads(req.data.decode("utf-8"))
    assert sent_body == {
        "sender": "TCIHLC",
        "message": "Test SMS",
        "recipients": ["233241234567"],
        "sandbox": True,
    }


@override_settings(
    ARKESEL_API_KEY="test-arkesel-key",
    ARKESEL_SENDER_ID="TCIHLC",
    ARKESEL_SANDBOX=False,
)
def test_arkesel_send_omits_sandbox_when_false():
    payload = {"status": "success", "data": [{"id": "msg_live"}]}
    with patch("apps.notifications.providers.arkesel.urllib.request.urlopen", return_value=_mock_http_response(payload)) as mock_open:
        result = ArkeselSmsProvider().send_sms("+233241234567", "Live SMS")

    assert result.success is True
    sent_body = json.loads(mock_open.call_args[0][0].data.decode("utf-8"))
    assert "sandbox" not in sent_body


@override_settings(ARKESEL_API_KEY="test-arkesel-key", ARKESEL_SENDER_ID="TCIHLC")
def test_arkesel_rejected_response():
    payload = {"status": "error", "message": "Invalid sender ID", "code": "400"}
    with patch("apps.notifications.providers.arkesel.urllib.request.urlopen", return_value=_mock_http_response(payload)):
        result = ArkeselSmsProvider().send_sms("0241234567", "Hello")

    assert result.success is False
    assert result.status == "FAILED"
    assert result.failure_code == "400"
    assert "Invalid sender ID" in result.failure_reason


@override_settings(ARKESEL_API_KEY="bad-key", ARKESEL_SENDER_ID="TCIHLC")
def test_arkesel_http_error():
    err = urllib.error.HTTPError(
        url="https://sms.arkesel.com/api/v2/sms/send",
        code=401,
        msg="Unauthorized",
        hdrs=None,
        fp=io.BytesIO(json.dumps({"message": "Unauthorized api key"}).encode("utf-8")),
    )
    with patch("apps.notifications.providers.arkesel.urllib.request.urlopen", side_effect=err):
        result = ArkeselSmsProvider().send_sms("0241234567", "Hello")

    assert result.success is False
    assert result.failure_code == "HTTP_401"
    assert "Unauthorized api key" in result.failure_reason
    assert "bad-key" not in (result.failure_reason or "")
    assert "bad-key" not in json.dumps(result.provider_response)


@override_settings(ARKESEL_API_KEY="test-arkesel-key", ARKESEL_SENDER_ID="TCIHLC")
def test_arkesel_network_error():
    with patch(
        "apps.notifications.providers.arkesel.urllib.request.urlopen",
        side_effect=urllib.error.URLError("timed out"),
    ):
        result = ArkeselSmsProvider().send_sms("0241234567", "Hello")

    assert result.success is False
    assert result.failure_code == "NETWORK_ERROR"
    assert "timed out" in result.failure_reason


@pytest.mark.django_db
@override_settings(
    SMS_PROVIDER_BACKEND="apps.notifications.providers.arkesel.ArkeselSmsProvider",
    ARKESEL_API_KEY="test-arkesel-key",
    ARKESEL_SENDER_ID="TCIHLC",
)
def test_factory_and_notification_service_integration():
    set_sms_provider_instance(None)
    try:
        provider = get_sms_provider(new_instance=True)
        assert isinstance(provider, ArkeselSmsProvider)
        assert provider.provider_code == "ARKESEL"

        payload = {"status": "success", "data": [{"id": "ref_99"}]}
        with patch("apps.notifications.providers.arkesel.urllib.request.urlopen", return_value=_mock_http_response(payload)):
            notification = NotificationService.create_and_send_notification(
                recipient_phone="0241234567",
                message="Thank you for giving!",
            )

        assert notification.status == NotificationStatus.SENT
        assert notification.provider_reference == "ref_99"
    finally:
        set_sms_provider_instance(None)


def test_test_comms_requires_target():
    with pytest.raises(CommandError):
        call_command("test_comms")


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    DEFAULT_FROM_EMAIL="noreply@tcihlc.org",
    SMS_PROVIDER_BACKEND="apps.notifications.providers.arkesel.ArkeselSmsProvider",
    ARKESEL_API_KEY="test-arkesel-key",
    ARKESEL_SENDER_ID="TCIHLC",
)
def test_test_comms_email_and_sms_success():
    out = io.StringIO()
    payload = {"status": "success", "data": [{"id": "ref_cmd_1"}]}
    with patch("apps.notifications.providers.arkesel.urllib.request.urlopen", return_value=_mock_http_response(payload)):
        call_command("test_comms", email="verify@tcihlc.org", sms="0241234567", stdout=out)

    output = out.getvalue()
    assert "Test email sent successfully" in output
    assert "Test SMS accepted (SENT, ref=ref_cmd_1)" in output


@override_settings(
    SMS_PROVIDER_BACKEND="apps.notifications.providers.arkesel.ArkeselSmsProvider",
    ARKESEL_API_KEY="",
    ARKESEL_SENDER_ID="",
)
def test_test_comms_sms_failure_raises():
    out = io.StringIO()
    with pytest.raises(CommandError):
        call_command("test_comms", sms="0241234567", stdout=out)
    assert "SMS test failed" in out.getvalue()


def _sign_arkesel_params(params: dict, timestamp: int, secret: str) -> str:
    sorted_params = {str(k): str(v) for k, v in sorted(params.items())}
    canonical = json.dumps(sorted_params, sort_keys=True, separators=(",", ":"))
    digest = hmac.new(
        secret.encode("utf-8"),
        f"{timestamp}.{canonical}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"v1={digest}"


@override_settings(
    ARKESEL_API_KEY="test-arkesel-key",
    ARKESEL_SENDER_ID="TCIHLC",
    ARKESEL_CALLBACK_URL="https://tcireceipt-production.up.railway.app/notifications/webhooks/arkesel/",
)
def test_arkesel_includes_callback_url_when_configured():
    payload = {"status": "success", "data": [{"id": "msg_cb_1"}]}
    with patch("apps.notifications.providers.arkesel.urllib.request.urlopen", return_value=_mock_http_response(payload)) as mock_open:
        result = ArkeselSmsProvider().send_sms("0241234567", "Callback test")

    assert result.success is True
    sent_body = json.loads(mock_open.call_args[0][0].data.decode("utf-8"))
    assert sent_body["callback_url"] == "https://tcireceipt-production.up.railway.app/notifications/webhooks/arkesel/"


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("DELIVERED", "DELIVERED"),
        ("delivered", "DELIVERED"),
        ("SUBMITTED", "SENT"),
        ("QUEUED", "SENT"),
        ("UNDELIVERED", "FAILED"),
        ("NOT_DELIVERED", "FAILED"),
        ("PROHIBITED", "FAILED"),
        ("EXPIRED", "FAILED"),
        ("SOMETHING_NEW", None),
        ("", None),
    ],
)
def test_map_arkesel_delivery_status(raw, expected):
    assert map_arkesel_delivery_status(raw) == expected


def test_verify_arkesel_webhook_signature_cases():
    now = 1750000000
    params = {"status": "DELIVERED", "sms_id": "msg_123"}
    secret = "whsec_current"
    old_secret = "whsec_previous"

    valid_sig = _sign_arkesel_params(params, now, secret)
    ok, _ = verify_arkesel_webhook_signature(params, str(now), valid_sig, secret, now=now)
    assert ok is True

    # Rotation grace period: comma-separated old and new signatures
    old_sig = _sign_arkesel_params(params, now, old_secret)
    ok, _ = verify_arkesel_webhook_signature(params, str(now), f"{old_sig},{valid_sig}", secret, now=now)
    assert ok is True

    # Tampered signature
    ok, reason = verify_arkesel_webhook_signature(params, str(now), "v1=deadbeef", secret, now=now)
    assert ok is False
    assert "verification failed" in reason.lower()

    # Stale timestamp (> 5 minutes)
    ok, reason = verify_arkesel_webhook_signature(params, str(now - 301), _sign_arkesel_params(params, now - 301, secret), secret, now=now)
    assert ok is False
    assert "tolerance" in reason.lower()

    # Missing secret fails closed
    ok, reason = verify_arkesel_webhook_signature(params, str(now), valid_sig, "", now=now)
    assert ok is False
    assert "not configured" in reason.lower()


@pytest.mark.django_db
@override_settings(ARKESEL_WEBHOOK_SECRET="whsec_test_123")
def test_arkesel_webhook_updates_delivered_and_prevents_downgrade(client):
    cache.clear()
    notification = Notification.objects.create(
        notification_type="THANK_YOU",
        recipient_phone="0241234567",
        message="Thank you!",
        status=NotificationStatus.SENT,
        provider_reference="ark-msg-001",
        attempt_count=1,
    )

    ts = int(time.time())
    params = {"sms_id": "ark-msg-001", "status": "DELIVERED"}
    sig = _sign_arkesel_params(params, ts, "whsec_test_123")
    headers = {
        "HTTP_X_ARKESEL_WEBHOOK_TIMESTAMP": str(ts),
        "HTTP_X_ARKESEL_WEBHOOK_SIGNATURE": sig,
        "HTTP_X_ARKESEL_WEBHOOK_ID": "wh-evt-1",
    }

    resp = client.post("/notifications/webhooks/arkesel/?sms_id=ark-msg-001&status=DELIVERED", **headers)
    assert resp.status_code == 200
    assert resp.json()["notification_status"] == "DELIVERED"

    notification.refresh_from_db()
    assert notification.status == NotificationStatus.DELIVERED
    assert notification.delivered_at is not None

    # Duplicate webhook ID is ignored
    dup_resp = client.post("/notifications/webhooks/arkesel/?sms_id=ark-msg-001&status=DELIVERED", **headers)
    assert dup_resp.status_code == 200
    assert dup_resp.json()["status"] == "duplicate"

    # Late FAILED callback with a new webhook ID must NOT downgrade DELIVERED
    fail_params = {"sms_id": "ark-msg-001", "status": "UNDELIVERED"}
    fail_sig = _sign_arkesel_params(fail_params, ts, "whsec_test_123")
    late_resp = client.get(
        "/notifications/webhooks/arkesel/?sms_id=ark-msg-001&status=UNDELIVERED",
        HTTP_X_ARKESEL_WEBHOOK_TIMESTAMP=str(ts),
        HTTP_X_ARKESEL_WEBHOOK_SIGNATURE=fail_sig,
        HTTP_X_ARKESEL_WEBHOOK_ID="wh-evt-2",
    )
    assert late_resp.status_code == 200
    assert late_resp.json()["status"] == "ignored_already_delivered"
    notification.refresh_from_db()
    assert notification.status == NotificationStatus.DELIVERED


@pytest.mark.django_db
@override_settings(ARKESEL_WEBHOOK_SECRET="whsec_test_123")
def test_arkesel_webhook_marks_failed_and_rejects_bad_signature(client):
    cache.clear()
    notification = Notification.objects.create(
        notification_type="THANK_YOU",
        recipient_phone="0241234567",
        message="Thank you!",
        status=NotificationStatus.SENT,
        provider_reference="ark-msg-002",
        attempt_count=1,
    )

    bad_resp = client.post(
        "/notifications/webhooks/arkesel/?sms_id=ark-msg-002&status=PROHIBITED",
        HTTP_X_ARKESEL_WEBHOOK_TIMESTAMP=str(int(time.time())),
        HTTP_X_ARKESEL_WEBHOOK_SIGNATURE="v1=invalid",
    )
    assert bad_resp.status_code == 401
    notification.refresh_from_db()
    assert notification.status == NotificationStatus.SENT

    ts = int(time.time())
    params = {"sms_id": "ark-msg-002", "status": "PROHIBITED"}
    sig = _sign_arkesel_params(params, ts, "whsec_test_123")
    resp = client.post(
        "/notifications/webhooks/arkesel/?sms_id=ark-msg-002&status=PROHIBITED",
        HTTP_X_ARKESEL_WEBHOOK_TIMESTAMP=str(ts),
        HTTP_X_ARKESEL_WEBHOOK_SIGNATURE=sig,
        HTTP_X_ARKESEL_WEBHOOK_ID="wh-evt-3",
    )
    assert resp.status_code == 200
    notification.refresh_from_db()
    assert notification.status == NotificationStatus.FAILED
    assert "PROHIBITED" in (notification.failure_reason or "")

