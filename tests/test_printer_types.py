"""The onboarding page's printer types, by server and machine."""
from types import SimpleNamespace

from tests import _compat  # noqa: F401
from konnect import web


def _types(backend: str, snapmaker: bool) -> dict:
    printer = SimpleNamespace(
        backend=backend, type=None,
        actions=SimpleNamespace(snapmaker=snapmaker),
    )
    client = web.create_app(printer).test_client()
    return client.get("/printer-types").get_json()


def test_cloud_offers_the_toolchanger_profile():
    got = _types("connect", snapmaker=False)
    names = [t["name"] for t in got["types"]]
    assert {"XL", "HT90", "MK4S", "COREONE"} <= set(names)
    assert got["default"] == "HT90"
    xl = next(t for t in got["types"] if t["name"] == "XL")
    assert "upload" in xl["warning"].lower()


def test_a_snapmaker_is_an_xl_on_the_cloud_and_itself_on_a_server():
    assert _types("connect", snapmaker=True)["default"] == "XL"
    assert _types("pcl", snapmaker=True)["default"] == "U1"
    assert _types("pcl", snapmaker=False)["default"] == "MK4S"
