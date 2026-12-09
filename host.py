#!/usr/bin/env python3
import os
import errno
import subprocess
import argparse
import collections
import sys
import logging
import json
import time
import threading
import psutil
import socket
import atexit
import signal
import struct
import datetime
import platform as py_platform
import re
import secrets
import select
import base64
import hmac

from shutil import which
from seqrelay import RTP_HEADER

try:
    import hostlock
except Exception:              # pragma: no cover - the host runs without it
    hostlock = None

try:
    import gst_encoder
except Exception:
    gst_encoder = None

try:
    import adaptive as adaptive_mod
except Exception:
    adaptive_mod = None

try:
    import netprobe
except Exception:
    netprobe = None

from PyQt5.QtWidgets import (
    QApplication, QWidget, QVBoxLayout, QPlainTextEdit, QPushButton, QLabel, QHBoxLayout,
    QMessageBox
)
from PyQt5.QtGui import QFont, QPalette, QColor, QKeySequence
from PyQt5.QtCore import Qt, QTimer, QObject, pyqtSignal

UDP_VIDEO_PORT = 5000
# With RTP video (fix-plan 27) ffmpeg sends to 127.0.0.1 here (+ monitor
# index) and seqrelay numbers each datagram on its way to UDP_VIDEO_PORT.
VIDEO_RELAY_PORT = 25000
UDP_CONTROL_PORT = 7000
TCP_HANDSHAKE_PORT = 7001
UDP_CLIPBOARD_PORT = 7002
FILE_UPLOAD_PORT = 7003
UDP_HEARTBEAT_PORT = 7004
UDP_GAMEPAD_PORT = 7005
UDP_AUDIO_PORT = 6001

ACTIVE_CLIENT = None
ACTIVE_CLIENT_LOCK = threading.Lock()
PIN_LENGTH = 6
PIN_ROTATE_SECS = 30

# A wrong PIN must cost the sender something: after PIN_MAX_FAILURES bad
# attempts one address is refused for a doubling cool-off (30s -> 15min).
PIN_MAX_FAILURES = 3
PIN_LOCKOUT_BASE = 30.0
PIN_LOCKOUT_MAX  = 900.0

# How long the local user has to approve pairing a brand-new device (GUI hosts).
PAIR_APPROVAL_TIMEOUT = 45.0

# How long a GUI window waits for stop_all() before giving up and closing anyway
# (a wedged encoder or portal prompt must never make the window unclosable).
GUI_CLOSE_GRACE_SECS = 6.0

# How long the signal handler waits for the video-thread lock before finishing
# shutdown without it (see _signal_handler / stop_all).
SIGNAL_STOP_LOCK_TIMEOUT = 3.0

# Upper bound on one handshake message we will buffer from a peer.
HANDSHAKE_MSG_MAX = 65536

# How long the handshake reader waits for the rest of a message before calling
# it complete (TCP may split a ~1.7 KB proof or a two-line PIN request).
HANDSHAKE_TAIL_GRACE = 1.5

# A failing encoder is restarted with backoff instead of stopping the host.
STREAM_MAX_RESTARTS = 5
STREAM_RESTART_MAX_DELAY = 20.0
# A run that lasted this long ends a failure streak: five failures spread
# over a week are not "five in a row".
STREAM_HEALTHY_SECS = 60.0

DEFAULT_FPS = "30"
LEGACY_BITRATE = "8M"
DEFAULT_RES = "1920x1080"

# --resolution values that mean "stream each monitor at its own size".
NATIVE_RESOLUTION_ALIASES = ("", "native", "auto", "desktop", "off", "0", "0x0")

IS_LINUX   = py_platform.system() == "Linux"

HEARTBEAT_INTERVAL = 1.0
HEARTBEAT_TIMEOUT  = 10.0
RECONNECT_COOLDOWN = 2.0

try:
    from cryptography import x509
    from cryptography.x509.oid import NameOID
    from cryptography.hazmat.primitives import serialization, hashes
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.backends import default_backend
    HAVE_CRYPTO = True
except Exception:
    HAVE_CRYPTO = False

CA_CERT = "host_ca.pem"
CA_KEY  = "host_ca.key"
TRUSTED_DB = "trusted_clients.json"

def _chmod_600(path):
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass

def _harden_secret_files():
    """Best-effort 0600 on key material created by older versions."""
    for path in (CA_KEY, CA_CERT, TRUSTED_DB):
        if os.path.exists(path):
            _chmod_600(path)
    try:
        if os.path.isdir("issued_clients"):
            for entry in os.listdir("issued_clients"):
                d = os.path.join("issued_clients", entry)
                if os.path.isdir(d):
                    for f in os.listdir(d):
                        _chmod_600(os.path.join(d, f))
    except Exception:
        pass

def _ensure_ca():
    if not HAVE_CRYPTO:
        logging.warning("[AUTH] cryptography not available; certificate auth disabled.")
        return False
    if os.path.exists(CA_CERT) and os.path.exists(CA_KEY):
        return True
    try:
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, u"LinuxPlay Host CA")])
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(datetime.datetime.utcnow())
            .not_valid_after(datetime.datetime.utcnow() + datetime.timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256())
        )
        with open(CA_KEY, "wb") as f:
            f.write(key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.TraditionalOpenSSL,
                serialization.NoEncryption(),
            ))
        os.chmod(CA_KEY, 0o600)
        with open(CA_CERT, "wb") as f:
            f.write(cert.public_bytes(serialization.Encoding.PEM))
        os.chmod(CA_CERT, 0o600)
        logging.info("[AUTH] Created new host CA (host_ca.pem / host_ca.key)")
        return True
    except Exception as e:
        logging.error("[AUTH] Failed to create CA: %s", e)
        return False

def _trust_db_sane(db) -> bool:
    """A hand-edited or truncated trust DB must never crash the host."""
    if not isinstance(db, dict):
        return False
    entries = db.get("trusted_clients", [])
    if not isinstance(entries, list):
        return False
    return all(isinstance(rec, dict) for rec in entries)


def _load_trust_db():
    db = {"trusted_clients": []}
    try:
        if os.path.exists(TRUSTED_DB):
            with open(TRUSTED_DB, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if _trust_db_sane(loaded):
                db = loaded
            else:
                logging.error("%s is malformed — treating it as empty "
                              "(no client trusted until it is repaired).", TRUSTED_DB)
    except Exception:
        pass
    return db

def _save_trust_db(db):
    try:
        with open(TRUSTED_DB, "w", encoding="utf-8") as f:
            json.dump(db, f, indent=2)
        _chmod_600(TRUSTED_DB)
        return True
    except Exception as e:
        logging.error("[AUTH] Failed to write %s: %s", TRUSTED_DB, e)
        return False

def _trust_record_for(fp_hex, db):
    if not isinstance(db, dict):
        return None
    for rec in db.get("trusted_clients", []) or []:
        if isinstance(rec, dict) and rec.get("fingerprint") == fp_hex:
            return rec
    return None

def _verify_fingerprint_trusted(fp_hex):
    db = _load_trust_db()
    rec = _trust_record_for(fp_hex, db)
    return (rec is not None) and (rec.get("status") == "trusted")

def _issue_client_cert(client_name="linuxplay-client", export_hint_ip="", public_key_pem=None):
    """Issue a client certificate.

    With public_key_pem (KEYREQ flow) the client generated its own keypair
    and only the certificate needs to cross the network; without it the host
    generates a key and exports the full bundle to issued_clients/.
    """
    if not _ensure_ca():
        return None

    try:
        with open(CA_KEY, "rb") as f:
            ca_key = serialization.load_pem_private_key(f.read(), password=None, backend=default_backend())
        with open(CA_CERT, "rb") as f:
            ca_cert = x509.load_pem_x509_certificate(f.read(), default_backend())

        key_pem = None
        if public_key_pem:
            client_public_key = serialization.load_pem_public_key(
                base64.b64decode(public_key_pem), backend=default_backend()
            )
        else:
            key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            client_public_key = key.public_key()
            key_pem = key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.TraditionalOpenSSL,
                serialization.NoEncryption(),
            )

        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, client_name)])
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(ca_cert.subject)
            .public_key(client_public_key)
            .serial_number(x509.random_serial_number())
            .not_valid_before(datetime.datetime.utcnow())
            .not_valid_after(datetime.datetime.utcnow() + datetime.timedelta(days=1825))
            .sign(ca_key, hashes.SHA256())
        )

        cert_pem = cert.public_bytes(serialization.Encoding.PEM)

        fp_hex = cert.fingerprint(hashes.SHA256()).hex().upper()

        db = _load_trust_db()
        if _trust_record_for(fp_hex, db) is None:
            now = datetime.datetime.utcnow().isoformat() + "Z"
            db.setdefault("trusted_clients", []).append({
                "fingerprint": fp_hex,
                "common_name": client_name,
                "issued_on": now,
                "trusted_since": now,
                "last_seen": now,
                "status": "trusted"
            })
            _save_trust_db(db)

        stamp = datetime.datetime.utcnow().strftime("%Y%m%d-%H%M%S")
        export_dir = os.path.join("issued_clients", f"{stamp}_{export_hint_ip or 'client'}")
        os.makedirs(export_dir, exist_ok=True)
        with open(os.path.join(export_dir, "client_cert.pem"), "wb") as f: f.write(cert_pem)
        _chmod_600(os.path.join(export_dir, "client_cert.pem"))
        if key_pem is not None:
            with open(os.path.join(export_dir, "client_key.pem"), "wb") as f: f.write(key_pem)
            _chmod_600(os.path.join(export_dir, "client_key.pem"))
        try:
            with open(CA_CERT, "rb") as f: ca_pem = f.read()
            with open(os.path.join(export_dir, "host_ca.pem"), "wb") as f: f.write(ca_pem)
        except Exception:
            pass

        logging.info("[AUTH] Issued client cert '%s' (FP %s…), exported to %s",
                     client_name, fp_hex[:12], export_dir)
        return {"fingerprint": fp_hex, "export_dir": export_dir, "cert_pem": cert_pem}
    except Exception as e:
        logging.error("[AUTH] Issue client cert failed: %s", e)
        return None

_PSS_PADDING = None
if HAVE_CRYPTO:
    from cryptography.hazmat.primitives.asymmetric import padding as _x509_padding
    _PSS_PADDING = _x509_padding.PSS(
        mgf=_x509_padding.MGF1(hashes.SHA256()),
        salt_length=_x509_padding.PSS.MAX_LENGTH,
    )

def _verify_client_proof_detailed(fp_hex, cert_b64, sig_b64, nonce):
    """Verify the client owns the private key of a trusted certificate.

    Checks, in order: the offered cert's SHA-256 fingerprint matches the
    trusted fingerprint, the cert was signed by this host's CA, and the
    signature over the fresh nonce verifies with the cert's public key.

    Returns (ok, reason); `reason` names the check that failed, so a rejected
    pairing can be told apart from a stale client key or a mangled message.
    """
    if not HAVE_CRYPTO or not nonce:
        return False, "cryptography unavailable or no challenge nonce"
    try:
        cert = x509.load_pem_x509_certificate(base64.b64decode(cert_b64), default_backend())
    except Exception as e:
        return False, f"certificate could not be parsed ({e.__class__.__name__})"
    if cert.fingerprint(hashes.SHA256()).hex().upper() != fp_hex:
        return False, "offered certificate does not match the offered fingerprint"
    try:
        with open(CA_CERT, "rb") as f:
            ca_cert = x509.load_pem_x509_certificate(f.read(), default_backend())
    except Exception:
        return False, f"host CA certificate could not be read ({CA_CERT})"
    try:
        ca_cert.public_key().verify(
            cert.signature, cert.tbs_certificate_bytes,
            _x509_padding.PKCS1v15(), cert.signature_hash_algorithm,
        )
    except Exception:
        return False, "certificate was not signed by this host's CA"
    try:
        cert.public_key().verify(base64.b64decode(sig_b64), nonce, _PSS_PADDING, hashes.SHA256())
    except Exception:
        return False, "signature over the challenge does not match the certificate's key"
    return True, ""


def _verify_client_proof(fp_hex, cert_b64, sig_b64, nonce):
    """_verify_client_proof_detailed without the failure reason."""
    return _verify_client_proof_detailed(fp_hex, cert_b64, sig_b64, nonce)[0]

def _token_ok(token) -> bool:
    cur = host_state.session_token
    if not cur or not token:
        return False
    return hmac.compare_digest(str(token), cur)

def _extract_authed_cmd(msg: str):
    """Strip the 'AUTH <token>' prefix from a control-plane packet.

    Returns the remaining command text, or None when the packet is missing
    the prefix or carries the wrong token.
    """
    if not msg.startswith("AUTH "):
        return None
    parts = msg.split(None, 2)
    if len(parts) < 3:
        return None
    if not _token_ok(parts[1]):
        return None
    return parts[2]

def _marker_value() -> str:
    marker = os.environ.get("LINUXPLAY_MARKER", "LinuxPlayHost")
    sid = os.environ.get("LINUXPLAY_SID", "")
    return f"{marker}:{sid}" if sid else marker

def _ffmpeg_base_cmd() -> list:
    return ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostats", "-progress", "pipe:2"]

def _marker_opt() -> list:
    return ["-metadata", f"comment={_marker_value()}"]

try:
    from pynput.mouse import Controller as MouseCtl, Button
    from pynput.keyboard import Controller as KeyCtl, Key
    HAVE_PYNPUT = True
    _mouse = MouseCtl()
    _keys = KeyCtl()
except Exception:
    HAVE_PYNPUT = False

try:
    import pyperclip
    HAVE_PYPERCLIP = True
except Exception:
    HAVE_PYPERCLIP = False

try:
    from evdev import UInput, ecodes, AbsInfo
    HAVE_UINPUT = True
except Exception:
    HAVE_UINPUT = False

if HAVE_UINPUT:
    # evdev assigns letter codes in physical QWERTY order (KEY_Q=16…KEY_P=25,
    # KEY_A=30…KEY_L=38, KEY_Z=44…KEY_M=50), not alphabetically, so
    # KEY_A+offset arithmetic maps almost every letter to a different key
    # ('q' → KEY_C, 'w' → KEY_DOT, …). Resolve by name instead.
    _LETTER_KEY = {c: getattr(ecodes, f"KEY_{c.upper()}")
                   for c in "abcdefghijklmnopqrstuvwxyz"}

try:
    import portal_capture
    HAVE_PORTAL = True
except Exception as _pe:
    portal_capture = None
    HAVE_PORTAL = False


def _resolve_capture_mode():
    """Pick the video capture backend once at startup: portal | kmsgrab | x11grab."""
    sess = _session_type()
    pref = (os.environ.get("LINUXPLAY_CAPTURE", "auto") or "auto").strip().lower()
    if sess != "wayland":
        return "x11grab"
    if pref in ("portal", "pipewire"):
        return "portal"
    if pref in ("kmsgrab", "kms"):
        return "kmsgrab"
    if pref == "x11grab":
        return "x11grab"
    # auto under Wayland: portal first (KDE/GNOME/wlroots), kmsgrab as fallback
    if HAVE_PORTAL and portal_capture.gst_pipewiresrc_available():
        return "portal"
    return "kmsgrab"

_warn_throttle = {}
_warn_throttle_lock = threading.Lock()
_info_once_keys = set()

def _info_once(key: str, msg: str, *args):
    """Log something worth knowing once per host process, not per stream start."""
    if key in _info_once_keys:
        return
    _info_once_keys.add(key)
    logging.info(msg, *args)

def _warn_throttled(key: str, msg: str, interval: float = 30.0, exc_info: bool = False):
    """Log a recurring non-fatal error at most once per interval (per key)."""
    now = time.time()
    with _warn_throttle_lock:
        if now - _warn_throttle.get(key, 0.0) < interval:
            return
        _warn_throttle[key] = now
    logging.warning(msg, exc_info=exc_info)


def _new_audio_stats():
    """Per-session audio bookkeeping for the end-of-session report."""
    return {"since": time.time(), "sources": [], "switches": 0,
            "silent_since": None, "silence_longest": 0.0, "silence_total": 0.0}


class HostState:
    def __init__(self):
        self.video_threads = {}
        self.session_active = False
        self.pin_pairing_pending = False
        self.authed_client_ip = None
        self.pin_code = None
        self.pin_expiry = 0.0
        # Fixed stream size (--resolution) or None to capture monitors as-is.
        self.stream_size = None
        self.pin_lock = threading.Lock()
        self.audio_thread = None
        self.current_bitrate = LEGACY_BITRATE
        self.last_clipboard_content = ""
        self.ignore_clipboard_update = False
        self.should_terminate = False
        # Reentrant: a signal handler runs in the main thread, which can be
        # inside start_streams_for_current_client() holding this lock across a
        # portal dialog — a plain Lock would self-deadlock there.
        self.video_thread_lock = threading.RLock()
        self.portal_lock = threading.Lock()
        self.stats_lock = threading.Lock()
        self.clipboard_lock = threading.Lock()
        self.handshake_sock = None
        self.control_sock = None
        self.clipboard_listener_sock = None
        self.file_upload_sock = None
        self.heartbeat_sock = None
        self.last_pong_ts = 0.0
        self.last_disconnect_ts = 0.0
        self.client_ip = None
        self.monitors = []
        self.shutdown_lock = threading.Lock()
        self.shutdown_reason = None
        self.clean_shutdown = False
        self.net_mode = "lan"
        self.starting_streams = False
        self.gamepad_thread = None
        self.session_token = None
        self.session_cert_fp = None    # certificate the live session proved, if any
        self.pin_failures = {}     # peer ip -> [fail_count, locked_until_ts]
        self.pin_fail_lock = threading.Lock()
        self.instance_lock_fd = None   # held for the process lifetime (hostlock)
        self.gui_window = None     # set by HostWindow: enables pairing prompts
        self.log_path = None
        self.session_epoch = 0     # bumped on connect/disconnect to clear backoff
        # Monitors whose window the client closed this session: the session
        # manager must not restart them (it restarts whatever is not running).
        self.closed_monitors = set()
        self.streams_net_mode = None   # net_mode the running streams were built for
        self.last_rtt_ms = 0.0
        self.last_jitter_ms = 0.0
        self.last_rtt_seq = 0
        self._fb_rtt_seq = 0
        self.encoder_stats = {}    # stream name -> latest ffmpeg -progress values
        self.current_fps = 0.0
        self.audio_source = None   # PulseAudio source the audio encoder captures
        self.audio_watch_ts = 0.0
        self.audio_stats = _new_audio_stats()
        self.stream_restarts = {}  # stream name -> encoder restarts this session
        self.video_transport = "udp"   # "rtp": numbered datagrams the client reorders
        self.portal_stale = False      # a capture stream gave up: renegotiate the share
        self.portal_gpu_failed = False  # the GPU feeder failed once: CPU feeder from now on
        self.portal_gpu_failed_at = 0.0
        self.gst_encoder_failed = False
        self.gst_encoder_failed_at = 0.0
        self.stream_paused = False     # client display asleep: pause capture/encoding
        self.adaptive_ctrl = None      # AdaptiveController when --adaptive + live encoder
        self.live_target_kbps = 0
        self.live_target_fps = 0
        self.last_pli_ts = 0.0
        self.probe_last_ts = {}    # peer_ip -> monotonic ts (rate-limit PROBE)

host_state = HostState()
HOST_ARGS = None

def _map_nvenc_tune(tune: str) -> str:
    t = (tune or "").strip().lower()
    if not t or t in ("auto", "default", "none"):
        return ""

    alias_map = {
        "ull": "ull",
        "ultra-low-latency": "ull",
        "ultra_low_latency": "ull",
        "zerolatency": "ull",
        "realtime": "ull",

        "low-latency": "ll",
        "low_latency": "ll",
        "ll": "ll",

        "hq": "hq",
        "high-quality": "hq",
        "high_quality": "hq",
        "hp": "hp",
        "high-performance": "hp",
        "high_performance": "hp",
        "performance": "hp",

        "lossless": "lossless",
        "lossless-highperf": "losslesshp",
        "lossless_highperf": "losslesshp",

        "blu-ray": "bd",
        "bluray": "bd",
    }

    mapped = alias_map.get(t)
    if mapped:
        return mapped

    logging.warning("Unrecognized NVENC tune '%s' — passing through as-is.", t)
    return t

def _vaapi_fmt_for_pix_fmt(pix_fmt: str, codec: str) -> str:
    pf = (pix_fmt or "").strip().lower()

    valid_vaapi_fmts = {
        "nv12", "yuv420p", "yuyv422", "uyvy422", "yuv422p",
        "yuv444p", "rgb0", "bgr0", "rgba", "bgra",
        "p010", "p010le", "yuv420p10", "yuv420p10le",
        "yuv422p10", "yuv422p10le", "yuv444p10", "yuv444p10le",
        "yuv444p12le", "yuv444p16le",
    }

    if pf in valid_vaapi_fmts:
        logging.debug("Using requested VAAPI pix_fmt '%s' for codec %s.", pf, codec)
        return pf

    if pf in ("yuv420", "420p"):
        return "yuv420p"
    if pf in ("yuv420p10bit", "yuv420p10b"):
        return "yuv420p10le"
    if pf in ("yuv444", "444p"):
        return "yuv444p"

    logging.warning("Unrecognized pix_fmt '%s' — falling back to 'nv12'.", pf)
    return "nv12"

def trigger_shutdown(reason: str, clean: bool = False):
    with host_state.shutdown_lock:
        if host_state.should_terminate:
            return
        host_state.should_terminate = True
        host_state.shutdown_reason = reason
        host_state.clean_shutdown = bool(clean)
        log_fn = logging.info if clean else logging.critical
        log_fn("%s: %s -- stopping all streams and listeners.",
               "STOP" if clean else "FATAL/STOP", reason)

        for s in (
            host_state.handshake_sock,
            host_state.control_sock,
            host_state.clipboard_listener_sock,
            host_state.file_upload_sock,
            host_state.heartbeat_sock,
        ):
            try:
                if s:
                    try:
                        s.shutdown(socket.SHUT_RDWR)
                    except Exception:
                        pass
                    s.close()
            except Exception:
                pass

        set_status(f"Stopping… ({reason})")

def stop_all(lock_timeout=None):
    host_state.should_terminate = True

    # lock_timeout is set by the signal handler: it runs in the main thread,
    # and another thread may be holding the lock across a portal dialog for up
    # to two minutes. Waiting forever there makes Ctrl+C appear to do nothing;
    # the encoders poll should_terminate and retire on their own instead.
    if lock_timeout is None:
        got_lock = host_state.video_thread_lock.acquire()
    else:
        got_lock = host_state.video_thread_lock.acquire(timeout=lock_timeout)
    if got_lock:
        try:
            for thread in list(host_state.video_threads.values()):
                thread.stop()
                thread.join(timeout=2)
            host_state.video_threads.clear()
        finally:
            host_state.video_thread_lock.release()
    else:
        logging.warning(
            "stop_all: video-thread lock still busy after %.0fs (portal prompt?) — "
            "not waiting; running encoders will retire via should_terminate.",
            lock_timeout)

    if host_state.audio_thread:
        host_state.audio_thread.stop()
        host_state.audio_thread.join(timeout=2)
        host_state.audio_thread = None
    if host_state.gamepad_thread:
        try:
            host_state.gamepad_thread.stop()
            host_state.gamepad_thread.join(timeout=2)
        except Exception:
            pass
        host_state.gamepad_thread = None
    for s in (
        host_state.handshake_sock,
        host_state.control_sock,
        host_state.clipboard_listener_sock,
        host_state.file_upload_sock,
        host_state.heartbeat_sock,
    ):
        try:
            if s:
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except Exception:
                    pass
                s.close()
        except Exception:
            pass

    host_state.starting_streams = False
    portal = getattr(host_state, "portal", None)
    if portal:
        try:
            portal.close()
        except Exception:
            pass
        host_state.portal = None

