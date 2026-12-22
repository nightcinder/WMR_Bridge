"""End-to-end bridge tests: control messages, streams, auth and batching."""

from __future__ import annotations

import asyncio
import json
import time
import unittest
from dataclasses import replace
from pathlib import Path

from wmr_bridge import __version__
from wmr_bridge.bridge import Bridge, Subscriber
from wmr_bridge.decode import BTN_TRACKPAD_TOUCH, ControllerState, decode_frame
from wmr_bridge.inputs import read_capture
from wmr_bridge.protocol import Reassembler, parse_batch, unpack_record
from wmr_bridge.server import BridgeServer
from wmr_bridge import ws as wsmod

SAMPLES = Path(__file__).resolve().parents[2] / "samples" / "controller_frames.txt"
SAMPLE_DATA = read_capture(SAMPLES)[0][1]
WIFI_INFO = {
    "iface": "wlan0",
    "connected": True,
    "freqMhz": 2437,
    "band": "2.4GHz",
    "supports5Ghz": True,
    "contentionWarning": True,
    "warning": (
        "Wi-Fi is connected on 2.4 GHz, which shares the radio with "
        "Bluetooth; prefer a 5 GHz network."
    ),
}
UPLINK_INFO = {"iface": "eth0", "kind": "ethernet", "addresses": ["192.0.2.60"]}


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    token: str | None = None
    batch_max = 9

    async def asyncSetUp(self) -> None:
        self.bridge = Bridge(token=self.token, batch_max=self.batch_max, batch_hold_ms=5)
        self.server = BridgeServer(self.bridge, host="127.0.0.1", port=0)
        await self.server.start()
        self.clients: list[wsmod.WebSocket] = []

    async def asyncTearDown(self) -> None:
        for client in self.clients:
            await client.close()
        await self.server.close()

    async def connect(self, authenticate: bool = True) -> tuple[wsmod.WebSocket, dict]:
        client = await wsmod.connect("127.0.0.1", self.server.port, "/wmr", timeout=5)
        self.clients.append(client)
        hello = await asyncio.wait_for(client.recv_json(), 2)
        if self.token and authenticate:
            await client.send_json({"type": "auth", "token": self.token})
            auth = await asyncio.wait_for(client.recv_json(), 2)
            self.assertEqual(auth["type"], "auth_ok")
        return client, hello

    async def subscribe(self, client: wsmod.WebSocket, stream: str) -> dict:
        await client.send_json({"type": "subscribe", "stream": stream})
        return await asyncio.wait_for(client.recv_json(), 2)

    async def test_hello(self) -> None:
        _client, hello = await self.connect()
        self.assertEqual(hello["type"], "hello")
        self.assertEqual(hello["protocol"], 1)
        self.assertEqual(hello["transport"], "wifi")
        self.assertEqual(hello["streams"], ["raw", "decoded", "batched"])
        self.assertEqual(hello["recordSize"], 56)
        self.assertEqual(hello["handFilter"], ["LEFT", "RIGHT"])
        self.assertFalse(hello["authRequired"])
        self.assertNotIn("authMode", hello)
        self.assertNotIn("authNonce", hello)

    async def test_raw_stream_reassembles(self) -> None:
        client, _ = await self.connect()
        reply = await self.subscribe(client, "raw")
        self.assertEqual(reply["type"], "subscribed")
        self.bridge.ingest(0, SAMPLE_DATA)
        packet = await asyncio.wait_for(client.recv_binary(), 2)
        reassembler = Reassembler()
        frame = reassembler.push(packet)
        self.assertIsNotNone(frame)
        self.assertEqual(frame.hand, 0)
        self.assertEqual(frame.sequence, 1)
        self.assertEqual(frame.data, SAMPLE_DATA)

    async def test_decoded_stream(self) -> None:
        client, _ = await self.connect()
        await self.subscribe(client, "decoded")
        self.bridge.ingest(1, SAMPLE_DATA, rx_time_us=777)
        record = await asyncio.wait_for(client.recv_binary(), 2)
        self.assertEqual(len(record), 56)
        parsed = unpack_record(record)
        self.assertEqual(parsed.hand, 1)
        self.assertEqual(parsed.sequence, 1)
        self.assertEqual(parsed.rx_time_us, 777)
        self.assertEqual(parsed.flags, 0)
        self.assertEqual(parsed.buttons, SAMPLE_DATA[2])

    async def test_batched_stream_flushes_on_timer(self) -> None:
        client, _ = await self.connect()
        await self.subscribe(client, "batched")
        for _ in range(3):
            self.bridge.ingest(0, SAMPLE_DATA)
        packet = await asyncio.wait_for(client.recv_binary(), 2)
        records = parse_batch(packet)
        self.assertEqual(len(records), 3)
        self.assertEqual([unpack_record(record).sequence for record in records], [1, 2, 3])

    async def test_batched_stream_flushes_when_full(self) -> None:
        await self.server.close()
        self.bridge = Bridge(batch_max=2, batch_hold_ms=1000)
        self.server = BridgeServer(self.bridge, host="127.0.0.1", port=0)
        await self.server.start()
        client, _ = await self.connect()
        await self.subscribe(client, "batched")
        self.bridge.ingest(0, SAMPLE_DATA)
        self.bridge.ingest(0, SAMPLE_DATA)
        packet = await asyncio.wait_for(client.recv_binary(), 2)
        self.assertEqual(len(parse_batch(packet)), 2)

    async def test_streams_are_exclusive(self) -> None:
        client, _ = await self.connect()
        await self.subscribe(client, "raw")
        await client.send_json({"type": "subscribe", "stream": "decoded"})
        reply = await asyncio.wait_for(client.recv_json(), 2)
        self.assertEqual(reply, {"type": "error", "code": "stream_active"})
        # Subscribing to the same stream again is idempotent.
        self.assertEqual((await self.subscribe(client, "raw"))["type"], "subscribed")
        await client.send_json({"type": "unsubscribe"})
        self.assertEqual((await asyncio.wait_for(client.recv_json(), 2))["type"], "unsubscribed")
        self.assertEqual((await self.subscribe(client, "decoded"))["type"], "subscribed")

    async def test_unsubscribe_drops_payloads_queued_for_the_old_stream(self) -> None:
        class BlockingSocket:
            closed = False

            def __init__(self) -> None:
                self.gate = asyncio.Event()

            async def send_json(self, _value: dict) -> None:
                pass

            async def send_binary(self, _payload: bytes) -> None:
                await self.gate.wait()

        bridge = Bridge()
        socket = BlockingSocket()
        subscriber = Subscriber(bridge, socket)  # type: ignore[arg-type]
        subscriber.stream = "decoded"
        try:
            for _ in range(3):
                subscriber._enqueue(b"old-stream payload")
            await asyncio.sleep(0)  # the sender takes one and blocks in send_binary
            self.assertEqual(subscriber._queue.qsize(), 2)
            subscriber.reset_stream()
            self.assertEqual(subscriber._queue.qsize(), 0)
        finally:
            socket.gate.set()
            subscriber.close()
            await asyncio.sleep(0)

    async def test_status_and_ping(self) -> None:
        client, _ = await self.connect()
        self.bridge.ingest(0, SAMPLE_DATA)
        await client.send_json({"type": "status"})
        status = await asyncio.wait_for(client.recv_json(), 2)
        self.assertEqual(status["type"], "status")
        self.assertEqual(status["version"], __version__)
        self.assertEqual(status["handFilter"], ["LEFT", "RIGHT"])
        self.assertEqual(status["hands"][0]["reports"], 1)
        self.assertEqual(status["hands"][0]["sequence"], 1)
        self.assertEqual(status["hands"][1]["reports"], 0)
        await client.send_json({"type": "ping", "id": 7, "t": 1234})
        pong = await asyncio.wait_for(client.recv_json(), 2)
        self.assertEqual(pong["type"], "pong")
        self.assertEqual((pong["id"], pong["t"]), (7, 1234))
        self.assertIsInstance(pong["serverTimeUs"], int)

    async def test_reports_reset_when_a_hand_reconnects(self) -> None:
        self.bridge.set_hand_connected(0, True, "AA:BB:CC:DD:EE:00")
        self.bridge.ingest(0, SAMPLE_DATA)
        self.bridge.ingest(0, SAMPLE_DATA)
        self.assertEqual(self.bridge.hands[0].reports, 2)

        self.bridge.set_hand_connected(0, False)
        self.assertEqual(self.bridge.hands[0].reports, 2)
        self.bridge.set_hand_connected(0, True, "AA:BB:CC:DD:EE:00")
        self.assertEqual(self.bridge.hands[0].reports, 0)
        self.assertEqual(self.bridge.hands[0].address, "AA:BB:CC:DD:EE:00")

        self.bridge.ingest(0, SAMPLE_DATA)
        self.assertEqual(self.bridge.hands[0].reports, 1)

    async def test_multiple_clients_get_the_same_frames(self) -> None:
        first, _ = await self.connect()
        second, _ = await self.connect()
        await self.subscribe(first, "decoded")
        await self.subscribe(second, "batched")
        self.bridge.ingest(1, SAMPLE_DATA)
        first_record = unpack_record(await asyncio.wait_for(first.recv_binary(), 2))
        second_batch = parse_batch(await asyncio.wait_for(second.recv_binary(), 2))
        self.assertEqual(first_record.sequence, 1)
        self.assertEqual(unpack_record(second_batch[0]).sequence, 1)

    async def test_binary_from_client_is_rejected(self) -> None:
        client, _ = await self.connect()
        await client.send_binary(b"nope")
        reply = await asyncio.wait_for(client.recv_json(), 2)
        self.assertEqual(reply, {"type": "error", "code": "binary_not_accepted"})

    async def test_bad_json(self) -> None:
        client, _ = await self.connect()
        await client.send_text("{not json")
        reply = await asyncio.wait_for(client.recv_json(), 2)
        self.assertEqual(reply, {"type": "error", "code": "bad_json"})

    async def test_unknown_message(self) -> None:
        client, _ = await self.connect()
        await client.send_json({"type": "nonsense"})
        reply = await asyncio.wait_for(client.recv_json(), 2)
        self.assertEqual(reply, {"type": "error", "code": "unknown_type"})

    async def test_sequence_advances_without_subscribers(self) -> None:
        self.bridge.ingest(0, SAMPLE_DATA)
        self.bridge.ingest(0, SAMPLE_DATA)
        self.assertEqual(self.bridge.sequence, [2, 0])
        client, _ = await self.connect()
        await self.subscribe(client, "decoded")
        self.bridge.ingest(0, SAMPLE_DATA)
        record = unpack_record(await asyncio.wait_for(client.recv_binary(), 2))
        self.assertEqual(record.sequence, 3)

    async def test_sink_receives_frames_without_a_tcp_subscriber(self) -> None:
        class RecordingSink:
            needs_decoded = True
            wants_frames = True

            def __init__(self) -> None:
                self.items: list[tuple] = []

            def deliver(self, frame, record) -> None:
                self.items.append((frame, record))

        sink = RecordingSink()
        self.bridge.add_sink(sink)  # type: ignore[arg-type]
        try:
            self.bridge.ingest(0, SAMPLE_DATA, rx_time_us=99)
        finally:
            self.bridge.remove_sink(sink)  # type: ignore[arg-type]
        self.assertEqual(len(sink.items), 1)
        frame, record = sink.items[0]
        self.assertEqual(frame.hand, 0)
        self.assertIsNotNone(record)
        self.assertEqual(record.rx_time_us, 99)
        self.assertEqual(self.bridge.status()["clients"], 0)

    async def test_server_close_closes_active_clients(self) -> None:
        client, _ = await self.connect()
        await self.server.close()
        with self.assertRaises(wsmod.WebSocketClosed):
            await asyncio.wait_for(client.recv(), 2)

    async def test_per_hand_dropped_counts_queue_rejections(self) -> None:
        class FullQueue:
            def put_nowait(self, _payload: bytes) -> None:
                raise asyncio.QueueFull

            def get_nowait(self) -> bytes:
                raise asyncio.QueueEmpty

            async def get(self) -> bytes:
                await asyncio.Event().wait()
                raise AssertionError("unreachable")

        bridge = Bridge(queue_size=1)
        subscriber = Subscriber(bridge, object())  # type: ignore[arg-type]
        subscriber.stream = "decoded"
        subscriber._queue = FullQueue()  # type: ignore[assignment]
        bridge.subscribers.add(subscriber)
        try:
            bridge.ingest(0, SAMPLE_DATA)
            bridge.ingest(0, SAMPLE_DATA)
        finally:
            subscriber.close()
        self.assertEqual(bridge.hands[0].dropped, 2)
        self.assertEqual(bridge.hands[0].delivered, 0)
        self.assertEqual(bridge.stats_dropped, 2)


