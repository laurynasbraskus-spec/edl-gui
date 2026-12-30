"""Simulated phone. Its state lives in a small JSON file so that it survives the
worker process being killed, just as a real device does.

The server and the worker both write the file. Each write is atomic; two writes in
the same millisecond could lose one, which is acceptable for a test double.
"""
import json
import os
import time

from .backend import BackendError

SECTOR = 4096
ACTIVE = 1 << 50  # slot-active bit in the GPT attribute flags
MB = 1024 * 1024 // SECTOR

LAYOUT = [  # lun, name, sectors, flags
    (0, "ssd", 2, 0), (0, "persist", 8 * MB, 0), (0, "misc", MB, 0),
    (0, "metadata", 16 * MB, 0), (0, "userdata", 256 * MB, 0),
    (1, "xbl_a", 3 * MB, ACTIVE), (2, "xbl_b", 3 * MB, 0),
    (4, "abl_a", MB, ACTIVE), (4, "boot_a", 32 * MB, ACTIVE), (4, "vbmeta_a", 16, ACTIVE),
    (4, "abl_b", MB, 0), (4, "boot_b", 32 * MB, 0), (4, "vbmeta_b", 16, 0),
    (5, "modemst1", MB // 2, 0), (5, "modemst2", MB // 2, 0), (5, "fsg", MB // 2, 0),
]

FAULTS = ("none", "loader", "read", "hang")


class SimDevice:
    def __init__(self, path):
        self.path = path

    def get(self):
        for _ in range(50):
            try:
                with open(self.path, encoding="utf-8") as fh:
                    return json.load(fh)
            except FileNotFoundError:
                break
            except (PermissionError, ValueError):  # Windows: replaced while being opened
                time.sleep(0.01)
        return {"link": "none", "mode": "sahara", "key": 0, "fault": "none"}

    def set(self, replug=False, **changes):
        data = {**self.get(), **changes}
        if replug:
            data["key"] += 1
        tmp = f"{self.path}.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, self.path)
        return data

    def control(self, do, fault="none"):
        """What a person does to the phone: used by the simulator buttons."""
        if do == "plug_edl":
            self.set(replug=True, link="edl", mode="sahara")
        elif do == "plug_android":
            self.set(replug=True, link="adb", mode="sahara")
        elif do == "plug_memory_dump":
            self.set(replug=True, link="edl", mode="memory_dump")
        elif do == "unplug":
            self.set(link="none")
        elif do == "fault" and fault in FAULTS:
            self.set(fault=fault)
        else:
            raise ValueError(f"Unknown simulator command: {do}")


class SimBackend:
    def __init__(self, emit, path, speed=1.0):
        self.emit = emit
        self.device = SimDevice(path)
        self.speed = speed

    def _step(self, seconds):
        """Let time pass. When the phone is gone or hung this never returns, which is
        how the real client behaves and why the server must be able to kill us."""
        time.sleep(seconds / self.speed)
        dev = self.device.get()
        while dev["link"] == "none" or dev["fault"] == "hang":
            time.sleep(0.2)

    def probe(self):
        dev = self.device.get()
        ids = {"edl": "05c6:9008", "adb": "SIM0001"}
        return {"link": dev["link"], "id": ids.get(dev["link"], ""), "key": str(dev["key"])}

    def reboot_edl(self):
        self._step(0.5)
        self.device.set(replug=True, link="edl", mode="sahara")
        return {}

    def connect(self):
        self._step(0.6)
        mode = self.device.get()["mode"]
        self.emit("log", level="info", layer="sahara", text=f"Mode detected: {mode}")
        info = {"HWID": "000a50e100510000", "Serial": "1a2b3c4d", "PK hash": "7be49b72f9e43372",
                "Sahara version": "2"}
        if mode == "firehose":
            info = {"Target": "SIM8250", "Memory": "UFS"}
        return {"mode": mode, "info": info, "loader": None}

    def load(self, loader):
        size = max(os.path.getsize(loader), 1)
        self.emit("log", level="info", layer="sahara", text=f"Uploading loader {os.path.basename(loader)}")
        for i in range(1, 11):
            self._step(0.08)
            self.emit("progress", pos=size * i // 10, total=size)
        if self.device.get()["fault"] == "loader":
            raise BackendError("Error: Failed to authenticate hash table")
        self.device.set(mode="firehose")
        return {"mode": "firehose", "info": {"Target": "SIM8250", "Memory": "UFS"}}

    def partitions(self):
        self._step(0.4)
        rows, nxt = [], {}
        for lun, name, sectors, flags in LAYOUT:
            start = nxt.get(lun, 6)
            nxt[lun] = start + sectors
            rows.append({"lun": lun, "name": name, "start": start, "sectors": sectors,
                         "size": sectors * SECTOR, "flags": flags})
        return {"partitions": rows}

    def read(self, lun, start, sectors, path):
        total, pos, chunk = sectors * SECTOR, 0, 1024 * 1024
        with open(path, "wb") as fh:
            while pos < total:
                n = min(chunk, total - pos)
                self._step(n / (40 * 1024 * 1024))
                if self.device.get()["fault"] == "read":
                    raise BackendError(f"ERROR: Failed to read sector {start + pos // SECTOR}")
                fh.write(bytes([lun]) * n)
                pos += n
                self.emit("progress", pos=pos, total=total)
        return {}

    def reset(self, mode):
        self._step(0.3)
        link = {"reset": "adb", "off": "none", "edl": "edl"}[mode]
        self.device.set(replug=True, link=link, mode="sahara")
        return {}
