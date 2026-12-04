"""Snapmaker U1 transport — the printer as itself on a self-hosted server.

The ``pcl`` backend makes a U1 speak the xBuddy dialect, which the server
reads as a Prusa printer with no profile. This backend does not translate
anything. The server carries a driver for the U1 (github.com/hanzov69/
pcl-u1-driver) that already reads a U1 through Moonraker: its factory
serial, its four heads, the filament in each. That driver normally dials
the printer. Here the printer dials the driver instead, and konnect joins
that connection to the Moonraker beside it:

    server (driver)  <== websocket ==>  konnect  <== websocket ==>  Moonraker

What travels is Moonraker's own JSON-RPC, so the driver is the client on
this connection exactly as it is on one it dialled itself, and the server
shows the same Snapmaker U1 either way.

Pairing is by code, against the routes the driver mounts under
``/connectors/<connector>``:

    POST /register         {"serial", "model", "firmware"} -> {"code", "claim"}
    GET  /register?claim=  202 until a person approves the code, then {"token"}
    GET  /ws               Authorization: Bearer <token>, upgraded to the tunnel

The code is what a person compares on the server's Add a printer page. The
claim and the token never leave this machine.

This module imports nothing from the Prusa SDK, so it also runs on its own:

    python -m konnect.tunnel --server http://192.168.1.50:8080

The server is the one konnect.cfg names (pcl_host / pcl_port / pcl_tls),
or the one chosen on the page: typed in, or read from the
prusa_printer_settings.ini the server offers on its Add a printer page.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Any

import requests
import websocket

log = logging.getLogger(__name__)

# How often the claim is polled while a person has not approved the code.
POLL_INTERVAL = 3.0
# How long to wait before dialling again after a connection ended.
RETRY_INTERVAL = 5.0
# One HTTP call to the server or to Moonraker.
HTTP_TIMEOUT = 10.0
# How long a relay read blocks before it checks whether to stop.
RECV_TIMEOUT = 1.0

DEFAULT_STATE_PATH = Path.home() / "printer_data" / "config" / ".konnect-u1.json"


@dataclass
class State:
    """What pairing leaves behind. Kept in a file only this user reads."""

    # address is the server chosen on the page, as an origin. It outlives a
    # pairing. server is the driver's base URL the claim or token is for.
    address: str = ""
    server: str = ""
    code: str = ""
    claim: str = ""
    token: str = ""

    @classmethod
    def load(cls, path: Path) -> "State":
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls()
        known = {k: str(raw.get(k) or "") for k in cls.__dataclass_fields__}
        return cls(**known)

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        scratch = path.with_name(path.name + ".tmp")
        fd = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(asdict(self), handle)
        os.replace(scratch, path)


class Rejected(Exception):
    """The server no longer knows this machine's claim or token."""


