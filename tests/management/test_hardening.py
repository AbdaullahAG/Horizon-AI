"""Regression tests for API exposure, mail retry classification and tunnel backoff."""
import importlib.machinery
import importlib.util
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
CLOUDFLARE = ROOT / "deployment" / "cloudflare"
sys.path.insert(0, str(CLOUDFLARE / "management"))
sys.path.insert(0, str(CLOUDFLARE / "webui"))
import horizon_ai_health as health
import horizon_ai_notify as management_notify
import horizon_ai_retry as retry
import horizon_ai_webui_notify as webui_notify


def load_supervisor(name):
    loader = importlib.machinery.SourceFileLoader(name.replace("-", "_"), str(CLOUDFLARE / name))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


class ApiExposureTests(unittest.TestCase):
    def probe(self, status):
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.server.seen = (self.path, self.headers.get("Authorization"))
                self.send_response(status)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            result = health.api_requires_key(f"http://127.0.0.1:{server.server_port}")
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(server.seen, ("/v1/chat/completions", None))
        return result[0]

    def test_only_401_counts_as_protected(self):
        self.assertTrue(self.probe(401))
        for status in (200, 400, 404, 500):
            with self.subTest(status=status):
                self.assertFalse(self.probe(status))

    def test_unreachable_api_is_not_treated_as_protected(self):
        with patch.object(health.subprocess, "run", return_value=Mock(returncode=7, stdout=b"000")):
            self.assertFalse(health.api_requires_key("http://127.0.0.1:1")[0])

    def test_supervisor_never_starts_cloudflared_for_an_open_api(self):
        supervisor = load_supervisor("horizon-ai-management-tunnel")
        handlers = {}
        with tempfile.TemporaryDirectory() as td, \
             patch.object(supervisor, "LOG", Path(td) / "log"), \
             patch.object(supervisor, "CLOUDFLARED_LOG", Path(td) / "cloudflared"), \
             patch.object(supervisor, "local_ready", return_value=True), \
             patch.object(supervisor, "api_requires_key", return_value=(False, "open")), \
             patch.object(supervisor.signal, "signal", side_effect=handlers.__setitem__), \
             patch.object(supervisor, "pause",
                          side_effect=lambda *a: handlers[supervisor.signal.SIGTERM](None, None)), \
             patch.object(supervisor.subprocess, "Popen") as popen, \
             patch("builtins.print"):
            self.assertEqual(supervisor.run(), 0)
        popen.assert_not_called()


class MailClassificationTests(unittest.TestCase):
    modules = (management_notify, webui_notify)

    def submit(self, module, **run):
        with patch.object(module.subprocess, "run", **run):
            return module.submit_mail("a@example.com", "abc.trycloudflare.com",
                                      "s@example.com", "/tmp/msmtprc", "horizon-ai")[0]

    def test_failures_before_transmission_are_retried(self):
        for module in self.modules:
            for code in (64, 68, 75, 78):
                with self.subTest(module=module.__name__, code=code):
                    result = Mock(returncode=code, stdout=b"")
                    self.assertEqual(self.submit(module, return_value=result), "retry")
            self.assertEqual(self.submit(module, side_effect=PermissionError()), "retry")

    def test_ambiguous_failures_are_still_not_resent(self):
        for module in self.modules:
            for code in (69, 70, 74, 76):
                with self.subTest(module=module.__name__, code=code):
                    result = Mock(returncode=code, stdout=b"")
                    self.assertEqual(self.submit(module, return_value=result), "uncertain")

    def test_explicit_rejection_wins_over_exit_code(self):
        for module in self.modules:
            result = Mock(returncode=75, stdout=b"host=mail smtpstatus=550")
            self.assertEqual(self.submit(module, return_value=result), "permanent")


class TunnelBackoffTests(unittest.TestCase):
    def test_backoff_grows_to_the_cap(self):
        backoff = retry.TunnelBackoff()
        self.assertEqual([backoff.next_delay() for _ in range(8)],
                         [5, 10, 20, 40, 80, 160, 300, 300])

    def test_stable_connector_resets_backoff(self):
        backoff = retry.TunnelBackoff()
        for _ in range(8):
            backoff.next_delay()
        self.assertEqual(backoff.next_delay(lifetime=599), 300)
        self.assertEqual(backoff.next_delay(lifetime=600), 5)
        self.assertEqual(backoff.next_delay(), 10)

    def test_pause_stops_early_when_asked(self):
        clock = [0.0]
        with patch.object(retry.time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(retry.time, "sleep",
                          side_effect=lambda s: clock.__setitem__(0, clock[0] + s)):
            retry.pause(300, lambda: clock[0] >= 3)
            self.assertEqual(clock[0], 3)
            retry.pause(2.5, lambda: False)
            self.assertEqual(clock[0], 5.5)

    def test_both_supervisors_load(self):
        for name in ("horizon-ai-management-tunnel", "horizon-ai-webui-tunnel"):
            with self.subTest(name=name), patch("signal.signal"):
                self.assertIs(load_supervisor(name).TunnelBackoff, retry.TunnelBackoff)


class SecureDefaultTests(unittest.TestCase):
    def test_api_key_is_required_by_default(self):
        env = (ROOT / "deployment/omniroute/.env.example").read_text().splitlines()
        self.assertIn("REQUIRE_API_KEY=true", env)
        self.assertIn("REQUIRE_API_KEY=${REQUIRE_API_KEY:-true}",
                      (ROOT / "deployment/omniroute/compose.yaml").read_text())

    def test_webui_binds_to_loopback_by_default(self):
        self.assertIn("${WEBUI_BIND_HOST:-127.0.0.1}:",
                      (ROOT / "deployment/webui/compose.yaml").read_text())


if __name__ == "__main__":
    unittest.main(verbosity=2)
