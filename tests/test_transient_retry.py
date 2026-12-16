"""Exercise real chat planning and HTTP error handling against offline fixtures."""

import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

from test_engine import ALICE, FakeConfig, message
from test_scheduler import Duplex, WX, plan
from engine import Engine
import provider
from storage import Store


def http_error(code):
    return urllib.error.HTTPError("https://model.invalid", code, "", {}, None)


def response(content):
    result = MagicMock()
    result.__enter__.return_value.read.return_value = json.dumps(
        {"choices": [{"message": {"content": content}}]}
    ).encode()
    return result


class TransientRetryTests(unittest.TestCase):
    def run_turn(self, outcomes, *, contact=ALICE, during_wait=None):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder) / "temporary.db")
            cfg = FakeConfig()
            cfg.value.update(contacts=[contact], base_url="https://model.invalid", model="mock")
            client = Duplex()
            engine = Engine(cfg, store, client, provider.generate_plan)
            engine.running = True
            engine.active = cfg.get()
            engine.stop_event.clear()
            native_id = "filehelper" if contact == WX else contact["contact_id"]
            rows = client.rows[native_id] = [message("first", "七点见")]
            engine._refresh(contact)
            job = store.batch(contact, 0)

            def wait(seconds):
                if during_wait:
                    during_wait(rows, engine)
                return engine.stop_event.is_set()

            with patch("provider.urllib.request.build_opener") as build, \
                    patch.object(engine.stop_event, "wait", side_effect=wait) as backoff:
                request = build.return_value.open
                request.side_effect = outcomes
                engine._reply(contact, job)
            self.assertLessEqual(backoff.call_count, 1)
            self.assertEqual(request.call_count, len(outcomes))
            return store.job(job["id"])["status"], len(client.sends), backoff.call_count

    def test_temporary_model_failures_retry_once_and_send_once(self):
        for contact, error in [
            (ALICE, http_error(503)), (WX, http_error(502)),
            (ALICE, urllib.error.URLError(ConnectionResetError())), (ALICE, ConnectionAbortedError()),
        ]:
            with self.subTest(error=error):
                result = self.run_turn([error, response(json.dumps(plan("好")))], contact=contact)
                self.assertEqual(result, ("sent_confirmed", 1, 1))

    def test_auth_and_quota_errors_are_not_retried(self):
        for code in (401, 429):
            with self.subTest(code=code):
                self.assertEqual(self.run_turn([http_error(code)]), ("failed", 0, 0))

    def test_retry_budget_shared_with_timeout_and_correction(self):
        for outcomes in [
            [http_error(503), http_error(503)], [http_error(503), response("{}")],
            [response("{}"), http_error(502)], [http_error(502), TimeoutError()],
            [TimeoutError(), http_error(503)],
        ]:
            with self.subTest(outcomes=outcomes):
                self.assertEqual(self.run_turn(outcomes)[:2], ("failed", 0))

    def test_change_during_wait_cancels_old_turn(self):
        for own in (False, True):
            def change(rows, engine, own=own):
                rows.append(message("next", "改八点吧", is_self=own))

            with self.subTest(own=own):
                result = self.run_turn([http_error(503)], during_wait=change)
                self.assertEqual(result, ("cancelled", 0, 1))

    def test_pause_interrupts_backoff(self):
        result = self.run_turn([http_error(503)], during_wait=lambda rows, engine: engine.stop())
        self.assertEqual(result, ("cancelled", 0, 1))