def stop_streams_only():
    with host_state.video_thread_lock:
        if host_state.video_threads:
            logging.info("Stopping active video streams...")
            for t in list(host_state.video_threads.values()):
                try:
                    t.stop()
                    t.join(timeout=2)
                except Exception as e:
                    logging.debug(f"Error stopping video thread: {e}")
            host_state.video_threads.clear()

        if host_state.audio_thread:
            try:
                host_state.audio_thread.stop()
                host_state.audio_thread.join(timeout=2)
            except Exception as e:
                logging.debug(f"Error stopping audio thread: {e}")
            host_state.audio_thread = None

        host_state.starting_streams = False
        host_state.last_disconnect_ts = time.monotonic()
        logging.info("All streams stopped and cooldown set.")

def end_session(reason: str) -> bool:
    """Tear the current session down exactly once; False if there was none.

    The client is forgotten *before* the streams stop. The session manager
    starts streams whenever a client is set and no video runs, so stopping
    first left a window in which it started a fresh encoder for a client
    that had already said goodbye. Idempotent, so a GOODBYE racing a
    heartbeat timeout tears down once.
    """
    with host_state.pin_lock:
        if not host_state.session_active and host_state.client_ip is None:
            return False
        peer = host_state.client_ip or host_state.authed_client_ip
        host_state.session_active = False
        host_state.client_ip = None
        host_state.authed_client_ip = None
        host_state.session_token = None
        host_state.session_cert_fp = None
        host_state.starting_streams = False
        host_state.last_rtt_ms = 0.0
        host_state.last_jitter_ms = 0.0
        host_state.net_mode = "lan"
        host_state.streams_net_mode = None
        host_state.stream_paused = False
        host_state.adaptive_ctrl = None
        host_state.live_target_kbps = 0
        host_state.live_target_fps = 0
        host_state.session_epoch += 1
        epoch = host_state.session_epoch
    logging.info("Session with %s ended (%s).", peer, reason)
    if host_state.audio_thread is not None or host_state.audio_stats["sources"]:
        logging.info(_audio_report())
    if host_state.session_epoch == epoch:
        stop_streams_only()
    set_status("Client disconnected — waiting for connection…")
    pin_rotate_if_needed(force=True)
    logging.info("[AUTH] Client disconnected — PIN rotation resumed.")
    return True

def cleanup():
    stop_all(lock_timeout=SIGNAL_STOP_LOCK_TIMEOUT)
atexit.register(cleanup)

def _pin_lockout_remaining(peer_ip: str) -> float:
    with host_state.pin_fail_lock:
        rec = host_state.pin_failures.get(peer_ip)
        if not rec:
            return 0.0
        return max(0.0, float(rec[1]) - time.time())


def _pin_note_failure(peer_ip: str):
    """Count a bad PIN; repeated failures from one address earn a cool-off."""
    with host_state.pin_fail_lock:
        now = time.time()
        if len(host_state.pin_failures) > 500:
            for ip in [k for k, v in host_state.pin_failures.items()
                       if v[1] < now - 3600.0]:
                host_state.pin_failures.pop(ip, None)
        rec = host_state.pin_failures.setdefault(peer_ip, [0, 0.0])
        rec[0] += 1
        if rec[0] >= PIN_MAX_FAILURES:
            over = min(rec[0] - PIN_MAX_FAILURES, 5)
            lock = min(PIN_LOCKOUT_BASE * (2 ** over), PIN_LOCKOUT_MAX)
            rec[1] = now + lock
            logging.warning("[AUTH] %s: %d bad PINs — locked out for %.0fs.",
                            peer_ip, rec[0], lock)
        else:
            logging.info("[AUTH] %s: bad PIN (%d/%d before cool-off).",
                         peer_ip, rec[0], PIN_MAX_FAILURES)


def _pin_clear_failures(peer_ip: str):
    with host_state.pin_fail_lock:
        host_state.pin_failures.pop(peer_ip, None)


def _gen_pin(length=PIN_LENGTH):
    import secrets
    n = secrets.randbelow(10**length)
    return f"{n:0{length}d}"

def pin_rotate_if_needed(force=False):
    now = time.time()
    with host_state.pin_lock:
        if host_state.session_active or host_state.pin_pairing_pending:
            return
        if force or not host_state.pin_code or now >= host_state.pin_expiry:
            host_state.pin_code = _gen_pin()
            host_state.pin_expiry = now + PIN_ROTATE_SECS
            logging.info("[AUTH] New PIN: %s (valid %ds)", host_state.pin_code, PIN_ROTATE_SECS)
            try:
                set_status(f"Waiting for PIN: {host_state.pin_code}")
            except Exception:
                pass
            try:
                set_pin_display(f"PIN:  {host_state.pin_code}")
            except Exception:
                pass

def pin_manager_thread():
    while not host_state.should_terminate:
        try:
            if not host_state.session_active:
                pin_rotate_if_needed()
        except Exception as e:
            _warn_throttled("pin-manager", f"PIN manager error: {e}")
        time.sleep(1)

def has_nvidia():
    return which("nvidia-smi") is not None

def is_intel_cpu():
    try:
        if IS_LINUX:
            with open("/proc/cpuinfo","r") as f:
                return "GenuineIntel" in f.read()
        p = (py_platform.processor() or "").lower()
        return "intel" in p or "intel" in py_platform.platform().lower()
    except Exception:
        return False

def has_vaapi():
    return IS_LINUX and os.path.exists("/dev/dri/renderD128")

def ffmpeg_has_encoder(name: str) -> bool:
    try:
        out = subprocess.check_output(
            ["ffmpeg", "-hide_banner", "-encoders"],
            stderr=subprocess.STDOUT, universal_newlines=True
        ).lower()
        return name.lower() in out
    except Exception:
        return False

def ffmpeg_has_demuxer(name: str) -> bool:
    try:
        out = subprocess.check_output(
            ["ffmpeg", "-hide_banner", "-demuxers"],
            stderr=subprocess.STDOUT, universal_newlines=True
        ).lower()
        for line in out.splitlines():
            line = line.strip().lower()
            if line.startswith("d ") or line.startswith(" d "):
                parts = line.split()
                if len(parts) >= 2 and parts[1] == name.lower():
                    return True
        return False
    except Exception:
        return False

def ffmpeg_has_device(name: str) -> bool:
    try:
        out = subprocess.check_output(
            ["ffmpeg", "-hide_banner", "-devices"],
            stderr=subprocess.STDOUT, universal_newlines=True
        ).lower()
        for line in out.splitlines():
            line = line.strip().lower()
            if line.startswith("d ") or line.startswith(" d "):
                parts = line.split()
                if len(parts) >= 2 and parts[1] == name.lower():
                    return True
        return False
    except Exception:
        return False

def _handle_pong(msg: str, peer_ip: str, now: float) -> bool:
    """Accept a heartbeat PONG and measure the round trip when we get a stamp.

    The client echoes the timestamp we put in the PING, so the RTT here needs
    no clock sync between the two machines.
    """
    parts = msg.split()
    if (not parts or parts[0] != "PONG" or peer_ip != host_state.client_ip
            or len(parts) not in (2, 3) or not _token_ok(parts[1])):
        return False
    host_state.last_pong_ts = now
    if len(parts) == 3:
        try:
            rtt = (now - float(parts[2])) * 1000.0
        except Exception:
            return True
        if 0.0 <= rtt < 60000.0:
            prev = host_state.last_rtt_ms
            host_state.last_rtt_ms = rtt
            host_state.last_rtt_seq += 1
            if prev > 0.0:
                host_state.last_jitter_ms = (0.8 * host_state.last_jitter_ms
                                             + 0.2 * abs(rtt - prev))
    return True

STATS_WINDOW_SECS = 5.0

def _windowed_rates(store, now=None):
    """(fps, kbit/s, seconds) over the last ~STATS_WINDOW_SECS, or None.

    ffmpeg's own -progress fps and bitrate are averages over the encoder's
    whole life — after two days they barely move, which is why "host 24 fps"
    sat next to the client's 29 fps for a 5 s window. Rates here come from
    the progress counters' deltas, and decay to 0 when no frames are coming
    (a static desktop) instead of repeating the last figure.
    """
    now = time.monotonic() if now is None else now
    hist = store.get("_hist")
    if not hist:
        return None
    if isinstance(hist, collections.deque):
        with host_state.stats_lock:
            hist = list(hist)
    if not hist:
        return None
    t_last, f_last, b_last = hist[-1]
    base = hist[0]
    for h in hist:
        if now - h[0] >= STATS_WINDOW_SECS:
            base = h
        else:
            break
    dt = now - base[0]
    if dt < 1.0:
        return None
    return ((f_last - base[1]) / dt, (b_last - base[2]) * 8.0 / dt / 1000.0, dt)

def _stats_payload(cpu: float, gpu: float, mem: float) -> str:
    """The STATS datagram the client's overlay reads.

    STATS <cpu%> <gpu%> <mem MB> <encode fps> <rtt ms> <jitter ms>
          <encoder kbit/s> <dropped frames> <encoded frames> <window s>
    The window field says the fps/kbit/s figures cover the last that many
    seconds; 0 (or absent, from older hosts) means encoder-lifetime averages.
    Kept separate from the sender so the wire format is testable on its own.
    """
    enc = _video_encoder_stats()
    fps = float(enc.get('fps') or 0.0)
    kbps = float(enc.get('bitrate_kbps') or 0.0)
    window = 0.0
    rates = _windowed_rates(enc)
    if rates is not None:
        fps, kbps, window = rates
    return (f"STATS {cpu:.1f} {gpu:.1f} {mem:.1f} "
            f"{fps:.1f} "
            f"{host_state.last_rtt_ms:.1f} {host_state.last_jitter_ms:.1f} "
            f"{kbps:.0f} "
            f"{float(enc.get('drop_frames') or 0.0):.0f} "
            f"{float(enc.get('frame') or 0.0):.0f} "
            f"{window:.0f}")

_PROGRESS_KEYS = {"frame", "fps", "bitrate", "total_size", "out_time_ms",
                  "out_time_us", "speed", "drop_frames", "dup_frames"}
# Any other "name=value" line is still -progress metadata (progress=continue,
# out_time=…, stream_0_0_q=…), not an encoder error worth logging.
_PROGRESS_LINE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# Warnings the audio encoder prints on every start since it runs at
# level+info (for silencedetect); they say nothing about the stream's health.
_BENIGN_ENCODER_LINES = ("Guessed Channel Layout", "frame size not set")

# ffmpeg repeats some warnings on every frame for as long as their cause lasts:
# on 2026-10-19 the audio encoder's "Queue input is backward in time" ran at
# ~17 lines a second for sixteen hours. Logged one by one, that rotated the
# night's evidence out of host.log and buried the GUI log view (see
# QtLogHandler). Each distinct message is now written once, then at most once
# a window with a count of what was held back.
ENCODER_REPEAT_WINDOW = 60.0
_ENCODER_LINE_NOISE_RE = re.compile(r"0x[0-9a-fA-F]+|\d+(?:\.\d+)?")


class _RepeatGate:
    """Thins out repeated encoder lines; returns what is worth logging."""

    def __init__(self, window=ENCODER_REPEAT_WINDOW, max_shapes=64):
        self.window = window
        self.max_shapes = max_shapes
        self._shapes = {}       # shape -> [window start, lines held back]

    @staticmethod
    def shape(line: str) -> str:
        """The message without its addresses and numbers: what makes it 'the same'."""
        return _ENCODER_LINE_NOISE_RE.sub("#", line)

    def admit(self, line: str, now=None) -> list:
        now = time.time() if now is None else now
        out = self.flush(now)
        key = self.shape(line)
        rec = self._shapes.get(key)
        if rec is None:
            if len(self._shapes) >= self.max_shapes:
                self._shapes.pop(next(iter(self._shapes)))
            self._shapes[key] = [now, 0]
            out.append(line)
        elif now - rec[0] < self.window:
            rec[1] += 1
        else:
            # Its window ran out with nothing held back (flush() reports and
            # restarts the ones that did): a fresh occurrence, log it.
            rec[0] = now
            out.append(line)
        return out

    def flush(self, now=None, final=False) -> list:
        """Counts for every shape whose window has run out (all of them if final)."""
        now = time.time() if now is None else now
        out = []
        for key, rec in self._shapes.items():
            if rec[1] and (final or now - rec[0] >= self.window):
                out.append(f"(repeated {rec[1]} more times in the last "
                           f"{max(1, round(now - rec[0]))}s) {key}")
                rec[0], rec[1] = now, 0
        return out

def _progress_sample(store: dict, now=None):
    """End of one -progress block: remember (time, frames, bytes) for rates."""
    with host_state.stats_lock:
        frame, size = store.get("frame"), store.get("total_size")
        if not isinstance(frame, float) or not isinstance(size, float):
            return
        now = time.monotonic() if now is None else now
        hist = store.setdefault("_hist", collections.deque(maxlen=80))
        if hist and frame < hist[-1][1]:
            hist.clear()                      # a restarted encoder counts from zero
        hist.append((now, frame, size + store.get("total_banked", 0.0)))

def _progress_update(store: dict, line: str) -> bool:
    """Fold one ffmpeg -progress line into store. Returns True if it was progress."""
    key, sep, val = line.partition("=")
    key = key.strip()
    if sep and key == "progress":
        _progress_sample(store)
        return True
    if not sep or key not in _PROGRESS_KEYS:
        return False
    val = val.strip()
    if key == "bitrate":
        with host_state.stats_lock:
            store["bitrate"] = val
            try:
                store["bitrate_kbps"] = float(val.split("k", 1)[0])
            except Exception:
                pass
        return True
    try:
        num = float(val)
    except Exception:
        with host_state.stats_lock:
            store[key] = val
        return True
    with host_state.stats_lock:
        if key == "total_size":
            # A restarted encoder counts from zero again: bank what the last
            # one sent so session totals survive restarts.
            prev = store.get("total_size")
            if isinstance(prev, float) and num < prev:
                store["total_banked"] = store.get("total_banked", 0.0) + prev
        store[key] = num
    if key == "fps":
        try:
            host_state.current_fps = float(val)
        except Exception:
            pass
    return True

def _video_encoder_stats() -> dict:
    """Latest ffmpeg -progress numbers for the lowest-indexed video stream."""
    try:
        with host_state.stats_lock:
            names = [n for n in (host_state.encoder_stats or {})
                     if str(n).lower().startswith("video")]
            if names:
                best = sorted(names, key=lambda n: str(n))[0]
                raw = host_state.encoder_stats.get(best) or {}
                stats = dict(raw)
                if "_hist" in raw:
                    stats["_hist"] = list(raw["_hist"])
                stats["stream"] = str(best)
                return stats
    except Exception:
        pass
    return {}


