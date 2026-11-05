"""Delivery providers: APNs for the native iOS app, Web Push for browsers.

They only deliver. Which reminder goes when is decided in
service.notifications; the worker hands each due reminder to the provider
for each of the user's devices and acts on the result:

* ACCEPTED: the push service took it. Whether the device shows it is
  outside our view.
* INVALID: the address is gone (app uninstalled, subscription expired):
  the device is deactivated and never tried again.
* TRANSIENT: try again later (network, rate limit, server error).
* PERMANENT: this message can't be delivered as is; don't retry.

Credentials come from the environment only and are never logged; device
tokens are logged by their last characters at most.

APNs (token-based auth with a .p8 key):
  APNS_KEY_ID, APNS_TEAM_ID, APNS_BUNDLE_ID, APNS_PRIVATE_KEY (the .p8
  contents; literal "\\n" sequences are accepted), APNS_ENVIRONMENT
  ("production" or "development"; the default for devices that don't say).
Web Push (VAPID):
  VAPID_PUBLIC_KEY (base64url, given to browsers), VAPID_PRIVATE_KEY
  (base64url raw key or PEM), VAPID_SUBJECT ("mailto:..." or an https URL).
"""

import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from enum import Enum

import httpx
from jose import jwt

from data.notifications import Device

logger = logging.getLogger(__name__)


class Outcome(Enum):
    ACCEPTED = "accepted"
    INVALID = "invalid"
    TRANSIENT = "transient"
    PERMANENT = "permanent"


@dataclass
class SendResult:
    outcome: Outcome
    detail: str = ""
    # APNs: the environment that accepted the token, when it wasn't the one on file.
    environment: str | None = None


@dataclass
class PushMessage:
    title: str
    body: str
    data: dict            # url, reminder_key, task/occurrence ids
    collapse_id: str      # the same reminder replaces itself on the device
    expires_at: int       # unix time after which it's pointless (the task started)


def _redact(token: str) -> str:
    return f"…{token[-6:]}" if token else "?"


class _RedactDeviceTokens(logging.Filter):
    """httpx logs every request URL at INFO, and an APNs URL ends in the
    device token: keep only its last characters."""

    PATTERN = re.compile(r"(/3/device/)([0-9a-fA-F]+)")

    def filter(self, record: logging.LogRecord) -> bool:
        if record.args:
            record.args = tuple(
                self.PATTERN.sub(lambda m: m.group(1) + _redact(m.group(2)), str(arg)) if "/3/device/" in str(arg) else arg
                for arg in (record.args if isinstance(record.args, tuple) else (record.args,))
            )
        return True


logging.getLogger("httpx").addFilter(_RedactDeviceTokens())


# --- APNs -------------------------------------------------------------------------------

APNS_HOSTS = {
    "production": "https://api.push.apple.com",
    "development": "https://api.sandbox.push.apple.com",
}
# Apple refuses provider tokens older than an hour and throttles new ones
# made more often than every 20 minutes.
APNS_TOKEN_LIFETIME = 50 * 60


