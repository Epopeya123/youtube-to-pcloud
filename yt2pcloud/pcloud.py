#!/usr/bin/env python3
"""Upload songs to pCloud and add them to your pCloud playlists.

    python3 pcloud.py check                    test the pCloud sign-in, and sign in again if that is needed
    python3 pcloud.py upload [FILE...]         ask whether to upload, then which playlist (no FILE: pick from a list)
    python3 pcloud.py send FILE... [-p NAME]   upload without questions, optionally into playlist NAME
    python3 pcloud.py find WORDS               is a song with these words in its name already in pCloud?
    python3 pcloud.py seen URL                 before downloading a YouTube link: is that song already in pCloud?
    python3 pcloud.py covers                   which songs does pCloud have a small picture for?
    python3 pcloud.py covertest                which kinds of song does pCloud make a small picture for? (a test)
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

VERSION = "2026.12.05"  # shown by "check", so it is clear which copy of the script a phone runs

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
COMMAND = os.environ.get("YT2PCLOUD_COMMAND") or "python3 pcloud.py"  # how to call this: "pcloud" on the phone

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

ALREADY_IN_PLAYLIST = 2072

ALREADY_THERE = 3  # exit code of "seen": the song is in pCloud and should not be downloaded again

FILE_NOT_FOUND = 2009
FOLDER_NOT_EMPTY = 2006
# getthumblink's two answers that no small picture can be made of a file: 1014 "Thumb can not be created from this
# file type." and 3001 "Could not create thumb from the given file." Its other errors say nothing about the picture.
NO_PICTURE = {1014, 3001}
# "covertest": the tiny sounds in the folder covertest/ beside this script, and what each one is.
# tests/make_covertest_sounds.py makes them: one tone, one picture, saved the way each kind of download carries it.
COVER_TEST_FOLDER = "/yt2pcloud cover test"
COVER_TEST_WAITS = (4, 6, 10)  # seconds between the four looks at the marks pCloud gave the test sounds
COVER_TEST_RETRY_WAIT = 5  # seconds before getthumblink is asked once more, after an error not about the picture
COVER_TESTS = (  # cmd_covertest speaks of the first and the fifth: keep their places
    ("test1-mp3-jpeg.mp3", "mp3, JPEG cover (a download by default)"),
    ("test2-mp3-jpeg-id3v24.mp3", "mp3, JPEG cover, tag in ID3 version 2.4"),
    ("test3-mp3-png.mp3", "mp3, PNG cover"),
    ("test4-mp3-no-cover.mp3", "mp3, no cover"),
    ("test5-m4a-jpeg.m4a", 'm4a, JPEG cover (a download with AUDIO_FORMAT="m4a")'),
    ("test6-m4a-png.m4a", "m4a, PNG cover (downloads until 3 Dec 2026)"),
    ("test7-opus-jpeg.opus", "opus, JPEG cover"),
)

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
        # True when one way of sending the password could not be used at all, whatever the
        # password: the other way is still worth its try.
        self.other_way = False
        self.http_status = None  # set when pCloud answered, but with an HTTP error and no JSON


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
        error = PCloudError(NETWORK, f"pCloud answered {method} with HTTP error {e.code}. Try again in a few minutes.")
        error.http_status = e.code
        raise error
    except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
        reason = getattr(e, "reason", None) or e
        _note(host, label, f"no answer ({reason})")
        raise PCloudError(NETWORK, f"Could not reach pCloud ({reason}). Check the internet connection.")
    except ValueError:
        _note(host, label, "unreadable answer")
        raise PCloudError(NETWORK, f"pCloud sent an unreadable answer to {method}.")
    result = data.get("result", 0)
    if isinstance(result, str) and result.strip().isdecimal():
        result = int(result)  # the number, sent as text
    if isinstance(result, bool) or not isinstance(result, int):
        _note(host, label, "unreadable answer")
        raise PCloudError(NETWORK, f"pCloud sent an unreadable answer to {method}.")
    if result != 0:
        said = data.get("error")
        said = said.strip() if isinstance(said, str) else ""
        _note(host, label, f"{result} {said}".strip())
        raise PCloudError(result, said or f"error {result}", data)
    _note(host, label, "ok")
    return data


def _multipart(fields, path, progress=None):
    """A multipart/form-data upload of path, read from disk a piece at a time.

    Returns (body, length, content type). A long recording never has to fit in memory.
    """
    boundary = uuid.uuid4().hex
    filename = _cloud_name(path)
    content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    head = b"".join(
        f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode()
        for key, value in fields.items()
    ) + (
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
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


def _cloud_name(path):
    """The name a file gets in pCloud: its own, except for the characters that cannot be sent in a name.

    A straight double quote, a backslash or a line break would garble the name on its way to pCloud.
    They become what yt-dlp itself writes for them in the names it makes: look-alikes, and a space.
    """
    name = os.path.basename(path).replace('"', "\uff02").replace("\\", "\u29f9")
    return name.replace("\r", " ").replace("\n", " ")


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
    if not sys.stdin.isatty():  # piped in by a script or a test: there is no screen to hide it from
        return _ask("pCloud password (shown as you type): " if visible else "pCloud password: ")
    if visible:
        return _read_in_sight()
    try:
        try:  # Python 3.14 and later: a star per letter, so you can see that every key press arrives
            return getpass.getpass("pCloud password (each letter shows as *): ", echo_char="*")
        except TypeError:  # an older Python, which cannot show stars
            return getpass.getpass("pCloud password (not shown): ")
    except EOFError:
        raise NoAnswer(LOGIN_FAILED, "No password could be read.")


def _read_in_sight():
    """Ask for the password with the typing shown, and leave none of it on the screen afterwards.

    It is typed on the terminal's second screen, the one a text editor uses. Leaving that screen
    takes what was typed with it, so the password is not in the lines above when the user is
    asked to copy what the screen says to Claude.
    """
    second_screen = os.name == "posix" and sys.stdout.isatty() and os.environ.get("TERM", "dumb") != "dumb"
    if second_screen:
        sys.stdout.write("\033[?1049h\033[2J\033[H")
        print("Type your pCloud password, then press Enter.")
        print("You can see it here. This page is wiped as soon as you press Enter.\n")
    try:
        typed = _ask("pCloud password (shown as you type): ")
    finally:
        if second_screen:
            sys.stdout.write("\033[?1049l")
            sys.stdout.flush()
    if second_screen:
        print("pCloud password: typed where you could see it, and wiped from the screen again.")
    return typed


def _plain_password_allowed(host):
    # The password itself may only travel encrypted (or to a test server on this machine).
    return SCHEME == "https" or host.split(":")[0] in ("127.0.0.1", "localhost")


def _is_pcloud(host):
    # pCloud's "wrong region" answer names the account's server. Follow it to pCloud only.
    return isinstance(host, str) and (host in HOSTS or host.endswith(".pcloud.com"))


def _two_factor(host, deviceid, response):
    """Finish a sign-in that needs a two-factor code. response is pCloud's 2297 answer."""
    token = response.get("token")
    if not token:
        error = PCloudError(TWO_FACTOR_NEEDED, "pCloud asked for a two-factor code but sent no login token "
                                               f"(its answer had: {', '.join(sorted(response))}).")
        error.other_way = True  # the password was right: sent the other way, the token may come with it
        raise error
    prompt = "Code from your authenticator app: "
    unsent = None  # pCloud's last word when it could not send the code in any way
    if str(response.get("tfatype")).strip() == "1":  # 1: the code is sent to your phone; 2: an app makes it
        prompt = "Login code: "
        senders = [("tfa_sendcodeviasms", "pCloud sent you a login code by SMS.")]
        if response.get("hasdevices"):  # a phone or computer where the pCloud app is signed in
            senders.append(("tfa_sendcodeviasysnotification",
                            "pCloud sent the login code as a notification from the pCloud app instead."))
        for method, sent in senders:
            try:
                _call(host, method, {"token": token}, post=True)
                print(sent)
                unsent = None
                break
            except PCloudError as e:
                if e.result == NETWORK:
                    raise
                print(f"pCloud could not send the login code ({e}).")
                unsent = e
        if unsent:
            print("If a code from pCloud reached you a moment ago, type it. If not, press Enter to stop here, "
                  "and try again later.")
    refusal = None
    for tries_left in reversed(range(SIGN_IN_TRIES)):
        try:
            code = _typed_code(prompt)
        except NoAnswer:
            if refusal:
                raise refusal  # nothing more to read: report what pCloud said about the last code
            raise
        if not code and unsent:  # no code is on its way, so there is nothing to wait for
            raise PCloudError(TWO_FACTOR_NEEDED, f"pCloud did not send a login code ({unsent}). "
                                                 f"Try again later with: {COMMAND} check")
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


