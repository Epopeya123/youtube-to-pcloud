# yt2pcloud: YouTube → phone → pCloud

Share a YouTube (or YouTube Music) link to **Termux** on the phone and:

1. it first looks whether a song with that title is **already in pCloud**. If it is, it says so and asks
   before downloading it again (Enter = no). You can still add the copy in pCloud to a playlist;
2. the audio downloads as `.m4a`: YouTube's own sound, not converted, with its cover picture inside as a JPEG
   (see "Cover pictures" below);
3. Termux asks **"Upload to pCloud /My Music? [y/N]"**. Enter or `n` keeps it on the phone only;
4. if you say yes, it uploads and shows your pCloud playlists to pick one, several (`1,3`), a new one (`n`), or
   none (Enter).

The very same file is never uploaded twice: if it is already in the folder, that copy is used. A different file
with the same name (the same song downloaded again, for example) is uploaded only after you say yes to
**"again, as a second copy?"**. When pCloud has the song only as another kind of file (the `.mp3` of an earlier
download, and the new one is an `.m4a`), the question is **"as well? pCloud will then have both."** A song that
is already in the playlist you pick is not added twice either: it says "already in" and the playlist's name.

On the phone, a new download takes the place of an older file with exactly the same name in the download folder
(the same video again, or another video with the same title), and only once it is complete: a download that
fails leaves what was there alone. The `.mp3` of an earlier download stays beside the new `.m4a`. If a folder
there has the song's name, the song is saved as `Song (new).m4a` instead (or `(new 2)` and so on), never in
place of a file of yours; the screen always says where it went.

## The `pcloud` command

After the install, type these in Termux, from any folder:

| Type | What it does |
| --- | --- |
| `pcloud check` | Tests the pCloud sign-in. If you are signed out, it signs you in again on the spot. |
| `pcloud upload` | Lists the newest audio files on the phone. Pick one by number, then the usual questions. |
| `pcloud find some words` | The files in pCloud with these words in their name. `garcia` also finds "García". |
| `pcloud covers` | Which songs pCloud has a small picture for (see "Cover pictures" below). |
| `pcloud covertest` | A one-minute test: which kinds of song file pCloud makes a small picture for. |
| `pcloud playlists` | Your playlists. |
| `pcloud` | The full list. |

## A sound file that is already on the phone

1. In My Files, the voice recorder, WhatsApp or any other app, open the file's **Share** menu and pick **Termux**.
   One file at a time: Termux is not offered when several are selected.
2. A small box appears, in English: **"Save file in ~/downloads/"**, with the file's name. Tap **Edit**
   (not "Open directory"). With a long recording the box can stay for a few seconds while Termux copies the file.
3. Termux opens and asks the usual questions: upload to pCloud? which playlist?

Termux works on its own copy and removes it afterwards; the original file stays where it was. Or skip the
sharing and type `pcloud upload`: it lists the newest audio files on the phone. Type a number, several
(`1,3` or `1 3`), or a word from the name to search.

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
  build) and `mutagen`. If Termux cannot reach its download servers and these tools are on the phone already,
  it says so and carries on with the ones installed;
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
- **Why the password "stopped working" in late 2026.** The old script signed in through a pCloud method that
  no longer accepts a proved password: tested with a made-up account in December 2026, it answers as if nothing
  had been sent. The script now signs in through `login`, the method pCloud's own apps use. That worked on the
  phone on 4 December 2026.
- **How the password travels.** First it is *proved* to pCloud without being sent (pCloud's "digest" login).
  Only if pCloud says no to that is it sent, encrypted, the way pCloud's website sends it. (If sending it was
  the way that worked for your account last time, that way goes first.) A wrong password and a way pCloud has
  stopped taking get the same "no", so a password counts as refused only when both ways were. Each password
  you type gets one try each way, because pCloud blocks a connection after too many tries. A try is repeated
  only when pCloud asks for a code by email first, or stops waiting for the two-factor code.
- **Codes.** If the account uses two-factor, the script asks for the code. It has pCloud send the SMS; if the
  SMS cannot be sent and the pCloud app is signed in on one of your devices, the code comes as a notification
  from that app instead. If pCloud can send no code at all, the script says so: pressing Enter there stops
  the sign-in, to try again later. pCloud's website also has a step where a code is sent by email; the script follows it if pCloud asks.
- **Being signed out by itself.** A login token ends when it goes unused for too long. pCloud's default is 31
  days; the script now asks for the longest pCloud allows: 62 days unused, two years in all. `pcloud check` shows
  the dates pCloud really gave. So if you do not use the script for two months, expect to sign in again:
  `pcloud check` does it.
