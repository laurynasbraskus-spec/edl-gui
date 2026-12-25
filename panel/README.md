# EDL control panel

Shows which state a Qualcomm device is in, runs the routine steps by itself, and lets you change the state from the browser. This version reads only: it has no write, erase or slot-switch command.

Tested with a simulated phone, and with the real `edlclient` library talking to a fake device. **It has not been tried on real hardware yet.**

## Try it without a phone

```sh
python3 -m panel --sim --open
```

Needs Python 3.10 or later and nothing else. The "Simulated phone" box plugs the phone in and out and makes it fail.

## With a real device

```sh
git clone https://github.com/bkerler/edl ../edl
python3 -m pip install -r ../edl/requirements.txt
python3 -m panel --edl-path ../edl --loaders /path/to/loaders --open
```

The USB setup (udev rules on Linux, the Zadig driver on Windows) is the same as for `edl`; see its README. `adb` is optional and enables "Reboot to EDL".

Open the link printed in the terminal. It contains a one-time token, and the server listens on `127.0.0.1` only. Images are saved to `edl-out/`, or to `--out FOLDER`.

## States

| State | Actions |
| --- | --- |
| No device, Restarting, Disconnected | none, waits for USB |
| Android (adb) | reboot to EDL |
| EDL 9008 | connect (automatic by default) |
| Sahara | load the loader (automatic if switched on), reset |
| Memory dump | reset |
| Firehose ready | list and read partitions, restart, power off, restart to EDL |
| Fault | reconnect; automatic steps stay off until then |

While a job runs, the only action is Cancel.

## How it works

```
browser  <->  server.py  <->  controller.py  <->  worker.py (child process)  <->  sim.py or edl_backend.py
```

- `states.py` is the table above. The controller enforces it; the page only mirrors it.
- The device lives in a child process because `edlclient` can loop forever when a phone is unplugged. The controller kills the worker on cancel, on unplug, or after 60 s without progress, and starts a new one.
- A read goes to a `.part` file, which becomes `.img` only if its size is right.

## Tests

```sh
python3 -m unittest discover tests                      # simulator
PYTHONPATH=../edl python3 -m unittest discover tests    # also the edlclient adapter
```