_email_codes = {}  # email -> the code pCloud confirmed for it during this run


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
    refusal = None
    for tries_left in reversed(range(SIGN_IN_TRIES)):
        try:
            code = _typed_code("Code from the email: ")
        except NoAnswer:
            if refusal:
                raise refusal  # nothing more to read: report what pCloud said about the last code
            raise
        if not code:  # Enter alone: nothing to send
            refusal = refusal or PCloudError(EMAIL_CODE_NEEDED, "No code from the email was typed.")
            if not tries_left:
                raise refusal
            print("Type the code from the email, then press Enter.")
            continue
        try:
            _call(host, "user/checkemailtfacode", {"email": email, "code": code}, post=True)
            return code
        except PCloudError as e:
            if e.result in (NETWORK, TOO_MANY_TRIES) or not tries_left:
                raise
            refusal = e
            print(f"pCloud did not accept that code ({e}). Use the code from the newest email.")
    raise refusal


def _digest(host):
    """pCloud's one-time value that a password is proved with.

    When pCloud has none to give (the method answers with an error, or is gone), the error
    says other_way: the password can still be sent the way pCloud's website sends it.
    """
    try:
        digest = _call(host, "getdigest").get("digest")
        if isinstance(digest, str) and digest:
            return digest
        error = PCloudError(NETWORK, "pCloud sent no digest to prove the password with.")
    except PCloudError as e:
        if e.result == TOO_MANY_TRIES or (e.result == NETWORK and not e.http_status):
            raise  # locked out, or no connection at all: the other way would hear the same
        error = e
    error.other_way = True
    raise error


def _sign_in(host, email, password, deviceid, plain):
    """Sign in to one server, with the codes pCloud asks for on the way. Returns its answer, which holds the token."""
    # "login" is the method pCloud's own apps sign in with. It still takes the digest
    # form; general methods such as userinfo stopped accepting it (see CLAUDE.md).
    asked_for_email_code, may_restart = False, True
    while True:
        # A code from the email that pCloud confirmed earlier in this run is sent along again: a
        # second way of sending the password, or a second try at it, must not cost another email.
        params = {"getauth": 1, "username": email, "authexpire": TOKEN_LIFETIME,
                  "authinactiveexpire": TOKEN_IDLE_LIFETIME, "device": DEVICE, "deviceid": deviceid, "os": OS_ID,
                  "emailtfacode": _email_codes.get(email.lower())}
        if plain:
            params["password"] = password
        else:
            digest = _digest(host)
            params.update({"digest": digest, "passworddigest": _password_digest(email, password, digest)})
        try:
            answer = _call(host, "login", params, post=True, label="login (password)" if plain else "login (digest)")
            break
        except PCloudError as e:
            if e.result == EMAIL_CODE_NEEDED:
                if asked_for_email_code:  # pCloud confirmed the code and still asks for one: nothing more to try
                    e.final = True
                    raise
                asked_for_email_code = True
                try:
                    _email_codes[email.lower()] = _email_code(host, email)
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
                later.final = not later.other_way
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
                location = e.response.get("location")
                right_host = location.get("api") if isinstance(location, dict) else None
                others = [h for h in HOSTS if h != host]
                if _is_pcloud(right_host):
                    queue.insert(0, right_host)
                    hosts[:] = [right_host]
                elif others:  # "not here", and no readable word on where: the other servers are left
                    queue.extend(h for h in others if h not in queue)
                    hosts[:] = others
            elif e.result != LOGIN_FAILED:
                raise
            # 2000 is a wrong password, or an account that lives in the other region: try the next host.
            # In the end "wrong password" is the answer to report, not "wrong region".
            if refusal is None or e.result == LOGIN_FAILED:
                refusal = e
    raise refusal or PCloudError(NETWORK, "No pCloud server answered.")


