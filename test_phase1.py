#!/usr/bin/env python3
"""Unit tests for Phase 1 long-run stability and Tailscale/WAN fixes."""
import inspect
import os
import socket
import struct
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import client
import host
import hostlock
import portal_capture as pc
import seqrelay

PASS = []


def ok(name):
    PASS.append(name)
    print(f"  PASS: {name}")


# 1. Multi-segment handshake reply over Tailscale 1280 MTU must not truncate at first '\n'.
a, b = socket.socketpair()
try:
    def _send_segmented():
        a.sendall(b"OK:h.265:1920x1080+0+0\nTOKEN abc123")
        time.sleep(0.05)
        a.sendall(b"\nTRANSPORT rtp\nCERT " + b"X" * 1600 + b"\n")
        a.shutdown(socket.SHUT_WR)
    t = threading.Thread(target=_send_segmented, daemon=True)
    t.start()
    b.settimeout(3.0)
    reply = client._recv_handshake_reply(b)
    t.join(timeout=2.0)
    assert "TOKEN abc123" in reply and "TRANSPORT rtp" in reply, reply
    assert ("CERT " + "X" * 1600) in reply, f"truncated reply len={len(reply)}"
finally:
    a.close()
    b.close()
ok("client _recv_handshake_reply reads full multi-segment OK+TOKEN+CERT across Tailscale MTU")

# 2. CHALLENGE line segmented mid-nonce must not truncate when want_tokens=2.
a, b = socket.socketpair()
try:
    def _send_challenge():
        a.sendall(b"CHALLENGE deadbeef")
        time.sleep(0.05)
        a.sendall(b"0123456789abcdef\n")
    t = threading.Thread(target=_send_challenge, daemon=True)
    t.start()
    b.settimeout(3.0)
    reply = client._recv_handshake_reply(b, want_tokens=2)
    t.join(timeout=2.0)
    assert reply == "CHALLENGE deadbeef0123456789abcdef", reply
finally:
    a.close()
    b.close()
ok("client _recv_handshake_reply keeps full segmented CHALLENGE nonce")

# 3. Host heartbeat_manager measures RTT with time.monotonic() *after* recvfrom.
hb_src = inspect.getsource(host.heartbeat_manager)
assert "_handle_pong(msg, addr[0], time.monotonic())" in hb_src, "RTT must capture post-recvfrom monotonic time"
assert "time.time()" not in hb_src, "heartbeat_manager must not rely on wall clock"
ok("host heartbeat_manager uses monotonic clock and post-recvfrom RTT timestamp")

# 4. hostlock.port_busy sets SO_REUSEADDR so TIME_WAIT after crash doesn't block autostart.
pb_src = inspect.getsource(hostlock.port_busy)
assert "SO_REUSEADDR" in pb_src, pb_src
ok("hostlock.port_busy sets SO_REUSEADDR")

# 5. Portal close uses org.freedesktop.portal.Session.Close, and feeder enables keepalive-time.
close_src = inspect.getsource(pc.PortalCapture._close_portal_session)
assert "org.freedesktop.portal.Session" in close_src and '"Close"' in close_src, close_src
feeder_cmd = pc.build_feeder_cmd({"node": 5, "w": 1920, "h": 1080}, fps=60, gpu=False)
assert "keepalive-time=200" in feeder_cmd, feeder_cmd
ok("portal closes Session.Close properly and feeder sets keepalive-time=200")

# 6. seqrelay Reorderer does NOT false-resync on scattered late DERP bursts (<64 sequential).
ro = seqrelay.Reorderer(wait=0.05)
t0 = 100.0
for s in range(100):
    ro.push(seqrelay.rtp_packet(s, s * 90, 0x11223344, b"\x47" + bytes([s & 0xFF])), t0)
# Simulate 25 scattered late packets arriving after a stall (same SSRC):
for s in range(10, 60, 2):
    out = ro.push(seqrelay.rtp_packet(s, s * 90, 0x11223344, b"\x47late"), t0 + 0.2)
    assert out == [], f"scattered late packet {s} must not trigger resync: {out}"
assert ro.expected == 100, f"expected stayed 100, got {ro.expected}"
ro.set_wait(0.12)
assert abs(ro.wait - 0.12) < 1e-6
ro.set_wait(5.0)
assert ro.wait <= 0.25
ok("seqrelay Reorderer resists scattered DERP late bursts and clamps adaptive wait")