- **Typing the password.** Each letter shows as `*`. Spaces at the start and the end are left out, because a
  phone keyboard adds one after a word it suggests. If pCloud refuses the password, the script says how many
  characters arrived and offers to let you type it again **visibly**, because a keyboard can also silently
  change what you type (a capital first letter, a corrected word). The visible typing happens on a page of its
  own that is wiped as soon as you press Enter, so the password is not left on the screen.

## If something goes wrong

- **"pCloud did not accept the password"**: say yes when it offers to show the password while you type, and
  try again. After three tries it stops with **"pCloud did not accept that email and password"**: run
  `pcloud check` to start over. If the same password works at my.pcloud.com in the browser, copy the lines
  under **"What was tried"** to Claude. They hold no password, no code and no login token.
- **"Too many login tries"**: pCloud blocks sign-ins from your connection for a while. Wait an hour, or switch
  between Wi-Fi and mobile data.
- **"If CTRL or ALT is lit"**: a key that is not a letter got into the password, usually because CTRL in the row
  above the keyboard was switched on. Tap it off and type the password again; nothing was sent to pCloud.
- **"The sound was saved, but one step went wrong"**: almost always the cover picture could not be made. The
  song is there, without a cover, and you are asked about the upload as usual.
- **Every download fails**, for example with `HTTP Error 403`: YouTube changed something and yt-dlp needs updating.
  Run the update command above.
- **"Sign in to confirm you're not a bot"**: YouTube distrusts the current network for a while. Try later, or switch
  between Wi-Fi and mobile data.
- **Anything else**: copy what Termux printed and paste it to Claude. Never copy a line that shows your password.

## "Already in pCloud?"

Before a download, the script asks YouTube for the video's title (a quick lookup, no download) and compares it
with the names of the files in your upload folder and its sub-folders. Only letters and digits count, so
`Song: Live?` matches the file `Song： Live？.m4a`, in any folder and any audio format. Limits: a song you
renamed, or one whose video was renamed since, is not recognised; two different songs with exactly the same
title, or with titles that differ only in signs such as `♯` or `+`, are taken for one (which is why it shows
the name it found and asks instead of deciding). If the lookup fails for any reason, the
download simply goes ahead. That includes being signed out: the script cannot look into pCloud then, so it
downloads, and after you say yes to the upload it signs you in, looks, and asks before sending a second copy.

## Cover pictures

Each song carries its cover inside the file, as a JPEG.

**pCloud's lists show a small picture only for some MP3 files.** The pCloud app showed the cover in the
full-screen player but not in the song lists. The lists use small pictures that pCloud's servers make, and
pCloud marks the files it can make one for. `pcloud covers` reads those marks (it changes nothing). On
4 December 2026 it found: of 273 songs, a picture for 84 of the 212 MP3 files, and for none of the 48 m4a,
12 opus and 1 wav files.

A download is saved as **m4a**: YouTube's own sound as YouTube sends it, not converted, so none of it is lost
and the file stays small. That was your choice, on 5 December 2026. MP3 might bring the small pictures, but it
costs: YouTube has no MP3, so the phone would convert the sound after each download. That takes some seconds
per song (not yet timed on the phone), makes the file up to about twice as big, and loses a little quality that
is hard to hear, even with the best MP3 setting (the one used). If you want MP3 all the same, paste this line
into Termux:

```bash
printf '\nAUDIO_FORMAT="mp3"\n' >> ~/.config/yt2pcloud/settings.sh
```

This line brings m4a back:

```bash
sed -i '/^AUDIO_FORMAT=/d' ~/.config/yt2pcloud/settings.sh
```

Not known yet: whether pCloud makes a small picture for an m4a file with a JPEG cover, which is what a
download is now, and whether it really makes one for the MP3 files this script makes. (The ten newest m4a
files carry a PNG; what the other 38 carry was not looked at. The older podcast downloader made m4a files with
a JPEG cover from July 2026 on, so some of them may be just that.) **`pcloud covertest`** measures both in
about a minute: its fifth line is the kind of file a download is now, its first line an MP3 as
`AUDIO_FORMAT="mp3"` makes it. It puts seven tiny test sounds (one three-second tone, saved in seven ways)
into a folder of their own in pCloud, `/yt2pcloud cover test`, reads which of them pCloud has a small picture
for, and removes them again. Your songs are not touched. Like anything removed, the test sounds stay in
pCloud's Trash for some days. Copy what it prints to Claude. After a real download that you upload,
`pcloud covers` shows the same for your own songs: the one at the top of "The newest songs" says whether it
got a picture.

