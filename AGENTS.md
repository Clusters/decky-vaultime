# decky-vaultime

Decky Loader plugin that lets [Vaultime](https://github.com/vaultime/vaultime)
count playtime on the Steam Deck's Game Mode — by driving Vaultime's own
headless tracker and showing what it counts in the Quick Access Menu (QAM).

## Origin

- Idea + maintainer plan: https://github.com/vaultime/vaultime/discussions/87
  (plugin by Clusters, lives in its own repo in the Decky store; Vaultime
  ships no plugin of its own).
- Repo: https://github.com/Clusters/decky-vaultime

## State of play (Dec 15, 2026)

- Vaultime 0.8.0 released Dec 14, 2026. 0.9 is NOT released yet, but its
  Game Mode support is already on Vaultime `main` (Unreleased changelog):
  `--game-mode`, gamescope in-front detection, status socket,
  `launch.json`, exit codes 10–14. `main` was being actively
  committed that day — re-check the contract before building against it.
- Contract docs (on Vaultime `main`, not yet on the website):
  `docs/site/docs/steam-deck.md` and `docs/site/docs/game-mode-plugins.md`.

## Hard rules

- The plugin drives Vaultime's tracker; it never writes or signs sessions
  itself. Vaultime signs every session with the device key — the plugin
  stays outside that trust model.
- The plugin never does its own game detection. Vaultime's process-based
  detection is the single source of truth. This also keeps Remote Play /
  streamed games from counting on both Deck and host PC: a streamed game
  has no local process on the Deck, so only the host records it.
- `plugin.json` must NOT use the `root` flag. Vaultime runs as the
  player (`deck`) account, and a root backend would start whatever
  `launch.json` names as root.

## Vaultime Game Mode contract (0.9, v1)

- Start — as a transient unit of the player's systemd user manager:

  ```sh
  systemd-run --user --unit=vaultime-game-mode --collect --wait \
    -p PartOf=graphical-session.target -p KillMode=mixed \
    --setenv=DISPLAY=:0 \
    -- "$path_from_launch_json" --game-mode
  ```

  - `<path>` + version: `~/.local/share/com.vaultime.app/launch.json`
    (written whole by every Desktop-Mode start of Vaultime 0.9+; without it,
    ask the player to open Vaultime in Desktop Mode once).
  - Decky backends drop to the player account without the root flag, but get
    no `XDG_RUNTIME_DIR` / `DBUS_SESSION_BUS_ADDRESS` — set both:
    `/run/user/<uid>` and `unix:path=/run/user/<uid>/bus`.
  - `DISPLAY` = gamescope's first Xwayland, as named in
    `$XDG_RUNTIME_DIR/gamescope-environment`. Vaultime refuses other displays.
  - Keep `APPIMAGE_EXTRACT_AND_RUN` out of the unit.
- Status — Unix socket `$XDG_RUNTIME_DIR/vaultime/game-mode.sock`, one JSON
  line in, one out: `{"v":1,"ask":"status"}` → `version`, `running`
  (title, runtime_ms, active_ms, idle_ms), `played_today_ms`,
  `played_recent_ms`, `recent_days`, `key_waits`. Requests ≤35 bytes;
  2 s timeout; read-only; show the numbers as they come.
- Stop — `systemctl --user stop vaultime-game-mode` (SIGTERM = clean quit:
  closes sessions, backs up; second SIGTERM = immediate). Vaultime also ends
  by itself once gamescope does.
- Failed starts exit 10–14 (10 no data folder, 11 db won't open, 12 no
  session bus, 13 another Vaultime runs, 14 DISPLAY not gamescope's); reason
  on stderr, kept in `journalctl --user -u vaultime-game-mode` — show it
  in the panel.

## Layout (Decky plugin)

- Frontend: React + TypeScript (`src/`), `@decky/api` + `@decky/ui`;
  QAM panel. Poll or subscribe every ~2–3 s.
- Backend: Python `main.py` (`class Plugin`) — supervises Vaultime
  (pidfile, stale-process adopt/kill on load), polls the socket, exposes
  callables + events.
- Dev tip: no Vaultime 0.9 binary needed for UI work — run a mock socket
  server answering `{"v":1,"ask":"status"}` with fixture JSON.

## Testing

- Target device: any Steam Deck running SteamOS 3.9.x.
- Prereq on the Deck: Vaultime opened once in Desktop Mode (data folder +
  launch.json), ~300 MB free for the AppImage self-copy.
- Lifecycle cases to cover: QAM open/close, game start/quit, suspend/resume,
  Desktop↔Game Mode switch, Decky restart (orphaned tracker), Remote Play
  both directions (streamed game must NOT count on the Deck), sync to other
  devices.

## Status

- Planning/setup done Dec 15, 2026. Next: confirm contract finality +
  possible test build with @schwimmbeck in discussion #87; Deck environment
  checks; plugin skeleton.
