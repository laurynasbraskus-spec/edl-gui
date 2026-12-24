"use strict";
const $ = (id) => document.getElementById(id);
const token = location.hash.slice(1) || sessionStorage.getItem("token") || "";
if (token) sessionStorage.setItem("token", token);
if (location.hash) history.replaceState(null, "", location.pathname);

const STATES = {
  no_device: ["No device", "", "Connect a phone over USB. It is detected automatically."],
  android: ["Android", "", "The phone is running Android with adb. Reboot it to EDL to continue."],
  edl: ["EDL 9008", "ok", "The device is in EDL mode. Connect to identify it."],
  sahara: ["Sahara", "ok", "The boot ROM is waiting for a Firehose loader that matches this device."],
  memory_dump: ["Memory dump", "warn", "The device crashed into memory dump mode. Reset it to leave."],
  firehose: ["Firehose ready", "ok", "The loader is running. Partitions can be read."],
  restarting: ["Restarting", "warn", "Waiting for the device to come back."],
  disconnected: ["Disconnected", "fault", "Reconnect the USB cable to continue."],
  fault: ["Fault", "fault", "The session stopped. Automatic steps are paused until you reconnect."],
};
const STEPS = ["edl", "sahara", "firehose"];
const JOBS = {
  reboot_edl: "Rebooting to EDL", connect: "Connecting", load: "Uploading loader",
  partitions: "Reading partition table", read: "Reading", reset: "Resetting",
};
const RESETS = { reset: "Restart device", off: "Power off", edl: "Restart to EDL" };

let state = null;
let shownParts = null;
let actionError = "";

function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children);
  return node;
}

function size(bytes) {
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let i = 0;
  while (bytes >= 1024 && i < units.length - 1) { bytes /= 1024; i++; }
  return `${i && bytes < 100 ? bytes.toFixed(1) : Math.round(bytes)} ${units[i]}`;
}

