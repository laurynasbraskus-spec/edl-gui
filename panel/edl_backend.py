"""Adapter over bkerler/edl (https://github.com/bkerler/edl, GPLv3).

It uses the library classes directly instead of edlclient.Library.api, because that
API waits for a device forever and hides the step between Sahara and Firehose.

Runs only inside the worker process: the library may loop forever when a device
disappears, and calls sys.exit() on some errors.
"""
import logging
import os
import shutil
import subprocess
import time

from .backend import BackendError

# What firehose_client and its helpers look up; same defaults as edlclient's EDL_ARGS.
ARGS = {
    "--memory": None, "--skipstorageinit": False, "--skipwrite": False, "--maxpayload": "0x100000",
    "--sectorsize": None, "--pagesperblock": None, "--skipresponse": False, "--devicemodel": None,
    "--vip-table-path": None, "--create-digests": None, "--lun": None, "--gpt-num-part-entries": "0",
    "--gpt-part-entry-size": "0", "--gpt-part-entry-start-lba": "0", "--serial": False,
}
MEMORY_DUMP_PID = 0x900E
UNKNOWN_LUNS = 99  # default of firehose.Cfg.maxlun


class _LogHandler(logging.Handler):
    def __init__(self, emit):
        super().__init__()
        self.emit_event = emit
        self.errors = []

    def emit(self, record):
        level = "fault" if record.levelno >= logging.ERROR else \
            "warn" if record.levelno >= logging.WARNING else "info"
        layer = record.name.rsplit(".", 1)[-1].replace("_client", "")
        for line in record.getMessage().splitlines():
            if line.strip():
                self.emit_event("log", level=level, layer=layer, text=line.strip())
                if level == "fault":
                    self.errors.append(line.strip())


