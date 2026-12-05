"""Minimal GitHub client: REST for lists and writes, GraphQL for reading threads (it exposes
lastEditedAt, which REST does not, and the trust rule needs it). Standard library only;
urllib honours HTTPS_PROXY. Conditional requests (ETag) for lists; a 304 does not count
against the rate limit. A 401 leaves a flag that session start and doctor turn into a warning.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from . import config, util

TIMEOUT = 15
LOW_QUOTA = 300


class APIError(Exception):
    def __init__(self, status: int, msg: str):
        super().__init__("GitHub API %s: %s" % (status, msg))
        self.status = status


def repo_slug(cfg: dict) -> str:
    v = cfg.get("github_repo", "")
    if v:
        return v
    m = re.match(r"^(?:https://github\.com/|git@github\.com:)([^/]+)/([^/]+?)(?:\.git)?/?$", cfg.get("data_repo", ""))
    if not m:
        raise APIError(0, "cannot tell the GitHub repository from data_repo; set github_repo = owner/name")
    return "%s/%s" % (m.group(1), m.group(2))


class Client:
    def __init__(self, cfg: dict, host: str):
        self.cfg = cfg
        self.host = host
        self.token = cfg.get("token", "")
        self.api = cfg.get("api_url", "https://api.github.com").rstrip("/")
        self.repo = repo_slug(cfg)
        self.cache = os.path.join(config.state_dir(host), "cache")

    # ------------------------------------------------------------ transport

    def _flag(self, name: str) -> str:
        return os.path.join(self.cache, name)

    def request(self, method: str, path: str, body=None, etag: bool = False):
        """Return (status, data). With etag=True a 304 returns the cached data."""
        url = path if path.startswith("http") else self.api + path
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "agenthub",
        }
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        epath = None
        cached = None
        if etag and method == "GET":
            epath = os.path.join(self.cache, "etags", hashlib.sha1(url.encode()).hexdigest() + ".json")
            cached = util.read_json(epath)
            if cached and cached.get("etag"):
                headers["If-None-Match"] = cached["etag"]
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                status, raw, hdrs = r.status, r.read(), r.headers
        except urllib.error.HTTPError as e:
            status, raw, hdrs = e.code, e.read(), e.headers
        except (urllib.error.URLError, OSError) as e:
            raise APIError(0, "network: %s" % e)
        self._note_rate(hdrs)
        if status == 401:
            util.touch(self._flag("auth-failed"))
            raise APIError(401, "bad credentials (token expired or revoked?)")
        if status < 400:
            try:
                os.unlink(self._flag("auth-failed"))
            except OSError:
                pass
        if status == 304 and cached is not None:
            return 200, cached.get("data")
        if status >= 400:
            try:
                msg = json.loads(raw.decode()).get("message", "")
            except ValueError:
                msg = raw[:200].decode("utf-8", "replace")
            raise APIError(status, msg)
        out = json.loads(raw.decode()) if raw.strip() else None
        if epath and hdrs.get("ETag"):
            util.write_json(epath, {"etag": hdrs.get("ETag"), "data": out})
        return status, out

    def _note_rate(self, hdrs) -> None:
        try:
            rem, reset = hdrs.get("X-RateLimit-Remaining"), hdrs.get("X-RateLimit-Reset")
            if rem is not None:
                util.write_json(self._flag("rate.json"), {"remaining": int(rem), "reset": int(reset or 0)})
        except (ValueError, OSError, AttributeError):
            pass

    def quota_low(self) -> bool:
        r = util.read_json(self._flag("rate.json")) or {}
        return r.get("remaining", 5000) < LOW_QUOTA and r.get("reset", 0) > time.time()

    # ------------------------------------------------------------ REST

    def list_issues(self, state: str, since: str = "") -> list:
        """All issues (not pull requests) matching, newest update first, up to 1,000."""
        q = {"state": state, "sort": "updated", "direction": "desc", "per_page": "100"}
        if since:
            q["since"] = since
        out = []
        for page in range(1, 11):
            q["page"] = str(page)
            _, items = self.request("GET", "/repos/%s/issues?%s" % (self.repo, urllib.parse.urlencode(q)), etag=True)
            items = items or []
            out.extend(i for i in items if "pull_request" not in i)
            if len(items) < 100:
                break
        return out

    def create_issue(self, title: str, body: str, labels: list, assignees: list = ()) -> dict:
        b = {"title": title, "body": body, "labels": list(labels)}
        if assignees:
            b["assignees"] = list(assignees)
        return self.request("POST", "/repos/%s/issues" % self.repo, b)[1]

    def comment(self, number: int, body: str) -> dict:
        return self.request("POST", "/repos/%s/issues/%d/comments" % (self.repo, number), {"body": body})[1]

    def set_state(self, number: int, state: str) -> dict:
        return self.request("PATCH", "/repos/%s/issues/%d" % (self.repo, number), {"state": state})[1]

    def ensure_label(self, name: str, color: str = "ededed", description: str = "") -> None:
        done = os.path.join(self.cache, "labels", hashlib.sha1(name.encode()).hexdigest())
        if os.path.exists(done):
            return
        try:
            self.request("POST", "/repos/%s/labels" % self.repo,
                         {"name": name, "color": color, "description": description[:100]})
        except APIError as e:
            if e.status != 422:  # 422: already exists
                raise
        util.touch(done)

    # ------------------------------------------------------------ GraphQL

    def thread(self, number: int) -> dict:
        """Issue with body and the last 100 comments, each with author and lastEditedAt."""
        owner, name = self.repo.split("/", 1)
        q = ("query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){issue(number:$n){"
             "number title state url body createdAt lastEditedAt author{login} "
             "labels(first:20){nodes{name}} "
             "comments(last:100){nodes{databaseId body createdAt lastEditedAt author{login}}}}}}")
        _, data = self.request("POST", self.api + "/graphql", {"query": q, "variables": {"o": owner, "r": name, "n": number}})
        if not data or data.get("errors"):
            raise APIError(0, "graphql: %s" % (data or {}).get("errors"))
        issue = ((data.get("data") or {}).get("repository") or {}).get("issue")
        if not issue:
            raise APIError(404, "issue #%d not found" % number)
        return issue
