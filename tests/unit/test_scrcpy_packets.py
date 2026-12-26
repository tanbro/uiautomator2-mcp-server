"""Byte-exact tests for the scrcpy-server v3.1 control wire format.

Expected byte layouts are derived from scrcpy v3.1 sources:
- server/src/main/java/com/genymobile/scrcpy/control/ControlMessageReader.java
- server/src/main/java/com/genymobile/scrcpy/device/Streamer.java
- app/src/control_msg.c (write_position, u16 fixed-point pressure)
"""

import struct

import pytest

from u2mcp.core.scrcpy_connection import (
    ACTION_DOWN,
    ACTION_UP,
    PACKET_FLAG_KEY_FRAME,
    ScrcpyError,
    encode_back_or_screen_on,
    encode_inject_keycode,
    encode_inject_text,
    encode_inject_touch,
    encode_set_display_power,
    parse_frame_meta,
)


class TestInjectKeycode:
    def test_keycode_down_is_14_bytes_big_endian(self):
        # type(0) action(0) keycode=KEYCODE_BACK(4) repeat(0) metaState(0)
        expected = b"\x00" + b"\x00" + struct.pack(">i", 4) + b"\x00\x00\x00\x00" + b"\x00\x00\x00\x00"
        assert encode_inject_keycode(ACTION_DOWN, 4) == expected

    def test_keycode_up_with_repeat_and_meta_state(self):
        buf = encode_inject_keycode(ACTION_UP, 26, repeat=3, meta_state=1)
        assert buf == struct.pack(">BBiii", 0, 1, 26, 3, 1)
        assert len(buf) == 14

    def test_keycodes_are_i32_big_endian(self):
        # keycode 66 (ENTER): bytes 0x00 0x00 0x00 0x42 at offset 2
        buf = encode_inject_keycode(ACTION_DOWN, 66)
        assert struct.unpack(">i", buf[2:6])[0] == 66
        assert buf[2:6] == b"\x00\x00\x00\x42"


class TestInjectTouch:
    def test_touch_down_full_layout_is_32_bytes(self):
        buf = encode_inject_touch(
            ACTION_DOWN, pointer_id=-1, x=540, y=1200, screen_width=1080, screen_height=2400, pressure=1.0
        )
        assert len(buf) == 32
        assert buf[0] == 2  # TYPE_INJECT_TOUCH_EVENT
        assert buf[1] == 0  # ACTION_DOWN
        assert struct.unpack(">q", buf[2:10])[0] == -1  # pointer id i64
        assert struct.unpack(">i", buf[10:14])[0] == 540
        assert struct.unpack(">i", buf[14:18])[0] == 1200
        assert struct.unpack(">H", buf[18:20])[0] == 1080
        assert struct.unpack(">H", buf[20:22])[0] == 2400
        assert struct.unpack(">H", buf[22:24])[0] == 0xFFFF  # pressure 1.0
        assert struct.unpack(">i", buf[24:28])[0] == 0  # action_button
        assert struct.unpack(">i", buf[28:32])[0] == 0  # buttons

    def test_pressure_u16_fixed_point(self):
        # 0.5 -> 0x8000; 0.0 -> 0; values above 1.0 clamp to 0xFFFF
        assert struct.unpack(">H", encode_inject_touch(0, 0, 0, 0, 100, 200, pressure=0.5)[22:24])[0] == 0x8000
        assert struct.unpack(">H", encode_inject_touch(0, 0, 0, 0, 100, 200, pressure=0.0)[22:24])[0] == 0x0000
        assert struct.unpack(">H", encode_inject_touch(0, 0, 0, 0, 100, 200, pressure=2.0)[22:24])[0] == 0xFFFF

    def test_touch_up_action_code(self):
        buf = encode_inject_touch(ACTION_UP, pointer_id=1, x=1, y=2, screen_width=3, screen_height=4, pressure=0.0)
        assert buf[1] == 1


