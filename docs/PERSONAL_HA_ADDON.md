# Personal Home Assistant Add-on Setup (`ha-addon` branch)

This document explains how this fork builds and serves a personal Home Assistant
App (**Govee to MQTT (Revived-wi1k1n)**) from the `ha-addon` branch without
creating merge conflicts when syncing `main` from `upstream/main`.

---

## Branch Architecture

| Branch | Purpose | Rule |
|---|---|---|
| `main` | Clean mirror of `upstream/main` | Never commit personal add-on branding here; always fast-forward from `upstream/main`. |
| `feat/*` | Feature branches for upstream PRs | Keep free of `ha-addon` branding and personal workflow files. |
| `ha-addon` | Personal HA App deployment branch | Combines `main` + active `feat/*` branches + personal branding & CI workflow. |

Because Home Assistant natively supports `#<branch>` in custom repository URLs,
HA tracks `ha-addon` directly while `main` stays conflict-free.

---

## Files Customized on `ha-addon`

Only 4 files differ on `ha-addon` (2 new files that upstream never touches, plus
2 small metadata files):

1. **`repository.yaml`**
   - `name: Govee to MQTT (Revived-wi1k1n)`
   - `url: https://github.com/wi1k1n/govee2mqtt-revived`
   - `maintainer: wi1k1n`
2. **`addon/config.yaml`**
   - `name: "Govee to MQTT (Revived-wi1k1n)"`
   - `slug: govee2mqtt_revived_wi1k1n` — distinct slug so it installs side-by-side with the upstream app without overwriting its config.
   - `image: ghcr.io/wi1k1n/govee2mqtt-revived` — points HA Supervisor at your GHCR image instead of `fleshinachair`.
   - `version: "<upstream-date>-wi1k1n.<N>"` — bump `<N>` (or the upstream date prefix) on every push so HA detects a new update.
   - `arch: [amd64]` — matches x86_64 hosts (e.g. AK7 Pro / Intel N5105). Add `aarch64` + an ARM build step if moving to a Raspberry Pi / ARM host.
   - `panel_title: Govee (wi1k1n)` — distinguishes the ingress sidebar entry.
3. **`.github/workflows/personal-addon.yml`** *(new file — leaves upstream's `.github/workflows/build.yml` untouched)*
   - Triggers on `push` to `ha-addon` (and manual `workflow_dispatch`).
   - Reads `version` from `addon/config.yaml` and writes it to `.tag` so `build.rs` embeds it into the `govee` binary (shown in startup logs and the HA Version sensor).
   - Cross-compiles `linux/amd64` via `./scripts/build-cross.sh linux/amd64`.
   - Pushes `ghcr.io/wi1k1n/govee2mqtt-revived:standalone-<version>` from root `Dockerfile`, then builds and pushes the HA add-on image `ghcr.io/wi1k1n/govee2mqtt-revived:<version>` (and `:ha-addon-latest`) from `addon/Dockerfile` with `org.opencontainers.image.source=https://github.com/wi1k1n/govee2mqtt-revived`.
   - Does not rely on upstream's cosign identity in `addon/build.yaml`.
4. **`docs/PERSONAL_HA_ADDON.md`** *(this file — new file, zero merge conflicts)*.

---

## Setting Up From Scratch (New HA Instance or Fresh Fork)

### 1. Build & publish the GHCR image

1. Push the `ha-addon` branch to your fork:
   ```powershell
   git push -u origin ha-addon
   ```
2. On GitHub, open **Actions → Personal HA Add-on (wi1k1n)** and wait for the workflow to finish.
   - If the repository is newly forked, ensure **Settings → Actions → General → Workflow permissions** allows **Read and write permissions** (needed to push to GHCR via `GITHUB_TOKEN`).
3. **Make the GHCR package public (one-time):**
   - Go to GitHub Profile → **Packages** → **`govee2mqtt-revived`** → **Package settings** → **Change visibility → Public**.
   - Home Assistant Supervisor pulls add-on images anonymously; if the package is Private, installation will fail with an authentication error.

### 2. Install in Home Assistant

1. In Home Assistant, open **Settings → Apps → Install app (Add-on Store) → ⋮ (top right) → Repositories**.
2. Add:
   ```text
   https://github.com/wi1k1n/govee2mqtt-revived#ha-addon
   ```
3. Refresh the store and install **Govee to MQTT (Revived-wi1k1n)**.
4. Configure your add-on options (Govee API key, email/password, temperature scale, etc.).

### 3. Switching Between Upstream and Fork Apps Safely

- Only **one** Govee2MQTT instance may run at a time because both use `host_network: true` (binding UDP port `4002`) and publish to the same `gv2mqtt/#` MQTT topics.
- Before starting **Govee to MQTT (Revived-wi1k1n)**:
  1. **Stop** the upstream `Govee to MQTT (Revived)` app.
  2. Disable its **Start on boot** toggle.
  3. Start **Govee to MQTT (Revived-wi1k1n)** and enable **Start on boot**.
- Because both apps publish identical entity `unique_id`s and MQTT topics, all existing HA entities, dashboards, history, and automations carry over without reconfiguration.

---

## Routine Updates (Syncing Upstream or Merging New Features)

```powershell
# 1. Sync main cleanly from upstream (always fast-forward, zero conflicts)
git checkout main
git pull upstream main
git push origin main

# 2. Merge upstream (and/or any active feature branch) into ha-addon
git checkout ha-addon
git merge main
# Optional: git merge feat/<your-feature-branch>
```

3. **If `addon/config.yaml` conflicts on `version:`** (the only line upstream routinely bumps):
   - Adopt the new upstream date prefix and keep/increment your suffix, e.g.:
     ```yaml
     version: "2026.12.10.1200-wi1k1n.1"
     ```
   - Keep `name`, `image`, `slug`, `url`, `arch`, and `panel_title` set to your `wi1k1n` values.
4. Even if there was no merge conflict, **always bump `version:`** in `addon/config.yaml` (e.g. `-wi1k1n.1` → `-wi1k1n.2`) before pushing, otherwise Home Assistant will not see a new version to update to.
5. Commit and push:
   ```powershell
   git add addon/config.yaml
   git commit -m "chore(addon): bump personal add-on version"
   git push origin ha-addon
   ```
6. Wait for **Actions → Personal HA Add-on (wi1k1n)** to succeed, then in Home Assistant go to **Settings → Apps → Check for updates** and click **Update**.

---

## Moving Back to Upstream After a PR Merges

1. Stop **Govee to MQTT (Revived-wi1k1n)** and disable **Start on boot**.
2. Update and start the upstream **Govee to MQTT (Revived)** app (re-enable **Start on boot**).
3. All HA entities, dashboards, and automations continue working identically.
