# TrackMania Nations Forever AI Driver

Safety-first AI driver skeleton for TrackMania Nations Forever (TMNF). This is
not a Trackmania 2020 project.

Deployment correction: this repo is edited on macOS, but the bot is expected to
run on Windows. Windows is the source of truth for live integration design.
macOS support is only a local development probe.

## Backend Strategy

Backends are explicit:

- `dry_run`: cross-platform safe test backend. It simulates progress only for
  tests and local orchestration checks.
- `windows_tminterface`: primary production target for TMNF on Windows. This is
  an adapter boundary for a verified TMInterface/TMAI-style client. It does not
  invent any undocumented TMNF API.
- `windows_screen_keyboard`: Windows fallback live backend using Win32 window
  detection, Pillow screenshot capture, keyboard input injection, manual or
  semi-automated reset, and visual progress/stuck heuristics.
- `macos_probe`: optional local macOS helper using System Events and Pillow. It
  is not the production runtime path.

Default `config.yaml` remains safe:

```yaml
env:
  backend: dry_run
```

Production intent:

```yaml
runtime:
  production_os: windows
  production_primary_backend: windows_tminterface
  production_fallback_backend: windows_screen_keyboard
```

## Python Version

Target project version:

```text
Python 3.11.x
```

The current local venv was recreated with Python `3.11.15`.

Pinned dependencies:

```text
numpy==2.1.3
opencv-python==4.10.0.84
Pillow==11.0.0
PyYAML==6.0.2
```

## macOS Development Setup

macOS is for editing, unit tests, dry-run checks, and optional visual probing.

```bash
cd /Users/taku/TrackmaniaAI
/opt/homebrew/bin/python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m unittest discover -s tests
```

Optional macOS probe:

```bash
python live_backend_probe.py --save-debug-frame
```

This uses the `macos_probe` backend. It does not validate Windows runtime
control.

## Windows Runtime Setup

On the Windows TMNF machine:

```powershell
cd C:\path\to\TrackmaniaAI
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
python -m unittest discover -s tests
```

Primary backend probe:

```powershell
python windows_backend_probe.py --backend windows_tminterface
```

Expected current result until a real adapter is configured: explicit
`NotImplementedError` explaining that `adapter.module` is missing.

Fallback backend read-only probe:

```powershell
python windows_backend_probe.py --backend windows_screen_keyboard --save-debug-frame
```

Fallback backend with one safe throttle tap after TMNF is open and ready:

```powershell
python windows_backend_probe.py --backend windows_screen_keyboard --apply-action --strict
```

Reset is manual by default. Only enable reset injection after confirming the
correct Windows virtual-key code:

```powershell
python windows_backend_probe.py --backend windows_screen_keyboard --enable-reset-key --reset-virtual-key 113
```

`113` is an example virtual-key code, not a confirmed TMNF reset key.

## Live Input Verification (windows_screen_keyboard)

After TMNF is open, verify Win32 keyboard injection one control at a time. This
focuses the TMNF window, then sends short throttle/left/right/brake presses and
prints the key name, virtual-key, scan code, `SendInput` return value,
`GetLastError`, and focus state for each:

```powershell
python verify_input.py                 # auto-focus, scan-code SendInput (default)
python verify_input.py --observe       # also print a weak visual frame-delta heuristic
python verify_input.py --manual-focus 5  # don't force focus; click TMNF yourself within 5s
python verify_input.py --method keybd_event  # experimental legacy fallback path
```

`applied=True` means `SendInput` accepted the event into the focused TMNF
window; confirm the car actually responds by watching the game.

## Live Driving Loop (thin, stable-control proof only)

`live_drive_loop.py` is the thinnest continuous control loop: it sends repeated
actions at a fixed tick rate, keeps TMNF focused, captures an observation each
step, logs every tick to `logs/live_drive/*.jsonl`, and shuts down cleanly
(releasing all keys) after a duration, the global stop key (default **F12**), or
Ctrl+C. It does **no** policy learning, attempt memory, or driving optimization.

```powershell
python live_drive_loop.py --no-input --duration 4        # loop mechanics only, no driving
python live_drive_loop.py --duration 4                    # hold throttle ~4s
python live_drive_loop.py --pattern throttle_steer --duration 6  # throttle + steer pulses
python live_drive_loop.py --tick-rate 20 --duration 5     # set control tick rate
```

