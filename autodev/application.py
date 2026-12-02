"""Start the local desktop control center and its independent supervisor."""

import argparse
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
from threading import Event, Thread
import webbrowser

from .dashboard import handler_for
from .model_failover import atomic_write_json
from .pilot import Pilot
from .routing import desktop_lock


def run(data: Path, *, open_browser: bool = True) -> int:
    data.mkdir(parents=True, exist_ok=True)
    config = data / "projects.json"
    with desktop_lock(data / "application.lock"):
        if not config.exists():
            atomic_write_json(config, {"state": "runtime", "projects": []})
        status = data / "service.json"
        stop = Event()

        def supervise():
            worker = None
            worker_stop = None
            loaded = None
            try:
                while not stop.is_set():
                    try:
                        raw = config.read_bytes()
                        if raw != loaded and _reload_is_safe(config, loaded):
                            if worker is not None:
                                worker_stop.set()
                                worker.join()
                                worker = None
                            loaded = raw
                            projects = json.loads(raw)["projects"]
                            if not projects:
                                atomic_write_json(status, {"state": "setup_required"})
                            else:
                                worker_stop = Event()
                                worker = Thread(target=_supervise_projects, args=(config, worker_stop, status),
                                                name="autodev-supervisor")
                                worker.start()
                    except (OSError, ValueError, KeyError) as exc:
                        atomic_write_json(status, {"state": "blocked", "reason": str(exc)})
                    stop.wait(2)
            finally:
                if worker is not None:
                    worker_stop.set()
                    worker.join()

        supervisor = Thread(target=supervise, name="autodev-service")
        with ThreadingHTTPServer(("127.0.0.1", 0), handler_for(config)) as server:
            supervisor.start()
            url = f"http://127.0.0.1:{server.server_port}"
            print(f"AutoDev is running at {url}", flush=True)
            if open_browser:
                webbrowser.open(url)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                return 0
            finally:
                stop.set()
                supervisor.join()


def _reload_is_safe(config: Path, previous: bytes | None) -> bool:
    if previous is None:
        return True
    doc = json.loads(previous)
    root = (config.parent / doc["state"]).resolve()
    try:
        with ExitStack() as locks:
            for project in doc["projects"]:
                directory = root / "workers" / project["id"]
                directory.mkdir(parents=True, exist_ok=True)
                locks.enter_context(desktop_lock(directory / "worker.lock"))
            return True
    except OSError:
        return False


def _supervise_projects(config: Path, stop: Event, status: Path) -> None:
    try:
        pilot = Pilot(config)
        pilot.register()
        atomic_write_json(status, {"state": "running"})
        pilot.serve(stop=stop, max_workers=pilot.resources["max_workers"])
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        atomic_write_json(status, {"state": "blocked", "reason": str(exc)})


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    default = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "AutoDevSupervisor/data"
    parser.add_argument("--data", type=Path, default=default)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    try:
        return run(args.data.resolve(), open_browser=not args.no_browser)
    except (OSError, ValueError) as exc:
        print(f"AutoDev could not start. {exc}", flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
