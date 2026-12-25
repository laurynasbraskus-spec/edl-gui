"""Runs the adapter against the real edlclient library, with a fake phone that speaks
Sahara and Firehose in place of the USB pipe. Skipped when edlclient isn't installed.

    PYTHONPATH=/path/to/edl python3 -m unittest tests.test_edl_backend"""
import importlib.util
import os
import re
import tempfile
import unittest
import zlib
from pathlib import Path
from struct import pack, unpack

HAVE_EDL = importlib.util.find_spec("edlclient") is not None
if HAVE_EDL:
    from edlclient.Library.Connection.devicehandler import DeviceClass
    from panel.backend import BackendError
    from panel.edl_backend import EdlBackend
else:
    DeviceClass = object

SECTOR = 4096
LOADER = bytes(range(256)) * 40


def make_lun(parts):
    """A small disk with a GPT: list of (name, first sector, sectors, flags)."""
    disk = bytearray(64 * SECTOR)
    entries = b"".join(
        pack("<16s16sQQQ72s", b"\x11" * 16, bytes([i + 1]) * 16, start, start + count - 1, flags,
             name.encode("utf-16-le")) for i, (name, start, count, flags) in enumerate(parts)).ljust(128 * 128, b"\0")
    head = pack("<8sIIIIQQQQ16sQIII", b"EFI PART", 0x10000, 92, 0, 0, 1, 63, 6, 58, b"\x22" * 16, 2, 128, 128,
                zlib.crc32(entries))
    head = head[:16] + pack("<I", zlib.crc32(head)) + head[20:]
    disk[SECTOR:SECTOR + len(head)] = head
    disk[2 * SECTOR:2 * SECTOR + len(entries)] = entries
    for i, (_, start, count, _) in enumerate(parts):
        disk[start * SECTOR:(start + count) * SECTOR] = bytes([0xA0 + i]) * (count * SECTOR)
    return bytes(disk)


class Phone:
    """Device side of the protocols. Packets it sends wait in self.tx."""

    def __init__(self, loader_status=0, hello_mode=0):
        self.tx, self.mode, self.sent = [], "sahara", b""
        self.loader_status, self.hello_mode = loader_status, hello_mode
        self.power, self.fail_reads = None, False
        self.luns = {0: make_lun([("persist", 10, 4, 0)]), 2: make_lun([("boot_a", 10, 3, 1 << 50), ("boot_b", 13, 3, 0)])}
        self.hello()

    def hello(self):
        self.tx.append(pack("<12I", 1, 0x30, 2, 1, 1024, self.hello_mode, *[0] * 6))

    def xml(self, body):
        self.tx.append(f'<?xml version="1.0" encoding="UTF-8" ?><data>{body}</data>'.encode())

    def receive(self, data):
        if self.mode == "upload":
            self.sent += data
            if len(self.sent) < len(LOADER):
                self.request()
            else:
                self.mode = "sahara"
                self.tx.append(pack("<4I", 4, 16, 0xD, self.loader_status))
        elif self.mode == "firehose":
            self.firehose(data.decode())
        else:
            self.sahara(unpack("<I", data[:4])[0], data)

    def request(self):
        n = min(4096, len(LOADER) - len(self.sent))
        self.tx.append(pack("<IIQQQ", 0x12, 32, 0xD, len(self.sent), n))

    def sahara(self, cmd, data):
        if cmd == 2:
            if unpack("<I", data[20:24])[0] == 3:
                self.tx.append(pack("<II", 0xB, 8))
            else:
                self.mode = "upload"
                self.request()
        elif cmd in (0xD, 0xF):
            answers = {1: pack("<I", 0x1A2B3C4D), 2: pack("<Q", 0x000A50E1FFFF0001), 3: b"\xAB" * 32}
            answer = answers[unpack("<I", data[8:12])[0]]
            self.tx.append(pack("<4I", 0xE, 16, 1, len(answer)) if cmd == 0xD else answer)
        elif cmd == 0xC:
            self.hello()
        elif cmd == 5:
            self.tx.append(pack("<3I", 6, 12, 0))
            self.mode = "firehose"
            self.xml('<log value="INFO: Binary build date" />')
            self.xml('<log value="INFO: Chip serial num: 439041101 (0x1a2b3c4d)" />')
        elif cmd == 7:
            self.power = "sahara reset"
            self.tx.append(pack("<II", 8, 8))

    def firehose(self, xml):
        attr = dict(re.findall(r'(\w+)="([^"]*)"', xml))
        if "<configure" in xml:
            # edlclient only reads these fields when a log line comes with them
            self.xml('<log value="INFO: Calling handler for configure" />'
                     '<response value="ACK" MemoryName="UFS" MaxPayloadSizeToTargetInBytes="1048576" '
                     'MaxPayloadSizeToTargetInBytesSupported="1048576" MaxXMLSizeInBytes="4096" '
                     'MaxPayloadSizeFromTargetInBytes="4096" Version="1" TargetName="8250" />')
        elif "<read" in xml:
            lun, start, count = (int(attr[k]) for k in
                                 ("physical_partition_number", "start_sector", "num_partition_sectors"))
            if lun > 5 or self.fail_reads:
                self.xml(f'<log value="ERROR: Failed to open LUN {lun}" />')
                self.xml('<response value="NAK" rawmode="false" />')
                return
            self.xml('<response value="ACK" rawmode="true" />')
            data = self.luns.get(lun, bytes(64 * SECTOR))[start * SECTOR:(start + count) * SECTOR]
            self.tx += [data[i:i + 4096] for i in range(0, len(data), 4096)]
            self.xml('<response value="ACK" rawmode="false" />')
        elif "<getstorageinfo" in xml:
            self.xml('<log value="INFO: {&quot;storage_info&quot;: {&quot;total_blocks&quot;:64, '
                     '&quot;block_size&quot;:4096, &quot;page_size&quot;:4096, &quot;num_physical&quot;:6, '
                     '&quot;mem_type&quot;:&quot;UFS&quot;, &quot;prod_name&quot;:&quot;FAKE&quot;}}" />')
            self.xml('<response value="ACK" />')
        elif "<power" in xml:
            self.power = attr["value"]
            self.xml('<response value="ACK" />')
        else:
            self.xml('<response value="ACK" />')


