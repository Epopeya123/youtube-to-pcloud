#!/usr/bin/env python3
"""Upload songs to pCloud and add them to your pCloud playlists.

    python3 pcloud.py check                    test the pCloud sign-in, and sign in again if that is needed
    python3 pcloud.py ask [FILE...]            ask whether to upload, then which playlist (no FILE: pick from a list)
    python3 pcloud.py send FILE... [-p NAME]   upload without questions, optionally into playlist NAME
    python3 pcloud.py find WORDS               is a song with these words in its name already in pCloud?
    python3 pcloud.py seen URL                 before downloading a YouTube link: is that song already in pCloud?
    python3 pcloud.py covers                   which songs does pCloud have a small picture for?
    python3 pcloud.py playlists                list your playlists
    python3 pcloud.py folder [PATH]            show or change the upload folder (default: /My Music)
    python3 pcloud.py login                    sign in (saves a login token, never your password)
    python3 pcloud.py whoami                   show the saved login
    python3 pcloud.py logout                   forget the saved login

Standard library only, so it runs as-is in Termux, on Windows and on macOS.
"""

import argparse
import getpass
import hashlib
import http.client
import json
import mimetypes
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid

VERSION = "2026.12.03"  # shown by "check", so it is clear which copy of the script a phone runs

CONFIG_FILE = os.environ.get("YT2PCLOUD_CONFIG") or os.path.join(
    os.path.expanduser("~"), ".config", "yt2pcloud", "pcloud.json"
)
DEFAULT_FOLDER = "/My Music"

# Each pCloud account lives in one region, EU or US, and only that region's
# API host accepts it. Try the EU host first; a wrong guess is answered with
# error 2321, which names the right host.
HOSTS = [h for h in os.environ.get("YT2PCLOUD_HOSTS", "eapi.pcloud.com,api.pcloud.com").split(",") if h]
SCHEME = os.environ.get("YT2PCLOUD_SCHEME", "https")
OEMBED = os.environ.get("YT2PCLOUD_OEMBED", "https://www.youtube.com/oembed")
DEBUG = bool(os.environ.get("YT2PCLOUD_DEBUG"))

# A login token dies on whichever comes first: its age, or how long it went unused.
# pCloud's default for "unused" is 31 days, which is how a phone gets signed out
# by itself; ask for the longest pCloud allows for both.
TOKEN_LIFETIME = 730 * 24 * 3600  # authexpire: two years
TOKEN_IDLE_LIFETIME = 62 * 24 * 3600  # authinactiveexpire: two months without any use
DEVICE = "yt2pcloud"
OS_ID = {"win32": 5, "darwin": 6}.get(sys.platform, 7)  # pCloud's own client: 5 Windows, 6 macOS, 7 Linux
SIGN_IN_TRIES = 3

LOGIN_REQUIRED = 1000
LOGIN_FAILED = 2000
LOGIN_EXPIRED = {1000, 2000, 2094, 2095}  # "log in required/failed", "invalid token"
NO_SUCH_FOLDER = {2002, 2005}
TWO_FACTOR_NEEDED = 2297
TWO_FACTOR_TIMED_OUT = 2064  # the code came too late: the sign-in has to start again
TOO_MANY_CODES = 2255  # pCloud will not send any more codes for a while
EMAIL_NOT_CONFIRMED = 2306
EMAIL_CODE_NEEDED = 2360
WRONG_REGION = 2321
TOO_MANY_TRIES = 4000
NETWORK = -1
# A refusal of a two-factor code that typing another code cannot cure.
CODE_STEP_OVER = {NETWORK, LOGIN_REQUIRED, LOGIN_FAILED, TWO_FACTOR_TIMED_OUT, TOO_MANY_CODES, TOO_MANY_TRIES}

ALREADY_THERE = 3  # exit code of "seen": the song is in pCloud and should not be downloaded again

AUDIO_EXTENSIONS = {".m4a", ".mp3", ".opus", ".ogg", ".oga", ".flac", ".wav", ".aac", ".wma", ".aiff", ".aif",
                    ".amr", ".mka", ".weba", ".mp4", ".webm", ".3gp"}
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


class PCloudError(Exception):
    def __init__(self, result, message, response=None):
        super().__init__(message)
        self.result = result
        self.response = response or {}
        # True when a sign-in got past the password and a later step (a code) failed:
        # another server, or the password sent another way, would not do any better.
        self.final = False


class NoAnswer(PCloudError):
    """A question could not be asked: the input ended (no keyboard, or a script ran out of answers)."""


# --- HTTP ---------------------------------------------------------------------

TRACE = []  # what pCloud was asked and how it answered; never a password, a code or a token


def _note(host, what, outcome):
    TRACE.append(f"{host} {what} -> {outcome}")
    if DEBUG:
        print(f"  [{TRACE[-1]}]", file=sys.stderr)


