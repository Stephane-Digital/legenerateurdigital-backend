"""Only use the ASGI client resolved by a verified ingress configuration.

Never read a caller-supplied forwarding header here. Deployment must verify
Uvicorn's actual trusted proxy configuration before opting in.
"""
from __future__ import annotations

import ipaddress
import os


def trusted_client_ip(request) -> str | None:
    if os.getenv("LGD_TRIAL_SHIELD_IP_MODE", "off").strip().lower() != "verified_client":
        return None
    client = getattr(request, "client", None)
    host = getattr(client, "host", None)
    if not isinstance(host, str) or "%" in host:
        return None
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    if not addr.is_global or addr.is_multicast or addr.is_reserved or getattr(addr, "is_site_local", False):
        return None
    return addr.compressed
