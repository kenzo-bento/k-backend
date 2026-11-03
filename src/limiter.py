from slowapi import Limiter
from slowapi.util import get_remote_address


def client_ip(request) -> str:
    """The caller's IP, for rate limits.

    Deployed, requests reach the app through Vercel's proxy (auth calls) and
    Render's, so the socket address is a proxy shared by every user. Vercel
    overwrites X-Forwarded-For with the real client address and Render
    appends its own hop, so the first entry is the client. A caller who goes
    to Render directly can forge that entry to dodge a limit; the refresh
    endpoint also limits per token family (service.auth_tokens) for that.
    """
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        first = forwarded.split(",")[0].strip()
        if first:
            return first
    return get_remote_address(request)


limiter = Limiter(key_func=client_ip)
