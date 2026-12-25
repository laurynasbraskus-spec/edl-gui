"""The device state machine. Owns the worker process, turns its events into states,
runs the automatic steps and refuses actions that don't fit the current state."""
import collections
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import states as st

ROOT = Path(__file__).resolve().parent.parent
LOADER_SUFFIXES = {".bin", ".mbn", ".elf", ".melf", ".xml"}
SLOT_ACTIVE = 1 << 50
ANSI = re.compile(r"\x1b\[[0-9;]*m")


class Refused(Exception):
    """The action does not fit the current state or its arguments are wrong."""


class Worker:
    """One child process. Its callbacks stop mattering once the controller replaces it."""

    def __init__(self, argv, env, cwd, on_event, on_exit):
        self.ready = False
        self.proc = subprocess.Popen([sys.executable, "-m", "panel.worker", *argv], cwd=cwd, env=env,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     text=True, encoding="utf-8", errors="replace")
        self.on_event, self.on_exit = on_event, on_exit
        self.err = threading.Thread(target=self._stderr, daemon=True)
        self.err.start()
        threading.Thread(target=self._stdout, daemon=True).start()

    def _stdout(self):
        for line in self.proc.stdout:
            self.on_event(self, json.loads(line))
        self.proc.wait()
        self.err.join(2)
        for pipe in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                pipe.close()
            except OSError:
                pass  # unsent input of a killed worker
        self.on_exit(self)

    def _stderr(self):
        for line in self.proc.stderr:
            text = ANSI.sub("", line).strip()
            if text:
                self.on_event(self, {"ev": "log", "level": "info", "layer": "edl", "text": text})

    def send(self, msg):
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()

    def kill(self):
        self.proc.kill()