def _about_the_password(result):
    # "Log in failed", or pCloud not finding sign-in details in what was sent (its 1000s):
    # the answers that sending the same password another way can change.
    return result == LOGIN_FAILED or 1000 <= result < 2000


def _try_password(email, password, deviceid, hosts, ways):
    """Try one typed password, one way after the other. Returns (host, answer, the way that worked).

    "digest" proves the password without sending it, as pCloud's desktop app does. "password"
    sends it, encrypted, as pCloud's website does. A wrong password and a way that pCloud has
    stopped taking get the same "no", and which way pCloud takes has changed before. So a
    password counts as refused only when every way was: one try per way and no more, because
    pCloud locks a connection out after too many tries.
    """
    refusals = []
    for way in ways:
        try:
            host, answer = _sign_in_somewhere(email, password, deviceid, hosts, way == "password")
            return host, answer, way
        except PCloudError as e:
            if e.final or not (e.other_way or _about_the_password(e.result)):
                raise  # about the account or the connection: the other way would hear the same
            refusals.append(e)
    raise next((e for e in refusals if e.result == LOGIN_FAILED), refusals[-1])


_signing_in = False  # True once this run has asked for the password: a failure then shows what was tried


def login():
    """Sign in, save the login token, and return (host, token)."""
    global _signing_in
    _signing_in = True
    config = load_config()
    deviceid = config.get("deviceid") or uuid.uuid4().hex  # the same id lets "trust this device" stick
    email = config.get("email") or ""
    visible, refusal = False, None
    servers = {}  # email -> the servers still worth asking for that account
    for attempt in range(SIGN_IN_TRIES):
        try:
            hint = f" (Enter for {email})" if email else ""
            email = _ask(f"pCloud email{hint}: ").strip() or email
            typed = _read_password(visible)
        except NoAnswer:
            if refusal:
                raise refusal  # nothing more to read: report what pCloud said about the last try
            raise
        # A keyboard adds a space after a word it suggested, and at a hidden prompt nobody sees it.
        password = typed.strip()
        if not email or not password:
            refusal = PCloudError(LOGIN_FAILED, "Both the email and the password are needed.")
            print("Both the email and the password are needed.")
            continue
        if any(unicodedata.category(ch) == "Cc" for ch in password):
            # CTRL left switched on in Termux's extra keys, or an arrow key: not worth one of pCloud's tries.
            refusal = PCloudError(LOGIN_FAILED, "The password had a key in it that is not a letter, digit or sign.")
            print("That had a key in it that is not a letter, a digit or a sign. If CTRL or ALT is lit in the row "
                  "above the keyboard, tap it to switch it off. Then type the password again.")
            continue
        # An account that signed in here before lives on the saved server: do not knock on the other one.
        same_account = email.lower() == (config.get("email") or "").lower() and config.get("host")
        hosts = servers.setdefault(email.lower(), [config["host"]] if same_account else list(HOSTS))
        # The way that worked for this account last time goes first.
        ways = ["digest", "password"]
        if same_account and config.get("signin") == "password":
            ways.reverse()
        if not all(_plain_password_allowed(h) for h in hosts):
            ways = ["digest"]
        try:
            host, answer, way = _try_password(email, password, deviceid, hosts, ways)
        except PCloudError as e:
            if e.result != LOGIN_FAILED or e.final:
                raise
            refusal = PCloudError(LOGIN_FAILED, "pCloud did not accept that email and password. If the same "
                                                "password works at my.pcloud.com, copy the lines below to Claude.")
            if attempt == SIGN_IN_TRIES - 1:
                break
            left_out = "; a space at its start or end was left out" if typed != password else ""
            length = "1 character" if len(password) == 1 else f"{len(password)} characters"
            print(f"pCloud did not accept the password for {email} (what was typed is {length} long{left_out}).")
            print("A phone keyboard can change what you type: a capital first letter, a corrected word.")
            try:
                visible = _ask("Try again and see the password while you type it? [Y/n] ").strip().lower() \
                    not in ("n", "no")
            except NoAnswer:
                raise refusal
            continue
        config = load_config()
        config.update({"host": host, "auth": answer["auth"], "email": email, "deviceid": deviceid, "signin": way,
                       "signed_in": int(time.time())})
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
        """Upload path into the upload folder. Returns (fileid, uploaded_now, the name it has in pCloud)."""
        name = _cloud_name(path)
        size = os.path.getsize(path)
        folderid = self.call("createfolderifnotexists", {"path": self.folder})["metadata"]["folderid"]
        try:
            existing = self.call("stat", {"path": self.folder.rstrip("/") + "/" + name})["metadata"]
            if existing.get("size") == size:
                return existing["fileid"], False, name
        except PCloudError as e:
            if e.result == NETWORK or e.result in LOGIN_EXPIRED:
                raise
            # anything else means it is not there yet
        result = self.call("uploadfile", {
            "folderid": folderid, "nopartial": 1, "renameifexists": 1,
            "mtime": int(os.path.getmtime(path)),
        }, upload=path, progress=progress)
        stored = result["metadata"][0]
        return stored["fileid"], True, stored.get("name") or name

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
        """Returns how many of the songs were (added, already in the playlist, refused)."""
        try:
            result = self.call("collection_linkfiles", {
                "collectionid": playlist_id, "fileids": ",".join(str(f) for f in fileids),
            })
        except PCloudError as e:
            if e.result != ALREADY_IN_PLAYLIST:
                raise
            return 0, len(fileids), 0
        if "linkresult" not in result:
            return len(fileids), 0, 0
        codes = [item.get("result", 0) for item in result.get("linkresult") or []]
        already = codes.count(ALREADY_IN_PLAYLIST)
        added = codes.count(0)
        return added, already, len(codes) - added - already

    def create_playlist(self, name, fileids):
        self.call("collection_create", {
            "name": name, "type": 1, "fileids": ",".join(str(f) for f in fileids),
        })


