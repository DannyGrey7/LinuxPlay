#!/usr/bin/env python3
"""Live AIMD adaptive bitrate + FPS fallback controller for LinuxPlay.

Driven by periodic client->host FEEDBACK telemetry (loss %, freeze ms,
receive kbps) plus host-measured RTT/jitter. Outputs live target (kbps, fps)
updates for `gst_encoder.py` (zero-restart `vah265enc`/`vah264enc` + `videorate`).
"""
import time


class AdaptiveController:
    """AIMD bitrate controller with hysteresis-gated FPS fallback (60 -> 45 -> 30).

    Congestion cuts bitrate promptly (multiplicative decrease); sustained clean
    windows ramp it back toward `max_kbps` (additive/gentle increase). FPS steps
    down only when bitrate falls below 40% of `max_kbps` so text stays sharp on
    slow Tailscale/Internet links, and recovers only with hysteresis.
    """

    DECREASE_COOLDOWN = 1.5
    INCREASE_CLEAN_SECS = 4.0
    INCREASE_STEP_SECS = 3.0
    FPS_UP_CLEAN_SECS = 5.0
    MIN_CHANGE_FRAC = 0.08

    def __init__(self, max_kbps: int, max_fps: int, net_mode: str = "lan",
                 min_kbps: int = 1500, min_fps: int = 30, now: float | None = None):
        self.max_kbps = max(1500, int(max_kbps))
        self.min_kbps = min(self.max_kbps, max(500, int(min_kbps)))
        self.max_fps = max(15, int(max_fps))
        self.min_fps = min(self.max_fps, max(15, int(min_fps)))
        self.net_mode = (net_mode or "lan").lower()

        # On VPN/Internet start conservatively so a slow uplink isn't flooded
        # during the first second, then ramp up quickly if clean.
        if self.net_mode == "vpn":
            self.target_kbps = min(self.max_kbps, max(self.min_kbps, min(10000, self.max_kbps)))
        else:
            self.target_kbps = self.max_kbps
        self.target_fps = self.max_fps

        t = time.monotonic() if now is None else now
        self._last_decrease = 0.0
        self._last_increase = t
        self._clean_since = t
        self._rtt_baseline = 0.0
        self._low_ratio_ticks = 0
        self._applied_kbps = self.target_kbps
        self._applied_fps = self.target_fps
        self.state = "steady"            # "steady" | "backing-off" | "ramping"

    def update(self, *, loss_pct: float = 0.0, freeze_ms: float = 0.0,
               rtt_ms: float = 0.0, jitter_ms: float = 0.0,
               rx_kbps: float = 0.0, now: float | None = None):
        """Process one telemetry sample.

        Returns `(new_kbps, new_fps)` when the encoder should be updated, or
        `None` if the current settings should be held.
        """
        t = time.monotonic() if now is None else now

        # Track a slow minimum RTT baseline to detect bufferbloat / delay spikes.
        if rtt_ms > 0.0:
            if self._rtt_baseline <= 0.0 or rtt_ms < self._rtt_baseline:
                self._rtt_baseline = rtt_ms
            else:
                self._rtt_baseline = 0.98 * self._rtt_baseline + 0.02 * rtt_ms

        rtt_spike = (self._rtt_baseline > 0.0 and rtt_ms > 0.0
                     and rtt_ms > max(self._rtt_baseline * 1.6 + 25.0, 90.0))

        severe = (loss_pct >= 2.0) or (freeze_ms >= 300.0)
        moderate = (loss_pct >= 0.5) or (freeze_ms >= 80.0) or (jitter_ms >= 40.0) or rtt_spike

        if severe or moderate:
            self._clean_since = t
            if t - self._last_decrease >= self.DECREASE_COOLDOWN:
                factor = 0.72 if severe else 0.85
                self.target_kbps = max(self.min_kbps, int(self.target_kbps * factor))
                self._last_decrease = t
                self.state = "backing-off"
        else:
            clean_for = t - self._clean_since
            if (clean_for >= self.INCREASE_CLEAN_SECS
                    and t - self._last_increase >= self.INCREASE_STEP_SECS
                    and self.target_kbps < self.max_kbps):
                step = max(400, int(self.target_kbps * 0.12))
                self.target_kbps = min(self.max_kbps, self.target_kbps + step)
                self._last_increase = t
                self.state = "ramping"
            elif self.target_kbps >= self.max_kbps:
                self.state = "steady"

        # FPS fallback with hysteresis: only reduce FPS when bitrate is squeezed
        # below 40% of ceiling so text stays legible on slow links.
        ratio = self.target_kbps / float(self.max_kbps)
        if ratio < 0.40 or self.target_kbps < 4500:
            self._low_ratio_ticks += 1
        else:
            self._low_ratio_ticks = 0

        want_fps = self.target_fps
        if self._low_ratio_ticks >= 2:
            if ratio < 0.25 or self.target_kbps < 2500:
                want_fps = min(self.max_fps, max(self.min_fps, 30))
            elif ratio < 0.40 or self.target_kbps < 4500:
                want_fps = min(self.max_fps, max(self.min_fps, 45))
        elif (t - self._clean_since) >= self.FPS_UP_CLEAN_SECS:
            if ratio >= 0.55 and self.target_kbps >= 5500:
                want_fps = self.max_fps
            elif ratio >= 0.37 and self.target_kbps >= 3500 and self.target_fps < min(self.max_fps, 45):
                want_fps = min(self.max_fps, 45)
        self.target_fps = want_fps

        kbps_diff = abs(self.target_kbps - self._applied_kbps) / float(max(1, self._applied_kbps))
        fps_changed = self.target_fps != self._applied_fps
        if kbps_diff >= self.MIN_CHANGE_FRAC or fps_changed or (
            self.target_kbps == self.min_kbps and self._applied_kbps != self.min_kbps
        ) or (
            self.target_kbps == self.max_kbps and self._applied_kbps != self.max_kbps
        ):
            self._applied_kbps = self.target_kbps
            self._applied_fps = self.target_fps
            return (self.target_kbps, self.target_fps)
        return None
