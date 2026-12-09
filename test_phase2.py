#!/usr/bin/env python3
"""Unit & loopback integration tests for Phase 2:
- AdaptiveController (AIMD bitrate + hysteresis FPS fallback)
- Live zero-copy GStreamer VAAPI encoder (gst_encoder.py -> PyAV _counted_decode)
- Host PLI & FEEDBACK wiring
- Authenticated pre-connect UDP Link & Recommended Bitrate Checker (netprobe.py)
"""
import os
import socket
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import adaptive
import client
import gst_encoder
import host
import netprobe

PASS, SKIPPED = [], []


def ok(name):
    PASS.append(name)
    print(f"  PASS: {name}")


def skip(name, why):
    SKIPPED.append(name)
    print(f"  SKIP: {name} — {why}")


# ── 1. AdaptiveController: VPN conservative start, AWDL-spike immunity, soft ceiling, FPS fallback ──
ctrl = adaptive.AdaptiveController(max_kbps=30000, max_fps=60, net_mode="vpn", now=100.0)
assert ctrl.target_kbps <= 12000 and ctrl.target_fps == 60, (ctrl.target_kbps, ctrl.target_fps)

# Single-packet Wi-Fi AWDL spike (135 ms RTT, 50 ms jitter, 0% loss) must NOT back off!
t = 100.0
before_k = ctrl.target_kbps
ctrl.update(loss_pct=0.0, freeze_ms=0.0, rtt_ms=5.0, jitter_ms=2.0, now=t + 1.0)
res_blip = ctrl.update(loss_pct=0.0, freeze_ms=0.0, rtt_ms=140.0, jitter_ms=50.0, now=t + 2.0)
assert res_blip is None and ctrl.target_kbps == before_k, (res_blip, ctrl.target_kbps)
res_after = ctrl.update(loss_pct=0.0, freeze_ms=0.0, rtt_ms=6.0, jitter_ms=48.0, now=t + 3.0)
assert res_after is None and ctrl.target_kbps == before_k, (res_after, ctrl.target_kbps)

# Clean link ramps smoothly back up toward max_kbps.
t = 103.0
ramped = False
for _ in range(12):
    t += 9.0
    res = ctrl.update(loss_pct=0.0, freeze_ms=0.0, rtt_ms=6.0, jitter_ms=2.0, now=t)
    if res and res[0] > 12000:
        ramped = True
assert ramped and ctrl.target_kbps >= 24000, ctrl.target_kbps

# Real loss establishes a soft ceiling so we don't slam back into 30M immediately.
t += 2.5
ctrl.update(loss_pct=5.0, freeze_ms=150.0, rtt_ms=15.0, jitter_ms=5.0, now=t)
assert ctrl._soft_cap_kbps < 30000, ctrl._soft_cap_kbps

# Repeated severe loss cuts bitrate aggressively and steps FPS down only below 4.5M -> 2.8M.
saw_30 = False
for _ in range(14):
    t += 2.5
    ctrl.update(loss_pct=5.0, freeze_ms=400.0, rtt_ms=150.0, jitter_ms=45.0, now=t)
    if ctrl.target_kbps >= 5000:
        assert ctrl.target_fps == 60, f"must keep 60 fps above 5M, got {ctrl.target_fps} at {ctrl.target_kbps}"
    if ctrl.target_fps == 30:
        saw_30 = True
assert ctrl.target_kbps <= 2800 and saw_30, (ctrl.target_kbps, ctrl.target_fps)

# Sustained clean link recovers bitrate and FPS back to 60 with hysteresis.
for _ in range(25):
    t += 9.0
    ctrl.update(loss_pct=0.0, freeze_ms=0.0, rtt_ms=6.0, jitter_ms=2.0, now=t)
assert ctrl.target_kbps >= 15000 and ctrl.target_fps == 60, (ctrl.target_kbps, ctrl.target_fps)
ok("AdaptiveController: AWDL spike immunity, soft ceiling, 60 fps held >=5M, clean recovery")


