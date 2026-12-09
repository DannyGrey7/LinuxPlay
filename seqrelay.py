#!/usr/bin/env python3
"""Sequence numbers on the video datagrams, so the client can undo reordering.

On 2026-10-20 the Mac's Wi-Fi delivered 2-13% of the host's video datagrams
out of order (retransmissions arriving up to ~17 ms and 127 datagrams late)
while losing almost none. FFmpeg's TS demuxer reports any out-of-order
datagram as a continuity error, so the client's keyframe gate froze the
picture until the next keyframe: 75% of the time frozen (fix-plan 27).

Host: ffmpeg sends its MPEG-TS to 127.0.0.1, and `seqrelay.py send` (its own
process, so the host's GUI can never hold up video) puts each datagram
behind a 12-byte RTP header (RFC 3550, payload type 33 = MP2T) and sends it
on. ffmpeg's rtp_mpegts muxer can't do this: it fills every RTP payload,
so it holds the tail of each frame until the next frame arrives.

Client: Reorderer puts the datagrams back in sequence order, waiting at most
`wait` seconds for a missing one, strips the header, and the unchanged UDP
mpegts decoder reads plain TS from loopback. Datagrams without an RTP
header (an older host) pass straight through.

    seqrelay.py send LISTEN_PORT DEST_HOST DEST_PORT
"""
import logging
import os
import random
import socket
import struct
import sys
import threading
import time

RTP_HEADER = 12
PT_MP2T = 33
_HDR = struct.Struct("!BBHII")          # V/P/X/CC, M/PT, sequence, timestamp, SSRC


def rtp_packet(seq, timestamp, ssrc, payload):
    return _HDR.pack(0x80, PT_MP2T, seq & 0xFFFF, timestamp & 0xFFFFFFFF, ssrc) + payload


def parse_rtp(data):
    """(seq, ssrc, payload) for an RTP/MP2T datagram, else None (plain TS starts 0x47)."""
    if len(data) < RTP_HEADER or data[0] >> 6 != 2 or data[1] & 0x7F != PT_MP2T:
        return None
    flags, _pt, seq, _ts, ssrc = _HDR.unpack_from(data)
    off = RTP_HEADER + 4 * (flags & 0x0F)
    if flags & 0x10 and len(data) >= off + 4:                 # header extension
        off += 4 + 4 * struct.unpack_from("!H", data, off + 2)[0]
    end = len(data)
    if flags & 0x20 and end > off:                            # padding
        end -= data[-1]
    if end < off:
        return None
    return seq, ssrc, data[off:end]


def _set_sockbuf(sock, opt, wanted):
    """Set SO_RCVBUF/SO_SNDBUF with graceful fallbacks (macOS maxsockbuf ~7 MiB)."""
    for sz in (wanted, 4 << 20, 2 << 20, 1 << 20):
        if sz > wanted:
            continue
        try:
            sock.setsockopt(socket.SOL_SOCKET, opt, sz)
            return sz
        except OSError:
            continue
    return 0


def run_sender(listen_port, dest_host, dest_port, pace_kbps=0):
    """Host side: number every datagram ffmpeg sends to 127.0.0.1:listen_port.

    When `pace_kbps > 0`, a lightweight token-bucket pacer spreads large IDR
    keyframe bursts (200-350 KB) across ~8-15 ms instead of blasting them in
    <1 ms and overflowing shallow ISP/Tailscale/DERP queues. Small P-frames
    fit inside the burst allowance and leave with zero added delay.
    """
    rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    _set_sockbuf(rx, socket.SO_RCVBUF, 8 << 20)
    rx.bind(("127.0.0.1", listen_port))
    rx.settimeout(1.0)
    family = socket.AF_INET6 if ":" in dest_host else socket.AF_INET
    tx = socket.socket(family, socket.SOCK_DGRAM)
    _set_sockbuf(tx, socket.SO_SNDBUF, 4 << 20)
    dest = (dest_host, dest_port)
    seq = random.getrandbits(16)
    ssrc = random.getrandbits(32)
    parent = os.getppid()

    # Token bucket: pace at 1.5x target bitrate (headroom for VBR peaks) with a
    # 12 KB burst allowance so normal P-frames go out immediately.
    pace_bps = max(0.0, float(pace_kbps) * 1000.0 * 1.5 / 8.0) if pace_kbps else 0.0
    burst_bytes = 12 * 1024.0
    tokens = burst_bytes
    last_t = time.monotonic()

    while True:
        try:
            data = rx.recv(65536)
        except socket.timeout:
            if os.getppid() != parent:                  # the host is gone: so are we
                return
            continue
        now = time.monotonic()
        if pace_bps > 0.0:
            tokens = min(burst_bytes, tokens + (now - last_t) * pace_bps)
            last_t = now
            pkt_len = len(data) + RTP_HEADER
            if tokens < pkt_len:
                need = (pkt_len - tokens) / pace_bps
                if need > 0.0002:
                    time.sleep(min(need, 0.02))
                    now = time.monotonic()
                    tokens = min(burst_bytes, tokens + (now - last_t) * pace_bps)
                    last_t = now
            tokens = max(0.0, tokens - pkt_len)
        ts = int(now * 90000)
        try:
            tx.sendto(rtp_packet(seq, ts, ssrc, data), dest)
        except OSError:
            pass                                        # like overrun_nonfatal: keep going
        seq = (seq + 1) & 0xFFFF


