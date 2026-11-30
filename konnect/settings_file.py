"""Read a server address out of a ``prusa_printer_settings.ini``.

A self-hosted Prusa Connect server offers this file on its Add a printer
page, for a Prusa printer to load from a USB drive:

    [service::connect]
    hostname = 192.168.1.50
    port = 8080
    tls = 0

It is the same three things konnect's onboarding page asks for by hand,
so the page takes the file instead. Nothing else in the file is used: a
``token`` line, which a printer's own exported file can carry, is the
credential of another printer and is ignored on purpose.
"""
from __future__ import annotations

import configparser

SECTION = "service::connect"
# The file is a few lines. Anything larger is not one.
MAX_BYTES = 16 * 1024

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off", ""}


def parse(text: str) -> dict:
    """Return ``{"hostname", "port", "tls", "custom_cert"}``.

    Raises ValueError, with a sentence a person can act on, for a file
    that is not a printer settings file or names no usable server.
    """
    if len(text.encode("utf-8", errors="replace")) > MAX_BYTES:
        raise ValueError("That file is too large to be a printer settings file")
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read_string(text.lstrip("﻿"))
    except configparser.Error as exc:
        raise ValueError("That file is not a printer settings file") from exc
    if not parser.has_section(SECTION):
        raise ValueError(
            f"That file has no [{SECTION}] section, so it names no server")
    section = parser[SECTION]

    hostname = section.get("hostname", "").strip()
    if not hostname:
        raise ValueError(f"The [{SECTION}] section names no hostname")
    if any(c.isspace() for c in hostname) or "/" in hostname:
        raise ValueError(f"{hostname!r} is not a hostname or an address")

    tls = _flag(section.get("tls", "0"), "tls")
    raw_port = section.get("port", "").strip()
    if raw_port:
        try:
            port = int(raw_port)
        except ValueError:
            raise ValueError(f"The port {raw_port!r} is not a number") from None
        if not 0 < port < 65536:
            raise ValueError(f"The port {port} is out of range")
    else:
        port = 443 if tls else 80

    return {
        "hostname": hostname,
        "port": port,
        "tls": tls,
        "custom_cert": _flag(section.get("custom_cert", "0"), "custom_cert"),
    }


def _flag(raw: str, name: str) -> bool:
    value = raw.strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise ValueError(f"{name} = {raw.strip()!r} is neither on nor off")
