# LinuxPlay — Rust + GPUI Migration Plan & Decision Guide (2026-12)

> **Instructions for the future session reading this doc:**
> This is a pre-design planning brief written after the December 2026 stability, adaptive-bitrate, and upstream Rust v2 audit. **Do not start writing Rust code yet.** Read §1–§5 for full context, then use §6 to interview Danny across 2–3 focused rounds of `ask_question` (up to 4 questions per round, recommended option first with a one-line trade-off) to lock down the open design decisions. Once locked, turn the answers into a concrete architecture spec and Milestone 0 spike plan.

---

## 1. Gist & Goal

Danny's Python fork (`stabilize` @ `b479026`) is now a working daily driver for streaming **doggoos** (KDE Plasma 6 Wayland, RX 7800 XT) to **macbook-air** (M1 MacBook Air, macOS) and a **Windows client** over **Tailscale** (LAN and Internet). Long-term, migrating to **Rust** (potentially with **GPUI** for the client/launcher UI) solves the structural ceilings Python cannot cleanly cross:

- **Transport ceiling:** Python's UDP MPEG-TS + `seqrelay.py` has no packet retransmission (NACK/ARQ), no real congestion control (GCC/TWCC), and no built-in transport encryption. Over Internet Tailscale / DERP / noisy Wi-Fi, any dropped packet still forces a keyframe wait.
- **Process/runtime fragility:** The Python stack juggles 4+ processes (`host.py`, `gst_encoder.py`, `seqrelay.py`, `ffmpeg` audio) plus PyQt5/SIP/PyOpenGL cross-platform traps (e.g., the Dec 2026 macOS SIP `bsearch` SIGSEGV, QtMultimedia non-QThread warnings, and Windows ANGLE-vs-desktop-OpenGL `GL_INVALID_OPERATION` crashes) and Python GIL jitter.
- **Zero-copy client rendering:** The current clients download hardware-decoded frames to CPU memory (NV12 from VideoToolbox on macOS / `d3d11va` on Windows) and upload them back to OpenGL textures. A Rust + **GPUI** (or `wgpu`) client can keep frames on the GPU (`CVPixelBuffer`/`IOSurface` → Metal on macOS, `ID3D11Texture2D` → DirectX 11 on Windows) with **zero CPU frame copies**.

---

## 2. Current Setup & Non-Negotiable Baseline (Must Not Regress)

Any Rust replacement must match or beat what the Python fork (`b479026`) already achieves on Danny's actual hardware:

| Machine | Specs & Environment |
|---|---|
| **Host (`doggoos`)** | CachyOS Linux, KDE Plasma 6.8 Wayland, AMD RX 7800 XT (`renderD128`), 16 cores, 4K@60 HDMI-A-2 at 175% scale (`2194x1234` logical), wired gigabit, Tailscale. Runs alongside **WiVRn + WayVR** (VR overlay capturing same screen) and **Parsec** (`parsecd` sharing GPU video encoder). Runs under systemd user service `app-linuxplay\x2dhost@autostart.service` (`Restart=on-failure`). |
| **Client (`macbook-air`)** | M1 MacBook Air, macOS, Wi-Fi (often noisy channel 157 + macOS `awdl0` scans), Tailscale (Direct LAN at home, Direct WAN or DERP relay over Internet). |
| **Client (Windows)** | Windows (`win32`, `d3d11va` HW H.265 decode), connects remotely over Internet Tailscale (`vpn` mode, 1280 MTU). Requires desktop OpenGL + double buffering in Python (`108df46`). |

### Hard-Won Lessons Learned (Oct–Dec 2026 Audits — Do Not Re-Introduce!)
1. **KWin 6.8 SHM screencast caps at 12–30 fps (`docs/audit/2026-11-framerate.md`):** Host PipeWire capture **must negotiate DMA-BUF** (`vapostproc` / `memory:VAMemory`) directly into `vah265enc` so KWin never does 4K `glReadnPixels` on its main thread. (Upstream Rust v2 currently forces SHM `video/x-raw` and re-introduces this cap!)
2. **Portal restore tokens are single-use:** Host must persist and refresh `restore_token` cleanly (`0600`) across sessions/restarts so headless/unattended reconnects never pop a share dialog requiring someone at `doggoos`.
3. **Zero cross-frame muxer buffering:** Never accumulate small P-frames across frame boundaries (e.g., `mpegtsmux alignment=6` caused 33–51 ms clumping on 39% of frames on localhost; WebRTC RTP packetization naturally flushes per access unit).
4. **Audio must never block CoreAudio and must never kill video:**
   - Client audio needs a bounded non-blocking jitter buffer (~80 ms target, ~250 ms cap, soft 4 ms fade-in/out on underrun/trim, silence during refill) + automatic output-device switching + mute toggle without restarting.
   - Host audio must **follow the default Pulse/PipeWire sink** (switching seamlessly when WiVRn headset connects/disconnects or HDMI returns) and isolate audio failures from the video session.
