# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

# Project: IronScout

A search-and-rescue rover system made of two programs that run on different machines:

- **Laptop server** (`app.py` + `server/`): Flask + Flask-SocketIO web UI, SQLite, YOLO inference, MP4 recording. Python 3.14 on Windows in this environment.
- **Raspberry Pi rover** (`rover/`): motors, sensors, camera, MJPEG server, Socket.IO client. The whole `rover/` folder is copied to the Pi as-is.

The two have **separate dependency files**: `requirements.txt` (laptop, with ultralytics) and `rover/requirements-rover.txt` (Pi, no ultralytics/torch). YOLO runs on the laptop, never the Pi. Version pins carry inline reasons. Don't drop `simple-websocket`: without it the server silently serves long-polling only, and the rover (which connects WebSocket-only) never delivers telemetry.

## Commands

```bash
# Laptop server. Only `python app.py` works: threads, YOLO, discovery and the
# active-mission resync start in its __main__ block. `flask run`/gunicorn will not.
pip install -r requirements.txt
python app.py                      # serves on 0.0.0.0:5000

# Reset DB to demo data (DESTRUCTIVE; backs up to database/ironscout.db.bak-<time> first)
python init_db.py [--yes]

# Rover unit tests: run FROM rover/ (modules import each other as top-level).
# Run on any machine: fake RPi.GPIO and smbus2 are injected.
# rover/pytest.ini limits collection to test_*.py (rover_motor_test.py is a bench script, not a test).
cd rover
pytest                                                    # or: python -m unittest test_motor_deadman test_range_limit -v
pytest test_motor_deadman.py::MotorDeadmanTests::<test_name>   # single test

# On the Pi only
python3 rover_controller.py        # rover entry point
python3 rover_motor_test.py        # bench bring-up (chassis on blocks); prints config values to edit in by hand

# Offline ML pipeline (laptop/Colab)
python tools/coco_to_parts.py ...  ->  python tools/split_dataset.py --src ... --dst ...  ->  python tools/train.py
```

There is no linter, formatter, or test suite for the server side.

## Architecture

### Laptop server
- `app.py` holds the shared state and helpers: `get_db()`, auth decorators, `socket_roles`, `_active_mission_id`, the telemetry DB connection and its lock. It then calls `register_routes(sys.modules[__name__])` and `register_socket_handlers(...)`. `server/web_routes.py` and `server/socket_handlers.py` reach all shared state through that `main` module object (`main.get_db`, `main.socketio`, ...), not through imports. Add new shared state to `app.py` and access it as `main.X`.
- `server/` is added to `sys.path`, so server modules import each other as top-level (`import camera`), not `server.camera`.
- Frame pipeline: `camera.py` (one MJPEG connection to the rover on :8000) → `camera.latest_frame` → `yolo.py` annotates into `camera.annotated_frame` → `/annotated_feed`. `recorder.py` reads the same buffer to write `rover_recordings/mission_<id>_*.mp4`, plus a JSON sidecar holding the first frame's wall-clock time. Reports align detections to video using that time.
- **Mission state** lives in memory (`_active_mission_id`) and is re-derived from the DB at startup (`_resync_active_mission_on_startup`). Motion commands and detection logging are dropped when no mission is active.
- **Socket.IO auth**: the role (`operator` = logged-in Flask session, `rover` = presented `ROVER_AUTH_TOKEN`) is fixed at `connect` and stored by `request.sid`. Every handler re-checks the role. Rooms (`rover_room`, `browser_room`) are for routing only, never for authorization.
- **Driving control** (`socket_handlers.py`): one operator socket holds control at a time and takes it automatically on its first motion command. E-STOP latches, so nobody regains control automatically; someone must deliberately take control again.
- DB: SQLite in WAL mode. `PRAGMA foreign_keys=ON` must be set on every connection (`get_db()` already does this). Telemetry (~30/s) uses a single persistent connection; callers must hold `telemetry_db_lock`. The schema lives in `app.py:init_db()`, and `init_db.py` has a separate copy plus demo data.
- Web security already in place, keep it intact: an Origin-header check on all writes, SameSite=Lax cookies, `X-Frame-Options: DENY`, and same-origin Socket.IO (no `cors_allowed_origins`). `/api/*` routes return JSON 401/403, never redirects.
- Frontend: Jinja templates in `templates/` with page JS written inline in each template. `static/main.js` holds only shared UI code (theme, sidebar, modals).

### Rover (Pi)
- `rover_config.py` is the dependency-free hub: constants, pin map, and the **mutable shared state** used by every thread (`cfg.running`, `cfg.MISSION_ID`, `cfg.current_command`, `cfg.obstacle_blocked`, `cfg.network_blocked`, ...). It must not import other rover modules.
- `rover_controller.py` starts daemon threads in a fixed order: the motor watchdog first (so the deadman is armed before any command can arrive), then discovery before websocket.
- **Motor safety is layered**. Preserve every layer:
  1. Deadman `motor_watchdog_thread`: stops the motors when no motion command arrives within `COMMAND_TIMEOUT` (0.5s), and retries a failed I2C STOP until it succeeds. It must never exit.
  2. `execute_command` holds an RLock and treats unknown commands as STOP. On an I2C failure it sets `current_command='FAULT'`, never 'STOP'.
  3. `on_command` (rover_network) refuses forward commands while `obstacle_blocked` (ultrasonic) or `network_blocked` (Wi-Fi range lock, with hysteresis thresholds in config) is set. Reverse and turns still work.
