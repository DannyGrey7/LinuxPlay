#!/usr/bin/env python3
"""xdg-desktop-portal ScreenCast negotiation + PipeWire feeder for LinuxPlay.

Negotiates a screen-cast session over D-Bus (pure-python jeepney client),
then bridges each captured monitor into the existing FFmpeg encode chain:

    gst-launch-1.0 -q pipewiresrc path=<node> ! videoconvert !
        video/x-raw,format=BGRx,width=W,height=H ! fdsink sync=false
        -> (stdout) ->  ffmpeg -f rawvideo -pix_fmt bgr0 -i -

Works on KDE Plasma, GNOME and wlroots compositors. The compositor shows a
screen-share permission dialog on first use; approval can be persisted by
the portal (restore token stored in ~/.config/linuxplay/).
"""
import functools
import json
import logging
import os
import secrets
import time

from jeepney import DBusAddress, MatchRule, new_method_call
from jeepney.low_level import HeaderFields, MessageType

PORTAL_DEST = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
SCREENCAST_IFACE = "org.freedesktop.portal.ScreenCast"
REQUEST_IFACE = "org.freedesktop.portal.Request"

RESTORE_PATH = os.path.join(
    os.path.expanduser("~"), ".config", "linuxplay", "portal_restore.json"
)

MONITOR = 1          # source type bitmask
CURSOR_EMBEDDED = 2  # cursor is drawn into the buffers
PERSISTENT = 2       # persist_mode: portal may store a restore token

# A portal request answered slower than this had a person in the loop: the
# share dialog was on screen. KDE never rejects an unusable restore token —
# per the spec it "is ignored and the user will be prompted normally" — so
# the time it took is the only sign that a prompt happened.
DIALOG_SECS = 3.0


def gst_element_available(name) -> bool:
    import shutil, subprocess
    if not shutil.which("gst-launch-1.0"):
        return False
    try:
        out = subprocess.run(
            ["gst-inspect-1.0", name],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
        )
        return out.returncode == 0
    except Exception:
        return False


def gst_pipewiresrc_available() -> bool:
    return gst_element_available("pipewiresrc")


@functools.lru_cache(maxsize=1)
def gpu_feeder_enabled() -> bool:
    """The GPU feeder is used unless LINUXPLAY_PORTAL_GPU=0; it needs GStreamer's VA plugin.

    The va plugin only registers vapostproc when the VA driver can post-process,
    so the element being there is the driver check.
    """
    return os.environ.get("LINUXPLAY_PORTAL_GPU", "1") != "0" and gst_element_available("vapostproc")


def nv12_frame_dims(w, h):
    """The frame GStreamer writes for NV12 w x h: rows padded to 4 bytes, rows even.

    ffmpeg's rawvideo reader expects packed rows, so the encoder reads this size
    and crops back to w x h (2194 wide arrives as 2196: 4,064,796 bytes a frame).
    """
    return (w + 3) // 4 * 4, (h + 1) // 2 * 2


def _load_restore_token():
    try:
        with open(RESTORE_PATH, "r") as f:
            return json.load(f).get("restore_token")
    except Exception:
        return None


def _save_restore_token(token):
    try:
        os.makedirs(os.path.dirname(RESTORE_PATH), exist_ok=True)
        with open(RESTORE_PATH, "w") as f:
            json.dump({"restore_token": token}, f)
        os.chmod(RESTORE_PATH, 0o600)
    except Exception as e:
        logging.debug("Could not persist portal restore token: %s", e)


def _clear_restore_token():
    try:
        if os.path.exists(RESTORE_PATH):
            os.remove(RESTORE_PATH)
    except Exception:
        pass


class _RestoreTokenRejected(Exception):
    """The portal accepted a restore token, then failed the Start request."""


def parse_framerate(value, default=60):
    """Framerate both the encoder and the feeder must agree on.

    Accepts what the encoder side tolerates ('30', '29.97') instead of raising
    inside stream startup, where the failure is swallowed and retried forever.
    """
    try:
        fps = float(str(value).strip())
    except Exception:
        return default
    return int(fps) if fps > 0 else default