def _call(host, method, params=None, upload=None, timeout=120, post=False, label=None, progress=None):
    """Call a pCloud API method and return its JSON. Raises PCloudError."""
    url = f"{SCHEME}://{host}/{method}"
    params = {k: v for k, v in (params or {}).items() if v is not None}
    if upload is not None:
        body, length, content_type = _multipart(params, upload, progress)
        request = urllib.request.Request(url, data=body, headers={"Content-Type": content_type,
                                                                  "Content-Length": str(length)})
    elif post:  # sign-in details travel in the body, not in the address, which servers tend to log
        request = urllib.request.Request(url, data=urllib.parse.urlencode(params).encode())
    else:
        request = urllib.request.Request(url + "?" + urllib.parse.urlencode(params))
    label = label or method
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.load(response)
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
    except urllib.error.HTTPError as e:
        _note(host, label, f"HTTP {e.code}")
        raise PCloudError(NETWORK, f"pCloud answered {method} with HTTP error {e.code}. Try again in a few minutes.")
    except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
        reason = getattr(e, "reason", None) or e
        _note(host, label, f"no answer ({reason})")
        raise PCloudError(NETWORK, f"Could not reach pCloud ({reason}). Check the internet connection.")
    except ValueError:
        _note(host, label, "unreadable answer")
        raise PCloudError(NETWORK, f"pCloud sent an unreadable answer to {method}.")
    result = data.get("result", 0)
    if result != 0:
        _note(host, label, f"{result} {data.get('error', '')}".strip())
        raise PCloudError(result, data.get("error", f"error {result}"), data)
    _note(host, label, "ok")
    return data


def _multipart(fields, path, progress=None):
    """A multipart/form-data upload of path, read from disk a piece at a time.

    Returns (body, length, content type). A long recording never has to fit in memory.
    """
    boundary = uuid.uuid4().hex
    filename = os.path.basename(path)
    quoted = filename.replace('"', "%22").replace("\r", "%0D").replace("\n", "%0A")
    content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    head = b"".join(
        f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode()
        for key, value in fields.items()
    ) + (
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{quoted}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n".encode()
    )
    tail = f"\r\n--{boundary}--\r\n".encode()
    size = os.path.getsize(path)

    def body():
        yield head
        sent = 0
        with open(path, "rb") as f:
            while sent < size:
                chunk = f.read(min(256 * 1024, size - sent))
                if not chunk:
                    raise OSError(f"{filename} got shorter while it was being uploaded")
                yield chunk
                sent += len(chunk)
                if progress:
                    progress(sent, size)
        yield tail

    return body(), len(head) + size + len(tail), f"multipart/form-data; boundary={boundary}"


# --- Saved settings -------------------------------------------------------------

def load_config():
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            config = json.load(f)
        return config if isinstance(config, dict) else {}
    except (OSError, ValueError):
        return {}


def save_config(config):
    os.makedirs(os.path.dirname(CONFIG_FILE), exist_ok=True)
    tmp = CONFIG_FILE + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # the token is private
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2)
    os.replace(tmp, CONFIG_FILE)


# --- Signing in -----------------------------------------------------------------

def _password_digest(email, password, digest):
    # pCloud's digest login: the password itself never leaves the device.
    email_hash = hashlib.sha1(email.lower().encode()).hexdigest()
    return hashlib.sha1((password + email_hash + digest).encode()).hexdigest()


def _ask(prompt):
    try:
        return input(prompt)
    except EOFError:
        raise NoAnswer(LOGIN_FAILED, "No answer could be read (is this running without a keyboard?).")


def _yes(answer):
    return answer.strip().lower() in ("y", "yes", "s", "si", "sí")


def _read_password(visible):
    if visible:
        return _ask("pCloud password (shown as you type): ")
    if not sys.stdin.isatty():  # piped in by a script or a test: there is no screen to hide it from
        return _ask("pCloud password: ")
    try:
        try:  # Python 3.14 and later: a star per letter, so you can see that every key press arrives
            return getpass.getpass("pCloud password (each letter shows as *): ", echo_char="*")
        except TypeError:  # an older Python, which cannot show stars
            return getpass.getpass("pCloud password (not shown): ")
    except EOFError:
        raise NoAnswer(LOGIN_FAILED, "No password could be read.")


def _plain_password_allowed(host):
    # The password itself may only travel encrypted (or to a test server on this machine).
    return SCHEME == "https" or host.split(":")[0] in ("127.0.0.1", "localhost")


def _two_factor(host, deviceid, response):
    """Finish a sign-in that needs a two-factor code. response is pCloud's 2297 answer."""
    token = response.get("token")
    if not token:
        raise PCloudError(TWO_FACTOR_NEEDED, "pCloud asked for a two-factor code but sent no login token "
                                             f"(its answer had: {', '.join(sorted(response))}).")
    prompt = "Code from your authenticator app: "
    if response.get("tfatype") == 1:  # 1: the code is sent to your phone; 2: an authenticator app makes it
        prompt = "Login code: "
        senders = [("tfa_sendcodeviasms", "pCloud sent you a login code by SMS.")]
        if response.get("hasdevices"):  # a phone or computer where the pCloud app is signed in
            senders.append(("tfa_sendcodeviasysnotification",
                            "pCloud sent the login code as a notification from the pCloud app instead."))
        for method, sent in senders:
            try:
                _call(host, method, {"token": token}, post=True)
                print(sent)
                break
            except PCloudError as e:
                if e.result == NETWORK:
                    raise
                print(f"pCloud could not send the login code ({e}).")
    refusal = None
    for tries_left in reversed(range(SIGN_IN_TRIES)):
        try:
            code = _typed_code(prompt)
        except NoAnswer:
            if refusal:
                raise refusal  # nothing more to read: report what pCloud said about the last code
            raise
        if not code:  # Enter alone: nothing to send
            refusal = refusal or PCloudError(TWO_FACTOR_NEEDED, "No two-factor code was typed.")
            if not tries_left:
                raise refusal
            print("Type the code, then press Enter.")
            continue
        try:
            return _call(host, "tfa_login", {
                "token": token, "code": code, "trustdevice": 1, "getauth": 1,
                "authexpire": TOKEN_LIFETIME, "authinactiveexpire": TOKEN_IDLE_LIFETIME,
                "device": DEVICE, "deviceid": deviceid, "os": OS_ID,
            }, post=True)
        except PCloudError as e:
            if e.result in CODE_STEP_OVER or not tries_left:
                raise
            refusal = e
            print(f"pCloud did not accept that code ({e}). Type the newest code.")
    raise refusal