# ── 2. Host PLI + FEEDBACK dispatch to live StreamThread ──
class _FakeLiveStream:
    def __init__(self):
        self.cmds = []

    def send_control(self, payload):
        self.cmds.append(payload)
        return True


fake_s = _FakeLiveStream()
host.host_state.video_threads = {0: fake_s}
host.host_state.last_pli_ts = 0.0
host.host_state.adaptive_ctrl = adaptive.AdaptiveController(max_kbps=16000, max_fps=60, net_mode="lan", now=0.0)
host.host_state.live_target_kbps = 16000
host.host_state.live_target_fps = 60
try:
    host._handle_pli(0)
    host._handle_pli(0)  # rate-limited within 200 ms
    assert fake_s.cmds == [{"cmd": "keyframe"}], fake_s.cmds

    host._handle_feedback(loss_pct=4.0, freeze_ms=500.0, rx_kbps=3000.0)
    assert any(c.get("cmd") == "bitrate" and c["kbps"] < 16000 for c in fake_s.cmds), fake_s.cmds
finally:
    host.host_state.video_threads = {}
    host.host_state.adaptive_ctrl = None
ok("host _handle_pli (rate-limited) and _handle_feedback drive live encoder controls")


# ── 3. netprobe.py: recommendation math + authenticated live TCP+UDP loopback probe ──
derp_rec = netprobe.recommend_settings(
    [
        {"sent": 100, "recv": 100, "rx_kbps": 5000.0, "jitter_ms": 4.0},
        {"sent": 200, "recv": 200, "rx_kbps": 12000.0, "jitter_ms": 6.0},
        {"sent": 400, "recv": 398, "rx_kbps": 24000.0, "jitter_ms": 12.0},
    ],
    ts_info={"tailscale": True, "mode": "derp", "derp": "nyc", "rtt_ms": 62.0},
)
assert derp_rec["recommended_kbps"] <= 12000 and derp_rec["adaptive_recommended"], derp_rec

# Live loopback server exercising host._handle_probe_request + netprobe.run_client_probe.
srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("127.0.0.1", 0))
srv.listen(5)
srv_port = srv.getsockname()[1]
srv.settimeout(0.2)
stop_srv = threading.Event()


def _serve():
    while not stop_srv.is_set():
        try:
            conn, addr = srv.accept()
        except socket.timeout:
            continue
        except OSError:
            break
        threading.Thread(
            target=host._handle_handshake_conn,
            args=(conn, addr[0], "h.265", None),
            daemon=True,
        ).start()


srv_t = threading.Thread(target=_serve, daemon=True)
srv_t.start()
host.host_state.probe_last_ts.clear()
with host.host_state.pin_lock:
    old_pin = (host.host_state.pin_code, host.host_state.pin_expiry)
    host.host_state.pin_code = "654321"
    host.host_state.pin_expiry = time.time() + 60.0
try:
    bad = netprobe.run_client_probe("127.0.0.1", pin="000000", port=srv_port, check_tailscale=False)
    assert not bad["ok"] and "UNAUTH" in bad.get("error", ""), bad

    good = netprobe.run_client_probe("127.0.0.1", pin="654321", port=srv_port, check_tailscale=False)
    assert good["ok"], good
    assert good["measured_kbps"] > 3000, good
    assert good["recommended_label"].endswith("M"), good
    assert good["recommended_fps"] in (30, 45, 60), good
    assert len(good["steps"]) == len(netprobe.PROBE_STEPS_KBPS), good

    rl = netprobe.run_client_probe("127.0.0.1", pin="654321", port=srv_port, check_tailscale=False)
    assert not rl["ok"] and "RATELIMIT" in rl.get("error", ""), rl
finally:
    stop_srv.set()
    srv.close()
    srv_t.join(timeout=2.0)
    with host.host_state.pin_lock:
        host.host_state.pin_code, host.host_state.pin_expiry = old_pin
    host.host_state.probe_last_ts.clear()
ok("netprobe: rejects bad auth, completes live UDP stepped chirp, enforces rate-limit, caps DERP")