class AuthBridgeTests(BridgeTests):
    token = "s3cret"

    async def test_hello(self) -> None:
        _client, hello = await self.connect()
        self.assertTrue(hello["authRequired"])

    async def test_hello_announces_auth(self) -> None:
        _client, hello = await self.connect()
        self.assertTrue(hello["authRequired"])

    async def test_wrong_token_closes(self) -> None:
        client, _ = await self.connect(authenticate=False)
        await client.send_json({"type": "auth", "token": "wrong"})
        reply = await asyncio.wait_for(client.recv_json(), 2)
        self.assertEqual(reply, {"type": "error", "code": "auth_failed"})
        with self.assertRaises(wsmod.WebSocketClosed):
            await asyncio.wait_for(client.recv(), 2)

    async def test_non_ascii_token_is_auth_failed(self) -> None:
        client, _ = await self.connect(authenticate=False)
        await client.send_json({"type": "auth", "token": "pässwörd"})
        reply = await asyncio.wait_for(client.recv_json(), 2)
        self.assertEqual(reply, {"type": "error", "code": "auth_failed"})
        with self.assertRaises(wsmod.WebSocketClosed):
            await asyncio.wait_for(client.recv(), 2)

    async def test_control_before_auth_is_refused(self) -> None:
        client, _ = await self.connect(authenticate=False)
        await client.send_json({"type": "subscribe", "stream": "raw"})
        reply = await asyncio.wait_for(client.recv_json(), 2)
        self.assertEqual(reply, {"type": "error", "code": "auth_failed"})
        with self.assertRaises(wsmod.WebSocketClosed):
            await asyncio.wait_for(client.recv(), 2)

    # The inherited tests authenticate through the helper; disable the ones
    # whose unauthenticated handshake is covered above.
    test_binary_from_client_is_rejected = None  # type: ignore[assignment]
    test_bad_json = None  # type: ignore[assignment]
    test_unknown_message = None  # type: ignore[assignment]
    test_server_close_closes_active_clients = None  # type: ignore[assignment]
    test_per_hand_dropped_counts_queue_rejections = None  # type: ignore[assignment]