class TestOtherMessages:
    def test_set_display_power_layout(self):
        assert encode_set_display_power(True) == b"\x0a\x01"
        assert encode_set_display_power(False) == b"\x0a\x00"

    def test_back_or_screen_on_layout(self):
        assert encode_back_or_screen_on(0) == b"\x04\x00"
        assert encode_back_or_screen_on(1) == b"\x04\x01"

    def test_inject_text_layout(self):
        buf = encode_inject_text("hi")
        assert buf[:1] == b"\x01"
        assert struct.unpack(">I", buf[1:5])[0] == 2
        assert buf[5:] == b"hi"

    def test_inject_text_length_is_byte_length_not_char_length(self):
        buf = encode_inject_text("好")  # one char, three bytes utf-8
        assert struct.unpack(">I", buf[1:5])[0] == 3

    def test_inject_text_rejects_over_300_bytes(self):
        with pytest.raises(ValueError):
            encode_inject_text("x" * 301)


class TestFrameMeta:
    def test_parse_plain_frame(self):
        pts, size, is_config, is_key = parse_frame_meta(struct.pack(">qI", 12345, 4096))
        assert (pts, size, is_config, is_key) == (12345, 4096, False, False)

    def test_parse_config_packet_flag(self):
        # PACKET_FLAG_CONFIG is bit 63, i.e. negative when read as signed i64
        pts, _size, is_config, is_key = parse_frame_meta(struct.pack(">qI", -(1 << 63), 16))
        assert pts == -(1 << 63) and is_config and not is_key

    def test_parse_key_frame_flag(self):
        _, _, is_config, is_key = parse_frame_meta(struct.pack(">qI", PACKET_FLAG_KEY_FRAME | 7, 8))
        assert not is_config and is_key

    def test_rejects_wrong_length(self):
        with pytest.raises(ScrcpyError):
            parse_frame_meta(b"\x00" * 11)


class TestServerJarResolution:
    def test_asset_resolves_to_existing_file_when_present(self):
        # the asset is fetched by scripts/fetch_scrcpy_server.py and is
        # absent on a fresh clone; the test only asserts when it exists
        from importlib import resources

        from u2mcp.core.scrcpy_connection import SERVER_ASSET_NAME

        ref = resources.files("u2mcp").joinpath("assets", SERVER_ASSET_NAME)
        if not ref.is_file():
            pytest.skip("scrcpy-server asset not fetched")
        with resources.as_file(ref) as jar:
            assert jar.is_file()
            assert SERVER_ASSET_NAME in str(jar)


