"""Checks the /ws authentication without real calls: Twilio and the bot are stand-ins.

Run from the repo root (no API keys or credits needed):  uv run python -m unittest -v tests.test_ws_auth
"""
import json
import os
import unittest
from types import SimpleNamespace
from unittest import mock

# Fake credentials so importing the server never needs real ones; nothing here hits the network.
os.environ.update(
    TWILIO_ACCOUNT_SID="AC" + "0" * 32,
    TWILIO_AUTH_TOKEN="test",
    TWILIO_PHONE_NUMBER="+15550000000",
    TARGET_PHONE_NUMBER="+15551234567",
)

from fastapi.testclient import TestClient  # noqa: E402
from starlette.websockets import WebSocketDisconnect  # noqa: E402

import src.server as server  # noqa: E402


def twilio_messages(call_sid, params):
    """The two opening messages Twilio Media Streams sends: 'connected', then 'start'."""
    connected = {"event": "connected", "protocol": "Call", "version": "1.0.0"}
    start = {
        "event": "start",
        "sequenceNumber": "1",
        "streamSid": "MZ" + "1" * 32,
        "start": {
            "streamSid": "MZ" + "1" * 32,
            "accountSid": "AC" + "0" * 32,
            "callSid": call_sid,
            "tracks": ["inbound"],
            "customParameters": params,
            "mediaFormat": {"encoding": "audio/x-mulaw", "sampleRate": 8000, "channels": 1},
        },
    }
    return [connected, start]


class WebSocketAuthTests(unittest.TestCase):
    def setUp(self):
        server.pending_calls.clear()
        server.call_count = 0
        server.call_finished_event.clear()
        server.ngrok_url = "example.ngrok-free.app"
        self.bot_calls = []

        async def fake_run_bot(websocket, call_data, scenario):
            self.bot_calls.append((call_data, scenario.id))
            await websocket.close()  # like Twilio hanging up when the call ends

        self.twiml_sent = []

        def fake_create(**kwargs):
            self.twiml_sent.append(kwargs["twiml"])
            return SimpleNamespace(sid="CA" + "a" * 32)

        patches = [
            mock.patch.object(server, "run_bot", fake_run_bot),
            mock.patch.object(server, "TARGET_NUMBER", "+15551234567"),
            mock.patch.object(server, "twilio_client", SimpleNamespace(calls=SimpleNamespace(create=fake_create))),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.client = TestClient(server.app)

    def place_call(self):
        sid = server.make_call("01_scheduling")
        twiml = self.twiml_sent[-1]
        token = twiml.split('name="token" value="')[1].split('"')[0]
        return sid, token

    def connect(self, call_sid, params):
        """Open /ws, send Twilio's opening messages, report whether the server closed on us."""
        with self.client.websocket_connect("/ws") as ws:
            for message in twilio_messages(call_sid, params):
                ws.send_text(json.dumps(message))
            try:
                ws.receive_text()
            except WebSocketDisconnect as closed:
                return closed.code
        return None

    # --- the real call path ---

    def test_twiml_carries_a_fresh_token_each_call(self):
        _, first = self.place_call()
        _, second = self.place_call()
        self.assertGreaterEqual(len(first), 40)
        self.assertNotEqual(first, second)
        self.assertEqual(server.pending_calls[first], "CA" + "a" * 32)

    def test_our_call_with_the_right_token_starts_the_bot(self):
        sid, token = self.place_call()
        self.connect(sid, {"scenario_id": "01_scheduling", "token": token})
        self.assertEqual(len(self.bot_calls), 1)
        self.assertEqual(self.bot_calls[0][1], "01_scheduling")
        self.assertTrue(server.call_finished_event.is_set())
        self.assertNotIn(token, server.pending_calls)  # used up

    def test_stream_that_arrives_before_twilio_returns_the_sid_still_works(self):
        server.pending_calls["early-token"] = None  # make_call hasn't stored the SID yet
        self.connect("CA" + "b" * 32, {"scenario_id": "01_scheduling", "token": "early-token"})
        self.assertEqual(len(self.bot_calls), 1)

    # --- everything else gets turned away ---

    def assert_rejected(self, close_code):
        self.assertEqual(close_code, 1008)
        self.assertEqual(self.bot_calls, [])
        self.assertFalse(server.call_finished_event.is_set())

    def test_no_token_is_rejected(self):
        sid, _ = self.place_call()
        self.assert_rejected(self.connect(sid, {"scenario_id": "01_scheduling"}))

    def test_wrong_token_is_rejected(self):
        sid, _ = self.place_call()
        self.assert_rejected(self.connect(sid, {"scenario_id": "01_scheduling", "token": "guess"}))

    def test_right_token_with_another_call_sid_is_rejected_and_the_real_call_still_works(self):
        sid, token = self.place_call()
        self.assert_rejected(self.connect("CA" + "f" * 32, {"scenario_id": "01_scheduling", "token": token}))
        self.connect(sid, {"scenario_id": "01_scheduling", "token": token})
        self.assertEqual(len(self.bot_calls), 1)

    def test_token_cannot_be_reused(self):
        sid, token = self.place_call()
        self.connect(sid, {"scenario_id": "01_scheduling", "token": token})
        server.call_finished_event.clear()
        close_code = self.connect(sid, {"scenario_id": "01_scheduling", "token": token})
        self.assertEqual(close_code, 1008)
        self.assertEqual(len(self.bot_calls), 1)  # only the first, real connection started the bot
        self.assertFalse(server.call_finished_event.is_set())

    def test_non_twilio_messages_are_rejected(self):
        with self.client.websocket_connect("/ws") as ws:
            ws.send_text(json.dumps({"hello": "world"}))
            ws.send_text(json.dumps({"event": "start"}))
            with self.assertRaises(WebSocketDisconnect) as closed:
                ws.receive_text()
        self.assertEqual(closed.exception.code, 1008)
        self.assertEqual(self.bot_calls, [])
        self.assertFalse(server.call_finished_event.is_set())

    def test_failed_twilio_request_leaves_no_usable_token(self):
        def failing_create(**kwargs):
            self.twiml_sent.append(kwargs["twiml"])
            raise RuntimeError("Twilio said no")

        with mock.patch.object(server, "twilio_client", SimpleNamespace(calls=SimpleNamespace(create=failing_create))):
            with self.assertRaises(RuntimeError):
                server.make_call("01_scheduling")
        self.assertEqual(server.pending_calls, {})


class ServerBindingTest(unittest.TestCase):
    def test_server_only_listens_on_localhost(self):
        with open("run.py", encoding="utf-8") as f:
            source = f.read()
        self.assertIn('host="127.0.0.1"', source)
        self.assertNotIn('host="0.0.0.0"', source)


if __name__ == "__main__":
    unittest.main()
