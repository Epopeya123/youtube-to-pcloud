#!/data/data/com.termux/files/usr/bin/bash
# The short command "pcloud" in Termux: pcloud check, pcloud upload, pcloud find WORDS ...
# Installed as $PREFIX/bin/pcloud by yt2pcloud/install.sh.

DOWNLOAD_DIR="$HOME/storage/shared/Music"
YT2PCLOUD_HOME="$HOME/youtube-to-pcloud/yt2pcloud"
SETTINGS="$HOME/.config/yt2pcloud/settings.sh"
# shellcheck source=/dev/null
[ -f "$SETTINGS" ] && . "$SETTINGS"

# "pcloud upload" looks for audio files in the download folder first
export YT2PCLOUD_DOWNLOAD_DIR="$DOWNLOAD_DIR"
# so that its hints say "pcloud check", not "python3 pcloud.py check"
export YT2PCLOUD_COMMAND="pcloud"
exec python3 "$YT2PCLOUD_HOME/pcloud.py" "$@"