class Controller:
    def __init__(self, workdir, out_dir, loader_dir=None, sim=None, sim_speed=1.0, memory=None,
                 edl_path=None, poll=1.0, stall=60.0, restart_wait=8.0):
        self.workdir, self.out_dir = str(workdir), Path(out_dir)
        self.loader_dir = Path(loader_dir) if loader_dir else None
        self.sim, self.stall, self.restart_wait = sim, stall, restart_wait
        self.argv = ["--poll", str(poll)]
        if sim:
            self.argv += ["--sim-file", sim.path, "--sim-speed", str(sim_speed)]
        if memory:
            self.argv += ["--memory", memory]
        # The worker runs in an empty folder: edlclient caches edl_config.json in its
        # working directory and would reuse the previous phone's answers.
        paths = [str(ROOT)] + ([str(Path(edl_path).resolve())] if edl_path else [])
        if os.environ.get("PYTHONPATH"):
            paths.append(os.environ["PYTHONPATH"])
        self.env = {**os.environ, "PYTHONPATH": os.pathsep.join(paths), "PYTHONUNBUFFERED": "1"}

        self.cond = threading.Condition(threading.RLock())
        self.version = 0
        self.log_seq = 0
        self.logs = collections.deque(maxlen=500)
        self.settings = {"auto_connect": True, "auto_load": False, "loader": ""}
        self.loaders = self._scan_loaders()

        self.state, self.message = st.NO_DEVICE, ""
        self.link = {"link": "none", "id": "", "key": ""}
        self.missing = 0
        self.info, self.detected_loader = {}, None
        self.partitions = None
        self.saved = None
        self.job = None
        self.job_seq = 0
        self.since = time.monotonic()
        self.worker = None
        self.respawn_at = 0.0
        self.closed = False
        threading.Thread(target=self._tick_loop, daemon=True).start()

    # -- output ------------------------------------------------------------

    def _bump(self):
        self.version += 1
        self.cond.notify_all()

    def _log(self, level, layer, text):
        self.log_seq += 1
        self.logs.append({"seq": self.log_seq, "time": time.strftime("%H:%M:%S"), "level": level,
                          "layer": layer[:9], "text": text})
        self.cond.notify_all()

    def snapshot(self):
        with self.cond:
            job = None
            if self.job:
                job = {k: self.job[k] for k in ("op", "target", "pos", "total")}
                elapsed = time.monotonic() - self.job["started"]
                job["rate"] = self.job["pos"] / elapsed if elapsed > 0.5 else 0
            return {
                "version": self.version, "state": self.state, "message": self.message, "usb": self.link["id"],
                "info": self.info, "job": job, "partitions": self.partitions, "slot": self._slot(),
                "actions": st.allowed(self.state, bool(self.job), self.link["link"]),
                "reset_modes": st.reset_modes(self.state), "settings": self.settings, "loaders": self.loaders,
                "detected_loader": os.path.basename(self.detected_loader) if self.detected_loader else None,
                "saved": self.saved, "out_dir": str(self.out_dir), "simulator": bool(self.sim),
            }

    def _slot(self):
        active = {p["name"][-1] for p in self.partitions or []
                  if p["name"] in ("boot_a", "boot_b") and p["flags"] & SLOT_ACTIVE}
        return active.pop() if len(active) == 1 else None

    # -- commands from the panel ---------------------------------------------

    def action(self, name, args):
        with self.cond:
            if name not in st.allowed(self.state, bool(self.job), self.link["link"]):
                raise Refused(f"'{name}' is not available now (state: {self.state}"
                              f"{', busy' if self.job else ''}).")
            if name == "cancel":
                self._abort("Cancelled. Reconnect; if the device doesn't answer, power-cycle it into EDL mode.")
            elif name == "load":
                self._start("load", {"loader": self._loader_path()})
            elif name == "read":
                self._start_read(args)
            elif name == "reset":
                mode = args.get("mode", "reset")
                if mode not in st.reset_modes(self.state):
                    raise Refused(f"Unknown reset mode: {mode}")
                self._start("reset", {"mode": mode}, target=mode)
            else:
                self._start(name, {})

    def configure(self, changes):
        with self.cond:
            new = dict(self.settings)
            for key, value in changes.items():
                if key not in new or type(value) is not type(new[key]):
                    raise Refused(f"Bad setting: {key}")
                new[key] = value
            if new["loader"] and new["loader"] not in self.loaders:
                raise Refused("That loader is not in the loader folder.")
            self.settings = new
            self._bump()
            self._auto()

    def _scan_loaders(self):
        if not self.loader_dir or not self.loader_dir.is_dir():
            return []
        return sorted(p.relative_to(self.loader_dir).as_posix() for p in self.loader_dir.rglob("*")
                      if p.suffix.lower() in LOADER_SUFFIXES and p.is_file())

    def _loader_path(self):
        if self.settings["loader"]:
            path = self.loader_dir / self.settings["loader"]
            if not path.is_file():
                raise Refused("The selected loader file no longer exists.")
            return str(path.resolve())
        if self.detected_loader:
            return self.detected_loader
        raise Refused("Choose a loader first: none was matched to this device.")

    def _start_read(self, args):
        part = next((p for p in self.partitions or []
                     if p["name"] == args.get("name") and p["lun"] == args.get("lun")), None)
        if part is None:
            raise Refused("No such partition.")
        if part["size"] <= 0:
            raise Refused(f"{part['name']} is empty.")
        self.out_dir.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(self.out_dir).free < part["size"]:
            raise Refused(f"Not enough disk space in {self.out_dir} for {part['name']}.")
        # The name comes from the device: never let it choose a path.
        safe = re.sub(r"[^A-Za-z0-9_-]", "_", part["name"])[:64]
        stem = f"{safe}_lun{part['lun']}_{time.strftime('%Y%m%d-%H%M%S')}"
        final, n = self.out_dir / f"{stem}.img", 1
        while final.exists():
            n += 1
            final = self.out_dir / f"{stem}-{n}.img"
        final = final.resolve()
        partial = final.with_suffix(".part")
        self._start("read", {"lun": part["lun"], "start": part["start"], "sectors": part["sectors"],
                             "path": str(partial)},
                    target=part["name"], total=part["size"], final=final, partial=partial)

    # -- jobs ----------------------------------------------------------------

    def _start(self, op, args, target="", total=0, **extra):
        if not (self.worker and self.worker.ready):
            raise Refused("The device worker is still starting. Try again in a moment.")
        self.job_seq += 1
        now = time.monotonic()
        self.job = {"id": self.job_seq, "op": op, "target": target, "pos": 0, "total": total,
                    "started": now, "beat": now, **extra}
        self.message = ""
        try:
            self.worker.send({"id": self.job_seq, "op": op, "args": args})
        except (OSError, ValueError):  # ValueError: the pipe is already closed
            self._abort("The device worker stopped.")
            return
        self._bump()

    def _drop_partial(self, job):
        if job and job.get("partial"):
            try:
                job["partial"].unlink(missing_ok=True)
            except OSError as err:
                self._log("warn", "panel", f"Could not remove {job['partial']}: {err}")

    def _abort(self, message, state=st.FAULT):
        """Kill the worker: the only way to stop a library call that never returns."""
        job, self.job = self.job, None
        worker, self.worker = self.worker, None
        if worker:
            worker.kill()
            worker.proc.wait()
        self._drop_partial(job)
        self._enter(state, message)
        self._log("fault", "panel", message)
        self._spawn()

    def _enter(self, state, message=""):
        self.state, self.message, self.since = state, message, time.monotonic()
        if state not in st.SESSION:
            self.info, self.detected_loader, self.partitions = {}, None, None
        self._bump()

    def _done(self, ev):
        job = self.job
        if not job or ev["id"] != job["id"]:
            return
        self.job = None
        op, result = job["op"], ev.get("result")
        if ev["ok"] and op == "read":
            size = job["partial"].stat().st_size if job["partial"].exists() else 0
            if size != job["total"]:
                ev = {"ok": False, "fatal": False,
                      "error": f"Read of {job['target']} is incomplete: {size} of {job['total']} bytes."}
        if not ev["ok"]:
            self._drop_partial(job)
            self._log("fault", "panel", f"{op} failed: {ev['error']}")
            if op == "reboot_edl":
                self.message = ev["error"]
                self._bump()
            elif ev["fatal"] or op in ("connect", "load"):
                self._enter(st.FAULT, ev["error"])
            else:
                # The loader answered with an error, so the session is still usable.
                self.message = ev["error"]
                if op == "partitions" and self.partitions is None:
                    self.partitions = []
                self._bump()
            return
        if op in ("connect", "load"):
            self.info = {**self.info, **result["info"]}
            if op == "connect":
                self.info, self.detected_loader = result["info"], result["loader"]
            self.partitions = None
            self._enter(result["mode"])
        elif op == "partitions":
            self.partitions = result["partitions"]
        elif op == "read":
            os.replace(job["partial"], job["final"])
            self.saved = {"name": job["target"], "path": str(job["final"]), "size": job["total"]}
            self._log("ok", "panel", f"Saved {job['target']} to {job['final']}")
        elif op in ("reset", "reboot_edl"):
            self._enter(st.RESTARTING)
        self._bump()
        self._auto()

    def _auto(self):
        """The automatic steps. A fault stops them until the device is plugged in again."""
        if self.job or not (self.worker and self.worker.ready):
            return
        if self.state == st.EDL and self.settings["auto_connect"]:
            self._start("connect", {})
        elif self.state == st.SAHARA and self.settings["auto_load"]:
            try:
                self._start("load", {"loader": self._loader_path()})
            except Refused as err:
                self.message = str(err)
                self._bump()
        elif self.state == st.FIREHOSE and self.partitions is None:
            self._start("partitions", {})

    # -- events from the worker ------------------------------------------------

    def _spawn(self):
        if self.closed:
            return
        self.worker = Worker(self.argv, self.env, self.workdir, self._on_event, self._on_exit)

    def _on_event(self, worker, ev):
        with self.cond:
            kind = ev["ev"]
            if worker is not self.worker:
                return
            if kind == "ready":
                worker.ready = True
            elif kind == "log":
                self._log(ev["level"], ev["layer"], ev["text"])
            elif kind == "progress" and self.job:
                self.job.update(pos=ev["pos"], total=ev["total"], beat=time.monotonic())
                self._bump()
            elif kind == "done":
                self._done(ev)
            elif kind == "probe":
                self._probe(ev)

    def _on_exit(self, worker):
        with self.cond:
            if worker is not self.worker or self.closed:
                return
            self.worker = None
            self._drop_partial(self.job)
            self.job = None
            self._log("fault", "panel", f"The device worker exited (code {worker.proc.returncode}).")
            self._enter(st.FAULT, "The device worker stopped. See the log.")
            self.respawn_at = time.monotonic() + (1 if worker.ready else 5)

    def _probe(self, ev):
        link, old = {k: ev[k] for k in ("link", "id", "key")}, self.link
        if link["link"] in ("none", "adb") and old["link"] == "edl" and self.state != st.RESTARTING:
            # A single missed scan is not a disconnect.
            self.missing += 1
            if self.missing < 2:
                return
        self.missing = 0
        self.link = link
        if self.job:
            op = self.job["op"]
            if op in ("reset", "reboot_edl"):
                return
            replugged = op in ("read", "partitions") and link["key"] != old["key"]
            if link["link"] != "edl" or replugged:
                self._abort(f"The device disconnected during {op}.", st.DISCONNECTED)
            return
        waiting = self.state == st.RESTARTING
        changed = (link["link"], link["key"]) != (old["link"], old["key"])
        if waiting and not changed and time.monotonic() - self.since < self.restart_wait:
            return
        if link["link"] == "edl":
            if changed or waiting or self.state in (st.NO_DEVICE, st.ANDROID, st.DISCONNECTED):
                self._enter(st.EDL)
            self._auto()
        elif link["link"] == "adb":
            if self.state != st.ANDROID:
                self._enter(st.ANDROID)
        elif link["link"] == "multiple":
            text = f"{link['id']} connected. Leave only one."
            if (self.state, self.message) != (st.NO_DEVICE, text):
                self._enter(st.NO_DEVICE, text)
        elif self.state in st.SESSION:
            self._enter(st.DISCONNECTED, "The USB connection was lost.")
        elif self.state == st.FAULT and not changed:
            pass  # e.g. the worker failed: keep the reason on screen
        elif self.state != st.DISCONNECTED and (self.state != st.NO_DEVICE or changed):
            self._enter(st.NO_DEVICE)

    def _tick_loop(self):
        ticks = 0
        while not self.closed:
            with self.cond:
                now = time.monotonic()
                if self.worker is None and now >= self.respawn_at and not self.closed:
                    self._spawn()
                if self.job and now - self.job["beat"] > self.stall:
                    self._abort(f"No progress for {self.stall:.0f} s during {self.job['op']}. "
                                "Power-cycle the device into EDL mode, then reconnect.")
                if ticks % 10 == 0:
                    found = self._scan_loaders()
                    if found != self.loaders:
                        self.loaders = found
                        if self.settings["loader"] not in found:
                            self.settings["loader"] = ""
                        self._bump()
            ticks += 1
            time.sleep(0.3)

    def close(self):
        with self.cond:
            self.closed = True
            job, self.job = self.job, None
            if self.worker:
                self.worker.kill()
                self.worker.proc.wait()
            self._drop_partial(job)
            self.cond.notify_all()