async function post(path, body) {
  actionError = "";
  try {
    const res = await fetch(path, {
      method: "POST", headers: { "X-Token": token, "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
    if (!res.ok) actionError = (await res.json()).error;
  } catch {
    actionError = "The panel server is not answering.";
  }
  if (state) render(state);
}
const act = (action, args = {}) => post("/api/action", { action, args });

function button(label, onclick, primary) {
  return el("button", { type: "button", className: `edl-btn${primary ? " edl-btn--primary" : ""}`, textContent: label, onclick });
}

function renderActions(s) {
  const can = (a) => s.actions.includes(a);
  const list = [];
  if (can("reboot_edl")) list.push(["Reboot to EDL", () => act("reboot_edl"), true]);
  if (can("connect")) list.push([s.state === "fault" ? "Reconnect" : "Connect", () => act("connect"), true]);
  if (can("load") && (s.settings.loader || s.detected_loader)) list.push(["Load loader", () => act("load"), true]);
  if (can("reset")) for (const mode of s.reset_modes) list.push([RESETS[mode], () => act("reset", { mode })]);
  const key = list.map((b) => b[0]).join("|");
  if ($("actions").dataset.key === key) return; // keep keyboard focus
  $("actions").dataset.key = key;
  $("actions").replaceChildren(...list.map((b) => button(...b)));
}

function renderPartitions(s) {
  const parts = s.partitions || [];
  $("part-wrap").hidden = !parts.length;
  $("part-empty").hidden = parts.length > 0;
  $("part-empty").textContent = s.state !== "firehose" ? "Listed once the Firehose loader is running."
    : s.partitions ? "No partitions could be read." : "Reading the partition table…";
  $("refresh").disabled = !s.actions.includes("partitions");
  $("slot").hidden = !s.slot;
  $("slot").textContent = `Active slot ${s.slot}`;
  const key = JSON.stringify(parts);
  if (key !== shownParts) {
    shownParts = key;
    $("rows").replaceChildren(...parts.map((p) => {
      const read = button("Read", () => act("read", { lun: p.lun, name: p.name }));
      read.setAttribute("aria-label", `Read ${p.name}`);
      return el("tr", {}, el("td", { className: "num", textContent: p.lun }), el("td", { textContent: p.name }),
        el("td", { className: "num", textContent: "0x" + p.start.toString(16) }),
        el("td", { className: "num", textContent: size(p.size) }), el("td", {}, read));
    }));
  }
  const canRead = s.actions.includes("read");
  for (const b of $("rows").querySelectorAll("button")) b.disabled = !canRead;
}

function renderLoaders(s) {
  const key = JSON.stringify([s.loaders, s.detected_loader]);
  if ($("loader").dataset.key !== key) {
    $("loader").dataset.key = key;
    const auto = s.detected_loader ? `Matched: ${s.detected_loader}` : "Match automatically";
    $("loader").replaceChildren(new Option(auto, ""), ...s.loaders.map((l) => new Option(l, l)));
  }
  $("loader").value = s.settings.loader;
  $("loader-hint").textContent = s.settings.loader ? "Must be signed for this device's PK hash."
    : s.state === "sahara" && !s.detected_loader ? "No match for this device. Choose a loader."
    : s.loaders.length ? "" : "Start the panel with --loaders FOLDER to add your own.";
}

function renderJob(s) {
  const j = s.job;
  $("job").hidden = !j;
  if (!j) return;
  $("job-name").textContent = `${JOBS[j.op]}${j.op === "read" ? " " + j.target : ""}`;
  const pct = j.total ? Math.floor((j.pos / j.total) * 100) : null;
  $("job-num").textContent = pct === null ? "" : `${size(j.pos)} of ${size(j.total)}, ${pct}%${j.rate ? `, ${size(j.rate)}/s` : ""}`;
  $("job-fill").style.width = `${pct || 0}%`;
  if (pct === null) $("job-bar").removeAttribute("aria-valuenow");
  else $("job-bar").setAttribute("aria-valuenow", pct);
}

function render(s) {
  const [name, tone, hint] = STATES[s.state];
  $("chip").textContent = name;
  $("chip").className = `edl-chip${tone ? ` edl-chip--${tone}` : ""}`;
  $("hint").textContent = hint;
  const message = actionError || s.message;
  if ($("message").textContent !== message) $("message").textContent = message;
  $("message").hidden = !message;
  const at = STEPS.indexOf(s.state);
  [...$("steps").children].forEach((li, i) => {
    li.classList.toggle("done", i <= at);
    if (i === at) li.setAttribute("aria-current", "step"); else li.removeAttribute("aria-current");
  });
  const info = Object.entries({ ...(s.usb && { Connection: s.usb }), ...s.info });
  $("info").hidden = !info.length;
  $("info").replaceChildren(...info.flatMap(([k, v]) => [el("dt", { textContent: k }), el("dd", { textContent: v })]));
  renderActions(s);
  renderLoaders(s);
  renderJob(s);
  renderPartitions(s);
  for (const k of ["auto_connect", "auto_load"]) $(k).checked = s.settings[k];
  $("saved").hidden = !s.saved;
  if (s.saved) $("saved").textContent = `Saved ${s.saved.name} (${size(s.saved.size)}) to ${s.saved.path}`;
  $("sim").hidden = !s.simulator;
}

function addLogs(logs) {
  const box = $("log");
  const atEnd = box.scrollHeight - box.scrollTop - box.clientHeight < 24;
  for (const l of logs) {
    box.append(el("div", { className: `edl-log__line edl-log__line--${l.level}` },
      el("span", { textContent: l.time }), el("span", { className: "edl-log__layer", textContent: l.layer }),
      el("span", { textContent: l.text })));
  }
  while (box.children.length > 500) box.firstChild.remove();
  if (atEnd) box.scrollTop = box.scrollHeight;
}

function offline(text) {
  state = null;
  $("chip").textContent = "Panel offline";
  $("chip").className = "edl-chip edl-chip--fault";
  $("message").textContent = text;
  $("message").hidden = false;
  $("job").hidden = true;
  for (const b of document.querySelectorAll("#actions button, #rows button, #refresh")) b.disabled = true;
}

async function listen() {
  for (;;) {
    try {
      // fetch instead of EventSource: only fetch can send the token as a header
      const res = await fetch("/api/events", { headers: { "X-Token": token } });
      if (res.status === 401) return offline((await res.json()).error);
      if (!res.ok) throw new Error(res.status);
      $("log").replaceChildren();
      $("actions").dataset.key = "-";
      const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
      let buf = "";
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += value;
        const events = buf.split("\n\n");
        buf = events.pop();
        for (const e of events) {
          const msg = JSON.parse(e.slice(6));
          addLogs(msg.logs);
          if (msg.state) {
            if (state && state.state !== msg.state.state) actionError = "";
            render(state = msg.state);
          }
        }
      }
    } catch { /* fall through to retry */ }
    offline("The panel server is not answering. Retrying; if you restarted it, open the new link from the terminal.");
    await new Promise((r) => setTimeout(r, 2000));
  }
}

$("cancel").onclick = () => act("cancel");
$("refresh").onclick = () => act("partitions");
$("loader").onchange = (e) => post("/api/settings", { loader: e.target.value });
for (const k of ["auto_connect", "auto_load"]) $(k).onchange = (e) => post("/api/settings", { [k]: e.target.checked });
for (const b of document.querySelectorAll("[data-sim]")) b.onclick = () => post("/api/sim", { do: b.dataset.sim });
$("sim-fault").onchange = (e) => post("/api/sim", { do: "fault", fault: e.target.value });

const root = document.documentElement;
const dark = () => (root.dataset.theme ? root.dataset.theme === "bench" : !matchMedia("(prefers-color-scheme: light)").matches);
const themeLabel = () => { $("theme").textContent = dark() ? "Light theme" : "Dark theme"; };
if (localStorage.getItem("theme")) root.dataset.theme = localStorage.getItem("theme");
$("theme").onclick = () => { root.dataset.theme = dark() ? "board" : "bench"; localStorage.setItem("theme", root.dataset.theme); themeLabel(); };
themeLabel();
listen();
