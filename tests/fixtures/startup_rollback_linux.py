"""Exercise actual launcher pointer changes under PowerShell on a Linux fixture."""

from pathlib import Path
import os
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory


def main() -> None:
    powershell = sys.argv[1]
    installer = Path(__file__).resolve().parents[2] / "installer"
    with TemporaryDirectory(prefix="autodev Update ") as folder:
        root = Path(folder)
        env = {**os.environ, "XDG_CACHE_HOME": str(root / "cache"),
               "XDG_CONFIG_HOME": str(root / "config"), "XDG_DATA_HOME": str(root / "user-data")}
        scripts = ("AutoDev-Start.ps1", "Rollback-AutoDev.ps1")
        for script in scripts:
            shutil.copy(installer / script, root)
        for release, code in (("old", 2), ("good", 0), ("bad", 1)):
            version = root / "versions" / release
            (version / "autodev").mkdir(parents=True)
            (version / "autodev/application.py").touch()
            (version / "runtime").mkdir()
            executable = version / "runtime/python.exe"
            executable.write_text(f'#!/bin/sh\n[ "$3" = --startup-probe ] || exit 99\nexit {code}\n')
            executable.chmod(0o755)
        data = root / "data"
        data.mkdir()
        database = data / "project.sqlite3"
        database.write_bytes(b"unchanged project data")
        current, previous = root / "current.txt", root / "previous.txt"

        def verify(script=scripts[0], *, ok=True):
            args = ["-VerifyOnly"] if script == scripts[0] else []
            result = subprocess.run([powershell, "-NoProfile", "-File", str(root / script), *args],
                                    capture_output=True, text=True, timeout=25, env=env)
            assert (result.returncode == 0) == ok, result.stderr
            return result.stdout

        current.write_text("good")
        assert "Startup verified for good." in verify()
        assert (root / "startup-verified.txt").read_text() == "good"
        print("PASS: healthy candidate recorded as verified.")
        current.write_text("bad")
        previous.write_text("old")
        print(verify().strip())
        assert current.read_text() == "old"
        assert (root / "failed-startup.txt").read_text() == "bad"
        verify()
        assert current.read_text() == "old"
        print("PASS: failed release archived and selected fallback persists across launches.")
        current.write_text("good")
        verify(scripts[1])
        verify()
        assert current.read_text() == "old"
        print("PASS: a manually restored release stays selected.")
        previous.unlink()
        current.write_text("bad")
        verify(ok=False)
        assert current.read_text() == "bad"
        assert database.read_bytes() == b"unchanged project data"
        print("PASS: failed first install stops with pointer and project data preserved.")
        previous.write_text("old")
        (root / "versions/bad/runtime/python.exe").chmod(0o644)
        verify(ok=False)
        assert current.read_text() == "bad"
        print("PASS: failure to launch the probe leaves the selected release unchanged.")


if __name__ == "__main__":
    main()
