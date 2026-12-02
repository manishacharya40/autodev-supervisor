from contextlib import contextmanager
import http.server
import json
from threading import Thread
import unittest
from uuid import uuid4

from autodev.canvas import conversation_status


@contextmanager
def api(reply):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.server.paths.append(self.path)
            body = json.dumps(reply).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.paths = []
        service = Thread(target=server.serve_forever)
        service.start()
        try:
            yield server
        finally:
            server.shutdown()
            service.join()


class CanvasTests(unittest.TestCase):
    def test_observes_only_bound_conversation_and_projects_only_status(self):
        target = str(uuid4())
        with api({"id": target, "execution_status": "running", "private": "must not be exposed"}) as server:
            base = f"http://127.0.0.1:{server.server_port}"
            result = conversation_status({"server": base, "frontend": base, "conversation_id": target})
            self.assertEqual(server.paths, [f"/api/conversations/{target}"])
        self.assertEqual(result["execution_status"], "running")
        self.assertEqual(result["url"], f"{base}/conversations/{target}")
        self.assertNotIn("private", result)
        with api({"id": str(uuid4()), "execution_status": "running"}) as server:
            result = conversation_status({"server": f"http://127.0.0.1:{server.server_port}",
                                          "frontend": base, "conversation_id": target})
        self.assertFalse(result["available"])
        self.assertIsNone(result["execution_status"])

    def test_remote_or_injected_canvas_endpoint_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "loopback"):
            conversation_status({"server": "http://127.0.0.1.example.com:3000"})
