#!/usr/bin/env python3
"""Pre-connect Link & Recommended Bitrate Checker for LinuxPlay.

Runs a quick (~1.5 s) pre-connect check between client and host:
  1. Tailscale path check (`tailscale ping`) -> Direct vs DERP relay + RTT.
  2. Authenticated stepped UDP chirp coordinated over TCP 7001 (`PROBE`):
     host sends paced 1128-byte UDP packets across 4 rate tiers (300 ms each)
     to an ephemeral UDP port bound by the client; client measures per-step
     delivery, packet loss %, and jitter, then recommends a safe bitrate & FPS.

Can also be run standalone from the command line:
    python3 netprobe.py <host_ip> [--pin 123456]
"""
import argparse
import os
import re
import select
import shutil
import socket
import struct
import subprocess
import sys
import time

TCP_HANDSHAKE_PORT = 7001
PROBE_MAGIC = b"LPPR"
_PROBE_HDR = struct.Struct("!4sIHd")          # magic, seq, step_idx, send_mono
PROBE_STEPS_KBPS = (5000, 12000, 25000, 45000)
PROBE_STEP_SECS = 0.30
BITRATE_PRESETS_KBPS = (
    (2000, "2M"), (4000, "4M"), (6000, "6M"), (8000, "8M"),
    (10000, "10M"), (12000, "12M"), (15000, "15M"), (20000, "20M"),
    (25000, "25M"), (30000, "30M"), (40000, "40M"), (50000, "50M"),
)


def _find_tailscale_bin():
    for cand in (
        shutil.which("tailscale"),
        "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
        "/usr/bin/tailscale",
        "/usr/local/bin/tailscale",
    ):
        if cand and os.path.exists(cand):
            return cand
    return None