def _typed_code(prompt):
    """A code as typed, without the spaces that apps and messages show it with."""
    return "".join(_ask(prompt).split())


def _email_code(host, email):
    """pCloud's extra check of a sign-in it does not recognise: a code sent by email.

    Returns the code once pCloud has confirmed it. Written from what pCloud's website
    does; pCloud has not yet asked this account for it (see CLAUDE.md).
    """
    try:
        _call(host, "user/sendemailtfamail", {"email": email, "os": OS_ID, "language": "en"}, post=True)
        print(f"pCloud wants to check that it is you: it sent a code by email to {email}.")
    except PCloudError as e:
        if e.result == NETWORK:
            raise
        print(f"pCloud wants a code that it sends by email ({e}). Look for a new email from pCloud.")
    for tries_left in reversed(range(SIGN_IN_TRIES)):
        code = _typed_code("Code from the email: ")
        try:
            _call(host, "user/checkemailtfacode", {"email": email, "code": code}, post=True)
            return code
        except PCloudError as e:
            if e.result in (NETWORK, TOO_MANY_TRIES) or not tries_left:
                raise
            print(f"pCloud did not accept that code ({e}). Use the code from the newest email.")


def _sign_in(host, email, password, deviceid, plain):
    """Sign in to one server, with the codes pCloud asks for on the way. Returns its answer, which holds the token."""
    # "login" is the method pCloud's own apps sign in with. It still takes the digest
    # form; general methods such as userinfo stopped accepting it (see CLAUDE.md).
    email_code, may_restart = None, True
    while True:
        params = {"getauth": 1, "username": email, "authexpire": TOKEN_LIFETIME,
                  "authinactiveexpire": TOKEN_IDLE_LIFETIME, "device": DEVICE, "deviceid": deviceid, "os": OS_ID,
                  "emailtfacode": email_code}
        if plain:
            params["password"] = password
        else:
            digest = _call(host, "getdigest")["digest"]
            params.update({"digest": digest, "passworddigest": _password_digest(email, password, digest)})
        try:
            answer = _call(host, "login", params, post=True, label="login (password)" if plain else "login (digest)")
            break
        except PCloudError as e:
            if e.result == EMAIL_CODE_NEEDED:
                if email_code:  # pCloud confirmed the code and still asks for one: nothing more to try
                    e.final = True
                    raise
                try:
                    email_code = _email_code(host, email)
                except PCloudError as later:
                    later.final = True
                    raise
                continue  # sign in again, now with the code
            if e.result != TWO_FACTOR_NEEDED:
                raise
            try:
                answer = _two_factor(host, deviceid, e.response)
                break
            except PCloudError as later:
                if later.result == TWO_FACTOR_TIMED_OUT and may_restart:
                    may_restart = False
                    print("pCloud stopped waiting for the code. Starting that step again.")
                    continue
                later.final = True
                raise
    if not answer.get("auth"):
        error = PCloudError(LOGIN_FAILED, "pCloud accepted the sign-in but sent no login token "
                                          f"(its answer had: {', '.join(sorted(answer))}).")
        error.final = True
        raise error
    return answer


def _sign_in_somewhere(email, password, deviceid, hosts, plain):
    """Try one password on the servers in turn. Returns (host, answer) or raises pCloud's refusal.

    Once pCloud names the account's server, hosts is cut down to it: later tries leave the other one alone.
    """
    queue, tried, refusal = list(hosts), set(), None
    while queue:
        host = queue.pop(0)
        if host in tried:
            continue
        tried.add(host)
        try:
            return host, _sign_in(host, email, password, deviceid, plain)
        except PCloudError as e:
            if e.final:
                raise
            if e.result == WRONG_REGION:
                right_host = (e.response.get("location") or {}).get("api")
                if right_host:
                    queue.insert(0, right_host)
                    hosts[:] = [right_host]
            elif e.result != LOGIN_FAILED:
                raise
            # 2000 is a wrong password, or an account that lives in the other region: try the next host.
            # In the end "wrong password" is the answer to report, not "wrong region".
            if refusal is None or e.result == LOGIN_FAILED:
                refusal = e
    raise refusal or PCloudError(NETWORK, "No pCloud server answered.")