# --- Is it already in pCloud? ---------------------------------------------------------

def name_key(name):
    """What names are compared by: their letters and digits, with the accents and vowel signs written on them.

    yt-dlp cannot keep every character of a title in a file name ("Song: Live?" is saved
    as "Song： Live？"), so the title and the file name are compared without punctuation.
    """
    # yt-dlp turns a line break into a space and leaves out the other control characters.
    # The same here, first, so that a letter and its accent meet the same way in both.
    text = "".join(" " if ch == "\n" else ch for ch in name if ch == "\n" or (ord(ch) >= 32 and ord(ch) != 127))
    key, on_letter = [], False
    for ch in unicodedata.normalize("NFKC", text).casefold():
        if ch.isalnum():
            key.append(ch)
            on_letter = True
        elif on_letter and unicodedata.category(ch).startswith("M"):
            key.append(ch)  # a mark that belongs to the letter before it: Hindi दिल and दल are different words
        else:
            on_letter = False
    return "".join(key)


def _search_key(text):
    """For words typed by hand: like name_key, and without accents, so that "garcia" finds "García"."""
    plain = "".join(ch for ch in unicodedata.normalize("NFKD", text) if not unicodedata.combining(ch))
    return name_key(plain)


def _stem(filename):
    """A file name without its audio extension. A dot in a title ("Vol. 2") is not an extension."""
    stem, extension = os.path.splitext(filename)
    return stem if extension.lower() in AUDIO_EXTENSIONS else filename


def _song_key(filename):
    return name_key(_stem(filename))


def _is_audio(filename):
    return os.path.splitext(filename)[1].lower() in AUDIO_EXTENSIONS


def _kind(filename):
    """The kind of file a name says it is: "mp3", "m4a"."""
    return os.path.splitext(filename)[1].lower().lstrip(".")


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
        fileid, uploaded, stored = cloud.upload(path, progress if show_progress else None)
        start = "\r" if show_progress and uploaded else ""
        if not uploaded:
            print(f"  already in {cloud.folder}, using that copy")
        elif stored != _cloud_name(path):  # a file with this name was there: pCloud kept both
            print(f"{start}  done (in pCloud it is called {stored})")
        else:
            print(f"{start}  done")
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
        print(f"No audio files were found on this device. Give the file's path: {COMMAND} upload FILE")
        return []
    shown, hidden, heading = files[:15], len(files) - 15, "The newest audio files on this device:"
    while True:
        print(heading)
        for number, path in enumerate(shown, 1):
            print(f"  {number}) {os.path.basename(path)}   [{os.path.basename(os.path.dirname(path))}]")
        if hidden > 0:
            print(f"  ... and {hidden} more. Type a word from the name to find one of them.")
        choice = _ask("Number (several: 1,3), a word to search for, or Enter to cancel: ").strip()
        if not choice:
            return []
        parts = [p for p in re.split(r"[,\s]+", choice) if p]
        unknown = []
        if parts and all(p.isdecimal() for p in parts):
            unknown = [p for p in parts if not 1 <= int(p) <= len(shown)]
            if not unknown:
                return list(dict.fromkeys(shown[int(p) - 1] for p in parts))
            if len(parts) > 1:
                print(f"That number is not in the list: {', '.join(unknown)}.")
                continue
            # one number that is not in the list may be a word of a name: a year, "Track 07"
        elif parts and all(p.isdigit() for p in parts):  # digits that make no number: a raised 2, say
            unknown = [p for p in parts if not p.isdecimal() or not 1 <= int(p) <= len(shown)]
            print(f"That number is not in the list: {', '.join(unknown)}.")
            continue
        key = _search_key(choice)
        hits = [path for path in files if key and key in _search_key(os.path.basename(path))]
        if hits:
            shown, hidden, heading = hits[:15], len(hits) - 15, f"Audio files with \"{choice}\" in the name:"
        elif unknown:
            print(f"That number is not in the list: {choice}.")
        else:
            print(f"No audio file has \"{choice}\" in its name.")


def _unique(paths):
    """The paths, each file once."""
    seen, unique = set(), []
    for path in paths:
        real = os.path.realpath(path)
        if real not in seen:
            seen.add(real)
            unique.append(path)
    return unique


def _one_per_name(paths):
    """Two different files with the same name cannot be told apart in pCloud's folder: take the first only."""
    taken, kept = {}, []
    for path in paths:
        name = _cloud_name(path)
        if name in taken:
            print(f"Two of these files are called {name}. Only the one in "
                  f"{os.path.basename(os.path.dirname(os.path.abspath(taken[name])))} is taken; "
                  "upload the other one on its own if you want it as well.")
        else:
            taken[name] = path
            kept.append(path)
    return kept


def _check_names(paths):
    for path in paths:
        try:
            os.path.basename(path).encode("utf-8")
        except UnicodeError:
            raise PCloudError(0, f"pCloud cannot take the name of this file: {os.path.basename(path)!a}. "
                                 "Rename it, then try again.")


def _sort_out(paths, library):
    """Compare files on this device with what is in pCloud, and say what was found.

    Returns (same, similar, fresh): path -> the pCloud file that is the very same file,
    path -> a pCloud file with the same name, and the paths pCloud has nothing like.
    """
    same, similar, fresh = {}, {}, []
    for path in paths:
        name, size = _cloud_name(path), os.path.getsize(path)
        twins = _matches(library, _song_key(name))
        exact = next((f for f in twins if f.get("name") == name and f.get("size") == size), None)
        if exact:
            same[path] = exact
            print(f"Already in pCloud: {_describe(exact)}")
        elif twins:
            # the one most like this file: the same name before the same kind of file before any other
            twin = min(twins, key=lambda f: (f.get("name") != name, _kind(f.get("name", "")) != _kind(name)))
            similar[path] = twin
            print(f"A song with this name is already in pCloud: {_describe(twin)}")
        else:
            fresh.append(path)
    return same, similar, fresh