class TestVideoChannel:
    """The channel thread is synchronously testable: feed a socketpair, assert state."""

    HANDSHAKE_OK = b"\x00" + b"\x00" * 64 + struct.pack(">iii", 0x6869_6432, 1080, 2400)

    @staticmethod
    def _feed(sock, chunks, delay=0.01):
        """Feed byte chunks to the socket from a thread (simulates the server)."""
        import threading

        def run():
            for c in chunks:
                sock.sendall(c)

        t = threading.Thread(target=run, daemon=True)
        t.start()
        return t

    def _start_channel(self, sock, mocker, deadline_offset=5.0):
        import time

        from u2mcp.core.scrcpy_connection import _VideoChannel

        channel = _VideoChannel("serial")
        # real H.264 decode needs a device-free codec stream; patch to a tiny frame
        mocker.patch.object(channel, "_decode_payload", side_effect=lambda codec, payload: self._frame())
        channel.start(sock, time.monotonic() + deadline_offset)
        return channel

    @staticmethod
    def _frame():
        import numpy as np

        return np.zeros((2, 2, 3), dtype=np.uint8)

    def _wait(self, cond, timeout=2.0):
        import time

        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if cond():
                return True
            time.sleep(0.005)
        return False

    def test_handshake_success_publishes_meta(self, mocker):
        import socket

        recv_sock, feed_sock = socket.socketpair()
        try:
            channel = self._start_channel(recv_sock, mocker)
            self._feed(feed_sock, [self.HANDSHAKE_OK])
            assert self._wait(channel.is_ready)
            meta = channel.snapshot_meta()
            assert meta is not None
            assert (meta.codec_id, meta.width, meta.height) == (0x6869_6432, 1080, 2400)
            assert channel.error() is None
        finally:
            recv_sock.close()
            feed_sock.close()

    def test_negative_codec_id_records_disabled_stream_error(self, mocker):
        import socket
        import struct

        recv_sock, feed_sock = socket.socketpair()
        try:
            channel = self._start_channel(recv_sock, mocker)
            bad = b"\x00" + b"\x00" * 64 + struct.pack(">iii", -1, 0, 0)
            self._feed(feed_sock, [bad])
            assert self._wait(lambda: channel.error() is not None)
            error = channel.error()
            assert error is not None and "disabled the video stream" in error
            assert not channel.is_running()
        finally:
            recv_sock.close()
            feed_sock.close()

    def test_bad_dummy_byte_records_error(self, mocker):
        import socket

        recv_sock, feed_sock = socket.socketpair()
        try:
            channel = self._start_channel(recv_sock, mocker)
            self._feed(feed_sock, [b"\xff"])
            assert self._wait(lambda: channel.error() is not None)
            error = channel.error()
            assert error is not None and "bad dummy byte" in error
        finally:
            recv_sock.close()
            feed_sock.close()

    def test_eof_during_handshake_records_error(self, mocker):
        import socket

        recv_sock, feed_sock = socket.socketpair()
        try:
            channel = self._start_channel(recv_sock, mocker)
            feed_sock.close()  # peer gone mid-handshake
            assert self._wait(lambda: channel.error() is not None)
            error = channel.error()
            assert error is not None and "closed by peer" in error
        finally:
            recv_sock.close()

    def test_frame_loop_advances_seq_and_publishes_frames(self, mocker):
        import socket
        import struct

        recv_sock, feed_sock = socket.socketpair()
        try:
            channel = self._start_channel(recv_sock, mocker)
            meta = struct.pack(">qI", 1, 8)
            self._feed(feed_sock, [self.HANDSHAKE_OK, meta, b"\x00" * 8, meta, b"\x00" * 8])
            assert self._wait(lambda: channel.snapshot()[0] >= 2)
            seq, frame = channel.snapshot()
            assert seq == 2
            assert frame is not None and frame.shape == (2, 2, 3)
        finally:
            recv_sock.close()
            feed_sock.close()

    def test_stop_unblocks_a_blocked_recv_without_recording_error(self, mocker):
        import socket

        recv_sock, feed_sock = socket.socketpair()
        try:
            channel = self._start_channel(recv_sock, mocker)
            self._feed(feed_sock, [self.HANDSHAKE_OK])
            assert self._wait(channel.is_ready)  # thread now blocked in recv on frame meta
            channel.stop()
            assert self._wait(lambda: not channel.is_running())
            assert channel.error() is None  # intentional stop is not an error
        finally:
            recv_sock.close()
            feed_sock.close()


class TestScidIsolation:
    """Each connection gets a random scid so it can never attach to a foreign server."""

    def test_socket_name_format_is_scrcpy_8hex(self):
        from u2mcp.core.scrcpy_connection import socket_name

        assert socket_name(0) == "scrcpy_00000000"
        assert socket_name(0x1234ABCD) == "scrcpy_1234abcd"
        assert socket_name((1 << 32) - 1) == "scrcpy_ffffffff"

    def test_spawn_and_channels_use_the_unique_scid_name(self, mocker):
        import adbutils

        import u2mcp.core.scrcpy_connection as mod

        adb = mocker.MagicMock()
        adb.create_connection.return_value = mocker.MagicMock()
        connection = mod.ScrcpyConnection("serial", adb)
        connection._scid = 0x1234ABCD

        connection._spawn_server()
        cmd = adb.open_shell.call_args[0][0]
        # the server parses scid with Integer.parseInt(value, 16): hex on the wire
        assert "scid=1234abcd" in cmd
        assert "audio=false" in cmd  # audio channel reserved but off by default

        video, control = connection._open_channels()
        name = mod.socket_name(connection._scid)
        assert adb.create_connection.call_args_list == [
            mocker.call(adbutils.Network.LOCAL_ABSTRACT, name),
            mocker.call(adbutils.Network.LOCAL_ABSTRACT, name),
        ]
        video.close()
        control.close()