class PortalCapture:
    """One ScreenCast session, kept alive across client reconnects."""

    def __init__(self):
        self.conn = None
        self.session = None
        self.streams = []   # [{"node", "w", "h", "x", "y"}]
        # Set while a request that may show the share dialog is pending, so
        # the host can tell its client why the screen is still black.
        self.waiting_since = None
        self.last_request_secs = 0.0

    # ── low-level helpers ────────────────────────────────────────────
    def _portal_obj(self):
        return DBusAddress(PORTAL_PATH, bus_name=PORTAL_DEST, interface=SCREENCAST_IFACE)

    def _call(self, method, signature, body, timeout):
        msg = new_method_call(self._portal_obj(), method, signature, body)
        return self.conn.send_and_get_reply(msg, timeout=timeout)

    def _request(self, method, signature, body, timeout, path, dialog_timeout):
        """Make a request and wait for its Response signal (timed, for the log).

        The jeepney filter is registered *before* the method call: a blocking
        connection routes inbound messages only to matching filters while it
        waits for the reply, so a Response that arrives first (instant
        denials, restore-token reconnects) would otherwise be dropped and the
        wait would run out its full timeout.
        """
        rule = MatchRule(type="signal", interface=REQUEST_IFACE,
                         member="Response", path=path)
        t0 = time.monotonic()
        try:
            with self.conn.filter(rule) as queue:
                self._call(method, signature, body, timeout)
                return self._wait_response(path, queue, dialog_timeout)
        finally:
            self.last_request_secs = time.monotonic() - t0

    def _wait_response(self, request_path, queue, timeout):
        """Wait for the portal Response signal on a specific request path."""
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Timed out waiting for portal response on {request_path}")
            try:
                msg = self.conn.recv_until_filtered(queue, timeout=remaining)
            except TimeoutError:
                raise TimeoutError(
                    f"Timed out waiting for portal response on {request_path}") from None
            if (msg.header.message_type == MessageType.signal
                    and msg.header.fields.get(HeaderFields.interface) == REQUEST_IFACE
                    and msg.header.fields.get(HeaderFields.member) == "Response"
                    and msg.header.fields.get(HeaderFields.path) == request_path):
                def _unwrap(v):
                    return v[1] if isinstance(v, tuple) and len(v) == 2 and isinstance(v[0], str) else v
                code, results = msg.body[0], msg.body[1]
                return code, {k: _unwrap(v) for k, v in results.items()}

    def _add_match(self):
        rule = MatchRule(type="signal", interface=REQUEST_IFACE)
        dbus_obj = DBusAddress("/org/freedesktop/DBus", bus_name="org.freedesktop.DBus",
                               interface="org.freedesktop.DBus")
        msg = new_method_call(dbus_obj, "AddMatch", "s", (rule.serialise(),))
        self.conn.send_and_get_reply(msg, timeout=10)

    def _close_portal_session(self):
        """Close the ScreenCast session on org.freedesktop.portal.Session."""
        if not (self.conn and self.session):
            return
        try:
            sess_obj = DBusAddress(self.session, bus_name=PORTAL_DEST,
                                   interface="org.freedesktop.portal.Session")
            msg = new_method_call(sess_obj, "Close", "", ())
            self.conn.send_and_get_reply(msg, timeout=5)
        except Exception:
            pass

    # ── negotiation ──────────────────────────────────────────────────
    def _reset_session(self):
        """Forget a failed negotiation so the next call prompts again.

        self.session is set as soon as CreateSession succeeds, so leaving it
        in place after a later failure (declined dialog, failed Start) would
        make every subsequent ensure() return True immediately with empty
        streams — the portal path would never ask again until a host restart.
        """
        self._close_portal_session()
        self.session = None
        self.streams = []
        if self.conn:
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = None

    def _open_connection(self):
        from jeepney.io.blocking import open_dbus_connection
        self.conn = open_dbus_connection(bus="SESSION")
        self._add_match()

    def ensure(self, multiple=True, timeout_dialog=120):
        if self.session is not None:
            return True
        self._reset_session()
        self._open_connection()
        restore_token = _load_restore_token()
        if restore_token:
            logging.info("Portal: reusing the saved restore token — no share dialog expected.")
        else:
            logging.info("Portal: no saved restore token — the share dialog will appear "
                         "on the host; someone has to approve it there.")
        if restore_token:
            try:
                return self._negotiate(restore_token, multiple, timeout_dialog)
            except _RestoreTokenRejected as e:
                # Seen with KWin: SelectSources accepts the token, Start then
                # fails, and the stale token is never cleared — so every retry
                # fails the same way until the host restarts.
                logging.info("Portal restore token failed at Start (%s) — "
                             "clearing it and asking again.", e)
                _clear_restore_token()
                self._reset_session()
                self._open_connection()
            except Exception:
                self._reset_session()
                raise
        try:
            return self._negotiate(None, multiple, timeout_dialog)
        except Exception:
            self._reset_session()
            raise

    def _negotiate(self, restore_token, multiple, timeout_dialog):
        sender = (self.conn.unique_name or ":0")[1:].replace(".", "_")
        session_token = "linuxplay" + secrets.token_hex(4)

        # The portal spec requires a unique handle_token per request;
        # reusing one path across CreateSession/SelectSources/Start makes
        # Response matching (and restore tokens) unreliable on some backends.
        def request_path():
            tok = "lp" + secrets.token_hex(4)
            return tok, f"/org/freedesktop/portal/desktop/request/{sender}/{tok}"

        # 1. CreateSession
        tok, path = request_path()
        code, results = self._request(
            "CreateSession", "a{sv}",
            ({
                "handle_token": ("s", tok),
                "session_handle_token": ("s", session_token),
            },),
            timeout=10, path=path, dialog_timeout=15,
        )
        logging.debug("CreateSession requested on %s", path)
        if code != 0:
            raise RuntimeError(f"CreateSession failed (code {code})")
        self.session = results.get("session_handle")
        if not self.session:
            raise RuntimeError("Portal did not return a session handle")
        logging.info("Portal session: %s", self.session)

        # 2. SelectSources (monitors, cursor embedded, persist approval)
        def _select_sources(use_restore):
            tok, path = request_path()
            options = {
                "handle_token": ("s", tok),
                "types": ("u", MONITOR),
                "multiple": ("b", multiple),
                "cursor_mode": ("u", CURSOR_EMBEDDED),
                "persist_mode": ("u", PERSISTENT),
            }
            if use_restore:
                options["restore_token"] = ("s", use_restore)
            return self._request("SelectSources", "oa{sv}", (self.session, options),
                                 timeout=15, path=path, dialog_timeout=timeout_dialog)

        self.waiting_since = time.monotonic()
        try:
            code, results = _select_sources(restore_token)
            prompt_secs = self.last_request_secs
            if code != 0 and restore_token:
                logging.info("Portal restore token no longer valid (code %s) — asking again.", code)
                _clear_restore_token()
                code, results = _select_sources(None)
                prompt_secs = self.last_request_secs
            if code != 0:
                raise RuntimeError(f"Screen selection declined (code {code})")

            new_token = results.get("restore_token")
            if new_token:
                _save_restore_token(new_token)

            # 3. Start (KDE shows its dialog here, GNOME during SelectSources)
            tok, path = request_path()
            code, results = self._request(
                "Start", "osa{sv}", (self.session, "", {"handle_token": ("s", tok)}),
                timeout=15, path=path, dialog_timeout=timeout_dialog,
            )
            prompt_secs = max(prompt_secs, self.last_request_secs)
        finally:
            self.waiting_since = None
        if code != 0:
            if restore_token:
                raise _RestoreTokenRejected(f"code {code}")
            raise RuntimeError(f"ScreenCast start declined (code {code})")

        if prompt_secs >= DIALOG_SECS:
            logging.info("Portal: the share dialog was shown and answered after %.0fs%s.",
                         prompt_secs, " — the saved restore token was not honoured"
                         if restore_token else "")
        elif restore_token:
            logging.info("Portal: restore token accepted — no dialog (answered in %.1fs).",
                         prompt_secs)

        # Some backends only hand out the restore token with the Start response.
        late_token = results.get("restore_token")
        if late_token and not new_token:
            _save_restore_token(late_token)
        if new_token or late_token:
            logging.info("Portal restore token saved — the share dialog should not appear again.")
        else:
            logging.info(
                "Portal did not issue a restore token; if the share dialog has a "
                "'remember' option, enable it to avoid future prompts."
            )

        # 4. Parse streams
        streams = results.get("streams") or []
        def _unwrap(v):
            return v[1] if isinstance(v, tuple) and len(v) == 2 and isinstance(v[0], str) else v
        for entry in streams:
            node, props = entry[0], entry[1]
            size = _unwrap(props.get("size")) or (0, 0)
            pos = _unwrap(props.get("position")) or (0, 0)
            self.streams.append({
                "node": int(node),
                "w": int(size[0]), "h": int(size[1]),
                "x": int(pos[0]), "y": int(pos[1]),
            })
        logging.info("Portal streams: %s", self.streams)
        if not self.streams:
            raise RuntimeError("Portal returned no streams")
        return True

    def match_stream(self, idx, monitor):
        """Match a detected monitor (w,h,ox,oy) to a portal stream."""
        w, h, ox, oy = monitor
        for s in self.streams:
            if (s["x"], s["y"]) == (ox, oy):
                return s
        if 0 <= idx < len(self.streams):
            return self.streams[idx]
        return self.streams[0] if self.streams else None

    def close(self):
        self._close_portal_session()
        self.session = None
        self.streams = []
        if self.conn:
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = None