class APNsProvider:
    def __init__(self, env: dict | None = None, client: httpx.Client | None = None):
        env = os.environ if env is None else env
        self.key_id = env.get("APNS_KEY_ID", "")
        self.team_id = env.get("APNS_TEAM_ID", "")
        self.bundle_id = env.get("APNS_BUNDLE_ID", "")
        self.private_key = env.get("APNS_PRIVATE_KEY", "").replace("\\n", "\n")
        self.default_environment = env.get("APNS_ENVIRONMENT", "production")
        self._client = client
        self._token: tuple[str, float] | None = None
        self._lock = threading.Lock()

    @property
    def configured(self) -> bool:
        return all([self.key_id, self.team_id, self.bundle_id, self.private_key])

    @property
    def client(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(http2=True, timeout=httpx.Timeout(10.0))
        return self._client

    def _provider_token(self, refresh: bool = False) -> str:
        with self._lock:
            now = time.time()
            if refresh or self._token is None or now - self._token[1] > APNS_TOKEN_LIFETIME:
                token = jwt.encode(
                    {"iss": self.team_id, "iat": int(now)}, self.private_key,
                    algorithm="ES256", headers={"kid": self.key_id},
                )
                self._token = (token, now)
            return self._token[0]

    def payload(self, message: PushMessage) -> dict:
        return {
            "aps": {
                "alert": {"title": message.title, "body": message.body},
                "sound": "default",
                "thread-id": "k-reminders",
            },
            **{key: value for key, value in message.data.items() if value is not None},
        }

    def _post(self, environment: str, device: Device, message: PushMessage, refresh_token: bool = False):
        headers = {
            "authorization": f"bearer {self._provider_token(refresh_token)}",
            "apns-topic": self.bundle_id,
            "apns-push-type": "alert",
            "apns-priority": "10",
            "apns-expiration": str(message.expires_at),
            "apns-collapse-id": message.collapse_id[:64],
        }
        url = f"{APNS_HOSTS[environment]}/3/device/{device.token}"
        return self.client.post(url, headers=headers, content=json.dumps(self.payload(message)))

    def send(self, device: Device, message: PushMessage) -> SendResult:
        if not self.configured:
            return SendResult(Outcome.PERMANENT, "APNs is not configured on the server")

        environment = device.apns_environment or self.default_environment
        result = self._send_to(environment, device, message)
        # A token from a debug build only works on the sandbox, and one from
        # TestFlight or the App Store only in production; the app can't
        # always tell which it is. Try the other server once.
        if result.outcome is Outcome.INVALID and result.detail == "BadDeviceToken":
            other = "development" if environment == "production" else "production"
            retry = self._send_to(other, device, message)
            if retry.outcome is Outcome.ACCEPTED:
                retry.environment = other
                return retry
        return result

    def _send_to(self, environment: str, device: Device, message: PushMessage) -> SendResult:
        try:
            response = self._post(environment, device, message)
            if response.status_code == 403 and _reason(response) == "ExpiredProviderToken":
                response = self._post(environment, device, message, refresh_token=True)
        except httpx.HTTPError as exc:
            return SendResult(Outcome.TRANSIENT, f"APNs network error: {type(exc).__name__}")

        status, reason = response.status_code, _reason(response)
        if status == 200:
            return SendResult(Outcome.ACCEPTED)
        if status == 410 or reason in ("BadDeviceToken", "DeviceTokenNotForTopic", "Unregistered"):
            logger.info("APNs refused device %s: %s", _redact(device.token), reason)
            return SendResult(Outcome.INVALID, reason or f"HTTP {status}")
        if status in (429, 500, 503) or status == 403:
            # 403: our provider token or key (a server problem, not the device's).
            return SendResult(Outcome.TRANSIENT, f"APNs {status} {reason}".strip())
        return SendResult(Outcome.PERMANENT, f"APNs {status} {reason}".strip())


def _reason(response: httpx.Response) -> str:
    try:
        return response.json().get("reason", "")
    except ValueError:
        return ""


# --- Web Push -------------------------------------------------------------------------------

class WebPushProvider:
    def __init__(self, env: dict | None = None, sender=None):
        env = os.environ if env is None else env
        self.public_key = env.get("VAPID_PUBLIC_KEY", "")
        self.private_key = env.get("VAPID_PRIVATE_KEY", "").replace("\\n", "\n")
        self.subject = env.get("VAPID_SUBJECT", "")
        # pywebpush.webpush, or a stand-in in tests.
        self._sender = sender

    @property
    def configured(self) -> bool:
        return all([self.public_key, self.private_key, self.subject])

    def payload(self, message: PushMessage) -> dict:
        return {"title": message.title, "body": message.body, "tag": message.collapse_id, **message.data}

    def send(self, device: Device, message: PushMessage) -> SendResult:
        if not self.configured:
            return SendResult(Outcome.PERMANENT, "Web Push is not configured on the server")

        from pywebpush import WebPushException, webpush
        sender = self._sender or webpush
        ttl = max(0, message.expires_at - int(time.time()))
        try:
            sender(
                subscription_info={"endpoint": device.token, "keys": {"p256dh": device.p256dh, "auth": device.auth}},
                data=json.dumps(self.payload(message)),
                vapid_private_key=self.private_key,
                vapid_claims={"sub": self.subject},
                ttl=ttl,
                # Topic: a newer push with the same topic replaces an undelivered one.
                headers={"Urgency": "high", "Topic": message.collapse_id[:32]},
                timeout=10,
            )
            return SendResult(Outcome.ACCEPTED)
        except WebPushException as exc:
            status = getattr(exc.response, "status_code", None)
            if status in (404, 410):
                logger.info("Web Push subscription gone (%s): %s", status, _redact(device.token))
                return SendResult(Outcome.INVALID, f"Subscription expired (HTTP {status})")
            if status in (400, 401, 403):
                # Malformed, or made for another VAPID key: it can't be used.
                return SendResult(Outcome.INVALID, f"Subscription rejected (HTTP {status})")
            if status == 413:
                return SendResult(Outcome.PERMANENT, "Payload too large")
            return SendResult(Outcome.TRANSIENT, f"Web Push error (HTTP {status})")
        except Exception as exc:   # network errors from requests
            return SendResult(Outcome.TRANSIENT, f"Web Push network error: {type(exc).__name__}")


def default_providers() -> dict:
    """The providers by device platform, configured from the environment."""
    return {"ios": APNsProvider(), "web": WebPushProvider()}
