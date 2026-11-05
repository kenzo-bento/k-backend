"""Push devices: register this installation for reminders, or remove it.

Every device belongs to the signed-in user (from the access token; never
from the request body). A user can have several: the iOS app registers
over APNs (``platform="ios"``), a browser or Home Screen web app over Web
Push (``platform="web"``). The app in the iOS web view never registers for
Web Push, so one installation is never in both.
"""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, model_validator

import data.notifications as queue
import service.notifications as notifications
from auth import get_current_user
from data import Connection, db
from error import Missing
from limiter import limiter
from model.user import User
from service.push_providers import default_providers

router = APIRouter(prefix="/notifications")


class WebPushKeys(BaseModel):
    p256dh: str = Field(min_length=1, max_length=200)
    auth: str = Field(min_length=1, max_length=100)


class WebPushSubscription(BaseModel):
    """``PushSubscription.toJSON()`` from the browser."""
    endpoint: str = Field(min_length=1, max_length=2048, pattern=r"^https://")
    keys: WebPushKeys


class DeviceRegistration(BaseModel):
    platform: Literal["ios", "web"]
    # Made once per installation and kept on the device, so a new token or
    # subscription replaces this installation's registration.
    installation_id: UUID
    # iOS: the APNs device token (hex).
    token: str | None = Field(default=None, min_length=32, max_length=200, pattern=r"^[0-9a-fA-F]+$")
    apns_environment: Literal["development", "production"] | None = None
    # Web: the push subscription.
    subscription: WebPushSubscription | None = None

    @model_validator(mode="after")
    def matches_platform(self):
        if self.platform == "ios" and (self.token is None or self.subscription is not None):
            raise ValueError("An iOS device registers an APNs token")
        if self.platform == "web" and (self.subscription is None or self.token is not None):
            raise ValueError("A web device registers a push subscription")
        return self


class RegisteredDevice(BaseModel):
    id: int
    platform: str
    is_active: bool


@router.get("/config")
def config() -> dict:
    """What a client needs to subscribe: the VAPID public key (public by
    design) and which push services the server can send through."""
    providers = default_providers()
    return {
        "vapid_public_key": providers["web"].public_key or None,
        "web_push": providers["web"].configured,
        "apns": providers["ios"].configured,
    }


@router.post("/devices/register")
@limiter.limit("30/minute")
def register(
    request: Request,
    body: DeviceRegistration,
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> RegisteredDevice:
    """Register or refresh this installation for the signed-in user."""
    if body.platform == "ios":
        fields = {"token": body.token.lower(),
                  "apns_environment": body.apns_environment or default_providers()["ios"].default_environment}
    else:
        fields = {"token": body.subscription.endpoint,
                  "p256dh": body.subscription.keys.p256dh, "auth": body.subscription.keys.auth}

    try:
        with conn:
            device = queue.upsert_device(conn, current_user.user_id, body.platform, body.installation_id, **fields)
    except queue.TokenOwnedElsewhere:
        raise HTTPException(status_code=409, detail="This installation is registered to another account")

    # Queue reminders for this user now that they have somewhere to go.
    notifications.sync_after_commit(conn, current_user.user_id)
    return RegisteredDevice(id=device.id, platform=device.platform, is_active=device.is_active)


@router.delete("/devices/{device_id}", status_code=204)
@limiter.limit("30/minute")
def unregister(
    request: Request,
    device_id: int,
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> Response:
    """Stop reminders on one of the user's devices (sign-out, turned off)."""
    try:
        with conn:
            queue.delete_device(conn, current_user.user_id, device_id)
    except Missing as exc:
        raise HTTPException(status_code=404, detail=exc.msg)
    notifications.sync_after_commit(conn, current_user.user_id)
    return Response(status_code=204)