class TestSendControlDisconnect:
    @pytest.mark.asyncio
    async def test_failed_send_tears_down_session(self, mocker):
        import socket

        import u2mcp.core.scrcpy_connection as mod
        from u2mcp.core.scrcpy_connection import ScrcpyConnection, ScrcpyError

        # Windows loopback does not reliably fail the first send to a closed
        # peer, so inject the failure at the control sender instead
        _, sock = socket.socketpair()
        sender = mod._ControlSender(sock)
        sender.send = mocker.MagicMock(side_effect=mod.ScrcpyError("broken pipe"))
        connection = ScrcpyConnection("serial", None)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
        connection._control_sock = sock
        connection._control_sender = sender

        with pytest.raises(ScrcpyError):
            await connection.send_control(b"\x00")

        assert connection._closed
        assert connection._control_sock is None
        sock.close()


class TestTapPipelinesBothActions:
    @pytest.mark.asyncio
    async def test_tap_sends_one_64_byte_write(self):
        import socket
        import struct

        import u2mcp.core.scrcpy_connection as mod
        from u2mcp.core.scrcpy_connection import ACTION_DOWN, ACTION_UP, TYPE_INJECT_TOUCH_EVENT, ScrcpyConnection

        recv_sock, send_sock = socket.socketpair()
        try:
            connection = ScrcpyConnection("serial", None)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
            connection._control_sock = send_sock
            connection._control_sender = mod._ControlSender(send_sock)

            baseline = await connection.tap(540, 1200, 1080, 2400)
            assert baseline == 0  # sampled before the send; no channel → seq 0

            # a single pipe write carrying both inject_touch messages (32B each)
            recv_sock.settimeout(1)
            payload = recv_sock.recv(4096)
        finally:
            recv_sock.close()
            send_sock.close()
        assert len(payload) == 64
        assert payload[0] == TYPE_INJECT_TOUCH_EVENT
        assert payload[1] == ACTION_DOWN
        assert payload[32] == TYPE_INJECT_TOUCH_EVENT
        assert payload[33] == ACTION_UP
        assert struct.unpack(">q", payload[34:42])[0] == -1  # pointer id of UP


class TestWaitForFrame:
    """wait_for_frame is the single video bridge: poll seq cheaply, copy once."""

    @staticmethod
    def _connection_with_channel(mocker):
        import u2mcp.core.scrcpy_connection as mod

        connection = mod.ScrcpyConnection("serial", None)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
        channel = mocker.MagicMock()
        channel.error.return_value = None
        connection._video_channel = channel
        return connection, channel

    @pytest.mark.asyncio
    async def test_returns_seq_and_frame_once_seq_advances(self, mocker):
        import numpy as np

        connection, channel = self._connection_with_channel(mocker)
        channel.seq.side_effect = [0, 3]  # first poll: nothing; second poll: hit
        frame = np.zeros((2, 2, 3), dtype=np.uint8)
        channel.snapshot.return_value = (3, frame)

        got, out = await connection.wait_for_frame(0, 1.0)
        assert got == 3
        assert out is frame
        channel.snapshot.assert_called_once()  # frame copied once, on the hit

    @pytest.mark.asyncio
    async def test_worker_death_raises_scrcpy_error(self, mocker):
        import u2mcp.core.scrcpy_connection as mod

        connection, channel = self._connection_with_channel(mocker)
        channel.error.return_value = "ScrcpyError: video socket closed by peer"

        with pytest.raises(mod.ScrcpyError, match="closed by peer"):
            await connection.wait_for_frame(0, 1.0)

    @pytest.mark.asyncio
    async def test_quiet_stream_times_out(self, mocker):
        connection, channel = self._connection_with_channel(mocker)
        channel.seq.return_value = 0

        with pytest.raises(TimeoutError):
            await connection.wait_for_frame(0, 0.05)

    @pytest.mark.asyncio
    async def test_no_worker_times_out(self, mocker):
        import u2mcp.core.scrcpy_connection as mod

        connection = mod.ScrcpyConnection("serial", None)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

        with pytest.raises(TimeoutError):
            await connection.wait_for_frame(0, 0.05)
