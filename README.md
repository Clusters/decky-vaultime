# decky-vaultime

**decky-vaultime is an independent Decky Loader plugin, not an official Vaultime plugin.** It lets you start [Vaultime](https://github.com/vaultime/vaultime)’s own headless Game Mode tracker on a Steam Deck and see what it counts in the Quick Access Menu (QAM).

Vaultime does the counting. This plugin only starts and stops the tracker named by Vaultime’s `launch.json` and displays Vaultime’s status; it does not detect games, write or sign sessions, configure Vaultime, or run with the `root` flag.

![Vaultime QAM panel showing tracking state, game tracking, playtime, and versions](assets/qam-screenshot.png)

## Requirements

- Steam Deck with SteamOS 3.9.x and Decky Loader.
- Vaultime 0.9.1 or newer. This release was tested with **Decky Loader 4.0.0** and **Vaultime 0.9.1**.
- Vaultime must be opened once after installation in **Desktop Mode** before Game Mode tracking can start.

## Setup

1. Download `Vaultime.AppImage` from [vaultime.org](https://vaultime.org/#download), keep it in your home folder, and make it executable:
   ```bash
   chmod +x ~/Vaultime.AppImage
   ```
2. Open Vaultime once in **Desktop Mode**. This creates its data folder and `launch.json`.
3. In Vaultime’s library, **add your games or enable auto-add**. Otherwise Vaultime may see a game process but count nothing because the game is not in its library.
4. Install this plugin and open **QAM → Decky Loader → Vaultime**. Press **Start** manually, or enable **Autostart on Game Mode** to start Vaultime whenever Game Mode opens.

The plugin never downloads or updates Vaultime. It starts only the program named by `launch.json`.

## Using the panel

The QAM (Quick-Access-Menu) panel shows the tracker state, running games, and playtime reported by Vaultime, including today’s and recent playtime. **Start** and **Stop** control the headless tracker. **Autostart on Game Mode** is a plugin preference, not a Vaultime setting; it is off by default. After a manual **Stop**, autostart stays paused for that Game Mode session and resumes with the next one.

If an automatic start fails or Vaultime exits abnormally, the plugin shows a Decky/Steam notification even when the QAM is closed. If another tracker is still quitting, the plugin makes one delayed retry before reporting a repeated failure. Normal stops, Desktop Mode switches, and Vaultime’s “already counting” state do not produce crash notifications. Details remain in `journalctl --user -u vaultime-game-mode`.

### After updating Vaultime

The plugin records a hash of the Vaultime program it starts the first time. If the program changes afterwards — for example after you update or install a new Vaultime in Desktop Mode — starting is paused until you confirm it: the panel shows **“Vaultime (version)”** with a **Confirm — Vaultime (version)** button, and autostart shows an **Action needed** toast instead of starting. Confirming records the new program as expected, and counting resumes. If you did *not* update Vaultime, don’t confirm — check what changed instead.

![QAM banner prompting to confirm an updated Vaultime](assets/qam-update.png)

If `key_waits` is shown, play is counted but sharing waits for the Desktop Mode keyring to settle. Vaultime’s settings and detection UI remain in Desktop Mode.

### Remote Play

A game streamed to the Deck has no local process there, so **the Deck counts nothing**; the host PC records it. When streaming from the Deck to another PC, the Deck counts its local session and the receiving PC should not double-count it.

## Troubleshooting

- If setup is incomplete, follow the panel’s checklist. Exit codes **10–15** are explained in the panel; the detailed reason is in:
  ```bash
  journalctl --user -u vaultime-game-mode
  ```
- An autostart failure toast means Vaultime did not start during that Game Mode session. Check the setup checklist and the journal above; enabling autostart does not bypass Vaultime’s Desktop Mode setup requirement.
- An **“Action needed — Vaultime was updated”** toast (or the panel’s Vaultime banner) means the Vaultime program changed since it was last confirmed. Confirm it in the panel only if you updated or installed Vaultime in Desktop Mode; otherwise investigate what changed.
- A stale `game-mode.sock` file can remain after the tracker exits. It is harmless; the client retries the connection. Socket timeouts alone are not treated as crashes.
- A disk-space warning does not block starting the tracker. It means Vaultime may run from its mount with weaker quit guarantees.
- A newly installed game may not be counted in Game Mode until Vaultime’s library picks it up. Game Mode does not rescan the library on install (verified with a fresh install: the game stayed uncounted after a tracker restart). Open Vaultime in **Desktop Mode** and add the game or enable auto-add, as in Setup step 3.
- Game Mode and Desktop Mode share Vaultime’s data folder and persistent state. Settings remain in Desktop Mode.

## Development

```bash
corepack pnpm@9.15.9 install
corepack pnpm@9.15.9 build
```

The Python checks can be run individually, for example:

```bash
python3 dev/test_state_hub.py
python3 dev/test_supervisor.py
python3 dev/test_launchjson.py
python3 dev/test_preflight.py
python3 dev/test_status_client.py
python3 dev/test_orphan_guard.py
python3 dev/test_plugin_state.py
python3 dev/test_autostart.py
python3 dev/test_notifications.py
python3 dev/mock_smoke.py
node dev/test_format.mjs
node dev/test_faults.mjs
```

## Packaging

Build a store-ready archive with:

```bash
python3 scripts/package_plugin.py
```

The script uses an explicit allowlist and fails if a root-level Python module is omitted. It includes `plugin.json`, `package.json` (`"type": "module"`), `dist/`, **all eight backend modules**, `README.md`, `LICENSE`, and the icon. Do not hand-package only `plugin.json`, `dist/`, and `main.py`: the backend’s sibling imports and Decky 4’s module-loading metadata are required.

See [STORE.md](STORE.md) for the draft store listing. Publishing, tagging, and the store pull request are maintainer actions and are not performed by the packaging script.

## Links

- [Vaultime: Steam Deck Game Mode](https://vaultime.org/docs/steam-deck/)
- [Vaultime: Game Mode for plugin authors](https://vaultime.org/docs/game-mode-plugins/)
- [Origin discussion #87](https://github.com/vaultime/vaultime/discussions/87)
- [Source repository](https://github.com/Clusters/decky-vaultime)

## AI Disclosure

This plugin was created with the assistance of small, local, self-hosted AI models,
running on the maintainer's own hardware. The energy consumed was offset,
in an ethical effort, by photovoltaic power installed on-site.

License: [GPL-3.0](LICENSE).
