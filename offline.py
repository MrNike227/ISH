"""Network preference shared by built-in HTTP clients, including redirects."""
from __future__ import annotations

import ipaddress
import sys
import threading
from urllib.parse import urlsplit

_offline = threading.Event()
_installed = False


def loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def local_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return parts.scheme in {"http", "https"} and loopback(parts.hostname or "")
    except ValueError:
        return False


def _check(event, args):
    if not _offline.is_set():
        return
    if event == "urllib.Request":
        allowed = local_url(args[0])
    elif event == "socket.connect" and isinstance(args[1], tuple):
        allowed = loopback(args[1][0])
    elif event == "socket.getaddrinfo" and args[0]:
        allowed = loopback(args[0])
    elif event == "webbrowser.open":
        allowed = False
    else:
        return
    if not allowed:
        raise OSError("Автономный режим. Внешние подключения ISH отключены.")


def configure(enabled: bool):
    global _installed
    if not _installed:
        sys.addaudithook(_check)
        _installed = True
    if enabled:
        _offline.set()
    else:
        _offline.clear()


def active() -> bool:
    return _offline.is_set()
