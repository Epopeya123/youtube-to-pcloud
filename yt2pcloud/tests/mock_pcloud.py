"""A small fake of the pCloud API, for testing pcloud.py without an account.

Two "regions" run on two local ports, like eapi.pcloud.com and api.pcloud.com.
The account lives in one of them. Behaviour follows docs.pcloud.com, pCloud's
own console client (2297 = two-factor needed, 2321 = wrong region) and what the
real servers answered to a made-up account on 3 December 2026:

- "login" takes username + password, or username + digest + passworddigest;
- general methods such as userinfo and listfolder no longer take the digest form:
  they answer 1000 "Log in required.", as if no login had been sent at all;
- parameters may come in the address or in a posted form;
- an unknown method is an HTTP 404, not a JSON error.

The two-factor answers (2012 wrong code, 1022 no code, 2064 too late, 2255 no more
codes) and the email-code step (2360, user/sendemailtfamail, user/checkemailtfacode,
then "login" again with emailtfacode) follow the code of pCloud's website as read on
3 December 2026. Nobody has watched the real server give those answers yet, and the
wording of their messages is a guess. The website asks whether an email code is needed
before it sends any password; whether "login" also answers 2360 before it looks at the
password is not known, so email_code_first lets the tests try both orders.

Playlists: a song that is already in a playlist is refused for that song alone with
2072, and an unknown playlist is 2065 (docs.pcloud.com, collection_linkfiles; not
measured).

The list of logins (listtokens): a login is named by the "device" that was sent when it
was made, and by the User-Agent when none was sent (docs.pcloud.com, global parameters).
pCloud's website reads a "current" mark on the login that is asking, which the public
description of listtokens does not mention; marks_current lets the tests try both.

Small pictures (a file's "thumb" mark, and getthumblink). Measured on the owner's account
on 4 December 2026 with "pcloud covers": of 273 songs, 84 of the 212 mp3 files had the
mark and none of the 48 m4a (the ten newest made by this script, with a PNG cover inside),
12 opus and 1 wav files; getthumblink gave a link to the picture of a song that had the
mark (only the link was seen: the picture itself was not downloaded) and answered 1014
"Thumb can not be created from this file type." for the newest m4a. The fake
therefore marks an uploaded file only when it is an mp3 that starts with an ID3 version 2.3
tag with a picture in it (an APIC frame), and reads the title, artist and album from that
tag. That rule is a reading of those numbers, not a measurement: which of the mp3 files
carry a picture was not seen, pCloud's help page says no more than "pCloud supports ID3
v2.3 tags only", and whether an m4a with a JPEG cover gets the mark is not known (the ten
newest m4a carry a PNG; what the other 38 carry was not looked at).

thumb_rule lets a test put another rule in its place, slow_thumbs keeps the marks out
of the first listings (for every upload, or file by file), and unmakeable makes
getthumblink refuse a file that has the mark. Whether the real server ever sets a mark
some time after the upload is not known: its docs show the mark in the answer to
uploadfile. While a mark is kept out here, getthumblink makes the picture all the same.

Removing (deletefile, deletefolder) follows docs.pcloud.com and was never measured: both
answer with the metadata of what was removed, "isdeleted" set; a folder that still holds
something is refused with 2006 "Folder is not empty."; a file that is not there is 2009.
The answer to uploadfile carries the "thumb" mark, as the example in pCloud's docs shows.

queries keeps the address part of every request, so that a test can check that no
password and no code ever travels there.

garble is for answers that no real server has given: a test puts a function there that
bends an answer out of shape (a number sent as text, a field of the wrong kind) to check
that the script ends with a plain message, or carries on, instead of crashing. When it
returns NO_ANSWER the connection is closed without a word, after the fake has done what
was asked: an upload that arrived although its answer was lost.

Keep it matching the real server.
"""

import email.parser
import email.policy
import hashlib
import json
import secrets
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

EMAIL = "nacho@example.com"
PASSWORD = "correct horse"
TFA_CODE = "123456"

AUDIO = (".m4a", ".mp3", ".opus", ".ogg", ".flac", ".wav")
NO_ANSWER = object()  # what a garble function returns to have the connection closed without an answer


