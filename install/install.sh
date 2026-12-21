#!/bin/sh
set -eu

DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
BIN_HOME="${XDG_BIN_HOME:-$HOME/.local/bin}"
VENV="$DATA_HOME/promptdeck/venv"
PACKAGE="${PROMPTDECK_PACKAGE:-promptdeck-qt}"
CLI_PATH="$VENV/bin/promptdeck"
TMP_BIN=""

cleanup() {
    if [ -n "$TMP_BIN" ]; then
        rm -f "$TMP_BIN"
    fi
}
trap cleanup EXIT

find_cxx() {
    for compiler in c++ g++ clang++; do
        if command -v "$compiler" >/dev/null 2>&1; then
            printf '%s\n' "$compiler"
            return 0
        fi
    done
    return 1
}

safe_cli_path() {
    case "$1" in
        /*) ;;
        *) return 1 ;;
    esac
    case "$1" in
        *\"*|*\\*|*'
'*) return 1 ;;
    esac
    return 0
}

install_launcher() {
    cxx="$(find_cxx || true)"
    if [ -z "$cxx" ]; then
        printf 'No C++ compiler found; using Python launcher.\n' >&2
        ln -sf "$CLI_PATH" "$BIN_HOME/promptdeck"
        return 0
    fi

    if ! safe_cli_path "$CLI_PATH"; then
        printf 'Unsupported CLI path; using Python launcher.\n' >&2
        ln -sf "$CLI_PATH" "$BIN_HOME/promptdeck"
        return 0
    fi

    launcher_src="$("$VENV/bin/python" -c 'import importlib.resources as r; p = r.files("promptdeck").joinpath("launcher.cpp"); print(p if p.is_file() else "")' || true)"
    if [ -z "$launcher_src" ] || [ ! -f "$launcher_src" ]; then
        printf 'Launcher source not found; using Python launcher.\n' >&2
        ln -sf "$CLI_PATH" "$BIN_HOME/promptdeck"
        return 0
    fi

    if ! TMP_BIN="$(mktemp "$BIN_HOME/.promptdeck.XXXXXX")"; then
        printf 'Could not create temporary launcher file; using Python launcher.\n' >&2
        ln -sf "$CLI_PATH" "$BIN_HOME/promptdeck"
        return 0
    fi

    if "$cxx" -std=c++17 -O2 -Wall -Wextra -DPROMPTDECK_DEFAULT_CLI="\"$CLI_PATH\"" "$launcher_src" -o "$TMP_BIN" \
        && chmod 0755 "$TMP_BIN" \
        && mv -f "$TMP_BIN" "$BIN_HOME/promptdeck"; then
        TMP_BIN=""
        return 0
    fi

    rm -f "$TMP_BIN"
    TMP_BIN=""
    printf 'Native launcher build failed; using Python launcher.\n' >&2
    ln -sf "$CLI_PATH" "$BIN_HOME/promptdeck"
}

printf 'Installing PromptDeck...\n'
python3 -m venv "$VENV"
"$VENV/bin/python" -m pip install --quiet --upgrade "$PACKAGE"
mkdir -p "$BIN_HOME"
install_launcher
"$BIN_HOME/promptdeck" setup "$@"
printf '\nPromptDeck is ready.\n'