def _songs(count):
    return "1 song" if count == 1 else f"{count} songs"


def _these(paths):
    return os.path.basename(paths[0]) if len(paths) == 1 else f"these {len(paths)} files"


def _named(paths):
    return ", ".join(os.path.basename(path) for path in paths)


def cmd_ask(cloud, paths):
    if not paths:
        paths = _pick_files()
        if not paths:
            return
    paths = _one_per_name(_unique(paths))
    _check_names(paths)
    for path in paths:
        if not _is_audio(os.path.basename(path)):
            print(f"{os.path.basename(path)} does not look like an audio file.")
    # Is it in pCloud already? Looked up first, but only if that needs no sign-in.
    library = _library_without_asking(cloud)
    same, similar, fresh = _sort_out(paths, library or [])
    to_upload = []
    if fresh:
        if _yes(_ask(f"\nUpload {_these(fresh)} to pCloud {cloud.folder}? [y/N] ")):
            if library is None:
                # pCloud could not be asked before without signing in first. The answer was yes,
                # so sign in now and look for copies before anything is sent a second time.
                same, similar, fresh = _sort_out(fresh, cloud.library())
            to_upload = fresh
        elif not same and not similar:
            # A song the share script could not move out of its hidden work folder does not stay on the
            # phone: a download a day or more later clears that folder away, as the share script has said.
            hidden = any(folder.startswith(".yt2pcloud-work.") for path in fresh
                         for folder in os.path.dirname(os.path.abspath(path)).split(os.sep))
            print("Not uploaded." if hidden else
                  f"Not uploaded. The file{' stays' if len(fresh) == 1 else 's stay'} on the phone.")
            return
        else:
            print(f"Not uploaded: {_these(fresh)}.")
    fileids = [f["fileid"] for f in same.values()]
    if similar:
        # The same name with another size is never sent a second time without a yes of its own.
        # A song that pCloud has only as another kind of file (the m4a of an earlier download, say) was
        # never sent, and would stand beside that one under its own name: it gets a question in its own words.
        other = [path for path, twin in similar.items() if _kind(_cloud_name(path)) != _kind(twin.get("name", ""))]
        second = [path for path in similar if path not in other]
        say = _named if second and other else _these  # two questions: each says which files it is about
        for group, question, no in (
                (second, "Upload {} again, as a second copy?", "Not uploaded again."),
                (other, f"Upload {{}} as well? pCloud will then have both{' of each' if len(other) > 1 else ''}.",
                 "Not uploaded.")):
            if not group:
                continue
            if _yes(_ask(f"\n{question.format(say(group))} [y/N] ")):
                to_upload = to_upload + group
            else:
                fileids += [similar[path]["fileid"] for path in group]
                print(f"{no} Using what is already in pCloud.")
    fileids += _upload_all(cloud, to_upload)
    _choose_playlists(cloud, list(dict.fromkeys(fileids)))


def _choose_playlists(cloud, fileids, question="Add to a playlist?"):
    playlists = cloud.playlists()
    print(f"\n{question}")
    for number, playlist in enumerate(playlists, 1):
        print(f"  {number}) {playlist['name']}")
    print("  n) New playlist")
    choice = _ask("Number (several: 1,3), n, or Enter for none: ").strip().lower()
    for part in [p for p in re.split(r"[,\s]+", choice) if p]:
        if part == "n":
            name = _ask("Name of the new playlist: ").strip()
            if name:
                cloud.create_playlist(name, fileids)
                print(f"  created playlist {name}")
        elif part.isdecimal() and 1 <= int(part) <= len(playlists):
            _add_to_playlist(cloud, playlists[int(part) - 1], fileids)
        else:
            print(f"  skipped '{part}': not in the list")


def _add_to_playlist(cloud, playlist, fileids):
    """Add songs to a playlist and say how it went."""
    fileids = list(dict.fromkeys(fileids))
    added, already, refused = cloud.add_to_playlist(playlist["id"], fileids)
    name = playlist["name"]
    if added == len(fileids):
        print(f"  added to {name}")
    elif already == len(fileids):
        print(f"  already in {name}")
    elif refused == len(fileids):
        print(f"  could not add to {name}")
    else:
        parts = [f"{added} added", f"{already} already there", f"{refused} could not be added"]
        print(f"  {name}: {', '.join(part for part in parts if not part.startswith('0 '))}")


def cmd_send(cloud, paths, playlist_names):
    paths = _one_per_name(_unique(paths))
    _check_names(paths)
    playlists = cloud.playlists() if playlist_names else []
    by_name = {p["name"].casefold(): p for p in playlists}
    missing = [n for n in playlist_names if n.casefold() not in by_name]
    if missing:
        names = ", ".join(p["name"] for p in playlists) or "none"
        raise PCloudError(0, f"No playlist called {', '.join(missing)}. Your playlists: {names}.")
    # The very same file is used where it is, in whatever folder of the upload folder, and not sent again.
    same = _sort_out(paths, cloud.library())[0]
    to_upload = [p for p in paths if p not in same]
    sent = dict(zip(to_upload, _upload_all(cloud, to_upload)))
    fileids = [same[p]["fileid"] if p in same else sent[p] for p in paths]
    for name in playlist_names:
        _add_to_playlist(cloud, by_name[name.casefold()], fileids)