def _try_password(email, password, deviceid, hosts, ways):
    """Try one typed password, one way after the other. Returns (host, answer, the way that worked).

    "digest" proves the password without sending it, as pCloud's desktop app does. "password"
    sends it, encrypted, as pCloud's website does. Which of the two pCloud takes has changed
    before, so a "no" to the digest is checked once the website's way before it is believed.
    """
    refusals = []
    for way in ways:
        plain = way == "password"
        for candidate in dict.fromkeys((password, password.strip())):  # as typed, then without stray spaces
            try:
                host, answer = _sign_in_somewhere(email, candidate, deviceid, hosts, plain)
                return host, answer, way
            except PCloudError as e:
                if e.final or e.result in (NETWORK, TOO_MANY_TRIES):
                    raise
                refusals.append(e)
                if e.result != LOGIN_FAILED:
                    break  # not a "wrong password" answer, so stray spaces are not the problem
        if plain and refusals[-1].result == LOGIN_FAILED:
            break  # the website's own way said no: that is the answer, and more tries only risk a lock-out
    raise next((e for e in refusals if e.result == LOGIN_FAILED), refusals[-1])


_signing_in = False  # True once this run has asked for the password: a failure then shows what was tried


def login():
    """Sign in, save the login token, and return (host, token)."""
    global _signing_in
    _signing_in = True
    config = load_config()
    deviceid = config.get("deviceid") or uuid.uuid4().hex  # the same id lets "trust this device" stick
    email = config.get("email") or ""
    visible, refused, refusal = False, False, None
    servers = {}  # email -> the servers still worth asking for that account
    for attempt in range(SIGN_IN_TRIES):
        try:
            hint = f" (Enter for {email})" if email else ""
            email = _ask(f"pCloud email{hint}: ").strip() or email
            password = _read_password(visible)
        except NoAnswer:
            if refusal:
                raise refusal  # nothing more to read: report what pCloud said about the last try
            raise
        if not email or not password:
            refusal = PCloudError(LOGIN_FAILED, "Both the email and the password are needed.")
            print("Both the email and the password are needed.")
            continue
        # An account that signed in here before lives on the saved server: do not knock on the other one.
        same_account = email.lower() == (config.get("email") or "").lower() and config.get("host")
        hosts = servers.setdefault(email.lower(), [config["host"]] if same_account else list(HOSTS))
        # The way that worked for this account last time goes first; after a refusal, the website's way.
        ways = ["digest", "password"]
        if refused or (same_account and config.get("signin") == "password"):
            ways.reverse()
        if not all(_plain_password_allowed(h) for h in hosts):
            ways = ["digest"]
        try:
            host, answer, way = _try_password(email, password, deviceid, hosts, ways)
        except PCloudError as e:
            if e.result != LOGIN_FAILED or e.final:
                raise
            refused = True
            refusal = PCloudError(LOGIN_FAILED, "pCloud did not accept that email and password. If the same "
                                                "password works at my.pcloud.com, copy the lines below to Claude.")
            if attempt == SIGN_IN_TRIES - 1:
                break
            spaces = ", and it starts or ends with a space" if password != password.strip() else ""
            print(f"pCloud did not accept the password for {email} "
                  f"(what was typed is {len(password)} characters long{spaces}).")
            print("A phone keyboard can change what you type: a capital first letter, a corrected word.")
            try:
                visible = _ask("Try again and see the password while you type it? [Y/n] ").strip().lower() \
                    not in ("n", "no")
            except NoAnswer:
                raise refusal
            continue
        config = load_config()
        config.update({"host": host, "auth": answer["auth"], "email": email, "deviceid": deviceid})
        if way == "digest" or ways[0] == "digest":
            # What to try first next time. The website's way only once the digest was refused for
            # a password that then worked; when it simply went first, the digest was never asked.
            config["signin"] = way
        save_config(config)
        return host, answer["auth"]
    raise refusal


# --- The things we do with pCloud --------------------------------------------------