class _StalledWriter:
    """A transport whose peer stopped reading: ``drain()`` never returns."""

    def __init__(self) -> None:
        self.closed = False
        self.written = b""

    def write(self, data: bytes) -> None:
        self.written += data

    async def drain(self) -> None:
        await asyncio.Event().wait()

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        pass

    def get_extra_info(self, _name: str) -> None:
        return None


class _IdleReader:
    async def readexactly(self, _count: int) -> bytes:
        raise AssertionError("the sender must not read")


class SubscriberTeardownTests(unittest.IsolatedAsyncioTestCase):
    """The five WebSocket teardown transitions and their failure paths."""

    async def start_server(self, **kwargs) -> tuple[Bridge, BridgeServer, int]:
        bridge = Bridge(batch_max=4, batch_hold_ms=5, **kwargs)
        server = BridgeServer(bridge, host="127.0.0.1", port=0)
        await server.start()
        self.addAsyncCleanup(server.close)
        return bridge, server, server.port

    async def connect(self, port: int) -> wsmod.WebSocket:
        client = await wsmod.connect("127.0.0.1", port, "/wmr", timeout=5)
        self.addAsyncCleanup(client.close)
        hello = await asyncio.wait_for(client.recv_json(), 2)
        self.assertEqual(hello["type"], "hello")
        return client

    async def wait_for(self, predicate, timeout: float = 2.0) -> None:
        deadline = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() >= deadline:
                self.fail("condition was not reached before the deadline")
            await asyncio.sleep(0.01)

    def stalled_subscriber(self, bridge: Bridge) -> tuple[Subscriber, wsmod.WebSocket, _StalledWriter]:
        writer = _StalledWriter()
        socket = wsmod.WebSocket(
            _IdleReader(),  # type: ignore[arg-type]
            writer,  # type: ignore[arg-type]
            is_client=False,
            write_timeout=0.02,
        )
        subscriber = Subscriber(bridge, socket)
        bridge.subscribers.add(subscriber)
        return subscriber, socket, writer

    async def test_active_to_pong_keeps_the_subscriber(self) -> None:
        bridge, _server, port = await self.start_server(
            ping_interval_s=0.02, pong_timeout_s=0.3
        )
        client = await self.connect(port)
        await client.send_json({"type": "subscribe", "stream": "decoded"})
        self.assertEqual((await asyncio.wait_for(client.recv_json(), 2))["type"], "subscribed")
        subscriber = next(iter(bridge.subscribers))
        first_pong = subscriber.websocket.last_pong_s

        async def feed() -> None:
            for _ in range(10):
                bridge.ingest(0, SAMPLE_DATA)
                await asyncio.sleep(0.03)

        feeder = asyncio.create_task(feed())
        for _ in range(10):
            self.assertEqual(len(await asyncio.wait_for(client.recv_binary(), 2)), 56)
        await feeder

        self.assertIn(subscriber, bridge.subscribers)
        self.assertFalse(subscriber.closed)
        self.assertEqual(subscriber.dropped, 0)
        self.assertGreater(subscriber.websocket.last_pong_s, first_pong)

    async def test_drain_timeout_detaches_the_subscriber(self) -> None:
        bridge = Bridge(queue_size=4, ping_interval_s=0)
        subscriber, socket, writer = self.stalled_subscriber(bridge)
        subscriber._enqueue(b"frame")

        await asyncio.wait_for(subscriber._sender, 2)

        self.assertTrue(subscriber.closed)
        self.assertTrue(socket.closed)
        self.assertTrue(writer.closed)
        self.assertNotIn(subscriber, bridge.subscribers)

    async def test_pong_timeout_detaches_a_client_that_stops_reading(self) -> None:
        bridge, _server, port = await self.start_server(
            ping_interval_s=0.02, pong_timeout_s=0.05
        )
        client = await self.connect(port)
        subscriber = next(iter(bridge.subscribers))

        await self.wait_for(lambda: not bridge.subscribers)

        self.assertTrue(subscriber.closed)
        with self.assertRaises(wsmod.WebSocketClosed):
            while True:
                await asyncio.wait_for(client.recv(), 2)

    async def test_peer_close_detaches_the_subscriber(self) -> None:
        bridge, _server, port = await self.start_server()
        client = await self.connect(port)
        subscriber = next(iter(bridge.subscribers))

        await client.close()
        await self.wait_for(lambda: not bridge.subscribers)

        self.assertTrue(subscriber.closed)

    async def test_cancel_during_a_stalled_send_detaches_cleanly(self) -> None:
        bridge = Bridge(queue_size=4, ping_interval_s=0)
        subscriber, _socket, _writer = self.stalled_subscriber(bridge)
        subscriber._enqueue(b"frame")
        await asyncio.sleep(0.01)

        subscriber._sender.cancel()
        await asyncio.gather(subscriber._sender, return_exceptions=True)

        self.assertTrue(subscriber.closed)
        self.assertNotIn(subscriber, bridge.subscribers)

    async def test_close_oserror_still_detaches_the_subscriber(self) -> None:
        class FailingCloseSocket:
            closed = False

            async def send_json(self, _value: dict) -> None:
                pass

            async def send_binary(self, _payload: bytes) -> None:
                raise ConnectionError("broken pipe")

            async def close(self, _code: int = 1000, _reason: str = "") -> None:
                self.closed = True
                raise OSError("socket already gone")

        bridge = Bridge(ping_interval_s=0)
        socket = FailingCloseSocket()
        subscriber = Subscriber(bridge, socket)  # type: ignore[arg-type]
        bridge.subscribers.add(subscriber)
        subscriber._enqueue(b"frame")

        await asyncio.wait_for(subscriber._sender, 2)

        self.assertTrue(subscriber.closed)
        self.assertTrue(socket.closed)
        self.assertNotIn(subscriber, bridge.subscribers)


