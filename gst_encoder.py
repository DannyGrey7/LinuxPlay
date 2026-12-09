#!/usr/bin/env python3
"""Zero-copy GStreamer VAAPI video encoder helper for LinuxPlay.

Replaces the `gst-launch -> pipe -> ffmpeg` chain on Wayland portal + VAAPI
hosts so frames stay on the GPU from KWin DMA-BUF capture through `vapostproc`
scaling/NV12 conversion into `vah265enc`/`vah264enc`, and so the host can
control the running encoder live without restarting:

  stdin JSON lines (from host.py):
    {"cmd": "bitrate", "kbps": 6000}   -> mutates bitrate + cpb-size in PLAYING
    {"cmd": "fps", "fps": 45}          -> mutates videorate max-rate in PLAYING
    {"cmd": "keyframe"}                -> sends upstream GstForceKeyUnit (PLI)

  stderr progress lines (same format as `ffmpeg -progress pipe:2`):
    frame=N / fps=F / bitrate=K.0kbits/s / total_size=B / progress=continue

Run with a Python that has PyGObject (`gi.repository.Gst`, typically
`/usr/bin/python3` on Linux). Supports `--test-source` (`videotestsrc`) for
offline unit/integration testing without touching a live portal node.
"""
import argparse
import functools
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time


@functools.lru_cache(maxsize=1)
def find_gst_python():
    """Return a Python executable with PyGObject Gst + GstVideo, or None."""
    candidates = []
    for exe in (sys.executable, shutil.which("python3"), "/usr/bin/python3"):
        if exe and exe not in candidates and os.path.exists(exe):
            candidates.append(exe)
    probe = (
        "import gi; gi.require_version('Gst','1.0'); "
        "gi.require_version('GstVideo','1.0'); "
        "from gi.repository import Gst, GstVideo; Gst.init(None)"
    )
    for exe in candidates:
        try:
            r = subprocess.run(
                [exe, "-c", probe],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
            )
            if r.returncode == 0:
                return exe
        except Exception:
            continue
    return None


@functools.lru_cache(maxsize=4)
def gst_va_encoder_element(codec: str):
    """Map LinuxPlay codec ('h.265'/'h.264') to GStreamer VA element if present."""
    c = (codec or "").strip().lower()
    elem = {"h.265": "vah265enc", "hevc": "vah265enc",
            "h.264": "vah264enc", "h264": "vah264enc"}.get(c)
    if not elem or not shutil.which("gst-inspect-1.0"):
        return None
    for need in (elem, "vapostproc", "mpegtsmux"):
        try:
            r = subprocess.run(
                ["gst-inspect-1.0", need],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
            )
            if r.returncode != 0:
                return None
        except Exception:
            return None
    return elem


def available(codec: str) -> bool:
    """True when the zero-copy live GStreamer VA encoder can run for `codec`."""
    if os.environ.get("LINUXPLAY_GST_ENCODER", "1") == "0":
        return False
    return bool(find_gst_python() and gst_va_encoder_element(codec))


def build_cmd(node, width, height, fps, codec, bitrate_kbps, dest_host, dest_port,
              pkt_size=1316, gop=60, slices=4, keepalive_ms=200, test_source=False):
    """Command line to launch this helper from host.py."""
    py = find_gst_python()
    if not py:
        return None
    here = os.path.abspath(__file__)
    cmd = [
        py, here,
        "--width", str(int(width)),
        "--height", str(int(height)),
        "--fps", str(int(max(1, fps))),
        "--codec", str(codec),
        "--bitrate-kbps", str(int(max(500, bitrate_kbps))),
        "--dest-host", str(dest_host),
        "--dest-port", str(int(dest_port)),
        "--pkt-size", str(int(pkt_size)),
        "--gop", str(int(max(1, gop))),
        "--slices", str(int(max(1, min(16, slices)))),
        "--keepalive-ms", str(int(max(0, keepalive_ms))),
    ]
    if test_source:
        cmd.append("--test-source")
    else:
        cmd += ["--node", str(int(node))]
    return cmd