class PCloud:
    def __init__(self):
        config = load_config()
        self.host = config.get("host")
        self.auth = config.get("auth")
        self.folder = config.get("folder", DEFAULT_FOLDER)
        self.may_ask = True  # False: never stop to ask for the password (quick checks)
        self.timeout = 120

    def call(self, method, params=None, upload=None, progress=None):
        if not self.auth:
            if not self.may_ask:
                raise PCloudError(LOGIN_REQUIRED, "Not signed in to pCloud.")
            print("You are not signed in to pCloud yet.")
            self.host, self.auth = login()
        try:
            return _call(self.host, method, {**(params or {}), "auth": self.auth}, upload, self.timeout,
                         progress=progress)
        except PCloudError as e:
            if e.result not in LOGIN_EXPIRED or not self.may_ask:
                raise
            print("Your pCloud login has expired. Sign in again.")
            self.host, self.auth = login()
            return _call(self.host, method, {**(params or {}), "auth": self.auth}, upload, self.timeout,
                         progress=progress)

    def upload(self, path, progress=None):
        """Upload path into the upload folder. Returns (fileid, uploaded_now)."""
        name = os.path.basename(path)
        size = os.path.getsize(path)
        folderid = self.call("createfolderifnotexists", {"path": self.folder})["metadata"]["folderid"]
        try:
            existing = self.call("stat", {"path": self.folder.rstrip("/") + "/" + name})["metadata"]
            if existing.get("size") == size:
                return existing["fileid"], False
        except PCloudError as e:
            if e.result == NETWORK or e.result in LOGIN_EXPIRED:
                raise
            # anything else means it is not there yet
        result = self.call("uploadfile", {
            "folderid": folderid, "nopartial": 1, "renameifexists": 1,
            "mtime": int(os.path.getmtime(path)),
        }, upload=path, progress=progress)
        return result["metadata"][0]["fileid"], True

    def library(self):
        """Every file in the upload folder and its sub-folders: pCloud's details of each, plus its "path"."""
        try:
            top = self.call("listfolder", {"path": self.folder, "recursive": 1,
                                           "timeformat": "timestamp"})["metadata"]
        except PCloudError as e:
            if e.result in NO_SUCH_FOLDER:
                return []  # nothing was ever uploaded
            raise
        files, todo = [], [(self.folder.rstrip("/"), top)]
        while todo:
            path, folder = todo.pop()
            for item in folder.get("contents") or []:
                item_path = f"{path}/{item.get('name', '')}"
                if item.get("isfolder"):
                    todo.append((item_path, item))
                else:
                    files.append({**item, "path": item_path})
        return files

    def playlists(self):
        collections = self.call("collection_list", {"type": 1}).get("collections", [])
        return [c for c in collections if not c.get("system") and c.get("ismine", True)]

    def add_to_playlist(self, playlist_id, fileids):
        result = self.call("collection_linkfiles", {
            "collectionid": playlist_id, "fileids": ",".join(str(f) for f in fileids),
        })
        return all(item.get("result", 0) == 0 for item in result.get("linkresult") or [])

    def create_playlist(self, name, fileids):
        self.call("collection_create", {
            "name": name, "type": 1, "fileids": ",".join(str(f) for f in fileids),
        })


# --- Is it already in pCloud? ---------------------------------------------------------

def name_key(name):
    """What names are compared by: only their letters and digits.

    yt-dlp cannot keep every character of a title in a file name ("Song: Live?" is saved
    as "Song： Live？"), so the title and the file name are compared without punctuation.
    """
    text = unicodedata.normalize("NFKC", name).casefold()
    return "".join(ch for ch in text if ch.isalnum())


def _song_key(filename):
    stem, extension = os.path.splitext(filename)
    return name_key(stem if extension.lower() in AUDIO_EXTENSIONS else filename)


def _is_audio(filename):
    return os.path.splitext(filename)[1].lower() in AUDIO_EXTENSIONS


def _matches(library, key):
    return [f for f in library if key and _song_key(f.get("name", "")) == key]


def _day(timestamp):
    """A pCloud time as a date: 3 Dec 2026. Raises for anything that is not a time."""
    t = time.localtime(int(timestamp))
    return f"{t.tm_mday} {MONTHS[t.tm_mon - 1]} {t.tm_year}"


NOT_A_TIME = (KeyError, TypeError, ValueError, OverflowError, OSError)


def _describe(item):
    """A pCloud file in one line: where it is, how big, when it was uploaded."""
    details = []
    if isinstance(item.get("size"), int):
        details.append(f"{item['size'] / 1e6:.1f} MB")
    try:
        details.append(f"uploaded {_day(item['created'])}")
    except NOT_A_TIME:
        pass
    where = item.get("path") or item.get("name") or "?"
    return where + (f" ({', '.join(details)})" if details else "")


def _library_without_asking(cloud):
    """The files in the upload folder, or None when pCloud cannot be asked without signing in first."""
    if not cloud.auth:
        return None
    may_ask, timeout = cloud.may_ask, cloud.timeout
    cloud.may_ask, cloud.timeout = False, 20
    try:
        return cloud.library()
    except PCloudError:
        return None
    finally:
        cloud.may_ask, cloud.timeout = may_ask, timeout


def video_id(url):
    """The video id in a YouTube link, or None for any other address."""
    try:
        parts = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    for prefix in ("www.", "m.", "music."):
        if host.startswith(prefix):
            host = host[len(prefix):]
    if host == "youtu.be":
        candidate = parts.path.strip("/").split("/")[0]
    elif host in ("youtube.com", "youtube-nocookie.com"):
        if parts.path.rstrip("/") == "/watch":
            candidate = (urllib.parse.parse_qs(parts.query).get("v") or [""])[0]
        else:
            found = re.match(r"/(?:shorts|live|embed|v)/([^/?#]+)", parts.path)
            candidate = found.group(1) if found else ""
    else:
        return None
    return candidate if re.fullmatch(r"[A-Za-z0-9_-]{11}", candidate) else None