# ── 4. Real GStreamer VAAPI live encoder -> PyAV client decode end-to-end ──
if not gst_encoder.available("h.265"):
    skip("live gst_encoder -> PyAV decode", "vah265enc/PyGObject unavailable on this host")
else:
    import av
    import json

    # Pick a free UDP port.
    tmp_s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    tmp_s.bind(("127.0.0.1", 0))
    udp_port = tmp_s.getsockname()[1]
    tmp_s.close()

    cmd = gst_encoder.build_cmd(
        node=0, width=640, height=360, fps=60, codec="h.265",
        bitrate_kbps=6000, dest_host="127.0.0.1", dest_port=udp_port,
        pkt_size=1128, gop=120, slices=4, test_source=True,
    )
    assert cmd is not None

    decoded = {"frames": 0, "keys": 0, "gaps_ms": []}
    progress_store = {}
    stop_dec = threading.Event()
    got_five = threading.Event()

    def _decode_worker():
        url = f"udp://@127.0.0.1:{udp_port}?fifo_size=131072&overrun_nonfatal=1"
        box = av.open(url, format="mpegts", options={
            "probesize": "32", "analyzeduration": "0",
            "fflags": "nobuffer+noparse+nofillin", "flags": "low_delay",
        })
        try:
            vs = next(s for s in box.streams if s.type == "video")
            c = client.StreamCounters()
            g = client._KeyframeGate(c, codec=vs.codec_context.name)
            last_t = 0.0
            for frame in client._counted_decode(box, c, gate=g, video=0):
                if stop_dec.is_set():
                    break
                assert not frame.is_corrupt
                now = time.monotonic()
                if last_t and decoded["frames"] >= 2:
                    decoded["gaps_ms"].append((now - last_t) * 1000.0)
                last_t = now
                decoded["frames"] += 1
                decoded["keys"] = c.keyframes
                if decoded["frames"] >= 5:
                    got_five.set()
                if decoded["frames"] >= 35 and decoded["keys"] >= 2:
                    break
        finally:
            box.close()

    dec_t = threading.Thread(target=_decode_worker, daemon=True)
    dec_t.start()
    time.sleep(0.15)

    proc = subprocess.Popen(
        cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE, universal_newlines=True,
    )
    stderr_lines = []

    def _read_err():
        assert proc.stderr is not None
        for raw in iter(proc.stderr.readline, ""):
            line = raw.strip()
            if line:
                stderr_lines.append(line)
                host._progress_update(progress_store, line)

    err_t = threading.Thread(target=_read_err, daemon=True)
    err_t.start()
    try:
        assert got_five.wait(timeout=4.0), f"encoder did not deliver 5 frames: {stderr_lines}"
        assert proc.stdin is not None
        proc.stdin.write(json.dumps({"cmd": "keyframe"}) + "\n")
        proc.stdin.write(json.dumps({"cmd": "bitrate", "kbps": 2500}) + "\n")
        proc.stdin.write(json.dumps({"cmd": "fps", "fps": 30}) + "\n")
        proc.stdin.flush()
        dec_t.join(timeout=6.0)
        time.sleep(0.6)
    finally:
        stop_dec.set()
        if proc.stdin:
            try:
                proc.stdin.write('{"cmd":"stop"}\n')
                proc.stdin.flush()
            except Exception:
                pass
        proc.terminate()
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            proc.kill()
        err_t.join(timeout=1.0)

    assert decoded["frames"] >= 20, (decoded, stderr_lines)
    assert decoded["keys"] >= 2, f"expected PLI keyframe, got {decoded}"
    assert progress_store.get("frame", 0) >= 20, (progress_store, stderr_lines)
    ok(f"live gst_encoder.py -> PyAV decoded {decoded['frames']} frames ({decoded['keys']} keyframes) + live bitrate/fps/PLI + progress stats")

print(f"\nALL {len(PASS)} PHASE 2 TESTS PASSED" + (f" ({len(SKIPPED)} skipped)" if SKIPPED else ""))
sys.exit(77 if SKIPPED and not PASS else 0)
