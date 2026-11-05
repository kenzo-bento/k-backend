"""APNs and Web Push providers, without Apple or a browser push service.

APNs runs against an httpx MockTransport; the provider token is a real
ES256 JWT, checked with the key's public half. Web Push runs the real
pywebpush (encryption and VAPID signing) and stops only at the HTTP POST,
whose body is decrypted with the subscription's private key.
"""

import base64
import json
import os

import httpx
import http_ece
import pytest
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from jose import jwt

from data.notifications import Device
from service.push_providers import APNsProvider, Outcome, PushMessage, WebPushProvider

MESSAGE = PushMessage(
    title="Upcoming task",
    body="Linear Algebra study session starts in 15 minutes.",
    data={"url": "/calendar?task=7", "task_id": 7, "reminder_key": "task:7", "recurring_task_id": None},
    collapse_id="r42",
    expires_at=2_000_000_000,
)


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


# --- APNs -----------------------------------------------------------------------------

@pytest.fixture
def apns_key():
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    public = key.public_key().public_bytes(serialization.Encoding.PEM,
                                           serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    return pem, public


def apns(apns_key, handler, environment="production"):
    pem, _ = apns_key
    env = {"APNS_KEY_ID": "KEY123", "APNS_TEAM_ID": "TEAM456", "APNS_BUNDLE_ID": "com.kenneth.k",
           # As stored in a single-line environment variable.
           "APNS_PRIVATE_KEY": pem.replace("\n", "\\n"), "APNS_ENVIRONMENT": environment}
    return APNsProvider(env, client=httpx.Client(transport=httpx.MockTransport(handler)))


def ios(environment="production") -> Device:
    return Device(id=1, user_id=1, platform="ios", installation_id=None, token="ab" * 32,
                  apns_environment=environment)


def test_apns_request_is_what_apple_expects(apns_key):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200)

    result = apns(apns_key, handler).send(ios(), MESSAGE)

    assert result.outcome is Outcome.ACCEPTED
    [request] = seen
    assert str(request.url) == f"https://api.push.apple.com/3/device/{'ab' * 32}"
    assert request.headers["apns-topic"] == "com.kenneth.k"
    assert request.headers["apns-push-type"] == "alert"
    assert request.headers["apns-priority"] == "10"
    assert request.headers["apns-collapse-id"] == "r42"
    assert request.headers["apns-expiration"] == "2000000000"

    token = request.headers["authorization"].removeprefix("bearer ")
    assert jwt.get_unverified_header(token) == {"alg": "ES256", "kid": "KEY123", "typ": "JWT"}
    assert jwt.decode(token, apns_key[1], algorithms=["ES256"])["iss"] == "TEAM456"

    body = json.loads(request.content)
    assert body["aps"]["alert"] == {"title": "Upcoming task", "body": MESSAGE.body}
    assert body["url"] == "/calendar?task=7" and body["task_id"] == 7
    assert "recurring_task_id" not in body        # nulls aren't sent


def test_apns_development_tokens_go_to_the_sandbox(apns_key):
    hosts = []
    apns(apns_key, lambda r: hosts.append(r.url.host) or httpx.Response(200)).send(ios("development"), MESSAGE)
    assert hosts == ["api.sandbox.push.apple.com"]


@pytest.mark.parametrize("status, reason, outcome", [
    (410, "Unregistered", Outcome.INVALID),
    (400, "DeviceTokenNotForTopic", Outcome.INVALID),
    (429, "TooManyRequests", Outcome.TRANSIENT),
    (500, "InternalServerError", Outcome.TRANSIENT),
    (503, "ServiceUnavailable", Outcome.TRANSIENT),
    (413, "PayloadTooLarge", Outcome.PERMANENT),
])
def test_apns_responses(apns_key, status, reason, outcome):
    provider = apns(apns_key, lambda r: httpx.Response(status, json={"reason": reason}))
    assert provider.send(ios(), MESSAGE).outcome is outcome


def test_apns_bad_token_tries_the_other_environment(apns_key):
    def handler(request):
        if request.url.host == "api.push.apple.com":
            return httpx.Response(400, json={"reason": "BadDeviceToken"})
        return httpx.Response(200)

    result = apns(apns_key, handler).send(ios("production"), MESSAGE)
    assert (result.outcome, result.environment) == (Outcome.ACCEPTED, "development")


def test_apns_bad_token_everywhere_is_invalid(apns_key):
    result = apns(apns_key, lambda r: httpx.Response(400, json={"reason": "BadDeviceToken"})).send(ios(), MESSAGE)
    assert result.outcome is Outcome.INVALID


def test_apns_expired_provider_token_is_renewed(apns_key):
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(403, json={"reason": "ExpiredProviderToken"})
        return httpx.Response(200)

    assert apns(apns_key, handler).send(ios(), MESSAGE).outcome is Outcome.ACCEPTED
    assert len(calls) == 2


def test_apns_network_errors_are_transient(apns_key):
    def handler(request):
        raise httpx.ConnectError("down")
    assert apns(apns_key, handler).send(ios(), MESSAGE).outcome is Outcome.TRANSIENT


