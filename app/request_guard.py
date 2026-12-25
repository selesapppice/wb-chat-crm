"""Which requests come from the CRM's own page.

On the laptop only the local browser (127.0.0.1) qualifies. In server mode the
HTTPS address from PUBLIC_ORIGIN qualifies too; it reaches the app through a
reverse proxy on the same machine, which passes the real client address.
Token settings, the F12 bridge and developer mode never take the public route.
"""
from urllib.parse import urlsplit

from fastapi import HTTPException, Request

from .config import get_settings

LOCAL_HOSTS = {"127.0.0.1", "localhost", "testserver"}
LOCAL_CLIENTS = {"127.0.0.1", "::1", "testclient"}


def public_request(request: Request) -> bool:
    origin = get_settings().public_origin.strip()
    if not origin:
        return False
    from .ecomos_sso import crm_host
    if crm_host(request):
        return True
    parsed = urlsplit(origin)
    return (parsed.scheme == "https" and request.url.scheme == "https"
            and request.url.hostname == parsed.hostname
            and (request.url.port or 443) == (parsed.port or 443))


def require_own_page(request: Request, *, check_client: bool = True, local_scheme: str | None = None,
                     allow_public: bool = True, hosts=LOCAL_HOSTS) -> None:
    host = request.url.hostname
    client = request.client.host if request.client else ""
    local = host in hosts and (not check_client or client in LOCAL_CLIENTS)
    if not local and not (allow_public and public_request(request)):
        raise HTTPException(403, "local_only")
    origin = request.headers.get("origin")
    if origin:
        parsed = urlsplit(origin)
        scheme = local_scheme if local and local_scheme else request.url.scheme
        default_port = 443 if scheme == "https" else 80
        if (parsed.scheme != scheme or parsed.hostname != host
                or (parsed.port or default_port) != (request.url.port or default_port)):
            raise HTTPException(403, "origin_mismatch")