# 7. _counted_decode hw_rescue decodes a rejected keyframe GOP on CPU and returns to HW at next IDR.
class _FakeFrame:
    is_corrupt = False
    def __init__(self, tag):
        self.tag = tag

class _FakePkt:
    is_corrupt = False
    pts = 0
    dts = 0
    def __init__(self, key, fail_hw=False, tag="hw"):
        self.is_keyframe = key
        self.size = 100
        self._fail_hw = fail_hw
        self._tag = tag
    def __bytes__(self):
        return b"\x00\x00\x01\x65" if self.is_keyframe else b"\x00\x00\x01\x41"
    def decode(self):
        if self._fail_hw:
            raise RuntimeError("VideoToolbox rejected valid keyframe")
        return [_FakeFrame(f"hw:{self._tag}")]

class _FakeContainer:
    def __init__(self, pkts):
        self._pkts = pkts
    def demux(self, **_kw):
        return iter(self._pkts)

orig_sw = client._decode_packet_sw
try:
    client._decode_packet_sw = lambda holder, codec, pkt: [_FakeFrame(f"sw:{pkt._tag}")]
    c = client.StreamCounters()
    g = client._KeyframeGate(c, codec="hevc")
    pkts = [
        _FakePkt(True, fail_hw=True, tag="idr1"),
        _FakePkt(False, fail_hw=True, tag="p1"),
        _FakePkt(True, fail_hw=False, tag="idr2"),
        _FakePkt(False, fail_hw=False, tag="p2"),
    ]
    out = [f.tag for f in client._counted_decode(
        _FakeContainer(pkts), c, gate=g, hw_rescue=True, codec_name="hevc")]
    assert out == ["sw:idr1", "sw:p1", "hw:idr2", "hw:p2"], out
    assert c.sw_rescued_gops == 1
finally:
    client._decode_packet_sw = orig_sw
ok("VideoToolbox single-GOP CPU rescue decodes rejected GOP in SW and restores HW at next keyframe")

# 7b. _AccessUnit supports bytes() so single-GOP rescue works on >200 KB keyframes too.
class _DummyPiece:
    stream = None
    pts = 0
    dts = 0
    time_base = None
    is_corrupt = False
    is_keyframe = True
    def __init__(self, data):
        self._b = data
    def __bytes__(self):
        return self._b

au = client._AccessUnit([_DummyPiece(b"\x00\x00\x01\x40abc"), _DummyPiece(b"def")])
assert bytes(au) == b"\x00\x00\x01\x40abcdef", bytes(au)
ok("_AccessUnit implements __bytes__ for VideoToolbox single-GOP rescue on oversized keyframes")

# 8. _PcmQueue applies fade-in/out on real-sized audio buffers without breaking tiny unit tests.
q = client._PcmQueue(target=1920, limit=7680)
loud = struct.pack("<h", 10000) * (1920 // 2)
q.push(loud)
first = q.pull(1920)
s0 = struct.unpack_from("<h", first, 0)[0]
s_end = struct.unpack_from("<h", first, len(first) - 2)[0]
assert abs(s0) < 500 and abs(s_end) > 9000, (s0, s_end)
ok("_PcmQueue applies smooth 4 ms fade-in after refill on real audio chunks")

# 9. Opus FEC is present on host audio command.
with host.host_state.pin_lock:
    host._begin_session_locked("127.0.0.1", "h.265")
old_src = host._pick_audio_source
try:
    host._pick_audio_source = lambda sources=None: ("test.monitor", "test")
    host.host_state.net_mode = "vpn"
    os.environ.pop("LP_OPUS_FD", None)
    acmd = host.build_audio_cmd()
    assert "-fec" in acmd and acmd[acmd.index("-fec") + 1] == "1", acmd
    assert "-packet_loss" in acmd, acmd
    assert acmd[acmd.index("-frame_duration") + 1] == "20", acmd
finally:
    host._pick_audio_source = old_src
    host.end_session("cleanup")
ok("host audio enables Opus in-band FEC and 20 ms default frames on vpn mode")

print(f"\nALL {len(PASS)} PHASE 1 TESTS PASSED")