class U1Tunnel:
    """Pairs with the server's U1 driver and relays Moonraker to it."""

    def __init__(self, server: str, connector: str = "u1",
                 moonraker_host: str = "127.0.0.1", moonraker_port: int = 7125,
                 state_path: Path | str | None = None):
        self.connector = connector.strip("/") or "u1"
        self.moonraker_http = f"http://{moonraker_host}:{moonraker_port}"
        self.moonraker_ws = f"ws://{moonraker_host}:{moonraker_port}/websocket"
        self.state_path = Path(state_path or DEFAULT_STATE_PATH)
        self.state = State.load(self.state_path)
        # A server chosen on the page wins over the one konnect.cfg names,
        # which is only where a machine that was never set up starts from.
        self.server = self.state.address or server.rstrip("/")
        if self.state.server and self.state.server != self.base:
            # A token belongs to the server that issued it.
            log.info("Server changed from %s to %s; pairing again",
                     self.state.server, self.base)
            self.state = State(address=self.state.address)
        self.machine: dict[str, str] = {}
        self.connected = False
        self.last_error = ""
        self._lock = Lock()
        self._stop = Event()
        self._wake = Event()
        self._thread: Thread | None = None

    # ---- addresses ---------------------------------------------------------

    @property
    def base(self) -> str:
        return f"{self.server}/connectors/{self.connector}"

    @property
    def tunnel_url(self) -> str:
        scheme, _, rest = self.base.partition("://")
        return f"{'wss' if scheme == 'https' else 'ws'}://{rest}/ws"

    # ---- what the page shows -----------------------------------------------

    def status(self) -> dict[str, Any]:
        with self._lock:
            if not self.server:
                phase = "needs_server"
            elif self.connected:
                phase = "connected"
            elif self.state.token:
                phase = "paired"
            elif self.state.code:
                phase = "waiting_for_approval"
            else:
                phase = "starting"
            return {
                "backend": "u1",
                "phase": phase,
                "server": self.server,
                "connector": self.connector,
                "approve_url": f"{self.server}/printers/add",
                "code": self.state.code if phase == "waiting_for_approval" else "",
                "machine": dict(self.machine),
                "error": self.last_error,
            }

    def unpair(self) -> None:
        """Forget the pairing. The next loop registers again."""
        with self._lock:
            self.state = State(address=self.state.address)
            self.state.save(self.state_path)
        self._wake.set()

    def set_server(self, hostname: str, port: int, tls: bool) -> None:
        """Point this machine at a server. Any pairing is with the server
        that made it, so it is forgotten and the machine registers again."""
        hostname = hostname.strip()
        if not hostname or any(c.isspace() for c in hostname) or "/" in hostname:
            raise ValueError("Enter the server's hostname or address")
        if not 0 < int(port) < 65536:
            raise ValueError(f"The port {port} is out of range")
        address = f"{'https' if tls else 'http'}://{hostname}:{int(port)}"
        with self._lock:
            self.server = address
            self.state = State(address=address)
            self.state.save(self.state_path)
            self.last_error = ""
        log.info("Server set to %s", address)
        self._wake.set()

    # ---- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        self._thread = Thread(target=self.loop, name="konnect-u1-tunnel", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def loop(self) -> None:
        while not self._stop.is_set():
            try:
                if not self.server:
                    pause = RETRY_INTERVAL
                elif self.state.token:
                    self._relay()
                    pause = RETRY_INTERVAL
                else:
                    pause = self._pair()
                self._note("")
            except Rejected as exc:
                log.warning("%s; pairing again", exc)
                with self._lock:
                    self.state = State(address=self.state.address)
                    self.state.save(self.state_path)
                pause = 0.0
            except Exception as exc:  # noqa: BLE001 - the loop must survive
                self._note(str(exc))
                log.warning("U1 tunnel: %s", exc)
                pause = RETRY_INTERVAL
            self._wake.wait(pause)
            self._wake.clear()

    def _note(self, error: str) -> None:
        with self._lock:
            self.last_error = error

    # ---- pairing -----------------------------------------------------------

    def describe_machine(self) -> dict[str, str]:
        """What this machine says it is, from Snapmaker's Moonraker."""
        info = requests.get(f"{self.moonraker_http}/machine/system_info",
                            timeout=HTTP_TIMEOUT).json()
        product = (info.get("result", {}).get("system_info", {})
                   .get("product_info") or {})
        serial = str(product.get("serial_number") or "").strip().upper()
        if not serial:
            raise RuntimeError(
                "Moonraker reports no product_info.serial_number, so this "
                "is not a Snapmaker U1 the server's driver can name")
        printer = requests.get(f"{self.moonraker_http}/printer/info",
                               timeout=HTTP_TIMEOUT).json().get("result", {})
        return {
            "serial": serial,
            "model": "U1",
            "firmware": str(printer.get("software_version")
                            or product.get("firmware_version") or ""),
            "name": str(product.get("device_name") or ""),
        }

    def _pair(self) -> float:
        """One step of pairing. Returns how long to wait before the next."""
        if not self.state.claim:
            self.machine = self.describe_machine()
            answer = requests.post(
                f"{self.base}/register", timeout=HTTP_TIMEOUT,
                json={k: self.machine[k] for k in ("serial", "model", "firmware")},
            )
            if answer.status_code == 404:
                raise RuntimeError(
                    f"{self.base} answers 404: the server has no connector "
                    f"named {self.connector!r} with the Snapmaker U1 driver")
            answer.raise_for_status()
            body = answer.json()
            with self._lock:
                self.state = State(address=self.state.address,
                                   server=self.base, code=body["code"],
                                   claim=body["claim"])
                self.state.save(self.state_path)
            log.info("Registered with %s. Approve code %s at %s/printers/add",
                     self.base, body["code"], self.server)
            return POLL_INTERVAL

        answer = requests.get(f"{self.base}/register", timeout=HTTP_TIMEOUT,
                              params={"claim": self.state.claim})
        if answer.status_code == 202:
            return POLL_INTERVAL
        if answer.status_code == 404:
            raise Rejected("the registration expired or was rejected")
        answer.raise_for_status()
        with self._lock:
            self.state = State(address=self.state.address, server=self.base,
                               token=answer.json()["token"])
            self.state.save(self.state_path)
        log.info("Approved. Paired with %s", self.base)
        return 0.0

    # ---- the tunnel --------------------------------------------------------

    def _relay(self) -> None:
        """Hold one tunnel open until either end closes it."""
        try:
            up = websocket.create_connection(
                self.tunnel_url, timeout=HTTP_TIMEOUT,
                header=[f"Authorization: Bearer {self.state.token}"],
            )
        except websocket.WebSocketBadStatusException as exc:
            if exc.status_code == 401:
                raise Rejected("the server no longer accepts this "
                               "machine's token") from exc
            raise
        try:
            down = websocket.create_connection(self.moonraker_ws,
                                               timeout=HTTP_TIMEOUT)
        except Exception:
            up.close()
            raise

        from . import __version__
        from .relay import RelayCalls

        ended = Event()
        # The calls konnect answers itself (see relay.py). Its answers and
        # Moonraker's go up the same socket from two threads.
        up_lock = Lock()

        def reply(text: str) -> None:
            with up_lock:
                up.send(text)

        calls = RelayCalls(self.moonraker_http, reply, __version__)
        pumps = [
            Thread(target=self._pump, args=(up, down, ended, None, calls),
                   name="konnect-u1-down", daemon=True),
            Thread(target=self._pump, args=(down, up, ended, up_lock, None),
                   name="konnect-u1-up", daemon=True),
        ]
        with self._lock:
            self.connected = True
            # Whatever went wrong on an earlier attempt is over: the page
            # must not show it beside "Connected".
            self.last_error = ""
        log.info("Tunnel open: %s <-> %s", self.tunnel_url, self.moonraker_ws)
        try:
            for pump in pumps:
                pump.start()
            while not ended.wait(RECV_TIMEOUT):
                if self._stop.is_set() or not self.state.token:
                    break
        finally:
            ended.set()
            calls.close()
            for sock in (up, down):
                try:
                    sock.close()
                except Exception:  # noqa: BLE001 - already gone
                    pass
            for pump in pumps:
                pump.join(timeout=RECV_TIMEOUT * 2)
            with self._lock:
                self.connected = False
            log.info("Tunnel closed")

    @staticmethod
    def _pump(source: Any, sink: Any, ended: Event, sink_lock: Any = None,
              calls: Any = None) -> None:
        """Copy frames one way. Pings are answered by the socket itself.

        ``calls`` is given for the frames that come from the server: the
        ones konnect answers itself are not passed on.
        """
        source.settimeout(RECV_TIMEOUT)
        try:
            while not ended.is_set():
                try:
                    opcode, data = source.recv_data()
                except websocket.WebSocketTimeoutException:
                    continue
                if opcode == websocket.ABNF.OPCODE_CLOSE:
                    return
                if opcode == websocket.ABNF.OPCODE_BINARY and calls is not None:
                    calls.binary(data)
                    continue
                if opcode == websocket.ABNF.OPCODE_TEXT and calls is not None \
                        and calls.text(data):
                    continue
                if opcode in (websocket.ABNF.OPCODE_TEXT,
                              websocket.ABNF.OPCODE_BINARY):
                    if sink_lock is None:
                        sink.send(data, opcode=opcode)
                    else:
                        with sink_lock:
                            sink.send(data, opcode=opcode)
        except Exception as exc:  # noqa: BLE001 - either end going away
            log.debug("relay ended: %s", exc)
        finally:
            ended.set()


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>konnect — Snapmaker U1</title>
<style>
 body{font:16px/1.5 system-ui,sans-serif;margin:0;padding:24px 16px;background:#16181c;color:#e8eaed}
 main{max-width:520px;margin:0 auto}
 h1{font-size:20px;margin:0 0 4px} p{margin:8px 0;color:#aab0b8}
 .code{font:700 40px/1.2 ui-monospace,monospace;letter-spacing:.12em;color:#fff;margin:16px 0}
 .ok{color:#6fd08c} .err{color:#ff8a80}
 a{color:#8ab4f8} button{font:inherit;padding:8px 14px;border-radius:6px;border:1px solid #444;background:#22262c;color:#e8eaed;cursor:pointer;margin-top:16px}
 details{margin-top:24px} summary{cursor:pointer;color:#8ab4f8} input{font:inherit;padding:6px;border-radius:6px;border:1px solid #444;background:#22262c;color:#e8eaed}
 dl{display:grid;grid-template-columns:auto 1fr;gap:4px 16px;margin:16px 0;color:#aab0b8} dd{margin:0;color:#e8eaed;overflow-wrap:anywhere}
</style></head><body><main>
<h1>Snapmaker U1 on your Prusa Connect server</h1>
<div id="body"><p>Loading…</p></div>
<button id="unpair" hidden>Unpair</button>
<details id="server-form"><summary>Server</summary>
 <p>Load the <code>prusa_printer_settings.ini</code> from your server's Add a printer page, or enter the address the printers dial.</p>
 <input id="file" type="file" accept=".ini,text/plain">
 <p><input id="host" placeholder="hostname or IP" size="18"> <input id="port" type="number" value="8080" style="width:6em"> <label><input id="tls" type="checkbox"> TLS</label></p>
 <p id="note" hidden></p>
 <button id="save">Use this server</button>
 <p>Changing the server pairs this machine again.</p>
</details>
<script>
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
async function draw(){
  let s; try{ s=await (await fetch('status')).json(); }catch(e){ return; }
  const m=s.machine||{}; let h='';
  if(s.phase==='waiting_for_approval'){
    h+='<p>Approve this code on the server:</p><div class="code">'+esc(s.code.slice(0,4))+'-'+esc(s.code.slice(4))+'</div>'
      +'<p><a href="'+esc(s.approve_url)+'" target="_blank" rel="noopener">Open Add a printer</a>, check the code matches, and approve it.</p>';
  }else if(s.phase==='connected'){ h+='<p class="ok">Connected. The server shows this machine as a Snapmaker U1.</p>';
  }else if(s.phase==='paired'){ h+='<p>Paired. Connecting…</p>';
  }else if(s.phase==='needs_server'){ h+='<p>Choose the server this machine joins, below.</p>'; document.getElementById('server-form').open=true;
  }else{ h+='<p>Registering with the server…</p>'; }
  if(s.error) h+='<p class="err">'+esc(s.error)+'</p>';
  h+='<dl><dt>Server</dt><dd>'+esc(s.server)+'</dd><dt>Connector</dt><dd>'+esc(s.connector)+'</dd>'
    +(m.serial?'<dt>Serial</dt><dd>'+esc(m.serial)+'</dd>':'')+(m.firmware?'<dt>Firmware</dt><dd>'+esc(m.firmware)+'</dd>':'')+'</dl>';
  document.getElementById('body').innerHTML=h;
  if(!filled && s.server){ try{ const u=new URL(s.server); $('host').value=u.hostname; $('port').value=u.port||(u.protocol==='https:'?443:80); $('tls').checked=u.protocol==='https:'; filled=true; }catch(e){} }
  document.getElementById('unpair').hidden=!(s.phase==='connected'||s.phase==='paired'||s.phase==='waiting_for_approval');
}
const $=id=>document.getElementById(id);
const say=(text,bad)=>{ const n=$('note'); n.textContent=text; n.className=bad?'err':''; n.hidden=false; };
let filled=false;
$('file').onchange=async ev=>{
  const f=ev.target.files[0]; if(!f) return;
  try{ const r=await fetch('settings-file',{method:'POST',headers:{'Content-Type':'text/plain'},body:await f.text()});
    const d=await r.json(); if(!r.ok) throw new Error(d.error||'Could not read that file');
    $('host').value=d.hostname; $('port').value=d.port; $('tls').checked=!!d.tls; filled=true;
    say('Loaded '+d.hostname+':'+d.port+' from '+f.name+'. Check it, then choose Use this server.'
      +(d.custom_cert?' The file asks for a custom certificate, which konnect does not load.':''));
  }catch(e){ say(e.message,true); }
  ev.target.value='';
};
$('save').onclick=async()=>{
  try{ const r=await fetch('server',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({hostname:$('host').value,port:parseInt($('port').value,10)||8080,tls:$('tls').checked})});
    const d=await r.json(); if(!r.ok) throw new Error(d.error||'Could not set the server');
    say('Server set. Registering…'); draw();
  }catch(e){ say(e.message,true); }
};
document.getElementById('unpair').onclick=async()=>{ await fetch('unpair',{method:'POST'}); draw(); };
draw(); setInterval(draw,2000);
</script></main></body></html>
"""


def create_app(tunnel: U1Tunnel):
    """The onboarding page of the u1 backend: the code, and the state."""
    from flask import Flask, Response, jsonify, request

    from .settings_file import MAX_BYTES, parse

    app = Flask(__name__, static_folder=None)

    @app.get("/")
    def index():
        return Response(PAGE, mimetype="text/html")

    @app.get("/status")
    def status():
        return jsonify(tunnel.status())

    @app.post("/settings-file")
    def settings_file():
        raw = request.get_data(cache=False)[:MAX_BYTES + 1]
        try:
            return jsonify(parse(raw.decode("utf-8", errors="replace")))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    @app.post("/server")
    def server():
        asked = request.get_json(silent=True) or {}
        try:
            tunnel.set_server(str(asked.get("hostname") or ""),
                              int(asked.get("port") or 8080),
                              bool(asked.get("tls")))
        except (ValueError, TypeError) as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(tunnel.status())

    @app.post("/unpair")
    def unpair():
        tunnel.unpair()
        return jsonify(tunnel.status())

    return app


def run(server: str, connector: str = "u1", moonraker_host: str = "127.0.0.1",
        moonraker_port: int = 7125, state_path: Path | str | None = None,
        web_host: str = "0.0.0.0", web_port: int = 7130) -> int:  # noqa: S104
    """Run the tunnel and its page until interrupted."""
    tunnel = U1Tunnel(server, connector, moonraker_host, moonraker_port, state_path)
    tunnel.start()
    app = create_app(tunnel)
    try:
        app.run(host=web_host, port=web_port, threaded=True, use_reloader=False)
    except KeyboardInterrupt:
        pass
    finally:
        tunnel.stop()
    return 0


def main() -> int:
    from argparse import ArgumentParser

    parser = ArgumentParser(prog="konnect.tunnel", description=__doc__.split("\n")[0])
    parser.add_argument("--server", default="",
                        help="the server's printer address, e.g. http://192.168.1.50:8080")
    parser.add_argument("--connector", default="u1")
    parser.add_argument("--moonraker-host", default="127.0.0.1")
    parser.add_argument("--moonraker-port", type=int, default=7125)
    parser.add_argument("--state", default=None)
    parser.add_argument("--web-host", default="127.0.0.1")
    parser.add_argument("--web-port", type=int, default=7130)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    return run(args.server, args.connector, args.moonraker_host,
               args.moonraker_port, args.state, args.web_host, args.web_port)


if __name__ == "__main__":
    raise SystemExit(main())