def cmd_find(cloud, words):
    key = _search_key(" ".join(words))
    hits = [f for f in cloud.library() if key and key in _search_key(_stem(f.get("name", "")))]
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
        print(_in_words(e))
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
    print(f"Signed in to pCloud as {info.get('email') or load_config().get('email') or 'your account'} "
          f"(server {cloud.host}).")
    lifetime = _login_lifetime(cloud)
    if lifetime:
        print(lifetime)
    songs = [f for f in cloud.library() if _is_audio(f.get("name", ""))]
    pictures = sum(1 for f in songs if f.get("thumb"))
    if not songs:
        found = "no songs yet"
    elif len(songs) == 1:
        found = f"1 song (pCloud has {'a' if pictures else 'no'} small picture for it)"
    else:
        found = f"{len(songs)} songs (pCloud has a small picture for {pictures} of them)"
    print(f"Upload folder {cloud.folder}: {found}. Playlists: {len(cloud.playlists())}.")
    print("All good.")


def _login_lifetime(cloud):
    """One line on how long the saved login will last, or None when pCloud does not tell."""
    try:
        tokens = _call(cloud.host, "listtokens", {"auth": cloud.auth, "timeformat": "timestamp"},
                       timeout=20).get("tokens") or []
        # pCloud lists every login of the account: its apps, the browser, other devices running this
        # script. Its website reads a mark, "current", on the login that is asking. pCloud's public
        # description of listtokens does not promise that mark, so without it: the login that was
        # made when this device signed in.
        mine = next((t for t in tokens if t.get("current")), None)
        if mine is None:
            signed_in = load_config().get("signed_in")
            named = [t for t in tokens if DEVICE in str(t.get("device", "")).lower()]
            if isinstance(signed_in, (int, float)) and (named or tokens):
                mine = min(named or tokens, key=lambda t: abs(int(t.get("created") or 0) - signed_in))
                if abs(int(mine.get("created") or 0) - signed_in) > 3600:
                    return None
            elif len(named) == 1:
                mine = named[0]
            else:
                return None
        return (f"This login lasts until {_day(mine['expires'])}. Unused, it would end on "
                f"{_day(mine['expires_inactive'])}; every use moves that date on.")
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
    # By kind of file: the picture, and whether pCloud could read the words inside the file at all.
    kinds = {}
    for f in songs:
        kind = _kind(f.get("name", "")) or "?"
        kinds.setdefault(kind, []).append(f)
    for kind, files in sorted(kinds.items()):
        tagged = sum(1 for f in files if f.get("title") or f.get("artist") or f.get("album"))
        print(f"  {kind}: picture for {sum(1 for f in files if f.get('thumb'))} of {len(files)}; "
              f"title or artist read from inside the file for {tagged}")
    print("The newest songs:")
    for f in songs[:10]:
        print(f"  {'picture   ' if f.get('thumb') else 'no picture'}  {_describe(f)}")
    older = with_picture[sum(1 for f in songs[:10] if f.get("thumb")):][:5]
    if older:  # which songs do have one tells where they came from
        print("The newest of the other songs that have a picture:")
        for f in older:
            print(f"  picture     {_describe(f)}")
    # The flag is pCloud's promise; ask it for a link to the picture of one song of each kind. A link is all that
    # is seen: the picture itself is not downloaded.
    samples = [("a song marked as having a picture", next(iter(with_picture), None)),
               ("a song marked as having none", next((f for f in songs if not f.get("thumb")), None))]
    for what, song in samples:
        if song is None:
            continue
        try:
            _call(cloud.host, "getthumblink", {"auth": cloud.auth, "fileid": song["fileid"], "size": "128x128"},
                  timeout=30)
            outcome = "pCloud gave a link to a small picture"
        except PCloudError as e:
            if e.result == NETWORK:
                raise
            outcome = (f"pCloud could not make one (code {e.result}: {e})" if e.result in NO_PICTURE
                       else f"pCloud's answer says nothing about the picture (code {e.result}: {e})")
        print(f"Asked pCloud for the picture of {what}: {outcome}.")


