/* Tiny SPA for onboarding + dashboard. No framework — served from Flask. */
(() => {
  const $ = (sel) => document.querySelector(sel);
  const show = (id) => {
    document.querySelectorAll(".step").forEach((s) => (s.hidden = true));
    const el = document.getElementById(id);
    if (el) el.hidden = false;
  };

  // The onboarding SPA is always served from <base>/static/index.html.
  // The API roots live one directory up. Compute BASE_URL from where
  // we're loaded so it works both at :7130/ (BASE="/") and behind an
  // nginx proxy at /konnect/ (BASE="/konnect/").
  const BASE_URL = new URL("../", window.location.href).pathname;

  // Build a prefixed API path. Leading slash on `path` is ignored so
  // callers can write either `/connection` or `connection`.
  const api_url = (path) => BASE_URL + path.replace(/^\//, "");

  const api = async (method, path, body) => {
    const res = await fetch(api_url(path), {
      method,
      headers: body ? { "Content-Type": "application/json" } : undefined,
      body: body ? JSON.stringify(body) : undefined,
    });
    let data = null;
    try { data = await res.json(); } catch { /* no body */ }
    if (!res.ok) {
      const msg = data?.error || `${res.status} ${res.statusText}`;
      throw new Error(msg);
    }
    return data;
  };
  const flashError = (msg) => {
    const el = $("#error");
    el.textContent = msg;
    el.hidden = false;
    setTimeout(() => (el.hidden = true), 6000);
  };

  /* ---- state ---------------------------------------------------------- */
  const state = {
    selectedType: null,
    selectedCamera: null,
    printer: null,
    types: [],
    connection: null,
    pollTimer: null,
  };

  /* ---- step 1: printer type ------------------------------------------ */
  // Small helper: text→HTML escape so a warning containing <>&" renders
  // as text, not as markup.
  const esc = (s) => String(s ?? "")
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");

  const renderTypes = (list, current, defaultType) => {
    const container = $("#type-list");
    container.innerHTML = "";
    // Server returns types in recommended order. Pre-select the
    // server-provided `default` (falls back to current, then first).
    const preselect = current || defaultType || (list[0] && list[0].name);
    for (const t of list) {
      const card = document.createElement("div");
      card.className = "type-card";
      if (t.name === preselect) card.classList.add("selected");
      card.dataset.name = t.name;
      card.innerHTML = `
        <div class="name">${esc(t.label)}</div>
        <div class="desc">${esc(t.description)}</div>
        ${t.recommended_for
          ? `<div class="rec">Best for: ${esc(t.recommended_for)}</div>`
          : ""}
        ${t.warning
          ? `<div class="warn">${esc(t.warning)}</div>`
          : ""}
      `;
      card.addEventListener("click", () => {
        document.querySelectorAll(".type-card").forEach((c) =>
          c.classList.remove("selected"));
        card.classList.add("selected");
        state.selectedType = t.name;
        $("#type-next").disabled = false;
      });
      container.appendChild(card);
    }
    state.selectedType = preselect;
    $("#type-next").disabled = !state.selectedType;
  };

  /* ---- step 2: identity ---------------------------------------------- */
  const fillIdentity = () => {
    $("#sn").value = state.printer.serial_number || "";
    // A machine that knows its own serial (Snapmaker's Moonraker
    // publishes it) gets a one-click way to adopt it.
    const factory = state.printer.factory_serial;
    const hint = $("#factory-serial-hint");
    hint.hidden = !factory || factory === $("#sn").value;
    if (factory) $("#factory-serial").textContent = factory;
    $("#name").value = state.printer.name || state.printer.device_name || "";
    $("#location").value = state.printer.location || "";
  };

  /* ---- step 3: registration ------------------------------------------ */
  const drawQR = (text) => {
    // Server renders a PNG using Python's qrcode lib. Use api_url so
    // the /qr endpoint resolves correctly behind the nginx proxy.
    const img = $("#qr");
    img.src = api_url("qr?data=" + encodeURIComponent(text));
  };

  const pollConnection = () => {
    clearTimeout(state.pollTimer);
    state.pollTimer = setTimeout(async () => {
      try {
        const c = await api("GET", "/connection");
        state.connection = c;
        if (c.registration === "FINISHED") {
          $("#register-status").textContent = "Registered!";
          $("#register-status").classList.add("ok");
          setTimeout(() => gotoCamera(), 800);
          return;
        }
      } catch (e) {
        console.warn(e);
      }
      pollConnection();
    }, 2000);
  };

  // Server choice: official Prusa Connect (default) or a custom,
  // Connect-compatible server (host/port/tls). The service picks the
  // matching transport from the hostname.
  const serverOpts = () => {
    if (!$("#server-custom").checked) {
      return { hostname: "connect.prusa3d.com", tls: true, port: 443 };
    }
    const hostname = $("#server-host").value.trim();
    if (!hostname) throw new Error("Enter the custom server's hostname");
    return {
      hostname,
      tls: $("#server-tls").checked,
      port: parseInt($("#server-port").value, 10) || 8080,
    };
  };

  // A prusa_printer_settings.ini names the same host, port and TLS the
  // fields above ask for. The service reads it; the fields are filled
  // and stay editable, and nothing is registered until Get code.
  const loadSettingsFile = async (ev) => {
    const file = ev.target.files && ev.target.files[0];
    const note = $("#server-file-note");
    if (!file) return;
    try {
      const res = await fetch(api_url("/connection/settings-file"), {
        method: "POST",
        headers: { "Content-Type": "text/plain" },
        body: await file.text(),
      });
      const found = await res.json();
      if (!res.ok) throw new Error(found.error || "Could not read that file");
      $("#server-custom").checked = true;
      toggleCustomFields();
      $("#server-host").value = found.hostname;
      $("#server-port").value = found.port;
      $("#server-tls").checked = !!found.tls;
      note.textContent = `Loaded ${found.hostname}:${found.port} from ${file.name}.`
        + (found.custom_cert
          ? " The file asks for a custom certificate, which konnect does not load: the server's certificate has to be one this machine already trusts."
          : "");
      note.style.color = "";
    } catch (e) {
      note.textContent = e.message;
      note.style.color = "var(--danger, #c0392b)";
    }
    note.hidden = false;
    ev.target.value = "";
  };

  const toggleCustomFields = () => {
    $("#custom-server-fields").hidden = !$("#server-custom").checked;
  };

  const startRegister = async () => {
    try {
      const r = await api("POST", "/connection", { connect: serverOpts() });
      $("#code-box").textContent = r.code || "—";
      drawQR(r.url || "https://connect.prusa3d.com/add");
      $("#connect-link").href = r.url || "https://connect.prusa3d.com/add";
      $("#register-result").hidden = false;
      $("#register-go").hidden = true;
      pollConnection();
    } catch (e) {
      flashError(e.message);
    }
  };

  const cancelRegister = async () => {
    clearTimeout(state.pollTimer);
    try { await api("DELETE", "/connection"); } catch {}
    $("#register-result").hidden = true;
    $("#register-go").hidden = false;
    $("#register-status").classList.remove("ok");
    $("#register-status").textContent = "Waiting for Connect…";
  };

  /* ---- step 4: camera ------------------------------------------------- */
  const renderCameras = (detected, selectedUrl) => {
    const container = $("#camera-list");
    container.innerHTML = "";
    if (!detected.length) {
      container.innerHTML = `<p class="help" style="margin:8px 0;">
        No Crowsnest streams detected. Enter a custom snapshot URL below
        or skip and configure later.</p>`;
      return;
    }
    for (const c of detected) {
      const row = document.createElement("div");
      row.className = "cam-row";
      if (c.snapshot_url === selectedUrl) row.classList.add("selected");
      row.innerHTML = `
        <div>
          <div class="cam-name">${c.name} <span style="color:var(--muted);font-size:12px;">(${c.mode}:${c.port})</span></div>
          <div class="cam-url">${c.snapshot_url}</div>
        </div>`;
      row.addEventListener("click", () => {
        document.querySelectorAll(".cam-row").forEach((r) =>
          r.classList.remove("selected"));
        row.classList.add("selected");
        state.selectedCamera = c;
        $("#custom-url").value = "";
      });
      container.appendChild(row);
    }
  };

  /* ---- step 5: dashboard --------------------------------------------- */
  const renderSummary = (conn, printer, cam) => {
    const dl = $("#summary");
    dl.innerHTML = "";
    const addRow = (k, v, cls) => {
      const dt = document.createElement("dt");
      dt.textContent = k;
      const dd = document.createElement("dd");
      dd.textContent = v ?? "—";
      if (cls) dd.classList.add(cls);
      dl.appendChild(dt);
      dl.appendChild(dd);
    };
    addRow("Printer type", printer.printer_type);
    addRow("Serial number", printer.serial_number);
    addRow("Firmware", printer.firmware);
    addRow("Fingerprint",
      printer.fingerprint ? printer.fingerprint.slice(0, 16) + "…" : null);
    addRow("Connect status",
      conn.status?.message ?? "—",
      conn.status?.ok ? "ok" : "bad");
    addRow("Token", conn.token ? conn.token.slice(0, 10) + "…" : "(none)",
      conn.token ? "ok" : "bad");
    addRow("Webcam",
      cam.selected?.snapshot_url || "(none)",
      cam.selected?.registered ? "ok" : null);
  };

  /* ---- navigation ----------------------------------------------------- */
  const gotoTypePicker = () => show("step-type");
  const gotoIdentity  = () => { fillIdentity(); show("step-identity"); };
  const gotoRegister  = () => {
    $("#register-result").hidden = true;
    $("#register-go").hidden = false;
    show("step-register");
  };
  const gotoCamera    = async () => {
    show("step-camera");
    try {
      const cams = await api("GET", "/cameras");
      renderCameras(cams.detected, cams.selected?.snapshot_url);
      if (cams.selected?.snapshot_url) {
        state.selectedCamera = {
          snapshot_url: cams.selected.snapshot_url,
          name: cams.selected.stream_name,
        };
      }
    } catch (e) {
      flashError(e.message);
    }
  };
  const gotoDashboard = async () => {
    show("step-done");
    try {
      const [p, c, cams] = await Promise.all([
        api("GET", "/printer"),
        api("GET", "/connection"),
        api("GET", "/cameras"),
      ]);
      renderSummary(c, p, cams);
    } catch (e) {
      flashError(e.message);
    }
  };

  /* ---- button wiring ------------------------------------------------- */
  document.addEventListener("DOMContentLoaded", async () => {
    try {
      const [p, c, pt] = await Promise.all([
        api("GET", "/printer"),
        api("GET", "/connection"),
        api("GET", "/printer-types"),
      ]);
      state.printer = p;
      state.connection = c;
      state.types = pt.types;
      renderTypes(pt.types, pt.current, pt.default);

      // If already registered, jump straight to dashboard.
      if (c.registration === "FINISHED" && c.token) {
        gotoDashboard();
      } else if (pt.types.length <= 1) {
        // Single supported type — skip the picker entirely.
        state.selectedType = pt.current || pt.default;
        gotoIdentity();
      } else {
        gotoTypePicker();
      }
    } catch (e) {
      flashError("Couldn't reach konnect service: " + e.message);
    }
  });

  $("#type-next").addEventListener("click", async () => {
    // The choice takes effect at once and is saved to konnect.cfg.
    if (state.selectedType && state.selectedType !== state.printer.printer_type) {
      try {
        await api("POST", "/printer", { printer_type: state.selectedType });
        state.printer = await api("GET", "/printer");
      } catch (e) {
        flashError(e.message);
        return;
      }
    }
    gotoIdentity();
  });
  $("#use-factory-serial").addEventListener("click", () => {
    $("#sn").value = state.printer.factory_serial || "";
    $("#factory-serial-hint").hidden = true;
  });
  $("#identity-back").addEventListener("click", () => {
    // If there's only one supported type the picker was skipped —
    // bounce back to the picker anyway (it just shows the single type
    // informationally), which is less confusing than disabling the
    // button.
    gotoTypePicker();
  });
  $("#identity-next").addEventListener("click", async () => {
    try {
      await api("POST", "/printer", {
        serial_number: $("#sn").value.trim(),
        name: $("#name").value.trim(),
        location: $("#location").value.trim(),
      });
      // Refresh in-memory copy to show updated SN in summary later.
      state.printer = await api("GET", "/printer");
      gotoRegister();
    } catch (e) {
      flashError(e.message);
    }
  });
  $("#register-back").addEventListener("click", gotoIdentity);
  $("#register-go").addEventListener("click", startRegister);
  $("#register-cancel").addEventListener("click", cancelRegister);
  $("#server-cloud").addEventListener("change", toggleCustomFields);
  $("#server-custom").addEventListener("change", toggleCustomFields);
  $("#server-file").addEventListener("change", loadSettingsFile);
  // Pre-select the custom server when the service is already pointed at
  // one (operator-pinned in konnect.cfg, or a previous registration).
  (async () => {
    try {
      const c = state.connection || await api("GET", "/connection");
      if (c.backend === "pcl" && c.server) {
        const u = new URL(c.server);
        $("#server-custom").checked = true;
        $("#server-host").value = u.hostname;
        $("#server-port").value = u.port ||
          (u.protocol === "https:" ? 443 : 80);
        $("#server-tls").checked = u.protocol === "https:";
        toggleCustomFields();
      }
    } catch { /* defaults are fine */ }
  })();

  $("#camera-skip").addEventListener("click", gotoDashboard);
  $("#camera-next").addEventListener("click", async () => {
    const custom = $("#custom-url").value.trim();
    const snap = custom || state.selectedCamera?.snapshot_url;
    if (!snap) {
      flashError("Pick a stream or enter a URL");
      return;
    }
    try {
      await api("POST", "/camera", {
        snapshot_url: snap,
        stream_name: state.selectedCamera?.name || "custom",
      });
      gotoDashboard();
    } catch (e) {
      flashError(e.message);
    }
  });

  $("#refresh").addEventListener("click", gotoDashboard);
  $("#unregister").addEventListener("click", async () => {
    if (!confirm("Unregister this printer from Prusa Connect?")) return;
    try {
      await api("DELETE", "/connection");
      state.printer = await api("GET", "/printer");
      state.connection = await api("GET", "/connection");
      gotoTypePicker();
    } catch (e) {
      flashError(e.message);
    }
  });
})();