def youtube_title(video, timeout=8):
    """A video's title from YouTube's quick lookup (oEmbed), or None. Much faster than yt-dlp."""
    query = urllib.parse.urlencode({"format": "json", "url": f"https://www.youtube.com/watch?v={video}"})
    request = urllib.request.Request(f"{OEMBED}?{query}", headers={"Accept-Language": "en",
                                                                 "User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            title = json.load(response).get("title")
        return title if isinstance(title, str) and title.strip() else None
    except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError, AttributeError):
        return None


# --- Commands ------------------------------------------------------------------------

def _upload_all(cloud, paths):
    show_progress = sys.stdout.isatty()

    def progress(sent, size):
        print(f"\r  {sent * 100 // max(size, 1)}%", end="", flush=True)

    fileids = []
    for path in paths:
        name = os.path.basename(path)
        print(f"Uploading {name} ...", flush=True)
        fileid, uploaded = cloud.upload(path, progress if show_progress else None)
        start = "\r" if show_progress and uploaded else ""
        print(f"{start}  done" if uploaded else f"  already in {cloud.folder}, using that copy")
        fileids.append(fileid)
    return fileids


def _pick_files():
    """Let the user choose audio files that are already on the device. Returns their paths."""
    home = os.path.expanduser("~")
    shared = os.path.join(home, "storage", "shared")
    folders = os.environ.get("YT2PCLOUD_PICK_DIRS")
    folders = folders.split(os.pathsep) if folders else [
        os.environ.get("YT2PCLOUD_DOWNLOAD_DIR") or "",
        os.path.join(shared, "Music"), os.path.join(shared, "Podcasts"), os.path.join(shared, "Download"),
        os.path.join(shared, "Recordings"), os.path.join(home, "downloads"),
    ]
    found = {}
    for top in [f for f in folders if f and os.path.isdir(f)]:
        for folder, subfolders, names in os.walk(top):
            depth = os.path.relpath(folder, top).count(os.sep) + 1 if folder != top else 0
            subfolders[:] = [] if depth >= 3 else [d for d in subfolders if not d.startswith(".")]
            for name in names:
                path = os.path.join(folder, name)
                if _is_audio(name) and not name.startswith("."):
                    try:
                        found[os.path.realpath(path)] = (os.path.getmtime(path), path)
                    except OSError:
                        pass
    files = [path for _, path in sorted(found.values(), reverse=True)]
    if not files:
        print("No audio files were found on this device. Give the file's path: pcloud.py ask FILE")
        return []
    shown, heading = files[:15], "The newest audio files on this device:"
    while True:
        print(heading)
        for number, path in enumerate(shown, 1):
            print(f"  {number}) {os.path.basename(path)}   [{os.path.basename(os.path.dirname(path))}]")
        choice = _ask("Number (several: 1,3), a word to search for, or Enter to cancel: ").strip()
        if not choice:
            return []
        parts = [p for p in choice.replace(" ", "").split(",") if p]
        if all(p.isdigit() for p in parts):
            picked = [shown[int(p) - 1] for p in parts if 1 <= int(p) <= len(shown)]
            if picked:
                return picked
            print("That number is not in the list.")
            continue
        key = name_key(choice)
        hits = [path for path in files if key and key in name_key(os.path.basename(path))]
        if hits:
            shown, heading = hits[:15], f"Audio files with \"{choice}\" in the name:"
        else:
            print(f"No audio file has \"{choice}\" in its name.")


def cmd_ask(cloud, paths):
    if not paths:
        paths = _pick_files()
        if not paths:
            return
    # Is it in pCloud already? Looked up first, but only if that needs no sign-in.
    library = _library_without_asking(cloud) or []
    same, similar, fresh = {}, {}, []  # path -> the pCloud file it matches
    for path in paths:
        name, size = os.path.basename(path), os.path.getsize(path)
        if not _is_audio(name):
            print(f"{name} does not look like an audio file.")
        twins = _matches(library, _song_key(name))
        exact = next((f for f in twins if f.get("name") == name and f.get("size") == size), None)
        if exact:
            same[path] = exact
            print(f"Already in pCloud: {_describe(exact)}")
        elif twins:
            similar[path] = twins[0]
            print(f"A song with this name is already in pCloud: {_describe(twins[0])}")
        else:
            fresh.append(path)

    fileids = [f["fileid"] for f in same.values()]
    to_upload = fresh + list(similar)
    if to_upload:
        what = os.path.basename(to_upload[0]) if len(to_upload) == 1 else f"these {len(to_upload)} files"
        if fresh:
            question = f"\nUpload {what} to pCloud {cloud.folder}? [y/N] "
        else:
            question = f"\nUpload {what} again, as a second copy? [y/N] "
        if _yes(_ask(question)):
            fileids += _upload_all(cloud, to_upload)
        else:
            fileids += [f["fileid"] for f in similar.values()]
            if not fileids:
                print("Not uploaded. The file stays on the phone.")
                return
            print("Not uploaded again. Using what is already in pCloud.")

    _choose_playlists(cloud, fileids)


def _choose_playlists(cloud, fileids, question="Add to a playlist?"):
    playlists = cloud.playlists()
    print(f"\n{question}")
    for number, playlist in enumerate(playlists, 1):
        print(f"  {number}) {playlist['name']}")
    print("  n) New playlist")
    choice = _ask("Number (several: 1,3), n, or Enter for none: ").strip().lower()
    for part in [p for p in choice.replace(" ", "").split(",") if p]:
        if part == "n":
            name = _ask("Name of the new playlist: ").strip()
            if name:
                cloud.create_playlist(name, fileids)
                print(f"  created playlist {name}")
        elif part.isdigit() and 1 <= int(part) <= len(playlists):
            playlist = playlists[int(part) - 1]
            if cloud.add_to_playlist(playlist["id"], fileids):
                print(f"  added to {playlist['name']}")
            else:
                print(f"  could not add to {playlist['name']} (maybe it is already there)")
        else:
            print(f"  skipped '{part}': not in the list")


def cmd_send(cloud, paths, playlist_names):
    playlists = cloud.playlists() if playlist_names else []
    by_name = {p["name"].casefold(): p for p in playlists}
    missing = [n for n in playlist_names if n.casefold() not in by_name]
    if missing:
        names = ", ".join(p["name"] for p in playlists) or "none"
        raise PCloudError(0, f"No playlist called {', '.join(missing)}. Your playlists: {names}.")
    fileids = _upload_all(cloud, paths)
    for name in playlist_names:
        playlist = by_name[name.casefold()]
        ok = cloud.add_to_playlist(playlist["id"], fileids)
        print(f"  added to {playlist['name']}" if ok else f"  could not add to {playlist['name']}")


def cmd_find(cloud, words):
    key = name_key(" ".join(words))
    hits = [f for f in cloud.library() if key and key in _song_key(f.get("name", ""))]
    for item in sorted(hits, key=lambda f: f.get("name", "").casefold()):
        print(_describe(item))
    if not hits:
        print(f"Nothing in pCloud {cloud.folder} has that in its name.")
        return 1
    return 0


def cmd_seen(cloud, url):
    """Before a download. Returns ALREADY_THERE if the song is in pCloud and is not wanted again, else 0.

    Never asks for the password and never fails: a download must not depend on this check.
    """
    video = video_id(url)
    if not video or not cloud.auth:
        return 0
    title = youtube_title(video)
    if not title:
        return 0
    cloud.may_ask, cloud.timeout = False, 20
    try:
        twins = _matches(cloud.library(), name_key(title))
    except PCloudError as e:
        if e.result in LOGIN_EXPIRED:
            print("Your pCloud login has expired: it will ask you to sign in before uploading.")
        return 0
    if not twins:
        print(f"Not in pCloud yet: {title}")
        return 0
    print(f"Already in pCloud: {_describe(twins[0])}")
    try:
        if _yes(_ask("Download it again anyway? [y/N] ")):
            return 0
        print("Not downloaded again.")
        _choose_playlists(cloud, [twins[0]["fileid"]], "Add the copy in pCloud to a playlist?")
    except NoAnswer:
        pass
    except PCloudError as e:
        print(f"pCloud: {e}")
    return ALREADY_THERE


def cmd_check(cloud):
    """Test the sign-in, signing in again if it is needed, and try what the share script needs."""
    print(f"yt2pcloud {VERSION}")
    info = None
    if cloud.auth:
        try:
            info = _call(cloud.host, "userinfo", {"auth": cloud.auth})
        except PCloudError as e:
            if e.result not in LOGIN_EXPIRED:
                raise
            print(f"The saved pCloud login no longer works (pCloud says: {e} Code {e.result}).")
    else:
        print("No pCloud login is saved on this device.")
    if info is None:
        print("Sign in now.")
        cloud.host, cloud.auth = login()
        info = _call(cloud.host, "userinfo", {"auth": cloud.auth})
    print(f"Signed in to pCloud as {info.get('email')} (server {cloud.host}).")
    lifetime = _login_lifetime(cloud)
    if lifetime:
        print(lifetime)
    songs = [f for f in cloud.library() if _is_audio(f.get("name", ""))]
    pictures = sum(1 for f in songs if f.get("thumb"))
    print(f"Upload folder {cloud.folder}: {len(songs)} songs (pCloud has a small picture for {pictures} of them). "
          f"Playlists: {len(cloud.playlists())}.")
    print("All good.")


def _login_lifetime(cloud):
    """One line on how long the saved login will last, or None when pCloud does not tell."""
    try:
        tokens = _call(cloud.host, "listtokens", {"auth": cloud.auth, "timeformat": "timestamp"},
                       timeout=20).get("tokens") or []
        mine = [t for t in tokens if t.get("current")] or \
               [t for t in tokens if DEVICE in str(t.get("device", "")).lower()]
        newest = max(mine, key=lambda t: int(t.get("created") or 0))
        return (f"This login lasts until {_day(newest['expires'])}. Unused, it would end on "
                f"{_day(newest['expires_inactive'])}; every use moves that date on.")
    except (PCloudError, AttributeError, *NOT_A_TIME):
        return None  # only a courtesy line: never in the way of the check


def cmd_covers(cloud):
    """Which songs does pCloud have a small picture (a thumbnail) for? Only reads, changes nothing."""
    songs = sorted((f for f in cloud.library() if _is_audio(f.get("name", ""))),
                   key=lambda f: f.get("created") if isinstance(f.get("created"), int) else 0, reverse=True)
    if not songs:
        print(f"No songs in pCloud {cloud.folder} yet.")
        return
    with_picture = [f for f in songs if f.get("thumb")]
    print(f"Songs in pCloud {cloud.folder}: {len(songs)}. pCloud has a small picture for {len(with_picture)}.")
    kinds = {}
    for f in songs:
        kind = os.path.splitext(f.get("name", ""))[1].lower().lstrip(".") or "?"
        kinds.setdefault(kind, []).append(bool(f.get("thumb")))
    for kind, flags in sorted(kinds.items()):
        print(f"  {kind}: {sum(flags)} of {len(flags)}")
    tagged = sum(1 for f in songs if f.get("title") or f.get("artist") or f.get("album"))
    print(f"pCloud read a title or artist from inside the file for {tagged} of them.")
    print("The newest songs:")
    for f in songs[:10]:
        print(f"  {'picture   ' if f.get('thumb') else 'no picture'}  {_describe(f)}")
    # The flag is pCloud's promise; ask it to really make one picture of each kind.
    samples = [("a song marked as having a picture", next(iter(with_picture), None)),
               ("a song marked as having none", next((f for f in songs if not f.get("thumb")), None))]
    for what, song in samples:
        if song is None:
            continue
        try:
            _call(cloud.host, "getthumblink", {"auth": cloud.auth, "fileid": song["fileid"], "size": "128x128"},
                  timeout=30)
            outcome = "pCloud made the picture"
        except PCloudError as e:
            if e.result == NETWORK:
                raise
            outcome = f"pCloud could not make one (code {e.result}: {e})"
        print(f"Asked pCloud for the picture of {what}: {outcome}.")


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:  # song titles can have characters a Windows console cannot print
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(description="Upload songs to pCloud and add them to playlists.")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("check", help="test the pCloud sign-in, and sign in again if needed")
    sub.add_parser("login", help="sign in")
    sub.add_parser("logout", help="forget the saved login")
    sub.add_parser("whoami", help="show the saved login")
    sub.add_parser("playlists", help="list your playlists")
    sub.add_parser("covers", help="which songs does pCloud have a small picture for?")
    folder = sub.add_parser("folder", help="show or change the upload folder")
    folder.add_argument("path", nargs="?")
    ask = sub.add_parser("ask", aliases=["upload"], help="ask before uploading, then pick playlists")
    ask.add_argument("files", nargs="*", help="leave out to pick from the newest audio files on the device")
    send = sub.add_parser("send", help="upload without questions")
    send.add_argument("files", nargs="+")
    send.add_argument("-p", "--playlist", action="append", default=[], help="playlist to add to (repeatable)")
    find = sub.add_parser("find", help="look for a song in the upload folder by words of its name")
    find.add_argument("words", nargs="+")
    seen = sub.add_parser("seen", help="before a download: is this YouTube link already in pCloud?")
    seen.add_argument("url")
    args = parser.parse_args(argv)
    if not args.command:  # just "pcloud": show what it can do
        print(__doc__.strip())
        return 0
    if args.command == "upload":
        args.command = "ask"

    try:
        if args.command in ("ask", "send"):
            missing = [f for f in args.files if not os.path.isfile(f)]
            if missing:
                raise PCloudError(0, f"File not found: {', '.join(missing)}")
        cloud = PCloud()
        if args.command == "check":
            cmd_check(cloud)
        elif args.command == "login":
            host, _ = login()
            print(f"Signed in ({host}). Uploads go to {cloud.folder}.")
        elif args.command == "logout":
            if cloud.auth:
                try:
                    _call(cloud.host, "logout", {"auth": cloud.auth})
                except PCloudError:
                    pass
            config = load_config()
            config.pop("auth", None)
            save_config(config)
            print("Logged out.")
        elif args.command == "whoami":
            if not cloud.auth:
                raise PCloudError(LOGIN_FAILED, "Not signed in. Run: python3 pcloud.py check")
            info = _call(cloud.host, "userinfo", {"auth": cloud.auth})
            print(f"{info.get('email')} on {cloud.host}. Uploads go to {cloud.folder}.")
        elif args.command == "playlists":
            for playlist in cloud.playlists():
                print(f"{playlist['name']}  ({playlist.get('items', 0)} songs)")
        elif args.command == "covers":
            cmd_covers(cloud)
        elif args.command == "folder":
            if args.path:
                path = "/" + args.path.strip("/")
                config = load_config()
                config["folder"] = path
                save_config(config)
                print(f"Uploads now go to {path}")
            else:
                print(cloud.folder)
        elif args.command == "ask":
            cmd_ask(cloud, args.files)
        elif args.command == "send":
            cmd_send(cloud, args.files, args.playlist)
        elif args.command == "find":
            return cmd_find(cloud, args.words)
        elif args.command == "seen":
            return cmd_seen(cloud, args.url)
    except PCloudError as e:
        if args.command == "seen":
            return 0  # never in the way of a download
        print(f"pCloud: {e}", file=sys.stderr)
        if e.result == TOO_MANY_TRIES:
            print("pCloud is refusing sign-ins from this connection for now, after too many tries. Wait an hour, "
                  "or switch between Wi-Fi and mobile data, then try again.", file=sys.stderr)
        elif e.result == EMAIL_NOT_CONFIRMED:
            print("pCloud wants the email address of this account confirmed first. Sign in at my.pcloud.com "
                  "in the browser, do what it asks there, then try again.", file=sys.stderr)
        if (args.command in ("check", "login") or _signing_in) and TRACE:
            print("\nWhat was tried (no password in it, safe to copy to Claude):", file=sys.stderr)
            print(f"  yt2pcloud {VERSION}, Python {sys.version.split()[0]}, {sys.platform}", file=sys.stderr)
            for line in TRACE:
                print(f"  {line}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print()
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
