# decky-vaultime

Decky Loader plugin that lets [Vaultime](https://github.com/vaultime/vaultime)
count playtime on the Steam Deck's Game Mode — by driving Vaultime's own
headless tracker and showing what it counts in the Quick Access Menu (QAM).

- Origin: https://github.com/vaultime/vaultime/discussions/87 (plugin by
  Clusters, lives in its own repo in the Decky store; Vaultime ships no
  plugin of its own).
- Repo: https://github.com/Clusters/decky-vaultime
- Contract docs (live on the website):
  https://vaultime.org/docs/steam-deck/ and
  https://vaultime.org/docs/game-mode-plugins/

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
- The plugin only starts what `launch.json` names; it never bundles or
  updates Vaultime, and it has no configuration surface for Vaultime — the
  status socket is read-only, and settings stay in Desktop Mode.
- A changed binary named by `launch.json` (hash pin, `launchpin.py`) must
  not start silently — autostart and manual starts refuse until the user
  confirms the change in the QAM. First start pins the hash.

## Vaultime Game Mode contract

The contract lives outside this file — do not duplicate its details here:

- Plugin-author docs (the whole contract, per Vaultime):
  https://vaultime.org/docs/game-mode-plugins/
- Verified contract details, hard-rule rationale, Decky precedents and
  open environment checks are kept in private notes, not in this public
  repo — see `AGENTS.local.md` for the local pointers.

## Layout (Decky plugin)

- Frontend: React + TypeScript (`src/`), `@decky/api` + `@decky/ui`;
  QAM panel. Poll or subscribe every ~2–3 s.
- Backend: Python `main.py` (`class Plugin`) — supervises Vaultime
  (pidfile, stale-process adopt/kill on load), polls the socket, exposes
  callables + events.
- Packaging: `python3 scripts/package_plugin.py` builds the store-ready
  zip from an explicit allowlist; the Decky store CI builds from source,
  so the zip is only for testers/sideloaders. See `STORE.md`.
- Dev tip: no Vaultime binary needed for UI work — run a mock socket
  server answering `{"v":1,"ask":"status"}` with fixture JSON.

## Testing

- Target device: any Steam Deck running SteamOS 3.9.x.
- The plugin must install and run WITHOUT Vaultime deployed (the panel then
  shows the setup steps); for counting, the player opens Vaultime once in
  Desktop Mode (data folder + `launch.json`). Preflight disk check:
  data-folder filesystem free ≥ AppImage size + 500 MB spare — a too-full
  disk only degrades to running from the mount (warn, don't block).
- Lifecycle cases to cover: QAM open/close, game start/quit, suspend/resume,
  Desktop↔Game Mode switch, Decky restart (orphaned tracker), Remote Play
  both directions (streamed game must NOT count on the Deck), sync to other
  devices.
- Run the suite with `pnpm test` (Python tests in `dev/`, Node tests in
  `dev/*.mjs`); the release workflow runs the same suite.