Songs that are already in pCloud stay as they are. If the test shows that an m4a with a JPEG cover gets a
picture, your older m4a files could be given a JPEG cover without touching their sound. That is not built,
and nothing in your pCloud is changed without your yes.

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

Then a video goes to pCloud like this, with the phone's options for the sound and the cover: m4a, YouTube's own
sound, with the cover inside as a JPEG. The download goes into a new, empty folder: in a folder that already has
a file of the same name, yt-dlp would take that file for the song and download nothing.

```bash
python youtube-to-pcloud/yt2pcloud/pcloud.py seen "URL"     # optional: is it in pCloud already?
dir="$(mktemp -d)"
yt-dlp --js-runtimes node --no-playlist --ignore-errors \
    -f "bestaudio[ext=m4a]/bestaudio/best" -x --audio-format m4a \
    --embed-thumbnail --convert-thumbnails jpg --ppa "ThumbnailsConvertor+ffmpeg_o:-q:v 3" \
    --add-metadata -o "$dir/%(title)s.%(ext)s" "URL"
python youtube-to-pcloud/yt2pcloud/pcloud.py send "$dir"/*.m4a -p "Chill"
```

For an MP3 instead, as `AUDIO_FORMAT="mp3"` makes it on the phone: in place of `-x --audio-format m4a`, put
`-x --audio-format mp3 --audio-quality 0 --ppa "Metadata+ffmpeg_o:-id3v2_version 3"`, and send `"$dir"/*.mp3`.

The computer route has not been tried end to end yet; the phone route has.

## Commands

`pcloud.py` works on its own too, in Termux or on a computer (Python 3, nothing to install). On the phone,
`pcloud` is short for `python3 ~/youtube-to-pcloud/yt2pcloud/pcloud.py`.

```bash
python3 pcloud.py check                        # test the sign-in; sign in again if needed
python3 pcloud.py send "Song.m4a" -p "Chill"   # upload and add to a playlist, no questions
python3 pcloud.py upload "Song.m4a"            # the same questions the share script asks ("ask" works too)
python3 pcloud.py upload                       # pick from the newest audio files on the device
python3 pcloud.py find daft punk               # files in pCloud with these words in the name
python3 pcloud.py seen "URL"                   # before a download: is this YouTube video in pCloud already?
python3 pcloud.py covers                       # which songs pCloud has a small picture for
python3 pcloud.py covertest                    # a test: which kinds of song file pCloud makes a picture for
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
AUDIO_FORMAT="mp3"                            # only if you want MP3 instead of m4a (see "Cover pictures")
```

The installer writes the first two lines and leaves any other line alone, so a line you add stays after an
update.

## How it talks to pCloud

Plain HTTPS calls to pCloud's public API ([docs.pcloud.com](https://docs.pcloud.com)):
`getdigest` + `login` to sign in (`login` is the method pCloud's own apps use; two-factor goes on through
`tfa_login`, see `CLAUDE.md`), `userinfo` and `listtokens` for the check, `createfolderifnotexists`, `stat` and
`uploadfile` to upload, `listfolder` to see what is already there, and `collection_list` /
`collection_linkfiles` / `collection_create` for playlists (pCloud calls playlists "collections", type 1).
`pcloud covers` and `pcloud covertest` also ask `getthumblink` for a link to a song's small picture. The test
removes its own test sounds with `deletefile` and its folder with `deletefolder`, which pCloud refuses for a
folder that still holds something; nothing else in the script removes anything from pCloud.
Accounts live in the EU (`eapi.pcloud.com`) or the US (`api.pcloud.com`); the sign-in tries the EU first and
follows pCloud's "wrong region" answer (error 2321) if needed, and afterwards only asks the account's own
server. Passwords and codes travel in the body of a request, never in its address. The video title for the
"already in pCloud?" check comes from YouTube's oEmbed lookup.

## Tests

```bash
python3 -m unittest discover -s yt2pcloud/tests -v
```

They run against a fake pCloud (`tests/mock_pcloud.py`) and a fake YouTube title lookup: sign-in in both regions
and both ways, two-factor, the email code, expired tokens, duplicate uploads, playlists, the password prompt in
a real (pseudo-)terminal, the real share scripts (yt-dlp downloads from a local web server, as m4a and as MP3,
cover picture included), the cover test, and the installer with fake `pkg`/`pip`. They do not touch a real
pCloud account.
