"""Build the Windows x64 installer using NSIS and a pinned CPython runtime."""

import argparse
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from urllib.request import urlopen
from zipfile import ZipFile

PYTHON_URL = "https://www.python.org/ftp/python/3.13.14/python-3.13.14-embed-amd64.zip"
PYTHON_SHA256 = "90b4e5b9898b72d744650524bff92377c367f44bd5fbd09e3148656c080ad907"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--makensis", default="makensis")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,63}", args.release) or args.release.endswith("."):
        parser.error("invalid release identifier")
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    with urlopen(PYTHON_URL, timeout=40) as source:
        payload = source.read(24 * 1024 * 1024)
    if hashlib.sha256(payload).hexdigest() != PYTHON_SHA256:
        raise RuntimeError("CPython embed package SHA-256 did not match the pinned release")
    installer = Path(__file__).resolve().parent
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=installer, text=True).strip()
    if subprocess.check_output(["git", "status", "--porcelain"], cwd=installer, text=True).strip():
        raise RuntimeError("Commit release inputs before building the installer")
    with TemporaryDirectory(prefix="autodev-python-") as temp:
        runtime = Path(temp) / "runtime"
        with ZipFile(io.BytesIO(payload)) as archive:
            archive.extractall(runtime)
        (runtime / "python313._pth").write_text("python313.zip\n.\n..\n", encoding="ascii")
        release = Path(temp) / "release.json"
        release.write_text(json.dumps({"release": args.release, "commit": commit}), encoding="utf-8")
        subprocess.run([args.makensis, "-V2", f"-DRELEASE={args.release}",
                        f"-DOUTPUT={output}", f"-DRUNTIME_DIRECTORY={runtime}", f"-DRELEASE_METADATA={release}",
                        "AutoDev.nsi"],
                       cwd=installer, check=True)
    print(f"{hashlib.sha256(output.read_bytes()).hexdigest()}  {output.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
