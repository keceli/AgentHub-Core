"""A small in-process stand-in for the GitHub API: the REST calls and the one GraphQL query
agenthub uses. Requests made with the token act as the bot account; helpers act as the human."""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BOT, HUMAN = "keceli-agents", "keceli"


def _iso(t=None):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t or time.time()))


class FakeGitHub:
    def __init__(self, token="dummy"):
        self.token = token
        self.issues = {}
        self.comments = {}
        self.labels = set()
        self.next_comment = 1000
        self.calls = []
        self.lock = threading.Lock()
        handler = self._handler()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    # ---------------------------------------------------------------- model
    def _touch(self, n):
        self.issues[n]["updated_at"] = _iso()

    def new_issue(self, title, body, labels=(), author=HUMAN, assignees=()):
        with self.lock:
            n = len(self.issues) + 1
            self.issues[n] = {"number": n, "title": title, "body": body, "state": "open",
                              "labels": [{"name": l} for l in labels], "user": {"login": author},
                              "assignees": [{"login": a} for a in assignees], "created_at": _iso(),
                              "updated_at": _iso(), "comments": 0, "html_url": "https://github.com/o/r/issues/%d" % n,
                              "edited": None}
            self.comments[n] = []
            return self.issues[n]

    def new_comment(self, n, body, author=HUMAN, edited=False):
        with self.lock:
            self.next_comment += 1
            c = {"id": self.next_comment, "body": body, "user": {"login": author}, "created_at": _iso(),
                 "edited": _iso() if edited else None}
            self.comments[n].append(c)
            self.issues[n]["comments"] += 1
            self._touch(n)
            return c

    def close_issue(self, n):
        with self.lock:
            self.issues[n]["state"] = "closed"
            self._touch(n)

    def count(self, prefix):
        return sum(1 for c in self.calls if c.startswith(prefix))

    # ---------------------------------------------------------------- HTTP
    def _handler(self):
        gh = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, status, obj=None, headers=None):
                raw = json.dumps(obj).encode() if obj is not None else b""
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("X-RateLimit-Remaining", "4999")
                self.send_header("X-RateLimit-Reset", str(int(time.time()) + 3600))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _auth(self):
                if self.headers.get("Authorization") != "Bearer " + gh.token or gh.token == "expired":
                    self._send(401, {"message": "Bad credentials"})
                    return False
                return True

            def _body(self):
                n = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(n).decode()) if n else {}

            def do_GET(self):
                gh.calls.append("GET " + self.path)
                if not self._auth():
                    return
                u = urllib.parse.urlparse(self.path)
                q = dict(urllib.parse.parse_qsl(u.query))
                if u.path == "/repos/o/r":
                    return self._send(200, {"full_name": "o/r", "permissions": {"push": True}})
                if re.match(r"^/repos/o/r/issues$", u.path):
                    with gh.lock:
                        items = [dict(i) for i in gh.issues.values()]
                    if q.get("state", "open") != "all":
                        items = [i for i in items if i["state"] == q.get("state", "open")]
                    if q.get("since"):
                        items = [i for i in items if i["updated_at"] >= q["since"]]
                    items.sort(key=lambda i: (i["updated_at"], i["number"]), reverse=True)
                    page, per = int(q.get("page", 1)), int(q.get("per_page", 30))
                    items = items[(page - 1) * per: page * per]
                    for i in items:
                        i.pop("edited", None)
                    etag = '"%s"' % hashlib.sha1(json.dumps(items, sort_keys=True).encode()).hexdigest()
                    if self.headers.get("If-None-Match") == etag:
                        gh.calls.append("304")
                        return self._send(304)
                    return self._send(200, items, {"ETag": etag})
                self._send(404, {"message": "Not Found"})

            def do_POST(self):
                gh.calls.append("POST " + self.path)
                if not self._auth():
                    return
                b = self._body()
                m = re.match(r"^/repos/o/r/issues/(\d+)/comments$", self.path)
                if self.path == "/repos/o/r/labels":
                    if len(b["name"]) > 50:
                        return self._send(422, {"message": "Validation Failed: name is too long (maximum is 50 characters)"})
                    if b["name"] in gh.labels:
                        return self._send(422, {"message": "Validation Failed: already_exists"})
                    gh.labels.add(b["name"])
                    return self._send(201, {"name": b["name"]})
                if self.path == "/repos/o/r/issues":
                    i = gh.new_issue(b["title"], b.get("body", ""), b.get("labels", []), BOT, b.get("assignees", []))
                    return self._send(201, {k: v for k, v in i.items() if k != "edited"})
                if m:
                    c = gh.new_comment(int(m.group(1)), b["body"], BOT)
                    return self._send(201, {"id": c["id"], "body": c["body"]})
                if self.path == "/graphql":
                    n = b["variables"]["n"]
                    i = gh.issues.get(n)
                    if not i:
                        return self._send(200, {"data": {"repository": {"issue": None}}})
                    node = {"number": n, "title": i["title"], "state": i["state"].upper(), "url": i["html_url"],
                            "body": i["body"], "createdAt": i["created_at"], "lastEditedAt": i["edited"],
                            "author": i["user"], "labels": {"nodes": i["labels"]},
                            "comments": {"nodes": [{"databaseId": c["id"], "body": c["body"], "createdAt": c["created_at"],
                                                    "lastEditedAt": c["edited"], "author": c["user"]}
                                                   for c in gh.comments[n][-100:]]}}
                    return self._send(200, {"data": {"repository": {"issue": node}}})
                self._send(404, {"message": "Not Found"})

            def do_PATCH(self):
                gh.calls.append("PATCH " + self.path)
                if not self._auth():
                    return
                b = self._body()
                m = re.match(r"^/repos/o/r/issues/(\d+)$", self.path)
                if m:
                    n = int(m.group(1))
                    with gh.lock:
                        gh.issues[n]["state"] = b.get("state", gh.issues[n]["state"])
                        gh._touch(n)
                    return self._send(200, {"number": n})
                self._send(404, {"message": "Not Found"})

        return H
