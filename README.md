# battle-brothers-modpacks

Battle Brothers modpacks and tooling to keep them up to date.

## Quick Start

Using this modpack system takes 3 steps:

1. **Write (or edit) your mod list `.txt` file** — list each mod on its own line as `<mod_name> <url> [glob_pattern]` (see [hardened.txt](hardened.txt) for an example).
2. **Run [update_mods.py](update_mods.py)** — downloads/updates the latest mod archives into a modpack folder:
   ```bash
   ./update_mods.py hardened-autogen hardened.txt
   ```
3. **Run [install.sh](install.sh)** — auto-detects your Battle Brothers `data/` directory from Steam and installs the modpack:
   ```bash
   ./install.sh hardened-autogen
   ```

## Updating Mods (`update_mods.py`)

[update_mods.py](update_mods.py) downloads the latest versions of mods from GitHub releases and Nexus Mods into a target directory (e.g. `hardened-autogen/`), skips mods that are already up to date, and automatically removes superseded old archives when a mod updates. For GitHub repositories without release assets (or `/tree/<branch>/<subdir>` URLs pointing into a monorepo), it checks the latest commit via `git ls-remote`, shallow-clones the repo when updated, and packages the mod directory into a `.zip` automatically.

### Getting a Nexus Mods API Key

A personal API key is required for any `nexusmods.com` links:

1. Log in to [Nexus Mods](https://www.nexusmods.com/).
2. Open **Account Settings → API Keys**: https://www.nexusmods.com/users/myaccount?tab=api
3. Scroll to the bottom to the **Personal API Key** section, click **Request an API Key** (if you don't already have one), and copy the key.
4. Export it in your shell (or pass `--nexus-api-key` when running the script):
   ```bash
   export NEXUS_API_KEY="your-api-key-here"
   ```

> **Free vs. Premium Nexus Mods accounts:** Nexus Mods only allows direct API file downloads for **Premium** accounts. With a **Free** account, `update_mods.py` still checks versions and skips up-to-date mods, then prints direct download page links for any outdated Nexus Mods entries (add `--open-browser` to open them automatically).

### Optional: GitHub Token

GitHub links work without authentication, though GitHub limits unauthenticated API requests to 60/hour. To raise the limit, export `GITHUB_TOKEN` (or `GH_TOKEN`), or pass `--github-token`:

```bash
export GITHUB_TOKEN="$(gh auth token)"
```

### Running the Script

```bash
# Preview which mods would be downloaded or updated without changing any files
./update_mods.py hardened-autogen hardened.txt --dry-run

# Download/update all mods listed in hardened.txt into hardened-autogen/
./update_mods.py hardened-autogen hardened.txt

# Open manual download pages automatically for outdated Nexus mods (free accounts)
./update_mods.py hardened-autogen hardened.txt --open-browser

# Download a single mod directly without a list file
./update_mods.py hardened-autogen --url https://github.com/MSUTeam/MSU
```

Useful flags:
- `--dry-run` — Check for updates without downloading or deleting anything.
- `--open-browser` — Open Nexus Mods download pages in your browser if direct API download is unavailable.
- `--include-prereleases` — Consider GitHub pre-releases even when a stable release exists.
- `--keep-old` — Keep previous archive versions instead of deleting them on upgrade.
- `--force` — Re-download mods even if the latest version is already present.
- `--help` — Show all options.

### Mod List File Format

Keep mod list files (like [hardened.txt](hardened.txt)) outside the mod directory so [install.sh](install.sh) doesn't copy them into Battle Brothers' `data/` folder.

Each non-blank, non-comment line uses the format:

```txt
# <mod_name> <url> [glob_pattern]
msu                      https://github.com/MSUTeam/MSU
off_plus_reforged_patch  https://github.com/jcsato/bbros_mod_patches  off_plus_reforged_patch*.zip
stdlib                   https://www.nexusmods.com/battlebrothers/mods/676
```

- The first word (`<mod_name>`) is ignored by the script and is just for readability (use underscores instead of spaces).
- An optional `glob_pattern` after the URL picks specific archive(s) when a GitHub release or Nexus Mods page has multiple files (or when a GitHub repo hosts multiple patches across separate releases).
- Version state is stored in a hidden `.mod-updater.json` inside the target directory.

## Installing to Battle Brothers

```bash
# Auto-detects Battle Brothers via Steam's libraryfolders.vdf (defaults to hardened-autogen/)
./install.sh

# Or specify a different modpack folder and/or override the install path
BBROS_INSTALL_DIR="/path/to/Battle Brothers/data" ./install.sh base-reforged
```
