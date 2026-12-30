"""Child process that owns the device. JSON lines in on stdin, JSON events out on the
original stdout. Everything the edl library prints goes to stderr instead."""
import argparse
import json
import os
import sys
import threading
import time
import traceback

from .backend import BackendError

OPS = {"reboot_edl", "connect", "load", "partitions", "read", "reset"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sim-file")
    ap.add_argument("--sim-speed", type=float, default=1.0)
    ap.add_argument("--memory")
    ap.add_argument("--poll", type=float, default=1.0)
    opts = ap.parse_args()

    out = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1)
    os.dup2(2, 1)
    lock = threading.Lock()
    last_progress = [0.0]

    def emit(ev, **data):
        if ev == "progress":  # at most ten a second, but always the last one
            now = time.monotonic()
            if data["pos"] < data["total"] and now - last_progress[0] < 0.1:
                return
            last_progress[0] = now
        with lock:
            out.write(json.dumps({"ev": ev, **data}) + "\n")

    if opts.sim_file:
        from .sim import SimBackend
        backend = SimBackend(emit, opts.sim_file, opts.sim_speed)
    else:
        from .edl_backend import EdlBackend
        backend = EdlBackend(emit, opts.memory)

    def probe_loop():
        failed = None
        while True:
            try:
                emit("probe", **backend.probe())
                failed = None
            except Exception as err:  # keep probing: USB errors here are often transient
                if str(err) != failed:
                    failed = str(err)
                    emit("log", level="fault", layer="usb", text=f"USB scan failed: {err}")
            time.sleep(opts.poll)

    emit("ready")
    threading.Thread(target=probe_loop, daemon=True).start()

    for line in sys.stdin:
        req = json.loads(line)
        reply = {"id": req["id"], "ok": False, "fatal": False}
        try:
            if req["op"] not in OPS:
                raise BackendError(f"Unknown operation {req['op']}")
            reply.update(ok=True, result=getattr(backend, req["op"])(**req["args"]))
        except BackendError as err:
            reply.update(error=str(err), fatal=err.fatal)
        except SystemExit:  # the library gives up this way
            detail = getattr(backend, "last_error", lambda: "")()
            reply.update(error=detail or "The edl client aborted.", fatal=True)
        except Exception as err:
            traceback.print_exc()
            reply.update(error=f"{type(err).__name__}: {err}", fatal=True)
        emit("done", **reply)


if __name__ == "__main__":
    main()
