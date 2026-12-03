# yt2pcloud: YouTube → phone → pCloud

Share a YouTube (or YouTube Music) link to **Termux** on the phone and:

1. it first looks whether a song with that title is **already in pCloud**. If it is, it says so and asks
   before downloading it again (Enter = no). You can still add the copy in pCloud to a playlist;
2. the audio downloads with its cover picture, as `.m4a` (YouTube's own AAC audio, not re-encoded);
3. Termux asks **"Upload to pCloud /My Music? [y/N]"**. Enter or `n` keeps it on the phone only;
4. if you say yes, it uploads and shows your pCloud playlists to pick one, several (`1,3`), a new one (`n`), or
   none (Enter).

The same file is never uploaded twice: if it is already in the folder, that copy is used.

## The `pcloud` command

After the install, type these in Termux, from any folder:

| Type | What it does |
| --- | --- |
| `pcloud check` | Tests the pCloud sign-in. If you are signed out, it signs you in again on the spot. |
| `pcloud upload` | Lists the newest audio files on the phone. Pick one by number, then the usual questions. |
| `pcloud find some words` | Is a song with these words in its name already in pCloud? |
| `pcloud covers` | Which songs pCloud has a small picture for (see "Cover pictures" below). |
| `pcloud playlists` | Your playlists. |
| `pcloud` | The full list. |

## A sound file that is already on the phone

1. In My Files, the voice recorder, WhatsApp or any other app, open the file's **Share** menu and pick **Termux**.
   One file at a time: Termux is not offered when several are selected.
2. A small box appears, in English: **"Save file in ~/downloads/"**, with the file's name. Tap **Edit**
   (not "Open directory"). With a long recording the box can stay for a few seconds while Termux copies the file.
3. Termux opens and asks the usual questions: upload to pCloud? which playlist?

Termux works on its own copy and removes it afterwards; the original file stays where it was. Or skip the
sharing and type `pcloud upload`.

## New phone (or first install)

1. Install **Termux from F-Droid** (<https://f-droid.org/packages/com.termux/>); this setup was built and tested with
   that version, not the Google Play one.
2. Let Termux open from the share menu: Android Settings → Apps → Termux → **Display over other apps** (Samsung calls
   it **Appear on top**) → allow.
3. Open Termux and run:

   ```bash
   pkg install -y git
   git clone https://github.com/Epopeya123/youtube-to-pcloud ~/youtube-to-pcloud
   bash ~/youtube-to-pcloud/yt2pcloud/install.sh
   ```

4. During the install, allow Termux to access your files when Android asks.
5. Sign in to pCloud when asked: email, password, then the two-factor code (authenticator app or SMS) if your
   account uses one. pCloud then trusts the phone, so a later sign-in may skip the code. The install ends with
   **"All good."** and **"All set."** when the sign-in works.
6. Test it: in YouTube, tap **Share → Termux**. The audio downloads, then Termux asks whether to upload it.

The installer:

- installs `python`, `ffmpeg`, `nodejs`, `yt-dlp[default]` (or plain `yt-dlp` and `yt-dlp-ejs` if that fails to
  build) and `mutagen`;
- puts the two share scripts in `~/bin` (`termux-url-opener` for links, `termux-file-editor` for files), keeping
  a script of your own that was there before as `.bak`, and installs the `pcloud` command;
- keeps downloading into whatever folder your previous script used, otherwise `Internal storage > Music`;
- finishes with `pcloud check`, which signs you in to pCloud if needed.

**Update** later with:

```bash
git -C ~/youtube-to-pcloud pull && bash ~/youtube-to-pcloud/yt2pcloud/install.sh
```

## Signing in, and being signed out

- **Your password is never saved.** Only a login token is kept, in `~/.config/yt2pcloud/pcloud.json`.
- The password is first *proved* to pCloud without being sent (pCloud's "digest" login). Only if pCloud says no to
  that is it sent, encrypted, the way pCloud's own website sends it. The second way is there because pCloud
  changed how it answers the first one in late 2026, which is the most likely reason this script could no
  longer sign in (measured with a made-up account, see `CLAUDE.md`).
- A login token ends when it goes unused for too long. pCloud's default is 31 days; the script now asks for the
  longest pCloud allows: 62 days unused, two years in all. `pcloud check` shows the dates pCloud really gave.
  So if you do not use the script for two months, expect to sign in again: `pcloud check` does it.
- While you type the password, each letter shows as `*`. If pCloud refuses it, the script offers to let you type
  it again **visibly**, because a phone keyboard can silently change what you type (a capital first letter, a
  corrected word, a space at the end).

## If something goes wrong

- **"pCloud did not accept that email and password"**: say yes to typing it visibly and try again. If the same
  password works at my.pcloud.com in the browser, copy the lines under **"What was tried"** to Claude. They hold
  no password.
- **"Too many login tries"**: pCloud blocks sign-ins from your connection for a while. Wait an hour, or switch
  between Wi-Fi and mobile data.
- **Every download fails**, for example with `HTTP Error 403`: YouTube changed something and yt-dlp needs updating.
  Run the update command above.
- **"Sign in to confirm you're not a bot"**: YouTube distrusts the current network for a while. Try later, or switch
  between Wi-Fi and mobile data.
- **Anything else**: copy what Termux printed and paste it to Claude.

## "Already in pCloud?"

Before a download, the script asks YouTube for the video's title (a quick lookup, no download) and compares it
with the names of the files in your upload folder and its sub-folders. Only letters and digits count, so
`Song: Live?` matches the file `Song： Live？.m4a`, in any folder and any audio format. Limits: a song you
renamed, or one whose video was renamed since, is not recognised; two different songs with exactly the same
title are taken for one (which is why it asks instead of deciding). If the lookup fails for any reason, the
download simply goes ahead.

## Cover pictures

Each song carries its cover inside the file. Since December 2026 the cover is stored as a **JPEG** (before, it was a
PNG of about 1.6 MB per song, ten times the size).

Open question: the pCloud app shows the cover in the full-screen player but not in the song lists. pCloud's
website draws the small pictures only for files that pCloud itself marked as "can make a picture". Whether
pCloud does that for these files could not be checked without the account. `pcloud covers` reads those marks
for your songs (it changes nothing). Copy its output to Claude: it tells whether the files can be fixed, or
whether the app simply does not draw pictures in lists.

## New computer (so Claude can download and upload for you)

On a computer, Claude can do what the share script does ("add this video to my Chill playlist"). Once per computer:

1. Install Python 3, ffmpeg, Node.js and yt-dlp. On Windows:

   ```bash
   winget install Python.Python.3.13
   winget install Gyan.FFmpeg
   winget install OpenJS.NodeJS
   pip install -U "yt-dlp[default]"
   ```

   On macOS: `brew install python ffmpeg node yt-dlp`.
2. Clone this repository and sign in once (each computer keeps its own login token):

   ```bash
   git clone https://github.com/Epopeya123/youtube-to-pcloud
   python youtube-to-pcloud/yt2pcloud/pcloud.py check
   ```

Then a video goes to pCloud like this, with the same yt-dlp options as the phone:

```bash
python youtube-to-pcloud/yt2pcloud/pcloud.py seen "URL"     # optional: is it in pCloud already?
yt-dlp --js-runtimes node --no-playlist -f "bestaudio[ext=m4a]/bestaudio/best" -x --audio-format m4a \
    --embed-thumbnail --convert-thumbnails jpg --ppa "ThumbnailsConvertor+ffmpeg_o:-q:v 3" \
    --add-metadata -o "%(title)s.%(ext)s" "URL"
python youtube-to-pcloud/yt2pcloud/pcloud.py send "Title.m4a" -p "Chill"
```

The computer route has not been tried end to end yet; the phone route has.

## Commands

`pcloud.py` works on its own too, in Termux or on a computer (Python 3, nothing to install). On the phone,
`pcloud` is short for `python3 ~/youtube-to-pcloud/yt2pcloud/pcloud.py`.

```bash
python3 pcloud.py check                        # test the sign-in; sign in again if needed
python3 pcloud.py send "Song.m4a" -p "Chill"   # upload and add to a playlist, no questions
python3 pcloud.py ask "Song.m4a"               # the same questions the share script asks
python3 pcloud.py ask                          # pick from the newest audio files on the device ("upload" works too)
python3 pcloud.py find daft punk               # songs in pCloud with these words in the name
python3 pcloud.py seen "URL"                   # before a download: is this YouTube video in pCloud already?
python3 pcloud.py covers                       # which songs pCloud has a small picture for
python3 pcloud.py playlists                    # your playlists
python3 pcloud.py folder "/My Music"           # change where uploads go
python3 pcloud.py login / whoami / logout
```

`send` is what Claude runs when you ask it to "upload this to pCloud and add it to my Chill playlist"
on a computer that has this repo.

## Settings

`~/.config/yt2pcloud/settings.sh` (phone only):

```bash
DOWNLOAD_DIR="$HOME/storage/shared/Music"     # where downloads are saved
YT2PCLOUD_HOME="/data/data/com.termux/files/home/youtube-to-pcloud/yt2pcloud"
```

## How it talks to pCloud

Plain HTTPS calls to pCloud's public API ([docs.pcloud.com](https://docs.pcloud.com)):
`getdigest` + `login` to sign in (`login` is the method pCloud's own apps use; two-factor goes on through
`tfa_login`, see `CLAUDE.md`), `userinfo` and `listtokens` for the check, `createfolderifnotexists`, `stat` and
`uploadfile` to upload, `listfolder` to see what is already there, and `collection_list` /
`collection_linkfiles` / `collection_create` for playlists (pCloud calls playlists "collections", type 1).
Accounts live in the EU (`eapi.pcloud.com`) or the US (`api.pcloud.com`); the sign-in tries the EU first and
follows pCloud's "wrong region" answer (error 2321) if needed. The video title for the "already in pCloud?"
check comes from YouTube's oEmbed lookup.

## Tests

```bash
python3 -m unittest discover -s yt2pcloud/tests -v
```

They run against a fake pCloud (`tests/mock_pcloud.py`) and a fake YouTube title lookup: sign-in in both regions,
two-factor, expired tokens, duplicate uploads, playlists, the real share scripts (yt-dlp downloads from a local
web server, cover picture included), and the installer with fake `pkg`/`pip`. They do not touch a real pCloud
account.