def _parse_args(argv=None):
    p = argparse.ArgumentParser(description="LinuxPlay live GStreamer VAAPI encoder")
    p.add_argument("--node", type=int, default=0)
    p.add_argument("--test-source", action="store_true")
    p.add_argument("--width", type=int, required=True)
    p.add_argument("--height", type=int, required=True)
    p.add_argument("--fps", type=int, default=60)
    p.add_argument("--codec", default="h.265")
    p.add_argument("--bitrate-kbps", type=int, default=8000)
    p.add_argument("--dest-host", default="127.0.0.1")
    p.add_argument("--dest-port", type=int, required=True)
    p.add_argument("--pkt-size", type=int, default=1316)
    p.add_argument("--gop", type=int, default=60)
    p.add_argument("--slices", type=int, default=4)
    p.add_argument("--keepalive-ms", type=int, default=200)
    return p.parse_args(argv)


def _run(args) -> int:
    import gi
    gi.require_version("Gst", "1.0")
    gi.require_version("GstVideo", "1.0")
    from gi.repository import Gst, GstVideo

    Gst.init(None)

    codec_l = (args.codec or "h.265").strip().lower()
    is_hevc = codec_l in ("h.265", "hevc")
    enc_elem = "vah265enc" if is_hevc else "vah264enc"
    parse_elem = "h265parse" if is_hevc else "h264parse"

    # Use `alignment=-1` so mpegtsmux flushes every frame immediately instead of
    # holding small P-frames across frame boundaries (alignment=6 caused 33-51 ms
    # clumps on 39% of frames). The appsink callback then slices each flushed
    # frame into exact <=pkt_size (multiple of 188B) UDP datagrams.
    ts_pkt = max(188, (int(args.pkt_size) // 188) * 188)
    bitrate_kbps = max(500, int(args.bitrate_kbps))
    cpb_kb = max(500, bitrate_kbps // 2)
    fps = max(1, int(args.fps))

    if args.test_source:
        src = (
            f"videotestsrc is-live=true pattern=ball ! "
            f"video/x-raw,format=BGRx,width={args.width},height={args.height},"
            f"framerate={fps}/1"
        )
    else:
        ka = f" keepalive-time={args.keepalive_ms}" if args.keepalive_ms > 0 else ""
        src = f"pipewiresrc path={args.node}{ka}"

    desc = (
        f"{src} ! "
        f"videorate name=rate drop-only=true max-rate={fps} ! "
        f"vapostproc ! "
        f"video/x-raw(memory:VAMemory),format=NV12,width={args.width},"
        f"height={args.height},colorimetry=2:4:7:1 ! "
        f"{enc_elem} name=enc rate-control=vbr bitrate={bitrate_kbps} "
        f"cpb-size={cpb_kb} b-frames=0 key-int-max={args.gop} "
        f"num-slices={args.slices} target-usage=6 ! "
        f"{parse_elem} name=parse config-interval=-1 ! "
        f"mpegtsmux alignment=-1 ! "
        f"appsink name=sink sync=false emit-signals=true"
    )

    pipeline = Gst.parse_launch(desc)
    enc = pipeline.get_by_name("enc")
    rate = pipeline.get_by_name("rate")
    parse = pipeline.get_by_name("parse")
    sink = pipeline.get_by_name("sink")
    if enc is None or rate is None or parse is None or sink is None:
        sys.stderr.write("gst_encoder: failed to build pipeline elements\n")
        return 2

    family = socket.AF_INET6 if ":" in args.dest_host else socket.AF_INET
    udp_sock = socket.socket(family, socket.SOCK_DGRAM)
    try:
        udp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 << 20)
    except OSError:
        pass
    dest = (args.dest_host, int(args.dest_port))

    def _on_sample(appsink):
        sample = appsink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.OK
        buf = sample.get_buffer()
        if buf is None:
            return Gst.FlowReturn.OK
        ok, mapinfo = buf.map(Gst.MapFlags.READ)
        if ok:
            try:
                mv = memoryview(mapinfo.data)
                for off in range(0, len(mv), ts_pkt):
                    try:
                        udp_sock.sendto(mv[off:off + ts_pkt], dest)
                    except OSError:
                        pass
            finally:
                buf.unmap(mapinfo)
        return Gst.FlowReturn.OK

    sink.connect("new-sample", _on_sample)

    stop_ev = threading.Event()
    stats_lock = threading.Lock()
    stats = {"frames": 0, "bytes": 0, "keys": 0, "bitrate_kbps": bitrate_kbps, "fps": fps}
    last_pli = [0.0]

    def _on_buf(_pad, info):
        buf = info.get_buffer()
        if buf is not None:
            is_key = not buf.has_flags(Gst.BufferFlags.DELTA_UNIT)
            sz = buf.get_size()
            with stats_lock:
                stats["frames"] += 1
                stats["bytes"] += sz
                if is_key:
                    stats["keys"] += 1
        return Gst.PadProbeReturn.OK

    parse.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, _on_buf)

    def _force_keyframe():
        now = time.monotonic()
        if now - last_pli[0] < 0.20:
            return
        last_pli[0] = now
        ev = GstVideo.video_event_new_upstream_force_key_unit(
            Gst.CLOCK_TIME_NONE, True, 0
        )
        pad = enc.get_static_pad("src")
        if pad is not None:
            pad.send_event(ev)

    def _set_bitrate(kbps: int):
        kbps = max(500, min(150000, int(kbps)))
        cpb = max(500, kbps // 2)
        try:
            enc.set_property("bitrate", kbps)
            enc.set_property("cpb-size", cpb)
            with stats_lock:
                stats["bitrate_kbps"] = kbps
        except Exception as e:
            sys.stderr.write(f"gst_encoder: bitrate update failed: {e}\n")
            sys.stderr.flush()

    def _set_fps(new_fps: int):
        new_fps = max(10, min(144, int(new_fps)))
        try:
            rate.set_property("max-rate", new_fps)
            with stats_lock:
                stats["fps"] = new_fps
        except Exception as e:
            sys.stderr.write(f"gst_encoder: fps update failed: {e}\n")
            sys.stderr.flush()

    def _stdin_reader():
        try:
            for raw in iter(sys.stdin.readline, ""):
                if stop_ev.is_set():
                    break
                line = raw.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                cmd = str(msg.get("cmd") or "").lower()
                if cmd == "bitrate" and "kbps" in msg:
                    _set_bitrate(int(msg["kbps"]))
                elif cmd == "fps" and "fps" in msg:
                    _set_fps(int(msg["fps"]))
                elif cmd == "keyframe":
                    _force_keyframe()
                elif cmd == "stop":
                    stop_ev.set()
                    break
        except Exception:
            pass

    def _progress_writer():
        started = time.monotonic()
        while not stop_ev.wait(0.5):
            now = time.monotonic()
            dt = max(0.1, now - started)
            with stats_lock:
                frames = stats["frames"]
                total_bytes = stats["bytes"]
            avg_fps = frames / dt
            avg_kbps = (total_bytes * 8.0) / dt / 1000.0
            try:
                sys.stderr.write(
                    f"frame={frames}\n"
                    f"fps={avg_fps:.2f}\n"
                    f"bitrate={avg_kbps:.1f}kbits/s\n"
                    f"total_size={total_bytes}\n"
                    f"progress=continue\n"
                )
                sys.stderr.flush()
            except Exception:
                break

    def _on_sig(_signum, _frame):
        stop_ev.set()

    signal.signal(signal.SIGTERM, _on_sig)
    signal.signal(signal.SIGINT, _on_sig)

    ret = pipeline.set_state(Gst.State.PLAYING)
    if ret == Gst.StateChangeReturn.FAILURE:
        sys.stderr.write("gst_encoder: pipeline refused PLAYING state\n")
        pipeline.set_state(Gst.State.NULL)
        return 1

    threading.Thread(target=_stdin_reader, name="gst-stdin", daemon=True).start()
    threading.Thread(target=_progress_writer, name="gst-progress", daemon=True).start()

    bus = pipeline.get_bus()
    parent_pid = os.getppid()
    exit_code = 0
    try:
        while not stop_ev.is_set():
            msg = bus.timed_pop_filtered(
                200 * Gst.MSECOND,
                Gst.MessageType.ERROR | Gst.MessageType.EOS,
            )
            if msg is not None:
                if msg.type == Gst.MessageType.ERROR:
                    err, dbg = msg.parse_error()
                    sys.stderr.write(f"gst_encoder error: {err} ({dbg})\n")
                    sys.stderr.flush()
                    exit_code = 1
                break
            if os.getppid() != parent_pid:
                break
    finally:
        stop_ev.set()
        pipeline.set_state(Gst.State.NULL)
        try:
            udp_sock.close()
        except Exception:
            pass
    return exit_code


if __name__ == "__main__":
    sys.exit(_run(_parse_args()))
