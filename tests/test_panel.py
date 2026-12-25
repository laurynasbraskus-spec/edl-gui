"""End-to-end tests of the state machine: real worker process, simulated phone.
Run: python3 -m unittest discover tests"""
import http.client
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from panel import states as st
from panel.controller import Controller, Refused
from panel.server import Server
from panel.sim import LAYOUT, SECTOR, SimDevice


class PanelCase(unittest.TestCase):
    stall = 20.0

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        (self.tmp / "work").mkdir()
        (self.tmp / "loaders").mkdir()
        (self.tmp / "loaders" / "fh.elf").write_bytes(b"x" * 1000)
        self.out = self.tmp / "out"
        self.sim = SimDevice(str(self.tmp / "phone.json"))
        self.ctl = Controller(self.tmp / "work", self.out, self.tmp / "loaders", self.sim, sim_speed=20,
                              poll=0.1, stall=self.stall, restart_wait=1.0)
        self.addCleanup(self.ctl.close)

    def wait(self, check, timeout=10):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            snap = self.ctl.snapshot()
            if check(snap):
                return snap
            time.sleep(0.02)
        self.fail(f"timed out in {snap['state']}: {snap['message']!r}, job {snap['job']}")

    def wait_state(self, state):
        return self.wait(lambda s: s["state"] == state and not s["job"])

    def to_firehose(self):
        self.ctl.configure({"loader": "fh.elf", "auto_load": True})
        self.sim.control("plug_edl")
        return self.wait(lambda s: s["state"] == st.FIREHOSE and s["partitions"] and not s["job"])


class Flow(PanelCase):
    def test_automation_runs_from_android_to_firehose(self):
        self.ctl.configure({"loader": "fh.elf", "auto_load": True})
        self.sim.control("plug_android")
        self.wait_state(st.ANDROID)
        self.ctl.action("reboot_edl", {})
        snap = self.wait(lambda s: s["state"] == st.FIREHOSE and s["partitions"])
        self.assertEqual(len(snap["partitions"]), len(LAYOUT))
        self.assertEqual(snap["slot"], "a")
        self.assertEqual(snap["info"]["HWID"], "000a50e100510000")

    def test_manual_steps(self):
        self.ctl.configure({"auto_connect": False})
        self.sim.control("plug_edl")
        self.wait_state(st.EDL)
        time.sleep(0.4)
        self.assertEqual(self.ctl.snapshot()["state"], st.EDL)
        self.ctl.action("connect", {})
        self.wait_state(st.SAHARA)
        with self.assertRaisesRegex(Refused, "Choose a loader"):
            self.ctl.action("load", {})
        self.ctl.configure({"loader": "fh.elf"})
        self.ctl.action("load", {})
        self.wait(lambda s: s["state"] == st.FIREHOSE and s["partitions"])

    def test_actions_outside_their_state_are_refused(self):
        for name in [*st.ACTIONS, "cancel", "erase", None]:
            with self.assertRaises(Refused):
                self.ctl.action(name, {})

    def test_read_saves_complete_file(self):
        self.to_firehose()
        self.ctl.action("read", {"lun": 4, "name": "vbmeta_a"})
        snap = self.wait(lambda s: s["saved"])
        data = Path(snap["saved"]["path"]).read_bytes()
        self.assertEqual(data, b"\x04" * 16 * SECTOR)
        self.assertEqual([p.suffix for p in self.out.iterdir()], [".img"])

    def test_reset_modes(self):
        for mode, after in (("edl", st.FIREHOSE), ("reset", st.ANDROID), ("off", st.NO_DEVICE)):
            with self.subTest(mode):
                key = self.sim.get()["key"]
                self.to_firehose()
                self.ctl.action("reset", {"mode": mode})
                self.wait(lambda s: self.sim.get()["key"] == key + 2)
                self.wait(lambda s: s["state"] == after and not s["job"])
        with self.assertRaises(Refused):
            self.ctl.action("reset", {"mode": "edl"})

    def test_reset_that_stays_on_usb_is_picked_up_again(self):
        self.to_firehose()
        with self.ctl.cond:
            self.ctl._enter(st.RESTARTING)
        self.wait(lambda s: s["state"] == st.FIREHOSE and s["partitions"])

    def test_memory_dump(self):
        self.sim.control("plug_memory_dump")
        self.assertEqual(self.wait_state(st.MEMORY_DUMP)["actions"], ["reset"])


