"""prusa_printer_settings.ini -> the server konnect registers with."""
from __future__ import annotations

import pytest

from konnect.settings_file import parse


def test_the_file_a_server_generates():
    # packages/svelte/src/shell/add-printer/presentation.ts (buildIni)
    text = "[service::connect]\nhostname = 192.168.1.50\nport = 8080\ntls = 0"
    assert parse(text) == {
        "hostname": "192.168.1.50", "port": 8080, "tls": False,
        "custom_cert": False}


def test_tls_with_a_custom_certificate_and_windows_line_ends():
    text = ("﻿[service::connect]\r\nhostname = connect.example\r\n"
            "port = 8443\r\ntls = 1\r\ncustom_cert = 1\r\n")
    assert parse(text) == {
        "hostname": "connect.example", "port": 8443, "tls": True,
        "custom_cert": True}


def test_the_words_a_person_writes_by_hand():
    assert parse("[service::connect]\nhostname=pcl.lan\ntls = false")["tls"] is False
    assert parse("[service::connect]\nhostname=pcl.lan\ntls = true")["tls"] is True


def test_a_missing_port_follows_tls():
    assert parse("[service::connect]\nhostname = a.lan\ntls = 1")["port"] == 443
    assert parse("[service::connect]\nhostname = a.lan")["port"] == 80


def test_another_printers_token_is_not_read():
    out = parse("[service::connect]\nhostname = a.lan\nport = 8080\n"
                "tls = 0\ntoken = SECRET\n\n[network]\nssid = home")
    assert "token" not in out and "SECRET" not in repr(out)


@pytest.mark.parametrize("text, said", [
    ("hello", "not a printer settings file"),
    ("[network]\nssid = home", "no [service::connect] section"),
    ("[service::connect]\nport = 8080", "names no hostname"),
    ("[service::connect]\nhostname = http://a.lan/x", "not a hostname"),
    ("[service::connect]\nhostname = a.lan\nport = eighty", "not a number"),
    ("[service::connect]\nhostname = a.lan\nport = 70000", "out of range"),
    ("[service::connect]\nhostname = a.lan\ntls = maybe", "neither on nor off"),
    ("[service::connect]\nhostname = a.lan\n" + "x" * 20000, "too large"),
])
def test_a_file_that_names_no_usable_server(text, said):
    with pytest.raises(ValueError, match=said.replace("[", r"\[").replace("]", r"\]")):
        parse(text)