def cmd_covertest(cloud):
    """Which kinds of song does pCloud make a small picture for? Measured with tiny test sounds.

    They go into a folder of their own, pCloud's marks are read, and they are removed again. Only ever
    removed: what this run uploaded, by the number pCloud gave each file, and files in that folder with the
    very same size as a test sound and its very same name, or that name as pCloud changes it when the name is
    taken ("test1-mp3-jpeg (1).mp3"): an upload whose answer never arrived, a run that was cut short.
    """
    here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "covertest")
    paths = [os.path.join(here, name) for name, _ in COVER_TESTS]
    if not all(os.path.isfile(path) for path in paths):
        raise PCloudError(0, f"The test sounds are not in {here}. They come with this script: update it "
                             "the way the README says, then try again.")
    ours = {_cloud_name(path): os.path.getsize(path) for path in paths}
    quick = 0.01 if os.environ.get("YT2PCLOUD_COVERTEST_QUICK") else 1  # the tests do not sit through the waits
    again = f"Run {COMMAND} covertest again."
    print(f"{len(paths)} tiny test sounds go into a folder of their own in pCloud ({COVER_TEST_FOLDER}). pCloud is "
          "then asked which of them it has a small picture for, and they are removed again. Your songs are not "
          "touched. It takes about a minute.")
    folderid, uploaded, timeout = None, [], cloud.timeout
    # True from the moment the request for the folder is on its way, unless pCloud answers it with an error: with
    # no number for the folder, pCloud may have made it all the same.
    folder_asked = False
    # 1 while an upload is on its way, and after one whose answer never came (pCloud may have stored it all the
    # same) until the clean-up has looked through the folder for it.
    unanswered = 0

    def in_folder():
        contents = cloud.call("listfolder", {"folderid": folderid})["metadata"].get("contents") or []
        return [item for item in contents if not item.get("isfolder")]

    def remove(fileid):
        try:
            cloud.call("deletefile", {"fileid": fileid})
        except PCloudError as e:
            if e.result != FILE_NOT_FOUND:  # gone already is as good as removed
                raise

    def is_test_sound(item):
        """The very same size as a test sound, and its very same name or that name as pCloud changes it when an
        upload's name is taken there ("test1-mp3-jpeg (1).mp3": digits in brackets). Nothing looser."""
        name = item.get("name")
        if not isinstance(name, str):
            return False
        renamed = re.fullmatch(r"(.+) \([0-9]+\)(\.[^.]+)", name)
        if renamed and name not in ours:
            name = renamed.group(1) + renamed.group(2)
        return name in ours and ours[name] == item.get("size")

    def remove_strays():
        """Test sounds in the folder that this run has no number for."""
        strays = [item["fileid"] for item in in_folder() if "fileid" in item and is_test_sound(item)]
        for fileid in strays:
            remove(fileid)
        return len(strays)

    def look():
        """For each upload, what pCloud's list of the folder says about it: None when it is not in the list."""
        now = {item.get("fileid"): item for item in in_folder()}
        return [now.get(sent["fileid"]) for sent in uploaded]

    def marks(listed):
        return [None if item is None else bool(item.get("thumb")) for item in listed]

    def picture_link(fileid):
        """Ask pCloud for a link to the file's small picture. None when it gave one, else pCloud's error.

        An error that is not about the picture (a busy server, a fault with the login) is asked about once more,
        after a pause. Always with the login that the looks at the folder used a moment ago, never by signing in
        again: a login error here, seconds after that login worked, says nothing about the picture, and signing
        in again could ask for the password twice per test sound. A login that really ended is signed in again
        by the clean-up, which needs it to remove the test sounds.
        """
        for attempt in (1, 2):
            try:
                _call(cloud.host, "getthumblink", {"auth": cloud.auth, "fileid": fileid, "size": "128x128"},
                      timeout=30)
                return None
            except PCloudError as e:
                if e.result == NETWORK:
                    raise  # no connection: the test ends here, and the clean-up says what is left
                if e.result in NO_PICTURE or attempt == 2:
                    return e
            time.sleep(COVER_TEST_RETRY_WAIT * quick)

    try:
        cloud.call("userinfo")  # a sign-in, when one is needed, happens here: before pCloud is asked for the folder
        # Then the folder, in one request and with no sign-in in between (cloud.call could start one). An error
        # answer, a login error included, made no folder; an answer that never came or could not be read may have.
        folder_asked = True
        try:
            folderid = _call(cloud.host, "createfolderifnotexists", {"path": COVER_TEST_FOLDER, "auth": cloud.auth},
                             timeout=cloud.timeout)["metadata"]["folderid"]
        except PCloudError as e:
            folder_asked = e.result == NETWORK
            raise
        remove_strays()  # what a run that was cut short left there
        print("Uploading the test sounds ...", flush=True)
        for path in paths:
            unanswered = 1
            try:
                sent = cloud.call("uploadfile", {"folderid": folderid, "nopartial": 1, "renameifexists": 1},
                                  upload=path)["metadata"][0]
            except PCloudError as e:
                unanswered = int(e.result == NETWORK)  # an upload that pCloud refused stored nothing
                raise
            uploaded.append({**sent, "fileid": sent["fileid"]})  # without that number it could not be removed
            unanswered = 0
        # pCloud may need a while to look into a file, and not the same while for each. So its marks are read
        # four times, and only then is it asked for the pictures (asking could change the marks).
        print(f"Giving pCloud {sum(COVER_TEST_WAITS)} seconds to look at them ...", flush=True)
        looks = [look()]
        for wait in COVER_TEST_WAITS:
            time.sleep(wait * quick)
            looks.append(look())
        before, listed = looks[-2], looks[-1]
        # For each upload, the last entry that pCloud's list showed for it (None when no list showed it): a list
        # that leaves a test sound out says nothing about its mark or its title.
        last_seen = [next((found[n] for found in reversed(looks) if found[n] is not None), None)
                     for n in range(len(uploaded))]
        print(f"What pCloud made of them, {sum(COVER_TEST_WAITS)} seconds after the uploads "
              "(a small picture? the title read from inside the file?):")
        # What the mark and the answer to "a link to its picture, please" say together. A link is all that is
        # seen of a picture: it is not downloaded.
        verdicts = {(True, True): "pCloud has a small picture for it.",
                    (False, False): "pCloud has no small picture for it.",
                    (False, True): "pCloud does not mark it as having a small picture, yet gave a link to one "
                                   "when asked.",
                    (True, False): "pCloud marks it as having a small picture, but could not make one."}
        states, sentences, reasons = [], [], {}
        for (_, what), sent, item, last in zip(COVER_TESTS, uploaded, listed, last_seen):
            shown = sent if last is None else last  # in no list at all: as pCloud answered the upload
            marked, made = bool(shown.get("thumb")), None  # made stays None when the test cannot tell
            if item is None and last is None:
                note = "  [not in pCloud's list of the folder]"
                sentence = f"it was not in pCloud's list of the folder, so the test could not see it. {again}"
            elif item is None:
                note = "  [not in pCloud's last list of the folder]"
                sentence = f"it was not in pCloud's last list of the folder, so the test cannot tell. {again}"
            else:
                error = picture_link(sent["fileid"])
                if error is None:
                    made = True
                    note = ("" if marked
                            else "  [not marked as having a picture, yet pCloud gave a picture link when asked]")
                elif error.result in NO_PICTURE:
                    made = False
                    note = (f"  [marked as having a picture, but pCloud could not make it: code {error.result}]"
                            if marked else f"  (asked for one anyway: code {error.result})")
                else:
                    note = f"  (asking failed: code {error.result})"
                if error is not None:
                    reasons.setdefault(error.result, str(error))
                sentence = (verdicts[marked, made] if made is not None
                            else f"asking pCloud about its small picture failed (code {error.result}), so the "
                                 f"test cannot tell. {again}")
            states.append(None if made is None else (marked, made))
            sentences.append(sentence)
            read = shown.get("title") or shown.get("artist") or shown.get("album")
            print(f"  {'picture   ' if marked else 'no picture'}  {'title   ' if read else 'no title'}  {what}{note}")
        for code, words in reasons.items():
            print(f"Code {code} is pCloud's answer \"{words}\"")
        seconds = [sum(COVER_TEST_WAITS[:n + 1]) for n in range(len(COVER_TEST_WAITS))]
        print("How many were marked as having a picture right after the uploads, then "
              f"{', '.join(map(str, seconds[:-1]))} and {seconds[-1]} seconds later: "
              f"{', '.join(str(marks(found).count(True)) for found in looks)}.")  # what the list showed, no more
        if any(None in found for found in looks):
            print("How many were not in pCloud's list of the folder at those times (not counted above): "
                  f"{', '.join(str(found.count(None)) for found in looks)}.")
        # Only a sound that is in both of the last two lists can show whether its mark changed.
        if any(a is not None and b is not None and a != b for a, b in zip(marks(before), marks(listed))):
            print("The marks were still changing at the end, so the lines above may not be pCloud's last word.")
        print(f"The first line is the kind of file a download is by default (MP3): {sentences[0]}")
        if states[4] is None:
            print(f"The fifth line is the m4a with a JPEG cover: {sentences[4]}")
        elif states[4] == (True, True):
            print("It has one for the m4a with a JPEG cover too, so MP3 may not be needed." if states[0] == (True, True)
                  else "pCloud does have one for the m4a with a JPEG cover (the fifth line).")
    except (KeyError, IndexError, TypeError, AttributeError) as e:
        raise PCloudError(0, "pCloud answered in a way this test does not expect "
                             f"({type(e).__name__}: {e}). Copy this line to Claude.") from None
    finally:
        cloud.timeout = 30  # the clean-up must not hang for minutes when the connection is gone
        left, removed = len(uploaded), 0
        if folder_asked and folderid is None:  # pCloud may have made the folder, and its number never came
            # The folder may hold something already (a file of the owner's, what a run cut short left there): the
            # next run removes it only when nothing but test sounds is in it, so no advice to remove it by hand.
            print(f"The folder {COVER_TEST_FOLDER} may be in pCloud now. Running {COMMAND} covertest again removes "
                  "it if nothing but test sounds is in it.")
        try:
            for sent in uploaded:
                remove(sent["fileid"])
                left -= 1
                removed += 1
            if folderid is not None:
                try:
                    removed += remove_strays()  # an upload can have arrived although its answer never came
                except PCloudError as e:
                    if e.result not in NO_SUCH_FOLDER:  # gone already is as good as removed
                        raise
                unanswered = 0  # if it had arrived, it was in the folder and is removed now
            if removed:
                print("The test sounds are removed again (what is removed stays in pCloud's Trash for some days).")
            if folderid is not None:
                try:
                    cloud.call("deletefolder", {"folderid": folderid})
                except PCloudError as e:
                    if e.result == FOLDER_NOT_EMPTY:
                        print(f"The folder {COVER_TEST_FOLDER} still has something in it, so it was left in pCloud.")
                    elif e.result not in NO_SUCH_FOLDER:
                        raise
        except (PCloudError, KeyboardInterrupt, KeyError, IndexError, TypeError, AttributeError) as e:
            why = ("it was stopped" if isinstance(e, KeyboardInterrupt)
                   else _in_words(e) if isinstance(e, PCloudError)
                   else "pCloud answered in a way this test does not expect")
            # A request whose answer never came (Ctrl+C, a lost connection) may have gone through all the same: a
            # removal, or an upload that the clean-up could not look for.
            unsure = (isinstance(e, KeyboardInterrupt) or (isinstance(e, PCloudError) and e.result == NETWORK)
                      or bool(unanswered))
            left += unanswered
            if not left:
                where = f"the folder {COVER_TEST_FOLDER} {'may still be' if unsure else 'is still'} in pCloud"
            elif unsure:
                where = (f"{'up to ' if left > 1 else ''}{left} of the test sounds may still be in pCloud, "
                         f"in {COVER_TEST_FOLDER}")
            else:
                where = (f"{left} of the test sounds {'is' if left == 1 else 'are'} still in pCloud, "
                         f"in {COVER_TEST_FOLDER}")
            # No advice to remove the folder by hand: something else may be in it (see the folder line above). The
            # next run removes the test sounds and the folder, and says so when something else is in it.
            print(f"The clean-up did not finish ({why}): {where}. Running {COMMAND} covertest again removes what "
                  "is left.")
            if isinstance(e, KeyboardInterrupt):
                raise
        finally:
            cloud.timeout = timeout
    print('Copy everything from "What pCloud made of them" on to Claude.')


