# decky-vaultime

**decky-vaultime is an independent Decky Loader plugin, not an official Vaultime plugin.** It lets you start [Vaultime](https://github.com/vaultime/vaultime)’s own headless Game Mode tracker on a Steam Deck and see what it counts in the Quick Access Menu (QAM).

Vaultime does the counting. This plugin only starts and stops the tracker named by Vaultime’s `launch.json` and displays Vaultime’s status; it does not detect games, write or sign sessions, configure Vaultime, or run with the `root` flag.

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
4. Install this plugin, open **QAM → Decky Loader → Vaultime**, and press **Start**.

The plugin never downloads or updates Vaultime. It starts only the program named by `launch.json`.

## Using the panel

The QAM (Quick-Access-Menu) panel shows the tracker state, running games, and playtime reported by Vaultime, including today’s and recent playtime. **Start** and **Stop** control the headless tracker.

![Vaultime QAM panel showing tracking state, game tracking, playtime, and versions](assets/qam-screenshot.png)

If `key_waits` is shown, play is counted but sharing waits for the Desktop Mode keyring to settle. Vaultime’s settings and detection UI remain in Desktop Mode.

### Remote Play

A game streamed to the Deck has no local process there, so **the Deck counts nothing**; the host PC records it. When streaming from the Deck to another PC, the Deck counts its local session and the receiving PC should not double-count it.

## Troubleshooting

- If setup is incomplete, follow the panel’s checklist. Exit codes **10–15** are explained in the panel; the detailed reason is in:
  ```bash
  journalctl --user -u vaultime-game-mode
  ```
- A stale `game-mode.sock` file can remain after the tracker exits. It is harmless; the client retries the connection.
- A disk-space warning does not block starting the tracker. It means Vaultime may run from its mount with weaker quit guarantees.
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
python3 dev/mock_smoke.py
node dev/test_format.mjs
node dev/test_faults.mjs
```

## Packaging

Build a store-ready archive with:

```bash
python3 scripts/package_plugin.py
```

The script uses an explicit allowlist and fails if a root-level Python module is omitted. It includes `plugin.json`, `package.json` (`"type": "module"`), `dist/`, **all six backend modules**, `README.md`, `LICENSE`, and the icon. Do not hand-package only `plugin.json`, `dist/`, and `main.py`: the backend’s sibling imports and Decky 4’s module-loading metadata are required.

See [STORE.md](STORE.md) for the draft store listing. Publishing, tagging, and the store pull request are maintainer actions and are not performed by the packaging script.

## Links

- [Vaultime: Steam Deck Game Mode](https://vaultime.org/docs/steam-deck/)
- [Vaultime: Game Mode for plugin authors](https://vaultime.org/docs/game-mode-plugins/)
- [Origin discussion #87](https://github.com/vaultime/vaultime/discussions/87)
- [Source repository](https://github.com/Clusters/decky-vaultime)

License: [GPL-3.0](LICENSE).