class Reorderer:
    """Client side: RTP datagrams back in sequence order, as plain TS.

    push() returns what can go to the decoder now; due() releases what has
    waited `wait` seconds for a datagram that never came. Counters:
      reordered  gaps filled by a datagram that arrived late
      skipped    datagrams given up on after `wait` (lost, or later still)
      late       datagrams that arrived after they had been given up on
      plain      datagrams without an RTP header, passed through
    """

    # Require a long sequential run of "old" datagrams before resyncing on the
    # same SSRC — a real sender restart always picks a fresh SSRC, whereas WAN
    # or Tailscale DERP stalls can deliver >16 late datagrams in a burst.
    RESYNC_AFTER = 64

    def __init__(self, wait=0.05, depth=1024):
        self.wait = wait
        self.depth = depth
        self.expected = None
        self.ssrc = None
        self.held = {}
        self.gap_since = None
        self._behind_run = 0
        self._behind_last = None
        self.received = self.reordered = self.skipped = self.late = self.plain = 0

    def set_wait(self, wait):
        self.wait = max(0.02, min(0.25, float(wait)))

    def deadline(self):
        return None if self.gap_since is None else self.gap_since + self.wait

    def _drain(self, out):
        while self.expected in self.held:
            out.append(self.held.pop(self.expected)[0])
            self.expected = (self.expected + 1) & 0xFFFF
        # The next missing datagram has been missing since the first datagram
        # after it arrived: each gap gets its own `wait`, however the late
        # ones overlap inside a burst.
        self.gap_since = min(t for _p, t in self.held.values()) if self.held else None

    def _flush_all(self, out):
        for seq in sorted(self.held, key=lambda s: (s - self.expected) & 0xFFFF):
            out.append(self.held.pop(seq)[0])
        self.gap_since = None

    def push(self, data, now):
        rtp = parse_rtp(data)
        if rtp is None:
            self.plain += 1
            return [data]
        seq, ssrc, payload = rtp
        self.received += 1
        out = []
        if ssrc != self.ssrc:                          # first datagram, or a new sender
            self._flush_all(out)
            self.ssrc, self.expected, self._behind_run = ssrc, seq, 0
        d = (seq - self.expected) & 0xFFFF
        if d == 0:
            self._behind_run = 0
            out.append(payload)
            self.expected = (seq + 1) & 0xFFFF
            if self.held:
                self.reordered += 1
                self._drain(out)
        elif d < 0x8000:                                # ahead: something is missing
            self._behind_run = 0
            if seq not in self.held:
                self.held[seq] = (payload, now)
            else:
                self.late += 1                          # a duplicate
            if self.gap_since is None:
                self.gap_since = now
            if len(self.held) > self.depth:
                out += self._give_up(now)
        else:                                           # behind: already given up on
            self.late += 1
            if self._behind_last is not None and ((seq - self._behind_last) & 0xFFFF) == 1:
                self._behind_run += 1
            else:
                self._behind_run = 1
            self._behind_last = seq
            if self._behind_run >= self.RESYNC_AFTER:
                self._flush_all(out)
                self.expected, self._behind_run, self._behind_last = (seq + 1) & 0xFFFF, 0, None
                out.append(payload)
        return out

    def _give_up(self, now):
        """Stop waiting for the missing datagram(s): resume at the oldest one held."""
        out = []
        oldest = min(self.held, key=lambda s: (s - self.expected) & 0xFFFF)
        self.skipped += (oldest - self.expected) & 0xFFFF
        self.expected = oldest
        self._drain(out)
        return out

    def due(self, now):
        out = []
        while self.held and (now - self.gap_since >= self.wait or len(self.held) > self.depth):
            out += self._give_up(now)
        return out


