import argparse
import importlib.util
import sys
import tempfile
import webbrowser
from pathlib import Path

from .controller import Controller
from .server import Server
from .sim import SimDevice


def main():
    ap = argparse.ArgumentParser(prog="python3 -m panel", description="EDL control panel")
    ap.add_argument("--sim", action="store_true", help="use a simulated phone instead of USB")
    ap.add_argument("--edl-path", help="folder of a bkerler/edl checkout, if edlclient isn't installed")
    ap.add_argument("--loaders", help="folder with Firehose loaders to choose from")
    ap.add_argument("--out", default="edl-out", help="where partition images are saved (default: edl-out)")
    ap.add_argument("--memory", choices=["emmc", "ufs", "nand", "spinor"], help="storage type, if not detected")
    ap.add_argument("--port", type=int, default=8770)
    ap.add_argument("--open", action="store_true", help="open the panel in the browser")
    opts = ap.parse_args()

    if opts.loaders and not Path(opts.loaders).is_dir():
        ap.error(f"no such folder: {opts.loaders}")
    if not opts.sim:
        if opts.edl_path:
            sys.path.insert(0, opts.edl_path)
        if importlib.util.find_spec("edlclient") is None:
            ap.error("edlclient not found. Install bkerler/edl or pass --edl-path, or try --sim.")

    with tempfile.TemporaryDirectory(prefix="edl-panel-") as tmp:
        work = Path(tmp, "work")
        work.mkdir()
        sim, loaders = None, opts.loaders
        if opts.sim:
            sim = SimDevice(str(Path(tmp, "phone.json")))
            if not loaders:
                loaders = Path(tmp, "loaders")
                loaders.mkdir()
                Path(loaders, "prog_firehose_sim.elf").write_bytes(b"\x7fELF" + bytes(600_000))
        controller = Controller(work, opts.out, loaders, sim, memory=opts.memory, edl_path=opts.edl_path)
        try:
            server = Server(controller, opts.port)
        except OSError as err:
            controller.close()
            ap.error(f"cannot listen on port {opts.port}: {err}")
        print(f"EDL panel{' (simulator)' if sim else ''}: {server.url}\nCtrl+C stops it.", flush=True)
        if opts.open:
            webbrowser.open(server.url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            controller.close()
            server.server_close()


if __name__ == "__main__":
    main()
