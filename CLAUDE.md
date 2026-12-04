@AGENTS.md

# CLAUDE.md — Project context for Claude Code

## Project overview
YouTube Podcasts — download audio from YouTube videos and listen as podcasts.

Two tools in one repo:
1. **Termux CLI tool** (`download_audio.py`, `termux/`) — runs on Android phone via Termux, downloads audio via yt-dlp + ffmpeg, scheduled every 6 hours
2. **Android app** (`app/`) — KivyMD 1.2.0 app built with Buildozer via GitHub Actions. The app is a UI control panel that launches Termux for all downloads (Termux has ffmpeg + yt-dlp). Supports multi-channel management, a Downloads tab that plays/deletes episodes, and share-to-download.

## yt2pcloud — the current phone setup (Oct 2026)
`yt2pcloud/` is what the user's phone actually runs now. See `yt2pcloud/README.md`.
- Share a link to Termux (`termux-url-opener`): "already in pCloud?" check → yt-dlp downloads the song as MP3 with a JPEG cover (`AUDIO_FORMAT="m4a"` in `settings.sh` keeps m4a) → asks "Upload to pCloud?" → picks pCloud playlists.
- Share a sound file to Termux (`termux-file-editor`), or type `pcloud upload`: the same upload questions.
- `pcloud` is `pcloud.sh` installed as `$PREFIX/bin/pcloud`; `pcloud check` tests the sign-in and signs in again if needed. `install.sh` ends with it.
- `pcloud.py` is **standard library only** (runs in Termux, Windows, macOS with nothing installed). Keep it that way.
- The user's cloud is **pCloud**; uploads go to `/My Music` by default. Playlists are pCloud "collections" with type 1.
- The password is never stored and never asked for by Claude. Token in `~/.config/yt2pcloud/pcloud.json` (0600), with `host`, `email`, `deviceid` (keeps "trust this device"), `signin` (which way worked) and `signed_in` (when). Accounts are EU (`eapi.pcloud.com`) or US (`api.pcloud.com`); error 2321 names the right host. Never commit a token.
- Messages name the command the way it is typed: `YT2PCLOUD_COMMAND=pcloud` (set by `pcloud.sh` and `install.sh`) turns "python3 pcloud.py check" into "pcloud check". `upload` and `ask` are the same command.
- **New phone or computer:** walk the user through `yt2pcloud/README.md` → "New phone" or "New computer", one numbered step at a time, saying what he should see after each. He is not a developer and runs the Termux commands himself. Proven on his Samsung on 24 Oct 2026: Termux from F-Droid, the three commands, file access, pCloud login with two-factor, downloads to Internal storage > Podcasts. The computer route is documented but not yet tried end to end.
- `python3 pcloud.py send FILE -p PLAYLIST` is the non-interactive path for Claude on a computer.
- Tests: `python3 -m unittest discover -s yt2pcloud/tests -v` (fake pCloud, fake YouTube title lookup, local web server for yt-dlp, fake pkg/pip for the installer). The fake pCloud must keep matching the real server; its docstring says which answers were measured and which are only read from pCloud's code.

