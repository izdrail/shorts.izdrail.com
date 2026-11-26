"""URL and path validation. Downloads are https only, never to private addresses; paths stay inside roots."""
from __future__ import annotations
import ipaddress
import socket
from pathlib import Path
from urllib.parse import urlparse


class UnsafeInput(ValueError):
    pass


def validate_url(url: str) -> str:
    p = urlparse(url)
    if p.scheme != "https" or not p.hostname:
        raise UnsafeInput(f"only https URLs are allowed: {url[:80]}")
    try:
        infos = socket.getaddrinfo(p.hostname, p.port or 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise UnsafeInput(f"cannot resolve {p.hostname}") from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise UnsafeInput(f"{p.hostname} resolves to a non-public address")
    return url


def safe_join(root: Path, *parts: str) -> Path:
    root = root.resolve()
    p = root.joinpath(*parts).resolve()
    if root != p and root not in p.parents:
        raise UnsafeInput("path escapes its root")
    return p


def safe_name(name: str, default: str = "file") -> str:
    import re
    n = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(name).name).strip("._")
    return n[:80] or default