class Failures(PanelCase):
    def test_rejected_loader_stops_automation(self):
        self.sim.control("fault", "loader")
        self.ctl.configure({"loader": "fh.elf", "auto_load": True})
        self.sim.control("plug_edl")
        self.assertIn("authenticate", self.wait_state(st.FAULT)["message"])
        time.sleep(0.5)
        self.assertEqual(self.ctl.snapshot()["state"], st.FAULT)
        self.sim.control("fault", "none")
        self.ctl.action("connect", {})
        self.wait(lambda s: s["state"] == st.FIREHOSE)

    def test_failed_read_keeps_session_and_leaves_no_file(self):
        self.to_firehose()
        self.sim.control("fault", "read")
        self.ctl.action("read", {"lun": 4, "name": "boot_a"})
        snap = self.wait(lambda s: s["message"])
        self.assertIn("Failed to read sector", snap["message"])
        self.assertEqual(snap["state"], st.FIREHOSE)
        self.assertEqual(list(self.out.iterdir()), [])

    def start_big_read(self):
        self.to_firehose()
        self.ctl.action("read", {"lun": 0, "name": "userdata"})
        self.wait(lambda s: s["job"] and s["job"]["pos"] > 0)

    def test_cancel_then_reconnect_resumes_running_loader(self):
        self.start_big_read()
        with self.assertRaises(Refused):
            self.ctl.action("partitions", {})
        self.ctl.action("cancel", {})
        self.assertEqual(self.ctl.snapshot()["state"], st.FAULT)
        self.assertEqual(list(self.out.iterdir()), [])
        self.wait(lambda s: self.ctl.worker and self.ctl.worker.ready)
        self.ctl.action("connect", {})
        self.wait(lambda s: s["state"] == st.FIREHOSE and s["partitions"])

    def test_unplug_during_read(self):
        self.start_big_read()
        self.sim.control("unplug")
        self.assertIn("during read", self.wait_state(st.DISCONNECTED)["message"])
        self.assertEqual(list(self.out.iterdir()), [])
        self.sim.control("plug_edl")
        self.wait(lambda s: s["state"] == st.FIREHOSE and s["partitions"])

    def test_unplug_when_idle(self):
        self.to_firehose()
        self.sim.control("unplug")
        snap = self.wait_state(st.DISCONNECTED)
        self.assertEqual((snap["partitions"], snap["info"], snap["actions"]), (None, {}, []))

    def test_quick_replug_starts_a_new_session(self):
        self.to_firehose()
        self.ctl.configure({"auto_load": False})
        self.sim.control("plug_edl")
        self.wait_state(st.SAHARA)

    def test_worker_crash_recovers(self):
        self.to_firehose()
        self.ctl.worker.proc.kill()
        self.wait_state(st.FAULT)
        self.wait(lambda s: self.ctl.worker and self.ctl.worker.ready)
        self.ctl.action("connect", {})
        self.wait(lambda s: s["state"] == st.FIREHOSE and s["partitions"])

    def test_hostile_partition_name_cannot_choose_a_path(self):
        self.to_firehose()
        with self.ctl.cond:
            self.ctl.partitions = [{"lun": 0, "name": "../../evil", "start": 0, "sectors": 1, "size": SECTOR, "flags": 0}]
        self.ctl.action("read", {"lun": 0, "name": "../../evil"})
        path = Path(self.wait(lambda s: s["saved"])["saved"]["path"])
        self.assertEqual(path.parent, self.out.resolve())


class Stall(PanelCase):
    stall = 1.0

    def test_silent_device_is_given_up_on(self):
        self.sim.control("fault", "hang")
        self.sim.control("plug_edl")
        self.assertIn("No progress", self.wait_state(st.FAULT)["message"])


class Http(PanelCase):
    def setUp(self):
        super().setUp()
        self.server = Server(self.ctl, 0)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]

    def request(self, method, path, body=None, **headers):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request(method, path, body, headers)
        res = conn.getresponse()
        return res.status, res.read()

    def test_access_control(self):
        ok = {"X-Token": self.server.token}
        self.assertEqual(self.request("GET", "/")[0], 200)
        self.assertEqual(self.request("GET", "/api/state")[0], 401)
        self.assertEqual(self.request("POST", "/api/action", "{}", **{"X-Token": "nope"})[0], 401)
        self.assertEqual(self.request("GET", "/api/state", **ok)[0], 200)
        self.assertEqual(self.request("GET", "/api/state", Host="evil.example", **ok)[0], 403)
        self.assertEqual(self.request("GET", "/../README.md", **ok)[0], 404)

    def test_errors(self):
        ok = {"X-Token": self.server.token}
        status, body = self.request("POST", "/api/action", json.dumps({"action": "read"}), **ok)
        self.assertEqual((status, "not available" in json.loads(body)["error"]), (409, True))
        for bad in ("[]", "{", '{"args": 5, "action": "load"}'):
            self.assertEqual(self.request("POST", "/api/action", bad, **ok)[0], 400)
        for bad in ({"loader": "../../etc/passwd"}, {"auto_load": "yes"}, {"x": 1}):
            self.assertEqual(self.request("POST", "/api/settings", json.dumps(bad), **ok)[0], 409)


if __name__ == "__main__":
    unittest.main()
