import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from autodev.repository_setup import find_checkout, prepare_checkout


class RepositorySetupTests(TestCase):
    def test_finds_existing_checkout_by_github_origin_and_current_branch(self):
        with TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            desktop = home / "Desktop"
            managed = desktop / "AutoDev Projects" / "atm-pro"
            trading = home / "TradingApp" / "atm-pro"
            alternate = home / "Documents" / "atm-pro"
            other = desktop / "atm-pro"
            for path, branch, repository in (
                (trading, "supervisor/atm-pro-review", "owner/atm-pro"),
                (other, "development", "someone/atm-pro"),
                (alternate, "integration", "owner/atm-pro"),
            ):
                path.mkdir(parents=True)
                subprocess.run(["git", "init", "-b", branch, str(path)], capture_output=True, check=True)
                subprocess.run(["git", "-C", str(path), "remote", "add", "origin",
                                f"https://github.com/{repository}.git"], check=True)
                if path == other:
                    with patch.object(Path, "home", return_value=home):
                        self.assertEqual(find_checkout("owner/atm-pro", managed, ""),
                                         (trading, "supervisor/atm-pro-review"))
            with patch.object(Path, "home", return_value=home):
                with self.assertRaisesRegex(ValueError, "More than one"):
                    find_checkout("owner/atm-pro", managed, "")
                self.assertEqual(find_checkout("owner/atm-pro", managed, "integration"),
                                 (alternate, "integration"))

    def test_prepares_an_empty_repo_and_reuses_the_checkout(self):
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            bare = root / "repo.git"
            subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)],
                           capture_output=True, check=True)
            checkout = root / "Desktop" / "AutoDev Projects" / "repo"
            with patch.dict(os.environ, {
                "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"url.{bare.as_uri()}.insteadOf",
                "GIT_CONFIG_VALUE_0": "https://github.com/owner/repo.git",
            }):
                prepare_checkout("owner/repo", "development", checkout, create_repository=False)
                prepare_checkout("owner/repo", "development", checkout, create_repository=False)
                prepare_checkout("owner/repo", "development", root / "second", create_repository=False)
                with self.assertRaisesRegex(ValueError, "does not match"):
                    prepare_checkout("owner/other", "development", checkout, create_repository=False)
            branches = subprocess.check_output(
                ["git", "-C", str(bare), "for-each-ref", "--format=%(refname)", "refs/heads"], text=True)
            self.assertEqual(set(branches.splitlines()), {"refs/heads/main", "refs/heads/development"})
            self.assertEqual((checkout / "README.md").read_text(encoding="utf-8"), "# repo\n")
