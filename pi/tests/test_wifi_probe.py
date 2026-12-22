"""Tests for the wifi_probe discovery, JSON output and Sitting P gates."""

from __future__ import annotations

import argparse
import io
import json
import socket
import struct
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from tools.wifi_probe import discover, evaluate_gates, run as run_probe
from wmr_bridge.bridge import Bridge
from wmr_bridge.discovery import DiscoveryResponder
from wmr_bridge.inputs import read_capture
from wmr_bridge.server import BridgeServer

SAMPLES = Path(__file__).resolve().parents[2] / "samples" / "controller_frames.txt"
SAMPLE_DATA = read_capture(SAMPLES)[0][1]
P = 50_000  # 5 ms at 100 ns per tick (200 Hz controller)


def _frame_with_ticks(ticks: int) -> bytes:
    buf = bytearray(SAMPLE_DATA)
    struct.pack_into("<I", buf, 2 + 28, ticks & 0xFFFFFFFF)
    return bytes(buf)


def _summary(**overrides) -> dict:
    summary = {
        "rttMs": {"samples": 10, "min": 1.0, "p50": 8.0, "p95": 9.0, "max": 10.0},
        "hands": [
            {"hand": "LEFT", "records": 100, "lossPct": 0.0},
            {"hand": "RIGHT", "records": 100, "lossPct": 3.0},
        ],
        "gaps": [0, 0],
    }
    summary.update(overrides)
    return summary


class GateTests(unittest.TestCase):
    def test_all_gates_pass_at_the_limits(self) -> None:
        gates = evaluate_gates(_summary())
        self.assertTrue(gates["passed"])
        names = [check["name"] for check in gates["checks"]]
        self.assertEqual(names, ["rtt_p50_ms", "devloss_pct", "devloss_pct", "seq_gaps"])

    def test_rtt_boundary_is_strict(self) -> None:
        self.assertFalse(evaluate_gates(_summary(rttMs={"p50": 15.0}))["passed"])
        self.assertTrue(evaluate_gates(_summary(rttMs={"p50": 14.99}))["passed"])

    def test_missing_rtt_fails(self) -> None:
        gates = evaluate_gates(_summary(rttMs=None))
        self.assertFalse(gates["passed"])
        self.assertEqual(gates["checks"][0]["name"], "rtt_p50_ms")
        self.assertFalse(gates["checks"][0]["passed"])

    def test_per_hand_loss_over_three_percent_fails(self) -> None:
        gates = evaluate_gates(
            _summary(
                hands=[
                    {"hand": "LEFT", "records": 100, "lossPct": 0.0},
                    {"hand": "RIGHT", "records": 100, "lossPct": 3.01},
                ]
            )
        )
        self.assertFalse(gates["passed"])
        failed = [check for check in gates["checks"] if not check["passed"]]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["hand"], "RIGHT")

    def test_any_sequence_gap_fails(self) -> None:
        gates = evaluate_gates(_summary(gaps=[0, 2]))
        self.assertFalse(gates["passed"])
        self.assertFalse(gates["checks"][-1]["passed"])

    def test_hand_with_no_records_fails_despite_zero_loss(self) -> None:
        gates = evaluate_gates(
            _summary(
                hands=[
                    {"hand": "LEFT", "records": 100, "lossPct": 0.0},
                    {"hand": "RIGHT", "records": 0, "lossPct": 0.0},
                ]
            )
        )
        self.assertFalse(gates["passed"])
        failed = [check for check in gates["checks"] if not check["passed"]]
        self.assertEqual([check["hand"] for check in failed], ["RIGHT"])

    def test_zero_records_reports_no_data_not_a_loss_failure(self) -> None:
        gates = evaluate_gates(
            _summary(
                hands=[
                    {"hand": "LEFT", "records": 0, "lossPct": 0.0},
                    {"hand": "RIGHT", "records": 0, "lossPct": 0.0},
                ],
                gaps=[0, 0],
            )
        )
        self.assertEqual(
            gates,
            {"status": "no_data", "passed": None, "records": 0, "checks": []},
        )

    def test_no_hands_reports_no_data(self) -> None:
        gates = evaluate_gates(_summary(hands=[]))
        self.assertEqual(
            gates,
            {"status": "no_data", "passed": None, "records": 0, "checks": []},
        )

    def test_hand_excluded_by_filter_is_not_required(self) -> None:
        gates = evaluate_gates(
            _summary(
                handFilter=["LEFT"],
                hands=[
                    {"hand": "LEFT", "records": 100, "lossPct": 0.0},
                    {"hand": "RIGHT", "records": 0, "lossPct": 0.0},
                ],
            )
        )
        self.assertTrue(gates["passed"])
        self.assertEqual(
            [check["hand"] for check in gates["checks"] if check["name"] == "devloss_pct"],
            ["LEFT"],
        )