def tailscale_path(host_ip: str, timeout: float = 4.0) -> dict:
    """Detect whether `host_ip` goes Direct or via a Tailscale DERP relay."""
    out = {"tailscale": False, "mode": "unknown", "derp": "", "rtt_ms": None}
    ts_bin = _find_tailscale_bin()
    if not ts_bin:
        return out
    try:
        r = subprocess.run(
            [ts_bin, "ping", "--c=3", "--timeout=3s", str(host_ip)],
            capture_output=True, universal_newlines=True, timeout=timeout,
        )
        text = (r.stdout or "") + "\n" + (r.stderr or "")
    except Exception:
        return out

    rtts = []
    saw_direct = False
    derp_name = ""
    for line in text.splitlines():
        if "via DERP(" in line:
            m = re.search(r"via DERP\(([^)]+)\)", line)
            if m:
                derp_name = m.group(1)
        elif "via " in line and "in " in line:
            saw_direct = True
        m_rtt = re.search(r"\bin\s+([0-9.]+)\s*(ms|µs|us|s)\b", line)
        if m_rtt:
            val = float(m_rtt.group(1))
            unit = m_rtt.group(2)
            if unit in ("µs", "us"):
                val /= 1000.0
            elif unit == "s":
                val *= 1000.0
            rtts.append(val)

    if saw_direct or derp_name or rtts:
        out["tailscale"] = True
        out["mode"] = "direct" if saw_direct else ("derp" if derp_name else "unknown")
        out["derp"] = derp_name
        if rtts:
            rtts.sort()
            out["rtt_ms"] = rtts[len(rtts) // 2]
    return out


def snap_bitrate_label(kbps: int) -> tuple[int, str]:
    """Snap a recommended kbps down to a standard launcher bitrate preset."""
    best_k, best_lbl = BITRATE_PRESETS_KBPS[0]
    for k, lbl in BITRATE_PRESETS_KBPS:
        if k <= kbps:
            best_k, best_lbl = k, lbl
        else:
            break
    return best_k, best_lbl


def recommend_settings(step_results: list[dict], ts_info: dict | None = None) -> dict:
    """Turn per-step UDP probe metrics + Tailscale path info into a recommendation."""
    clean_kbps = 0.0
    best_eff_kbps = 0.0
    best_loss = 100.0
    jitter_ms = 0.0

    for st in step_results:
        sent = int(st.get("sent", 0))
        recv = int(st.get("recv", 0))
        if sent <= 0:
            continue
        loss_pct = max(0.0, 100.0 * (sent - recv) / float(sent))
        rx_kbps = float(st.get("rx_kbps", 0.0))
        eff = rx_kbps * max(0.0, 1.0 - loss_pct / 100.0)
        if eff > best_eff_kbps:
            best_eff_kbps = eff
            best_loss = loss_pct
            jitter_ms = float(st.get("jitter_ms", 0.0))
        if loss_pct <= 1.0 and rx_kbps > clean_kbps:
            clean_kbps = rx_kbps
            best_loss = loss_pct
            jitter_ms = float(st.get("jitter_ms", 0.0))

    measured_kbps = clean_kbps if clean_kbps > 0 else best_eff_kbps
    # Keep 28% headroom for audio, input, and VBR keyframe bursts.
    safe_kbps = int(measured_kbps * 0.72)

    is_derp = bool(ts_info and ts_info.get("mode") == "derp")
    if is_derp:
        safe_kbps = min(safe_kbps, 12000)

    rec_kbps, rec_label = snap_bitrate_label(max(2000, min(50000, safe_kbps)))
    if rec_kbps >= 6000:
        rec_fps = 60
    elif rec_kbps >= 3500:
        rec_fps = 45
    else:
        rec_fps = 30

    return {
        "measured_kbps": round(measured_kbps, 1),
        "recommended_kbps": rec_kbps,
        "recommended_label": rec_label,
        "recommended_fps": rec_fps,
        "loss_pct": round(best_loss, 2),
        "jitter_ms": round(jitter_ms, 1),
        "adaptive_recommended": bool(is_derp or rec_kbps < 25000 or best_loss > 0.2),
    }


def run_host_probe(conn: socket.socket, peer_ip: str, udp_port: int,
                   pkt_size: int = 1128, steps_kbps=PROBE_STEPS_KBPS,
                   step_secs: float = PROBE_STEP_SECS) -> dict:
    """Host side: send paced UDP chirp steps and report per-step packet counts over TCP."""
    pkt_size = max(256, min(1400, int(pkt_size)))
    payload_pad = b"\x00" * max(0, pkt_size - _PROBE_HDR.size)
    steps_str = ",".join(str(int(k)) for k in steps_kbps)
    conn.sendall(f"PROBE_OK {pkt_size} {steps_str}\n".encode("ascii"))

    family = socket.AF_INET6 if ":" in peer_ip else socket.AF_INET
    tx = socket.socket(family, socket.SOCK_DGRAM)
    sent_per_step = []
    seq = 0
    try:
        for idx, kbps in enumerate(steps_kbps):
            bps = max(1000.0, float(kbps) * 1000.0 / 8.0)
            interval = pkt_size / bps
            end_t = time.monotonic() + float(step_secs)
            next_t = time.monotonic()
            count = 0
            while True:
                now = time.monotonic()
                if now >= end_t:
                    break
                if now < next_t:
                    sleep_for = next_t - now
                    if sleep_for > 0.0004:
                        time.sleep(min(sleep_for, 0.01))
                    continue
                pkt = _PROBE_HDR.pack(PROBE_MAGIC, seq, idx, now) + payload_pad
                try:
                    tx.sendto(pkt, (peer_ip, udp_port))
                    count += 1
                    seq += 1
                except OSError:
                    pass
                next_t += interval
            sent_per_step.append(count)
            time.sleep(0.03)
    finally:
        tx.close()

    counts_str = ",".join(str(c) for c in sent_per_step)
    conn.sendall(f"PROBE_DONE {counts_str}\n".encode("ascii"))
    return {"pkt_size": pkt_size, "sent": sent_per_step}


def _read_tcp_line(sock: socket.socket, timeout: float = 5.0) -> str:
    deadline = time.monotonic() + timeout
    buf = b""
    while time.monotonic() < deadline and len(buf) < 4096:
        if b"\n" in buf:
            break
        rem = max(0.05, deadline - time.monotonic())
        if not select.select([sock], [], [], rem)[0]:
            break
        chunk = sock.recv(1024)
        if not chunk:
            break
        buf += chunk
    return buf.decode("utf-8", errors="replace").strip()


def run_client_probe(host_ip: str, *, cert_fp: str = "", pin: str = "",
                     port: int = TCP_HANDSHAKE_PORT,
                     check_tailscale: bool = True) -> dict:
    """Client side: inspect Tailscale path and run a ~1.5 s UDP probe against the host."""
    ts_info = tailscale_path(host_ip) if check_tailscale else {
        "tailscale": False, "mode": "unknown", "derp": "", "rtt_ms": None
    }

    family = socket.AF_INET6 if ":" in host_ip else socket.AF_INET
    rx = socket.socket(family, socket.SOCK_DGRAM)
    try:
        rx.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
    except OSError:
        pass
    rx.bind(("", 0))
    local_udp_port = rx.getsockname()[1]
    rx.setblocking(False)

    tcp = socket.socket(family, socket.SOCK_STREAM)
    tcp.settimeout(5.0)
    t_conn0 = time.monotonic()
    try:
        tcp.connect((host_ip, port))
        tcp_rtt_ms = (time.monotonic() - t_conn0) * 1000.0
        cred = f"CERTFP:{cert_fp.upper()}" if cert_fp else (pin or "000000")
        tcp.sendall(f"PROBE {cred} {local_udp_port}\n".encode("ascii"))
        head = _read_tcp_line(tcp, timeout=5.0)
        if not head.startswith("PROBE_OK "):
            return {
                "ok": False,
                "error": head or "Host did not answer probe (update host or pair first).",
                "tailscale": ts_info,
                "tcp_rtt_ms": round(tcp_rtt_ms, 1),
            }
        parts = head.split()
        pkt_size = int(parts[1])
        steps_kbps = [int(x) for x in parts[2].split(",") if x]

        per_step = {i: {"recv": 0, "bytes": 0, "t0": None, "t1": None,
                        "prev_delta": None, "jitter_s": 0.0}
                    for i in range(len(steps_kbps))}
        tcp.setblocking(False)
        done_buf = b""
        done_line = ""
        deadline = time.monotonic() + max(3.5, len(steps_kbps) * 0.6 + 1.5)

        while time.monotonic() < deadline:
            rlist, _, _ = select.select([rx, tcp], [], [], 0.1)
            if rx in rlist:
                while True:
                    try:
                        data = rx.recv(4096)
                    except (BlockingIOError, InterruptedError):
                        break
                    except OSError:
                        break
                    if len(data) < _PROBE_HDR.size:
                        continue
                    magic, _seq, step_idx, send_mono = _PROBE_HDR.unpack_from(data)
                    if magic != PROBE_MAGIC or step_idx not in per_step:
                        continue
                    now = time.monotonic()
                    st = per_step[step_idx]
                    st["recv"] += 1
                    st["bytes"] += len(data)
                    if st["t0"] is None:
                        st["t0"] = now
                    st["t1"] = now
                    delta = now - send_mono
                    if st["prev_delta"] is not None:
                        st["jitter_s"] = 0.8 * st["jitter_s"] + 0.2 * abs(delta - st["prev_delta"])
                    st["prev_delta"] = delta
            if tcp in rlist:
                try:
                    chunk = tcp.recv(1024)
                except (BlockingIOError, InterruptedError):
                    chunk = None
                if chunk == b"":
                    break
                if chunk:
                    done_buf += chunk
                    if b"\n" in done_buf:
                        done_line = done_buf.decode("utf-8", errors="replace").strip()
                        break

        # Drain any trailing UDP packets in flight for 60 ms.
        drain_end = time.monotonic() + 0.06
        while time.monotonic() < drain_end:
            if not select.select([rx], [], [], 0.02)[0]:
                break
            try:
                data = rx.recv(4096)
            except OSError:
                break
            if len(data) >= _PROBE_HDR.size:
                magic, _seq, step_idx, _sm = _PROBE_HDR.unpack_from(data)
                if magic == PROBE_MAGIC and step_idx in per_step:
                    st = per_step[step_idx]
                    st["recv"] += 1
                    st["bytes"] += len(data)
                    st["t1"] = time.monotonic()

        if not done_line and done_buf:
            done_line = done_buf.decode("utf-8", errors="replace").strip()
        sent_counts = []
        if done_line.startswith("PROBE_DONE "):
            sent_counts = [int(x) for x in done_line.split()[1].split(",") if x]

        step_results = []
        for idx, target_k in enumerate(steps_kbps):
            st = per_step[idx]
            sent = sent_counts[idx] if idx < len(sent_counts) else st["recv"]
            dur = (st["t1"] - st["t0"]) if (st["t0"] is not None and st["t1"] is not None and st["t1"] > st["t0"]) else PROBE_STEP_SECS
            rx_kbps = (st["bytes"] * 8.0) / max(0.05, dur) / 1000.0
            loss_pct = max(0.0, 100.0 * (sent - st["recv"]) / float(sent)) if sent > 0 else 0.0
            step_results.append({
                "target_kbps": target_k,
                "sent": sent,
                "recv": st["recv"],
                "rx_kbps": round(rx_kbps, 1),
                "loss_pct": round(loss_pct, 2),
                "jitter_ms": round(st["jitter_s"] * 1000.0, 2),
            })

        rec = recommend_settings(step_results, ts_info)
        rtt_ms = ts_info["rtt_ms"] if ts_info.get("rtt_ms") is not None else tcp_rtt_ms
        if ts_info.get("mode") == "derp":
            link_tag = f"Tailscale DERP({ts_info.get('derp') or '?'})"
        elif ts_info.get("mode") == "direct":
            link_tag = "Tailscale Direct"
        else:
            link_tag = "Direct/LAN"
        summary = (
            f"{link_tag} ({rtt_ms:.0f} ms) · "
            f"Est. {rec['measured_kbps'] / 1000.0:.1f} Mbps ({rec['loss_pct']:.1f}% loss) → "
            f"Recommended: {rec['recommended_label']} @ {rec['recommended_fps']} fps"
            + (" (Adaptive ON)" if rec["adaptive_recommended"] else "")
        )
        return {
            "ok": True,
            "summary": summary,
            "rtt_ms": round(rtt_ms, 1),
            "pkt_size": pkt_size,
            "tailscale": ts_info,
            "steps": step_results,
            **rec,
        }
    except Exception as e:
        return {"ok": False, "error": str(e), "tailscale": ts_info}
    finally:
        try:
            tcp.close()
        except Exception:
            pass
        try:
            rx.close()
        except Exception:
            pass


def _read_local_cert_fp(directory: str) -> str:
    cert_path = os.path.join(directory, "client_cert.pem")
    if not os.path.exists(cert_path):
        return ""
    try:
        import base64
        import hashlib
        with open(cert_path, "r", encoding="utf-8") as f:
            pem = f.read()
        m = re.search(r"-----BEGIN CERTIFICATE-----\s*(.*?)\s*-----END CERTIFICATE-----", pem, re.S)
        if not m:
            return ""
        der = base64.b64decode(re.sub(r"\s+", "", m.group(1)))
        return hashlib.sha256(der).hexdigest().upper()
    except Exception:
        return ""


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="LinuxPlay Link & Recommended Bitrate Checker")
    ap.add_argument("host_ip", help="Host IP or Tailscale IP")
    ap.add_argument("--pin", default="", help="6-digit host PIN (if no client_cert.pem)")
    ap.add_argument("--port", type=int, default=TCP_HANDSHAKE_PORT)
    args = ap.parse_args()
    here = os.path.dirname(os.path.abspath(__file__))
    fp = _read_local_cert_fp(here)
    res = run_client_probe(args.host_ip, cert_fp=fp, pin=args.pin, port=args.port)
    if res.get("ok"):
        print(res["summary"])
        for s in res["steps"]:
            print(f"  step {s['target_kbps']:5d} kbps: recv {s['recv']:4d}/{s['sent']:<4d} "
                  f"({s['rx_kbps']:7.1f} kbps, loss {s['loss_pct']:4.1f}%, jitter {s['jitter_ms']:.1f} ms)")
    else:
        print(f"Probe failed: {res.get('error')}")
        sys.exit(1)