def test_apns_unconfigured_never_calls_out():
    provider = APNsProvider({}, client=httpx.Client(transport=httpx.MockTransport(lambda r: pytest.fail("called"))))
    assert not provider.configured
    assert provider.send(ios(), MESSAGE).outcome is Outcome.PERMANENT


def test_apns_key_is_never_logged(apns_key, caplog):
    provider = apns(apns_key, lambda r: httpx.Response(410, json={"reason": "Unregistered"}))
    with caplog.at_level("DEBUG"):
        provider.send(ios(), MESSAGE)
    assert "PRIVATE KEY" not in caplog.text
    assert "ab" * 32 not in caplog.text          # httpx's own request log included
    assert "/3/device/…ababab" in caplog.text


# --- Web Push ---------------------------------------------------------------------------

@pytest.fixture
def vapid():
    from py_vapid import Vapid
    v = Vapid()
    v.generate_keys()
    public = v.public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    private_raw = v.private_key.private_numbers().private_value.to_bytes(32, "big")
    return {"VAPID_PUBLIC_KEY": b64url(public), "VAPID_PRIVATE_KEY": b64url(private_raw),
            "VAPID_SUBJECT": "mailto:k@example.com", "_public_key": v.public_key}


@pytest.fixture
def subscription():
    """A browser's subscription: its ECDH key pair and auth secret."""
    key = ec.generate_private_key(ec.SECP256R1())
    auth = os.urandom(16)
    public = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    device = Device(id=2, user_id=1, platform="web", installation_id=None,
                    token="https://fcm.googleapis.com/fcm/send/abc123", p256dh=b64url(public), auth=b64url(auth))
    return device, key, auth


class FakeResponse:
    def __init__(self, status_code, text=""):
        self.status_code = status_code
        self.reason = "Gone" if status_code == 410 else ""
        self.text = text
        self.headers = {}


@pytest.fixture
def post(monkeypatch):
    """Stand in for the push service: records requests, answers ``status``."""
    sent = []
    state = {"status": 201}

    def fake_post(url, data=None, headers=None, timeout=None, **kwargs):
        sent.append({"url": url, "data": data, "headers": headers})
        return FakeResponse(state["status"])

    monkeypatch.setattr(requests, "post", fake_post)
    return sent, state


def test_web_push_is_encrypted_and_vapid_signed(vapid, subscription, post):
    device, key, auth = subscription
    sent, _ = post
    provider = WebPushProvider({k: v for k, v in vapid.items() if not k.startswith("_")})

    assert provider.send(device, MESSAGE).outcome is Outcome.ACCEPTED
    [request] = sent
    assert request["url"] == device.token
    headers = request["headers"]
    assert headers["Content-Encoding"] == "aes128gcm"
    assert headers["Topic"] == "r42" and headers["Urgency"] == "high"
    assert int(headers["TTL"]) > 0

    # Only the subscriber can read it.
    plain = http_ece.decrypt(request["data"], private_key=key, auth_secret=auth, version="aes128gcm")
    payload = json.loads(plain)
    assert payload["title"] == "Upcoming task" and payload["body"] == MESSAGE.body
    assert payload["url"] == "/calendar?task=7" and payload["tag"] == "r42"

    # VAPID: signed by our key, for the push service's origin.
    scheme, params = headers["Authorization"].split(" ", 1)
    assert scheme == "vapid"
    fields = dict(part.strip().split("=", 1) for part in params.split(","))
    public_pem = vapid["_public_key"].public_bytes(serialization.Encoding.PEM,
                                                    serialization.PublicFormat.SubjectPublicKeyInfo)
    claims = jwt.decode(fields["t"], public_pem.decode(), algorithms=["ES256"],
                        audience="https://fcm.googleapis.com")
    assert claims["sub"] == "mailto:k@example.com"
    assert fields["k"] == vapid["VAPID_PUBLIC_KEY"]


@pytest.mark.parametrize("status, outcome", [
    (404, Outcome.INVALID),
    (410, Outcome.INVALID),
    (403, Outcome.INVALID),
    (413, Outcome.PERMANENT),
    (429, Outcome.TRANSIENT),
    (500, Outcome.TRANSIENT),
])
def test_web_push_responses(vapid, subscription, post, status, outcome):
    device, _, _ = subscription
    _, state = post
    state["status"] = status
    provider = WebPushProvider({k: v for k, v in vapid.items() if not k.startswith("_")})
    assert provider.send(device, MESSAGE).outcome is outcome


def test_web_push_network_error_is_transient(vapid, subscription, monkeypatch):
    def boom(*args, **kwargs):
        raise requests.ConnectionError("down")
    monkeypatch.setattr(requests, "post", boom)
    provider = WebPushProvider({k: v for k, v in vapid.items() if not k.startswith("_")})
    assert provider.send(subscription[0], MESSAGE).outcome is Outcome.TRANSIENT


def test_web_push_unconfigured_never_sends(subscription, post):
    assert WebPushProvider({}).send(subscription[0], MESSAGE).outcome is Outcome.PERMANENT
    assert post[0] == []