- Motor driver: Hiwonder 4-ch board over I2C at 0x34 (`rover_motor_driver.py`), which replaced an L298N. `rover_hardware.py` keeps the old `set_motors`/`set_speed`/`execute_command` contract. If a track turns the wrong way, fix it with `MOTOR_INVERT_*`/`MOTOR_SWAP_SIDES` in config, not by editing the command table, which the tests pin.
- All hardware access degrades gracefully when `RPi.GPIO`/`smbus2`/`picamera2` are missing, which is what lets the tests run on Windows.

### Rover ↔ server link
- Discovery: UDP broadcasts on port 5005. Both the beacon and the reply are HMAC-signed with the shared rover token, and the reply signs the rover's nonce to block replays. Protocol constants must match between `rover_config.py` and `server/discovery.py`.
- Shared secret: `rover/.rover_token` is generated by `app.py` on first run and travels to the Pi with the `rover/` folder. `IRONSCOUT_ROVER_TOKEN` overrides it on both sides. Other env overrides: `ROVER_STREAM_URL` (laptop), `IRONSCOUT_SERVER`, `IRONSCOUT_MOTOR_MODE`, `WIFI_INTERFACE` (Pi).
- Flow: rover → `telemetry` and `network_status` events. Server → `rover_command`, `servo_update`, `camera_command`, `mission_ended`. Video travels separately over HTTP MJPEG.

### ML model (in transition)
`best.pt` at the repo root is loaded by `server/yolo.py`, which currently treats class 0 as `person`. A 5-class body-part model (torso/arm/leg/hand/foot, no person class) is being built: see `tools/parts.yaml` and `LABELING_RULES.md`. In that model, "person" is supposed to be inferred by `server/part_grouping.py`, which is **still empty**, and the class order in `parts.yaml` must match its `PART_NAMES`. Labels must follow `LABELING_RULES.md`: part boxes cut at the joints, never overlapping, no whole-body boxes.

## Conventions
- Comments explain *why*, often recording the bug a line fixes. Keep and match that style; don't strip these comments as noise.
- Log lines use bracketed tags: `[APP]`, `[DB]`, `[AUTH]`, `[YOLO]`, `[NET]`, `[SAFETY]`, `[WS]`.
- Resolve file paths from `__file__`, never from the CWD (several past bugs came from CWD-relative paths).

---

# General guidelines

Behavioral guidelines to reduce common LLM coding mistakes. Merge with project-specific instructions as needed.

**Tradeoff:** These guidelines bias toward caution over speed. For trivial tasks, use judgment.

## 1. Think Before Coding

**Don't assume. Don't hide confusion. Surface tradeoffs.**

Before implementing:
- State your assumptions explicitly. If uncertain, ask.
- If multiple interpretations exist, present them - don't pick silently.
- If a simpler approach exists, say so. Push back when warranted.
- If something is unclear, stop. Name what's confusing. Ask.

## 2. Simplicity First

**Minimum code that solves the problem. Nothing speculative.**

- No features beyond what was asked.
- No abstractions for single-use code.
- No "flexibility" or "configurability" that wasn't requested.
- No error handling for impossible scenarios.
- If you write 200 lines and it could be 50, rewrite it.

Ask yourself: "Would a senior engineer say this is overcomplicated?" If yes, simplify.

## 3. Surgical Changes

**Touch only what you must. Clean up only your own mess.**

When editing existing code:
- Don't "improve" adjacent code, comments, or formatting.
- Don't refactor things that aren't broken.
- Match existing style, even if you'd do it differently.
- If you notice unrelated dead code, mention it - don't delete it.

When your changes create orphans:
- Remove imports/variables/functions that YOUR changes made unused.
- Don't remove pre-existing dead code unless asked.

The test: Every changed line should trace directly to the user's request.

## 4. Goal-Driven Execution

**Define success criteria. Loop until verified.**

Transform tasks into verifiable goals:
- "Add validation" → "Write tests for invalid inputs, then make them pass"
- "Fix the bug" → "Write a test that reproduces it, then make it pass"
- "Refactor X" → "Ensure tests pass before and after"

For multi-step tasks, state a brief plan:
```
1. [Step] → verify: [check]
2. [Step] → verify: [check]
3. [Step] → verify: [check]
```

Strong success criteria let you loop independently. Weak criteria ("make it work") require constant clarification.

---

**These guidelines are working if:** fewer unnecessary changes in diffs, fewer rewrites due to overcomplication, and clarifying questions come before implementation rather than after mistakes.

## IronScout
- This code controls a real rover. Never weaken the motor deadman/watchdog.
- Run `pytest` and show the result before saying a task is done.
- Keep answers short and in plain language.