class EdlBackend:
    def __init__(self, emit, memory=None):
        import usb.core
        from edlclient.Config.usb_ids import default_ids
        from edlclient.Library import firehose, gpt, sahara, sahara_defs, utils
        from edlclient.Library.Connection.usblib import usb_class
        from edlclient.Library.firehose_client import firehose_client

        self.usb, self.ids, self.gpt = usb.core, default_ids, gpt
        self.sahara_mod, self.defs = sahara, sahara_defs
        self.usb_class, self.firehose_client = usb_class, firehose_client
        self.emit, self.memory = emit, memory
        self.log = _LogHandler(emit)
        self.cdc = self.sahara = self.fh = None
        self.version = 2
        self.needs_switch = False
        self.adb = shutil.which("adb")
        self.adb_seen, self.adb_next = [], 0.0

        def show_progress(_self, prefix, pos, total, display=True):
            if display and prefix == "Read":
                emit("progress", pos=min(pos, total), total=total)

        # The library only prints progress; both names must stop writing bars.
        utils.progress.show_progress = show_progress
        firehose.print_progress = sahara.print_progress = lambda *a, **k: None

    # -- detection ---------------------------------------------------------

    def probe(self):
        wanted = {(vid, pid) for vid, pid, _ in self.ids}
        found = [d for d in self.usb.find(find_all=True) or [] if (d.idVendor, d.idProduct) in wanted]
        if len(found) > 1:
            return {"link": "multiple", "id": f"{len(found)} EDL devices", "key": ""}
        if found:
            dev = found[0]
            return {"link": "edl", "id": f"{dev.idVendor:04x}:{dev.idProduct:04x}",
                    "key": f"{dev.bus}:{dev.address}"}
        serials = self._adb_devices()
        if len(serials) > 1:
            return {"link": "multiple", "id": f"{len(serials)} adb devices", "key": ""}
        if serials:
            return {"link": "adb", "id": serials[0], "key": serials[0]}
        return {"link": "none", "id": "", "key": ""}

    def _adb_devices(self):
        if self.adb and time.monotonic() >= self.adb_next:
            self.adb_next = time.monotonic() + 3
            try:
                out = subprocess.run([self.adb, "devices"], capture_output=True, text=True, timeout=10,
                                     stdin=subprocess.DEVNULL).stdout
                self.adb_seen = [ln.split()[0] for ln in out.splitlines()[1:] if ln.split()[1:] == ["device"]]
            except (OSError, subprocess.TimeoutExpired):
                self.adb_seen = []
        return self.adb_seen

    # -- helpers -----------------------------------------------------------

    def _begin(self):
        """edlclient reinstalls its stdout handler whenever a class is defined."""
        root = logging.getLogger()
        root.handlers[:] = [self.log]
        self.log.errors.clear()

    def _fail(self, fallback, fatal=False):
        raise BackendError(self.log.errors[-1] if self.log.errors else fallback, fatal)

    def _drain(self):
        """Throw away what a cancelled read left in flight. True if the pipe is quiet now."""
        end = time.monotonic() + 5
        while time.monotonic() < end:
            if not self.cdc.read(1024 * 1024, timeout=10):
                self.log.errors.clear()
                return True
        return False

    def last_error(self):
        return self.log.errors[-1] if self.log.errors else ""

    def _open_firehose(self):
        self.cdc.timeout = None
        args = {**ARGS, "--memory": self.memory}
        self.fh = self.firehose_client(args, self.cdc, self.sahara, logging.INFO, print)
        # Upstream passes the class here, not the instance.
        if not self.fh.connect(self.sahara_mod.sahara):
            self._fail("The loader did not accept the Firehose configuration.")
        cfg = self.fh.cfg
        return {"mode": "firehose", "info": {"Target": str(cfg.TargetName or "unknown"),
                                             "Memory": str(cfg.MemoryName)}}

    # -- operations --------------------------------------------------------

    def reboot_edl(self):
        self._begin()
        serials = self._adb_devices()
        if len(serials) != 1:
            raise BackendError("Exactly one adb device must be connected.")
        res = subprocess.run([self.adb, "-s", serials[0], "reboot", "edl"], capture_output=True, text=True,
                             timeout=30, stdin=subprocess.DEVNULL)
        if res.returncode:
            raise BackendError(res.stderr.strip() or "adb reboot edl failed")
        return {}

    def connect(self):
        self._begin()
        if self.cdc is not None:
            self.cdc.close()
        self.fh, self.needs_switch = None, False
        self.cdc = self.usb_class(portconfig=self.ids, loglevel=logging.INFO)
        self.cdc.timeout = 1500
        self.sahara = self.sahara_mod.sahara(self.cdc, loglevel=logging.INFO)
        self.sahara.programmer = ""
        if not self.cdc.connect():
            self._fail("Could not open the USB device. Check the driver or udev permissions.")
        resp = self.sahara.connect()
        if resp.get("mode") == "error" and self._drain():
            resp = self.sahara.connect()
        mode = resp.get("mode")
        if mode == "firehose":
            return {**self._open_firehose(), "loader": None}
        if mode == "nandprg":
            raise BackendError("The device runs a streaming (NAND) loader, which the panel does not support.")
        if mode != "sahara":
            self._fail("No answer from the device. Power-cycle it into EDL mode and try again.")
        if resp["cmd"] != self.defs.cmd_t.SAHARA_HELLO_REQ:
            raise BackendError("The device is stuck in a Sahara error state. Power-cycle it into EDL mode.")
        hello = resp["data"]
        self.version = hello.version
        if hello.mode == self.defs.sahara_mode_t.SAHARA_MODE_MEMORY_DEBUG or self.cdc.pid == MEMORY_DUMP_PID:
            return {"mode": "memory_dump", "info": {"Sahara version": str(hello.version)}, "loader": None}

        ok = self.sahara.cmd_info(version=self.version)
        if not ok:
            if self.sahara.hwidstr is None:
                self._fail("Sahara handshake failed. Power-cycle the device into EDL mode.")
            # Identified, but no loader in edl's database: upstream returns without
            # leaving command mode, so load() has to do it.
            self.needs_switch = True
        s = self.sahara
        info = {"HWID": s.hwidstr, "Serial": s.serials, "PK hash": s.pkhash, "Sahara version": self.version}
        loader = s.programmer if s.programmer and os.path.isfile(s.programmer) else None
        return {"mode": "sahara", "info": {k: str(v) for k, v in info.items() if v}, "loader": loader}

    def load(self, loader):
        self._begin()
        if self.needs_switch:
            self.sahara.cmd_modeswitch(self.defs.sahara_mode_t.SAHARA_MODE_COMMAND)
            self.needs_switch = False
        if self.sahara.connect().get("mode") != "sahara":
            self._fail("The device left Sahara mode. Power-cycle it into EDL mode.")
        self.sahara.programmer = loader
        mode = self.sahara.upload_loader(version=self.version)
        if mode != "firehose":
            self._fail(f"The device did not start this loader as Firehose (got: {mode or 'no answer'}).")
        return self._open_firehose()

    def partitions(self):
        self._begin()
        rows = []
        size = self.fh.cfg.SECTOR_SIZE_IN_BYTES
        for lun in self.fh.getluns(self.fh.arguments):
            _, table = self.fh.firehose.get_gpt(lun, 0, 0, 0)
            if table is None:
                if self.fh.cfg.maxlun == UNKNOWN_LUNS:
                    break  # the device didn't say how many there are: stop at the first gap
                continue
            for name, part in table.partentries.items():
                rows.append({"lun": lun, "name": str(name), "start": part.sector, "sectors": part.sectors,
                             "size": part.sectors * self.fh.cfg.SECTOR_SIZE_IN_BYTES,
                             "flags": int(getattr(part, "flags", 0) or 0)})
        if not rows:
            self._fail(f"No partition table found (sector size {size}).")
        return {"partitions": rows}

    def read(self, lun, start, sectors, path):
        self._begin()
        if not self.fh.firehose.cmd_read(lun, start, sectors, path):
            self._fail("The device refused the read.")
        return {}

    def reset(self, mode):
        self._begin()
        if self.fh is not None:
            ok = self.fh.firehose.cmd_reset(mode)
        else:
            self.sahara.connect()  # take the pending hello so that it isn't read as the answer
            ok = self.sahara.cmd_reset()
        if not ok:
            self._fail("The device did not confirm the reset.")
        self.cdc.close()
        return {}
