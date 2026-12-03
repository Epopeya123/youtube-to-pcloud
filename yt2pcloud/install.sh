#!/data/data/com.termux/files/usr/bin/bash
# One-time setup in Termux. Safe to run again: it is also how you update.
#   bash ~/youtube-to-pcloud/yt2pcloud/install.sh
set -e

HERE="$(cd "$(dirname "$0")" && pwd)"
CONF_DIR="$HOME/.config/yt2pcloud"
SETTINGS="$CONF_DIR/settings.sh"
OPENER="$HOME/bin/termux-url-opener"

have() { command -v "$1" > /dev/null 2>&1; }

echo "== Installing tools (skips what is already there)"
# Termux's download servers have off days. An update that fails must not stand in the way of
# the rest (the scripts, the pCloud sign-in) when the tools are on the phone already.
if ! pkg install -y python ffmpeg nodejs; then
    for tool in python3 ffmpeg node; do
        if ! have "$tool"; then
            echo
            echo "Termux could not install $tool: the messages above say why."
            echo "Check the internet connection, then run this again."
            exit 1
        fi
    done
    echo "== Termux could not update its tools just now (see above). Carrying on with the ones already installed."
fi
# yt-dlp[default] also pulls in C extensions that Termux has to compile, which fails
# without a compiler; then install the plain packages the old phone setup used.
if ! pip install -U "yt-dlp[default]" mutagen && ! pip install -U yt-dlp yt-dlp-ejs mutagen; then
    if ! have yt-dlp; then
        echo
        echo "yt-dlp could not be installed: the messages above say why."
        echo "Check the internet connection, then run this again."
        exit 1
    fi
    echo "== yt-dlp could not be updated just now (see above). Carrying on with the version already installed."
fi

[ -d "$HOME/storage/shared" ] || termux-setup-storage

mkdir -p "$CONF_DIR" "$HOME/bin"

# Keep downloading into the folder the previous share script used, if any.
if [ ! -f "$SETTINGS" ]; then
    dir="Music"
    old="$(grep -o 'storage/shared/[^"]*' "$OPENER" 2>/dev/null | head -n 1 || true)"
    [ -n "$old" ] && dir="${old#storage/shared/}"
    # shellcheck disable=SC2016  # $HOME is meant to stay literal; it expands when the file is read
    printf 'DOWNLOAD_DIR="$HOME/storage/shared/%s"\n' "$dir" > "$SETTINGS"
fi
# Point the scripts at this copy of the repo. A settings file edited on a computer may have Windows
# line ends: bash would take the "\r" at the end of a line for part of the folder's name, so they go.
sed -i -e $'s/\r$//' -e '/^YT2PCLOUD_HOME=/d' "$SETTINGS"
# A settings file edited by hand may end without a line break: the new line must not be glued to its last one.
if [ -s "$SETTINGS" ] && [ -n "$(tail -c 1 "$SETTINGS")" ]; then
    echo >> "$SETTINGS"
fi
printf 'YT2PCLOUD_HOME="%s"\n' "$HERE" >> "$SETTINGS"

# The scripts Termux runs when something is shared to it: a link (url-opener) or a file (file-editor).
for hook in termux-url-opener termux-file-editor; do
    target="$HOME/bin/$hook"
    # A script of your own that was there before is kept; an older copy of ours is simply replaced.
    if [ -f "$target" ] && ! grep -q "yt2pcloud/install.sh" "$target"; then
        backup="$target.bak"
        [ -e "$backup" ] && backup="$target.$(date +%Y%m%d-%H%M%S).bak"
        cp "$target" "$backup"
        echo "== Previous $hook saved as $backup"
    fi
    cp "$HERE/$hook" "$target"
    chmod +x "$target"
done

# The short command: "pcloud check", "pcloud upload", ... from anywhere in Termux.
if [ -n "${PREFIX:-}" ] && [ -d "$PREFIX/bin" ] && [ -w "$PREFIX/bin" ]; then
    if [ ! -e "$PREFIX/bin/pcloud" ] || grep -q "yt2pcloud/install.sh" "$PREFIX/bin/pcloud"; then
        cp "$HERE/pcloud.sh" "$PREFIX/bin/pcloud"
        chmod +x "$PREFIX/bin/pcloud"
    fi
fi

# Read the way the share script reads it: its own folder unless the settings name another.
# shellcheck source=/dev/null
echo "== Downloads go to: $(DOWNLOAD_DIR="$HOME/storage/shared/Music"; . "$SETTINGS"; echo "$DOWNLOAD_DIR")"
echo "== Checking the pCloud sign-in (your password is not saved, only a login token)"
status=0
YT2PCLOUD_COMMAND="pcloud" python3 "$HERE/pcloud.py" check || status=$?
if [ "$status" -eq 130 ]; then  # stopped with Ctrl+C
    echo "Everything is installed, but the pCloud check was stopped before it finished."
    echo "Run it when you are ready:  pcloud check"
    exit 1
elif [ "$status" -ne 0 ]; then
    echo
    echo "Everything is installed, but the pCloud check did not get through: the message above says why."
    echo "Try again with:  pcloud check"
    echo "If it keeps failing, copy the lines under \"What was tried\" to Claude. They hold no password."
    exit 1
fi

echo
echo "All set."
echo "  Share a YouTube link to Termux: it looks in pCloud, downloads, then asks about uploading."
echo "  Share an audio file to Termux and tap Edit in the box that appears: it asks about uploading."
echo "  Type  pcloud check   to test the pCloud sign-in."
echo "  Type  pcloud upload  to pick an audio file that is already on the phone."
echo "  Type  pcloud         to see everything else it can do."