class StreamThread(threading.Thread):
    """Run one ffmpeg encoder (plus optional feeder) and keep it running.

    A transient encoder failure used to call trigger_shutdown() and take the
    whole host with it. Now the child is restarted with backoff; only after
    STREAM_MAX_RESTARTS consecutive failures does the thread retire, which
    lets the session manager retry the stream later.
    """

    def __init__(self, cmd, name, feeder_cmd=None, cmd_factory=None, relay_cmd=None,
                 fallback=None):
        super().__init__(daemon=True)
        self.cmd = cmd
        self.name = name
        self.feeder_cmd = feeder_cmd
        # (cmd, feeder_cmd) to switch to when a run fails before it was
        # healthy: the GPU feeder hands over to the CPU one.
        self.fallback = fallback
        # seqrelay between the encoder and the client (RTP video): started
        # first, and its death restarts the stream like the encoder's would.
        self.relay_cmd = relay_cmd
        self.interactive_stdin = bool(
            cmd and any("gst_encoder.py" in str(a) for a in cmd)
        )
        self._stdin_lock = threading.Lock()
        self.relay = None
        # Called before every (re)start when given: a restart must capture
        # what is current (the default sink may have moved), not replay a
        # command built for a device that has since gone quiet or vanished.
        self.cmd_factory = cmd_factory
        self.feeder = None
        self.process = None
        self._running = True

    def _kill_children(self):
        """Terminate and reap the encoder, its feeder and relay, if they are alive."""
        for proc in (self.process, self.feeder, self.relay):
            if proc is None:
                continue
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=1.5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        try:
                            proc.wait(timeout=1.0)
                        except Exception:
                            pass
                else:
                    proc.wait(timeout=0.2)          # reap an already-dead child
            except Exception:
                pass
            for pipe in (getattr(proc, "stdin", None),
                         getattr(proc, "stdout", None),
                         getattr(proc, "stderr", None)):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass

    def _start_children(self) -> bool:
        # Never inherit an older encoder or feeder: it would keep encoding to
        # the same UDP port as its replacement.
        self._kill_children()
        self.process = None
        self.feeder = None
        self.relay = None

        if self.relay_cmd:
            try:
                self.relay = subprocess.Popen(
                    self.relay_cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    universal_newlines=True,
                    env=_video_relay_env(),
                )
            except Exception as e:
                logging.error("%s relay failed to start: %s", self.name, e)
                self.relay = None
                return False

        if self.feeder_cmd:
            try:
                self.feeder = subprocess.Popen(
                    self.feeder_cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
            except Exception as e:
                logging.error("%s feeder failed to start: %s", self.name, e)
                self._kill_children()
                self.feeder = None
                self.relay = None
                return False
        try:
            proc_stdin = (self.feeder.stdout if self.feeder
                          else (subprocess.PIPE if self.interactive_stdin else None))
            self.process = subprocess.Popen(
                self.cmd,
                stdin=proc_stdin,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                universal_newlines=True
            )
            if self.feeder and self.feeder.stdout:
                try:
                    self.feeder.stdout.close()
                except Exception:
                    pass
        except Exception as e:
            logging.error("%s failed to start: %s", self.name, e)
            self._kill_children()
            self.process = None
            self.feeder = None
            self.relay = None
            return False

        if not self._running or host_state.should_terminate:
            # stop() ran while we were spawning: do not orphan a live encoder
            # that would then fight the next session for the same UDP port.
            logging.info("%s was starting while the stream stopped — terminating it.",
                         self.name)
            self._kill_children()
            self.process = None
            self.feeder = None
            self.relay = None
            return False

        try:
            import psutil, os
            ps = psutil.Process(self.process.pid)
            ps.nice(-10)
            cpu_count = os.cpu_count()
            if cpu_count and cpu_count > 4:
                ps.cpu_affinity(list(range(0, min(cpu_count, 8))))
            logging.debug(f"Affinity + priority applied to {self.name}")
        except Exception as e:
            logging.debug(f"Affinity set failed: {e}")

        self._stderr_tail = []
        threading.Thread(target=self._drain_stderr, args=(self.process,),
                         name=f"{self.name}-stderr", daemon=True).start()
        if self.relay and self.relay.stderr:
            self._relay_stderr_tail = []
            threading.Thread(target=self._drain_relay_stderr, args=(self.relay,),
                             name=f"{self.name}-relay-stderr", daemon=True).start()
        return True

    def send_control(self, payload: dict) -> bool:
        """Send a JSON control command to a live encoder helper (gst_encoder.py)."""
        if not self.interactive_stdin:
            return False
        proc = self.process
        if proc is None or proc.poll() is not None or proc.stdin is None:
            return False
        try:
            line = json.dumps(payload, separators=(",", ":")) + "\n"
            with self._stdin_lock:
                proc.stdin.write(line)
                proc.stdin.flush()
            return True
        except Exception:
            return False

    def _drain_relay_stderr(self, proc):
        """Drain relay stderr so a verbose relay can never fill the 64 KB pipe."""
        try:
            for raw in iter(proc.stderr.readline, ""):
                line = raw.strip()
                if not line:
                    continue
                tail = getattr(self, "_relay_stderr_tail", None)
                if tail is None:
                    tail = self._relay_stderr_tail = []
                tail.append(line)
                if len(tail) > 25:
                    del tail[0]
        except Exception:
            pass

    def _drain_stderr(self, proc):
        """Read the encoder's stderr continuously.

        ffmpeg -progress writes here as well, and an unread pipe fills up
        (~64 KB) and then blocks the encoder, so this both keeps the stream
        alive and feeds the client's stats overlay with real encoder numbers.
        """
        store = host_state.encoder_stats.setdefault(self.name, {})
        gate = _RepeatGate()
        try:
            for raw in iter(proc.stderr.readline, ""):
                line = raw.strip()
                if not line:
                    continue
                if _progress_update(store, line):
                    continue
                if _PROGRESS_LINE_RE.match(line):
                    continue
                if "silence_start:" in line or "silence_end:" in line:
                    _audio_silence_event(line, ending=not self._running)
                    continue
                if "[info]" in line or "[verbose]" in line:
                    continue                  # -loglevel level+info stream dumps
                if any(b in line for b in _BENIGN_ENCODER_LINES):
                    logging.debug("%s encoder: %s", self.name, line)
                    continue
                tail = getattr(self, "_stderr_tail", None)
                if tail is None:
                    tail = self._stderr_tail = []
                tail.append(line)
                if len(tail) > 25:
                    del tail[0]
                for text in gate.admit(line):
                    logging.warning("%s encoder: %s", self.name, text)
        except Exception:
            pass
        for text in gate.flush(final=True):
            logging.warning("%s encoder: %s", self.name, text)

    def _wait_for_exit(self):
        """Block until the encoder exits; returns (returncode, stderr)."""
        while self._running and not host_state.should_terminate:
            try:
                ret = self.process.poll()
            except Exception:
                return None, ""
            if ret is not None:
                try:
                    self.process.wait(timeout=0.5)      # stderr is drained live
                except Exception:
                    pass
                err = "\n".join(getattr(self, "_stderr_tail", None) or [])
                if not err:
                    try:
                        _, err = self.process.communicate(timeout=0.5)
                    except Exception:
                        err = ""
                if self.feeder and self.feeder.poll() is not None:
                    try:
                        self.feeder.wait(timeout=0.5)
                    except Exception:
                        pass
                return ret, err
            # Without its relay the encoder streams into a closed loopback
            # port: the client sees nothing, so restart the pair.
            rret = self.relay.poll() if self.relay else None
            if rret is not None:
                try:
                    self.relay.wait(timeout=0.5)
                except Exception:
                    pass
                rerr = "\n".join(getattr(self, "_relay_stderr_tail", None) or [])
                if not rerr:
                    try:
                        _, rerr = self.relay.communicate(timeout=0.5)
                    except Exception:
                        rerr = ""
                return rret, "relay: " + (rerr or "(no output)")
            time.sleep(0.2)
        return None, ""

    def _retire(self):
        """Drop this thread from host_state so the session manager retries later."""
        self._kill_children()
        self.process = None
        self.feeder = None
        self.relay = None
        with host_state.video_thread_lock:
            for idx, t in list(host_state.video_threads.items()):
                if t is self:
                    host_state.video_threads.pop(idx, None)
            if self.feeder_cmd:
                # The portal share itself may be gone (a stop-sharing click,
                # KWin or the portal restarting): the next start asks again.
                host_state.portal_stale = True
            if host_state.audio_thread is self:
                host_state.audio_thread = None

    def _refresh_cmd(self):
        if self.cmd_factory is None:
            return
        try:
            cmd = self.cmd_factory()
        except Exception as e:
            logging.error("%s: could not build the command: %s", self.name, e)
            cmd = None
        if cmd:
            self.cmd = cmd

    def run(self):
        self._refresh_cmd()
        if not self.cmd:
            logging.error("%s has no command to run.", self.name)
            self._retire()
            return
        logging.info("Starting %s: %s", self.name, " ".join(self.cmd))
        if self.feeder_cmd:
            logging.info("Starting %s feeder: %s", self.name, " ".join(self.feeder_cmd))
        if self.relay_cmd:
            logging.info("Starting %s relay (RTP sequence numbers): %s", self.name,
                         " ".join(self.relay_cmd))

        failures = 0
        while self._running and not host_state.should_terminate:
            if failures:
                self._refresh_cmd()
            started = time.monotonic()
            if self._start_children():
                ret, err = self._wait_for_exit()
                if not self._running or host_state.should_terminate:
                    break
                if time.monotonic() - started >= STREAM_HEALTHY_SECS:
                    failures = 0
                if ret == 0:
                    logging.error("%s stopped unexpectedly (exit 0).", self.name)
                elif ret is not None:
                    logging.error("%s exited (%s). stderr tail:\n%s", self.name, ret,
                                  (err or "(no output)").strip()[-1500:])
            else:
                logging.error("%s could not be started.", self.name)

            if self.fallback and time.monotonic() - started < STREAM_HEALTHY_SECS:
                if self.interactive_stdin:
                    logging.warning("%s: the live GStreamer VAAPI encoder failed early — "
                                    "falling back to the ffmpeg pipeline.", self.name)
                    self.interactive_stdin = False
                    host_state.gst_encoder_failed = True
                    host_state.gst_encoder_failed_at = time.monotonic()
                else:
                    logging.warning("%s: the GPU feeder failed before the stream ran healthy — "
                                    "using the CPU feeder from now on.", self.name)
                    host_state.portal_gpu_failed = True
                    host_state.portal_gpu_failed_at = time.monotonic()
                self.cmd, self.feeder_cmd = self.fallback
                self.fallback = None

            failures += 1
            host_state.stream_restarts[self.name] = host_state.stream_restarts.get(self.name, 0) + 1
            if failures > STREAM_MAX_RESTARTS:
                logging.error("%s failed %d times in a row — pausing this stream; "
                              "the session manager will retry.", self.name, failures)
                set_status(f"{self.name} failed — retrying shortly…")
                self._retire()
                return

            delay = min(1.0 * (2 ** (failures - 1)), STREAM_RESTART_MAX_DELAY)
            logging.warning("%s restarting in %.0fs (attempt %d/%d).",
                            self.name, delay, failures, STREAM_MAX_RESTARTS)
            set_status(f"{self.name} restarting in {int(delay)}s…")
            waited = 0.0
            while waited < delay and self._running and not host_state.should_terminate:
                time.sleep(0.2)
                waited += 0.2

    def stop(self):
        self._running = False
        self._kill_children()

def _detect_monitors_xrandr():
    try:
        out = subprocess.check_output(["xrandr", "--listmonitors"], universal_newlines=True)
    except Exception as e:
        logging.warning("xrandr failed (%s); using default single monitor.", e)
        return []
    mons = []
    for line in out.strip().splitlines()[1:]:
        parts = line.split()
        for part in parts:
            if 'x' in part and '+' in part:
                try:
                    res, ox, oy = part.split('+')
                    w,h = res.split('x')
                    w = int(w.split('/')[0]); h = int(h.split('/')[0])
                    mons.append((w,h,int(ox),int(oy))); break
                except Exception:
                    continue
    return mons

def _session_type():
    st = (os.environ.get("XDG_SESSION_TYPE") or "").strip().lower()
    if st in ("x11", "wayland"):
        return st
    if os.environ.get("WAYLAND_DISPLAY"):
        return "wayland"
    if os.environ.get("DISPLAY"):
        return "x11"
    return "unknown"

def _detect_monitors_kscreen():
    """KDE Plasma Wayland: kscreen-doctor -o (Geometry: X,Y WxH)."""
    if not which("kscreen-doctor"):
        return []
    try:
        out = subprocess.check_output(
            ["kscreen-doctor", "-o"], universal_newlines=True, stderr=subprocess.DEVNULL
        )
    except Exception:
        return []
    import re
    out = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", out)   # kscreen-doctor colorizes even when piped
    mons = []
    for block in out.split("Output: ")[1:]:
        if not any(ln.strip() == "enabled" for ln in block.splitlines()):
            continue
        m = re.search(r"Geometry:\s*(-?\d+)\s*,\s*(-?\d+)\s+(\d+)x(\d+)", block)
        if m:
            ox, oy, w, h = (int(g) for g in m.groups())
            mons.append((w, h, ox, oy))
    return mons

def _detect_monitors_hyprctl():
    """Hyprland: hyprctl -j monitors."""
    if not which("hyprctl"):
        return []
    try:
        import json
        out = subprocess.check_output(
            ["hyprctl", "-j", "monitors"], universal_newlines=True, stderr=subprocess.DEVNULL
        )
        data = json.loads(out)
    except Exception:
        return []
    mons = []
    for m in data:
        if m.get("disabled"):
            continue
        try:
            mons.append((int(m["width"]), int(m["height"]), int(m["x"]), int(m["y"])))
        except Exception:
            continue
    return mons

def _detect_monitors_wlr_randr():
    """wlroots compositors (sway, etc.): wlr-randr."""
    if not which("wlr-randr"):
        return []
    try:
        out = subprocess.check_output(["wlr-randr"], universal_newlines=True, stderr=subprocess.DEVNULL)
    except Exception:
        return []
    import re
    mons = []
    cur = None
    def _flush():
        if cur and cur.get("enabled") and cur.get("mode") and cur.get("pos") is not None:
            w, h = cur["mode"]
            ox, oy = cur["pos"]
            mons.append((w, h, ox, oy))
    for ln in out.splitlines():
        if not ln.strip():
            continue
        if not ln.startswith((" ", "\t")):
            _flush()
            cur = {"name": ln.strip().split()[0]}
        elif cur is not None:
            s = ln.strip()
            if s.startswith("Enabled:"):
                cur["enabled"] = s.split(":", 1)[1].strip().lower() == "yes"
            elif s.startswith("Position:"):
                m = re.match(r"(-?\d+)\s*,\s*(-?\d+)", s.split(":", 1)[1].strip())
                cur["pos"] = (int(m.group(1)), int(m.group(2))) if m else None
            elif "(current)" in s:
                m = re.match(r"(\d+)x(\d+)", s)
                if m:
                    cur["mode"] = (int(m.group(1)), int(m.group(2)))
    _flush()
    return mons

def _detect_monitors_linux():
    sess = _session_type()
    if sess == "wayland":
        for probe in (_detect_monitors_hyprctl, _detect_monitors_kscreen, _detect_monitors_wlr_randr):
            try:
                mons = probe()
            except Exception as e:
                logging.debug("Monitor probe %s failed: %s", probe.__name__, e)
                mons = []
            if mons:
                logging.info("Detected %d monitor(s) via %s (Wayland session).", len(mons), probe.__name__)
                return mons
        logging.warning("Wayland monitor probes failed; falling back to xrandr (XWayland).")
    return _detect_monitors_xrandr()

def detect_monitors():
    return _detect_monitors_linux()

def _kmsgrab_perms_ok():
    try:
        if os.geteuid() == 0:
            return True
        ff = which("ffmpeg")
        if not ff:
            return True
        r = subprocess.run(["getcap", ff], capture_output=True, universal_newlines=True, timeout=5)
        return "cap_sys_admin" in (r.stdout or "")
    except Exception:
        return True


def _input_ll_flags():
    return [
        "-fflags","nobuffer","-avioflags","direct",
        "-use_wallclock_as_timestamps","1",
        # No -thread_queue_size: ffmpeg 9.1 made it output-only and every encoder exits 234 on it.
        "-probesize","32",
        "-analyzeduration","0",
    ]

def _output_sync_flags():
    return ["-fps_mode","passthrough"]

def _mpegts_ll_mux_flags():
    # -omit_video_pes_length 0: write the PES length for every frame that fits
    # (< 64 KB, i.e. all but large keyframes). Without it the client's demuxer
    # cannot tell a frame has ended until the next one starts, and holds it.
    return ["-flush_packets","1","-max_interleave_delta","0","-muxdelay","0","-muxpreload","0",
            "-mpegts_flags","resend_headers","-omit_video_pes_length","0"]

def _client_caps(raw):
    """What a client lists after its HELLO argument: 'HELLO <pin|CERTFP:..> RTP'.

    Older hosts read only the first argument, so a capability costs nothing
    to offer.
    """
    lines = (raw or "").splitlines()
    first = lines[0].split() if lines else []
    return frozenset(t.upper() for t in first[2:] if t.isalnum())

def _video_transport_for(caps):
    """'rtp' when the client can put late datagrams back in order (fix-plan 27).

    LINUXPLAY_VIDEO_TRANSPORT=udp keeps plain MPEG-TS for an A/B or a
    misbehaving relay.
    """
    if os.environ.get("LINUXPLAY_VIDEO_TRANSPORT", "").strip().lower() == "udp":
        return "udp"
    return "rtp" if "RTP" in caps else "udp"

def _video_dest(ip, video_port):
    """Where ffmpeg sends video: the client, or the local seqrelay that numbers it."""
    if host_state.video_transport == "rtp":
        return "127.0.0.1", VIDEO_RELAY_PORT + (video_port - UDP_VIDEO_PORT)
    return ip, video_port

def _video_pkt_size(ip):
    """TS bytes per video datagram, leaving room for seqrelay's RTP header."""
    return _udp_ts_pkt_size(ip, reserve=RTP_HEADER if host_state.video_transport == "rtp" else 0)

def _video_relay_cmd(video_port):
    """The seqrelay process in front of a video stream, or None for plain MPEG-TS."""
    if host_state.video_transport != "rtp":
        return None
    here = os.path.dirname(os.path.abspath(__file__))
    return [sys.executable, os.path.join(here, "seqrelay.py"), "send",
            str(VIDEO_RELAY_PORT + (video_port - UDP_VIDEO_PORT)),
            str(host_state.client_ip), str(video_port)]


def _video_relay_env():
    """Environment for seqrelay.py: enables IDR packet pacing on WAN/tunneled links."""
    ip = str(host_state.client_ip or "")
    wan = host_state.net_mode in ("wifi", "vpn") or (ip and _path_mtu(ip) < 1500)
    if not (wan and os.environ.get("LINUXPLAY_PACE", "1") != "0"):
        return None
    bits = _parse_bitrate_bits(str(host_state.current_bitrate or ""))
    pace_kbps = max(4000, int(bits // 1000)) if bits > 0 else 25000
    env = dict(os.environ)
    env["LINUXPLAY_PACE_KBPS"] = str(pace_kbps)
    return env

def _best_ts_pkt_size(mtu_guess: int, ipv6: bool) -> int:
    if mtu_guess <= 0:
        mtu_guess = 1500
    overhead = 48 if ipv6 else 28
    max_payload = max(512, mtu_guess - overhead)
    return max(188, (max_payload // 188) * 188)
def _route_mtu(ip: str) -> int:
    """Best-effort path MTU to a client via the kernel routing table (Linux `ip`); 0 when unknown."""
    try:
        out = subprocess.check_output(
            ["ip", "route", "get", str(ip)],
            stderr=subprocess.DEVNULL, universal_newlines=True, timeout=1.0,
        )
        m = re.search(r"\bdev (\S+)", out)
        if not m:
            return 0
        out = subprocess.check_output(
            ["ip", "-o", "link", "show", "dev", m.group(1)],
            stderr=subprocess.DEVNULL, universal_newlines=True, timeout=1.0,
        )
        m = re.search(r"\bmtu (\d+)", out)
        return int(m.group(1)) if m else 0
    except Exception:
        return 0

def _udp_ts_pkt_size(ip: str, reserve: int = 0) -> int:
    """MPEG-TS UDP payload size that fits inside the path MTU to ip (never IP-fragmented).

    reserve: bytes a relay adds in front of each datagram (the RTP header).
    """
    mtu_guess = _path_mtu(ip)
    pkt = _best_ts_pkt_size(mtu_guess - reserve, ":" in str(ip))
    if mtu_guess < 1500:
        logging.info("Path MTU to %s is %d → TS pkt_size %d (avoids IP fragmentation).",
                     ip, mtu_guess, pkt)
    return pkt

def _path_mtu(ip: str) -> int:
    """Path MTU to ip, capped at the local Ethernet default (1500 when unknown).

    Callers must use this rather than the rounded TS packet size to decide
    whether the path is tunneled: _best_ts_pkt_size rounds down to a multiple
    of 188, so 1420 (WireGuard), 1400 (OpenVPN), 1492 (PPPoE) and 1500 all
    yield the same 1316 — a 'pkt_size < 1316' test never fires on any of them.
    """
    mtu = _route_mtu(ip) or 1500
    return min(1500, mtu) if mtu > 0 else 1500

def _parse_bitrate_bits(bstr: str) -> int:
    if not bstr: return 0
    s = str(bstr).strip().lower()
    try:
        if s.endswith("k"):
            return int(float(s[:-1]) * 1000)
        if s.endswith("m"):
            return int(float(s[:-1]) * 1_000_000)
        if s.endswith("g"):
            return int(float(s[:-1]) * 1_000_000_000)
        return int(float(s))
    except Exception:
        return 0

def _format_bits(bits: int) -> str:
    if bits >= 1_000_000:
        return f"{max(1, int(bits/1_000_000))}M"
    if bits >= 1000:
        return f"{max(1, int(bits/1000))}k"
    return str(max(1, bits))

def _target_bpp(codec: str, fps: int) -> float:
    c = (codec or "h.264").lower()
    if c in ("h.265","hevc"):
        base = 0.045
    else:
        base = 0.07
    if fps >= 90:
        base += 0.02
    return base

def _safe_nvenc_preset(preset: str) -> str:
    preset = (preset or "").strip().lower()
    alias_map = {
        "ultrafast": "p1", "superfast": "p2", "veryfast": "p3",
        "fast": "p4", "medium": "p5", "slow": "p6", "slower": "p7",
        "veryslow": "p7",
        "ll": "ll", "low-latency": "ll", "low_latency": "ll",
        "llhq": "llhq", "llhp": "llhp",
        "ull": "llhp", "ultra-low-latency": "llhp", "ultra_low_latency": "llhp",
        "zerolatency": "llhp", "realtime": "llhp",
        "hq": "hq", "hp": "hp",
        "lossless": "lossless", "lossless-highperf": "losslesshp",
        "bd": "bd", "high-quality": "hq", "high-performance": "hp"
    }

    allowed = {
        "default", "fast", "medium", "slow", "hp", "hq", "bd",
        "ll", "llhq", "llhp", "lossless", "losslesshp",
        "p1", "p2", "p3", "p4", "p5", "p6", "p7"
    }

    mapped = alias_map.get(preset, preset)
    return mapped if mapped in allowed else "p4"

_CPU_PRESET_ALIAS = {
    "p1": "ultrafast", "p2": "superfast", "p3": "veryfast", "p4": "fast",
    "p5": "medium", "p6": "slow", "p7": "veryslow",
    "ll": "ultrafast", "llhq": "ultrafast", "llhp": "ultrafast",
    "hq": "veryfast", "hp": "veryfast", "bd": "slow",
    "speed": "ultrafast", "balanced": "medium", "quality": "slow",
    "lossless": "veryslow", "default": "",
}
_X264_PRESETS = {
    "ultrafast", "superfast", "veryfast", "faster", "fast",
    "medium", "slow", "slower", "veryslow", "placebo",
}

def _safe_x264_preset(preset: str) -> str:
    """Map NVENC/QSV-style preset names onto libx264/libx265 presets.

    The GUI offers presets from several backends in one list; passing e.g.
    'llhp' or 'p4' straight to libx264 makes ffmpeg abort at startup.
    """
    p = (preset or "").strip().lower()
    if not p:
        return ""
    mapped = _CPU_PRESET_ALIAS.get(p, p)
    if mapped == "":
        return ""
    if mapped not in _X264_PRESETS:
        logging.warning("Preset '%s' is not a libx264/libx265 preset — using 'ultrafast'.", preset)
        return "ultrafast"
    return mapped

_X264_TUNES = {"film", "animation", "grain", "stillimage", "psnr", "ssim", "fastdecode", "zerolatency"}
_X265_TUNES = {"psnr", "ssim", "grain", "fastdecode", "zerolatency", "animation"}
_CPU_TUNE_ALIAS = {
    "zerolatency": "zerolatency", "ull": "zerolatency",
    "ultra-low-latency": "zerolatency", "ultra_low_latency": "zerolatency",
    "low-latency": "zerolatency", "low_latency": "zerolatency",
    "ll": "zerolatency", "realtime": "zerolatency",
    "performance": "zerolatency", "high-performance": "zerolatency",
    "hq": "", "high-quality": "", "quality": "", "auto": "", "default": "",
    "none": "", "lossless": "", "lossless-highperf": "", "blu-ray": "", "bluray": "",
}

def _safe_cpu_tune(codec: str, tune: str) -> str:
    """Map backend-specific tune names onto valid x264/x265 tunes ('' = default)."""
    t = (tune or "").strip().lower()
    if not t:
        return ""
    mapped = _CPU_TUNE_ALIAS.get(t, t)
    if mapped == "":
        return ""
    valid = _X265_TUNES if codec in ("h.265", "hevc") else _X264_TUNES
    if mapped not in valid:
        logging.warning("Tune '%s' not valid for %s CPU encode — using 'zerolatency'.", tune, codec)
        return "zerolatency"
    return mapped

def _norm_qp(qp):
    try:
        q = int(qp)
        return str(max(0, min(51, q)))
    except Exception:
        return ""

def _slices_count() -> int:
    """Slices per frame for VAAPI encodes (1 = whole frame; >1 confines loss to one band).

    LINUXPLAY_SLICES env var overrides the --slices flag for quick testing.
    """
    val = None
    env = os.environ.get("LINUXPLAY_SLICES")
    if env:
        try:
            val = int(env)
        except Exception:
            pass
    if val is None:
        try:
            val = int(getattr(HOST_ARGS, "slices", 4))
        except Exception:
            val = 4
    return max(1, min(16, val))

def _udp_buffer_sizes(pkt_size):
    """(fifo_size, buffer_size) for UDP outputs. Tunnels (sub-1500 path MTU)
    and Wi-Fi get the larger burst buffers — undersized buffers drop TS
    packets, which shows up as slice/macroblock artifacts on the client."""
    if host_state.net_mode in ("wifi", "vpn") or pkt_size < 1316:
        return 131072, 262144
    return 65536, 262144

def _pick_encoder_args(codec: str, hwenc: str, preset: str, gop: str, qp: str,
                       tune: str, bitrate: str, pix_fmt: str):
    codec = (codec or "h.264").lower()
    hwenc = (hwenc or "auto").lower()
    preset_l = (preset or "").strip().lower()
    tune_l = (tune or "").strip().lower()
    qp = _norm_qp(qp)
    extra_filters, enc = [], []

    def ensure(name: str) -> bool:
        ok = ffmpeg_has_encoder(name)
        if not ok:
            logging.warning("Requested encoder '%s' not found; falling back to CPU.", name)
        return ok

    if hwenc == "auto":
        if codec == "h.264":
            if has_nvidia() and ffmpeg_has_encoder("h264_nvenc"):
                hwenc = "nvenc"
            elif is_intel_cpu() and ffmpeg_has_encoder("h264_qsv"):
                hwenc = "qsv"
            elif has_vaapi() and ffmpeg_has_encoder("h264_vaapi"):
                hwenc = "vaapi"
            else:
                hwenc = "cpu"
        elif codec == "h.265":
            if has_nvidia() and ffmpeg_has_encoder("hevc_nvenc"):
                hwenc = "nvenc"
            elif is_intel_cpu() and ffmpeg_has_encoder("hevc_qsv"):
                hwenc = "qsv"
            elif has_vaapi() and ffmpeg_has_encoder("hevc_vaapi"):
                hwenc = "vaapi"
            else:
                hwenc = "cpu"
        else:
            hwenc = "cpu"

    adaptive = getattr(HOST_ARGS, "adaptive", False)

    if "vaapi" in hwenc:
        if bitrate and str(bitrate).lower() not in ("0", "auto"):
            # Peak-constrained VBR: caps per-frame size (esp. I-frames) and total
            # datagram rate. CQP ignores the bitrate cap entirely — I-frames can
            # hit ~10x the average frame size, and on lossy paths every IDR
            # datagram is a corruption opportunity.
            dynamic_flags = [
                "-rc_mode", "VBR",
                "-b:v", bitrate,
                "-maxrate", bitrate,
                "-bufsize", bitrate,
            ]
        else:
            dynamic_flags = [
                "-rc_mode", "CQP",
                "-qp", qp or "23",
            ]

    elif "nvenc" in hwenc:
        if adaptive:
            dynamic_flags = [
                "-rc", "vbr",
                "-maxrate", bitrate or "15M",
                "-cq", qp or "23",
            ]
        else:
            dynamic_flags = [
                "-rc", "constqp",
            ] + (["-qp", qp] if qp else [])

    elif "qsv" in hwenc:
        dynamic_flags = [
            "-rc_mode", "ICQ",
            "-icq_quality", qp or "23",
        ]

    else:
        dynamic_flags = [
            "-crf", qp or "23",
        ]

    try:
        gop_val = int(gop)
        use_gop = gop_val > 0
    except Exception:
        gop_val, use_gop = 0, False

    def _nvenc_tune_args():
        if tune_l in ("zerolatency", "ull", "ultra-low-latency", "ultra_low_latency", "realtime"):
            return ["-tune", "ull"]
        if tune_l in ("low-latency", "ll", "low_latency"):
            return ["-tune", "ll"]
        if tune_l in ("hq", "film", "quality", "high_quality"):
            return ["-tune", "hq"]
        if tune_l in ("lossless",):
            return ["-tune", "lossless"]
        return ["-tune", "ll"]

    if codec == "h.264":
        if hwenc == "nvenc" and ensure("h264_nvenc"):
            enc = [
                "-c:v", "h264_nvenc",
                "-preset", _safe_nvenc_preset(preset_l or "llhq"),
                *(["-g", str(gop_val)] if use_gop else []),
                "-bf", "0", "-rc-lookahead", "0", "-refs", "1",
                "-flags2", "+fast",
                *dynamic_flags,
                "-pix_fmt", pix_fmt,
                "-bsf:v", "h264_mp4toannexb",
                *_nvenc_tune_args()
            ]

        elif hwenc == "qsv" and ensure("h264_qsv"):
            enc = ["-c:v", "h264_qsv", *dynamic_flags,
                   "-pix_fmt", pix_fmt, "-bsf:v", "h264_mp4toannexb"]

        elif hwenc == "vaapi" and has_vaapi() and ensure("h264_vaapi"):
            va_fmt = _vaapi_fmt_for_pix_fmt(pix_fmt, codec)
            extra_filters += [
                "-vf", f"format={va_fmt},hwupload",
                "-vaapi_device", "/dev/dri/renderD128"
            ]
            enc = [
                "-c:v", "h264_vaapi",
                "-bf", "0",
                *(["-g", str(gop_val)] if use_gop else []),
                *dynamic_flags,
                "-slices", str(_slices_count()),
                "-pix_fmt", pix_fmt,
                "-bsf:v", "h264_mp4toannexb"
            ]

        else:
            enc = [
                "-c:v", "libx264",
                "-preset", _safe_x264_preset(preset_l) or "ultrafast",
                "-tune", _safe_cpu_tune(codec, tune_l) or "zerolatency",
                *(["-g", str(gop_val)] if use_gop else []),
                *dynamic_flags,
                "-pix_fmt", pix_fmt,
                "-bsf:v", "h264_mp4toannexb"
            ]
            if tune_l in ("zerolatency", "ultra-low-latency", "ull", "low-latency", "ll"):
                enc += ["-x264-params", "scenecut=0"]

    elif codec == "h.265":
        if hwenc == "nvenc" and ensure("hevc_nvenc"):
            enc = [
                "-c:v", "hevc_nvenc",
                "-preset", _safe_nvenc_preset(preset_l or "p5"),
                *(["-g", str(gop_val)] if use_gop else []),
                "-bf", "0", "-rc-lookahead", "0", "-refs", "1",
                "-flags2", "+fast",
                *dynamic_flags,
                "-pix_fmt", pix_fmt,
                "-bsf:v", "hevc_mp4toannexb",
                *_nvenc_tune_args()
            ]

        elif hwenc == "qsv" and ensure("hevc_qsv"):
            enc = ["-c:v", "hevc_qsv", *dynamic_flags,
                   "-pix_fmt", pix_fmt, "-bsf:v", "hevc_mp4toannexb"]

        elif hwenc == "vaapi" and has_vaapi() and ensure("hevc_vaapi"):
            va_fmt = _vaapi_fmt_for_pix_fmt(pix_fmt, codec)
            extra_filters += [
                "-vf", f"format={va_fmt},hwupload",
                "-vaapi_device", "/dev/dri/renderD128"
            ]
            enc = [
                "-c:v", "hevc_vaapi",
                "-bf", "0",
                *(["-g", str(gop_val)] if use_gop else []),
                *dynamic_flags,
                "-slices", str(_slices_count()),
                "-pix_fmt", pix_fmt,
                "-bsf:v", "hevc_mp4toannexb"
            ]

        else:
            enc = [
                "-c:v", "libx265",
                "-preset", _safe_x264_preset(preset_l) or "ultrafast",
                "-tune", _safe_cpu_tune(codec, tune_l) or "zerolatency",
                *(["-g", str(gop_val)] if use_gop else []),
                *dynamic_flags,
                "-pix_fmt", pix_fmt,
                "-bsf:v", "hevc_mp4toannexb"
            ]
            if tune_l in ("zerolatency", "ultra-low-latency", "ull", "low-latency", "ll"):
                enc += ["-x265-params", "scenecut=0:rc-lookahead=0"]

    return extra_filters, enc

def _pick_kms_device():
    for cand in ("card0","card1","card2"):
        p = f"/dev/dri/{cand}"
        if os.path.exists(p):
            return p
    return "/dev/dri/card0"

def _prepend_filter(extra_filters, prefix):
    """Insert `prefix,` at the front of a filter list's -vf value (or add one)."""
    out = list(extra_filters or [])
    for i in range(len(out) - 1):
        if out[i] == "-vf":
            out[i + 1] = f"{prefix},{out[i + 1]}"
            return out
    return out + ["-vf", prefix]


def _parse_resolution(value):
    """Parse a stream size: 'WxH' -> (w, h); a native/auto alias or junk -> None.

    None means "capture each monitor at its own resolution" — the historic
    behaviour, and the only one that needs no scaling anywhere.
    """
    s = str(value or "").strip().lower()
    if s in NATIVE_RESOLUTION_ALIASES:
        return None
    m = re.fullmatch(r"(\d{2,5})x(\d{2,5})", s)
    if not m:
        return None
    w, h = int(m.group(1)), int(m.group(2))
    if 16 <= w <= 16384 and 16 <= h <= 16384:
        return (w, h)
    return None


def _portal_stream_size(portal_stream, stream_size=None):
    """The size the portal feeder writes into the pipe — and the encoder reads.

    The portal reports the stream's own size, which is not always what the
    monitor probe reports: a scaled output is rounded somewhere (a 3840x2160
    panel at 175% is 2194.29x1234.29, and kscreen-doctor says 2195x1235 while
    the portal says 2194x1234). The feeder scales the capture to exactly these
    numbers, and ffmpeg reads raw BGRx frames back off that same pipe, so both
    must ask for the same size: a -video_size one pixel off makes every decoded
    frame start mid-row, which shears the picture and rolls it a couple of rows
    per frame.
    """
    if stream_size:
        return (int(stream_size[0]), int(stream_size[1]))
    return (int(portal_stream["w"]), int(portal_stream["h"]))


def _normalise_codec(value) -> str:
    """Map placeholder encoder values to a real codec name.

    "none" is the argparse default and old launcher configs still carry it; it
    means "no explicit choice", not "no codec". Left as-is it makes
    _pick_encoder_args return an empty list, and the MPEG-TS muxer then falls
    back to mpeg2video at the H.264 bitrate floor.
    """
    name = str(value or "").strip().lower()
    if name in ("h.265", "hevc", "h265"):
        return "h.265"
    return "h.264"


def build_video_cmd(args, bitrate, monitor_info, video_port, portal_stream=None, stream_size=None,
                    gpu_feeder=False):
    try:
        # float() first so a fractional --framerate (29.97) resolves the same
        # way the portal feeder resolves it instead of raising there.
        fps_i = int(float(str(args.framerate)))
    except Exception:
        fps_i = 60

    w, h, ox, oy = monitor_info
    # cap_* is what the encoder is fed: the monitor's own size unless the user
    # asked for a fixed stream size, in which case the capture is rescaled.
    # The portal is the exception: its feeder writes its own size into the pipe,
    # and that probe-independent size is what -video_size must say.
    if portal_stream:
        cap_w, cap_h = _portal_stream_size(portal_stream, stream_size)
    else:
        cap_w, cap_h = stream_size or (w, h)
    if (cap_w, cap_h) != (w, h) and abs((cap_w / cap_h) - (w / h)) / (w / h) > 0.02:
        logging.warning(
            "Stream size %dx%d has a different aspect ratio than the %dx%d monitor — "
            "the picture will be stretched. %dx%d keeps it 1:1.",
            cap_w, cap_h, w, h, cap_w, int(round(cap_w * h / w))
        )
    preset = args.preset.strip().lower() if args.preset else ""
    gop, qp, tune, pix_fmt = args.gop, args.qp, args.tune, args.pix_fmt

    codec_name = _normalise_codec(args.encoder)
    min_bits = int(cap_w) * int(cap_h) * max(1, fps_i) * _target_bpp(codec_name, fps_i)
    cur_bits = _parse_bitrate_bits(bitrate)
    bitrate_off = str(bitrate).strip().lower() in ("0", "auto", "")
    if cur_bits < min_bits and not bitrate_off:
        logging.warning(
            "Bitrate %s is below the recommended %s for %dx%d@%dfps — honoring your "
            "setting (expect quality loss on busy scenes). --bitrate 0 = CQP quality "
            "mode; leave unset for the auto floor.",
            str(bitrate), _format_bits(int(min_bits)), cap_w, cap_h, fps_i
        )
    elif bitrate_off and str(bitrate).strip() not in ("0", "auto"):
        safe_str = _format_bits(int(min_bits))
        logging.warning("No bitrate set; using %s for %dx%d@%dfps.", safe_str, cap_w, cap_h, fps_i)
        bitrate = safe_str
        host_state.current_bitrate = safe_str

    ip = getattr(host_state, "client_ip", None)
    if not ip or not isinstance(ip, str) or ip.strip().lower() in ("none", "", "0.0.0.0"):
        logging.error(f"build_video_cmd: invalid client IP ({ip!r}) — refusing to build ffmpeg command.")
        return None

    base_in = [*(_ffmpeg_base_cmd()), *(_input_ll_flags())]
    disp = args.display
    if "." not in disp:
        disp = f"{disp}.0"

    capture_pref = (os.environ.get("LINUXPLAY_CAPTURE", "auto") or "auto").lower()
    kms_available = ffmpeg_has_device("kmsgrab")
    vaapi_available = has_vaapi()

    def _vaapi_possible_for_codec():
        return (
            (codec_name == "h.264" and ffmpeg_has_encoder("h264_vaapi")) or
            (codec_name == "h.265" and ffmpeg_has_encoder("hevc_vaapi"))
        )

    use_kms = False
    if capture_pref == "kmsgrab":
        use_kms = True
    elif capture_pref == "auto" and kms_available:
        if ((args.hwenc in ("auto", "vaapi") and vaapi_available and _vaapi_possible_for_codec())
            or (args.hwenc == "cpu")):
            use_kms = True

    session = _session_type()
    if portal_stream:
        pw, ph = int(portal_stream["w"]), int(portal_stream["h"])
        logging.info("Linux capture: portal/PipeWire node %s (%sx%s) selected (pref=%s).",
                     portal_stream.get("node"), pw, ph, capture_pref)
        # The GPU feeder writes NV12 with GStreamer's padded rows: read those, crop them off.
        in_w, in_h = portal_capture.nv12_frame_dims(cap_w, cap_h) if gpu_feeder else (cap_w, cap_h)
        crop = [f"crop={cap_w}:{cap_h}:0:0"] if (in_w, in_h) != (cap_w, cap_h) else []
        input_side = [
            *base_in,
            "-f", "rawvideo",
            "-pixel_format", "nv12" if gpu_feeder else "bgr0",
            "-video_size", f"{in_w}x{in_h}",
            "-framerate", str(fps_i),
            "-i", "-",
        ]
        if (cap_w, cap_h) != (pw, ph):
            logging.info("Capture %dx%d → streaming %dx%d (scaled in the feeder).",
                         pw, ph, cap_w, cap_h)
        extra_filters, encode = _pick_encoder_args(
            codec=codec_name, hwenc=args.hwenc, preset=preset,
            gop=gop, qp=qp, tune=tune, bitrate=bitrate, pix_fmt=pix_fmt
        )
        if any(x in encode for x in ("h264_vaapi", "hevc_vaapi")):
            extra_filters = ["-vf", ",".join(crop + ["format=nv12", "hwupload"]),
                             "-vaapi_device", "/dev/dri/renderD128"]
            # The encoder takes VAAPI surfaces uploaded from nv12: the stream is
            # 4:2:0 whatever --pix_fmt says. ffmpeg used to ignore the flag with
            # a warning that -loglevel error hid; say it once and drop it.
            if "-pix_fmt" in encode:
                i = encode.index("-pix_fmt")
                encode = encode[:i] + encode[i + 2:]
            if (pix_fmt or "").lower() not in ("", "nv12", "yuv420p"):
                _info_once("vaapi-pix-fmt",
                           "VAAPI encodes 4:2:0 from nv12 surfaces — --pix_fmt %s has no "
                           "effect on the portal path.", pix_fmt)
        else:
            extra_filters = ["-vf", ",".join(crop + [f"format={pix_fmt or 'yuv420p'}"])]
        output_side = _output_sync_flags()
        pkt_size = _video_pkt_size(ip)
        path_mtu = _path_mtu(ip)
        if path_mtu < 1500 and getattr(host_state, "net_mode", "lan") == "lan":
            logging.info("Tunneled path detected (path MTU %d, pkt_size %d) — "
                         "using larger UDP buffers.", path_mtu, pkt_size)
        fifo_size, buffer_size = _udp_buffer_sizes(pkt_size)
        dest_ip, dest_port = _video_dest(ip, video_port)
        out = [
            *(_mpegts_ll_mux_flags()),
            "-flags", "+low_delay",
            "-f", "mpegts",
            *_marker_opt(),
            (
                f"udp://{dest_ip}:{dest_port}"
                f"?pkt_size={pkt_size}"
                f"&buffer_size={buffer_size}"
                f"&fifo_size={fifo_size}"
                f"&overrun_nonfatal=1"
                f"&max_delay=0"
            ),
        ]
        return input_side + output_side + (extra_filters or []) + encode + out

    if session == "wayland" and not use_kms:
        if capture_pref == "auto" and kms_available:
            logging.warning("Wayland session: forcing kmsgrab capture (x11grab only sees XWayland windows).")
            use_kms = True
        elif capture_pref == "auto":
            raise RuntimeError(
                "Wayland session detected but neither portal capture nor kmsgrab is available. "
                "Native Wayland windows cannot be captured with x11grab; "
                "install gst-launch-1.0 with the pipewiresrc plugin (gst-plugin-pipewire) "
                "and jeepney, or run the host under X11."
            )
        else:
            logging.warning(
                "LINUXPLAY_CAPTURE=%s forced under Wayland: native Wayland windows will NOT appear in the stream.",
                capture_pref,
            )
    if use_kms and session == "wayland" and not _kmsgrab_perms_ok():
        logging.warning(
            "kmsgrab under Wayland needs elevated capture permissions; if capture fails, run:\n"
            "    sudo setcap cap_sys_admin+ep \"$(command -v ffmpeg)\""
        )
    if use_kms:
        kms_dev = os.environ.get("LINUXPLAY_KMS_DEVICE", _pick_kms_device())
        logging.info("Linux capture: kmsgrab (%s) selected (pref=%s).", kms_dev, capture_pref)
        input_side = [
            *base_in,
            "-f", "kmsgrab",
            "-framerate", str(fps_i),
            "-device", kms_dev,
            "-i", "-",
        ]

        extra_filters, encode = _pick_encoder_args(
            codec=codec_name, hwenc=args.hwenc, preset=preset,
            gop=gop, qp=qp, tune=tune, bitrate=bitrate, pix_fmt=pix_fmt
        )

        # kmsgrab hands over the compositor's framebuffer — on a multi-monitor
        # desktop that is the whole layout, not the monitor — so the monitor's
        # rectangle must be cropped out before anything else. The chain is
        # keyed off the encoder that was actually chosen, not args.hwenc:
        # "auto" can resolve to nvenc/qsv/libx264 while the request still
        # reads "auto", and a DRM-PRIME frame that never gets hwdownload-ed
        # makes those encoders exit immediately (black screen + restart loop).
        _crop = f"crop={w}:{h}:{ox}:{oy}"
        _scale = f"scale={cap_w}:{cap_h}" if (cap_w, cap_h) != (w, h) else ""
        if any(x in encode for x in ("h264_vaapi", "hevc_vaapi")):
            _vaapi_fmt = {
                "nv12": "nv12", "yuv420p": "nv12",
                "p010": "p010", "yuv420p10": "p010"
            }.get((pix_fmt or "nv12").lower(), "nv12")
            # crop is not hardware-aware on older FFmpeg builds, so crop in
            # software and upload the monitor-sized frame back to VAAPI.
            _cpu_filters = ",".join(x for x in ("hwdownload", _crop, _scale,
                                                f"format={_vaapi_fmt}", "hwupload") if x)
            extra_filters = ["-vf", _cpu_filters,
                             "-vaapi_device", "/dev/dri/renderD128"]
        else:
            _cpu_filters = ",".join(x for x in (f"hwdownload,format={pix_fmt or 'yuv420p'}",
                                                _crop, _scale) if x)
            extra_filters = ["-vf", _cpu_filters]

    else:
        logging.info("Linux capture: x11grab selected (pref=%s, kms=%s).", capture_pref, kms_available)
        input_arg = f"{disp}+{ox},{oy}"
        input_side = [
            *base_in,
            "-f", "x11grab",
            "-draw_mouse", "0",
            "-framerate", str(fps_i),
            "-video_size", f"{w}x{h}",       # the grabbed region is the whole monitor
            "-i", input_arg,
        ]
        extra_filters, encode = _pick_encoder_args(
            codec=codec_name, hwenc=args.hwenc, preset=preset,
            gop=gop, qp=qp, tune=tune, bitrate=bitrate, pix_fmt=pix_fmt
        )
        if (cap_w, cap_h) != (w, h):
            extra_filters = _prepend_filter(extra_filters, f"scale={cap_w}:{cap_h}")

    output_side = _output_sync_flags()
    pkt_size = _video_pkt_size(ip)
    path_mtu = _path_mtu(ip)
    if path_mtu < 1500 and getattr(host_state, "net_mode", "lan") == "lan":
        logging.info("Tunneled path detected (path MTU %d, pkt_size %d) — "
                     "using larger UDP buffers.", path_mtu, pkt_size)
    fifo_size, buffer_size = _udp_buffer_sizes(pkt_size)
    dest_ip, dest_port = _video_dest(ip, video_port)

    out = [
        *(_mpegts_ll_mux_flags()),
        "-flags", "+low_delay",
        "-f", "mpegts",
        *_marker_opt(),
        (
            f"udp://{dest_ip}:{dest_port}"
            f"?pkt_size={pkt_size}"
            f"&buffer_size={buffer_size}"
            f"&fifo_size={fifo_size}"
            f"&overrun_nonfatal=1"
            f"&max_delay=0"
        ),
    ]

    full_cmd = input_side + output_side + (extra_filters or []) + encode + out
    return full_cmd

AUDIO_WATCH_SECS = 3.0          # how often a session re-checks the audio source
AUDIO_SILENCE_DB = -60          # below this for …
AUDIO_SILENCE_SECS = 10         # … this long counts as silence

def _pactl(*args, timeout=2.0):
    """pactl's output, or None when PulseAudio/PipeWire-pulse cannot be asked."""
    if not which("pactl"):
        return None
    try:
        return subprocess.check_output(["pactl", *args], text=True,
                                       stderr=subprocess.DEVNULL, timeout=timeout)
    except Exception:
        return None

def _pulse_sources():
    """{source name: state} from `pactl list short sources` ({} if unknown)."""
    out = _pactl("list", "short", "sources") or ""
    sources = {}
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 5:
            sources[parts[1]] = parts[4].strip().upper()
    return sources

def _audio_source_setting():
    """'auto', or the source the user pinned (PULSE_MONITOR, then --audio_source)."""
    env = os.environ.get("PULSE_MONITOR", "").strip()
    if env:
        return env
    return str(getattr(HOST_ARGS, "audio_source", "auto") or "auto").strip()

def _pick_audio_source(sources=None):
    """(source, why) for the audio encoder to capture.

    auto follows the default sink, i.e. what the host's own speakers play.
    The old pick, "the first monitor that is RUNNING at connect", captured
    whatever happened to be playing then and never moved: a VR headset's
    sink that later went idle, or HDMI after the headset took over. The
    stream then carried digital silence with nothing on either end
    noticing. A pinned name is used as given (a sink name gets .monitor).
    """
    if sources is None:
        sources = _pulse_sources()
    setting = _audio_source_setting()
    if setting.lower() not in ("", "auto", "default"):
        if setting in sources or setting.endswith(".monitor") or setting.startswith("@"):
            return setting, "pinned"
        return f"{setting}.monitor", "pinned"
    sink = (_pactl("get-default-sink") or "").strip()
    if sink and f"{sink}.monitor" in sources:
        return f"{sink}.monitor", "default sink"
    best = None
    for name, state in sources.items():
        if name.endswith(".monitor"):
            if state == "RUNNING":
                best = name
                break
            if state == "IDLE" and not best:
                best = name
    if best:
        return best, "first playing monitor (default sink unknown)"
    return "@DEFAULT_MONITOR@", "PulseAudio default monitor"

def _fmt_dur(secs):
    secs = int(max(0, secs))
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h{m:02d}m" if h else (f"{m}m{s:02d}s" if m else f"{s}s")

def _audio_silence_event(line, ending=False):
    """Fold one silencedetect line from the audio encoder into the session stats.

    ending: the encoder is being stopped (session over, or the capture is
    moving to another sink). silencedetect closes an open silence at end of
    stream, and that must not read as sound coming back.
    """
    st = host_state.audio_stats
    src = host_state.audio_source or "?"
    now = time.time()
    if "silence_start:" in line:
        if st["silent_since"] is None:
            st["silent_since"] = now - AUDIO_SILENCE_SECS
            logging.info("Audio: %s silent for %ds+ (nothing playing there?).",
                         src, AUDIO_SILENCE_SECS)
        return
    m = re.search(r"silence_duration:\s*([\d.]+)", line)
    dur = float(m.group(1)) if m else (now - (st["silent_since"] or now))
    st["silent_since"] = None
    st["silence_total"] += dur
    st["silence_longest"] = max(st["silence_longest"], dur)
    if ending:
        logging.debug("Audio: capture stopped after %s of silence.", _fmt_dur(dur))
        return
    logging.info("Audio: sound on %s again after %s of silence.", src, _fmt_dur(dur))

def _audio_report():
    """One line on what the session's audio did; logged when the session ends."""
    st = host_state.audio_stats
    now = time.time()
    span = max(1.0, now - st["since"])
    silent, longest = st["silence_total"], st["silence_longest"]
    if st["silent_since"] is not None:            # still silent at the end
        cur = now - st["silent_since"]
        silent += cur
        longest = max(longest, cur)
    store = host_state.encoder_stats.get("Audio") or {}
    sent = float(store.get("total_banked", 0.0)) + float(store.get("total_size") or 0.0)
    names = [n for _t, n in st["sources"]] or [host_state.audio_source or "?"]
    chain = " → ".join(dict.fromkeys(names))
    return (f"Audio report: {_fmt_dur(span)} from {chain} "
            f"({st['switches']} source switches), {sent / 1e6:.1f} MB sent, "
            f"{host_state.stream_restarts.get('Audio', 0)} encoder restarts, "
            f"silent {100.0 * silent / span:.0f}% (longest {_fmt_dur(longest)}).")

def _audio_watch():
    """Keep the audio capture on the right source while a session runs.

    Moves to the new default sink when it changes (auto mode), and says so
    when a pinned source disappears. Called from the session manager.
    """
    now = time.monotonic()
    if now - host_state.audio_watch_ts < AUDIO_WATCH_SECS:
        return
    host_state.audio_watch_ts = now
    sources = _pulse_sources()
    if not sources:
        return                                   # pactl unavailable: nothing to compare
    current = host_state.audio_source
    if current is None:
        return                                   # encoder still building its command
    want, why = _pick_audio_source(sources)
    if why == "pinned":
        if current and current not in sources and not current.startswith("@"):
            _warn_throttled("audio-pinned-gone",
                            f"Audio: pinned source {current} is gone — the stream carries "
                            f"nothing until it returns (--audio_source auto follows the "
                            f"default sink).", interval=300.0)
        return
    if not want or want == current:
        return
    epoch = host_state.session_epoch
    with host_state.video_thread_lock:
        # Under the lock stop_streams_only() holds for a whole teardown, so a
        # move can never resurrect audio for a session that just ended.
        if not (host_state.session_active and host_state.session_epoch == epoch):
            return
        old = host_state.audio_thread
        if old is None:
            return
        logging.info("Audio: %s — moving capture from %s to %s.",
                     "default sink changed" if current in sources else
                     f"{current} disappeared", current, want)
        host_state.audio_stats["switches"] += 1
        try:
            old.stop()
            old.join(timeout=2)
        except Exception:
            pass
        host_state.audio_thread = StreamThread(None, "Audio", cmd_factory=build_audio_cmd)
        host_state.audio_thread.start()

def build_audio_cmd():
    opus_app = os.environ.get("LP_OPUS_APP", "voip")
    net_mode = getattr(host_state, "net_mode", "lan")
    # 20 ms frames on explicit wifi/vpn halve audio packet rate on WAN unless
    # LP_OPUS_FD was set explicitly.
    default_fd = "20" if net_mode in ("wifi", "vpn") else "10"
    opus_fd  = os.environ.get("LP_OPUS_FD", default_fd)

    aud_pkt = _udp_ts_pkt_size(str(host_state.client_ip))
    tunneled = _path_mtu(str(host_state.client_ip)) < 1500
    aud_buf = "4194304" if (net_mode in ("wifi", "vpn") or tunneled) else "1048576"
    aud_delay = "150000" if (net_mode in ("wifi", "vpn") or tunneled) else "0"

    mon, why = _pick_audio_source()
    if mon != host_state.audio_source:
        host_state.audio_stats["sources"].append((time.time(), mon))
    host_state.audio_source = mon
    logging.info("Audio source: %s (%s).", mon, why)

    channels = 2
    if which("pactl"):
        try:
            src_info = subprocess.check_output(
                ["pactl", "list", "sources"], text=True, stderr=subprocess.DEVNULL
            )
            name_idx = src_info.find(f"Name: {mon}")
            if name_idx != -1:
                m = re.search(r"\s(\d+)ch\s", src_info[name_idx:name_idx + 2000])
                if m:
                    channels = int(m.group(1))
        except Exception as e:
            logging.warning("Audio channel detection failed: %s", e)
    if channels not in [1, 2, 6, 8]:
        channels = 2

    logging.info("Detected %s channel(s): %s", channels, "Surround" if channels > 2 else "Stereo")

    # level+info: silencedetect reports at info level, so let info through
    # with a level tag and have the stderr reader drop the rest of it.
    base = _ffmpeg_base_cmd()
    base[base.index("-loglevel") + 1] = "level+info"
    # One capture read per Opus frame. Left alone, ffmpeg's pulse input reads
    # 50 ms at a time, so 20 ms frames left in lumps of two or three, each up
    # to 41 ms late. The input is the demuxer's default s16le stereo 48 kHz,
    # 192 bytes a millisecond; pipewire-pulse won't go below 5.3 ms.
    try:
        fragment = ["-fragment_size", str(round(192 * float(opus_fd)))]
    except ValueError:
        fragment = []
    input_side = [
        *base,
        *(_input_ll_flags()),
        *fragment,
        "-f", "pulse",
        "-i", mon,
        "-ac", str(channels),
    ]

    output_side = _output_sync_flags()

    # Timestamps from the sample count, not the wall clock. The input's
    # wall-clock stamp is taken when each 50 ms capture read returns, so reads
    # that fall behind and then catch up get near-equal stamps and time runs
    # backwards ("Queue input is backward in time", "Non-monotonic DTS"; ~17
    # a second for hours on 2026-10-19). asetpts only renumbers frames: no
    # buffering, no samples added or dropped, unlike aresample=async, which
    # pads the audio to follow the stamps. Nothing lines these timestamps up
    # with video's: the client's ffplay plays audio on its own clock.
    encode = [
        "-af", f"asetpts=N/SR/TB,"
               f"silencedetect=noise={AUDIO_SILENCE_DB}dB:duration={AUDIO_SILENCE_SECS}",
        "-c:a", "libopus",
        "-b:a", "384k" if channels > 2 else "128k",
        "-application", opus_app,
        "-frame_duration", opus_fd,
        "-fec", "1",
        "-packet_loss", "10",
    ]

    out = [
        *(_mpegts_ll_mux_flags()),
        *_marker_opt(),
        "-f", "mpegts",
        f"udp://{host_state.client_ip}:{UDP_AUDIO_PORT}"
        f"?pkt_size={aud_pkt}&buffer_size={aud_buf}&overrun_nonfatal=1&max_delay={aud_delay}"
    ]

    return input_side + output_side + encode + out

def _virtual_screen_size():
    mons = getattr(host_state, "monitors", None)
    if not mons:
        try:
            mons = detect_monitors()
        except Exception:
            mons = []
    if not mons:
        return 1920, 1080
    return max(m[0] + m[2] for m in mons), max(m[1] + m[3] for m in mons)

class _UInputInjector:
    """Virtual input devices via evdev/uinput (mouse + keyboard).

    Events are injected at the kernel input layer, so this works identically
    on X11 and Wayland — no xdotool/X-server access needed. Mirrors the
    device split used by other streaming hosts: an absolute pointer
    (position + buttons), a wheel-only relative device, and a keyboard.
    """

    def __init__(self):
        if not HAVE_UINPUT:
            raise RuntimeError("evdev/UInput not available")
        from evdev import UInput, ecodes, AbsInfo
        ec = self._ec = ecodes

        self._key_map = {
            "Escape": ec.KEY_ESC, "Tab": ec.KEY_TAB, "BackSpace": ec.KEY_BACKSPACE,
            "Return": ec.KEY_ENTER, "Insert": ec.KEY_INSERT, "Delete": ec.KEY_DELETE,
            "Pause": ec.KEY_PAUSE, "Print": getattr(ec, "KEY_PRINT", ec.KEY_SYSRQ),
            "Home": ec.KEY_HOME, "End": ec.KEY_END,
            "Left": ec.KEY_LEFT, "Right": ec.KEY_RIGHT, "Up": ec.KEY_UP, "Down": ec.KEY_DOWN,
            "Page_Up": ec.KEY_PAGEUP, "Page_Down": ec.KEY_PAGEDOWN,
            "Shift_L": ec.KEY_LEFTSHIFT, "Shift_R": ec.KEY_RIGHTSHIFT,
            "Control_L": ec.KEY_LEFTCTRL, "Control_R": ec.KEY_RIGHTCTRL,
            "Super_L": ec.KEY_LEFTMETA, "Super_R": ec.KEY_RIGHTMETA,
            "Alt_L": ec.KEY_LEFTALT, "Alt_R": ec.KEY_RIGHTALT,
            "Caps_Lock": ec.KEY_CAPSLOCK, "Num_Lock": ec.KEY_NUMLOCK,
            "Scroll_Lock": ec.KEY_SCROLLLOCK, "space": ec.KEY_SPACE,
            **{f"F{i}": getattr(ec, f"KEY_F{i}") for i in range(1, 13)},
        }
        base_chars = {
            "-": ec.KEY_MINUS, "=": ec.KEY_EQUAL, "[": ec.KEY_LEFTBRACE,
            "]": ec.KEY_RIGHTBRACE, "\\": ec.KEY_BACKSLASH, ";": ec.KEY_SEMICOLON,
            "'": ec.KEY_APOSTROPHE, "`": ec.KEY_GRAVE, ",": ec.KEY_COMMA,
            ".": ec.KEY_DOT, "/": ec.KEY_SLASH,
        }
        shifted_src = {
            "!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6",
            "&": "7", "*": "8", "(": "9", ")": "0", "_": "-", "+": "=",
            "{": "[", "}": "]", "|": "\\", ":": ";", '"': "'", "~": "`",
            "<": ",", ">": ".", "?": "/",
        }
        def _base_key(ch):
            if ch in base_chars:
                return base_chars[ch]
            if ch.isascii() and ch.isalpha():
                return _LETTER_KEY[ch.lower()]
            if ch.isdigit() and ch.isascii():
                return ec.KEY_1 + (int(ch) + 9) % 10   # '1'..'9' -> KEY_1..KEY_9, '0' -> KEY_0
            return None
        def _char_to_key(ch):
            if ch in base_chars:
                return base_chars[ch], False
            if ch in shifted_src:
                code = _base_key(shifted_src[ch])
                if code is not None:
                    return code, True
            if ch.isascii() and ch.isalpha():
                return _LETTER_KEY[ch.lower()], ch.isupper()
            if ch.isdigit() and ch.isascii():
                return (ec.KEY_1 + (int(ch) + 9) % 10), False
            return None, False
        self._char_to_key = _char_to_key

        key_caps = set(self._key_map.values()) | set(base_chars.values())
        key_caps |= set(_LETTER_KEY.values())
        key_caps |= {ec.KEY_1 + i for i in range(10)}
        key_caps |= {ec.KEY_SPACE, ec.KEY_LEFTSHIFT, ec.KEY_RIGHTSHIFT}

        self._vw, self._vh = _virtual_screen_size()
        self.key_caps = key_caps          # kept for tests; the device itself is write-only
        self.kbd = UInput(
            {ec.EV_KEY: sorted(key_caps)},
            name="LinuxPlay Virtual Keyboard",
        )
        self.abs_mouse = UInput(
            {
                ec.EV_KEY: [ec.BTN_LEFT, ec.BTN_MIDDLE, ec.BTN_RIGHT],
                ec.EV_ABS: [
                    (ec.ABS_X, AbsInfo(0, 0, max(0, self._vw - 1), 0, 0, 0)),
                    (ec.ABS_Y, AbsInfo(0, 0, max(0, self._vh - 1), 0, 0, 0)),
                ],
            },
            name="LinuxPlay Virtual Pointer",
        )
        self.wheel_dev = UInput(
            {ec.EV_REL: [ec.REL_WHEEL, ec.REL_HWHEEL]},
            name="LinuxPlay Virtual Wheel",
        )
        self._btn_map = {"1": ec.BTN_LEFT, "2": ec.BTN_MIDDLE, "3": ec.BTN_RIGHT}
        self._wheel_map = {
            "4": (ec.REL_WHEEL, 1), "5": (ec.REL_WHEEL, -1),
            "6": (ec.REL_HWHEEL, -1), "7": (ec.REL_HWHEEL, 1),
        }
        self._auto_shift_keys = set()
        self._shift_pressed = False
        logging.info("uinput virtual devices created; virtual screen %dx%d.", self._vw, self._vh)

    def _resolve_key(self, name):
        if isinstance(name, str) and name in self._key_map:
            return self._key_map[name], False
        if isinstance(name, str) and len(name) == 1:
            return self._char_to_key(name)
        return None, False

    def mouse_abs(self, x, y):
        ec = self._ec
        try:
            x = max(0, min(int(x), self._vw - 1))
            y = max(0, min(int(y), self._vh - 1))
            self.abs_mouse.write(ec.EV_ABS, ec.ABS_X, x)
            self.abs_mouse.write(ec.EV_ABS, ec.ABS_Y, y)
            self.abs_mouse.syn()
            return True
        except Exception as e:
            logging.debug("uinput mouse_abs failed: %s", e)
            return False

    def mouse_button(self, btn, down):
        ec = self._ec
        code = self._btn_map.get(str(btn))
        if code is None:
            return False
        try:
            self.abs_mouse.write(ec.EV_KEY, code, 1 if down else 0)
            self.abs_mouse.syn()
            return True
        except Exception as e:
            logging.debug("uinput mouse_button failed: %s", e)
            return False

    def wheel(self, btn):
        ec = self._ec
        entry = self._wheel_map.get(str(btn))
        if entry is None:
            return False
        axis, val = entry
        try:
            self.wheel_dev.write(ec.EV_REL, axis, val)
            self.wheel_dev.syn()
            return True
        except Exception as e:
            logging.debug("uinput wheel failed: %s", e)
            return False

    def key(self, action, name):
        ec = self._ec
        code, needs_shift = self._resolve_key(name)
        if code is None:
            # Usually a Mac client sending a character the US-layout evdev
            # table cannot produce (Option combos, dead-key accents).
            _warn_throttled(f"keymap:{name}", f"No evdev mapping for key {name!r} — dropped")
            return False
        down = (action == "down")
        try:
            if needs_shift:
                if down:
                    if not self._shift_pressed:
                        self.kbd.write(ec.EV_KEY, ec.KEY_LEFTSHIFT, 1)
                        self._shift_pressed = True
                    self.kbd.write(ec.EV_KEY, code, 1)
                    self.kbd.syn()
                    self._auto_shift_keys.add(code)
                else:
                    self.kbd.write(ec.EV_KEY, code, 0)
                    self.kbd.syn()
                    self._auto_shift_keys.discard(code)
                    if not self._auto_shift_keys and self._shift_pressed:
                        self.kbd.write(ec.EV_KEY, ec.KEY_LEFTSHIFT, 0)
                        self._shift_pressed = False
                        self.kbd.syn()
            else:
                self.kbd.write(ec.EV_KEY, code, 1 if down else 0)
                self.kbd.syn()
            return True
        except Exception as e:
            logging.debug("uinput key failed for %r: %s", name, e)
            return False

_uinput_injector = None
_uinput_injector_lock = threading.Lock()

def _get_uinput_injector():
    """Lazily create the uinput injector; None => fall back to legacy paths.

    Failure is cached as False so we don't retry (and log) on every packet.
    """
    global _uinput_injector
    if _uinput_injector is None and HAVE_UINPUT:
        with _uinput_injector_lock:
            if _uinput_injector is None:
                try:
                    _uinput_injector = _UInputInjector()
                except Exception as e:
                    logging.warning("uinput injection unavailable (%s); using legacy input path.", e)
                    _uinput_injector = False
    return _uinput_injector or None

def _inject_mouse_move(x,y):
    inj = _get_uinput_injector()
    if inj and inj.mouse_abs(x, y):
        return
    if HAVE_PYNPUT:
        try: _mouse.position = (int(x), int(y))
        except Exception as e: logging.debug("pynput move failed: %s", e)
    elif IS_LINUX:
        subprocess.Popen(["xdotool","mousemove",str(x),str(y)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def _inject_mouse_down(btn):
    inj = _get_uinput_injector()
    if inj and inj.mouse_button(btn, True):
        return
    if HAVE_PYNPUT:
        b = {"1": Button.left, "2": Button.middle, "3": Button.right}.get(btn, Button.left)
        try: _mouse.press(b)
        except Exception as e: logging.debug("pynput mousedown failed: %s", e)
    elif IS_LINUX:
        subprocess.Popen(["xdotool","mousedown",btn], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def _inject_mouse_up(btn):
    inj = _get_uinput_injector()
    if inj and inj.mouse_button(btn, False):
        return
    if HAVE_PYNPUT:
        b = {"1": Button.left, "2": Button.middle, "3": Button.right}.get(btn, Button.left)
        try: _mouse.release(b)
        except Exception as e: logging.debug("pynput mouseup failed: %s", e)
    elif IS_LINUX:
        subprocess.Popen(["xdotool","mouseup",btn], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def _inject_scroll(btn):
    if str(btn) not in ("4", "5", "6", "7"):
        return                      # never hand an arbitrary token to xdotool
    inj = _get_uinput_injector()
    if inj and inj.wheel(btn):
        return
    if HAVE_PYNPUT:
        try:
            if btn == "4": _mouse.scroll(0, +1)
            elif btn == "5": _mouse.scroll(0, -1)
            elif btn == "6": _mouse.scroll(-1, 0)
            elif btn == "7": _mouse.scroll(+1, 0)
        except Exception as e:
            logging.debug("pynput scroll failed: %s", e)
    elif IS_LINUX:
        subprocess.Popen(["xdotool","click",btn], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

_key_map = {
    "Escape": Key.esc if HAVE_PYNPUT else None, "Tab": Key.tab if HAVE_PYNPUT else None, "BackSpace": Key.backspace if HAVE_PYNPUT else None,
    "Return": Key.enter if HAVE_PYNPUT else None, "Insert": Key.insert if HAVE_PYNPUT else None, "Delete": Key.delete if HAVE_PYNPUT else None,
    "Home": Key.home if HAVE_PYNPUT else None, "End": Key.end if HAVE_PYNPUT else None,
    "Left": Key.left if HAVE_PYNPUT else None, "Up": Key.up if HAVE_PYNPUT else None, "Right": Key.right if HAVE_PYNPUT else None, "Down": Key.down if HAVE_PYNPUT else None,
    "Page_Up": Key.page_up if HAVE_PYNPUT else None, "Page_Down": Key.page_down if HAVE_PYNPUT else None,
    "Shift_L": Key.shift if HAVE_PYNPUT else None, "Control_L": Key.ctrl if HAVE_PYNPUT else None,
    "Alt_L": Key.alt if HAVE_PYNPUT else None, "Alt_R": (Key.alt_gr if HAVE_PYNPUT and hasattr(Key,"alt_gr") else (Key.alt if HAVE_PYNPUT else None)),
    "Super_L": (Key.cmd if HAVE_PYNPUT else None), "Caps_Lock": (Key.caps_lock if HAVE_PYNPUT else None),
    "F1": Key.f1 if HAVE_PYNPUT else None, "F2": Key.f2 if HAVE_PYNPUT else None, "F3": Key.f3 if HAVE_PYNPUT else None,
    "F4": Key.f4 if HAVE_PYNPUT else None, "F5": Key.f5 if HAVE_PYNPUT else None, "F6": Key.f6 if HAVE_PYNPUT else None,
    "F7": Key.f7 if HAVE_PYNPUT else None, "F8": Key.f8 if HAVE_PYNPUT else None, "F9": Key.f9 if HAVE_PYNPUT else None,
    "F10": Key.f10 if HAVE_PYNPUT else None, "F11": Key.f11 if HAVE_PYNPUT else None, "F12": Key.f12 if HAVE_PYNPUT else None,
    "space": Key.space if HAVE_PYNPUT else None,
}

CHAR_TO_X11 = {
    '-':'minus', '=':'equal', '[':'bracketleft', ']':'bracketright', '\\':'backslash',
    ';':'semicolon', "'":'apostrophe', ',':'comma', '.':'period', '/':'slash', '`':'grave',
    '!':'exclam', '"':'quotedbl', '#':'numbersign', '$':'dollar', '%':'percent',
    '&':'ampersand', '*':'asterisk', '(':'parenleft', ')':'parenright', '_':'underscore',
    '+':'plus', '{':'braceleft', '}':'braceright', '|':'bar', ':':'colon',
    '<':'less', '>':'greater', '?':'question', '£':'sterling', '¬':'notsign', '¦':'brokenbar',
}

NAME_TO_CHAR = {
    'minus':'-', 'equal':'=', 'bracketleft':'[', 'bracketright':']', 'backslash':'\\',
    'semicolon':';', 'apostrophe':"'", 'comma':',', 'period':'.', 'slash':'/', 'grave':'`',
    'exclam':'!', 'quotedbl':'"', 'numbersign':'#', 'dollar':'$', 'percent':'%',
    'ampersand':'&', 'asterisk':'*', 'parenleft':'(', 'parenright':')', 'underscore':'_',
    'plus':'+', 'braceleft':'{', 'braceright':'}', 'bar':'|', 'colon':':',
    'less':'<', 'greater':'>', 'question':'?', 'sterling':'£', 'notsign':'¬', 'brokenbar':'¦',
}

_XDOTOOL_KEYNAME_RE = re.compile(r"^[A-Za-z0-9_]{1,32}$")

def _xdotool_safe_keyname(name):
    """The keysym to hand xdotool for `name`, or None when it is not one.

    `name` comes from the client and xdotool parses a leading '-' as an option
    rather than a key, so only names from the injector's own tables/charset may
    reach its argv.
    """
    if not isinstance(name, str):
        return None
    keyname = CHAR_TO_X11.get(name, name) if len(name) == 1 else name
    return keyname if _XDOTOOL_KEYNAME_RE.match(keyname) else None

def _inject_key(action, name):
    inj = _get_uinput_injector()
    if inj and inj.key(action, name):
        return
    if HAVE_PYNPUT:
        k = _key_map.get(name)
        try:
            if k:
                (_keys.press if action == "down" else _keys.release)(k)
                return

            if isinstance(name, str) and len(name) == 1:
                (_keys.press if action == "down" else _keys.release)(name)
                return

            ch = NAME_TO_CHAR.get(name)
            if ch:
                (_keys.press if action == "down" else _keys.release)(ch)
                return
        except Exception as e:
            logging.debug("pynput key %s failed for %r: %s", action, name, e)
        return

    if IS_LINUX:
        keyname = _xdotool_safe_keyname(name)
        if not keyname:
            _warn_throttled(f"xdotool-key:{name}",
                            f"Refusing to pass key name {name!r} to xdotool")
            return
        try:
            cmd = ["xdotool", "keydown" if action == "down" else "keyup", keyname]
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as e:
            logging.debug("xdotool key %s failed for %r: %s", action, name, e)

def _recv_handshake_msg(conn, want_tokens=2, max_bytes=HANDSHAKE_MSG_MAX, max_secs=15.0):
    """Read one handshake message, tolerating TCP segmentation.

    A single recv() can return part of a message: the client's proof line is
    ~1.7 KB (certificate + signature) and the PIN request is two lines
    ("HELLO <pin>" then "KEYREQ <b64>"), so both span more than one segment on
    a real path and the tail may still be in flight when we look. Reading only
    what has arrived makes a valid proof look corrupted and silently drops the
    pairing request (the host then minted its own key instead of issuing the
    one the client asked for). A message is therefore only complete once the
    socket has been quiet for HANDSHAKE_TAIL_GRACE, bounded by max_bytes and
    max_secs so a hostile peer can neither buffer nor wait without bound.
    """
    buf = b""
    deadline = time.monotonic() + max_secs
    while len(buf) < max_bytes and time.monotonic() < deadline:
        has_newline = b"\n" in buf
        enough_fields = bool(want_tokens) and len(buf.split()) >= want_tokens
        # A newline-terminated proof (CERT ... SIG ...\n) is already complete;
        # no need to burn HANDSHAKE_TAIL_GRACE waiting for more bytes.
        # Multi-line PIN+KEYREQ starts with "HELLO <pin>\n" and may still have
        # "KEYREQ <b64>\n" in the next TCP segment, so wait for quiet only when
        # want_tokens < 4 or no trailing newline yet.
        if want_tokens >= 4 and enough_fields and buf.endswith(b"\n"):
            break
        grace = min(deadline - time.monotonic(), HANDSHAKE_TAIL_GRACE)
        if not select.select([conn], [], [], max(0.0, grace))[0]:
            if has_newline or enough_fields:
                break          # complete-looking and the peer has gone quiet
            continue           # nothing yet: keep waiting until the deadline
        chunk = conn.recv(min(4096, max_bytes - len(buf)))
        if not chunk:
            break
        buf += chunk
    return buf.decode("utf-8", errors="replace").strip()

def _send_and_close(conn, payload: bytes):
    try:
        conn.sendall(payload)
        conn.shutdown(socket.SHUT_WR)
        time.sleep(0.05)
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass

def _monitors_payload():
    return ";".join(
        f"{w}x{h}+{ox}+{oy}" for (w, h, ox, oy) in host_state.monitors
    ) if host_state.monitors else DEFAULT_RES

def _stream_payload():
    """'WxH' when the host scales the capture, else "" (one pixel per monitor pixel).

    The client needs it to tell the video's size from the desktop's: clicks are
    mapped in desktop coordinates, which only equal video pixels at native size.
    """
    size = getattr(host_state, "stream_size", None)
    return f"{size[0]}x{size[1]}" if size else ""

def _begin_session_locked(peer_ip, encoder_str, cert_fp=None, caps=frozenset()):
    """Mark the session active and mint a fresh session token.

    Caller must hold host_state.pin_lock. Returns the response text to send.
    `cert_fp` is the certificate the client proved (None for a PIN session);
    `caps` what its HELLO offered (see _client_caps).
    """
    host_state.video_transport = _video_transport_for(caps)
    token = secrets.token_hex(16)
    host_state.session_active = True
    host_state.authed_client_ip = peer_ip
    host_state.session_cert_fp = cert_fp
    host_state.pin_expiry = 0
    host_state.last_pong_ts = time.monotonic()
    host_state.session_token = token
    host_state.client_ip = peer_ip
    host_state.session_epoch += 1
    host_state.closed_monitors = set()
    host_state.audio_source = None
    host_state.last_rtt_ms = 0.0
    host_state.last_jitter_ms = 0.0
    host_state.stream_paused = False
    host_state.adaptive_ctrl = None
    host_state.live_target_kbps = 0
    host_state.live_target_fps = 0
    if host_state.portal_gpu_failed and (time.monotonic() - host_state.portal_gpu_failed_at) > 600.0:
        host_state.portal_gpu_failed = False
    if host_state.gst_encoder_failed and (time.monotonic() - host_state.gst_encoder_failed_at) > 600.0:
        host_state.gst_encoder_failed = False
    host_state.audio_stats = _new_audio_stats()
    host_state.stream_restarts = {}
    # Per-session encoder numbers: the report's byte totals and the STATS
    # rate history must not carry over from the previous client.
    with host_state.stats_lock:
        host_state.encoder_stats = {}
    stream = _stream_payload()
    stream_line = f"\nSTREAM {stream}" if stream else ""
    if host_state.video_transport == "rtp":
        stream_line += "\nTRANSPORT rtp"
    return f"OK:{encoder_str}:{_monitors_payload()}\nTOKEN {token}{stream_line}"

def _session_is_this_device(peer_ip, fp_hex) -> bool:
    """Does the live session belong to the device now presenting `fp_hex`?

    Same address, and the same certificate — or a PIN session from that
    address, which is how a device that just paired holds its first session.
    """
    if not host_state.session_active or peer_ip != host_state.authed_client_ip:
        return False
    owner = host_state.session_cert_fp
    return owner is None or owner == fp_hex


def _handle_certfp_handshake(conn, peer_ip, fp_hex, encoder_str, caps=frozenset()):
    if host_state.session_active and not _session_is_this_device(peer_ip, fp_hex):
        logging.warning(f"[AUTH] Rejected CERTFP client {peer_ip} — active session already running.")
        _send_and_close(conn, b"BUSY:ACTIVESESSION")
        return
    if not fp_hex or not _verify_fingerprint_trusted(fp_hex):
        logging.warning(f"[AUTH] Rejected cert from {peer_ip} — not trusted.")
        _send_and_close(conn, b"FAIL:UNTRUSTEDCERT")
        return
    if not HAVE_CRYPTO:
        logging.warning("[AUTH] cryptography unavailable — cannot verify cert proof; use PIN.")
        _send_and_close(conn, b"FAIL:UNTRUSTEDCERT")
        return

    nonce = secrets.token_bytes(32)
    try:
        conn.sendall(b"CHALLENGE " + nonce.hex().encode("utf-8") + b"\n")
        resp = _recv_handshake_msg(conn, want_tokens=4)
    except Exception as e:
        logging.warning(f"[AUTH] Challenge exchange with {peer_ip} failed: {e}")
        _send_and_close(conn, b"FAIL:UNTRUSTEDCERT")
        return

    parts = resp.split()
    if len(parts) == 4 and parts[0] == "CERT" and parts[2] == "SIG":
        ok, reason = _verify_client_proof_detailed(fp_hex, parts[1], parts[3], nonce)
    else:
        ok, reason = False, f"proof line truncated or malformed ({len(parts)} fields)"
    if ok:
        # The device that owns the live session has just proved it is back, so
        # that session is stale: a client that died or lost its network without
        # a GOODBYE, or one that gave up on heartbeats this host was too slow
        # to send. Answering BUSY until the heartbeat timeout locked it out —
        # on 2026-10-19 for five hours of retries, all refused.
        if _session_is_this_device(peer_ip, fp_hex):
            logging.info("[AUTH] %s proved its certificate again — replacing its "
                         "previous session.", peer_ip)
            end_session("replaced by a new connection from the same device")
        with host_state.pin_lock:
            if host_state.session_active or host_state.pin_pairing_pending:
                _send_and_close(conn, b"BUSY:ACTIVESESSION")
                return
            reply = _begin_session_locked(peer_ip, encoder_str, cert_fp=fp_hex, caps=caps)
        _send_and_close(conn, reply.encode("utf-8"))
        set_status(f"Client (cert): {host_state.client_ip}")
        set_pin_display(f"Session live: {peer_ip} — PIN paused")
        logging.info(f"[AUTH] Client {peer_ip} authenticated via certificate proof.")
    else:
        logging.warning(f"[AUTH] Certificate proof from {peer_ip} failed verification: {reason}.")
        _send_and_close(conn, b"FAIL:UNTRUSTEDCERT")

def _handle_pin_handshake(conn, parts, peer_ip, encoder_str, raw=""):
    provided_pin = parts[1] if len(parts) >= 2 else ""

    locked_for = _pin_lockout_remaining(peer_ip)
    if locked_for > 0:
        logging.warning("[AUTH] %s is locked out for another %.0fs after repeated bad PINs.",
                        peer_ip, locked_for)
        _send_and_close(conn, b"FAIL:BADPIN")
        return

    pin_accepted = False
    busy = False
    with host_state.pin_lock:
        expected = str(host_state.pin_code or "")
        guess_ok = (bool(expected) and isinstance(provided_pin, str)
                    and provided_pin.isascii() and provided_pin.isdigit()
                    and len(provided_pin) == PIN_LENGTH
                    and hmac.compare_digest(provided_pin, expected))
        if host_state.session_active or host_state.pin_pairing_pending:
            busy = True
        elif guess_ok and time.time() < host_state.pin_expiry:
            # Consume the PIN and reserve the slot, but wait until pairing
            # approval (up to 45 s) finishes before starting the session and
            # arming the 10 s heartbeat timeout. Starting early kills the
            # session before the client even receives the OK reply.
            host_state.pin_expiry = 0
            host_state.pin_pairing_pending = True
            pin_accepted = True

    if not pin_accepted:
        if busy:
            logging.warning(f"[AUTH] {peer_ip} attempted reuse of consumed PIN (session active).")
            _send_and_close(conn, b"BUSY:ACTIVESESSION")
        else:
            logging.warning(f"[AUTH] Rejected {peer_ip}: invalid or expired PIN.")
            _send_and_close(conn, b"FAIL:BADPIN")
            _pin_note_failure(peer_ip)
        return

    try:
        _pin_clear_failures(peer_ip)
        logging.info(f"[AUTH] Client {peer_ip} authenticated — PIN invalidated and rotation paused.")

        cert_line = ""
        keyreq_b64 = ""
        for line in (raw or "").splitlines()[1:]:
            if line.startswith("KEYREQ "):
                keyreq_b64 = line.split(None, 1)[1].strip()
                break

        # Signing a client key mints a long-lived credential, so the local user
        # confirms it when a GUI is up (headless hosts auto-approve). A client
        # that already holds a certificate never reaches this path.
        pairing_declined = False
        if keyreq_b64 and not request_pair_approval(peer_ip):
            logging.warning(f"[AUTH] Pairing declined for {peer_ip}; session stays PIN-only.")
            pairing_declined = True
        elif keyreq_b64:
            issued = _issue_client_cert(client_name="linuxplay-client",
                                        export_hint_ip=peer_ip, public_key_pem=keyreq_b64)
            if issued:
                cert_line = "\nCERT " + base64.b64encode(issued["cert_pem"]).decode("ascii")
                logging.info(f"[AUTH] Issued in-place certificate to {peer_ip} (client-held key).")
            else:
                logging.warning(f"[AUTH] KEYREQ issuance failed for {peer_ip}; exporting bundle instead.")
                _issue_client_cert(client_name="linuxplay-client", export_hint_ip=peer_ip)
        else:
            _issue_client_cert(client_name="linuxplay-client", export_hint_ip=peer_ip)

        with host_state.pin_lock:
            host_state.pin_pairing_pending = False
            reply = _begin_session_locked(peer_ip, encoder_str, caps=_client_caps(raw))

        if pairing_declined:
            _send_and_close(conn, reply.encode("utf-8"))
            set_status(f"Client: {host_state.client_ip} (pairing declined)")
            set_pin_display(f"Session live: {peer_ip} — PIN paused")
            return

        threading.Thread(target=lambda: pin_rotate_if_needed(force=True), daemon=True).start()
        _send_and_close(conn, (reply + cert_line).encode("utf-8"))
        set_status(f"Client: {host_state.client_ip}")
        set_pin_display(f"Session live: {peer_ip} — PIN paused")
        logging.info(f"Client {peer_ip} handshake complete (PIN locked).")
    finally:
        with host_state.pin_lock:
            host_state.pin_pairing_pending = False

def _handle_probe_request(conn, parts, peer_ip):
    """Run a bounded, authenticated ~1.5 s UDP bandwidth probe for a client."""
    if netprobe is None or len(parts) < 3:
        _send_and_close(conn, b"FAIL:PROBE")
        return
    cred = parts[1].strip()
    try:
        udp_port = int(parts[2])
    except ValueError:
        _send_and_close(conn, b"FAIL:BADPORT")
        return
    if udp_port < 1024 or udp_port > 65535:
        _send_and_close(conn, b"FAIL:BADPORT")
        return

    now = time.monotonic()
    if now - host_state.probe_last_ts.get(peer_ip, 0.0) < 3.0:
        _send_and_close(conn, b"FAIL:RATELIMIT")
        return

    authed = False
    if cred.startswith("CERTFP:"):
        fp = cred[len("CERTFP:"):].strip().upper()
        authed = bool(fp and _verify_fingerprint_trusted(fp))
    else:
        with host_state.pin_lock:
            authed = bool(
                host_state.pin_code
                and hmac.compare_digest(cred, host_state.pin_code)
                and time.time() < host_state.pin_expiry
            )
    if not authed:
        _send_and_close(conn, b"FAIL:UNAUTH")
        return

    host_state.probe_last_ts[peer_ip] = now
    try:
        pkt_size = _udp_ts_pkt_size(peer_ip)
        logging.info("[PROBE] Running link probe for %s:%d (pkt_size=%d).", peer_ip, udp_port, pkt_size)
        netprobe.run_host_probe(conn, peer_ip, udp_port, pkt_size=pkt_size)
    except Exception as e:
        logging.debug("[PROBE] Failed for %s: %s", peer_ip, e)
    finally:
        try:
            conn.shutdown(socket.SHUT_WR)
        except Exception:
            pass
        try:
            conn.close()
        except Exception:
            pass


def _handle_handshake_conn(conn, peer_ip, encoder_str, args):
    conn.settimeout(5.0)
    try:
        try:
            raw = _recv_handshake_msg(conn, want_tokens=2)
        except (socket.timeout, OSError):
            return
        parts = (raw or "").split()
        cmd = parts[0] if parts else ""

        if host_state.session_active and host_state.authed_client_ip and peer_ip != host_state.authed_client_ip:
            logging.warning(f"Rejected handshake from {peer_ip}: active session with {host_state.authed_client_ip}")
            _send_and_close(conn, b"BUSY:ACTIVESESSION")
            return

        if cmd == "PROBE":
            _handle_probe_request(conn, parts, peer_ip)
            return

        if cmd == "HELLO" and len(parts) >= 2 and parts[1].startswith("CERTFP:"):
            fp_hex = parts[1][len("CERTFP:"):].strip().upper()
            _handle_certfp_handshake(conn, peer_ip, fp_hex, encoder_str, _client_caps(raw))
            return

        if cmd == "HELLO":
            _handle_pin_handshake(conn, parts, peer_ip, encoder_str, raw=raw)
            return

        _send_and_close(conn, b"FAIL")
    except Exception as e:
        # One malformed or hostile connection must never stop the host.
        logging.error("Handshake handler error: %s", e)
        try:
            _send_and_close(conn, b"FAIL")
        except Exception:
            pass

def tcp_handshake_server(sock, encoder_str, args):
    logging.info("TCP handshake server on %d", TCP_HANDSHAKE_PORT)
    set_status("Waiting for client handshake…")

    _ensure_ca()
    _harden_secret_files()

    while not host_state.should_terminate:
        try:
            conn, addr = sock.accept()
        except OSError as e:
            if host_state.should_terminate or e.errno == errno.EBADF:
                break
            _warn_throttled("handshake-accept", f"Handshake accept error: {e}")
            time.sleep(0.1)
            continue
        peer_ip = addr[0]
        logging.info(f"Handshake from {peer_ip}")
        # Each connection gets its own thread + timeout, so one stalled
        # client can never block the listener for everyone else.
        threading.Thread(
            target=_handle_handshake_conn, args=(conn, peer_ip, encoder_str, args),
            daemon=True, name=f"Handshake-{peer_ip}",
        ).start()

def _session_still(epoch, ip) -> bool:
    """Is the session that asked for streams still the live one?"""
    return (host_state.session_active and host_state.client_ip == ip
            and host_state.session_epoch == epoch)

def _can_use_live_gst_encoder(args, portal, ps) -> bool:
    """True when zero-copy live GStreamer VAAPI encoding should be used."""
    if not (portal and ps and gst_encoder is not None):
        return False
    if host_state.gst_encoder_failed:
        return False
    hwenc = (getattr(args, "hwenc", "auto") or "auto").lower()
    if hwenc not in ("auto", "vaapi"):
        return False
    if hwenc == "auto" and (has_nvidia() or is_intel_cpu()):
        # Prefer VAAPI live encoder when VAAPI is the chosen hardware path.
        if not has_vaapi():
            return False
    codec = (getattr(args, "encoder", "h.265") or "h.265").lower()
    if codec == "none":
        codec = "h.264"
    return gst_encoder.available(codec)


def _handle_pli(monitor_idx=None):
    """Trigger an immediate IDR keyframe on live GStreamer video encoder(s)."""
    now = time.monotonic()
    if now - host_state.last_pli_ts < 0.20:
        return
    host_state.last_pli_ts = now
    with host_state.video_thread_lock:
        targets = (
            [host_state.video_threads[monitor_idx]]
            if (monitor_idx is not None and monitor_idx in host_state.video_threads)
            else list(host_state.video_threads.values())
        )
    sent = 0
    for t in targets:
        if t.send_control({"cmd": "keyframe"}):
            sent += 1
    if sent:
        logging.debug("PLI keyframe requested on %d live video stream(s).", sent)


def _handle_feedback(loss_pct: float, freeze_ms: float, rx_kbps: float):
    """Feed client telemetry into the AIMD controller and update live encoders."""
    ctrl = host_state.adaptive_ctrl
    if ctrl is None:
        return
    # Only pass RTT when a fresh PONG arrived since the last feedback tick, so
    # one 1-second Wi-Fi scan spike isn't counted twice across 500 ms ticks.
    fresh_rtt = host_state.last_rtt_ms if host_state.last_rtt_seq != host_state._fb_rtt_seq else 0.0
    host_state._fb_rtt_seq = host_state.last_rtt_seq
    res = ctrl.update(
        loss_pct=loss_pct,
        freeze_ms=freeze_ms,
        rtt_ms=fresh_rtt,
        jitter_ms=host_state.last_jitter_ms,
        rx_kbps=rx_kbps,
    )
    if res is None:
        return
    new_kbps, new_fps = res
    prev_fps = host_state.live_target_fps
    host_state.live_target_kbps = new_kbps
    host_state.live_target_fps = new_fps
    with host_state.video_thread_lock:
        threads = list(host_state.video_threads.values())
    applied = 0
    for t in threads:
        if t.send_control({"cmd": "bitrate", "kbps": new_kbps}):
            applied += 1
        if new_fps != prev_fps:
            t.send_control({"cmd": "fps", "fps": new_fps})
    if applied:
        logging.info("Adaptive (%s): %d kbps @ %d fps (loss=%.1f%%, freeze=%.0f ms, rtt=%.0f ms).",
                     ctrl.state, new_kbps, new_fps, loss_pct, freeze_ms, host_state.last_rtt_ms)


def start_streams_for_current_client(args):
    ip = getattr(host_state, "client_ip", None)
    if not ip:
        logging.warning("start_streams_for_current_client: no valid client IP — waiting for handshake.")
        return
    epoch = host_state.session_epoch

    with host_state.video_thread_lock:
        if host_state.starting_streams:
            logging.debug("start_streams_for_current_client: already starting; skipping duplicate call.")
            return
        if host_state.video_threads:
            logging.debug("start_streams_for_current_client: video threads already active; skipping.")
            return

        if getattr(host_state, "last_disconnect_ts", 0) > 0:
            elapsed = time.monotonic() - host_state.last_disconnect_ts
            if elapsed < 2.0:
                logging.debug(f"start_streams_for_current_client: cooldown {elapsed:.2f}s — skipping restart.")
                return

        host_state.starting_streams = True

    try:
        portal = None
        if getattr(host_state, "capture_mode", "x11grab") == "portal":
            # Negotiate the portal share *outside* video_thread_lock: a share
            # dialog can block for up to 120–240 s, and holding video_thread_lock
            # across it froze GOODBYE, heartbeat timeout, cert replacement and
            # atexit shutdown.
            with host_state.portal_lock:
                portal = getattr(host_state, "portal", None)
                if portal is None:
                    portal = portal_capture.PortalCapture()
                    host_state.portal = portal
                elif host_state.portal_stale:
                    # ensure() would hand back the dead session, and every
                    # retry would fail the same way until a host restart.
                    logging.info("Portal: a capture stream gave up — negotiating the "
                                 "screen share again (the saved token avoids a dialog).")
                    portal.close()
                host_state.portal_stale = False
                try:
                    portal.ensure(multiple=True)
                except TimeoutError:
                    logging.error("Portal: nobody answered the screen-share dialog on the "
                                  "host in time — it will be shown again on the next try.")
                    set_status("Screen-share dialog not answered")
                    return
                except Exception as e:
                    logging.error("Portal screen capture could not start: %s", e)
                    set_status("Portal capture failed or declined")
                    return

        with host_state.video_thread_lock:
            if not _session_still(epoch, ip):
                logging.info("Session ended while streams were starting — not starting them.")
                return
            host_state.video_threads = {}
            for i, mon in enumerate(host_state.monitors):
                if i in host_state.closed_monitors:
                    continue
                if not _session_still(epoch, ip):
                    logging.info("Session ended while streams were starting — not starting them.")
                    break
                ps = portal.match_stream(i, mon) if portal else None
                # The mode these commands are built for (after any portal
                # prompt): the session manager restarts them if it changes.
                host_state.streams_net_mode = host_state.net_mode
                stream_size = getattr(host_state, "stream_size", None)
                gpu = bool(portal and ps) and not host_state.portal_gpu_failed \
                    and portal_capture.gpu_feeder_enabled()
                ff_cmd = build_video_cmd(args, host_state.current_bitrate, mon, UDP_VIDEO_PORT + i,
                                         portal_stream=ps, stream_size=stream_size, gpu_feeder=gpu)
                if not ff_cmd:
                    logging.error(f"Failed to build video cmd for monitor {i}; skipping.")
                    continue
                # build_video_cmd's -video_size comes from the same call: what
                # the feeder writes into the pipe is what the encoder reads.
                feeder = portal_capture.build_feeder_cmd(
                    ps, fps=args.framerate,
                    size=_portal_stream_size(ps, stream_size), gpu=gpu) if (portal and ps) else None
                relay_cmd = _video_relay_cmd(UDP_VIDEO_PORT + i)

                if _can_use_live_gst_encoder(args, portal, ps):
                    w, h = _portal_stream_size(ps, stream_size)
                    fps_i = portal_capture.parse_framerate(args.framerate, 60)
                    bits = _parse_bitrate_bits(str(host_state.current_bitrate or ""))
                    max_kbps = max(2000, int(bits // 1000)) if bits > 0 else 20000
                    start_kbps = max_kbps
                    if getattr(args, "adaptive", False) and adaptive_mod is not None:
                        if host_state.adaptive_ctrl is None:
                            host_state.adaptive_ctrl = adaptive_mod.AdaptiveController(
                                max_kbps=max_kbps, max_fps=fps_i, net_mode=host_state.net_mode,
                            )
                        start_kbps = host_state.adaptive_ctrl.target_kbps
                    host_state.live_target_kbps = start_kbps
                    host_state.live_target_fps = fps_i
                    dest_host, dest_port = _video_dest(ip, UDP_VIDEO_PORT + i)
                    pkt_size = _video_pkt_size(ip)
                    try:
                        gop_i = int(args.gop) if int(args.gop) > 0 else 60
                    except Exception:
                        gop_i = 60
                    # With PLI keyframe-on-demand active, longer periodic GOPs
                    # avoid needless IDR bursts over WAN while losses still
                    # recover in ~1 RTT.
                    if getattr(args, "adaptive", False):
                        gop_i = max(gop_i, fps_i * 2)
                    codec = (args.encoder or "h.265").lower()
                    if codec == "none":
                        codec = "h.264"
                    gst_cmd = gst_encoder.build_cmd(
                        node=ps["node"], width=w, height=h, fps=fps_i, codec=codec,
                        bitrate_kbps=start_kbps, dest_host=dest_host, dest_port=dest_port,
                        pkt_size=pkt_size, gop=gop_i, slices=_slices_count(),
                        keepalive_ms=int(os.environ.get("LINUXPLAY_KEEPALIVE_MS", "200") or "0"),
                    )
                    if gst_cmd:
                        logging.info("Video %d: using zero-copy live GStreamer VAAPI encoder "
                                     "(%s, %dx%d@%d, %d kbps%s).",
                                     i, codec, w, h, fps_i, start_kbps,
                                     ", adaptive+PLI" if host_state.adaptive_ctrl else ", PLI")
                        t = StreamThread(gst_cmd, f"Video {i}", feeder_cmd=None,
                                         fallback=(ff_cmd, feeder),
                                         relay_cmd=relay_cmd)
                        t.start()
                        host_state.video_threads[i] = t
                        continue

                fallback = (build_video_cmd(args, host_state.current_bitrate, mon,
                                            UDP_VIDEO_PORT + i, portal_stream=ps,
                                            stream_size=stream_size),
                            portal_capture.build_feeder_cmd(
                                ps, fps=args.framerate,
                                size=_portal_stream_size(ps, stream_size))) if gpu else None
                t = StreamThread(ff_cmd, f"Video {i}", feeder_cmd=feeder, fallback=fallback,
                                 relay_cmd=relay_cmd)
                t.start()
                host_state.video_threads[i] = t

            if (args.audio == "enable" and not host_state.audio_thread
                    and _session_still(epoch, ip)):
                host_state.audio_thread = StreamThread(None, "Audio",
                                                       cmd_factory=build_audio_cmd)
                host_state.audio_thread.start()
    except Exception as e:
        logging.error(f"start_streams_for_current_client: exception while starting — {e}")
    finally:
        with host_state.video_thread_lock:
            host_state.starting_streams = False

def control_listener(sock):
    logging.info("Control listener UDP %d", UDP_CONTROL_PORT)
    error_streak = 0
    while not host_state.should_terminate:
        try:
            data, addr = sock.recvfrom(2048)
            error_streak = 0
            if not addr:
                # The socket was closed under us during shutdown: a blocked
                # recvfrom then returns (b"", None) instead of raising.
                if host_state.should_terminate:
                    break
                continue
            peer_ip = addr[0]

            if not host_state.session_active:
                logging.debug(f"Ignoring control packet from {peer_ip} (no active session)")
                continue

            if host_state.authed_client_ip:
                if peer_ip != host_state.authed_client_ip:
                    logging.warning(f"Rejected control packet from {peer_ip} — active client: {host_state.authed_client_ip}")
                    continue
            else:
                logging.debug(f"Ignoring early control packet from {peer_ip} (auth IP not yet set)")
                continue

            msg = data.decode("utf-8", errors="ignore").strip()
            if not msg:
                continue

            authed = _extract_authed_cmd(msg)
            if authed is None:
                logging.debug(f"Dropped control packet from {peer_ip} (bad/missing AUTH token)")
                continue

            tokens = authed.split()
            cmd = tokens[0].upper() if tokens else ""

            if cmd == "NET" and len(tokens) >= 2:
                mode = tokens[1].strip().lower()
                if mode in ("wifi", "lan", "vpn"):
                    old = getattr(host_state, "net_mode", "lan")
                    if mode != old:
                        # Only record it: the session manager restarts streams
                        # built for another mode (and a start in progress picks
                        # the new one up). Stopping here meant waiting on the
                        # stream lock, which a start holds across a portal
                        # prompt — this thread then read no input and no
                        # GOODBYE for up to two minutes.
                        logging.info(f"Network mode switch requested: {old} → {mode}")
                        host_state.net_mode = mode
                continue

            elif cmd == "PLI":
                idx = None
                if len(tokens) >= 2:
                    try:
                        idx = int(tokens[1])
                    except ValueError:
                        idx = None
                _handle_pli(idx)
                continue
            elif cmd == "FEEDBACK" and len(tokens) >= 4:
                try:
                    loss_pct = float(tokens[1])
                    freeze_ms = float(tokens[2])
                    rx_kbps = float(tokens[3])
                except ValueError:
                    continue
                _handle_feedback(loss_pct, freeze_ms, rx_kbps)
                continue
            elif cmd == "PAUSE":
                if not host_state.stream_paused:
                    logging.info("Client paused streaming (display asleep) — stopping encoders.")
                    host_state.stream_paused = True
                    stop_streams_only()
                    host_state.last_disconnect_ts = 0.0
                    set_status("Client paused (display asleep)")
                continue
            elif cmd == "RESUME":
                if host_state.stream_paused:
                    logging.info("Client resumed streaming — restarting encoders.")
                    host_state.stream_paused = False
                    host_state.last_disconnect_ts = 0.0
                    set_status(f"Client: {peer_ip}")
                continue
            elif cmd == "GOODBYE":
                logging.info(f"Client at {peer_ip} disconnected cleanly.")
                try:
                    end_session("goodbye")
                    time.sleep(RECONNECT_COOLDOWN)
                except Exception as e:
                    logging.error(f"Error handling GOODBYE cleanup: {e}")
                continue
            elif cmd == "WINDOW_CLOSE":
                try:
                    idx = int(tokens[1]) if len(tokens) >= 2 else -1
                except Exception:
                    idx = -1
                # Marked closed under the lock, before the (slow) stop: closing
                # the last window empties video_threads, and the session
                # manager would otherwise restart the stream in that gap.
                with host_state.video_thread_lock:
                    t = host_state.video_threads.pop(idx, None)
                    if idx >= 0:
                        host_state.closed_monitors.add(idx)
                if t is not None:
                    try:
                        t.stop()
                        t.join(timeout=2)
                        logging.info(f"Stopped video stream for monitor {idx} on client request.")
                    except Exception as e:
                        logging.debug(f"Error stopping video stream {idx}: {e}")
                else:
                    logging.debug(f"Ignored WINDOW_CLOSE for unknown monitor {idx}.")

            elif cmd == "MOUSE_PKT" and len(tokens) == 5:
                try:
                    pkt_type = int(tokens[1])
                    bmask = int(tokens[2])
                    x = int(tokens[3])
                    y = int(tokens[4])
                except ValueError:
                    continue

                _inject_mouse_move(x, y)

                if pkt_type == 1:
                    if bmask & 1: _inject_mouse_down("1")
                    if bmask & 2: _inject_mouse_down("2")
                    if bmask & 4: _inject_mouse_down("3")
                elif pkt_type == 3:
                    if bmask & 1: _inject_mouse_up("1")
                    if bmask & 2: _inject_mouse_up("2")
                    if bmask & 4: _inject_mouse_up("3")

            elif cmd == "MOUSE_SCROLL" and len(tokens) == 2:
                _inject_scroll(tokens[1])

            elif cmd == "KEY_PRESS" and len(tokens) == 2:
                _inject_key("down", tokens[1])
            elif cmd == "KEY_RELEASE" and len(tokens) == 2:
                _inject_key("up", tokens[1])

        except OSError as e:
            if host_state.should_terminate or e.errno == errno.EBADF:
                break
            _warn_throttled("control-oserror", f"Control socket error: {e}")
            time.sleep(0.1)
            continue
        except Exception as e:
            error_streak += 1
            _warn_throttled("control-listener", f"Control listener error: {e}", exc_info=True)
            if error_streak > 50:
                logging.error("Control listener hit %d consecutive errors (%s) — backing off.",
                              error_streak, e)
                error_streak = 0
                time.sleep(1.0)
            else:
                time.sleep(0.05)

def clipboard_monitor_host():
    if not HAVE_PYPERCLIP:
        logging.info("pyperclip not available; host clipboard sync disabled.")
        return
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    while not host_state.should_terminate:
        current = ""
        try:
            current = (pyperclip.paste() or "").strip()
        except Exception:
            pass
        with host_state.clipboard_lock:
            if (not host_state.ignore_clipboard_update and current and current != host_state.last_clipboard_content and host_state.client_ip):
                host_state.last_clipboard_content = current
                msg = f"AUTH {host_state.session_token} CLIPBOARD_UPDATE HOST {current}".encode("utf-8")
                try:
                    sock.sendto(msg, (host_state.client_ip, UDP_CLIPBOARD_PORT))
                except Exception as e:
                    # A route that vanished (client moved between LAN and VPN, or
                    # Wi-Fi dropped) must not take the host down; retry next tick.
                    _warn_throttled("clipboard-send",
                                    f"Clipboard send to {host_state.client_ip} failed: {e}")
        time.sleep(1)
    sock.close()

def clipboard_listener_host(sock):
    if not HAVE_PYPERCLIP:
        return
    while not host_state.should_terminate:
        try:
            data, addr = sock.recvfrom(65535)
            if not addr:
                if host_state.should_terminate:
                    break
                continue
            if not host_state.session_active or addr[0] != host_state.authed_client_ip:
                continue
            msg = data.decode("utf-8", errors="ignore")
            payload = _extract_authed_cmd(msg)
            if payload is None:
                logging.debug(f"Dropped clipboard packet from {addr[0]} (bad/missing AUTH token)")
                continue
            tokens = payload.split(maxsplit=2)
            if len(tokens) >= 3 and tokens[0] == "CLIPBOARD_UPDATE" and tokens[1] == "CLIENT":
                new_content = tokens[2]
                with host_state.clipboard_lock:
                    host_state.ignore_clipboard_update = True
                    try:
                        if (pyperclip.paste() or "") != new_content:
                            pyperclip.copy(new_content)
                    except Exception as e:
                        _warn_throttled("clipboard-apply", f"Clipboard apply failed: {e}")
                    finally:
                        host_state.ignore_clipboard_update = False
        except OSError as e:
            if host_state.should_terminate or e.errno == errno.EBADF:
                break
            _warn_throttled("clipboard-oserror", f"Clipboard socket error: {e}")
            time.sleep(0.2)
            continue
        except Exception as e:
            _warn_throttled("clipboard-listener", f"Clipboard listener error: {e}")
            time.sleep(0.2)

def recvall(sock, n):
    data = b""
    while len(data) < n:
        chunk = sock.recv(n - len(data))
        if not chunk: return None
        data += chunk
    return data

def _read_line(sock, limit: int = 128, deadline: float = 2.0):
    """Read one newline-terminated line, bounded in bytes AND time.

    Used for the upload AUTH header. A peer that dribbles one byte per socket
    timeout must not be able to hold the (single-threaded) upload listener.
    """
    buf = b""
    started = time.monotonic()
    while len(buf) < limit:
        if time.monotonic() - started > deadline:
            return None
        try:
            ch = sock.recv(1)
        except Exception:
            return None
        if not ch:
            return None
        if ch == b"\n":
            return buf.decode("utf-8", errors="ignore").strip()
        buf += ch
    return None

def file_upload_listener():
    import re
    from pathlib import Path
    import tempfile

    SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9._ -]{1,255}$")
    MAX_FILE_BYTES = 2 * 1024 * 1024 * 1024

    def _safe_filename(name: str) -> str:
        base = os.path.basename(name).strip().replace("\\", "_").replace("/", "_")
        base = re.sub(r"\s+", " ", base)
        if base in (".", "..") or not base:
            return ""
        if not SAFE_NAME_RE.match(base):
            base = re.sub(r"[^A-Za-z0-9._ -]", "_", base)
        return base[:255]

    def _unique_path(dir_path: Path, fname: str) -> Path:
        p = dir_path / fname
        if not p.exists():
            return p
        stem = p.stem
        suffix = p.suffix
        i = 1
        while True:
            cand = dir_path / f"{stem} ({i}){suffix}"
            if not cand.exists():
                return cand
            i += 1

    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    host_state.file_upload_sock = s
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("", FILE_UPLOAD_PORT))
        s.listen(5)
        logging.info("File upload listener TCP %d", FILE_UPLOAD_PORT)
    except Exception as e:
        trigger_shutdown(f"File upload listener bind/listen failed: {e}")
        try:
            s.close()
        finally:
            host_state.file_upload_sock = None
        return

    while not host_state.should_terminate:
        conn = None
        try:
            conn, addr = s.accept()
            conn.settimeout(10.0)
            peer_ip = addr[0]

            if not host_state.session_active or peer_ip != host_state.authed_client_ip:
                logging.warning(f"[UPLOAD] Rejected unauthorized upload from {peer_ip}")
                conn.close()
                continue

            # Same session token as every other channel: a spoofed source IP
            # alone must not be enough to write files into the home directory.
            try:
                conn.settimeout(2.0)
                auth_line = _read_line(conn)
            finally:
                conn.settimeout(10.0)
            token = auth_line[5:].strip() if (auth_line or "").startswith("AUTH ") else ""
            if not token or not _token_ok(token):
                logging.warning(f"[UPLOAD] Rejected upload from {peer_ip} "
                                f"(missing or invalid session token)")
                conn.close()
                continue

            h = recvall(conn, 4)
            if not h:
                conn.close()
                continue
            name_len = int.from_bytes(h, "big")
            if name_len <= 0 or name_len > 4096:
                logging.warning(f"[UPLOAD] Invalid name length from {peer_ip}: {name_len}")
                conn.close()
                continue

            raw_name = recvall(conn, name_len)
            if not raw_name:
                conn.close()
                continue
            filename_in = raw_name.decode("utf-8", errors="ignore")
            filename = _safe_filename(filename_in)
            if not filename:
                logging.warning(f"[UPLOAD] Bad filename from {peer_ip!r}: {filename_in!r}")
                conn.close()
                continue

            sz_bytes = recvall(conn, 8)
            if not sz_bytes:
                conn.close()
                continue
            file_size = int.from_bytes(sz_bytes, "big", signed=False)
            if file_size < 0 or file_size > MAX_FILE_BYTES:
                logging.warning(f"[UPLOAD] Invalid/oversized file from {peer_ip}: {file_size} bytes")
                conn.close()
                continue

            dest_dir = Path(os.path.expanduser("~")) / "LinuxPlayDrop"
            dest_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                os.chmod(str(dest_dir), 0o700)
            except Exception:
                pass

            final_path = _unique_path(dest_dir, filename)
            real_dest_dir = dest_dir.resolve()
            real_final_parent = final_path.parent.resolve()
            if real_final_parent != real_dest_dir:
                logging.warning(f"[UPLOAD] Traversal blocked from {peer_ip}: {filename_in!r}")
                conn.close()
                continue

            bytes_left = file_size
            try:
                with tempfile.NamedTemporaryFile("wb", delete=False, dir=str(dest_dir)) as tf:
                    tmp_path = Path(tf.name)
                    while bytes_left > 0:
                        chunk = conn.recv(min(65536, bytes_left))
                        if not chunk:
                            break
                        tf.write(chunk)
                        bytes_left -= len(chunk)
                    tf.flush()
                    os.fsync(tf.fileno())
            except Exception as e:
                try:
                    if 'tmp_path' in locals() and tmp_path.exists():
                        tmp_path.unlink(missing_ok=True)
                except Exception:
                    pass
                conn.close()
                logging.error(f"[UPLOAD] Write failed from {peer_ip}: {e}")
                continue

            try:
                actual = tmp_path.stat().st_size
                if actual != file_size:
                    tmp_path.unlink(missing_ok=True)
                    conn.close()
                    logging.warning(f"[UPLOAD] Size mismatch from {peer_ip}: expected {file_size}, got {actual}")
                    continue
            except Exception:
                conn.close()
                logging.warning(f"[UPLOAD] Temp file missing after write for {peer_ip}")
                continue

            try:
                os.replace(str(tmp_path), str(final_path))
            except Exception as e:
                try:
                    tmp_path.unlink(missing_ok=True)
                except Exception:
                    pass
                conn.close()
                logging.error(f"[UPLOAD] Could not finalize {final_path.name}: {e}")
                continue
            try:
                os.chmod(str(final_path), 0o600)
            except Exception:
                pass

            conn.close()
            logging.info("Received file from %s -> %s (%d bytes)", peer_ip, str(final_path), file_size)

        except socket.timeout as e:
            # A client that vanished mid-upload must not kill the listener.
            logging.warning("[UPLOAD] Connection timed out: %s", e)
            if conn:
                try: conn.close()
                except Exception: pass
            continue
        except OSError as e:
            if conn:
                try: conn.close()
                except Exception: pass
            if host_state.should_terminate:
                break
            logging.warning("[UPLOAD] Socket error: %s — listener continues.", e)
            time.sleep(0.2)
            continue
        except Exception as e:
            if conn:
                try: conn.close()
                except Exception: pass
            logging.error("[UPLOAD] Unexpected error: %s — listener continues.", e)
            time.sleep(0.2)
            continue

    try:
        s.close()
    finally:
        host_state.file_upload_sock = None

def heartbeat_manager(args):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("", UDP_HEARTBEAT_PORT))
        host_state.heartbeat_sock = s
        logging.info("Heartbeat manager running on UDP %d", UDP_HEARTBEAT_PORT)
    except Exception as e:
        trigger_shutdown(f"Heartbeat socket error: {e}")
        return

    last_ping = 0.0
    last_note = 0.0
    host_state.last_pong_ts = time.monotonic()

    while not host_state.should_terminate:
        now = time.monotonic()

        # Read once: end_session() may clear it between a check and a send.
        ip = host_state.client_ip
        if ip:
            if now - last_ping >= HEARTBEAT_INTERVAL:
                try:
                    # The timestamp comes back in the PONG, which is how the
                    # client's overlay gets a real round-trip time.
                    ping_ts = time.monotonic()
                    s.sendto(f"PING {ping_ts:.6f}".encode("ascii"),
                             (ip, UDP_HEARTBEAT_PORT))
                    last_ping = ping_ts
                except Exception as e:
                    logging.warning("Heartbeat send error: %s", e)
            # A share dialog waiting for someone at the host: tell the client
            # why its screen is still black. (Restores answer in well under
            # 1.5 s and never get here; older clients ignore the datagram.)
            since = getattr(getattr(host_state, "portal", None), "waiting_since", None)
            if since and now - since > 1.5 and now - last_note >= 1.0:
                try:
                    s.sendto(b"NOTE portal-wait", (ip, UDP_HEARTBEAT_PORT))
                    last_note = now
                except Exception:
                    pass

            s.settimeout(0.5)
            try:
                data, addr = s.recvfrom(1024)
                msg = data.decode("utf-8", errors="ignore").strip()
                # Measure arrival *after* recvfrom so RTT is positive and exact.
                _handle_pong(msg, addr[0], time.monotonic())
            except socket.timeout:
                pass
            except OSError as e:
                if host_state.should_terminate or e.errno == errno.EBADF:
                    break
                time.sleep(0.1)
            except Exception as e:
                logging.debug("Heartbeat recv error: %s", e)

            now = time.monotonic()
            if (now - host_state.last_pong_ts) > HEARTBEAT_TIMEOUT and (now - host_state.last_disconnect_ts) > 10:
                if host_state.client_ip:
                    logging.warning(
                        "Heartbeat timeout from %s — no PONG or GOODBYE, stopping streams.",
                        host_state.client_ip
                    )
                    try:
                        end_session("heartbeat timeout")
                    except Exception as e:
                        logging.error("Error stopping streams after timeout: %s", e)

                    time.sleep(RECONNECT_COOLDOWN)

                host_state.last_pong_ts = time.monotonic()
        else:
            time.sleep(0.5)
    try:
        s.close()
    except Exception:
        pass
    host_state.heartbeat_sock = None

_nvml_state = {"init": False, "mod": None, "handle": None}


def _nvml_util():
    """Return NVML utilization object, initializing pynvml at most once."""
    if not _nvml_state["init"]:
        _nvml_state["init"] = True
        try:
            import pynvml
            pynvml.nvmlInit()
            _nvml_state["mod"] = pynvml
            _nvml_state["handle"] = pynvml.nvmlDeviceGetHandleByIndex(0)
        except Exception:
            _nvml_state["mod"] = None
            _nvml_state["handle"] = None
    mod, h = _nvml_state["mod"], _nvml_state["handle"]
    if mod is None or h is None:
        return None
    try:
        return mod.nvmlDeviceGetUtilizationRates(h)
    except Exception:
        return None


def resource_monitor():
    p = psutil.Process(os.getpid())

    def get_host_memory_mb():
        total = 0
        try:
            total += p.memory_info().rss
            for child in p.children(recursive=True):
                try:
                    cname = child.name().lower()
                    if "ffmpeg" in cname:
                        total += child.memory_info().rss
                except Exception:
                    pass
        except Exception:
            pass
        return total / (1024 * 1024)

    def read_gpu_usage():
        util = _nvml_util()
        if util is not None:
            return f"GPU: {util.gpu}% VRAM: {util.memory}% (NVENC)"

        try:
            for card in os.listdir("/sys/class/drm"):
                busy_path = f"/sys/class/drm/{card}/device/gpu_busy_percent"
                if os.path.exists(busy_path):
                    with open(busy_path, "r") as f:
                        val = f.read().strip()
                        return f"GPU: {val}% (VAAPI)"
        except Exception:
            pass

        try:
            cmd = ["timeout", "0.5", "intel_gpu_top", "-J"]
            out = subprocess.check_output(cmd, stderr=subprocess.DEVNULL).decode()
            if '"Busy"' in out:
                import json
                j = json.loads(out)
                busy = j["engines"]["Render/3D/0"]["busy"]
                return f"GPU: {busy}% (iGPU)"
        except Exception:
            pass

        return ""

    while not host_state.should_terminate:
        cpu = p.cpu_percent(interval=1)
        mem = get_host_memory_mb()
        gpu_info = read_gpu_usage()
        # Debug: every 6 s at INFO it was 99% of host-launch.log and cut host.log's
        # four 2 MB files to ~5 days of history.
        logging.debug(f"[MONITOR] CPU: {cpu:.1f}% | RAM: {mem:.1f} MB" + (f" | {gpu_info}" if gpu_info else ""))
        time.sleep(5)

def stats_broadcast():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    p = psutil.Process(os.getpid())
    started_log_done = False

    def get_host_memory_mb():
        total = 0
        try:
            total += p.memory_info().rss
            for child in p.children(recursive=True):
                try:
                    cname = child.name().lower()
                    if "ffmpeg" in cname:
                        total += child.memory_info().rss
                except Exception:
                    pass
        except Exception:
            pass
        return total / (1024 * 1024)

    try:
        while not host_state.should_terminate:
            ip = host_state.client_ip
            if ip:
                try:
                    cpu = psutil.cpu_percent(interval=None)
                    mem = get_host_memory_mb()

                    util = _nvml_util()
                    if util is not None:
                        gpu = float(util.gpu)
                    else:
                        gpu = 0.0
                        try:
                            for card in os.listdir("/sys/class/drm"):
                                busy_path = f"/sys/class/drm/{card}/device/gpu_busy_percent"
                                if os.path.exists(busy_path):
                                    with open(busy_path) as f:
                                        gpu = float(f.read().strip())
                                    break
                        except Exception:
                            gpu = 0.0

                    msg = _stats_payload(cpu, gpu, mem)
                    sock.sendto(msg.encode("utf-8"), (ip, UDP_HEARTBEAT_PORT))
                    if not started_log_done:
                        started_log_done = True
                        logging.info("Stats broadcast to %s started (%d bytes, UDP %d).",
                                     ip, len(msg), UDP_HEARTBEAT_PORT)
                except Exception as e:
                    # Silent failure here is indistinguishable from a client-side
                    # bug: the overlay just reads zeros.
                    _warn_throttled("stats-send", f"Stats broadcast send failed: {e}")
            time.sleep(1)
    finally:
        try:
            sock.close()
        except Exception:
            pass

class GamepadServer(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self._running = True
        self.sock = None
        self.ui = None
        self._authed_addr = None
        self._dpad = {"left": False, "right": False, "up": False, "down": False}
        self._hatx = 0
        self._haty = 0

    def _open_socket(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVLOWAT, 1)
        s.bind(("", UDP_GAMEPAD_PORT))
        s.setblocking(False)
        return s

    def _open_uinput(self):
        if not (IS_LINUX and HAVE_UINPUT):
            return None
        caps = {
            ecodes.EV_KEY: [
                ecodes.BTN_SOUTH, ecodes.BTN_EAST, ecodes.BTN_NORTH, ecodes.BTN_WEST,
                ecodes.BTN_TL, ecodes.BTN_TR, ecodes.BTN_TL2, ecodes.BTN_TR2,
                ecodes.BTN_SELECT, ecodes.BTN_START,
                ecodes.BTN_THUMBL, ecodes.BTN_THUMBR,
                getattr(ecodes, "BTN_MODE", 0x13c),
            ],
            ecodes.EV_ABS: [
                (ecodes.ABS_X,   AbsInfo(0, -32768, 32767, 16, 0, 0)),
                (ecodes.ABS_Y,   AbsInfo(0, -32768, 32767, 16, 0, 0)),
                (ecodes.ABS_RX,  AbsInfo(0, -32768, 32767, 16, 0, 0)),
                (ecodes.ABS_RY,  AbsInfo(0, -32768, 32767, 16, 0, 0)),
                (ecodes.ABS_Z,   AbsInfo(0, 0, 255, 0, 0, 0)),
                (ecodes.ABS_RZ,  AbsInfo(0, 0, 255, 0, 0, 0)),
                (ecodes.ABS_HAT0X, AbsInfo(0, -1, 1, 0, 0, 0)),
                (ecodes.ABS_HAT0Y, AbsInfo(0, -1, 1, 0, 0, 0)),
            ],
        }
        ui = UInput(
            caps,
            name="LinuxPlay Virtual Gamepad",
            bustype=0x03,
            vendor=0x045e,
            product=0x028e,
            version=0x0110,
        )
        ui.write(ecodes.EV_ABS, ecodes.ABS_Z, 0)
        ui.write(ecodes.EV_ABS, ecodes.ABS_RZ, 0)
        ui.syn()
        return ui

    def run(self):
        try:
            import psutil
            psutil.Process(os.getpid()).nice(-10)
        except Exception:
            pass

        try:
            self.sock = self._open_socket()
            self.ui = self._open_uinput()
            if not self.ui:
                logging.info("Gamepad server active (pass-through), but uinput unavailable.")
            else:
                logging.info("Gamepad server active on UDP %d with virtual device.", UDP_GAMEPAD_PORT)
        except Exception as e:
            logging.error("Gamepad server init failed: %s", e)
            return

        buf = bytearray(64)
        pending = []
        unpack_event = struct.Struct("!Bhh").unpack_from

        while self._running and not host_state.should_terminate:
            try:
                ready, _, _ = select.select([self.sock], [], [], 0.25)
                if not ready:
                    continue
                n, addr = self.sock.recvfrom_into(buf)
            except BlockingIOError:
                continue
            except OSError as e:
                if not self._running or host_state.should_terminate or e.errno == errno.EBADF:
                    break
                time.sleep(0.1)
                continue
            if n < 5:
                continue

            if not host_state.session_active:
                self._authed_addr = None
                continue
            if buf[:5] == b"GAUTH":
                try:
                    tok = bytes(buf[:n]).decode("utf-8", "ignore").split(None, 1)[1].strip()
                except Exception:
                    tok = ""
                if _token_ok(tok):
                    self._authed_addr = addr
                    logging.info("Gamepad channel authorized for %s.", addr[0])
                else:
                    logging.debug("Gamepad GAUTH from %s rejected (bad token).", addr[0])
                continue
            if not (self._authed_addr and addr == self._authed_addr):
                continue

            try:
                for i in range(0, n - 4, 5):
                    try:
                        t, c, v = unpack_event(buf, i)
                    except Exception:
                        continue
                    if not self.ui:
                        continue

                    if t == ecodes.EV_KEY and c in (
                        ecodes.KEY_LEFT, ecodes.KEY_RIGHT, ecodes.KEY_UP, ecodes.KEY_DOWN
                    ):
                        if c == ecodes.KEY_LEFT:
                            self._dpad["left"] = (v != 0)
                        elif c == ecodes.KEY_RIGHT:
                            self._dpad["right"] = (v != 0)
                        elif c == ecodes.KEY_UP:
                            self._dpad["up"] = (v != 0)
                        elif c == ecodes.KEY_DOWN:
                            self._dpad["down"] = (v != 0)

                        new_hatx = (
                            -1 if self._dpad["left"] and not self._dpad["right"]
                            else (1 if self._dpad["right"] and not self._dpad["left"] else 0)
                        )
                        new_haty = (
                            -1 if self._dpad["up"] and not self._dpad["down"]
                            else (1 if self._dpad["down"] and not self._dpad["up"] else 0)
                        )

                        if new_hatx != self._hatx:
                            self._hatx = new_hatx
                            pending.append((ecodes.EV_ABS, ecodes.ABS_HAT0X, self._hatx))
                        if new_haty != self._haty:
                            self._haty = new_haty
                            pending.append((ecodes.EV_ABS, ecodes.ABS_HAT0Y, self._haty))
                    else:
                        pending.append((t, c, v))

                if pending:
                    # Hand the list over and write from the copy: a write that
                    # raises (an event outside the device's capabilities) must
                    # not leave the batch queued for the next datagram, which
                    # would replay old input and grow without bound.
                    batch, pending = pending, []
                    for et, ec, ev in batch:
                        try:
                            self.ui.write(et, ec, ev)
                        except Exception as e:
                            logging.debug("Gamepad event dropped (%s, %s, %s): %s", et, ec, ev, e)
                    self.ui.syn()

            except Exception as e:
                logging.debug("Gamepad parse/write error: %s", e)

        try:
            if self.ui:
                self.ui.close()
        except Exception:
            pass
        try:
            if self.sock:
                self.sock.close()
        except Exception:
            pass

    def stop(self):
        self._running = False
        try:
            if self.sock:
                self.sock.close()
        except Exception:
            pass

def _session_tick(args, st):
    """One pass of the session manager; st carries backoff between passes.

    Returns after at most one start attempt. Kept separate from the loop so
    the teardown races can be driven step by step in tests.
    """
    # A new session (or a disconnect) clears accumulated backoff: the next
    # client must not stare at a black screen because a previous one hit a
    # bad patch.
    if host_state.session_epoch != st["epoch"]:
        st["epoch"] = host_state.session_epoch
        st["failures"] = 0
        st["next_attempt"] = 0.0

    if time.monotonic() - host_state.last_disconnect_ts < RECONNECT_COOLDOWN:
        return

    ip = host_state.client_ip
    live = bool(ip and host_state.session_active)
    if live and host_state.stream_paused:
        return
    if (live and host_state.video_threads and host_state.streams_net_mode
            and host_state.streams_net_mode != host_state.net_mode):
        # Tunneled paths (MTU < 1500, e.g. Tailscale) already start with WAN
        # audio/video buffering; skip restarting identical streams when the
        # client's NET vpn/wifi arrives seconds later.
        tunneled = _path_mtu(str(ip)) < 1500
        old_wan = host_state.streams_net_mode in ("wifi", "vpn") or tunneled
        new_wan = host_state.net_mode in ("wifi", "vpn") or tunneled
        if old_wan == new_wan:
            host_state.streams_net_mode = host_state.net_mode
        else:
            logging.info("Restarting streams for network mode %s.", host_state.net_mode)
            stop_streams_only()
            # Deliberate restart, not a disconnect: no cooldown black-out.
            host_state.last_disconnect_ts = 0.0
            return
    wanted = [i for i in range(len(host_state.monitors or [None]))
              if i not in host_state.closed_monitors]
    if live and wanted and not host_state.video_threads:
        if time.monotonic() < st["next_attempt"]:
            return
        epoch = host_state.session_epoch
        set_status(f"Client: {ip}")
        start_streams_for_current_client(args)
        if host_state.video_threads:
            st["failures"] = 0
        elif not _session_still(epoch, ip):
            # The client left while we were starting (GOODBYE, timeout): that
            # is not a failed start, and there is nothing to retry.
            logging.debug("Session ended during stream start; no retry.")
        else:
            st["failures"] += 1
            delay = min(2.0 * (2 ** (st["failures"] - 1)), 30.0)
            st["next_attempt"] = time.monotonic() + delay
            logging.error("Streams did not start (attempt %d) — retrying in %.0fs.",
                          st["failures"], delay)
            set_status(f"Streams failed to start — retrying in {int(delay)}s…")
    elif (live and host_state.video_threads
          and args.audio == "enable" and not host_state.audio_thread):
        # Video is healthy but the audio stream gave up: bring back audio only.
        epoch = host_state.session_epoch
        with host_state.video_thread_lock:
            if _session_still(epoch, ip) and host_state.video_threads and not host_state.audio_thread:
                logging.info("Restarting the audio stream.")
                host_state.audio_thread = StreamThread(None, "Audio", cmd_factory=build_audio_cmd)
                host_state.audio_thread.start()
    elif live and args.audio == "enable" and host_state.audio_thread:
        _audio_watch()

def session_manager(args):
    st = {"epoch": host_state.session_epoch, "failures": 0, "next_attempt": 0.0}
    while not host_state.should_terminate:
        try:
            _session_tick(args, st)
        except Exception as e:
            _warn_throttled("session-manager", f"Session manager tick error: {e}", exc_info=True)
        time.sleep(0.5)

def _signal_handler(signum, frame):
    # Signal handlers run asynchronously in the main thread: set the flag only
    # and let core_main's loop perform the orderly teardown (no logging/locks
    # inside a signal handler, avoiding re-entrancy deadlocks).
    if not host_state.should_terminate:
        host_state.clean_shutdown = True
        host_state.shutdown_reason = f"Signal {signum}"
        host_state.should_terminate = True

def _gui_signal_handler(signum, frame):
    """SIGTERM while the Qt event loop runs (logout, launcher takeover).

    A signal handler runs in the main thread but *inside* Qt's C++ loop, so it
    must not touch widgets, logging locks, or emit Qt signals: set the flag and
    let HostWindow's timer close the window through the normal path.
    """
    if not host_state.should_terminate:
        host_state.clean_shutdown = True
        host_state.shutdown_reason = f"Signal {signum}"
        host_state.should_terminate = True

def core_main(args, use_signals=True) -> int:
    if use_signals:
        try:
            for _sig in (signal.SIGINT, signal.SIGTERM):
                signal.signal(_sig, _signal_handler)
        except Exception:
            pass

    logging.debug("FFmpeg marker in use: %s", _marker_value())

    if str(getattr(args, "encoder", "")).strip().lower() in ("", "none"):
        logging.warning("--encoder none is not a codec — encoding H.264. "
                        "Pass --encoder h.264/h.265 to pick explicitly.")
        args.encoder = "h.264"

    host_state.current_bitrate = args.bitrate
    host_state.monitors = detect_monitors() or [(1920,1080,0,0)]
    logging.info("Session type: %s; monitors: %s", _session_type(), host_state.monitors)
    host_state.stream_size = _parse_resolution(args.resolution)
    if host_state.stream_size:
        logging.info("Streaming at %dx%d regardless of monitor size (--resolution).",
                     *host_state.stream_size)
    elif str(getattr(args, "resolution", "") or "").strip().lower() not in NATIVE_RESOLUTION_ALIASES:
        logging.warning("--resolution %r is not a WxH size — streaming each monitor at its own size.",
                        args.resolution)
    host_state.capture_mode = _resolve_capture_mode()
    logging.info("Capture mode: %s", host_state.capture_mode)

    global HOST_ARGS
    HOST_ARGS = args

    try:
        host_state.handshake_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        host_state.handshake_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        host_state.handshake_sock.bind(("", TCP_HANDSHAKE_PORT))
        host_state.handshake_sock.listen(5)
    except Exception as e:
        trigger_shutdown(f"Handshake socket error: {e}")
        stop_all(); return 1

    try:
        host_state.control_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        host_state.control_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        host_state.control_sock.bind(("", UDP_CONTROL_PORT))
    except Exception as e:
        trigger_shutdown(f"Control socket error: {e}")
        stop_all(); return 1

    try:
        host_state.clipboard_listener_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        host_state.clipboard_listener_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        host_state.clipboard_listener_sock.bind(("", UDP_CLIPBOARD_PORT))
    except Exception as e:
        trigger_shutdown(f"Clipboard socket error: {e}")
        stop_all(); return 1

    threading.Thread(target=tcp_handshake_server, args=(host_state.handshake_sock, args.encoder, args), daemon=True).start()
    threading.Thread(target=clipboard_monitor_host, daemon=True).start()
    threading.Thread(target=clipboard_listener_host, args=(host_state.clipboard_listener_sock,), daemon=True).start()
    threading.Thread(target=file_upload_listener, daemon=True).start()

    pin_rotate_if_needed(force=True)
    logging.info("Waiting for client handshake…")

    threading.Thread(target=heartbeat_manager, args=(args,), daemon=True).start()
    threading.Thread(target=session_manager, args=(args,), daemon=True).start()
    threading.Thread(target=control_listener, args=(host_state.control_sock,), daemon=True).start()
    threading.Thread(target=resource_monitor, daemon=True).start()
    threading.Thread(target=stats_broadcast, daemon=True).start()
    threading.Thread(target=pin_manager_thread, daemon=True).start()
    if IS_LINUX:
        try:
            host_state.gamepad_thread = GamepadServer()
            host_state.gamepad_thread.start()
        except Exception as e:
            logging.error("Failed to start gamepad server: %s", e)
    logging.info("Host running. Close window or Ctrl+C to quit.")
    try:
        while not host_state.should_terminate:
            time.sleep(0.2)
    except KeyboardInterrupt:
        trigger_shutdown("KeyboardInterrupt", clean=True)

    reason = host_state.shutdown_reason
    stop_all(lock_timeout=SIGNAL_STOP_LOCK_TIMEOUT)
    if reason and not host_state.clean_shutdown:
        logging.critical("Stopped due to error: %s", reason)
        return 1
    logging.info("Shutdown complete%s.", f" ({reason})" if reason else "")
    return 0

class LogEmitter(QObject):
    status = pyqtSignal(str)
    pin = pyqtSignal(str)
    pair_request = pyqtSignal(object)

log_emitter = LogEmitter()

def set_pin_display(text: str):
    try:
        log_emitter.pin.emit(text)
    except Exception:
        pass

def set_status(text: str):
    try:
        log_emitter.status.emit(text)
    except Exception:
        pass

class PairRequest:
    """A pending 'may this new device pair?' question for the local user."""

    def __init__(self, peer_ip: str, request_id: str):
        self.peer_ip = peer_ip
        self.request_id = request_id
        self.event = threading.Event()
        self.approved = False


def request_pair_approval(peer_ip: str) -> bool:
    """Ask the local user before a certificate is issued to a new device.

    Headless hosts keep the auto-pair behaviour (there is nobody to ask, and
    the PIN was already required). With a GUI up, the request is queued to the
    window and the handshake waits PAIR_APPROVAL_TIMEOUT for the answer.
    """
    request_id = base64.b16encode(secrets.token_bytes(4)).decode("ascii")
    if getattr(host_state, "gui_window", None) is None:
        logging.info("[AUTH] Headless host — auto-approving pairing for %s.", peer_ip)
        return True

    req = PairRequest(peer_ip, request_id)
    try:
        log_emitter.pair_request.emit(req)
    except Exception as e:
        logging.error("[AUTH] Could not ask for pairing approval (%s) — denying %s.", e, peer_ip)
        return False
    if req.event.wait(PAIR_APPROVAL_TIMEOUT):
        if not req.approved:
            logging.warning("[AUTH] Pairing request %s from %s denied by the local user.",
                            request_id, peer_ip)
        return req.approved
    logging.warning("[AUTH] Pairing request %s from %s timed out after %.0fs — denied.",
                    request_id, peer_ip, PAIR_APPROVAL_TIMEOUT)
    return False


def _acquire_instance_lock(args) -> bool:
    """One host per user, taken before any window or socket exists.

    Without this, a host started by the launcher while one is already running
    (an autostart host, say) only fails later on the port bind, with a message
    that says nothing about the cause.
    """
    if hostlock is None:
        logging.debug("hostlock module unavailable; instance guard disabled.")
        return True
    fd = hostlock.try_acquire()
    if fd is not None:
        host_state.instance_lock_fd = fd
        return True

    info = hostlock.format_holder(hostlock.probe())
    logging.error("A LinuxPlay host is already running (%s) — exiting.", info)
    if getattr(args, "gui", False):
        try:
            _app = QApplication.instance() or QApplication(sys.argv)  # held so the box has a live app
            QMessageBox.information(
                None,
                "LinuxPlay host already running",
                f"A LinuxPlay host is already running:\n\n    {info}\n\n"
                "Use that window (or `./run.sh autostart stop`) to stop it first.",
            )
        except Exception as e:
            logging.debug("Could not show the duplicate-host notice: %s", e)
    return False


def _state_dir() -> str:
    """Per-user state directory (XDG) used for logs; created 0700."""
    base = os.environ.get("LINUXPLAY_STATE_DIR")
    if not base:
        base = os.path.join(os.path.expanduser("~"), ".local", "state", "linuxplay")
    os.makedirs(base, mode=0o700, exist_ok=True)
    return base


def _setup_file_logging(debug: bool):
    """Attach a rotating log file so a host that dies later leaves evidence.

    Returns the log path (or None). The GUI launcher also captures stderr, but
    a file survives a crash, a logout, or a host started without a GUI.
    """
    try:
        path = os.path.join(_state_dir(), "host.log")
    except Exception:
        try:
            path = os.path.join(os.getcwd(), "linuxplay_host.log")
        except Exception:
            return None
    try:
        from logging.handlers import RotatingFileHandler
        handler = RotatingFileHandler(path, maxBytes=2 * 1024 * 1024,
                                      backupCount=3, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        handler.setLevel(logging.DEBUG if debug else logging.INFO)
        logging.getLogger().addHandler(handler)
        logging.info("Host log file: %s", path)
        return path
    except Exception as e:
        logging.warning("Could not open log file %s: %s", path, e)
        return None
# The GUI log view is a window onto host.log, not a copy of it.
GUI_LOG_MAX_LINES = 2000
GUI_LOG_QUEUE_MAX = 500
GUI_LOG_FLUSH_MS = 250


class QtLogHandler(logging.Handler):
    """Queues log lines for the GUI, which takes them in batches on a timer.

    One queued signal per record, each appended to an unbounded QTextEdit and
    scrolled to the end, is what took the host down on 2026-10-19: a log
    flood grew the document to hundreds of thousands of lines, every append
    re-laid it out on the GUI thread while holding the GIL, and the heartbeat,
    handshake and control threads waited up to minutes behind it — clients
    timed out on certificate auth and were asked for a PIN — until Qt
    aborted inside the text layout. Now the queue is bounded (the oldest
    lines give way, and the view says how many) and so is the view.
    """

    def __init__(self, maxlen=GUI_LOG_QUEUE_MAX):
        super().__init__()
        self._queue = collections.deque()
        self._maxlen = maxlen
        self._skipped = 0
        self._qlock = threading.Lock()

    def emit(self, record):
        try:
            msg = self.format(record)
        except Exception:
            msg = record.getMessage()
        with self._qlock:
            if len(self._queue) >= self._maxlen:
                self._queue.popleft()
                self._skipped += 1
            self._queue.append(msg)

    def drain(self):
        """(lines, how many were dropped before them) since the last drain."""
        with self._qlock:
            lines, skipped = list(self._queue), self._skipped
            self._queue.clear()
            self._skipped = 0
        return lines, skipped

def _apply_dark_palette(app: QApplication):
    app.setStyle("Fusion")
    palette = app.palette()
    palette.setColor(QPalette.Window, QColor(53,53,53))
    palette.setColor(QPalette.WindowText, Qt.white)
    palette.setColor(QPalette.Base, QColor(35,35,35))
    palette.setColor(QPalette.AlternateBase, QColor(53,53,53))
    palette.setColor(QPalette.ToolTipBase, Qt.white)
    palette.setColor(QPalette.ToolTipText, Qt.white)
    palette.setColor(QPalette.Text, Qt.white)
    palette.setColor(QPalette.Button, QColor(53,53,53))
    palette.setColor(QPalette.ButtonText, Qt.white)
    palette.setColor(QPalette.BrightText, Qt.red)
    palette.setColor(QPalette.Link, QColor(42,130,218))
    palette.setColor(QPalette.Highlight, QColor(42,130,218))
    palette.setColor(QPalette.HighlightedText, Qt.black)
    app.setPalette(palette)

class HostWindow(QWidget):
    def __init__(self, args):
        super().__init__()
        self.args = args
        self.core_thread = None
        self.core_rc = None
        self._close_requested_at = 0.0
        self.setWindowTitle("LinuxPlay Host")
        self.resize(840, 520)

        layout = QVBoxLayout(self)

        self.statusLabel = QLabel("Idle")
        self.statusLabel.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)

        self.pinLabel = QLabel("PIN:  ––––––")
        pin_font = QFont("monospace")
        pin_font.setStyleHint(QFont.TypeWriter)
        pin_font.setPointSize(30)
        pin_font.setBold(True)
        self.pinLabel.setFont(pin_font)
        self.pinLabel.setAlignment(Qt.AlignCenter)
        self.pinLabel.setStyleSheet(
            "color:#7CFC00; background:#0d0d0d; border:2px solid #2e7d32;"
            "border-radius:8px; padding:8px;"
        )
        log_emitter.pin.connect(self.pinLabel.setText)

        self.logView = QPlainTextEdit()
        self.logView.setReadOnly(True)
        self.logView.setMaximumBlockCount(GUI_LOG_MAX_LINES)
        font = QFont("monospace"); font.setStyleHint(QFont.TypeWriter)
        self.logView.setFont(font)

        buttons = QHBoxLayout()
        self.stopBtn = QPushButton("Stop")
        self.stopBtn.clicked.connect(self._on_stop)

        self.stopBtn.setAutoDefault(False)
        self.stopBtn.setDefault(False)
        self.stopBtn.setFocusPolicy(Qt.NoFocus)
        self.stopBtn.setShortcut(QKeySequence())
        self.stopBtn.setEnabled(False)
        QTimer.singleShot(1200, lambda: self.stopBtn.setEnabled(True))
        self.logView.setFocus()

        buttons.addStretch(1)
        buttons.addWidget(self.stopBtn)

        layout.addWidget(self.statusLabel)
        layout.addWidget(self.pinLabel)
        layout.addWidget(self.logView)
        layout.addLayout(buttons)

        self._log_handler = QtLogHandler()
        fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%H:%M:%S")
        self._log_handler.setFormatter(fmt)
        logging.getLogger().addHandler(self._log_handler)
        logging.getLogger().setLevel(logging.getLogger().level)

        self._log_timer = QTimer(self)
        self._log_timer.timeout.connect(self._flush_log)
        self._log_timer.start(GUI_LOG_FLUSH_MS)
        log_emitter.status.connect(self.set_status_text)
        log_emitter.pair_request.connect(self._on_pair_request)
        host_state.gui_window = self

        self._start_core()

        self._poll_timer = QTimer(self)
        self._poll_timer.timeout.connect(self._poll_core_done)
        self._poll_timer.start(300)

    def _start_core(self):
        self.set_status_text("Starting…")
        self.append_log("Launching host core…")
        if getattr(host_state, "log_path", None):
            self.append_log(f"Log file: {host_state.log_path}")
        self.core_rc = None

        def _run():
            rc = core_main(self.args, use_signals=False)
            self.core_rc = rc

        self.core_thread = threading.Thread(target=_run, name="HostCore", daemon=True)
        self.core_thread.start()

    def _poll_core_done(self):
        """Every 300 ms: reflect shutdown state, finish a deferred window close.

        The window deliberately outlives the core thread by a moment: quitting on
        the last window would tear the process down while stop_all() is still
        closing the portal session and reaping encoders.
        """
        if host_state.should_terminate or self.core_rc is not None:
            self.stopBtn.setEnabled(False)
            if not self._core_running():
                self._close_requested_at = 0.0
                rc = self.core_rc if self.core_rc is not None else 0
                self.close()
                app = QApplication.instance()
                if app is not None:
                    app.exit(rc)

    def _core_running(self):
        try:
            return self.core_thread is not None and self.core_thread.is_alive()
        except Exception:
            return False

    def _on_stop(self):
        if not self.stopBtn.isEnabled():
            return
        self.stopBtn.setEnabled(False)
        self.append_log("Stop requested by user.")
        trigger_shutdown("User pressed Stop", clean=True)

    def append_log(self, text: str):
        # QPlainTextEdit follows the end by itself while the view is scrolled
        # to the bottom, and leaves it alone while someone reads further up.
        self.logView.appendPlainText(text)

    def _flush_log(self):
        lines, skipped = self._log_handler.drain()
        if skipped:
            lines.insert(0, f"… {skipped} log lines skipped here (all of them are in "
                            f"{getattr(host_state, 'log_path', None) or 'host.log'})")
        if lines:
            self.append_log("\n".join(lines))

    def set_status_text(self, text: str):
        self.statusLabel.setText(text)

    def _on_pair_request(self, req):
        """Ask the local user before a new device is given a certificate."""
        try:
            answer = QMessageBox.question(
                self,
                "Approve new device?",
                f"A device wants to pair with this host:\n\n"
                f"    {req.peer_ip}\n\n"
                f"Allow it to receive a client certificate?\n\n"
                f"(request {req.request_id} — approve only if you just started "
                f"the connection from that device)",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            req.approved = (answer == QMessageBox.Yes)
            self.append_log(f"Pairing request {req.request_id} from {req.peer_ip}: "
                            f"{'approved' if req.approved else 'denied'}")
        except Exception as e:
            logging.error("Pairing prompt failed: %s", e)
            req.approved = False
        finally:
            req.event.set()

    def closeEvent(self, event):
        if not host_state.should_terminate:
            trigger_shutdown("Window closed", clean=True)
        self.stopBtn.setEnabled(False)
        # Let stop_all() finish on the core thread; _poll_core_done() closes the
        # window for real once it has (or after the grace period, so a wedged
        # shutdown can still be abandoned by the user).
        if self._core_running():
            now = time.monotonic()
            if not self._close_requested_at:
                self._close_requested_at = now
                self.append_log("Stopping streams…")
            if (now - self._close_requested_at) < GUI_CLOSE_GRACE_SECS:
                event.ignore()
                return
        host_state.gui_window = None
        event.accept()

def parse_args():
    p = argparse.ArgumentParser(description="LinuxPlay Host (Linux only)")
    p.add_argument("--gui", action="store_true", help="Show host GUI window.")
    p.add_argument("--encoder", choices=["none","h.264","h.265"], default="none",
                   help="Video codec; 'none' means 'not chosen' and encodes H.264.")
    p.add_argument("--hwenc", choices=["auto","cpu","nvenc","qsv","vaapi"], default="auto",
                   help="Manual encoder backend selection (auto=heuristic).")
    p.add_argument("--framerate", default=DEFAULT_FPS)
    p.add_argument("--resolution", default="native",
                   help="Stream size as WxH (e.g. 1920x1080) — the capture is scaled to it "
                        "before encoding; 'native' streams each monitor at its own size.")
    p.add_argument("--bitrate", default=LEGACY_BITRATE)
    p.add_argument("--audio", choices=["enable","disable"], default="disable")
    p.add_argument("--audio_source", default="auto",
                   help="What to capture: 'auto' follows the default sink (what the "
                        "host's speakers play); a sink or source name pins it.")
    p.add_argument("--adaptive", action="store_true")
    p.add_argument("--display", default=":0")
    p.add_argument("--preset", default="")
    p.add_argument("--gop", default="30")
    p.add_argument("--qp", default="")
    p.add_argument("--tune", default="")
    p.add_argument("--pix_fmt", default="yuv420p")
    p.add_argument("--slices", type=int, default=4,
                   help="Slices per frame for VAAPI encodes (1 disables; 4 confines loss to a band).")
    p.add_argument("--debug", action="store_true")
    args = p.parse_args()
    return args

def main():
    args = parse_args()

    # Dated: this console output is host-launch.log, which spans days.
    logging.basicConfig(level=(logging.DEBUG if args.debug else logging.INFO),
                        format="%(asctime)s [%(levelname)s] %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")
    host_state.log_path = _setup_file_logging(args.debug)

    if not IS_LINUX:
        logging.critical("Hosting is Linux-only. Run this on a Linux machine.")
        return 2

    if not _acquire_instance_lock(args):
        return 3

    if args.gui:
        # Logout and `run.sh autostart stop` both send SIGTERM; the Qt loop needs
        # a handler that lets the window do the stopping (see _gui_signal_handler).
        try:
            signal.signal(signal.SIGTERM, _gui_signal_handler)
            signal.signal(signal.SIGINT, _gui_signal_handler)
        except Exception as e:
            logging.debug("Could not install GUI signal handlers: %s", e)
        app = QApplication(sys.argv)
        _apply_dark_palette(app)
        w = HostWindow(args)
        w.show()
        rc = app.exec_()
        sys.exit(w.core_rc if w.core_rc is not None else rc)
    else:
        rc = core_main(args, use_signals=True)
        sys.exit(rc)

if __name__ == "__main__":
    main()
