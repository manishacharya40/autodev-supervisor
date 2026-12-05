"""Build the Windows x64 installer using NSIS and a pinned CPython runtime."""

import argparse
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.request import urlopen
from zipfile import ZipFile

PYTHON_URL = "https://www.python.org/ftp/python/3.13.14/python-3.13.14-embed-amd64.zip"
PYTHON_SHA256 = "90b4e5b9898b72d744650524bff92377c367f44bd5fbd09e3148656c080ad907"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--first-run-sandbox", type=Path,
                        help="Dedicated sandbox repository, pinned seed and trusted receipt configuration")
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
        release.write_text(json.dumps({"release": args.release, "commit": commit,
                                      "verify_installation": True}), encoding="utf-8")
        defines = [f"-DRELEASE={args.release}", f"-DOUTPUT={output}",
                   f"-DRUNTIME_DIRECTORY={runtime}", f"-DRELEASE_METADATA={release}"]
        if args.first_run_sandbox:
            fixture = Path(temp) / "first-run-sandbox.json"
            sandbox = json.loads(args.first_run_sandbox.read_text(encoding="utf-8-sig"))
            subprocess.run([sys.executable, "-c", "import json, sys; from autodev.first_run import validate_fixture; "
                            "validate_fixture(json.load(sys.stdin))"],
                           input=json.dumps(sandbox), text=True, cwd=installer.parent, check=True)
            fixture.write_text(json.dumps(sandbox), encoding="utf-8")
            defines.append(f"-DFIRST_RUN_SANDBOX={fixture}")
        subprocess.run([args.makensis, "-V2", *defines, "AutoDev.nsi"],
                       cwd=installer, check=True)
    print(f"{hashlib.sha256(output.read_bytes()).hexdigest()}  {output.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
