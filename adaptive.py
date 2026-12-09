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

    DECREASE_COOLDOWN = 2.0
    INCREASE_CLEAN_SECS = 8.0
    INCREASE_STEP_SECS = 8.0
    SOFT_CAP_PROBE_SECS = 30.0
    FPS_UP_CLEAN_SECS = 8.0
    MIN_CHANGE_FRAC = 0.15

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
            self.target_kbps = min(self.max_kbps, max(self.min_kbps, min(12000, self.max_kbps)))
        else:
            self.target_kbps = self.max_kbps
        self.target_fps = self.max_fps

        t = time.monotonic() if now is None else now
        self._last_decrease = 0.0
        self._last_increase = t
        self._clean_since = t
        self._rtt_baseline = 0.0
        self._rtt_spike_streak = 0
        self._soft_cap_kbps = self.max_kbps
        self._soft_cap_set_at = t
        self._low_fps_ticks = 0
        self._applied_kbps = self.target_kbps
        self._applied_fps = self.target_fps
        self.state = "steady"            # "steady" | "backing-off" | "ramping"

    def update(self, *, loss_pct: float = 0.0, freeze_ms: float = 0.0,
               rtt_ms: float = 0.0, jitter_ms: float = 0.0,
               rx_kbps: float = 0.0, now: float | None = None):
        """Process one telemetry sample.

        Returns `(new_kbps, new_fps)` when the encoder should be updated, or
        `None` if the current settings should be held.

        Note: on AMD `vah265enc`, each `bitrate` property mutation forces a new
        IDR keyframe, so we ignore single-packet Wi-Fi AWDL RTT/jitter blips,
        remember a soft ceiling after real loss, and ramp calmly.
        """
        t = time.monotonic() if now is None else now

        # Track a slow minimum RTT baseline to detect sustained bufferbloat
        # (requiring 2+ consecutive spikes so a single Wi-Fi scan doesn't fire).
        if rtt_ms > 0.0:
            if self._rtt_baseline <= 0.0 or rtt_ms < self._rtt_baseline:
                self._rtt_baseline = rtt_ms
            else:
                self._rtt_baseline = 0.99 * self._rtt_baseline + 0.01 * rtt_ms
            if rtt_ms > max(self._rtt_baseline * 2.0 + 40.0, 120.0):
                self._rtt_spike_streak += 1
            else:
                self._rtt_spike_streak = 0

        sustained_rtt_spike = self._rtt_spike_streak >= 2
        severe = (loss_pct >= 3.0) or (freeze_ms >= 250.0)
        moderate = (loss_pct >= 1.0) or (freeze_ms >= 100.0) or sustained_rtt_spike

        if severe or moderate:
            self._clean_since = t
            if t - self._last_decrease >= self.DECREASE_COOLDOWN:
                prev = self.target_kbps
                factor = 0.75 if severe else 0.85
                self.target_kbps = max(self.min_kbps, int(prev * factor))
                # Real packet loss/freeze near the upper end establishes a soft
                # ceiling so we don't slam into a Wi-Fi/WAN wall every 12 s,
                # without trapping recovery after a brief deep outage.
                if (loss_pct >= 1.0 or freeze_ms >= 100.0) and prev >= self.max_kbps * 0.5:
                    floor_cap = max(self.min_kbps, int(self.max_kbps * 0.5))
                    self._soft_cap_kbps = max(floor_cap, min(self._soft_cap_kbps, int(prev * 0.85)))
                    self._soft_cap_set_at = t
                self._last_decrease = t
                self.state = "backing-off"
        else:
            clean_for = t - self._clean_since
            # After 30 s of clean link, gently raise the soft ceiling toward max.
            if (self._soft_cap_kbps < self.max_kbps
                    and clean_for >= self.SOFT_CAP_PROBE_SECS
                    and t - self._soft_cap_set_at >= self.SOFT_CAP_PROBE_SECS):
                self._soft_cap_kbps = min(
                    self.max_kbps,
                    self._soft_cap_kbps + max(2000, int(self._soft_cap_kbps * 0.15)),
                )
                self._soft_cap_set_at = t

            ceiling = min(self.max_kbps, self._soft_cap_kbps)
            if (clean_for >= self.INCREASE_CLEAN_SECS
                    and t - self._last_increase >= self.INCREASE_STEP_SECS
                    and self.target_kbps < ceiling):
                step = max(800, int(self.target_kbps * 0.15))
                self.target_kbps = min(ceiling, self.target_kbps + step)
                self._last_increase = t
                self.state = "ramping"
            elif self.target_kbps >= ceiling:
                self.state = "steady"

        # FPS fallback on absolute kbps (not fraction of a 30M LAN ceiling):
        # 10+ Mbps H.265 is plenty for 60 fps; only step down below 4.5 Mbps.
        if self.target_kbps < 4500:
            self._low_fps_ticks += 1
        else:
            self._low_fps_ticks = 0

        want_fps = self.target_fps
        if self._low_fps_ticks >= 2:
            if self.target_kbps < 2800:
                want_fps = min(self.max_fps, max(self.min_fps, 30))
            else:
                want_fps = min(self.max_fps, max(self.min_fps, 45))
        elif (t - self._clean_since) >= self.FPS_UP_CLEAN_SECS:
            if self.target_kbps >= 6000:
                want_fps = self.max_fps
            elif self.target_kbps >= 4000 and self.target_fps < min(self.max_fps, 45):
                want_fps = min(self.max_fps, 45)
        self.target_fps = want_fps

        kbps_diff = abs(self.target_kbps - self._applied_kbps) / float(max(1, self._applied_kbps))
        fps_changed = self.target_fps != self._applied_fps
        ceiling = min(self.max_kbps, self._soft_cap_kbps)
        if kbps_diff >= self.MIN_CHANGE_FRAC or fps_changed or (
            self.target_kbps == self.min_kbps and self._applied_kbps != self.min_kbps
        ) or (
            self.target_kbps == ceiling and self._applied_kbps != ceiling and kbps_diff >= 0.05
        ):
            self._applied_kbps = self.target_kbps
            self._applied_fps = self.target_fps
            return (self.target_kbps, self.target_fps)
        return None