Notes:
- The stop key (F12) is polled via `GetAsyncKeyState`, so it works even while
  TMNF (not the console) holds the foreground.
- Per-tick PNG saving is **off** by default (it caps the tick rate); pass
  `--save-frames` to opt in. With observation on every tick, ~17 Hz is the
  practical rate on a typical host because the full-window screenshot
  (`ImageGrab`) costs ~50 ms/tick.
- Each JSONL record holds: timestamp, action, held/desired keys, focus state,
  key-event result, frame delta, and the heuristic progress/stuck signals.

## Rule-Based Safe Driver (conservative, no learning)

`rule_based_driver.py` is the thinnest rule-based controller on top of the live
loop. It is conservative and completion-oriented, **not** a fast or learned
driver. Behavior:

- drive forward at a modest cruise throttle by default;
- ease throttle (`cautious` mode) when the frame-delta / risk heuristic spikes;
- small steering corrections from a crude left/right brightness heuristic
  (opt-out with `--no-vision-steer`);
- a brief, fixed `recovery` (release throttle, brake/reverse, turn) when the
  visual stuck heuristic fires, then resume.

It reuses earlier verified pieces unchanged: the backend (window/screenshot/
focus/heuristics), `live_drive_loop.KeyHolder` + F12 stop key, and the existing
`observation_encoder` / `safety_controller` / `recovery_controller` helpers.

```powershell
python rule_based_driver.py --no-input --duration 6        # policy + logs, no driving (safe)
python rule_based_driver.py --duration 8                    # drive: cruise + vision-steer + recovery
python rule_based_driver.py --no-vision-steer --duration 8  # drive straight + recovery only
python rule_based_driver.py --steer-sign -1 --duration 8    # flip steering polarity if it turns the wrong way
python rule_based_driver.py --cruise-throttle 0.6 --duration 10
```

Honesty notes:
- The steering heuristic is **crude and not validated** to keep the car on
  track; its correct polarity is track-dependent (`--steer-sign`).
- `progress_heuristic` in the logs is a visual motion proxy, **not** real track
  progress. This script never asserts track completion.
- Logs are written per tick to `logs/rule_driver/*.jsonl`.

## Reset / Retry + Live Stuck-Recovery Verification

`reset_retry_driver.py` adds a conservative escalation state machine on top of
the rule-based driver and logs the full event chain:

```
driving (cruise/cautious/steer)
  -> stuck_detected        (robust no-progress timer: frame_delta < motion_eps for N s)
  -> recovery_entered      (reverse + turn; alternates direction each cycle)
  -> recovery_succeeded    (motion resumed)                          OR
  -> recovery_failed + reset_triggered + reset_injection            (after reset_timeout)
  -> back to driving
```

Configurable thresholds: `--no-progress-time`, `--recovery-duration`,
`--reset-timeout`, `--motion-eps`.

```powershell
# Dry run: validate the whole chain logic, no keys sent
python reset_retry_driver.py --no-input --force-stuck-after 2 --duration 9

# Live: recovery keys (reverse+turn) injected for real; reset key is SKIPPED unless confirmed
python reset_retry_driver.py --force-stuck-after 3 --duration 10

# Live with reset key actually injected (provide the verified TMNF restart key):
python reset_retry_driver.py --force-stuck-after 2 --reset-timeout 3 --confirm-reset --reset-vk 0x0D --duration 7
```

Honesty / safety:
- `--force-stuck-after T` is a **test trigger** that declares "stuck" at T
  seconds so the chain can be exercised live even when the car keeps moving.
  Forced events are labeled `(forced)` in the output; a natural stuck only
  occurs when motion is genuinely absent.
- The reset key is **UNCONFIRMED**. It is only injected with `--confirm-reset`
  (default `0x0D` = Enter); pass the real TMNF "restart" key via `--reset-vk`.
- The script reports what it **injected** and what the frame heuristics showed.
  It does **not** assert that the car un-stuck or that the race actually
  restarted — confirm that by watching the game.
- Logs: `logs/reset_retry/*.jsonl` plus a printed event chain.

## Completion-Oriented Driver + Lightweight Attempt Memory

`completion_driver.py` is the first completion-oriented controller: a
conservative, inspectable, rule-based driver (NO RL, NO learned policy) that
tries to survive a lap rather than go fast. It adds, on top of the rule-based /
reset-retry drivers:

- **steering de-bias** (running EWMA seeded from memory) to cancel the observed
  one-sided steering bias; **smaller steering cap**, **rate limiting**, and
  **hold-time decay** so it never holds a big steer too long;
- **throttle that scales down** with steering magnitude (slow into corners) and
  with high frame-delta (slow when uncertain);
- **reset/retry capped** by `--max-resets` to prevent infinite bad loops;
- **lightweight attempt memory** (`logs/completion/attempt_memory.json`): it
  records where stuck/reset events happened (by time since attempt start) and
  becomes more cautious near those moments on later attempts. Time is a *weak*
  proxy for track position — only valid if each attempt starts from the same
  place.

Run repeated attempts (memory accumulates across attempts and across runs):

```powershell
python completion_driver.py --no-input --attempts 2 --duration 10   # dry: logic + memory, no driving
python completion_driver.py --attempts 3 --duration 25               # live: 3 attempts, reset between
python completion_driver.py --attempts 1 --duration 20 --no-reset-between
python completion_driver.py --attempts 5 --duration 25 --max-resets 2  # cap resets per attempt
```

Between attempts the track is restarted with the reset key (`--reset-vk`,
default `0x0D`/Enter, confirmed live). Inspect `logs/completion/*.jsonl` (per
tick: raw vs shaped steer, debias, caution, mode, events) and
`attempt_memory.json` (per-attempt stuck/reset events, steer bias, failure
reason).

Honesty: this never claims a lap was completed. There is **no verified progress
or position signal** (only a frame-delta motion proxy), so it cannot measure
lap progress; each attempt logs a `failure_reason` and the standing limitation.

## Config Examples

macOS local helper:

```bash
configs/macos_probe.yaml
```

Windows primary TMInterface/TMAI boundary:

```bash
configs/windows_tminterface.yaml
```

Windows fallback screen/keyboard backend:

```bash
configs/windows_screen_keyboard.yaml
```

The main `config.yaml` includes all three backend sections under
`env.backends`.

## TMInterface Adapter Boundary

`windows_tminterface` expects a project-local adapter module configured like:

```yaml
env:
  backend: windows_tminterface
  backends:
    windows_tminterface:
      adapter:
        module: your_adapter_module
        class_name: YourAdapterClass
```

The adapter must implement this repo's contract:

- `connect()`
- `get_observation()` or `capture_observation()`
- `apply_action(action)` or `send_action(action)`
- `reset_attempt(attempt)`
- `detect_progress()` or `infer_progress()`
- optional `detect_stuck()`

This is the boundary between this repo and a verified TMNF
TMInterface/TMAI-style implementation. It is not a claim about any external
package API.

## File-By-File Simulation Audit

- `env_wrapper.py`
  - `DryRunBackend`: simulated, cross-platform test backend.
  - `WindowsTMInterfaceBackend`: primary Windows adapter boundary; unverified
    until an adapter is provided and tested on Windows.
  - `WindowsScreenKeyboardBackend`: practical Windows fallback; unverified
    until tested against a real TMNF window.
  - `MacOSProbeBackend`: local macOS probe only.
- `live_backend_probe.py`: macOS helper only.
- `windows_backend_probe.py`: Windows runtime verification helper.
- `observation_encoder.py`: heuristic feature derivation.
- `policy_model.py`: heuristic policy only; no training expansion in this phase.
- `memory_mapper.py`: real JSON persistence; observation quality depends on the
  backend.
- `safety_controller.py`: heuristic action adjustment.
- `recovery_controller.py`: heuristic recovery action generation.
- `attempt_manager.py`: orchestration layer; defaults remain `dry_run`.
- `train_generalist.py`: artifact-writing stub, not real training.
- `evaluate_unseen_track.py`: CLI wrapper around `AttemptManager`.
- `watchdog_runner.py`: heartbeat file writer.

## Current Limitations

- TODO: verify or implement a real TMNF TMInterface/TMAI adapter on Windows.
- TODO: run `windows_screen_keyboard` against an actual TMNF window.
- TODO: confirm Windows keyboard/reset behavior before enabling automated reset.
- TODO: replace visual progress heuristics with checkpoint/OCR or verified
  telemetry.
- TODO: add gamepad injection only after choosing and testing a Windows virtual
  gamepad stack.