def _in_words(error):
    """An error as a line for the screen: pCloud's own words are marked as pCloud's."""
    return f"pCloud says: {error}" if error.response else str(error)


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
    sub.add_parser("covertest", help="which kinds of song does pCloud make a small picture for? (a test)")
    folder = sub.add_parser("folder", help="show or change the upload folder")
    folder.add_argument("path", nargs="?")
    ask = sub.add_parser("upload", aliases=["ask"], help="ask before uploading, then pick playlists")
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
        print(__doc__.strip().replace("python3 pcloud.py", COMMAND))
        return 0
    if args.command == "upload":  # "ask" is the name the share scripts use for it
        args.command = "ask"

    try:
        if args.command in ("ask", "send"):
            missing = [f for f in args.files if not os.path.isfile(f)]
            if missing:
                raise PCloudError(0, f"There is no such file on this device: {', '.join(missing)}")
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
                raise PCloudError(LOGIN_FAILED, f"Not signed in. Run: {COMMAND} check")
            info = _call(cloud.host, "userinfo", {"auth": cloud.auth})
            print(f"{info.get('email')} on {cloud.host}. Uploads go to {cloud.folder}.")
        elif args.command == "playlists":
            for playlist in cloud.playlists():
                print(f"{playlist['name']}  ({_songs(playlist.get('items') or 0)})")
        elif args.command == "covers":
            cmd_covers(cloud)
        elif args.command == "covertest":
            cmd_covertest(cloud)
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
        print(_in_words(e), file=sys.stderr)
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
