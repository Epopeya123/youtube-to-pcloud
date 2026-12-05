"""Make the tiny test sounds that "pcloud covertest" uploads: the files in yt2pcloud/covertest/.

    python3 yt2pcloud/tests/make_covertest_sounds.py

Only needed to make them anew (after a change to how downloads are saved, say). It needs bash, ffmpeg, yt-dlp and
mutagen, and contacts nothing but a web server it starts on this machine.

Every file is the same three-second tone with the same picture, saved the way one kind of download carries it:
the two kinds the share script makes come out of the real termux-url-opener, the others out of yt-dlp with the
options of that kind. The web page gives yt-dlp a title, an uploader and a date, as YouTube does, so the files
carry the tags a real download carries.
"""

import functools
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
YT2PCLOUD = os.path.dirname(HERE)
OUT = os.path.join(YT2PCLOUD, "covertest")

SHARE_OPTIONS = ["--no-playlist", "--ignore-errors", "-f", "bestaudio[ext=m4a]/bestaudio/best", "--add-metadata"]
JPEG_COVER = ["--embed-thumbnail", "--convert-thumbnails", "jpg", "--ppa", "ThumbnailsConvertor+ffmpeg_o:-q:v 3"]
MP3 = ["-x", "--audio-format", "mp3", "--audio-quality", "0", "--ppa", "Metadata+ffmpeg_o:-id3v2_version 3"]


def run(command, **more):
    done = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, **more)
    if done.returncode:
        sys.exit(f"{' '.join(command)}\nended with {done.returncode}:\n{done.stdout}{done.stderr}")
    return done


def main():
    tmp = tempfile.mkdtemp()
    media, downloads = os.path.join(tmp, "www"), os.path.join(tmp, "downloads")
    os.makedirs(media)
    run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=3:sample_rate=44100",
         "-ac", "2", "-c:a", "aac", "-b:a", "128k", os.path.join(media, "tone.m4a")])
    for picture in ("cover.webp", "cover.png"):  # YouTube hands out WebP; the PNG is for the kind with a PNG inside
        run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "smptebars=size=1280x720", "-frames:v", "1",
             os.path.join(media, picture)])

    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

    web = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=media))
    threading.Thread(target=web.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{web.server_address[1]}"
    for page, picture in (("song.html", "cover.webp"), ("song-png.html", "cover.png"), ("song-bare.html", None)):
        about = {"@context": "https://schema.org", "@type": "VideoObject", "name": "yt2pcloud cover test",
                 "description": "A three-second test sound for pcloud covertest.", "contentUrl": f"{base}/tone.m4a",
                 "uploadDate": "2026-12-04T12:00:00Z", "author": {"@type": "Person", "name": "yt2pcloud"}}
        if picture:
            about["thumbnailUrl"] = f"{base}/{picture}"
        with open(os.path.join(media, page), "w") as f:
            f.write("<html><head><title>yt2pcloud cover test</title>"
                    f'<script type="application/ld+json">{json.dumps(about)}</script></head><body></body></html>')

    def only_file():
        files = os.listdir(downloads)
        if len(files) != 1:
            sys.exit(f"expected one file in {downloads}, found {files}")
        return os.path.join(downloads, files[0])

    def keep(name):
        shutil.move(only_file(), os.path.join(OUT, name))

    def share_script(setting=""):
        """A download the way the phone makes it: the real share script, answered "no" to the upload."""
        settings = os.path.join(tmp, ".config", "yt2pcloud", "settings.sh")
        os.makedirs(os.path.dirname(settings), exist_ok=True)
        with open(settings, "w") as f:
            f.write(f'DOWNLOAD_DIR="{downloads}"\nYT2PCLOUD_HOME="{YT2PCLOUD}"\n{setting}\n')
        env = dict(os.environ, HOME=tmp, YT2PCLOUD_CONFIG=os.path.join(tmp, "pcloud.json"), YT2PCLOUD_SCHEME="http",
                   YT2PCLOUD_HOSTS="127.0.0.1:9", YT2PCLOUD_OEMBED="http://127.0.0.1:9/none")  # no pCloud, no YouTube
        done = subprocess.run(["bash", os.path.join(YT2PCLOUD, "termux-url-opener"), f"{base}/song.html"],
                              input="n\n\n", capture_output=True, text=True, env=env)
        if done.returncode or "Saved: " not in done.stdout:
            sys.exit(f"the share script failed:\n{done.stdout}{done.stderr}")

    def yt_dlp(page, *options):
        run(["yt-dlp", *SHARE_OPTIONS, *options, "-o", os.path.join(downloads, "%(title)s.%(ext)s"),
             f"{base}/{page}"])

    os.makedirs(OUT, exist_ok=True)
    share_script('AUDIO_FORMAT="mp3"')
    # the same file with its tag written as ID3 version 2.4 (ffmpeg's own choice when it is not told), and
    # nothing else changed: -write_id3v1 keeps the old kind of tag at the end of the file, which a download has
    run(["ffmpeg", "-loglevel", "error", "-y", "-i", only_file(), "-map", "0", "-c", "copy", "-id3v2_version", "4",
         "-write_id3v1", "1", "-metadata:s:v", "title=Album cover", "-metadata:s:v", "comment=Cover (front)",
         os.path.join(OUT, "test2-mp3-jpeg-id3v24.mp3")])
    keep("test1-mp3-jpeg.mp3")
    yt_dlp("song-png.html", *MP3, "--embed-thumbnail")
    keep("test3-mp3-png.mp3")
    yt_dlp("song-bare.html", *MP3)
    keep("test4-mp3-no-cover.mp3")
    share_script()  # the default
    keep("test5-m4a-jpeg.m4a")
    yt_dlp("song.html", "-x", "--audio-format", "m4a", "--embed-thumbnail")  # the options until 3 Dec 2026
    keep("test6-m4a-png.m4a")
    yt_dlp("song.html", "-x", "--audio-format", "opus", *JPEG_COVER)
    keep("test7-opus-jpeg.opus")

    web.shutdown()
    shutil.rmtree(tmp)
    for name in sorted(os.listdir(OUT)):
        print(f"{os.path.getsize(os.path.join(OUT, name)):>7}  {name}")
    print('Now run the tests: the class CoverTestTests checks that each file is what "pcloud covertest" calls it.')


if __name__ == "__main__":
    main()