def build_feeder_cmd(stream, fps=None, size=None, gpu=False):
    """gst-launch pipeline piping raw BGRx frames (gpu: NV12) of this stream to stdout.

    videoscale is not optional here: the portal reports the monitor's *logical*
    size (1707x1067 for a 2560x1600 panel at 150% scaling) while the node hands
    out buffers at the panel's own size (BGRA 2560x1600). videoconvert cannot
    rescale, so without a scaler the caps below can never be satisfied:
    pipewiresrc gives up with "no more input formats", the encoder is fed an
    empty pipe and the client shows a black screen. At 100% scaling the two
    sizes coincide, which is why this only bites on a scaled desktop.

    size is the stream size the host asked for (--resolution); the same scaling
    stage produces it, so a smaller stream costs nothing extra here.

    fps caps the rate the compositor pushes — a 120 Hz panel under damage can
    exceed the host's --framerate; drop-only means a slow compositor is never
    padded out with duplicate frames.

    gpu: vapostproc's sink takes DMA-BUF first, so KWin renders each frame
    straight into a GPU buffer instead of re-rendering the whole output and
    reading 33 MB back on its main thread (KWin 6.8, SHM casts). It then scales
    and converts to NV12 on the GPU. It also takes SHM buffers: a compositor
    that refuses DMA-BUF still negotiates.
    """
    w, h = size or (stream["w"], stream["h"])
    # fps absent = no rate cap; an unparseable value falls back to the same
    # 60 the encoder side uses, so both halves agree on what is valid.
    fps_i = parse_framerate(fps, 60) if fps else 0
    # 2:4:7:1 = limited range, BT.601 matrix, the source's own transfer and
    # primaries: swscale's untagged conversion, which the client assumes
    # (measured; "bt601" also converts the primaries and shifts reds/greens).
    caps = (f"video/x-raw,format=NV12,width={w},height={h},colorimetry=2:4:7:1" if gpu
            else f"video/x-raw,format=BGRx,width={w},height={h}")
    if fps_i:
        caps += f",framerate={fps_i}/1"
    # keepalive-time=200: resend the last buffer every 200 ms on a still desktop
    # so a lost packet never leaves the client frozen for tens of seconds waiting
    # for 30 more damage events (fix-plan 13). LINUXPLAY_KEEPALIVE_MS=0 disables.
    keepalive_ms = int(os.environ.get("LINUXPLAY_KEEPALIVE_MS", "200") or "0")
    cmd = ["gst-launch-1.0", "-q", "pipewiresrc", f"path={stream['node']}"]
    if keepalive_ms > 0:
        cmd.append(f"keepalive-time={keepalive_ms}")
    cmd.append("!")
    if fps_i:
        cmd += ["videorate", "drop-only=true", "!"]
    if gpu:
        cmd += ["vapostproc"]
    else:
        # n-threads: one thread spent ~10 ms a frame scaling a 4K panel (175%) to its
        # 2194x1234 logical size; four take ~2 ms, i.e. ~8 ms less latency a frame.
        cmd += ["videoconvert", "!", "videoscale", "n-threads=4"]
    cmd += ["!", caps, "!", "fdsink", "sync=false"]
    return cmd
