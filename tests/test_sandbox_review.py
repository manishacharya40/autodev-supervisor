from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from autodev.desktop import WindowsDesktop
from autodev.sandbox import sandbox_conversation
from autodev.sandbox_review import preflight_reader


class SandboxReviewTests(unittest.TestCase):
    def test_preflight_requires_the_pinned_comment_author_and_an_app(self):
        fixture = {"repository": "owner/sandbox", "issue": 1, "preflight_comment": 20, "preflight_author": 30}
        comment = {"id": 20, "issue_url": "https://api.github.com/repos/owner/sandbox/issues/1",
                   "body": "AUTODEV PREFLIGHT OK", "user": {"id": 30}, "performed_via_github_app": {"id": 40}}
        github = Mock()
        github.get.return_value = comment
        self.assertEqual(preflight_reader(github, fixture).source, "github:owner/sandbox:1:30:40")
        github.get.assert_called_once_with("repos/owner/sandbox/issues/comments/20")
        for field, bad in (("performed_via_github_app", None), ("user", {"id": 31}), ("id", 21)):
            with self.subTest(field=field):
                github.get.return_value = {**comment, field: bad}
                with self.assertRaises(ValueError):
                    preflight_reader(github, fixture)

    def test_chat_discovery_requests_only_read_only_route_lookup(self):
        url = sandbox_conversation(1, "example")
        completed = SimpleNamespace(returncode=0, stdout=(url + "\r\n").encode("ascii"))
        with (patch("autodev.desktop.WINDOWS", True),
              patch.object(WindowsDesktop, "_run_helper", return_value=completed) as run):
            self.assertEqual(WindowsDesktop.discover_open_chat(), url)
            run.assert_called_once_with({"discover": True})