### Signing in (rewritten 3 Dec 2026; it worked on the real account on 4 Dec 2026)
On 4 Dec 2026 the owner updated the phone and then ran `pcloud covers`, which needs a working login, so the new sign-in got through on his account. Not seen: which of the two ways worked, whether a code was asked for, and the lifetimes pCloud gave (ask for `pcloud check`'s output). Everything else in this section is still what was found with the made-up account.

The user was signed out by itself and could not sign in again ("every time I put the password, it's just not working") while his browser session still worked. What was found, all with a made-up account (`nobody-probe-…@example.invalid`), never his:
- **Why the password "did not work":** the old script signed in with `getdigest` + `userinfo`. Today `userinfo` answers a digest sign-in with **1000 "Log in required."**, as if nothing had been sent (even for a nonsense digest), while `login` answers the same fields with 2000 and `userinfo` with a plain password answers 2000. The old code did not expect 1000 and stopped. On 24 Oct 2026 the same `userinfo` call was still answered (2297, without the token) for the real account, and the October code then went on through `login` with the digest, which answered 2297 with the token and led to a working sign-in. So the `login` method with the digest is the one known to have worked on the real account. Today's first step is that method, but not the identical request: then a GET without `authinactiveexpire`, now a POST that adds `authinactiveexpire`=62 days. The real server does read posted forms (measured on 3 Dec 2026 with the made-up account: a posted `token` changed the answer of `tfa_login` and `tfa_sendcodeviasms`, a posted `auth` that of `listfolder`, and a posted `login` got 2000 where a `login` without a readable `username` gets 1153), and pCloud's website posts its `login`. If the sign-in fails on the phone, those two differences are the first things to look at. A server that answers 1000 only for unknown users cannot be ruled out.
- **Why he was signed out:** most likely the token's inactivity limit. `authinactiveexpire` defaults to 31 days (maximum 62) and the old script never set it; `authexpire` defaults to one year (maximum two). Unconfirmed: it needs his last use to have been about nine days after 24 Oct.
- **What the script does now:** POST `login` (the method pCloud's own apps use) with `username`, `digest`, `passworddigest`, `getauth`, `authexpire`=2 years, `authinactiveexpire`=62 days, `device`, `deviceid`, `os`. The other way is the same call with the plain `password` instead of the digest, which is what pCloud's website sends (only over https, only in the body of the POST).
- **The rule for tries (`_try_password`):** every typed password is tried **once per way and never more**: digest first, or the way saved as `signin` for this account first. A wrong password and a way pCloud stopped taking get the same 2000, so a password counts as refused only when both ways said so. Do not go back to "a plain 2000 is final" or "plain first after a refusal": with those, a right password typed after one slip was refused whenever pCloud took only the digest (found by the review, tests `test_the_right_password_gets_through_whichever_way_pcloud_takes`). Answers about the account or the connection (4000, 2306, 2330, no network) stop at once.
- **Budget, because pCloud locks out with 4000 "Too many login tries from this IP address" (threshold unknown):** 2 `login` calls per typed password on a known server; a new account costs one more to find its server (EU 2000 or 2321, then the right one), up to 4 when both servers say 2000 (an email pCloud does not know); 3 typed passwords per run. After 2321 only the named server is asked. Two calls come on top because they cannot be avoided: the `login` that pCloud answers with 2360 (it has to be asked again with the email code, once per run), and the one repeated after 2064. Do not add loops over servers × ways × spellings.
- **One spelling per typed password:** spaces at its ends are left out before anything is sent (a keyboard adds one after a suggested word), so a password that really starts or ends with a space cannot be used; pCloud's website does not trim. A password with a control character in it (CTRL left on in Termux's extra keys, an arrow key at the starred prompt) is not sent at all.
- **If one way cannot be used at all** the other still gets its try (`other_way` on the error): `getdigest` answering with an error, an HTTP error or no digest (not after 4000, and not when nothing answered at all), and a 2297 that carries no `token`.
- **Answers out of shape** (never seen from the real server; the fake's `garble` hook bends them for the tests): a `result` sent as text is read as the number, any other kind is "an unreadable answer"; an error without readable words is shown by its number; a 2321 whose `location` cannot be read sends the try to the other server and leaves out the one that said "not here"; a `tfatype` of "1" sent as text still gets its SMS. None of them ends in a traceback.
- **The login token travels as `auth=` in the address** of the signed-in calls (`userinfo`, `listfolder`, playlists), as pCloud's docs describe and as the October version did. Left that way on purpose: those calls are proven on the real account, it is https, and the address is seen only by pCloud's own servers. Passwords and codes are kept to the body.
- **Two-factor:** 2297 carries `token`, `tfatype` (1 = code sent to the phone, 2 = authenticator app) and `hasdevices`. For type 1 the script calls `tfa_sendcodeviasms`, and `tfa_sendcodeviasysnotification` (a notification from the pCloud app) if the SMS fails and `hasdevices` is true; pCloud's website sends the notification first. If no code can be sent at all, the script says so and still takes a code (one that arrived earlier may still work); Enter alone ends the step with pCloud's reason. Then `tfa_login` with `token`, `code`, `trustdevice=1`. Answers, read from pCloud's website code, not yet seen live: 2012 wrong code, 1022 no code given, 2074 expired code, 2092 code already used (all: ask again), 2064 took too long (the script signs in again once without asking for the password), 2255 no more codes for now.
- **Email code:** pCloud's website has a "new sign-in" check: error **2360** → `user/sendemailtfamail {email, os, language}` → `user/checkemailtfacode {email, code}` → `login` again with `emailtfacode`. The website gets its 2360 from `user/preparelogin`, which it asks with only the email, before any password; whether `login` itself answers 2360, and before or after it looks at the password, is unknown (the fake has `email_code_first` for both). A code pCloud confirmed is kept for the run (`_email_codes`) and sent with every later `login`, so a second way or a second typed password does not cost a second email. Measured with the made-up account: a wrong code gets 2012 "Invalid 'code' provided." Never seen on a real account; an account with two-factor may never get it. (An older note here said 1022 was this check; it is not.) The website also uses reCAPTCHA (`user/preparelogin` answers `usegrecaptcha: true`); a script cannot do that, and no probe was ever asked for one.
- **What to ask him for when a sign-in fails:** the block **"What was tried (no password in it, safe to copy to Claude)"** that `check`/`login` print: each request and pCloud's answer code. `pcloud check` also prints how long pCloud says the login will last (`listtokens`); if that shows 31 days unused, `tfa_login` ignored the lifetimes and he will be signed out again after a quiet month. The login in that list is found by the `current` mark pCloud's website reads (not in the public docs), else by the `signed_in` time (within an hour), else when only one is named yt2pcloud; pCloud's docs say a login is named by the `device` that was sent, and by the User-Agent only when none was.
- **The password prompt:** `*` per letter on Python 3.14+ (`getpass(echo_char=...)`), nothing on older Pythons. After a refusal it offers a visible retry, typed on the terminal's second screen (the one an editor uses, `ESC[?1049h`; Termux keeps no scrollback for it) and wiped on Enter, so no password is on the screen above the lines he is asked to copy. Termux hands keyboard input to the terminal the same way whether or not it is hidden, so autocorrect and auto-capitals do change a hidden password.

### Sharing a file to Termux (read from Termux's source, 0.118.3 and master; not yet tried on the phone)
- Share → Termux on **one** file shows a box "Save file in ~/downloads/" with buttons **Edit** / Open directory / Cancel (English only). Edit copies the file to `~/downloads/NAME` and runs `~/bin/termux-file-editor` with that path as its only argument, in a real terminal. Termux never deletes the copy, so our script does. Several files at once are not offered to Termux.
- Shared text goes to `termux-url-opener` only when the whole text is one link. Anything else ("Title https://…") arrives at `termux-file-editor` as a `.txt` file; the script pulls the link out and hands it to `termux-url-opener`.
- Hook scripts do not run through Termux's login shell: `PATH` is `$PREFIX/bin` only and **termux-exec is not active**, so start child scripts through their interpreter (`python3 x.py`, `bash x.sh`), never by a `#!/usr/bin/env` shebang.
- Ctrl+C inside `pcloud.py` ends it with exit code 130 and bash carries on with the script, so `termux-url-opener` stops on 3 **and** 130 after `seen` (otherwise Ctrl+C at "Download it again anyway?" started the download).
- yt-dlp runs with `--ignore-errors`: a cover that cannot be read or converted no longer costs the song. The path is still printed and the exit code is 1; the script says so and removes what yt-dlp leaves behind (`<name>.webp/.jpg/.png` and an empty `<name>.temp.mp3`, or `.temp.m4a`). When the step that failed is the conversion to MP3 (an ffmpeg without an MP3 encoder, a full disk), yt-dlp still does the later steps, so the song is kept the way it came, with its tags and cover; the script then says "It could not be turned into an MP3 ..." instead of blaming the cover, and removes the piece of an MP3 that ffmpeg may have left.
- yt-dlp runs with `--force-overwrites`. Without it, a file of the same name that is already in the download folder is taken for the download and nothing is fetched (yt-dlp looks for `<title>.mp3` and for `<title>.m4a`): "Download it again anyway? yes" then only converted the old m4a, and another video with the same title gave the old sound. Now the new download takes the place of that file. `-P temp:` does not prevent the reuse (tried by the review of 4 Dec 2026).

### Uploading (`pcloud.py upload`/`ask`, `send`)
- The very same file (same name, same size) is never sent twice; a different file with a name that is already there needs a yes to "again, as a second copy?", a question of its own even when new files were picked with it (one shared question let a "yes" for the new file make `Old (1).m4a`). When pCloud has the song only as another kind of file (the m4a of an earlier download, the new one an mp3), nothing is sent "again" and the upload keeps its own name, so the question reads "Upload Song.mp3 as well? pCloud will then have both." The pCloud file that is shown, and used when he says no, is the one most like the file in hand: the same name before the same kind of file before any other. When there is no working login, pCloud cannot be looked into before the first question, so after the "yes" the script signs in, looks, and asks about the second copy then. Do not turn "could not look" into "nothing there": that uploaded `Song (1).m4a` without a word.
- Two different files with one name given in one go: only the first is taken, and it says so. When pCloud stores an upload under another name, the line reads "done (in pCloud it is called Song (1).m4a)"; `send` asks nothing: it looks through the upload folder like `ask`, uses the very same file where it is (sub-folders too), and otherwise that line and "A song with this name is already in pCloud" are its only words about a second copy.
- Playlists: `collection_linkfiles` answers per song; 2072 means it is already in the playlist (pCloud's docs; not measured). The script says "added to", "already in" or counts both.
- The name sent to pCloud is `_cloud_name`: a straight `"` becomes the look-alike `＂`, a backslash `⧹`, and a line break a space, as in the names yt-dlp makes. What pCloud does with a `"` or a backslash inside an upload's file name was never measured, and this way it does not matter. A file name that is not valid UTF-8 is refused with a plain message (computer only; Android names are always UTF-8).
- `pcloud find` and the search in `pcloud upload` use `_search_key`, which drops accents ("garcia" finds "García"). The "already in pCloud?" match does not: it uses `name_key`.

### "Already in pCloud?" (`pcloud.py seen URL`, before the download)
- Title from YouTube's oEmbed lookup (no yt-dlp extraction, so the one-extraction rule holds), compared with the file names in the upload folder by `name_key`: NFKC, casefold, letters and digits, plus the marks written on a letter (Hindi दिल and दल must stay different words), minus the control characters yt-dlp drops. Checked against the real yt-dlp file-name cleaner on 705 titles and 20,000 made-up ones with no mismatch. oEmbed needs the link rewritten to `watch?v=ID` (`/embed/` links 404, playlist links return the playlist's title).
- Known limit: titles that differ only in signs (C♯ minor / C minor, "1+1" / "11") have the same key, so one is taken for the other. That is why it shows the name it found and asks, and never decides by itself. Do not loosen or tighten `name_key` without re-running the comparison with yt-dlp's `sanitize_filename`: a miss on his own downloads is worse than a question too many.
- It must never block a download: no title, no login, any error → carry on. Exit code 3 means "already there and not wanted again". yt-dlp's `--exec before_dl` cannot refuse a download (it downloads anyway), so do not move the check there.

### Cover pictures in pCloud's lists (MP3 since 4 Dec 2026; the result on the real account is not in yet)
- Symptom: the pCloud Android app shows the cover in the full-screen player but not in the Audio lists.
- Known: pCloud's website draws small pictures only for files whose metadata says `thumb: true`, through `getthumbslinks`; an album takes the picture of its first song that has one. `thumb` already comes back in the answer to `uploadfile` (docs). No API sets a picture on a file or playlist. pCloud's "ID3 v2.3 only" help text is about artist/album grouping, not pictures. The Android app's code was never seen; that its lists use the server's pictures and its full-screen player reads the file is inferred from the symptom.
- **Measured on the real account, 4 Dec 2026 (`pcloud covers`):** 273 songs in `/My Music`, `thumb: true` for 84. By type: mp3 84 of 212, m4a 0 of 48, opus 0 of 12, wav 0 of 1. A title or artist read from inside the file for 133 (not split by type that day; `pcloud covers` splits it now). The ten newest were all m4a from this script (16 to 30 Nov, PNG cover inside) and had none. `getthumblink` made the picture of a song with the flag and answered **1014 "Thumb can not be created from this file type."** for the newest m4a.
- **What was changed:** downloads are MP3 (`-x --audio-format mp3 --audio-quality 0`, from the same `bestaudio[ext=m4a]` source as before). yt-dlp's EmbedThumbnail runs last and writes ID3 v2.3 with one `APIC` frame: `image/jpeg`, type 3 (front cover); `--ppa "Metadata+ffmpeg_o:-id3v2_version 3"` keeps v2.3 when the cover step fails (without it that file is v2.4). This is how the old `download_audio.py` made its MP3 files, which are probably the 84 that have a picture (not checked: `pcloud covers` now names a few songs that have one). Cost: a lossy re-encode (about 2.5 s of one x86 core per 4-minute song; the phone was not timed) and about twice the size of the m4a on real music. `AUDIO_FORMAT="m4a"` in `settings.sh` is the way back; anything else than `mp3`/`m4a` is pointed out and MP3 is used.
- **Still open:** (1) whether pCloud sets `thumb` for an MP3 made this way; the next download plus `pcloud covers` shows it. (2) Whether an m4a with a **JPEG** cover would get one. The ten newest m4a carry a PNG; what the other 38 carry was not looked at, and the old podcast setup made m4a with a JPEG cover from 25 Jul 2026 on (`download_audio.py`, commit `7f3a99e`), so some of them may already be that case. 1014's "file type" wording suggests not. If it does, m4a can be the default again and the old m4a files could be fixed without re-encoding. (3) Which of the 128 MP3 files without a picture carry a cover at all.
- **`pcloud covertest` answers (1) and (2) on the real server** (built 4 Dec 2026, not yet run on the real account). It uploads the seven files of `yt2pcloud/covertest/` to a folder of their own, `/yt2pcloud cover test`: one tone and one picture as (1) mp3 + JPEG, exactly as a download is now; (2) the same with its tag in ID3 v2.4; (3) mp3 + PNG; (4) mp3 without a cover; (5) m4a + JPEG, as `AUDIO_FORMAT="m4a"` gives; (6) m4a + PNG, as downloads were until 3 Dec 2026; (7) opus + JPEG. For each it prints `picture`/`no picture` (the `thumb` mark; `getthumblink` is asked for every one as well: its answer code is shown when it makes no picture, and a note in square brackets when it disagrees with the mark) and `title`/`no title` (whether pCloud read a title or artist from inside the file). Then it removes them: `deletefile` only for the fileids its own uploads returned (and, at the start, for files in that folder with the very same name and size, left by a run that was cut short), then `deletefolder`, which pCloud refuses for a folder that is not empty. **Ask him for its output before changing the download format again.** Reading it: line 1 `picture` means the MP3 default is right; line 5 `picture` means m4a with a JPEG cover is enough, so make m4a the default again and give the old m4a files a JPEG cover without re-encoding; line 6 should say `no picture` (it is what was measured: if it does not, the test is not telling the truth about real songs); lines 2 and 3 tell whether the tag version or the picture's format matter for old MP3 files. The files are made by `yt2pcloud/tests/make_covertest_sounds.py` (the real share script and yt-dlp against a local page) and checked by the tests. In the fake pCloud, `deletefile` and `deletefolder` follow pCloud's docs and were never measured.
- **The songs already in pCloud** (48 m4a, 12 opus, 1 wav, 128 mp3 without a picture) were not touched. A design exists, nothing built: replace each m4a/opus by an MP3 copy (`ffmpeg ... -c:a libmp3lame -q:a 0 -c:v mjpeg -disposition:v:0 attached_pic -metadata:s:v comment="Cover (front)" -id3v2_version 3`; for opus `-map_metadata 0:s:a:0`), upload it, put it into the same playlists at the same place (`collection_details`, `collection_linkfiles`, `collection_move`, `collection_unlinkfiles`), and move the old file to a folder beside `/My Music`, never delete it. It replaces files in his pCloud, so it needs his yes first, and one song as a test before the rest.
- Covers are embedded as JPEG (`--convert-thumbnails jpg --ppa "ThumbnailsConvertor+ffmpeg_o:-q:v 3"`). YouTube serves WebP, which yt-dlp otherwise stores as a PNG of about 1.6 MB; the JPEG is about 120 KB. Do not crop with `crop=ih:ih` (fails on portrait pictures and loses the cover); a square crop needs `crop=min(iw\,ih):min(iw\,ih)` plus a second convertor for `.jpg` sources, and throws away the sides of the picture.
- The fake pCloud gives an upload `thumb: true` only when it is an mp3 that starts with an ID3 v2.3 tag holding a picture. That is a reading of the numbers above, not a measurement; its docstring says so. Change it when the real account shows otherwise.

## How the two halves talk
- Termux writes audio **and** a `.episodes.json` manifest into `/sdcard/Podcasts/<channel>/`. Shared storage on purpose: the files stay browsable, uploadable to the user's own drive, and deletable by the app.
- The app sends Termux a payload string: `<url>|||<folder>|||<format>` or `REFRESH:<channel_url>|||<folder>|||<format>`, parsed by `termux/termux-url-opener`.
- The app never downloads anything itself; it reads the manifests to build the Downloads tab.

## Download speed (learned the hard way)
- **One extraction per video.** Metadata extraction is the slow step on a phone (player JS + a JS challenge through Node). The old code called `extract_info` twice per video — once just to read the duration — which roughly doubled the wait. Duration comes from the single download extraction; Shorts get sorted afterwards.
- **`js_runtimes` must be passed explicitly.** yt-dlp only enables **Deno** by default. Termux ships Node, so without `js_runtimes` yt-dlp logs "No supported JavaScript runtime could be found", falls back to weaker player clients and loses formats. Node must be **v22+** or yt-dlp marks it `(unsupported)`.
- **m4a costs nothing, MP3 costs a lot — and sounds worse.** YouTube serves AAC and Opus, never MP3, so asking for MP3 is a lossy-to-lossy re-encode. `bestaudio[ext=m4a]` + `preferredcodec: "m4a"` means yt-dlp sees the file is already m4a and **skips ffmpeg entirely**. MP3 forces a full Opus→MP3 decode+encode of the whole episode (~13s CPU for a 16-min episode on x86, far worse on a phone ARM core). (yt2pcloud pays that price on purpose since 4 Dec 2026, for songs of a few minutes: on his account pCloud made list pictures only for (some) MP3 files. See "Cover pictures in pCloud's lists".)
- **`sleep_interval` only when walking a channel.** It was adding 2-5s to every single-video download for no reason.
- **Always set `socket_timeout`/`retries`/`http_chunk_size`.** Without a timeout a stalled read hangs forever; `http_chunk_size` (ranged requests) also dodges YouTube's throttling of long single-connection reads.
- **`EmbedThumbnail` DELETES the thumbnail file** unless you pass `already_have_thumbnail: True`. That is why episodes had no artwork sidecar for the app to show.
- **Never write `episodes.json` into the checkout on the phone** — it is tracked, so the next `git pull` fails. `resolve_episodes_file()` puts the index next to the audio when the output dir is outside the repo.

## Testing before a 30-minute APK build
Kivy + KivyMD 1.2.0 run headless in CI/dev containers, so app breakage is catchable in seconds:
```
xvfb-run -a -s "-screen 0 1024x768x24" env KIVY_NO_ARGS=1 KIVY_LOG_MODE=PYTHON \
  KIVY_GL_BACKEND=mock KIVY_AUDIO=mock python3 ...
```
- `KIVY_WINDOW=mock` does **not** exist in Kivy 2.3.1 — it aborts with "Unable to get a Window". Use xvfb instead.
- Kivy hijacks stdout/stderr; without `KIVY_LOG_MODE=PYTHON` tracebacks are invisible.
- Needs system packages `xvfb` and `libmtdev1`.
- `bash tests/run_all.sh` runs the linter + suite.

## Critical rules (learned the hard way)
- **KivyMD version**: Must use **1.2.0** (not 2.x). Widget names are completely different between versions. TwoLineAvatarIconListItem does NOT work in this build — use TwoLineAvatarListItem.
- **pyjnius**: Python `bytes` does NOT convert to Java `byte[]`. Must use `bytearray`. All Java String args must use `autoclass('java.lang.String')`. `Intent.createChooser` needs `cast('java.lang.CharSequence', title)`.
- **Cython**: Must pin `cython<3` in CI — pyjnius fails to compile with Cython 3.x (`long` type removed).
- **Buildozer root**: Set `BUILDOZER_WARN_ON_ROOT=0` env var in CI. Without it, buildozer silently exits with no APK.
- **FFmpeg**: p4a recipe is broken. Bundle prebuilt static binary from Tyrrrz/FFmpegBin (SHA256 verified). Set `ffmpeg_location` in yt-dlp opts.
- **Android scoped storage**: App-private files (`getExternalFilesDir`) are NOT accessible by other apps. Use MediaStore API to share files. `relative_path` needs trailing `/`. Requires API 29+.
- **StrictMode**: Must be disabled for `file://` URIs to work on Android 7+.
- **MediaPlayer**: Must call `setAudioStreamType(STREAM_MUSIC)` before `setDataSource`. Use `pause()`/`start()` for toggle, not `stop()`/`prepare()`/`start()`.
- **stdout/stderr**: Kivy on Android replaces these with non-file objects. Patch with `open(os.devnull, 'w')` before importing yt-dlp.

## Audit checklist (run before every push)
0. `bash tests/run_all.sh` — headless app smoke test + KivyMD linter + downloader tests
1. Syntax: `py_compile.compile('app/main.py', doraise=True)`
2. No KivyMD 2.x widgets (MDButton, MDTopAppBarTitle, MDListItem, MDSnackbar with MDSnackbarText)
3. All methods have try/except
4. All pyjnius calls use proper Java types (String, cast)
5. bytearray for OutputStream writes, not bytes
6. Lambda closures capture variables by value (default args)
7. Background threads for file I/O (share, download)
8. _episodes_lock for all JSON file access
9. Crash logging active (sys.excepthook)
10. No unused imports

## Build
- GitHub Actions workflow: `.github/workflows/build_apk.yml`
- Trigger: push to `app/` or workflow file, or manual dispatch
- Uses official `kivy/buildozer` cache + Tyrrrz/FFmpegBin for ffmpeg
- APK artifact uploaded on success
- Build log saved to `build-logs/latest-build.log` (readable via GitHub API)

## User's phone
- Current (Oct 2026): a Samsung. Runs `yt2pcloud/` only; the older podcast setup and the app are not installed on it. Samsung calls "Display over other apps" **Appear on top** (Termux needs it to open from the share menu).
- Previous: Motorola Edge 60, Android 14 (API 34)
- Termux (24 Oct 2026): python 3.14, `nodejs` (not `nodejs-lts`), ffmpeg, `yt-dlp[default]` with all its extras (pip installed them without trouble); yt2pcloud in `~/youtube-to-pcloud`, downloads go to Internal storage > Podcasts
- F-Droid as app store for Termux

## Repository
- Owner: epopeya123
- Branch: main
- Termux tool: download_audio.py, generate_feed.py, termux/
- Android app: app/main.py, app/buildozer.spec
- Tests: tests/ (headless, no device needed)

## Updating the phone
yt2pcloud (current): `git -C ~/youtube-to-pcloud pull && bash ~/youtube-to-pcloud/yt2pcloud/install.sh`. Re-running the
installer is also what updates yt-dlp when YouTube breaks downloads. If `pkg` or `pip` fails (Termux's mirrors have off
days) and the tools are already on the phone, the installer says so and still installs the scripts and runs the sign-in
check; it stops only when a tool is missing altogether.

Old podcast setup: `git pull` alone reaches `download_audio.py` and `generate_feed.py`. It does **not**
reach `~/bin/termux-url-opener` or `~/run_podcast_download.sh`, which `setup.sh`
copies outside the checkout — run `bash ~/youtube_podcasts/termux/update.sh` for those.