class DiscoveryTests(unittest.TestCase):
    async def _responder(self) -> DiscoveryResponder:
        responder = DiscoveryResponder(
            bridge_id="wmr-pi-test",
            name="wmr-pi",
            port=9000,
            hands=["LEFT", "RIGHT"],
            listen_host="127.0.0.1",
            listen_port=0,
            reply_interval_s=0,
        )
        await responder.start()
        return responder

    def test_discover_returns_reply_matched_by_nonce(self) -> None:
        import asyncio

        async def probe() -> dict | None:
            responder = await self._responder()
            try:
                return await asyncio.to_thread(
                    discover, "127.0.0.1", responder.bound_port, timeout=2.0
                )
            finally:
                await responder.close()

        reply = asyncio.run(probe())
        self.assertIsNotNone(reply)
        assert reply is not None
        self.assertEqual(reply["type"], "wmr_bridge")
        self.assertEqual(reply["bridge_id"], "wmr-pi-test")
        self.assertEqual(reply["port"], 9000)
        self.assertNotIn("token", reply)

    def test_discover_times_out_without_a_responder(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        self.assertIsNone(discover("127.0.0.1", port, timeout=0.2))


class JsonOutAndGateRunTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_writes_summary_and_passes_clean_gates(self) -> None:
        bridge = Bridge(batch_max=4, batch_hold_ms=5)
        server = BridgeServer(bridge, host="127.0.0.1", port=0)
        await server.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                json_out = Path(tmp) / "sitting-p.json"
                args = argparse.Namespace(
                    host="127.0.0.1",
                    port=server.port,
                    path="/wmr",
                    stream="batched",
                    token=None,
                    token_file=None,
                    duration=0.35,
                    report_interval=10.0,
                    ping_interval=0.05,
                    discover=False,
                    discovery_port=8765,
                    discovery_timeout=0.1,
                    json_out=str(json_out),
                    assert_gates=True,
                )

                async def feed() -> None:
                    import asyncio

                    await asyncio.sleep(0.05)
                    for slot in range(30):
                        bridge.ingest(0, _frame_with_ticks(slot * P))
                        bridge.ingest(1, _frame_with_ticks(slot * P))
                    await asyncio.sleep(0.05)

                import asyncio

                feeder = asyncio.create_task(feed())
                with redirect_stdout(io.StringIO()):
                    rc = await run_probe(args)
                await feeder

                self.assertEqual(rc, 0)
                written = json.loads(json_out.read_text(encoding="utf-8"))
                self.assertTrue(written["gates"]["passed"])
                self.assertIn("uplink", written)
                self.assertEqual(written["gaps"], [0, 0])
        finally:
            await server.close()

    async def test_run_writes_json_out_and_exits_non_zero_when_the_bridge_closes(self) -> None:
        bridge = Bridge(batch_max=4, batch_hold_ms=5)
        server = BridgeServer(bridge, host="127.0.0.1", port=0)
        await server.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                json_out = Path(tmp) / "disconnected.json"
                args = argparse.Namespace(
                    host="127.0.0.1",
                    port=server.port,
                    path="/wmr",
                    stream="batched",
                    token=None,
                    token_file=None,
                    duration=5.0,
                    report_interval=10.0,
                    ping_interval=0.05,
                    discover=False,
                    discovery_port=8765,
                    discovery_timeout=0.1,
                    json_out=str(json_out),
                    assert_gates=False,
                )

                async def stop() -> None:
                    import asyncio

                    await asyncio.sleep(0.3)
                    await server.close()

                import asyncio

                stopper = asyncio.create_task(stop())
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    rc = await run_probe(args)
                await stopper

                self.assertEqual(rc, 3)
                written = json.loads(json_out.read_text(encoding="utf-8"))
                self.assertIn("WebSocketClosed", written["disconnected"])
                self.assertIn("recordsPerSecond", written)
        finally:
            await server.close()

    async def test_run_with_zero_frames_reports_no_data_and_exits_non_zero(self) -> None:
        bridge = Bridge(batch_max=4, batch_hold_ms=5)
        server = BridgeServer(bridge, host="127.0.0.1", port=0)
        await server.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                json_out = Path(tmp) / "sitting-p-empty.json"
                args = argparse.Namespace(
                    host="127.0.0.1",
                    port=server.port,
                    path="/wmr",
                    stream="batched",
                    token=None,
                    token_file=None,
                    duration=0.35,
                    report_interval=10.0,
                    ping_interval=0.05,
                    discover=False,
                    discovery_port=8765,
                    discovery_timeout=0.1,
                    json_out=str(json_out),
                    assert_gates=True,
                )
                stderr = io.StringIO()
                with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                    rc = await run_probe(args)
                self.assertEqual(rc, 1)
                written = json.loads(json_out.read_text(encoding="utf-8"))
                self.assertEqual(
                    written["gates"],
                    {"status": "no_data", "passed": None, "records": 0, "checks": []},
                )
                self.assertEqual(written["records"], 0)
                self.assertEqual(written["gaps"], [0, 0])
                self.assertEqual(
                    stderr.getvalue().strip(),
                    "no controller data (0 records)",
                )
        finally:
            await server.close()


class ProbeChallengeAuthTests(unittest.IsolatedAsyncioTestCase):
    def _args(self, port: int, **overrides) -> argparse.Namespace:
        values = {
            "host": "127.0.0.1",
            "port": port,
            "path": "/wmr",
            "stream": "batched",
            "token": "k3J9-test-token-not-a-secret",
            "token_file": None,
            "duration": 0.15,
            "report_interval": 10.0,
            "ping_interval": 0.05,
            "discover": False,
            "discovery_port": 8765,
            "discovery_timeout": 0.1,
            "json_out": None,
            "assert_gates": False,
            "allow_legacy_token": False,
        }
        values.update(overrides)
        return argparse.Namespace(**values)

    async def test_probe_authenticates_with_challenge_and_hides_secrets(self) -> None:
        bridge = Bridge(
            token="k3J9-test-token-not-a-secret",
            bridge_id="wmr-pi-0123456789",
            batch_max=4,
            batch_hold_ms=5,
        )
        server = BridgeServer(bridge, host="127.0.0.1", port=0)
        await server.start()
        try:
            stdout = io.StringIO()
            stderr = io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                rc = await run_probe(self._args(server.port))
            self.assertEqual(rc, 0)
            combined = stdout.getvalue() + stderr.getvalue()
            self.assertIn("'version': 2", stdout.getvalue())
            self.assertNotIn("k3J9-test-token-not-a-secret", combined)
            self.assertNotIn("'proof'", combined)
            self.assertNotIn('"proof"', combined)
        finally:
            await server.close()

    async def test_probe_stops_when_server_proof_is_missing_or_wrong(self) -> None:
        import asyncio
        from wmr_bridge import ws as wsmod

        for bad_reply in (
            {"type": "auth_ok"},
            {"type": "auth_ok", "version": 2, "proof": "0" * 64},
        ):
            received: list[dict] = []

            async def fake_server(websocket: wsmod.WebSocket, reply=bad_reply) -> None:
                await websocket.send_json(
                    {
                        "type": "hello",
                        "protocol": 1,
                        "bridge_id": "wmr-pi-0123456789",
                        "authRequired": True,
                        "authMode": "challenge",
                        "authNonce": "11" * 32,
                    }
                )
                received.append(await websocket.recv_json())
                await websocket.send_json(reply)
                try:
                    received.append(await asyncio.wait_for(websocket.recv_json(), 0.2))
                except (asyncio.TimeoutError, wsmod.WebSocketClosed):
                    pass

            server = await wsmod.serve(fake_server, host="127.0.0.1", port=0)
            port = server.sockets[0].getsockname()[1]
            try:
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    rc = await run_probe(self._args(port))
                self.assertEqual(rc, 2)
                self.assertEqual(len(received), 1)
                self.assertEqual(received[0]["version"], 2)
                self.assertNotIn("token", received[0])
            finally:
                server.close()
                await server.wait_closed()

    async def test_probe_refuses_legacy_downgrade_off_loopback_unless_flagged(
        self,
    ) -> None:
        import asyncio
        from unittest import mock
        from wmr_bridge import ws as wsmod

        received: list[dict] = []

        async def legacy_server(websocket: wsmod.WebSocket) -> None:
            await websocket.send_json(
                {
                    "type": "hello",
                    "protocol": 1,
                    "bridge_id": "wmr-pi-0123456789",
                    "authRequired": True,
                }
            )
            try:
                msg = await asyncio.wait_for(websocket.recv_json(), 0.2)
            except (asyncio.TimeoutError, wsmod.WebSocketClosed):
                return
            received.append(msg)
            await websocket.send_json({"type": "auth_ok"})
            sub = await websocket.recv_json()
            received.append(sub)
            await websocket.send_json({"type": "subscribed", "stream": "batched"})
            try:
                while True:
                    req = await websocket.recv_json()
                    if req.get("type") == "status":
                        await websocket.send_json({"type": "status", "dropped": 0})
            except wsmod.WebSocketClosed:
                pass

        server = await wsmod.serve(legacy_server, host="127.0.0.1", port=0)
        port = server.sockets[0].getsockname()[1]
        real_connect = wsmod.connect

        async def connect_local(_host, target_port, path="/wmr", **kwargs):
            return await real_connect("127.0.0.1", target_port, path, **kwargs)

        try:
            stderr = io.StringIO()
            with mock.patch("tools.wifi_probe.wsmod.connect", side_effect=connect_local):
                with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                    rc = await run_probe(self._args(port, host="192.0.2.10"))
            self.assertEqual(rc, 2)
            self.assertIn("--allow-legacy-token", stderr.getvalue())
            self.assertEqual(received, [])

            with mock.patch("tools.wifi_probe.wsmod.connect", side_effect=connect_local):
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    rc = await run_probe(
                        self._args(port, host="192.0.2.10", allow_legacy_token=True)
                    )
            self.assertEqual(rc, 0)
            self.assertEqual(
                received[0], {"type": "auth", "token": "k3J9-test-token-not-a-secret"}
            )
        finally:
            server.close()
            await server.wait_closed()

    def test_allow_legacy_token_flag_parses(self) -> None:
        from tools.wifi_probe import _build_parser

        parser = _build_parser()
        self.assertFalse(parser.parse_args([]).allow_legacy_token)
        self.assertTrue(parser.parse_args(["--allow-legacy-token"]).allow_legacy_token)


if __name__ == "__main__":
    unittest.main()
