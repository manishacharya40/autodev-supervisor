"""Start the local desktop control center and its independent supervisor."""

import argparse
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
from urllib.request import ProxyHandler, build_opener
import webbrowser

from . import first_run, phone_alerts
from .dashboard import handler_for, poll_chat_plans, snapshot
from .github import GitHubReader
from .model_failover import atomic_write_json, read_json, utc_now
from .pilot import Pilot
from .routing import ReviewRouter, desktop_lock


def run(data: Path, *, open_browser: bool = True, phone_settings_data: Path | None = None) -> int:
    data.mkdir(parents=True, exist_ok=True)
    config = data / "projects.json"
    with desktop_lock(data / "application.lock"):
        source = Path(__file__).resolve()
        release = source.parents[1]
        try:
            identity = json.loads((release / "release.json").read_bytes())
        except (OSError, ValueError):
            identity = {"release": "source checkout or unversioned install", "commit": None}
        atomic_write_json(data / "runtime-identity.json", {**identity, "pid": os.getpid(),
                          "executable": str(Path(sys.executable).resolve()), "module": str(source),
                          "started_at": utc_now()})
        if not config.exists():
            atomic_write_json(config, {"state": "runtime", "projects": []})
        status = data / "service.json"
        stop = Event()
        verify_installation = identity.get("verify_installation") is True

        def supervise():
            worker = None
            worker_stop = None
            setup_worker = None
            loaded = None
            restarts = 0
            next_retry = None
            try:
                while not stop.is_set():
                    try:
                        raw = config.read_bytes()
                        projects = json.loads(raw)["projects"]
                        if (verify_installation and setup_worker is None
                                and (any(not project.get("brief_before_start") for project in projects)
                                     or (data / first_run.BINDING).exists())):
                            verification = first_run.Verification(data, read_json(release / first_run.FIXTURE), stop)
                            setup_worker = Thread(target=verification.run, args=(config,), name="autodev-first-run")
                            atomic_write_json(status, {"state": "verifying_installation"})
                            loaded = None
                            setup_worker.start()
                        if setup_worker is not None and setup_worker.is_alive():
                            atomic_write_json(data / "controller-heartbeat.json", {"observed_at": utc_now()})
                            stop.wait(2)
                            continue
                        if raw != loaded and _reload_is_safe(config, loaded):
                            if worker is not None:
                                worker_stop.set()
                                worker.join()
                                worker = None
                            loaded = raw
                            restarts = 0
                            next_retry = None
                            if not projects:
                                atomic_write_json(status, {"state": "setup_required"})
                            else:
                                if stop.is_set():
                                    break
                                worker_stop = Event()
                                worker = Thread(target=_supervise_projects, args=(config, worker_stop, status),
                                                name="autodev-supervisor")
                                worker.start()
                        elif worker is not None and not worker.is_alive():
                            prior = json.loads(status.read_bytes())
                            if prior["state"] != "blocked" or prior.get("retryable"):
                                if restarts >= 3:
                                    atomic_write_json(status, {"state": "blocked", "reason": "Supervisor retry limit reached"})
                                elif next_retry is None:
                                    next_retry = time.monotonic() + 2 ** (restarts + 1)
                                    atomic_write_json(status, {"state": "retry_wait", "reason": "Supervisor worker exited",
                                                               "retry_at": time.time() + 2 ** (restarts + 1)})
                                elif time.monotonic() >= next_retry:
                                    restarts += 1
                                    next_retry = None
                                    worker_stop = Event()
                                    worker = Thread(target=_supervise_projects, args=(config, worker_stop, status),
                                                    name="autodev-supervisor")
                                    worker.start()
                        atomic_write_json(data / "controller-heartbeat.json", {"observed_at": utc_now()})
                    except (OSError, ValueError, KeyError) as exc:
                        atomic_write_json(status, {"state": "blocked", "reason": str(exc)})
                    stop.wait(2)
            finally:
                if setup_worker is not None:
                    setup_worker.join()
                if worker is not None:
                    worker_stop.set()
                    worker.join()

        supervisor = Thread(target=supervise, name="autodev-service")
        alerts = Thread(target=phone_alerts.watch,
                        args=(data, lambda: snapshot(config, include_canvas=False,
                                                     phone_settings_data=phone_settings_data), stop),
                        kwargs={"settings_data": phone_settings_data},
                        name="autodev-phone-alerts")
        def receive_chat_plans():
            gh = GitHubReader()
            while not stop.wait(15):
                try:
                    poll_chat_plans(config, gh)
                except (OSError, ValueError, KeyError, sqlite3.Error):
                    # The next scan can recover from a configuration update or busy database.
                    continue

        plans = Thread(target=receive_chat_plans, name="autodev-chat-plans", daemon=True)
        with ThreadingHTTPServer(("127.0.0.1", 0),
                                 handler_for(config, phone_settings_data=phone_settings_data,
                                             verify_installation=verify_installation)) as server:
            supervisor.start()
            alerts.start()
            plans.start()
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
                alerts.join()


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
    except sqlite3.OperationalError as exc:
        busy = getattr(exc, "sqlite_errorcode", 0) & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
        atomic_write_json(status, {"state": "blocked", "reason": str(exc), "retryable": busy})
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        atomic_write_json(status, {"state": "blocked", "reason": str(exc)})


def startup_probe() -> None:
    """Check the installed runtime, SQLite and dashboard using disposable state."""
    with TemporaryDirectory(prefix="autodev-startup-") as directory:
        data = Path(directory)
        config = data / "projects.json"
        atomic_write_json(config, {"state": "runtime", "projects": []})
        with desktop_lock(data / "application.lock"):
            router = ReviewRouter(data / "runtime" / "reviews.sqlite3")
            if router.status():
                raise RuntimeError("Startup test database did not begin empty")
            with ThreadingHTTPServer(("127.0.0.1", 0), handler_for(config)) as server:
                listener = Thread(target=server.serve_forever, daemon=True)
                listener.start()
                try:
                    address = f"http://127.0.0.1:{server.server_port}"
                    local = build_opener(ProxyHandler({}))
                    with local.open(address + "/api/status", timeout=3) as response:
                        if json.load(response)["projects"] != []:
                            raise RuntimeError("Startup test dashboard returned unexpected state")
                    with local.open(address + "/", timeout=3) as response:
                        if b"AutoDev Supervisor" not in response.read():
                            raise RuntimeError("Startup test dashboard files are missing")
                finally:
                    server.shutdown()
                    listener.join()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    default = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "AutoDevSupervisor/data"
    parser.add_argument("--data", type=Path, default=default)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--startup-probe", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        if args.startup_probe:
            startup_probe()
            return 0
        return run(args.data.resolve(), open_browser=not args.no_browser)
    except (OSError, ValueError) as exc:
        print(f"AutoDev could not start. {exc}", flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
