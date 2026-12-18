#!/bin/zsh
set -euo pipefail

SCRIPT_DIR="${0:A:h}"
MODPACK_INPUT="${1:-hardened-autogen}"

if [[ "$MODPACK_INPUT" = /* ]]; then
    MODPACK_DIR="$MODPACK_INPUT"
else
    MODPACK_DIR="${SCRIPT_DIR}/${MODPACK_INPUT}"
fi

if [[ ! -d "$MODPACK_DIR" ]]; then
    print -u2 "Error: modpack directory not found: $MODPACK_DIR"
    exit 1
fi

find_bbros_data_dir() {
    # Allow explicit override via BBROS_INSTALL_DIR environment variable
    if [[ -n "${BBROS_INSTALL_DIR:-}" ]]; then
        if [[ -d "$BBROS_INSTALL_DIR" ]]; then
            print -r -- "${BBROS_INSTALL_DIR%/}/"
            return 0
        fi
        print -u2 "Error: BBROS_INSTALL_DIR does not exist: $BBROS_INSTALL_DIR"
        return 1
    fi

    local -a steam_roots=(
        "$HOME/.steam/root"
        "$HOME/.steam/steam"
        "$HOME/.local/share/Steam"
        "$HOME/.steam/debian-installation"
        "$HOME/.var/app/com.valvesoftware.Steam/.local/share/Steam"
    )

    local root vdf lib data_dir
    for root in "${steam_roots[@]}"; do
        vdf="${root}/steamapps/libraryfolders.vdf"
        if [[ -f "$vdf" ]]; then
            while IFS= read -r lib; do
                [[ -n "$lib" ]] || continue
                # Unescape backslashes if any (e.g. \\ -> \)
                lib="${lib//\\\\/\\}"
                data_dir="${lib%/}/steamapps/common/Battle Brothers/data/"
                if [[ -d "$data_dir" ]]; then
                    print -r -- "$data_dir"
                    return 0
                fi
            done < <(sed -n 's/^[[:space:]]*"path"[[:space:]]*"\([^"]*\)".*/\1/p' "$vdf")
        fi

        # Fallback: check the Steam root directly even if libraryfolders.vdf is missing/old
        data_dir="${root%/}/steamapps/common/Battle Brothers/data/"
        if [[ -d "$data_dir" ]]; then
            print -r -- "$data_dir"
            return 0
        fi
    done

    return 1
}

BBROS_INSTALL_DIR="$(find_bbros_data_dir)" || {
    print -u2 "Error: Could not auto-detect Battle Brothers data directory from Steam libraries."
    print -u2 "Set BBROS_INSTALL_DIR=/path/to/Battle Brothers/data and re-run."
    exit 1
}

print -r -- "Installing from: $MODPACK_DIR"
print -r -- "Installing to:   $BBROS_INSTALL_DIR"

typeset -a mod_zips=( "${MODPACK_DIR}"/*.zip(N) )
if (( ${#mod_zips} == 0 )); then
    print -u2 "Error: No .zip files found in $MODPACK_DIR"
    exit 1
fi

rm -f -- "${BBROS_INSTALL_DIR}"*.zip(N)
cp -- "${mod_zips[@]}" "$BBROS_INSTALL_DIR"

mkdir -p -- "${BBROS_INSTALL_DIR}gfx"
rm -rf -- "${BBROS_INSTALL_DIR}"gfx/*(N)
typeset -a font_zips=( "${MODPACK_DIR}"/BBLargeFontMOD*.zip(N) )
if (( ${#font_zips} > 0 )); then
    unzip -o -q -- "${font_zips[1]}" -d "${BBROS_INSTALL_DIR}gfx/"
fi

typeset -a music_zips=( "${SCRIPT_DIR}"/mod_MoreMusic*.zip(N) )
if (( ${#music_zips} > 0 )); then
    cp -- "${music_zips[@]}" "$BBROS_INSTALL_DIR"
fi

print -r -- "Installed ${#mod_zips} mod archives."