def id3_frames(data):
    """The ID3 tag an mp3 file starts with: (its version, 3 or 4, [(frame name, frame content), ...]).

    (None, []) for a file that does not start with such a tag.
    """
    if len(data) < 10 or data[:3] != b"ID3" or data[3] not in (3, 4):
        return None, []

    def plain(four):  # a number written with seven bits to the byte
        return (four[0] & 127) << 21 | (four[1] & 127) << 14 | (four[2] & 127) << 7 | (four[3] & 127)

    version, pos, end = data[3], 10, min(10 + plain(data[6:10]), len(data))
    if data[5] & 0x40:  # an extended header comes before the frames
        if len(data) < 14:  # ... but the file ends before it
            return version, []
        pos += plain(data[10:14]) if version == 4 else 4 + int.from_bytes(data[10:14], "big")
    frames = []
    while pos + 10 <= end and data[pos:pos + 4].strip(b"\0"):
        size = plain(data[pos + 4:pos + 8]) if version == 4 else int.from_bytes(data[pos + 4:pos + 8], "big")
        frames.append((data[pos:pos + 4].decode("latin-1"), data[pos + 10:pos + 10 + size]))
        pos += 10 + size
    return version, frames


def id3_picture(data):
    """The picture in an mp3 file's ID3 tag: (its type, such as "image/jpeg"; its role, 3 = front cover;
    its bytes), or None when the tag holds none."""
    for name, content in id3_frames(data)[1]:
        if name != "APIC" or len(content) < 4:
            continue
        mime_end = content.find(b"\0", 1)
        if mime_end < 0 or mime_end + 2 > len(content):
            continue
        start = mime_end + 2  # the words about the picture come next, then the picture itself
        if content[0] in (1, 2):  # in UTF-16 they end with two zero bytes
            while start + 2 <= len(content) and content[start:start + 2] != b"\0\0":
                start += 2
            start += 2
        else:
            start = content.find(b"\0", start) + 1 or len(content)
        return content[1:mime_end].decode("latin-1"), content[mime_end + 1], content[start:]
    return None


def id3_text(data, frame):
    """The words of a text frame (TIT2 = title, TPE1 = artist, TALB = album), or None."""
    for name, content in id3_frames(data)[1]:
        if name == frame and content:
            codec = {0: "latin-1", 1: "utf-16", 2: "utf-16-be", 3: "utf-8"}.get(content[0], "latin-1")
            return content[1:].decode(codec, "replace").rstrip("\0") or None
    return None


