"""CLI entry: `python -m konnect` / `konnect`."""
from __future__ import annotations

import logging
import logging.handlers
import os
import sys
from argparse import ArgumentParser
from contextlib import suppress
from pathlib import Path
from threading import Event

from prusa.connect.printer import __version__ as sdk_version
from prusa.connect.printer import const

# Extend the SDK's PrinterType enum with newer Prusa models (MK4S,
# Core One, etc.). These aren't in the stock SDK, but konnect
# implements both the legacy and Buddy-style file protocols (see
# konnect.modern_fs), so all three — HT90, MK4S, COREONE — are
# supported end-to-end. Import installs the members into the enum
# before anything else touches PrinterType.
from . import printer_types  # noqa: F401
printer_types.install()
printer_types.install_commands()

# Optional HTTP-traffic spy (debug only). Gated on an env var so it
# costs nothing in production; set KONNECT_HTTP_SPY=1 in the service
# unit (via /etc/systemd/system/konnect.service.d/spy.conf) to enable.
# Writes every Session.request() body + response headers to
# /tmp/konnect_http.log — useful for diagnosing Connect-side issues.
if os.environ.get("KONNECT_HTTP_SPY"):
    from . import _http_spy  # noqa: F401

from . import __version__
from .config import Config
from .printer import KonnectPrinter
from .web import run_in_thread

LOG_FORMAT = (
    "%(asctime)s %(levelname)s {%(module)s.%(funcName)s():%(lineno)d} "
    "[%(threadName)s]: %(message)s"
)
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


def _setup_logging(debug: bool, log_path: Path | None) -> None:
    """Attach a stdout handler (→ journald) and an optional rotating
    file handler at the configured path (klipper convention).

    Stdout is always attached so `journalctl -u konnect` keeps working
    for systemd-style debugging. The file handler lets users tail
    ~/printer_data/logs/konnect.log alongside klipper.log / moonraker.log.
    """
    root = logging.root
    root.setLevel(logging.DEBUG if debug else logging.INFO)

    fmt = logging.Formatter(LOG_FORMAT, datefmt=DATE_FORMAT)

    stdout = logging.StreamHandler(sys.stdout)
    stdout.setFormatter(fmt)
    root.addHandler(stdout)

    if log_path is not None:
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            # 10 MB × 3 rollovers — plenty for konnect's modest logging,
            # matches the per-file cap Moonraker uses by default.
            file_handler = logging.handlers.RotatingFileHandler(
                log_path,
                maxBytes=10 * 1024 * 1024,
                backupCount=3,
            )
            file_handler.setFormatter(fmt)
            root.addHandler(file_handler)
        except OSError as exc:
            # Don't let a log-file problem keep the service from starting —
            # stdout/journald will still capture everything.
            logging.getLogger(__name__).warning(
                "Could not open log file %s: %s (falling back to journald only)",
                log_path, exc,
            )

    if debug:
        logging.getLogger("connect-printer").setLevel(logging.DEBUG)


def main() -> int:
    parser = ArgumentParser(
        prog="konnect",
        description="Prusa Connect bridge for generic Klipper/Moonraker printers.",
    )
    parser.add_argument("-d", "--debug", action="store_true")
    parser.add_argument("--version", action="store_true")
    parser.add_argument("--config", type=str, default=None)
    args = parser.parse_args()

    if args.version:
        print(f"konnect: {__version__}")
        print(f"prusa-connect-sdk: {sdk_version}")
        return 0

    # Load config FIRST (uses print() / stderr for its own tracing) so
    # we know where to put logs, then wire logging.
    cfg = Config.load(args.config)
    log_path = Path(cfg.log_path) if cfg.log_path else None
    _setup_logging(debug=args.debug, log_path=log_path)

    log = logging.getLogger(__name__)
    log.info(
        "konnect %s starting (sdk %s, pid %s, log → %s)",
        __version__, sdk_version, os.getpid(), log_path or "stdout only",
    )

    if cfg.backend == "u1":
        # A Snapmaker U1 as itself: no SDK printer, no printer type, no
        # telemetry of our own. The server's U1 driver reads Moonraker
        # through the tunnel; konnect pairs and relays.
        from .tunnel import run as run_tunnel
        scheme = "https" if cfg.pcl_tls else "http"
        # No pcl_host is fine: the page asks for the server.
        pinned = (f"{scheme}://{cfg.pcl_host}:{cfg.pcl_port}"
                  if cfg.pcl_host else "")
        return run_tunnel(
            pinned, cfg.pcl_connector,
            cfg.moonraker_host, cfg.moonraker_port, cfg.u1_state_path,
            cfg.web_host, cfg.web_port,
        )

    # Shorter SDK HTTP timeout — registration polling feels laggy with default.
    const.CONNECTION_TIMEOUT = 5

    printer = KonnectPrinter(cfg)
    printer.start()
    run_in_thread(printer, debug=args.debug)

    event = Event()
    with suppress(KeyboardInterrupt):
        event.wait()

    printer.stop()
    printer.wait()
    return 0


if __name__ == "__main__":
    sys.exit(main())
