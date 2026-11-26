import io
import json
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from carrycode.model import Closed, Model
from carrycode.model_errors import ModelRequestError, from_http_error
from carrycode import agent_loop, compact


class ModelRecoveryTests(unittest.TestCase):
    def test_parses_structured_error_and_headers(self):
        body = {"error": {"type": "rate_limit_error", "message": "limited", "details": {"error_code": "ramp_limit_exceeded"}}, "request_id": "req-1"}
        response = HTTPError("https://example.com", 429, "limited", {"Retry-After": "2"}, io.BytesIO(json.dumps(body).encode()))
        error = from_http_error(response)
        self.assertEqual((error.status, error.error_type, error.error_code, error.request_id), (429, "rate_limit_error", "ramp_limit_exceeded", "req-1"))
        self.assertEqual(error.headers["retry-after"], "2")

    def test_retries_transient_failure_and_respects_spend_limit(self):
        model = Model({})
        temporary = ModelRequestError("busy", status=529, headers={"retry-after": "0"})
        with patch.object(model, "send", side_effect=[temporary, {"content": []}]) as send:
            self.assertEqual(model.call([], "", []), {"content": []})
            self.assertEqual(send.call_count, 2)
        spend = ModelRequestError("spend limit", status=429, error_code="enforced_spend_limit_reached")
        with patch.object(model, "send", side_effect=spend) as send:
            with self.assertRaises(ModelRequestError):
                model.call([], "", [])
            self.assertEqual(send.call_count, 1)

    def test_cancel_shared_cooldown(self):
        model = Model({})
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(Closed):
            model.call([], "", [], cancel)

    def test_other_call_waits_for_shared_rate_limit(self):
        model = Model({})
        first_failure = threading.Event()
        times = []

        def send(*args):
            times.append(time.monotonic())
            if len(times) == 1:
                first_failure.set()
                raise ModelRequestError("limited", status=429, headers={"retry-after": "0.2"})
            return {"content": []}

        with patch.object(model, "send", side_effect=send):
            first = threading.Thread(target=model.call, args=([], "", []))
            first.start()
            self.assertTrue(first_failure.wait(1))
            second = threading.Thread(target=model.call, args=([], "", []))
            second.start()
            first.join(2)
            second.join(2)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(len(times), 3)
        self.assertGreaterEqual(times[1] - times[0], 0.18)

    def test_truncated_tool_call_is_not_executed(self):
        replies = iter([
            {"stop_reason": "max_tokens", "content": [{"type": "tool_use", "id": "t1", "name": "bash", "input": {}}]},
            {"stop_reason": "end_turn", "content": [{"type": "text", "text": "完成"}]},
        ])
        calls = []
        outcome = agent_loop.run_steps(
            [{"role": "user", "content": [{"type": "text", "text": "开始"}]}],
            request=lambda *args: next(replies), system=lambda step: "", tools=[],
            execute=lambda call: calls.append(call), max_steps=5,
        )
        self.assertEqual(outcome.kind, "final")
        self.assertEqual(calls, [])

    def test_summary_overflow_retries_with_shorter_tool_results(self):
        messages = []
        for index in range(12):
            identifier = f"t{index}"
            messages.append({"role": "assistant", "content": [{"type": "tool_use", "id": identifier, "name": "read", "input": {}}]})
            messages.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": identifier, "content": "x" * 8000}]})
        sizes = []

        def request(history, system, tools):
            sizes.append(len(history[0]["content"][0]["text"]))
            if len(sizes) == 1:
                raise ModelRequestError("prompt is too long", status=400, detail="prompt is too long")
            return {"content": [{"type": "text", "text": "任务摘要"}]}

        result = compact.compress(messages, request, compact.Budget(window=2000, max_output=100, effective=1900, source="test"), compact.Estimator(), reactive=True)
        self.assertIsNotNone(result)
        self.assertEqual(len(sizes), 2)
        self.assertLess(sizes[1], sizes[0])
        self.assertEqual(messages[1]["content"][0]["content"], "x" * 8000)


if __name__ == "__main__":
    unittest.main()