class MockPCloud:
    def __init__(self, account_region="eu", tfa_type=None, wrong_region_error=2321):
        self.account_region = account_region
        self.tfa_type = tfa_type
        self.send_tfa_token = True
        self.wrong_region_error = wrong_region_error
        self.digest_login = True  # False: "login" refuses the digest form even with the right password
        self.digest_login_error = 2000  # what it answers then
        self.plain_login = True  # False: "login" refuses the password itself even when it is right
        self.login_error = None  # e.g. 4000: every sign-in is refused with this
        self.has_devices = False  # True: a pCloud app is signed in somewhere, so codes can go there too
        self.sms_error = None  # e.g. 2255: the SMS with the code cannot be sent
        self.tfa_timeouts = 0  # this many code checks answer 2064, "you took too long"
        self.email_code = None  # e.g. "424242": sign-ins also need this code, which pCloud sends by email
        self.email_code_first = True  # asked for before the password is looked at, as pCloud's website does
        self.emails_sent = 0
        self.code_error = None  # e.g. 4000: checking a two-factor or email code is refused with this
        self.digest_error = None  # 404: getdigest is gone (an HTTP error); another number: it answers that error
        self.marks_current = True  # listtokens marks the login that is asking, as pCloud's website expects
        self.garble = None  # tests of malformed answers: a function (method, answer) -> the answer to send
        self.thumb_rule = None  # a function (name, data) -> bool instead of the rule read from the owner's numbers
        self.slow_thumbs = 0  # this many listings pass before an upload's picture mark shows; or {name: that many}
        self.unmakeable = set()  # names of files that have the mark, but getthumblink refuses with 1014
        self.upload_error = None  # (how many uploads go through first, the error number of the next one)
        self.delete_error = None  # e.g. 5000: nothing can be removed; {"deletefolder": 5000}: no folder can
        self.removed = []  # the names of the files that were removed (they would be in pCloud's Trash)
        self.trusted_devices = set()
        self.digests = set()
        self.tokens = {}  # token -> what listtokens tells about it
        self.calls = []
        self.queries = []  # (method, what stood in the address after the "?") of every request
        self.folders = {"/": 0}
        self.next_id = 100
        self.files = {}  # fileid -> dict(name, size, folderid, data)
        self.collections = [
            {"id": 1, "name": "Chill", "type": "audio", "system": False, "ismine": True, "files": []},
            {"id": 2, "name": "Gym", "type": "audio", "system": False, "ismine": True, "files": []},
            {"id": 3, "name": "Most Listened", "type": "audio", "system": True, "ismine": True, "files": []},
        ]
        self.lock = threading.Lock()
        self.agent = "Python-urllib"
        self.servers = {}
        for region in ("eu", "us"):
            server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler(region))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.servers[region] = server
        self.hosts = {r: f"127.0.0.1:{s.server_address[1]}" for r, s in self.servers.items()}

    def close(self):
        for server in self.servers.values():
            server.shutdown()
            server.server_close()

    # helpers for tests
    def expire_tokens(self):
        self.tokens.clear()

    def methods(self):
        return [m for _, m, _ in self.calls]

    def sign_ins(self):
        """How each sign-in was sent: ("login", "digest"), ("userinfo", "password"), ..."""
        return [(m, "password" if "password" in p else "digest")
                for _, m, p in self.calls if m in ("login", "userinfo") and "username" in p]

    def folder_path(self, folderid):
        return next(p for p, i in self.folders.items() if i == folderid)

    def files_in(self, path):
        folderid = self.folders.get(path)
        return {f["name"]: f for f in self.files.values() if f["folderid"] == folderid}

    def add_file(self, path, data=b"x", created=None, thumb=False, tags=None):
        """Put a file straight into the fake cloud, creating its folders. Returns its id.

        thumb: pCloud can make a small picture of it. tags: what pCloud read from inside it (title, artist).
        """
        folder, _, name = path.rpartition("/")
        folder = folder or "/"
        parts = [p for p in folder.split("/") if p]
        for depth in range(1, len(parts) + 1):
            self.folders.setdefault("/" + "/".join(parts[:depth]), self._new_id())
        fileid = self._new_id()
        self.files[fileid] = {"id": fileid, "name": name, "size": len(data), "folderid": self.folders[folder],
                              "data": data, "created": created or int(time.time()), "thumb": thumb,
                              "tags": tags or {}}
        return fileid

    def playlist(self, name):
        return next(c for c in self.collections if c["name"] == name)

    # the API
    def _handler(self, region):
        mock = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _reply(self, data):
                if data is NO_ANSWER:
                    self.close_connection = True
                    return
                try:
                    if data is None:  # the real server: "404 Not Found" for a method it does not have
                        self.send_error(404)
                        return
                    body = json.dumps(data).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # the script hung up before the answer came (a test stopped it)

            def do_GET(self):
                url = urllib.parse.urlsplit(self.path)
                params = dict(urllib.parse.parse_qsl(url.query))
                mock.queries.append((url.path.strip("/"), url.query))
                self._reply(mock.handle(region, url.path.strip("/"), params, None, self.headers.get("User-Agent")))

            def do_POST(self):
                url = urllib.parse.urlsplit(self.path)
                params = dict(urllib.parse.parse_qsl(url.query))
                mock.queries.append((url.path.strip("/"), url.query))
                body = self.rfile.read(int(self.headers["Content-Length"]))
                upload = None
                if self.headers.get_content_type() == "multipart/form-data":
                    head = f"Content-Type: {self.headers['Content-Type']}\r\n\r\n".encode()
                    message = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(head + body)
                    for part in message.iter_parts():
                        name = part.get_param("name", header="content-disposition")
                        if part.get_filename() is not None:
                            upload = (part.get_filename(), part.get_payload(decode=True))
                        else:
                            params[name] = part.get_payload(decode=True).decode()
                else:  # a posted form
                    params.update(urllib.parse.parse_qsl(body.decode()))
                self._reply(mock.handle(region, url.path.strip("/"), params, upload, self.headers.get("User-Agent")))

        return Handler

    def handle(self, region, method, params, upload, agent="Python-urllib"):
        with self.lock:
            self.calls.append((region, method, params))
            self.agent = agent
            answer = self._handle(region, method, params, upload)
            return self.garble(method, answer) if self.garble and answer is not None else answer

    def _new_id(self):
        self.next_id += 1
        return self.next_id

    def _delete_error(self, method):
        return self.delete_error.get(method) if isinstance(self.delete_error, dict) else self.delete_error

    def _issue_token(self, p):
        token, now = secrets.token_hex(16), int(time.time())
        self.tokens[token] = {
            "tokenid": self._new_id(), "device": p.get("device") or self.agent, "created": now,
            "expires": now + int(p.get("authexpire", 31536000)),  # pCloud's own defaults: a year,
            "expires_inactive": now + int(p.get("authinactiveexpire", 2678400)),  # or 31 days unused
        }
        return {"result": 0, "auth": token, "email": EMAIL}

    def _password_login(self, region, method, p):
        """A sign-in with username + password or digest, on "login" or (password only) a general method."""
        if self.login_error:
            return {"result": self.login_error, "error": "Too many login tries from this IP address."}
        if region != self.account_region:
            if self.wrong_region_error == 2321:
                other = self.account_region
                return {"result": 2321, "error": "This user is on another location.",
                        "location": {"id": 2 if other == "eu" else 1, "api": self.hosts[other],
                                     "binapi": "bin." + self.hosts[other]}}
            return {"result": 2000, "error": "Log in failed."}
        known = p["username"].lower() == EMAIL
        code_needed = {"result": 2360, "error": "Verification code required.", "email": EMAIL}
        needs_code = bool(self.email_code) and p.get("emailtfacode") != self.email_code
        if known and needs_code and self.email_code_first:
            return code_needed
        if "password" in p:
            right = p["password"] == PASSWORD and self.plain_login
        else:
            if not self.digest_login:
                return {"result": self.digest_login_error, "error": "Log in failed."}
            email_hash = hashlib.sha1(p["username"].lower().encode()).hexdigest()
            expected = hashlib.sha1((PASSWORD + email_hash + p.get("digest", "")).encode()).hexdigest()
            right = p.get("digest") in self.digests and p.get("passworddigest") == expected
        if not known or not right:
            return {"result": 2000, "error": "Log in failed."}
        if needs_code:
            return code_needed
        if self.tfa_type and p.get("deviceid") not in self.trusted_devices:
            # Only "login", the method of pCloud's own client, sends the token that
            # tfa_login needs; a general method leaves it out.
            answer = {"result": 2297, "error": "Two factor authentication required."}
            if method == "login" and self.send_tfa_token:
                answer.update({"token": "tfa-token", "tfatype": self.tfa_type, "hasdevices": self.has_devices})
            return answer
        return self._issue_token(p)

    def _listing(self, path, recursive, stamp):
        folderid = self.folders[path]
        contents = []
        for sub, subid in sorted(self.folders.items()):
            if sub != "/" and sub.rpartition("/")[0] == path.rstrip("/"):
                if recursive:
                    contents.append(self._listing(sub, True, stamp))
                else:
                    contents.append({"isfolder": True, "name": sub.rsplit("/", 1)[-1], "folderid": subid})
        for f in self.files.values():
            if f["folderid"] == folderid:
                created = f.get("created") or 0
                late = f.get("late", 0)  # slow_thumbs: the mark is not there in the first listings
                f["late"] = max(late - 1, 0)
                contents.append({
                    "isfolder": False, "name": f["name"], "fileid": f["id"], "size": f["size"],
                    "parentfolderid": folderid, "category": 3 if f["name"].lower().endswith(AUDIO) else 0,
                    "created": stamp(created), "modified": stamp(created),
                    "thumb": bool(f.get("thumb")) and not late,
                    **(f.get("tags") or {}),
                })
        return {"isfolder": True, "name": path.rsplit("/", 1)[-1] or "/", "folderid": folderid,
                "contents": contents}

    def _handle(self, region, method, p, upload):
        if method == "getdigest":
            if self.digest_error == 404:
                return None
            if self.digest_error:
                return {"result": self.digest_error, "error": "Invalid method."}
            digest = secrets.token_hex(8)
            self.digests.add(digest)
            return {"result": 0, "digest": digest}

        if method == "login":
            if "username" not in p:
                return {"result": 1153, "error": "Please provide 'username'."}
            if "password" not in p and not ("digest" in p and "passworddigest" in p):
                return {"result": 1169, "error": "Please provide 'password' or 'passworddigest' and 'digest'."}
            return self._password_login(region, method, p)

        if method == "tfa_sendcodeviasms":
            if self.sms_error:
                return {"result": self.sms_error, "error": "You've reached your limit for receiving security codes."}
            return {"result": 0, "phonedata": {"countrycode": "34", "msisdn": "*******12"}}
        if method == "tfa_sendcodeviasysnotification":
            if not self.has_devices:
                return {"result": 2301, "error": "You don't have any devices with logged pCloud account."}
            return {"result": 0, "devices": [{"name": "Samsung"}]}
        if method == "tfa_login":
            if p.get("token") != "tfa-token":
                return {"result": 2000, "error": "Log in failed."}
            if not p.get("code"):
                return {"result": 1022, "error": "Please provide 'code'."}
            if self.code_error:
                return {"result": self.code_error, "error": "Too many login tries from this IP address."}
            if self.tfa_timeouts:
                self.tfa_timeouts -= 1
                return {"result": 2064, "error": "Your session timed out. Please, login again."}
            if p["code"] != TFA_CODE:
                return {"result": 2012, "error": "Incorrect security code."}
            if p.get("trustdevice") == "1" and p.get("deviceid"):
                self.trusted_devices.add(p["deviceid"])
            return self._issue_token(p)

        if method == "user/sendemailtfamail":
            self.emails_sent += 1
            return {"result": 0}
        if method == "user/checkemailtfacode":
            if self.code_error:
                return {"result": self.code_error, "error": "Too many login tries from this IP address."}
            if self.email_code and p.get("code") == self.email_code and p.get("email", "").lower() == EMAIL:
                return {"result": 0}
            return {"result": 2012, "error": "Incorrect security code."}

        known = ("userinfo", "logout", "listtokens", "createfolderifnotexists", "stat", "uploadfile", "listfolder",
                 "getthumblink", "deletefile", "deletefolder", "collection_list", "collection_linkfiles",
                 "collection_create")
        if method not in known:
            return None

        # everything else needs a login: a token, or username + password in plain text.
        # The digest form is not looked at here any more.
        if "auth" not in p:
            if "username" in p and "password" in p:
                return self._password_login(region, method, p)
            return {"result": 1000, "error": "Log in required."}
        if p["auth"] not in self.tokens or region != self.account_region:
            return {"result": 2000, "error": "Log in failed."}

        if method == "userinfo":
            return {"result": 0, "email": EMAIL}
        if method == "logout":
            self.tokens.pop(p["auth"], None)
            return {"result": 0, "auth_deleted": True}
        if method == "listtokens":
            tokens = [dict(token, current=True) if key == p["auth"] and self.marks_current else dict(token)
                      for key, token in self.tokens.items()]
            if p.get("timeformat") != "timestamp":
                for token in tokens:
                    for field in ("created", "expires", "expires_inactive"):
                        token[field] = time.strftime("%a, %d %b %Y %H:%M:%S +0000", time.gmtime(token[field]))
            return {"result": 0, "tokens": tokens}
        if method == "getthumblink":
            match = self.files.get(int(p.get("fileid", 0)))
            if not match:
                return {"result": 2009, "error": "File not found."}
            if not match.get("thumb") or match["name"] in self.unmakeable:
                return {"result": 1014, "error": "Thumb can not be created from this file type."}
            return {"result": 0, "path": f"/thumbs/{match['id']}.jpg", "hosts": ["c1.example.invalid"]}
        if method == "deletefile":
            match = self.files.get(int(p.get("fileid", 0)))
            if not match:
                return {"result": 2009, "error": "File not found."}
            if self._delete_error(method):
                return {"result": self._delete_error(method), "error": "Internal error. Try again later."}
            del self.files[match["id"]]
            self.removed.append(match["name"])
            return {"result": 0, "metadata": {"fileid": match["id"], "name": match["name"], "size": match["size"],
                                              "isfolder": False, "isdeleted": True}}
        if method == "deletefolder":
            path = next((q for q, i in self.folders.items() if i == int(p.get("folderid", -1))), None)
            if path is None:
                return {"result": 2005, "error": "Directory does not exist."}
            if path == "/":
                return {"result": 2007, "error": "Cannot delete the root folder."}
            if self.files_in(path) or any(q.startswith(path + "/") for q in self.folders):
                return {"result": 2006, "error": "Folder is not empty."}
            if self._delete_error(method):
                return {"result": self._delete_error(method), "error": "Internal error. Try again later."}
            folderid = self.folders.pop(path)
            return {"result": 0, "metadata": {"folderid": folderid, "name": path.rsplit("/", 1)[-1],
                                              "isfolder": True, "isdeleted": True}}
        if method == "createfolderifnotexists":
            path = "/" + p["path"].strip("/")
            if path not in self.folders:
                self.folders[path] = self._new_id()
            return {"result": 0, "metadata": {"folderid": self.folders[path], "isfolder": True,
                                              "name": path.rsplit("/", 1)[-1]}}
        if method == "listfolder":
            if "path" in p:
                path = "/" + p["path"].strip("/")
            else:
                path = next((q for q, i in self.folders.items() if i == int(p.get("folderid", 0))), None)
            if path not in self.folders:
                return {"result": 2005, "error": "Directory does not exist."}
            if p.get("timeformat") == "timestamp":
                def stamp(t):
                    return t
            else:
                def stamp(t):
                    return time.strftime("%a, %d %b %Y %H:%M:%S +0000", time.gmtime(t))
            return {"result": 0, "metadata": self._listing(path, bool(p.get("recursive")), stamp)}
        if method == "stat":
            folder, _, name = p["path"].rpartition("/")
            match = self.files_in(folder or "/").get(name)
            if not match:
                return {"result": 2009, "error": "File not found."}
            return {"result": 0, "metadata": {"fileid": match["id"], "name": name, "size": match["size"]}}
        if method == "uploadfile":
            name, data = upload
            folderid = int(p["folderid"])
            if self.upload_error:
                if not self.upload_error[0]:
                    return {"result": self.upload_error[1], "error": "User is over quota."}
                self.upload_error = (self.upload_error[0] - 1, self.upload_error[1])
            existing = self.files_in(self.folder_path(folderid))
            if name in existing and p.get("renameifexists"):
                stem, dot, ext = name.rpartition(".")
                n = 1
                while f"{stem} ({n}).{ext}" in existing:
                    n += 1
                name = f"{stem} ({n}).{ext}"
            fileid = self._new_id()
            thumb, tags = False, {}
            if name.lower().endswith(".mp3") and id3_frames(data)[0] == 3:  # see "Small pictures" above
                thumb = id3_picture(data) is not None
                tags = {field: words for field, frame in (("title", "TIT2"), ("artist", "TPE1"), ("album", "TALB"))
                        if (words := id3_text(data, frame))}
            if self.thumb_rule:
                thumb = bool(self.thumb_rule(name, data))
            late = self.slow_thumbs.get(name, 0) if isinstance(self.slow_thumbs, dict) else self.slow_thumbs
            self.files[fileid] = {"id": fileid, "name": name, "size": len(data), "folderid": folderid,
                                  "data": data, "mtime": p.get("mtime"), "nopartial": p.get("nopartial"),
                                  "created": int(time.time()), "thumb": thumb, "tags": tags, "late": late}
            meta = {"fileid": fileid, "name": name, "size": len(data), "parentfolderid": folderid,
                    "thumb": thumb and not late}
            return {"result": 0, "fileids": [fileid], "metadata": [meta]}
        if method == "collection_list":
            cols = [{k: v for k, v in c.items() if k != "files"} | {"items": len(c["files"])}
                    for c in self.collections if p.get("type") in (None, "1")]
            return {"result": 0, "collections": cols}
        if method == "collection_linkfiles":
            col = next((c for c in self.collections if c["id"] == int(p["collectionid"])), None)
            if col is None:
                return {"result": 2065, "error": "Collection not found."}
            results = []
            for fileid in [int(f) for f in p["fileids"].split(",")]:
                if fileid in col["files"]:
                    results.append({"fileid": fileid, "result": 2072,
                                    "message": "Could not add file to collection - already in the collection."})
                elif fileid in self.files:
                    col["files"].append(fileid)
                    results.append({"fileid": fileid, "result": 0})
                else:
                    results.append({"fileid": fileid, "result": 2009})
            return {"result": 0, "collection": {"id": col["id"], "name": col["name"]}, "linkresult": results}
        if method == "collection_create":
            files = [int(f) for f in p.get("fileids", "").split(",") if f]
            col = {"id": self._new_id(), "name": p["name"], "type": "audio", "system": False,
                   "ismine": True, "files": files}
            self.collections.append(col)
            return {"result": 0, "collection": {"id": col["id"], "name": col["name"]}}
        return None
