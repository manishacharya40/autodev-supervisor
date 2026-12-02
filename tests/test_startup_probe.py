from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


class StartupProbeTests(unittest.TestCase):
    def test_probe_starts_the_runtime_in_isolation(self):
        with TemporaryDirectory() as folder:
            data = Path(folder) / "operator-data"
            data.mkdir()
            configuration = data / "projects.json"
            configuration.write_bytes(b"deliberately broken local configuration")
            process = subprocess.run(
                [sys.executable, "-m", "autodev.application", "--data", str(data), "--startup-probe"],
                check=False, capture_output=True, timeout=20,
            )
            self.assertEqual(process.returncode, 0, process.stderr)
            self.assertEqual(configuration.read_bytes(), b"deliberately broken local configuration")
            self.assertEqual(list(data.iterdir()), [configuration])