5. **Adaptive bitrate must ignore single-packet Wi-Fi AWDL spikes:** macOS `awdl0` off-channel scans cause isolated 150–250 ms RTT spikes every ~20–40 s. Backoff must require sustained delay gradient or real packet loss, remember a soft ceiling so it doesn't slam into a Wi-Fi wall every 12 s, hold 60 fps down to ~4.5 Mbps, and note that AMD `vah265enc` `bitrate` mutations emit a forced IDR keyframe (so don't mutate every 2–3 s).
6. **PLI keyframe-on-demand + VideoToolbox `-12909` rescue:** Client requests an IDR on unrecoverable loss (250 ms rate-limit); if VideoToolbox intermittently rejects an intact keyframe (`-12909`), decode that single GOP on CPU (or recover via PLI) without tearing down the session.
7. **macOS input & shortcuts:** `⌘` maps to Linux `Ctrl` on host; **never** bind a macOS menu shortcut like `⌘⇧M` (it steals Discord's `Ctrl+Shift+M` from the host).
8. **Auto-reconnect + sleep/wake + pause on display sleep:** Brief Wi-Fi/DERP flaps must recover automatically without closing the window; pausing capture while the MacBook display sleeps saves gigabytes over Tailscale WAN.
9. **Never arm streams or liveness timers before interactive pairing completes (`b479026`):** Starting capture and a 10 s heartbeat timeout before a 45 s local GUI pairing-approval dialog finishes kills the session before the remote client even receives `OK`, leaving it stuck on "Waiting for video". Reserve the slot (`pin_pairing_pending`), complete approval/cert issuance first, and only start streams and liveness timers right as the handshake reply is sent. Also avoid requiring someone at `doggoos` for remote connects (`--unattended` / pre-paired certs).
10. **Windows client rendering & platform isolation (`fe8592c`, `108df46`):** Never import Unix-only modules (`fcntl`/`hostlock`) unconditionally in shared launcher/client code, never mix ANGLE/GLES contexts with desktop OpenGL calls, and keep composited desktops (macOS WindowServer, Windows DWM) double-buffered—or better yet, use native Metal (macOS) and DirectX 11 (Windows) in Rust.

---

## 3. Upstream Rust v2 (`origin/main` @ `3426a07`) — What to Borrow vs. Fix/Reject

Upstream `Techlm77/LinuxPlay` was rewritten from scratch in Rust (`2.0.0-dev`, 15 commits, already present in this repo under `origin/main`). Full code audit findings:

### Worth Reusing / Forking (Strong Engineering)
- **WebRTC transport (`crates/net/src/rtc.rs`, `str0m 0.24`):** Pure-Rust sans-I/O WebRTC with DTLS 1.3 encryption, TWCC bandwidth estimation (GCC), NACK packet retransmissions, and RTCP PLI keyframe requests.
- **Security model (`crates/net/`):** Mutual TLS + pinned self-signed certs + SPAKE2 PIN pairing + fail-closed `0600` file permissions + per-IP rate limiting + `--listen tailscale` + `--unattended` with Unix control socket CLI.
- **Live GStreamer VAAPI host (`crates/host/src/video.rs`):** Modern `gst-plugin-va` (`vah264enc`/`vah265enc`/`vaav1enc`), live `bitrate` + `videorate max-rate` mutation, multi-display budget rebalancing.
- **Wayland portals (`crates/host/src/portal.rs`):** `ashpd 0.13` combining `ScreenCast` + `RemoteDesktop` (native Wayland input without needing `uinput` permissions).

### Verified Blockers in Upstream `origin/main` (Why We Can't Use It As-Is)
| Area | Upstream `origin/main` Reality | What Would Need Fixing |
|---|---|---|
| **macOS client** | **Does not compile on macOS** (`gst-plugin-gtk4` hardcodes `dmabuf`/`wayland`/`x11egl`), no VideoToolbox HW decode (`vtdec` missing), X11 `keycode - 8` breaks Carbon keycodes, no `Cmd`↔`Ctrl`, misses `/Applications/Tailscale.app/.../Tailscale` | Replace `crates/client` entirely (e.g., with GPUI + native macOS VideoToolbox/CoreAudio/key mapping) |
| **Wayland DMA-BUF 60 fps** | `portal.rs:179` forces SHM `video/x-raw` before `vapostproc` → KWin 12–30 fps cap | Negotiate `memory:DMABuf` into `vapostproc ! video/x-raw(memory:VAMemory)` |
| **WAN / DERP stability** | `VIDEO_REORDER_TIMEOUT = 120 ms` (too short for >120 ms DERP), **no auto-reconnect** (`IceConnectionState::Disconnected` kills window), no WS keepalive, no STUN/TURN, Tailscale IPv6 `/64` misclassified as LAN (`quality.rs:68`) | Adaptive reorder/NACK window, auto-reconnect + ICE restart, fix Tailscale IPv6 CIDR check (`fd7a:115c:a1e0::/48`) |
| **Audio isolation** | `pulsesrc @DEFAULT_MONITOR@` with no sink-change watcher; **any audio bus error tears down the entire video session**; no client mute toggle | Isolate audio lifecycle from video, watch default sink, add client mute + non-blocking ring buffer |
| **Missing features & bugs** | Clipboard is an unhandled stub; no file upload; no gamepad; no pre-connect bitrate probe; `Budget::link_ceiling_kbps` locks permanently to first client's LAN/WAN mode (`server.rs:136`); client ignores `contiguous` & `rtp_time` | Implement clipboard/file/probe as decided in §6; fix `Budget` reset & client keyframe gate |

---

## 4. Candidate Rust + GPUI Architecture

### Workspace Layout (Modular, Shared Protocol)
```
crates/
  proto/         # Wire messages (signalling, control, input, clipboard, file, probe, stats)
  net/           # Transport (str0m WebRTC or QUIC/RTP), mTLS + cert pinning + SPAKE2 + Tailscale discovery
  host/          # Linux daemon (Wayland portal DMA-BUF + GStreamer VAAPI/NVENC, PipeWire audio watcher, systemd)
  client-core/   # UI-agnostic client engine (transport, VideoToolbox/D3D11VA/VAAPI decode, cpal audio ring buffer, stats)
  client-gpui/   # GPUI desktop app (launcher, Link Checker, GPU video surface, F1 stats overlay, macOS/Windows menus)
```
Splitting `client-core` from `client-gpui` keeps the UI framework swappable and lets headless probe/integration tests run without Metal/Cocoa/Wayland.

### GPUI Deep-Dive (What Works Well vs. Watch-Outs)
- **Zero-copy macOS video (`gpui::surface` / `Window::paint_surface`):**
  - GPUI natively renders externally owned **`CVPixelBuffer`** (`IOSurface`-backed NV12/BGRA) directly in its Metal `draw_surfaces` render pass via `CVMetalTextureCache` — **zero CPU readback and zero staging copies**.
  - On macOS M1, VideoToolbox (`VTDecompressionSession` directly via `objc2`/`core-video` or via `ffmpeg-next` with `videotoolbox` hwframes) outputs `CVPixelBuffer` directly!
  - *Lifetime gotcha:* The `CVPixelBuffer` and `CVMetalTexture` must stay retained until the Metal command buffer completes (GPUI's `surface` element manages this on macOS; must verify early in Milestone 0).
- **UI ergonomics & macOS polish:**
  - Native 60/120 Hz Metal rendering for launcher, **Check Link** UI, F1 live sparkline stats overlay, and status banners.
  - Community crate `gpui-component` provides standard form widgets (inputs, selects, toggles, tabs) so we don't hand-build every control.
- **GPUI risks & trade-offs to weigh against alternatives:**
  1. **API churn:** `gpui` follows Zed's rapid development cadence — pin an exact git revision / release tag in `Cargo.toml`.
  2. **Key capture on macOS:** GPUI's action/keymap layer must not intercept `Cmd` combinations when the stream view is focused; raw `NSEvent`/GPUI keydown events must map Carbon keycodes → Linux evdev codes cleanly (`Cmd` ↔ `Ctrl`, F1 local overlay toggle, no `⌘⇧M` hijacking).
  3. **Windows & Linux client parity:** GPUI's Windows backend uses DirectX 11 and Linux uses Blade/Vulkan. Verify in Milestone 0 whether `gpui::surface` supports zero-copy GPU textures on Windows (`ID3D11Texture2D` from `d3d11va` / Media Foundation) and Linux (DMA-BUF), or if Windows needs a D3D11 staging/upload path (vs. `wgpu`, which gives uniform cross-platform shader YUV→RGB rendering).
  4. **Compile times:** Large workspace dependency graph (30–60 s clean build; fast incremental).
- **UI Alternatives (for Round 2 comparison):**
  - **GPUI** (Recommended if Danny wants a sleek, unified Rust UI with native macOS `CVPixelBuffer` Metal surfaces).
  - **`winit` + `wgpu` + `egui`** (Smaller/more stable crates, easy cross-platform Linux+macOS+Windows, manual `CVMetalTextureCache` wiring for zero-copy Metal).
  - **Native Swift/SwiftUI + `MTKView` frontend over a Rust `client-core` FFI** (Most native macOS feel, zero GPUI churn, macOS-only client).

### Host & Transport Options (for Round 2 comparison)
- **Base codebase:**
  - *Option A:* Fork upstream `origin/main` (`crates/proto`, `crates/net`, `crates/host`), fix its 6 host/WAN bugs (DMA-BUF, audio isolation, `Budget`, Tailscale IPv6, auto-reconnect, clipboard), and replace `crates/client` with `client-gpui`. (Saves weeks of boilerplate on `str0m`, `ashpd`, `mTLS`+`SPAKE2`, GStreamer VAAPI.)
  - *Option B:* Clean-room workspace borrowing design/patterns from `origin/main` without upstream's git history or GPL-3.0 constraints (note: upstream v1 was GPL-2.0, upstream v2 is GPL-3.0-or-later).
- **Transport:**
  - *Option A (Recommended):* **`str0m` WebRTC** (already proven in upstream v2): gives NACK retransmissions (fixes Wi-Fi/AWDL single-burst drops without freezing for a keyframe!), TWCC/GCC BWE, DTLS, and RTCP PLI out of the box. Tune `VIDEO_REORDER_TIMEOUT` dynamically for WAN/DERP + add ICE restart / auto-reconnect.
  - *Option B:* **QUIC (`quinn` / WebTransport / Media-over-QUIC)** — clean datagrams + streams on a single UDP port, native connection migration across Wi-Fi/Tailscale flaps, but requires building NACK/BWE/PLI ourselves.
  - *Option C:* **Custom RTP + NACK + TWCC over UDP** (evolution of current Python protocol) — full control, zero WebRTC SDP/ICE complexity, most transport code to write & debug.

---

## 5. Phased Migration Strategy (Strangler / Side-by-Side)

Keep the Python fork (`stabilize`) running untouched as the daily driver until Rust passes every gate in §7:

1. **Milestone 0 — Spikes & De-Risking (~2–3 days):**
   - *Mac spike:* Minimal GPUI window decoding a live H.265 stream via VideoToolbox into `CVPixelBuffer` → `gpui::surface` at 60 fps (<5% CPU, 0 copies) + verifying Carbon→evdev key capture including `Cmd` combos.
   - *Host spike:* GStreamer `pipewiresrc` DMA-BUF → `vapostproc` → `vah265enc` inside Rust delivering steady 60.0 fps on `doggoos` with VR running + live bitrate/PLI.
   - *Transport spike:* `str0m` WebRTC over Tailscale (both Direct Wi-Fi and forced DERP) measuring NACK recovery vs. freezes.
2. **Milestone 1 — Host Core & Protocol (~1 week):**
   - Headless Rust host daemon (`--listen tailscale`, `--unattended`, systemd drop-in, portal restore token, DMA-BUF 60 fps, PipeWire default-sink watcher, isolated audio, PLI + AWDL-immune adaptive bitrate, `PROBE` link checker).
3. **Milestone 2 — GPUI Client MVP (~1–2 weeks):**
   - Launcher + Tailscale peer list + **Check Link** probe + cert/PIN pairing + zero-copy video window + non-blocking `cpal` CoreAudio player (with soft fades, device switching, mute) + F1 stats overlay + auto-reconnect + display-sleep pause.
4. **Milestone 3 — Feature Parity & Soak Testing (~3–5 days):**
   - Clipboard sync, drag-and-drop file upload, multi-monitor (if wanted), 24 h+ soak test on real Wi-Fi + Internet Tailscale.
5. **Milestone 4 — Cutover:**
   - Switch `doggoos` systemd unit and MacBook launcher to Rust binaries; archive Python fork on `v1-python` / `stabilize-python` tag.

---

## 6. Open Design Decisions — Interview Guide for the Future Session

> **Note to the future session:** Ask these in **2–3 rounds** using `ask_question` (max 4 questions per round), skipping anything Danny already settles upfront. Put the recommended choice first with "(Recommended)".

### Round 1 — Strategy, Scope & Platforms (Most Architectural Impact)
1. **Starting point:**
   - *(Recommended)* **Fork upstream Rust v2 (`origin/main`) host/net/proto crates + replace client with GPUI** — reuses working `str0m` WebRTC, mTLS/SPAKE2, `ashpd` portals, and VAAPI code; saves ~2 weeks; inherits GPL-3.0-or-later.
   - **Green-field Rust workspace (same repo, new branch)** — cleanest layout, no upstream baggage, more upfront boilerplate (~1–2 weeks extra).
   - **Separate new repository** — clean break from the Python fork's git history.
2. **Client platforms to support:**
   - *(Recommended)* **macOS + Windows first, Linux secondary** — matches your real daily-driver clients (`macbook-air` + remote Windows over Tailscale); validate both Metal (`CVPixelBuffer`) and DirectX 11 (`d3d11va`) rendering in Milestone 0.
   - **macOS first (M1 Apple Silicon), Windows + Linux secondary** — fastest path to Metal `CVPixelBuffer` zero-copy on M1; keeps Python fork for Windows until Windows Rust client catches up.
   - **macOS + Windows + Linux equally from day 1** — broadest reach, highest platform testing cost.
3. **Protocol compatibility with the Python fork:**
   - *(Recommended)* **Clean break (Rust-to-Rust only), keep Python fork installed side-by-side during migration** — lets us adopt WebRTC (`str0m`) + mTLS + NACK cleanly without legacy UDP MPEG-TS constraints.
   - **Wire-compatible with Python host/client** — lets you migrate one side first, but locks us out of WebRTC NACK/TWCC until both sides switch.
4. **Target timeline / repo placement:**
   - Build on a new branch `rust-v2` in `~/LinuxPlay` (Recommended) vs. a sibling folder/repo `~/LinuxPlay-rs`, and whether to start with Milestone 0 spikes now or write a full spec first.

### Round 2 — UI Framework, Transport & Media Pipeline
1. **Client UI framework:**
   - *(Recommended)* **GPUI (`gpui` + `gpui-component`)** — native Metal 120 Hz UI + built-in `CVPixelBuffer` zero-copy `gpui::surface`; trade-off is pinning Zed's fast-moving API.
   - **`winit` + `wgpu` + `egui`** — rock-solid crates, smaller compile, cross-platform; less native macOS feel and manual Metal texture interop.
   - **Native SwiftUI + `MTKView` frontend over Rust `client-core` FFI** — best macOS polish & lowest UI maintenance; macOS-only client.
2. **Network transport:**
   - *(Recommended)* **WebRTC (`str0m`) over Tailscale (host candidates + ICE restart + auto-reconnect)** — built-in NACK retransmits (huge win for your Mac's Wi-Fi/AWDL drops!), TWCC BWE, DTLS, PLI.
   - **WebRTC (`str0m`) + optional STUN/TURN** — works even outside Tailscale, adds NAT/relay complexity.
   - **QUIC (`quinn` datagrams + streams)** — single UDP port + seamless roaming, but we build NACK/BWE ourselves.
3. **Client video decoder integration (macOS + Windows):**
   - *(Recommended)* **FFmpeg (`ffmpeg-next` with `videotoolbox` on macOS, `d3d11va` on Windows, SW fallback on both)** — single cross-platform decode pipeline if supporting both macOS and Windows from v1; still exposes native `CVPixelBuffer` / `ID3D11Texture2D` hwframes for zero-copy rendering.
   - **Direct OS APIs (VideoToolbox `VTDecompressionSession` on macOS + Media Foundation/D3D11 on Windows) + FFmpeg SW single-GOP fallback** — lightest runtime (no bundled FFmpeg/GStreamer for HW decode), cleanest `-12909` handling, more per-OS FFI code.
   - **GStreamer (`vtdec_hw` / `d3d11h265dec`)** — matches host's media stack, but heavy runtime bundles on macOS and Windows.
4. **Host capture & audio stack:**
   - *(Recommended)* **Keep GStreamer (`pipewiresrc` DMA-BUF → `vapostproc` → `vah265enc`/`vaav1enc`) + PipeWire/PulseAudio default-sink watcher (isolated from video)** — already proven at 60 fps with VR on doggoos; add AV1 option if M1/future client supports it (note: M1 has HW H.265/H.264 decode, **no** HW AV1 decode — M3+ has AV1).
   - **Direct PipeWire + VAAPI/FFmpeg in Rust (no GStreamer)** — fewer runtime deps, much higher implementation effort.

### Round 3 — Feature Parity, UX & Security Cutlist
1. **Must-have features for v1 cutover** (multi-select):
   - Auto-reconnect + pause streaming on Mac display sleep
   - Pre-connect **Check Link** (Tailscale Direct/DERP + UDP/WebRTC bitrate recommendation)
   - Live F1 stats overlay (fps, Mbps, RTT/jitter, NACKs, PLI count, adaptive target)
   - Bi-directional clipboard sync
   - Drag-and-drop file upload
   - Multi-monitor support (multiple windows)
   - Gamepad forwarding (currently Linux-only; worth adding macOS `gilrs` controller support?)
   - Tray/menu-bar controls (Mute host audio, Switch display, Stats toggle — **zero `⌘` hotkeys that collide with host**)
2. **Auth & approval model:**
   - *(Recommended)* **Pinned certs + SPAKE2 PIN first-pair + `--unattended` default on `doggoos` (Tailscale-only bind)** — zero approval popups when connecting from your own paired Mac, still cryptographically authenticated.
   - **Require host approval popup on every connect** (upstream's default unless `--unattended`).
3. **Packaging & deployment:**
   - *(Recommended)* **Single native binaries (`linuxplay-host` under systemd on doggoos, signed/ad-hoc `.app` bundle on macOS, standalone `.exe` on Windows)** — fast launch from Spotlight/Start Menu, proper OS permissions (macOS Accessibility, Windows Firewall prompt) and sleep notifications.
   - **CLI / `./run.sh` cargo launch** — simplest during active dev.

---

## 7. Cutover Verification Gates (Before Retiring the Python Fork)

Do not replace the Python fork as daily driver until every gate passes on the real `doggoos` ↔ `macbook-air` (and Windows, if in v1 scope) links:

1. **60 fps under load:** Steady 60.0 fps capture & render at `2194x1234` with **WayVR + WiVRn active** on `doggoos` (confirms DMA-BUF zero-copy, no KWin SHM fallback).
2. **Zero-copy Mac render & low CPU:** M1 MacBook client <15% total CPU at 60 fps (`CVPixelBuffer` → Metal `gpui::surface`), 0 frame-clumping bursts on calm link.
3. **Wi-Fi/AWDL & WAN/DERP resilience:** NACK recovers small Wi-Fi bursts without freezing; unrecoverable loss recovers via PLI in ~1 RTT; simulated/real Tailscale Internet & DERP run stays smooth with adaptive bitrate + soft ceiling.
4. **Audio soak (≥2 h):** 0 permanent silence events, bounded latency (<150 ms), smooth fades on underrun/trim, clean switch when `doggoos` default sink changes (WiVRn ↔ HDMI) and when Mac headphones plug/unplug.
5. **Lifecycle resilience:** Auto-reconnects after host restart or 15 s Wi-Fi drop; pauses cleanly when Mac display sleeps and resumes on wake; `doggoos` systemd unit auto-restarts on crash and exits `0` on clean stop; portal restore token survives host restart with no dialog.
6. **Input correctness:** `Cmd` ↔ `Ctrl` works cleanly across macOS → KDE Wayland, no macOS menu shortcut eats host keys, mouse/scroll/HiDPI coordinates align accurately.