class ReorderRelay(threading.Thread):
    """Receive the video port, restore order, hand plain TS to 127.0.0.1:forward_port."""

    REPORT_SECS = 60.0

    def __init__(self, listen_port, forward_port, wait=0.05, depth=1024, name="Video"):
        super().__init__(daemon=True, name=f"{name}-reorder")
        self.label = name
        self.forward = ("127.0.0.1", forward_port)
        self.order = Reorderer(wait=wait, depth=depth)
        # No SO_REUSEADDR/PORT: two sockets on one unicast port split the
        # datagrams between them, so a taken port must fail here, loudly.
        self.rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            _set_sockbuf(self.rx, socket.SO_RCVBUF, 8 << 20)
            self.rx.bind(("0.0.0.0", listen_port))
        except OSError:
            self.rx.close()
            raise
        self.tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        _set_sockbuf(self.tx, socket.SO_SNDBUF, 4 << 20)
        self._stop = threading.Event()
        self._said_mode = False

    def set_wait(self, wait):
        self.order.set_wait(wait)

    def stats_snapshot(self):
        o = self.order
        return (o.received, o.reordered, o.skipped, o.late)

    def _send(self, datagrams):
        for d in datagrams:
            try:
                self.tx.sendto(d, self.forward)
            except OSError:
                pass                    # the decoder is reopening; it waits for a keyframe anyway

    def run(self):
        o = self.order
        last_report = time.monotonic()
        seen = (0, 0, 0)
        while not self._stop.is_set():
            dl = o.deadline()
            now = time.monotonic()
            self.rx.settimeout(0.5 if dl is None else max(0.0005, dl - now))
            try:
                batch = [self.rx.recv(65536)]
            except socket.timeout:
                batch = []
            except OSError:
                if self._stop.is_set():
                    break
                time.sleep(0.05)
                continue
            # Take everything already queued before giving up on a gap: after
            # a stall (this thread shares the GIL with the decoder and Qt) the
            # missing datagram may be sitting in the socket.
            if batch:
                self.rx.setblocking(False)
                try:
                    while len(batch) < 4096:
                        batch.append(self.rx.recv(65536))
                except (BlockingIOError, InterruptedError):
                    pass
                except OSError:
                    if self._stop.is_set():
                        break
            for data in batch:
                self._send(o.push(data, time.monotonic()))
            if batch and not self._said_mode:
                self._said_mode = True
                logging.info("%s: the host %s.", self.label,
                             "numbers its datagrams (RTP) — late ones are put back in order"
                             if o.received else "sends plain MPEG-TS (no reordering)")
            now = time.monotonic()
            self._send(o.due(now))
            if now - last_report >= self.REPORT_SECS:
                cur = (o.reordered, o.skipped, o.late)
                d = [a - b for a, b in zip(cur, seen)]
                if any(d):
                    logging.info("%s: %d gaps filled by late datagrams, %d datagrams given up, "
                                 "%d too late in the last %.0fs.", self.label, d[0], d[1], d[2],
                                 now - last_report)
                seen, last_report = cur, now

    def stop(self):
        self._stop.set()
        for s in (self.rx, self.tx):
            try:
                s.close()
            except OSError:
                pass


if __name__ == "__main__":
    if len(sys.argv) in (5, 6) and sys.argv[1] == "send":
        try:
            pace = (int(sys.argv[5]) if len(sys.argv) == 6
                    else int(os.environ.get("LINUXPLAY_PACE_KBPS", "0") or "0"))
            run_sender(int(sys.argv[2]), sys.argv[3], int(sys.argv[4]), pace_kbps=pace)
        except KeyboardInterrupt:
            pass
    else:
        sys.exit(__doc__.rsplit("\n\n", 1)[-1])