class Cdc(DeviceClass):
    def __init__(self, phone):
        super().__init__()
        self.phone, self.pid, self.is_serial = phone, 0x9008, False

    def connect(self, *args, **kwargs):
        self.connected = True
        return True

    def close(self, reset=False):
        self.connected = False

    def flush(self):
        pass

    def write(self, command, pktsize=None):
        self.phone.receive(command.encode() if isinstance(command, str) else bytes(command))
        return True

    def usbread(self, resplen=None, timeout=0):
        if not self.phone.tx:
            return b""
        packet = self.phone.tx.pop(0)
        if resplen < len(packet):
            self.phone.tx.insert(0, packet[resplen:])
        return packet[:resplen]


@unittest.skipUnless(HAVE_EDL, "edlclient is not installed")
class Adapter(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp.name)  # edlclient writes edl_config.json to the working directory
        self.tmp = Path(tmp.name)
        self.loader = self.tmp / "fh.elf"
        self.loader.write_bytes(LOADER)
        self.events = []

    def attach(self, phone):
        backend = EdlBackend(lambda ev, **data: self.events.append((ev, data)))
        backend.usb_class = lambda **kwargs: Cdc(phone)
        return backend

    def test_full_session(self):
        phone = Phone()
        backend = self.attach(phone)
        res = backend.connect()
        self.assertEqual(res["mode"], "sahara")
        self.assertEqual(res["info"]["HWID"], "000a50e1ffff0001")
        self.assertEqual(res["info"]["Serial"], "1a2b3c4d")
        res = backend.load(str(self.loader))
        self.assertEqual(phone.sent, LOADER)
        self.assertEqual((res["mode"], res["info"]), ("firehose", {"Target": "MSM8250", "Memory": "UFS"}))

        parts = {p["name"]: p for p in backend.partitions()["partitions"]}
        self.assertEqual({n: (p["lun"], p["start"], p["size"]) for n, p in parts.items()},
                         {"persist": (0, 10, 4 * SECTOR), "boot_a": (2, 10, 3 * SECTOR), "boot_b": (2, 13, 3 * SECTOR)})
        self.assertEqual((parts["boot_a"]["flags"], parts["boot_b"]["flags"]), (1 << 50, 0))

        out = self.tmp / "boot_b.img"
        backend.read(2, 13, 3, str(out))
        self.assertEqual(out.read_bytes(), b"\xA1" * 3 * SECTOR)
        progress = [d for ev, d in self.events if ev == "progress"]
        self.assertEqual(progress[-1], {"pos": 3 * SECTOR, "total": 3 * SECTOR})

        # A new worker finds the loader still running, even with read data left in the pipe.
        phone.tx = [b"\xA1" * 4096] * 3
        again = self.attach(phone)
        self.assertEqual(again.connect()["mode"], "firehose")
        self.assertEqual(len(again.partitions()["partitions"]), 3)
        again.reset("edl")
        self.assertEqual(phone.power, "edl")

    def test_refused_read_quotes_the_device(self):
        phone = Phone()
        backend = self.attach(phone)
        backend.connect()
        backend.load(str(self.loader))
        phone.fail_reads = True
        with self.assertRaisesRegex(BackendError, "Failed to open LUN 2"):
            backend.read(2, 13, 3, str(self.tmp / "x"))

    def test_rejected_loader(self):
        backend = self.attach(Phone(loader_status=0x20))
        backend.connect()
        with self.assertRaisesRegex(BackendError, "Failed to authenticate hash table"):
            backend.load(str(self.loader))

    def test_memory_dump_and_sahara_reset(self):
        phone = Phone(hello_mode=2)
        backend = self.attach(phone)
        self.assertEqual(backend.connect()["mode"], "memory_dump")
        backend.reset("reset")
        self.assertEqual(phone.power, "sahara reset")

    def test_silent_device(self):
        phone = Phone()
        phone.tx, phone.receive = [], lambda data: None
        with self.assertRaisesRegex(BackendError, "Power-cycle"):
            self.attach(phone).connect()


if __name__ == "__main__":
    unittest.main()