class HandFilterPayloadTests(unittest.TestCase):
    def test_both_hands_are_reported_by_default(self) -> None:
        bridge = Bridge()
        self.assertEqual(bridge.hello()["handFilter"], ["LEFT", "RIGHT"])
        status = bridge.status()
        self.assertEqual(status["handFilter"], ["LEFT", "RIGHT"])
        self.assertEqual(status["version"], __version__)

    def test_single_hand_filter_reaches_hello_and_status(self) -> None:
        for hand, expected in ((0, ["LEFT"]), (1, ["RIGHT"])):
            bridge = Bridge(allowed_hands=(hand,))
            self.assertEqual(bridge.hello()["handFilter"], expected)
            self.assertEqual(bridge.status()["handFilter"], expected)
            other = 1 - hand
            self.assertIsNone(bridge.ingest(other, SAMPLE_DATA))
            self.assertEqual(bridge.sequence[other], 0)
            self.assertIsNotNone(bridge.ingest(hand, SAMPLE_DATA))
            self.assertEqual(bridge.sequence[hand], 1)

    def test_invalid_hand_filter_is_rejected(self) -> None:
        for bad in ((), (2,), (-1,), (0, 2)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                Bridge(allowed_hands=bad)


class ActivityDetectionTests(unittest.TestCase):
    BASE: ControllerState = decode_frame(SAMPLE_DATA)  # type: ignore[assignment]

    def state(self, **changes: object) -> ControllerState:
        return replace(self.BASE, **changes)

    def make_bridge(self, reference: ControllerState | None = None) -> Bridge:
        bridge = Bridge()
        bridge.set_hand_connected(0, True, "AA:BB:CC:DD:EE:00")
        bridge.ingest(
            0,
            SAMPLE_DATA,
            rx_time_us=1_000,
            state=reference if reference is not None else self.state(),
        )
        return bridge

    def report(self, bridge: Bridge, state: ControllerState, now_us: int = 2_000) -> bool:
        bridge.ingest(0, SAMPLE_DATA, rx_time_us=now_us, state=state)
        return bridge.hands[0].last_report_active

    def test_stationary_off_centre_pose_is_idle(self) -> None:
        still = self.state(
            buttons=BTN_TRACKPAD_TOUCH,
            trigger=0.078,
            thumbstick_x=-0.064,
            thumbstick_y=0.148,
            gyro=(0.09, -0.07, 0.05),
        )
        bridge = self.make_bridge(still)

        self.assertFalse(self.report(bridge, still))

    def test_button_transition_counts_as_activity(self) -> None:
        bridge = self.make_bridge()

        self.assertFalse(self.report(bridge, self.state()))
        self.assertTrue(self.report(bridge, self.state(buttons=BTN_TRACKPAD_TOUCH)))
        self.assertTrue(self.report(bridge, self.state(buttons=0x01)))

    def test_trigger_delta_counts_as_activity(self) -> None:
        bridge = self.make_bridge()

        self.assertFalse(self.report(bridge, self.state(trigger=0.05)))
        self.assertTrue(self.report(bridge, self.state(trigger=0.051)))

    def test_stick_delta_counts_as_activity(self) -> None:
        probe = self.make_bridge(self.state(thumbstick_x=-0.064, thumbstick_y=0.148))
        self.assertFalse(
            self.report(probe, self.state(thumbstick_x=0.026, thumbstick_y=0.148))
        )

        probe = self.make_bridge(self.state(thumbstick_x=-0.064, thumbstick_y=0.148))
        self.assertTrue(
            self.report(probe, self.state(thumbstick_x=0.046, thumbstick_y=0.148))
        )

        probe = self.make_bridge(self.state(thumbstick_x=-0.064, thumbstick_y=0.148))
        self.assertTrue(
            self.report(probe, self.state(thumbstick_x=-0.064, thumbstick_y=0.258))
        )

    def test_gyro_axis_delta_counts_as_activity(self) -> None:
        probe = self.make_bridge(self.state(gyro=(0.0, 0.0, 0.0)))
        self.assertFalse(self.report(probe, self.state(gyro=(0.08, 0.0, 0.0))))

        probe = self.make_bridge(self.state(gyro=(0.0, 0.0, 0.0)))
        self.assertTrue(self.report(probe, self.state(gyro=(0.09, 0.0, 0.0))))

    def test_gyro_sum_delta_counts_as_activity(self) -> None:
        probe = self.make_bridge(self.state(gyro=(0.0, 0.0, 0.0)))
        self.assertFalse(self.report(probe, self.state(gyro=(0.06, 0.06, 0.03))))

        probe = self.make_bridge(self.state(gyro=(0.0, 0.0, 0.0)))
        self.assertTrue(self.report(probe, self.state(gyro=(0.06, 0.06, 0.06))))

    def test_activity_moves_the_reference_forward(self) -> None:
        bridge = self.make_bridge()
        moved = self.state(buttons=0x01)

        self.assertTrue(self.report(bridge, moved))
        self.assertFalse(self.report(bridge, moved))

    def test_connect_and_disconnect_reset_the_reference(self) -> None:
        bridge = self.make_bridge()
        bridge.set_hand_connected(0, False)
        bridge.set_hand_connected(0, True, "AA:BB:CC:DD:EE:00")

        self.assertFalse(self.report(bridge, self.state(buttons=0x01)))

    def test_status_exposes_idle_sleep(self) -> None:
        bridge = Bridge()
        bridge.hands[0].idle_sleeping = True

        self.assertTrue(bridge.status()["hands"][0]["idleSleep"])


class WifiPayloadTests(unittest.TestCase):
    def test_wifi_snapshot_reaches_hello_and_status(self) -> None:
        bridge = Bridge(wifi=WIFI_INFO)
        self.assertEqual(bridge.hello()["wifi"], WIFI_INFO)
        self.assertEqual(bridge.status()["wifi"], WIFI_INFO)

    def test_wifi_is_omitted_when_not_inspected(self) -> None:
        bridge = Bridge()
        self.assertNotIn("wifi", bridge.hello())
        self.assertNotIn("wifi", bridge.status())


class UplinkPayloadTests(unittest.TestCase):
    def test_eth0_uplink_reaches_hello_and_status(self) -> None:
        bridge = Bridge(wifi=WIFI_INFO, uplink=UPLINK_INFO)

        hello = bridge.hello()

        self.assertEqual(hello["uplink"], UPLINK_INFO)
        self.assertEqual(hello["wifi"], WIFI_INFO)
        self.assertEqual(hello["transport"], "ethernet")
        self.assertEqual(bridge.status()["uplink"], UPLINK_INFO)

    def test_wifi_uplink_keeps_the_wifi_transport(self) -> None:
        bridge = Bridge(uplink={"iface": "wlan0", "kind": "wifi", "addresses": []})

        self.assertEqual(bridge.hello()["transport"], "wifi")

    def test_uplink_is_omitted_when_not_inspected(self) -> None:
        bridge = Bridge()

        self.assertNotIn("uplink", bridge.hello())
        self.assertNotIn("uplink", bridge.status())

    def test_refresh_network_updates_the_snapshot(self) -> None:
        snapshots = [
            (WIFI_INFO, {"iface": "wlan0", "kind": "wifi", "addresses": []}),
            (WIFI_INFO, UPLINK_INFO),
        ]
        bridge = Bridge(network=lambda: snapshots.pop(0), network_refresh_s=0)

        async def refresh_between_hellos():
            await bridge.refresh_network()
            first = bridge.hello()
            await bridge.refresh_network()
            return first, bridge.hello()

        first, refreshed = asyncio.run(refresh_between_hellos())
        self.assertEqual(first["transport"], "wifi")
        self.assertEqual(refreshed["transport"], "ethernet")
        self.assertEqual(refreshed["uplink"], UPLINK_INFO)

    def test_hello_does_not_probe_the_network_synchronously(self) -> None:
        calls: list[int] = []

        def probe():
            calls.append(1)
            return WIFI_INFO, UPLINK_INFO

        bridge = Bridge(network=probe)

        bridge.hello()

        self.assertEqual(calls, [])

    def test_refresh_network_is_throttled(self) -> None:
        calls: list[int] = []

        def probe():
            calls.append(1)
            return WIFI_INFO, UPLINK_INFO

        bridge = Bridge(network=probe, network_refresh_s=60)

        async def refresh_twice():
            await bridge.refresh_network()
            await bridge.refresh_network()

        asyncio.run(refresh_twice())
        self.assertEqual(len(calls), 1)
        self.assertEqual(bridge.uplink, UPLINK_INFO)


VECTOR_TOKEN = "k3J9-test-token-not-a-secret"
VECTOR_BRIDGE_ID = "wmr-pi-0123456789"
VECTOR_SERVER_NONCE = "00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff"
VECTOR_CLIENT_NONCE = "ffeeddccbbaa99887766554433221100ffeeddccbbaa99887766554433221100"
VECTOR_CLIENT_PROOF = "08de35acbd4fa76c6159c216a9e8914739e3d909f82a77995602545361ae4b31"
VECTOR_SERVER_PROOF = "08bbf78ffef7f77fb2e7ac1d86cf35db0d473f77644c5b3f7f24dce637d0a90f"


def _is_lower_hex_64(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(ch in "0123456789abcdef" for ch in value)
    )


def _client_proof(token: str, bridge_id: str, server_nonce: str, client_nonce: str) -> str:
    import hashlib
    import hmac

    msg = f"WMR-AUTH-V1 client\n{bridge_id}\n{server_nonce}\n{client_nonce}".encode("utf-8")
    return hmac.new(token.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def _server_proof(token: str, bridge_id: str, server_nonce: str, client_nonce: str) -> str:
    import hashlib
    import hmac

    msg = f"WMR-AUTH-V1 server\n{bridge_id}\n{client_nonce}\n{server_nonce}".encode("utf-8")
    return hmac.new(token.encode("utf-8"), msg, hashlib.sha256).hexdigest()


class _FakePeerSocket:
    """In-memory WebSocket double with a configurable peer address."""

    def __init__(self, peer: object, incoming: list[tuple[int, bytes]]) -> None:
        self.peer = peer
        self.closed = False
        self.sent_json: list[dict] = []
        self.close_calls: list[tuple[int, str]] = []
        self._incoming = list(incoming)

    async def send_json(self, value: dict) -> None:
        self.sent_json.append(value)

    async def send_binary(self, _payload: bytes) -> None:
        pass

    async def recv(self) -> tuple[int, bytes]:
        if not self._incoming:
            raise wsmod.WebSocketClosed(wsmod.CLOSE_GOING_AWAY, "eof")
        return self._incoming.pop(0)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = True
        self.close_calls.append((code, reason))


class ChallengeAuthBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def _start(self, **kwargs) -> tuple[Bridge, BridgeServer]:
        kwargs.setdefault("token", VECTOR_TOKEN)
        kwargs.setdefault("bridge_id", VECTOR_BRIDGE_ID)
        bridge = Bridge(**kwargs)
        server = BridgeServer(bridge, host="127.0.0.1", port=0)
        await server.start()
        self.addAsyncCleanup(server.close)
        return bridge, server

    async def _connect(self, server: BridgeServer) -> tuple[wsmod.WebSocket, dict]:
        client = await wsmod.connect("127.0.0.1", server.port, "/wmr", timeout=5)
        self.addAsyncCleanup(client.close)
        hello = await asyncio.wait_for(client.recv_json(), 2)
        return client, hello

    async def _expect_auth_failed(self, client: wsmod.WebSocket) -> None:
        reply = await asyncio.wait_for(client.recv_json(), 2)
        self.assertEqual(reply, {"type": "error", "code": "auth_failed"})
        with self.assertRaises(wsmod.WebSocketClosed) as closed:
            await asyncio.wait_for(client.recv(), 2)
        self.assertEqual(closed.exception.code, 4401)

    async def test_shared_vector_end_to_end(self) -> None:
        from unittest import mock

        _bridge, server = await self._start()
        with mock.patch("wmr_bridge.bridge.secrets.token_hex", return_value=VECTOR_SERVER_NONCE):
            client, hello = await self._connect(server)
        self.assertEqual(hello["protocol"], 1)
        self.assertEqual(hello["authMode"], "challenge")
        self.assertEqual(hello["authNonce"], VECTOR_SERVER_NONCE)
        await client.send_json(
            {
                "type": "auth",
                "version": 2,
                "bridge_id": VECTOR_BRIDGE_ID,
                "clientNonce": VECTOR_CLIENT_NONCE,
                "proof": VECTOR_CLIENT_PROOF,
            }
        )
        reply = await asyncio.wait_for(client.recv_json(), 2)
        self.assertEqual(
            reply,
            {
                "type": "auth_ok",
                "version": 2,
                "proof": VECTOR_SERVER_PROOF,
            },
        )
        await client.send_json({"type": "ping", "id": 1})
        pong = await asyncio.wait_for(client.recv_json(), 2)
        self.assertEqual(pong["type"], "pong")

    async def test_two_connections_get_different_nonces_and_later_hello_has_no_nonce(
        self,
    ) -> None:
        _bridge, server = await self._start()
        c1, h1 = await self._connect(server)
        c2, h2 = await self._connect(server)
        self.assertEqual(h1["protocol"], 1)
        self.assertEqual(h1["authMode"], "challenge")
        self.assertEqual(h2["authMode"], "challenge")
        self.assertTrue(_is_lower_hex_64(h1.get("authNonce")))
        self.assertTrue(_is_lower_hex_64(h2.get("authNonce")))
        self.assertNotEqual(h1["authNonce"], h2["authNonce"])

        proof = _client_proof(
            VECTOR_TOKEN, VECTOR_BRIDGE_ID, h1["authNonce"], VECTOR_CLIENT_NONCE
        )
        await c1.send_json(
            {
                "type": "auth",
                "version": 2,
                "bridge_id": VECTOR_BRIDGE_ID,
                "clientNonce": VECTOR_CLIENT_NONCE,
                "proof": proof,
            }
        )
        reply = await asyncio.wait_for(c1.recv_json(), 2)
        self.assertEqual(reply["type"], "auth_ok")
        self.assertEqual(
            reply["proof"],
            _server_proof(
                VECTOR_TOKEN, VECTOR_BRIDGE_ID, h1["authNonce"], VECTOR_CLIENT_NONCE
            ),
        )
        await c1.send_json({"type": "hello"})
        later_hello = await asyncio.wait_for(c1.recv_json(), 2)
        self.assertEqual(later_hello["protocol"], 1)
        self.assertEqual(later_hello["authMode"], "challenge")
        self.assertNotIn("authNonce", later_hello)

    async def test_tokenless_bridge_never_sends_auth_mode_or_nonce(self) -> None:
        bridge = Bridge(token=None, bridge_id=VECTOR_BRIDGE_ID)
        server = BridgeServer(bridge, host="127.0.0.1", port=0)
        await server.start()
        self.addAsyncCleanup(server.close)
        client, hello = await self._connect(server)
        self.assertFalse(hello["authRequired"])
        self.assertNotIn("authMode", hello)
        self.assertNotIn("authNonce", hello)
        await client.send_json({"type": "hello"})
        later = await asyncio.wait_for(client.recv_json(), 2)
        self.assertNotIn("authMode", later)
        self.assertNotIn("authNonce", later)

    async def test_proof_replayed_on_second_connection_fails(self) -> None:
        _bridge, server = await self._start()
        c1, h1 = await self._connect(server)
        auth_msg = {
            "type": "auth",
            "version": 2,
            "bridge_id": VECTOR_BRIDGE_ID,
            "clientNonce": VECTOR_CLIENT_NONCE,
            "proof": _client_proof(
                VECTOR_TOKEN, VECTOR_BRIDGE_ID, h1["authNonce"], VECTOR_CLIENT_NONCE
            ),
        }
        await c1.send_json(auth_msg)
        self.assertEqual((await asyncio.wait_for(c1.recv_json(), 2))["type"], "auth_ok")

        c2, _h2 = await self._connect(server)
        await c2.send_json(auth_msg)
        await self._expect_auth_failed(c2)

    async def test_server_proof_reflected_as_client_proof_fails(self) -> None:
        _bridge, server = await self._start()
        client, hello = await self._connect(server)
        reflected = _server_proof(
            VECTOR_TOKEN, VECTOR_BRIDGE_ID, hello["authNonce"], VECTOR_CLIENT_NONCE
        )
        await client.send_json(
            {
                "type": "auth",
                "version": 2,
                "bridge_id": VECTOR_BRIDGE_ID,
                "clientNonce": VECTOR_CLIENT_NONCE,
                "proof": reflected,
            }
        )
        await self._expect_auth_failed(client)

    async def test_proof_for_another_bridge_id_fails(self) -> None:
        _bridge, server = await self._start()
        other_id = "wmr-pi-other99999"
        for sent_bridge_id in (other_id, VECTOR_BRIDGE_ID):
            client, hello = await self._connect(server)
            proof = _client_proof(
                VECTOR_TOKEN, other_id, hello["authNonce"], VECTOR_CLIENT_NONCE
            )
            await client.send_json(
                {
                    "type": "auth",
                    "version": 2,
                    "bridge_id": sent_bridge_id,
                    "clientNonce": VECTOR_CLIENT_NONCE,
                    "proof": proof,
                }
            )
            await self._expect_auth_failed(client)

    async def test_malformed_and_mixed_auth_messages_fail_with_4401(self) -> None:
        _bridge, server = await self._start(auth_max_failures=100)
        cases = [
            {"type": "auth", "version": 1, "bridge_id": VECTOR_BRIDGE_ID, "clientNonce": VECTOR_CLIENT_NONCE, "proof": VECTOR_CLIENT_PROOF},
            {"type": "auth", "version": 3, "bridge_id": VECTOR_BRIDGE_ID, "clientNonce": VECTOR_CLIENT_NONCE, "proof": VECTOR_CLIENT_PROOF},
            {"type": "auth", "version": "2", "bridge_id": VECTOR_BRIDGE_ID, "clientNonce": VECTOR_CLIENT_NONCE, "proof": VECTOR_CLIENT_PROOF},
            {"type": "auth", "version": 2.0, "bridge_id": VECTOR_BRIDGE_ID, "clientNonce": VECTOR_CLIENT_NONCE, "proof": VECTOR_CLIENT_PROOF},
            {"type": "auth", "version": True, "bridge_id": VECTOR_BRIDGE_ID, "clientNonce": VECTOR_CLIENT_NONCE, "proof": VECTOR_CLIENT_PROOF},
            {"type": "auth", "version": 2, "clientNonce": VECTOR_CLIENT_NONCE, "proof": VECTOR_CLIENT_PROOF},
            {"type": "auth", "version": 2, "bridge_id": VECTOR_BRIDGE_ID, "proof": VECTOR_CLIENT_PROOF},
            {"type": "auth", "version": 2, "bridge_id": VECTOR_BRIDGE_ID, "clientNonce": VECTOR_CLIENT_NONCE},
            {"type": "auth", "version": 2, "bridge_id": 123, "clientNonce": VECTOR_CLIENT_NONCE, "proof": VECTOR_CLIENT_PROOF},
            {"type": "auth", "version": 2, "bridge_id": VECTOR_BRIDGE_ID, "clientNonce": VECTOR_CLIENT_NONCE.upper(), "proof": VECTOR_CLIENT_PROOF},
            {"type": "auth", "version": 2, "bridge_id": VECTOR_BRIDGE_ID, "clientNonce": "a" * 63, "proof": VECTOR_CLIENT_PROOF},
            {"type": "auth", "version": 2, "bridge_id": VECTOR_BRIDGE_ID, "clientNonce": "é" * 64, "proof": VECTOR_CLIENT_PROOF},
            {"type": "auth", "version": 2, "bridge_id": VECTOR_BRIDGE_ID, "clientNonce": VECTOR_CLIENT_NONCE, "proof": "g" * 64},
            {"type": "auth", "version": 2, "bridge_id": VECTOR_BRIDGE_ID, "clientNonce": VECTOR_CLIENT_NONCE, "proof": "é" * 64},
            # Mixed token + version 2 fields must be judged as v2 only.
            {"type": "auth", "token": VECTOR_TOKEN, "version": 2, "bridge_id": VECTOR_BRIDGE_ID, "clientNonce": VECTOR_CLIENT_NONCE, "proof": "0" * 64},
            {"type": "auth", "token": VECTOR_TOKEN, "version": 2},
            {"type": "auth", "token": VECTOR_TOKEN, "proof": "0" * 64},
            {"type": "auth", "token": VECTOR_TOKEN, "version": 1},
            {"type": "auth", "token": 12345},
            {"type": "auth"},
        ]
        for payload in cases:
            with self.subTest(payload=payload):
                client, _hello = await self._connect(server)
                await client.send_json(payload)
                await self._expect_auth_failed(client)

        # Binary frame and invalid JSON before auth also fail cleanly with 4401.
        client, _ = await self._connect(server)
        await client.send_binary(b"\x00\x01")
        await self._expect_auth_failed(client)

        client, _ = await self._connect(server)
        await client.send_text("{not json")
        await self._expect_auth_failed(client)

        # Valid v2 fields with a bogus legacy token still succeed as v2 only.
        client, hello = await self._connect(server)
        await client.send_json(
            {
                "type": "auth",
                "token": "wrong-ignored-token",
                "version": 2,
                "bridge_id": VECTOR_BRIDGE_ID,
                "clientNonce": VECTOR_CLIENT_NONCE,
                "proof": _client_proof(
                    VECTOR_TOKEN, VECTOR_BRIDGE_ID, hello["authNonce"], VECTOR_CLIENT_NONCE
                ),
            }
        )
        reply = await asyncio.wait_for(client.recv_json(), 2)
        self.assertEqual(reply["type"], "auth_ok")
        self.assertEqual(reply["version"], 2)

    async def test_legacy_token_auth_still_works(self) -> None:
        _bridge, server = await self._start()
        client, hello = await self._connect(server)
        self.assertEqual(hello["authMode"], "challenge")
        await client.send_json({"type": "auth", "token": VECTOR_TOKEN})
        reply = await asyncio.wait_for(client.recv_json(), 2)
        self.assertEqual(reply, {"type": "auth_ok"})

    async def test_rate_limit_blocks_after_ten_failures_and_unblocks_after_window(
        self,
    ) -> None:
        now = [100.0]
        _bridge, server = await self._start(auth_clock=lambda: now[0])

        # Mix 5 legacy failures and 5 v2 failures from the same source address.
        for i in range(5):
            c, _ = await self._connect(server)
            await c.send_json({"type": "auth", "token": f"wrong-{i}"})
            await self._expect_auth_failed(c)
        for _ in range(5):
            c, _ = await self._connect(server)
            await c.send_json(
                {
                    "type": "auth",
                    "version": 2,
                    "bridge_id": VECTOR_BRIDGE_ID,
                    "clientNonce": VECTOR_CLIENT_NONCE,
                    "proof": "0" * 64,
                }
            )
            await self._expect_auth_failed(c)

        # Still within 60 s: a valid v2 proof is refused without extending window.
        now[0] = 130.0
        c, hello = await self._connect(server)
        await c.send_json(
            {
                "type": "auth",
                "version": 2,
                "bridge_id": VECTOR_BRIDGE_ID,
                "clientNonce": VECTOR_CLIENT_NONCE,
                "proof": _client_proof(
                    VECTOR_TOKEN, VECTOR_BRIDGE_ID, hello["authNonce"], VECTOR_CLIENT_NONCE
                ),
            }
        )
        await self._expect_auth_failed(c)

        # At t=159.0 (still < 60 s after 100.0), valid legacy token is still refused.
        now[0] = 159.0
        c, _ = await self._connect(server)
        await c.send_json({"type": "auth", "token": VECTOR_TOKEN})
        await self._expect_auth_failed(c)

        # At t=160.0 (60 s after the original failures; refused attempts did not
        # extend the window), a valid v2 proof succeeds.
        now[0] = 160.0
        c, hello = await self._connect(server)
        await c.send_json(
            {
                "type": "auth",
                "version": 2,
                "bridge_id": VECTOR_BRIDGE_ID,
                "clientNonce": VECTOR_CLIENT_NONCE,
                "proof": _client_proof(
                    VECTOR_TOKEN, VECTOR_BRIDGE_ID, hello["authNonce"], VECTOR_CLIENT_NONCE
                ),
            }
        )
        reply = await asyncio.wait_for(c.recv_json(), 2)
        self.assertEqual(reply["type"], "auth_ok")
        self.assertEqual(reply["version"], 2)

    async def test_rate_limit_success_clears_count(self) -> None:
        now = [10.0]
        _bridge, server = await self._start(auth_clock=lambda: now[0])

        for _ in range(9):
            c, _ = await self._connect(server)
            await c.send_json({"type": "auth", "token": "bad"})
            await self._expect_auth_failed(c)

        # A valid attempt clears the failure count.
        c, hello = await self._connect(server)
        await c.send_json(
            {
                "type": "auth",
                "version": 2,
                "bridge_id": VECTOR_BRIDGE_ID,
                "clientNonce": VECTOR_CLIENT_NONCE,
                "proof": _client_proof(
                    VECTOR_TOKEN, VECTOR_BRIDGE_ID, hello["authNonce"], VECTOR_CLIENT_NONCE
                ),
            }
        )
        self.assertEqual((await asyncio.wait_for(c.recv_json(), 2))["type"], "auth_ok")

        # 9 more failures still allow a 10th valid attempt.
        for _ in range(9):
            c, _ = await self._connect(server)
            await c.send_json({"type": "auth", "token": "bad"})
            await self._expect_auth_failed(c)

        c, _ = await self._connect(server)
        await c.send_json({"type": "auth", "token": VECTOR_TOKEN})
        self.assertEqual((await asyncio.wait_for(c.recv_json(), 2))["type"], "auth_ok")

    async def test_timeout_with_no_message_does_not_count_against_limit(self) -> None:
        now = [10.0]
        _bridge, server = await self._start(
            auth_timeout_s=0.05, auth_clock=lambda: now[0]
        )
        for _ in range(9):
            c, _ = await self._connect(server)
            await c.send_json({"type": "auth", "token": "bad"})
            await self._expect_auth_failed(c)

        # Two silent timeouts must not push the count to 10.
        for _ in range(2):
            c, _ = await self._connect(server)
            with self.assertRaises(wsmod.WebSocketClosed) as closed:
                await asyncio.wait_for(c.recv(), 2)
            self.assertEqual(closed.exception.code, 4401)

        c, _ = await self._connect(server)
        await c.send_json({"type": "auth", "token": VECTOR_TOKEN})
        self.assertEqual((await asyncio.wait_for(c.recv_json(), 2))["type"], "auth_ok")

    async def test_rate_limit_keys_by_address_maps_ipv4_mapped_ipv6_and_isolates_peers(
        self,
    ) -> None:
        now = [50.0]
        bridge = Bridge(
            token=VECTOR_TOKEN,
            bridge_id=VECTOR_BRIDGE_ID,
            ping_interval_s=0,
            auth_clock=lambda: now[0],
        )

        # 10 failures from 192.0.2.10 across different ephemeral ports.
        for port in range(40000, 40010):
            sock = _FakePeerSocket(
                ("192.0.2.10", port),
                [(wsmod.OP_TEXT, json.dumps({"type": "auth", "token": "bad"}).encode())],
            )
            await bridge.run_client(sock)  # type: ignore[arg-type]
            self.assertEqual(sock.sent_json[-1], {"type": "error", "code": "auth_failed"})
            self.assertEqual(sock.close_calls[0][0], 4401)

        # IPv4-mapped IPv6 for the same address is blocked even with the valid token.
        mapped = _FakePeerSocket(
            ("::ffff:192.0.2.10", 51234, 0, 0),
            [(wsmod.OP_TEXT, json.dumps({"type": "auth", "token": VECTOR_TOKEN}).encode())],
        )
        await bridge.run_client(mapped)  # type: ignore[arg-type]
        self.assertEqual(mapped.sent_json[-1], {"type": "error", "code": "auth_failed"})
        self.assertEqual(mapped.close_calls[0][0], 4401)

        # Another source address is unaffected.
        other = _FakePeerSocket(
            ("192.0.2.11", 51235),
            [(wsmod.OP_TEXT, json.dumps({"type": "auth", "token": VECTOR_TOKEN}).encode())],
        )
        await bridge.run_client(other)  # type: ignore[arg-type]
        self.assertEqual(other.sent_json[-1], {"type": "auth_ok"})

    async def test_rate_limit_table_is_bounded(self) -> None:
        now = [0.0]
        bridge = Bridge(
            token=VECTOR_TOKEN,
            bridge_id=VECTOR_BRIDGE_ID,
            ping_interval_s=0,
            auth_max_tracked_sources=4,
            auth_clock=lambda: now[0],
        )
        for idx in range(10):
            sock = _FakePeerSocket(
                (f"192.0.2.{idx + 1}", 50000 + idx),
                [(wsmod.OP_TEXT, json.dumps({"type": "auth", "token": "bad"}).encode())],
            )
            await bridge.run_client(sock)  # type: ignore[arg-type]
            self.assertLessEqual(len(bridge._auth_limiter._failures), 4)

    def test_loopback_host_rules(self) -> None:
        from wmr_bridge.bridge import is_loopback_host

        for host in (
            "127.0.0.1",
            "127.0.1.1",
            "127.255.255.254",
            "::1",
            "[::1]",
            "::ffff:127.0.0.1",
            "localhost",
            "LOCALHOST",
        ):
            self.assertTrue(is_loopback_host(host), msg=host)
        for host in (
            "0.0.0.0",
            "::",
            "192.0.2.10",
            "wmr-pi.local",
            "localhost.example",
            "",
        ):
            self.assertFalse(is_loopback_host(host), msg=host)


if __name__ == "__main__":
    unittest.main()
