# Decky store entry — draft

This is preparation only; it has not been published.

- **Plugin:** `decky-vaultime`
- **Display name:** Vaultime Game Mode
- **Author:** Clusters
- **Version:** `0.1.0`
- **Summary:** Start Vaultime’s headless Game Mode tracker from the Quick Access Menu or automatically on Game Mode entry, and see the playtime it counts.
- **Tags:** `vaultime`, `playtime`, `game-mode`, `steam-deck`
- **Image:** https://raw.githubusercontent.com/Clusters/decky-vaultime/refs/heads/main/assets/icon.png
- **Source:** https://github.com/Clusters/decky-vaultime
- **License:** GPL-3.0

## Origin

decky-vaultime is Clusters’ independent plugin. It is not shipped or maintained by Vaultime. Vaultime is a separate project; see https://vaultime.org/docs/.

## How the store build works

The store does **not** use a zip from this repo. `SteamDeckHomebrew/decky-plugin-database`
CI checks out this repo as a submodule and runs `decky plugin build` itself,
then uploads the result and appends the commit SHA to the version
(`0.1.0-<sha>` on PR builds). Therefore:

- No GitHub Release zip is required for listing. The release workflow
  (`.github/workflows/release.yml`) is only for testers and sideloaders.
- The submodule pins a **commit**, not a tag — no tag is required for submission.
- The version guard in the release workflow (tag == `package.json` ==
  `plugin.json`) is for the release zip only, not for the store.
- The repo is ready as-is for submission (verified 2026-12-29: clean tree,
  HEAD `bc94c0f`, both version files `0.1.0`, `pnpm-lock.yaml` at
  `lockfileVersion: '9.0'`, Python backend only — no `backend/` dir, no
  custom binary).
- Live-tested on the Deck from the **source tree** (plugin loads, status
  socket returns real Vaultime 0.9.1 data, reboot clean, pin banner/toast
  screenshotted), and a **locally built** zip (`pnpm build` +
  `scripts/package_plugin.py`) was installed and panel-verified the same
  way. Neither is the CI-built artifact: the release workflow has never
  been dispatched yet — see open tasks.

## Decisions taken

- **AI attestation:** the PR template's "Generative AI was NOT used to
  write a majority of the code" checkbox stays **unchecked** — checking it
  would be untruthful given the README's AI disclosure. The submission may
  be denied on this ground; that risk is accepted.
- **Developer testing:** done during development (Vaultime 0.9.1, Decky
  Loader 4.0.0) — satisfies the developer checkbox only.
- **Submit only after a third-party test report exists** (see open tasks).
- **Versioning:** manual bump of `version` in both `plugin.json` and
  `package.json` before a release tag; the store CI reads `package.json`.

## Open tasks

- [ ] **Third-party test report (hard gate):** get someone other than the
      maintainer to test on SteamOS Stable or Beta and leave a report.
      The PR's Testing checkbox can only be ticked from such a report.
- [ ] Decide on testing two other open plugin PRs (32 `plugin-addition` +
      16 `plugin-update` open on 2026-12-29; store holds 132 plugins).
      Optional, but improves prioritization.
- [ ] After the third-party report: fork `decky-plugin-database`, add this
      repo as a submodule under `plugins/decky-vaultime` at the release
      commit, open the PR with the `plugin_addition` template (AI checkbox
      left unchecked, all Backend answers "No", Preview checkbox removed).
- [ ] Run the release workflow once (`workflow_dispatch`) and verify the
      **CI-built** artifact installs and runs on the Deck, before handing
      it to a tester. Source-tree and locally built zip installs are
      verified; the CI-built zip is not — do not treat the three as
      equivalent.
