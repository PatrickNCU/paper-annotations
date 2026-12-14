"""Serve the review page locally so its 儲存 button can actually save.

A page opened from disk cannot write a file or start a program -- that is the
browser's security model, not a gap in this tool. This is the smallest thing
that closes it: a local HTTP server that hands out the review page and accepts
its highlights back, writing them into notes/marks/ and rebuilding the page.

    python serve.py <work> [--port 8975] [--no-open]
    python serve.py <work> --launcher        # 只放一個點兩下就能開的啟動器
    python serve.py --library [<起點>]        # 登記簿裡的每一篇，加上書房頁
    python serve.py --library --host 100.x.y.z   # 手機也連得到（見下）

Without it everything still works; highlights simply stay in the browser until
they are copied out by hand, and grading is unavailable (docs/adr/0003).

Safety, in the order it matters:

  * Bound to 127.0.0.1 unless --host says otherwise, and that is the whole
    protection in the default case: nothing outside this machine can reach it.
    Passing --host gives that protection up on purpose -- the reader wants his
    phone in -- so every request then has to carry a key (see _gate). Prefer a
    concrete address the tailnet owns over 0.0.0.0: 0.0.0.0 also answers the
    café wifi, and then the key is the only thing between them and the notes.
  * Each paper is mounted under /p/<slug>/ and resolved inside ITS OWN root.
    There is deliberately no shared root: commonpath over papers scattered
    across a disk collapses to the drive letter, which would put everything on
    the machine behind an HTTP server.
  * Writes are confined to notes/, and filenames are generated here. A request
    names a paper by slug, looked up in a table built at startup; nothing in a
    request is ever used as a path.
  * Saving requires a custom header carrying a token minted at startup. A page
    on another origin cannot send a custom header without a CORS preflight,
    and the preflight is refused; it cannot read the token either, because no
    CORS headers are sent anywhere.
  * On loopback, a request has to be addressed to this machine by name
    (Host: 127.0.0.1 / localhost / [::1]). Without that, any web page the
    reader visits can point a domain of its own at 127.0.0.1 (DNS rebinding):
    its requests then arrive with its own name as Host and Origin, pass the
    same-origin check, and read the token like the real page does. Off
    loopback the key is the gate instead -- that page never holds the cookie.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import webbrowser
from functools import partial
from http.cookies import CookieError, SimpleCookie
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse, urlsplit

from datetime import date

from . import (
    actions, annotate, checks, cli, icon, library, marks as marklib, notes, remind,
    srs, translation, workspace,
)

cli.bootstrap()

# The CLI wrappers in scripts/ are what launchers and the rebuild subprocess
# invoke -- pa/ is an implementation detail nothing outside may point at.
SCRIPTS = Path(__file__).resolve().parent.parent
ASSETS = Path(__file__).resolve().parent / "assets"
MAX_BODY = 4 << 20  # a paper's worth of highlights is kilobytes; this is slack

# Addresses that cannot be reached from another machine. Binding to one of
# these is what makes the default setup safe without a key.
LOOPBACK = ("127.0.0.1", "localhost", "::1")
# Addresses that mean "every interface" -- reachable, but not a name the
# browser can be sent to.
ANY = ("0.0.0.0", "::")


def host_name(header: str) -> str:
    """The name in a Host header, without its port: "[::1]:8975" -> "::1"."""
    header = (header or "").strip().lower()
    if header.startswith("["):
        return header[1:header.find("]")] if "]" in header else header[1:]
    return header.rsplit(":", 1)[0] if header.count(":") == 1 else header
KEY_COOKIE = "pa_key"
# The key lives in the home directory, not beside papers.yml: the registry is
# in git and follows the notes onto other machines, which is the last place a
# shared secret should be. One key per person per machine, kept across
# restarts so a phone's home-screen shortcut keeps working; --new-key throws
# it away and mints another.
KEY_FILE = Path.home() / ".paper-annotations" / "remote-key"
KEY_TTL = 30 * 24 * 3600

DENIED = """<!doctype html><meta charset="utf-8">
<title>需要金鑰</title>
<style>body{font:15px/1.8 system-ui,sans-serif;max-width:34em;margin:12vh auto;
padding:0 20px;color:#222}code{background:#eee;padding:2px 6px;border-radius:4px}</style>
<h1>需要金鑰</h1>
<p>這個 server 開在本機以外的位址上，所以每個請求都要帶金鑰。</p>
<p>請用啟動那個視窗印出來的網址（結尾有 <code>?k=…</code> 的那一條）重新打開一次；
開過一次之後這個瀏覽器就會自己帶著，不必每次輸入。</p>
"""


def load_key(fresh: bool = False) -> str:
    """The key this machine hands out, minted once and kept.

    A key that changed at every start would invalidate the phone's saved
    shortcut every time the server came back up, which in practice means
    retyping a 32-character URL rather than tightening anything: the key is
    only ever seen by devices that already reached this address.
    """
    if not fresh and KEY_FILE.is_file():
        kept = KEY_FILE.read_text(encoding="utf-8").strip()
        if kept:
            return kept
    key = secrets.token_urlsafe(24)
    KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
    KEY_FILE.write_text(key + "\n", encoding="utf-8", newline="\n")
    try:  # no-op on Windows, which has no mode bits
        KEY_FILE.chmod(0o600)
    except OSError:
        pass
    return key
MAX_PASTE = 400_000  # a whole paper's copied highlights, with room to spare
# "2026-09-02 第 1 次：" -- how a line under ## 自己的話 is filed
_SELF_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2}\s+[^：:]{0,20}[：:]\s*")


class Handler(SimpleHTTPRequestHandler):
    token = ""
    # slug -> Paper. Every path and every write is resolved through this map,
    # which is built once at startup from the registry. A request names a paper
    # by slug and never by path -- see _paper().
    papers = {}
    default = ""
    shelf = None  # the one library.html file, served by name and never by folder
    registry = None  # papers.yml, only in --library mode
    # Empty while bound to loopback, where being unreachable IS the gate.
    # Non-empty the moment --host opens this up, and then every request needs
    # it -- reads included. A reader's questions and what he has not understood
    # are not less private than his ability to write a file.
    key = ""
    # Set by --public-url: the scheme://host a proxy in front of this server
    # answers on (tailscale serve, caddy, ...). Its pages post back from that
    # origin, and whether the proxy passes the Host header through unchanged
    # is the proxy's business, so the origin is accepted by name.
    public_origin = ""
    # The names a request may be addressed to; None when the key is the gate.
    # See the module docstring on DNS rebinding.
    hosts = None
    lock = threading.Lock()
    # (action, slug) pairs that have run since this server started. Only
    # consulted for actions declaring `writes`: 套用 is offered after its dry
    # run and not before, because seeing the difference first is the point.
    ran = set()

    def parse_request(self):
        # Every method, before anything else runs: the page, its images, HEAD,
        # the JSON endpoints and every write.
        if not super().parse_request():
            return False
        if self.hosts is None or host_name(self.headers.get("Host", "")) in self.hosts:
            return True
        self.send_error(403, "Unknown Host header; open this page at 127.0.0.1")
        return False

    def do_HEAD(self):
        # The stdlib serves HEAD straight from disk; off loopback it has to
        # pass the same key as GET, or it says which files exist.
        if self._gate(urlparse(self.path)):
            super().do_HEAD()

    def end_headers(self):
        # Every page here is rebuilt in place under the same name. With no
        # Cache-Control the browser guesses a freshness window from
        # Last-Modified and kept showing the page from before a rebuild --
        # the change was on disk and the reader could not see it. no-cache
        # still lets the browser keep the copy; it just asks first, and an
        # unchanged file answers 304 with no body.
        sent = getattr(self, "_headers_buffer", [])
        if not any(h.lower().startswith(b"cache-control:") for h in sent):
            self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    # ---- routing ---------------------------------------------------------

    def _route(self, path: str):
        """Split "/p/<slug>/rest" into (slug, rest). (None, path) otherwise."""
        parts = path.split("/", 3)
        if len(parts) >= 3 and parts[1] == "p":
            slug = unquote(parts[2])
            if slug in self.papers:
                return slug, (parts[3] if len(parts) > 3 else "")
        return None, path

    def _paper(self, slug):
        """The paper a request is about, or None.

        A missing slug means the single-paper case, which is what every
        existing launcher produces. Anything else has to name a paper that was
        mounted at startup; an unknown name is refused rather than guessed.
        """
        slug = str(slug or "") or self.default
        return self.papers.get(slug)

    def translate_path(self, path: str) -> str:
        """Map a URL onto disk inside ONE paper's root.

        Never a shared root. The obvious implementation -- commonpath over
        every mounted paper -- collapses to C:\\ the moment two papers live on
        different branches of the disk, which would put the whole drive behind
        an HTTP server. Each paper is resolved against its own root instead, so
        the worst a traversal can reach is the paper it was already allowed to
        read.
        """
        slug, rest = self._route(path.split("?")[0].split("#")[0])
        paper = self._paper(slug)
        if paper is None:
            # Nothing is mounted here. A path no file can occupy, so send_head
            # answers 404 for GET and HEAD alike -- os.devnull would not: it
            # opens fine and would serve an empty 200.
            return os.path.join(os.path.dirname(__file__), "__no_such_paper__", "x")
        # Same filtering the stdlib applies: drop empties, "." and "..", and
        # anything carrying a path separator or a drive letter.
        parts = []
        for word in unquote(rest, errors="surrogatepass").split("/"):
            if not word or word in (".", ".."):
                continue
            _, word = os.path.splitdrive(word)
            _, word = os.path.split(word)
            if word in (".", ".."):
                continue
            parts.append(word)
        return str(paper["root"].joinpath(*parts))

    # Quieter than the default, but str() first: log_error passes an HTTPStatus
    # here, not a string, and testing it for membership raised inside the
    # error handler -- which turned every missing file into a stack trace.
    def log_message(self, fmt, *args):  # noqa: A003
        line = fmt % args
        if "_pa/" in line or " 4" in line or " 5" in line:
            sys.stderr.write(f"  {line}\n")

    def _json(self, status: int, payload: dict):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        # no CORS headers anywhere: another origin may not read these replies
        self.end_headers()
        self.wfile.write(body)

    def _same_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is None:
            return True  # same-origin GETs do not send one
        host = self.headers.get("Host", "")
        if self.public_origin and origin == self.public_origin:
            return True
        return origin in (f"http://{host}", f"https://{host}")

    def _send(self, body: bytes, kind: str, extra=()):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        for name, value in extra:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _cookie_ok(self) -> bool:
        try:
            jar = SimpleCookie(self.headers.get("Cookie") or "")
        except CookieError:
            return False
        got = jar[KEY_COOKIE].value if KEY_COOKIE in jar else ""
        return bool(got) and secrets.compare_digest(got, self.key)

    def _gate(self, parsed) -> bool:
        """May this request go on? Everything on a non-loopback server passes
        through here first, including the page itself and its images.

        The key arrives once in the URL and is moved straight into a cookie:
        relative links -- every image, every paper page -- cannot carry a query
        of their own, and a key left in the address bar ends up in history and
        in anything the reader pastes. The redirect that sets the cookie also
        strips it back out of the URL.
        """
        if not self.key:
            return True
        query = parse_qs(parsed.query)
        offered = (query.pop("k", None) or [""])[0]
        if offered and secrets.compare_digest(offered, self.key):
            rest = urlencode([(k, v) for k, values in query.items() for v in values])
            self.send_response(302)
            self.send_header("Location", parsed.path + (f"?{rest}" if rest else ""))
            self.send_header(
                "Set-Cookie",
                f"{KEY_COOKIE}={self.key}; Path=/; Max-Age={KEY_TTL}; "
                "SameSite=Strict; HttpOnly",
            )
            self.end_headers()
            return False
        if self._cookie_ok():
            return True
        body = DENIED.encode("utf-8")
        self.send_response(403)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return False

    def do_GET(self):
        parsed = urlparse(self.path)
        if not self._gate(parsed):
            return
        path = parsed.path
        query = parse_qs(parsed.query)
        want = (query.get("p") or [""])[0]

        if path == "/_pa/translation":
            # what the 譯文設定 panel shows: both glossary levels, both
            # preference levels, and how far the translation has got
            if not self._same_origin():
                self._json(403, {"error": "cross-origin"})
                return
            paper = self._paper(want)
            if paper is None:
                self._json(404, {"error": "沒有這篇論文"})
                return
            self._json(200, translation.settings(paper["work"]))
            return

        if path == "/_pa/hello":
            if not self._same_origin():
                self._json(403, {"error": "cross-origin"})
                return
            # the papers are named so that a second run can tell "already
            # serving this one" from "something else has the port" -- see main()
            self._json(200, {
                "ok": True,
                "token": self.token,
                "paper": self.papers[self.default]["work"].name if self.default else "",
                "papers": sorted(self.papers),
                # Whether /_pa/shelf leads anywhere: serving one paper on its own
                # has no shelf, and a page must not offer a way back to one.
                "shelf": bool(self.shelf and self.shelf.is_file()),
            })
            return
        if path == "/":
            self.send_response(302)
            self.send_header("Location", self.home_url)
            self.end_headers()
            return
        if path == "/_pa/reviews":
            if not self._same_origin():
                self._json(403, {"error": "cross-origin"})
                return
            paper = self._paper(want)
            if paper is None:
                self._json(404, {"error": f"沒有這篇論文：{want}"})
                return
            # Read-only, so no token: it says which of the reader's own cards
            # are due, which is no more than the page already shows.
            self._json(200, self._schedule(paper))
            return
        if path == "/_pa/checks":
            if not self._same_origin():
                self._json(403, {"error": "cross-origin"})
                return
            paper = self._paper(want)
            if paper is None:
                self._json(404, {"error": f"沒有這篇論文：{want}"})
                return
            # The page bakes in the state it was built with, so a checkpoint
            # answered since the last rebuild reads as unanswered after a plain
            # reload. The log is the truth; this replays it (docs/adr/0003).
            # Read-only and about his own answers, so no token.
            notes_dir = paper["notes"]
            rows, _ = checks.tally(notes_dir, checks.load_checks(notes_dir))
            self._json(200, {"rows": [
                {"id": r["id"], "state": r["state"],
                 "tries": r["tries"], "card": r["card"]}
                for r in rows
            ]})
            return
        if path == "/_pa/today":
            if not self._same_origin():
                self._json(403, {"error": "cross-origin"})
                return
            if self.registry is None:
                # Serving one paper on its own: that page's own sidebar is the
                # queue, and there is no shelf to gather anything onto.
                self._json(404, {"error": "單篇模式沒有書房，今天到期的卡在這一篇自己的側欄"})
                return
            state = srs.today_across(self.registry, date.today().isoformat())
            for group in ("queue", "scheduled", "parked"):
                for item in state.get(group) or []:
                    paper = self.papers.get(item.get("paper"))
                    # A paper in the registry that this server did not mount
                    # gets no link rather than a broken one -- same rule the
                    # shelf card follows for a folder that moved.
                    item["url"] = (
                        f'{paper["index_url"]}#card-{quote(str(item["id"]))}'
                        if paper else ""
                    )
            self._json(200, state)
            return
        if path == "/_pa/remind":
            # Asked for separately from hello: it starts a PowerShell, and the
            # rest of the page should not wait a second for that.
            if not self._same_origin():
                self._json(403, {"error": "cross-origin"})
                return
            if self.registry is None:
                self._json(404, {"error": "單篇模式沒有書房，通知是書房的"})
                return
            try:
                self._json(200, remind.state(self.registry.parent))
            except RuntimeError as why:
                self._json(500, {"error": str(why)})
            return
        if path == "/_pa/card":
            # The body of one card, rendered here because the shelf has no
            # copy of it: cards are HTML only inside their own paper's build.
            # One at a time, on the way into the reveal, so a day with forty
            # due does not ship forty answers the reader has not earned yet.
            if not self._same_origin():
                self._json(403, {"error": "cross-origin"})
                return
            paper = self._paper(want)
            if paper is None:
                self._json(404, {"error": f"沒有這篇論文：{want}"})
                return
            wanted = (query.get("id") or [""])[0]
            card = next(
                (c for c in notes.load_cards(paper["notes"])
                 if str(c["meta"].get("id")) == wanted),
                None,
            )
            if card is None:
                self._json(404, {"error": f"找不到卡片 {wanted}"})
                return
            self._json(200, {
                "id": wanted,
                "paper": paper["slug"],
                "paper_title": paper["title"],
                "status": str(card["meta"].get("status", "open")),
                "question": annotate.summary_text(card),
                "html": annotate.card_content_html(card),
                "url": f'{paper["index_url"]}#card-{quote(wanted)}',
            })
            return
        if path == "/_pa/library":
            if not self._same_origin():
                self._json(403, {"error": "cross-origin"})
                return
            self._json(200, self._library())
            return
        if path == "/_pa/manifest.webmanifest":
            # start_url carries the key when there is one: the home-screen
            # shortcut has to keep working after the cookie expires, and the
            # key was already on the phone the moment he opened the URL.
            start = "/_pa/shelf" + (f"?k={quote(self.key)}" if self.key else "")
            self._send(json.dumps({
                "name": "書房 — 論文疑問註記",
                "short_name": "書房",
                "start_url": start,
                "scope": "/",
                "display": "standalone",
                "background_color": "#fcfcfa",
                "theme_color": "#22406c",
                "lang": "zh-Hant",
                "icons": [
                    {"src": "/_pa/icon-192.png", "sizes": "192x192", "type": "image/png"},
                    {"src": "/_pa/icon-512.png", "sizes": "512x512", "type": "image/png"},
                ],
            }, ensure_ascii=False).encode("utf-8"),
                "application/manifest+json; charset=utf-8")
            return
        if path == "/_pa/sw.js":
            # Registered from the root so it can answer for /p/<slug>/ too;
            # a worker served from a subpath may only claim that subpath
            # unless it says otherwise, and this is that header.
            self._send(
                (ASSETS / "sw.js").read_bytes(),
                "text/javascript; charset=utf-8",
                (("Service-Worker-Allowed", "/"),),
            )
            return
        if path in ("/_pa/icon-192.png", "/_pa/icon-512.png"):
            self._send(icon.icon_png(192 if "192" in path else 512), "image/png")
            return
        if path == "/_pa/shelf":
            # One named file, read and returned here. Mounting its folder as a
            # paper would put the whole workspace -- papers.yml, every package,
            # anything else sitting there -- behind the server, which is the
            # exact thing the per-paper roots exist to prevent.
            if self.shelf and self.shelf.is_file():
                body = self.shelf.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_error(404, "no shelf page")
            return
        if path == "/favicon.ico":  # browsers always ask; there is not one
            self.send_response(204)
            self.end_headers()
            return
        slug, rest = self._route(path)
        if slug is not None and rest in ("", "/"):
            self.send_response(302)
            self.send_header("Location", self.papers[slug]["index_url"])
            self.end_headers()
            return
        if self._paper(slug) is None:
            # Serving several papers there is no default, so a bare path names
            # nothing. Say so rather than let it fall through to a file lookup.
            self.send_error(404, "no such paper")
            return
        super().do_GET()

    def _schedule(self, paper):
        return srs.schedule(
            paper["notes"], notes.load_cards(paper["notes"]), date.today().isoformat()
        )

    def _library(self):
        """Live counts for the library page, so it is never stale while served."""
        today = date.today().isoformat()
        out = []
        for slug, paper in sorted(self.papers.items()):
            cards = notes.load_cards(paper["notes"])
            tally = {"open": 0, "half": 0, "resolved": 0}
            for card in cards:
                key = str(card["meta"].get("status", "open"))
                tally[key] = tally.get(key, 0) + 1
            plan = srs.schedule(paper["notes"], cards, today)
            out.append({
                "slug": slug,
                "title": paper["title"],
                "url": paper["index_url"],
                "cards": len(cards),
                "points": len(notes.load_points(paper["notes"])),
                "open": tally["open"], "half": tally["half"], "resolved": tally["resolved"],
                "due": plan["due"], "tracked": plan["tracked"],
            })
        return {"today": today, "papers": out}

    def do_POST(self):
        path = self.path.split("?")[0]
        if path not in ("/_pa/marks", "/_pa/mark", "/_pa/review", "/_pa/card",
                        "/_pa/topic", "/_pa/run", "/_pa/check", "/_pa/translation",
                        "/_pa/remind"):
            self._json(404, {"error": "unknown endpoint"})
            return
        # No redirect dance here: a POST only ever comes from a page that was
        # already let in, so it already holds the cookie.
        if self.key and not self._cookie_ok():
            self._json(403, {"error": "需要金鑰，請用啟動時印出的那條網址重開這一頁"})
            return
        if not self._same_origin():
            self._json(403, {"error": "cross-origin"})
            return
        if self.headers.get("X-PA-Token") != self.token:
            self._json(403, {"error": "bad token"})
            return
        if path == "/_pa/translation":
            self._translation()
            return
        if path == "/_pa/remind":
            self._remind()
            return
        if path == "/_pa/mark":
            self._one_mark()
            return
        if path == "/_pa/review":
            self._grade()
            return
        if path == "/_pa/card":
            self._card()
            return
        if path == "/_pa/topic":
            self._topic()
            return
        if path == "/_pa/run":
            self._run()
            return
        if path == "/_pa/check":
            self._check()
            return
        payload = self._body()
        if not isinstance(payload, dict) or not isinstance(payload.get("marks"), list):
            self._json(400, {"error": "bad payload"})
            return
        paper = self._paper(payload.get("paper"))
        if paper is None:
            self._json(404, {"error": f"沒有這篇論文：{payload.get('paper')}"})
            return

        clean = []
        for item in payload["marks"]:
            if not isinstance(item, dict):
                continue
            rec = {k: str(item.get(k) or "") for k in
                   ("file", "color", "exact", "prefix", "suffix", "note")}
            # a path from the network is never trusted; it only has to name one
            # of the sources this paper already declares
            if rec["exact"] and rec["file"] in paper["sources"]:
                clean.append(rec)
        if not clean:
            self._json(400, {"error": "沒有可用的畫記"})
            return

        with self.lock:  # one writer at a time: ids are handed out by scanning
            result = marklib.write_marks(paper["paper_root"], paper["notes"], clean)
            rebuilt, log = self._rebuild(paper) if result["written"] else (True, "")
        self._json(200, {
            "written": result["written"],
            "skipped": result["skipped"],
            "bad": [f"{q}… {why}" for q, why in result["bad"]],
            "soft": [f"{q}… {why}" for q, why in result["soft"]],
            "rebuilt": rebuilt,
            "log": log,
        })

    def _translation(self):
        """Save one level of the glossary or the language preferences.

        The page names a scope and a file kind, never a path: both resolve to
        the paper's folder or the shelf's, worked out here. Nothing is rebuilt
        -- neither file is part of the page; they are read by the agent that
        translates.
        """
        payload = self._body()
        if not isinstance(payload, dict):
            self._json(400, {"error": "bad payload"})
            return
        paper = self._paper(payload.get("paper"))
        if paper is None:
            self._json(404, {"error": "沒有這篇論文"})
            return
        try:
            with self.lock:
                if payload.get("kind") == "terms":
                    result = translation.save_terms(paper["work"], payload.get("scope"),
                                                    payload.get("rows"), payload.get("rev"))
                elif payload.get("kind") == "languages":
                    result = translation.save_languages(paper["work"], payload.get("scope"),
                                                        payload.get("text"), payload.get("rev"))
                else:
                    raise ValueError("未知的設定")
        except (ValueError, OSError) as exc:
            self._json(400, {"error": str(exc)})
            return
        self._json(200, result)

    def _remind(self):
        """The 複習通知 switch. The request carries on or off and nothing else;
        which shelf, which hour and which script are all decided here."""
        if self.registry is None:
            self._json(400, {"error": "單篇模式沒有書房，通知是書房的"})
            return
        payload = self._body()
        if not isinstance(payload, dict) or not isinstance(payload.get("on"), bool):
            self._json(400, {"error": "bad payload"})
            return
        try:
            with self.lock:
                now = remind.switch(
                    self.registry.parent, payload["on"], self.server.server_address[1]
                )
        except (RuntimeError, SystemExit, OSError) as why:
            self._json(500, {"error": str(why)})
            return
        self._json(200, now)

    def _body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        if length <= 0 or length > MAX_BODY:
            return None
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None

    def _one_mark(self):
        """Change or remove a mark that is already filed.

        The id is looked up among the marks actually on disk and the path comes
        from that record -- a path in the request would be a way to write, or
        delete, anywhere on the machine.
        """
        payload = self._body()
        if not isinstance(payload, dict):
            self._json(400, {"error": "bad payload"})
            return
        paper = self._paper(payload.get("paper"))
        if paper is None:
            self._json(404, {"error": f"沒有這篇論文：{payload.get('paper')}"})
            return
        wanted = str(payload.get("id") or "")
        action = str(payload.get("action") or "")
        if action == "clear":
            with self.lock:
                gone = 0
                for mark in notes.load_marks(paper["notes"]):
                    mark["path"].unlink()
                    gone += 1
                rebuilt, log = self._rebuild(paper)
            self._json(200, {"ok": True, "action": "clear", "deleted": gone,
                             "rebuilt": rebuilt, "log": log})
            return
        if action not in ("update", "delete") or not wanted:
            self._json(400, {"error": "bad action"})
            return

        with self.lock:
            found = None
            for mark in notes.load_marks(paper["notes"]):
                if str(mark["meta"].get("id")) == wanted:
                    found = mark
                    break
            if found is None:
                self._json(404, {"error": f"找不到畫記 {wanted}"})
                return
            if action == "delete":
                found["path"].unlink()
            else:
                marklib.save_mark(
                    found,
                    str(payload.get("color") or found["color"]),
                    str(payload.get("note") or ""),
                )
            rebuilt, log = self._rebuild(paper)
        self._json(200, {"ok": True, "action": action, "rebuilt": rebuilt, "log": log})

    def _grade(self):
        """Record one grading of one card.

        The card id is looked up among the cards actually on disk and the log
        path is built from that id -- nothing in the request ever becomes a
        path. Deliberately does NOT rebuild: grading changes the schedule, not
        the page, and a reader working through a dozen cards should not pay for
        a dozen rebuilds. The page asks for the fresh schedule instead, and it
        is returned right here (see docs/adr/0003).
        """
        payload = self._body()
        if not isinstance(payload, dict):
            self._json(400, {"error": "bad payload"})
            return
        paper = self._paper(payload.get("paper"))
        if paper is None:
            self._json(404, {"error": f"沒有這篇論文：{payload.get('paper')}"})
            return
        wanted = str(payload.get("id") or "")
        grade = str(payload.get("grade") or "")
        # how sure he said he was before the reveal; optional, and only ever
        # one of three words -- anything else is dropped, not stored
        jol = str(payload.get("jol") or "")
        if jol not in srs.JOLS:
            jol = ""
        if grade not in srs.GRADES:
            self._json(400, {"error": f"grade 只能是 {' / '.join(srs.GRADES)}"})
            return

        with self.lock:
            cards = notes.load_cards(paper["notes"])
            card = next(
                (c for c in cards if str(c["meta"].get("id")) == wanted), None
            )
            if card is None:
                self._json(404, {"error": f"找不到卡片 {wanted}"})
                return
            if not srs.eligible(card["meta"]):
                self._json(400, {"error": f"Q{wanted} 不在排程裡（只有你自己問過、且已解決的卡才排程）"})
                return
            srs.append(paper["notes"], wanted, grade, date.today().isoformat(), jol)
            state = self._schedule(paper)
        self._json(200, {
            "ok": True, "id": wanted, "grade": grade, "jol": jol,
            "mismatch": srs.mismatch(jol, grade), "schedule": state,
        })

    def _card(self):
        """Close a half-understood card from the page, in the reader's words.

        The only place the server writes into notes/cards/, and it does so
        with two text edits and nothing else (docs/adr/0004): his sentence is
        appended verbatim under `## 自己的話`, and on resolve the `status:`
        and `updated:` lines are replaced in place. The card is never
        re-serialised, so his comments, quotes and key order survive. Rebuilds
        both outputs, unlike grading: a status change is on the page.
        """
        payload = self._body()
        if not isinstance(payload, dict):
            self._json(400, {"error": "bad payload"})
            return
        paper = self._paper(payload.get("paper"))
        if paper is None:
            self._json(404, {"error": f"沒有這篇論文：{payload.get('paper')}"})
            return
        wanted = str(payload.get("id") or "")
        action = str(payload.get("action") or "")
        text = " ".join(str(payload.get("text") or "").split())
        if action not in ("resolve", "keep"):
            self._json(400, {"error": "action 只能是 resolve 或 keep"})
            return
        if len(text) > 2000:
            self._json(400, {"error": "一次寫一句就好，超過 2000 字請直接改檔案"})
            return

        with self.lock:
            cards = notes.load_cards(paper["notes"])
            card = next(
                (c for c in cards if str(c["meta"].get("id")) == wanted), None
            )
            if card is None:
                self._json(404, {"error": f"找不到卡片 {wanted}"})
                return
            if str(card["meta"].get("status", "open")) != "half":
                self._json(400, {"error": f"Q{wanted} 不是半懂的卡；其他狀態請直接改檔案"})
                return
            today = date.today().isoformat()
            if text:
                notes.append_self_line(card["path"], today, "解釋", text)
            status = "half"
            if action == "resolve":
                notes.set_card_status(card["path"], "resolved", today)
                status = "resolved"
            if text or action == "resolve":
                rebuilt, log = self._rebuild_full(paper)
            else:
                rebuilt, log = True, []
            state = self._schedule(paper)
        self._json(200, {
            "ok": True, "id": wanted, "action": action, "status": status,
            "rebuilt": rebuilt, "log": log, "schedule": state,
        })

    def _check(self):
        """Record one attempt at a section checkpoint.

        Two writes, both append-only: his sentence goes under `## 自己的話` in
        the checkpoint's own file, and the verdict onto its log. Neither is
        regenerable, so both follow the review-history discipline (docs/adr/
        0003) -- nothing here ever rewrites a line that is already there.

        A second miss creates a `origin: suggested` card and stops asking. That
        is the only place in this tool where a card file is created from the
        page; it is written from a fixed template, its id is generated here, and
        its anchor is copied off the point the question was about, so nothing in
        the request reaches the filesystem (docs/adr/0005).
        """
        payload = self._body()
        if not isinstance(payload, dict):
            self._json(400, {"error": "bad payload"})
            return
        paper = self._paper(payload.get("paper"))
        if paper is None:
            self._json(404, {"error": f"沒有這篇論文：{payload.get('paper')}"})
            return
        wanted = str(payload.get("id") or "")
        verdict = str(payload.get("verdict") or "")
        text = " ".join(str(payload.get("text") or "").split())
        if verdict not in checks.VERDICTS:
            self._json(400, {"error": f"verdict 只能是 {' / '.join(checks.VERDICTS)}"})
            return
        if len(text) > 2000:
            self._json(400, {"error": "一次寫一句就好，超過 2000 字請直接改檔案"})
            return

        with self.lock:
            notes_dir = paper["notes"]
            check = next(
                (c for c in checks.load_checks(notes_dir) if c["id"] == wanted), None
            )
            if check is None:
                self._json(404, {"error": f"找不到檢查點 {wanted}"})
                return
            before = checks.state(checks.read_log(notes_dir, wanted))
            if before in ("pass", "card"):
                self._json(400, {
                    "error": "這個檢查點已經結束了（過了，或已經變成卡片），"
                             "不會再記錄新的作答"
                })
                return
            today = date.today().isoformat()
            if text:
                tries = sum(
                    1 for _, v, _ in checks.read_log(notes_dir, wanted)
                    if v in ("pass", "miss")
                )
                notes.append_self_line(
                    check["path"], today, f"第 {tries + 1} 次", text
                )
            card_id, why = "", ""
            if verdict == "miss":
                misses = sum(
                    1 for _, v, _ in checks.read_log(notes_dir, wanted) if v == "miss"
                )
                if misses + 1 >= checks.MAX_TRIES:
                    target = check["target"].strip().lstrip("Pp").zfill(4)
                    point = next(
                        (p for p in notes.load_points(notes_dir)
                         if str(p["meta"].get("id") or "").zfill(4) == target),
                        None,
                    )
                    # read back after appending, so his current answer is in
                    # there exactly once and in the order he wrote them
                    card_id, made = checks.make_card(
                        notes_dir, check, point, self._own_words(check["path"]), today
                    )
                    if card_id is None:
                        card_id, why = "", str(made)
            checks.append(notes_dir, wanted, verdict, today, card_id or "")
            after = checks.state(checks.read_log(notes_dir, wanted))
            rebuilt, log = (True, [])
            if card_id:
                rebuilt, log = self._rebuild_full(paper)
        self._json(200, {
            "ok": True, "id": wanted, "state": after, "card": card_id or "",
            "note": why, "rebuilt": rebuilt, "log": log, "reload": bool(card_id),
        })

    @staticmethod
    def _own_words(path):
        """His attempts at this checkpoint, in the order he wrote them.

        The dated prefix comes off again: it was added when the line was filed
        and the card that quotes these lines adds its own.
        """
        try:
            _, body = notes.read_doc(path)
        except OSError:
            return []
        section = notes.card_sections(body).get(notes.SELF_HEADING, "")
        out = []
        for line in section.splitlines():
            text = _SELF_PREFIX.sub("", line.strip())
            if text:
                out.append(text)
        return out

    def _topic(self):
        """Everything the shelf can do to a category.

        Filing a paper under one (add / remove) and maintaining the categories
        themselves (define / color / undefine) go through one endpoint because
        they share the same two guarantees and the same rebuild.

        Both the paper and the topic are names checked against things that
        already exist -- the registry's papers and its declared vocabulary --
        so neither can turn into a path or invent a category. Rebuilds the
        shelf afterwards, unlike grading: this one does change the page.
        """
        if self.registry is None:
            self._json(400, {"error": "這個 server 不是用 --library 起的，沒有登記簿"})
            return
        payload = self._body()
        if not isinstance(payload, dict):
            self._json(400, {"error": "bad payload"})
            return
        action = str(payload.get("action") or "")
        if action not in ("add", "remove", "define", "color", "undefine"):
            self._json(400, {"error": "action 只能是 add、remove、define、color 或 undefine"})
            return

        # Neither of these is about a paper: they change the category itself.
        if action in ("color", "undefine"):
            with self.lock:
                topic = str(payload.get("topic") or "")
                if action == "color":
                    ok, why = library.set_topic_color(
                        self.registry, topic, payload.get("color")
                    )
                else:
                    ok, why = library.undefine_topic(self.registry, topic)
                if not ok:
                    self._json(400, {"error": why})
                    return
                rebuilt, log = self._rebuild_shelf()
            self._json(200, {"ok": True, "topic": topic,
                             "rebuilt": rebuilt, "log": log})
            return

        # define may arrive without a paper (just add it to the vocabulary) or
        # with one (define it and file this paper under it in one go).
        paper = None
        if action != "define" or payload.get("paper"):
            paper = self._paper(payload.get("paper"))
            if paper is None:
                self._json(404, {"error": f"沒有這篇論文：{payload.get('paper')}"})
                return

        with self.lock:
            topic = str(payload.get("topic") or "")
            if action == "define":
                topic, why = library.define_topic(
                    self.registry, payload.get("name"), payload.get("color")
                )
                if not topic:
                    self._json(400, {"error": why})
                    return
            if paper is not None and action != "remove":
                ok, why = library.set_topic(self.registry, paper["slug"], topic, True)
            elif paper is not None:
                ok, why = library.set_topic(self.registry, paper["slug"], topic, False)
            else:
                ok, why = True, ""
            if not ok:
                self._json(400, {"error": why})
                return
            rebuilt, log = self._rebuild_shelf()
        self._json(200, {"ok": True, "topic": topic, "note": why,
                         "rebuilt": rebuilt, "log": log})

    # ---- the page's own buttons ------------------------------------------

    def _ctx(self, paper):
        """Every path an action is built from, resolved here.

        Nothing in this dictionary came out of a request: the paper was mounted
        at startup and the registry was found by walking up from the working
        directory. That is what lets pa/actions.py hand a command line straight
        to a subprocess without sanitising anything.
        """
        ctx = {}
        if paper is not None:
            home = paper["annotated"].parent
            ctx["work"] = str(paper["work"])
            ctx["share"] = str(home / f"{home.name}-複習頁.html")
        if self.registry is not None:
            ctx["home"] = str(self.registry.parent)
            ctx["works"] = [self.papers[s]["work"] for s in sorted(self.papers)]
        return ctx

    def _line(self, obj):
        """One line of the streamed reply, flushed so the page sees it now.

        The reader can close the tab in the middle of a rebuild. That must not
        kill the build -- a half-written page is worse than a slow one -- so a
        broken pipe only stops the writing; the subprocess is still drained to
        the end.
        """
        if getattr(self, "_gone", False):
            return
        try:
            self.wfile.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            self._gone = True

    def _run(self):
        """Run one of the fixed actions in pa/actions.py and stream its output.

        The request carries an action NAME and nothing else that matters; the
        command line is built from this server's own paths. Streamed rather
        than answered at the end because a full rebuild takes seconds, and a
        button that shows nothing for five seconds is a button people press
        twice. No Content-Length: the body ends when the connection closes,
        which is what this handler's HTTP/1.0 does anyway.
        """
        payload = self._body()
        if not isinstance(payload, dict):
            self._json(400, {"error": "bad payload"})
            return
        name = str(payload.get("action") or "")
        action = actions.BY_NAME.get(name)
        if action is None:
            self._json(400, {"error": f"沒有這個動作：{name}"})
            return

        paper = None
        if action["scope"] == actions.PAPER:
            paper = self._paper(payload.get("paper"))
            if paper is None:
                self._json(404, {"error": f"沒有這篇論文：{payload.get('paper')}"})
                return
        elif self.registry is None:
            self._json(400, {
                "error": "這個 server 是用單篇模式起的，沒有登記簿，"
                         "整個書房的動作要用 serve.py --library"
            })
            return
        slug = paper["slug"] if paper else ""

        need = action.get("writes")
        if need and (need, slug) not in self.ran:
            self._json(400, {
                "error": f"請先跑一次「{actions.BY_NAME[need]['label']}」，看過差異再套用"
            })
            return

        text = ""
        if action.get("stdin"):
            text = str(payload.get("text") or "")
            if not text.strip():
                self._json(400, {"error": "沒有貼上任何內容"})
                return
            if len(text) > MAX_PASTE:
                self._json(400, {"error": "貼上的內容太長，請分兩次，或改用 import_marks.py --from"})
                return

        # Refused rather than queued: two rebuilds of the same paper back to
        # back is never what anyone meant, and a button that silently waits
        # looks exactly like a button that did nothing.
        if not self.lock.acquire(timeout=0.2):
            self._json(409, {"error": "有別的動作正在跑，等它跑完再按"})
            return
        try:
            self._stream(name, action, self._ctx(paper), text, slug)
        finally:
            self.lock.release()

    def _stream(self, name, action, ctx, text, slug):
        plan = actions.steps(name, ctx)
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        # without this some browsers hold the first kilobyte back to sniff it,
        # which is the whole stream for a short run
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()

        # UTF-8 both ways for the child. cli.bootstrap() already fixes its
        # stdout, but pasted highlights go in through stdin, which nothing
        # reconfigures -- on a zh-TW Windows that decodes as cp950 and every
        # Chinese quote arrives as mojibake.
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        self._line({"start": name, "steps": len(plan)})
        ok = True
        for index, step in enumerate(plan):
            self._line({"step": index + 1, "of": len(plan),
                        "cmd": actions.command_line(step)})
            argv = [sys.executable, str(SCRIPTS / step[0])] + [str(a) for a in step[1:]]
            try:
                proc = subprocess.Popen(
                    argv,
                    stdin=subprocess.PIPE if text else subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, encoding="utf-8", errors="replace", env=env,
                )
            except OSError as why:  # python missing, script gone
                self._line({"line": f"跑不起來：{why}"})
                ok = False
                break
            if text:
                try:
                    proc.stdin.write(text)
                except OSError:
                    pass
                finally:
                    proc.stdin.close()
            for raw in proc.stdout:
                line = raw.rstrip("\n")
                sys.stderr.write(f"  {line}\n")
                self._line({"line": line})
            if proc.wait() != 0:
                ok = False
                self._line({"line": f"（{step[0]} 沒有跑完，回傳 {proc.returncode}）"})
                break
        if ok:
            self.ran.add((name, slug))
        self._line({
            "done": True, "ok": ok,
            "out": actions.produces(name, ctx) if ok else "",
            "reload": bool(action.get("reload")) and ok,
        })

    def _rebuild_shelf(self):
        run = subprocess.run(
            [sys.executable, str(SCRIPTS / "build_library.py"), str(self.registry.parent)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        out = (run.stdout or "") + (run.stderr or "")
        sys.stderr.write(out)
        return run.returncode == 0, out.strip().splitlines()[:6]

    def _rebuild_full(self, paper):
        """Both outputs: a card's status is in the annotated Markdown too."""
        out = ""
        for script in ("build_annotated.py", "build_html.py"):
            run = subprocess.run(
                [sys.executable, str(SCRIPTS / script), str(paper["work"])],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            out += (run.stdout or "") + (run.stderr or "")
            if run.returncode != 0:
                sys.stderr.write(out)
                return False, out.strip().splitlines()[:6]
        sys.stderr.write(out)
        return True, out.strip().splitlines()[:6]

    def _rebuild(self, paper):
        """Only the HTML: marks never touch the annotated Markdown."""
        # encoding spelled out: text=True decodes with the console codepage,
        # which on a zh-TW Windows is cp950 and cannot read the build's UTF-8
        # output at all -- the reader thread died and took the log with it.
        run = subprocess.run(
            [sys.executable, str(SCRIPTS / "build_html.py"), str(paper["work"])],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        out = (run.stdout or "") + (run.stderr or "")
        sys.stderr.write(out)
        return run.returncode == 0, out.strip().splitlines()[:6]


def _launcher(home: Path, stem: str, tag: str, target: str, port: int) -> Path:
    """Write a double-clickable launcher that runs serve.py with `target`.

    The body is ASCII only, deliberately: cmd.exe parses a .cmd in the OEM
    codepage, so UTF-8 text inside breaks the script itself rather than merely
    printing badly. The filename is free to be Chinese -- that goes through the
    filesystem, not the parser.
    """
    script = str(SCRIPTS / "serve.py")
    # Installed as a plugin, this file sits under .../<plugin>/<version>/…, and
    # that version directory changes every time the plugin is updated -- a
    # launcher naming it would break on the next release. Look the newest one
    # up at run time instead, and keep today's path only as the fallback.
    versioned = ""
    if re.fullmatch(r"\d+(\.\d+)*", SCRIPTS.parents[2].name):
        versioned = str(SCRIPTS.parents[3])

    if os.name == "nt":
        path = home / f"{stem}.cmd"
        # backslashes throughout: cmd will not glob a mixed-separator path.
        # The highest version number, compared as a version. Two ways of
        # getting this wrong came first: a bare wildcard, where cmd orders
        # names as text -- 1.9.0 after 1.14.1 -- and quietly ran a months-old
        # server; then "dir /o-d", newest-written wins, until an update left
        # 1.25.0 and 1.26.0 with the same timestamp to the second and the tie
        # went to the old one. cmd has no version sort, so PowerShell, which
        # every supported Windows ships, does the comparing.
        sep = chr(92)
        win = script.replace("/", sep)
        find = ""
        if versioned:
            root = versioned.replace("/", sep)
            tail = sep.join(("", "skills", "paper-annotations", "scripts", "serve.py"))
            pick = (
                "Get-ChildItem -Directory -LiteralPath $env:PAROOT | "
                "Where-Object { $_.Name -match '^\\d+(\\.\\d+)+$' -and "
                "(Test-Path (Join-Path $_.FullName 'skills\\paper-annotations\\scripts\\serve.py')) } | "
                "Sort-Object { [version]$_.Name } -Descending | "
                "Select-Object -First 1 -ExpandProperty Name"
            )
            find = (
                f'set "PAROOT={root}"\n'
                'set "PA="\n'
                f'for /f "usebackq delims=" %%d in (`powershell -NoProfile -Command "{pick}"`) '
                f'do set "PA=%PAROOT%{sep}%%d{tail}"\n'
                f'if not exist "%PA%" set "PA={win}"\n'
            )
        run = "%PA%" if versioned else win
        body = (
            "@echo off\n"
            "rem ASCII only: cmd.exe parses this file in the OEM codepage.\n"
            "chcp 65001 >nul\n"
            'cd /d "%~dp0"\n'
            f"title {tag}\n"
            "echo Close this window to stop the server.\n"
            "echo.\n"
            + find
            + f'python "{run}" {target} --port {port}\n'
            "echo.\n"
            "echo Server stopped.\n"
            "pause\n"
        )
    else:
        path = home / f"{stem}.command"
        body = (
            "#!/bin/sh\n"
            "# Close this window to stop the server.\n"
            'cd "$(dirname "$0")" || exit 1\n'
            + (
                f'PA="$(ls -d "{versioned}"/*/skills/paper-annotations/scripts/serve.py'
                ' 2>/dev/null | sort -V | tail -1)"\n'
                f'[ -f "$PA" ] || PA="{script}"\n'
                f'exec python3 "$PA" {target} --port {port}\n'
                if versioned
                else f'exec python3 "{script}" {target} --port {port}\n'
            )
        )
    path.write_text(body, encoding="ascii", newline="\r\n" if os.name == "nt" else "\n")
    if os.name != "nt":
        path.chmod(0o755)
    return path


def write_launcher(work: Path, annotated: Path, port: int) -> Path:
    """One paper's launcher, beside its review page."""
    home = annotated.parent
    try:
        target = work.relative_to(home).as_posix().replace("/", os.sep)
    except ValueError:
        target = str(work)
    tag = "".join(c for c in work.name if c.isascii() and (c.isalnum() or c in "-_")) or "paper"
    return _launcher(home, "開啟複習頁", f"{tag} review page", f'"{target}"', port)


def write_library_launcher(registry: Path, port: int) -> Path:
    """The shelf's launcher, beside papers.yml.

    No path argument at all: --library finds the registry by walking up from
    the working directory, and the launcher has already cd'd to the folder it
    sits in. So this file keeps working if the whole workspace is moved or
    cloned onto another machine -- which is the point of the registry living in
    the repository in the first place.
    """
    return _launcher(registry.parent, "開啟書房", "paper library", "--library", port)


def taken(port: int, host: str = "127.0.0.1") -> bool:
    """Is anything already listening here?

    Asked before binding rather than after failing to, because HTTPServer sets
    SO_REUSEADDR and Windows takes that to mean a second socket may bind the
    same address -- no error is raised, and the second server just sits there
    while the first one keeps answering.
    """
    with socket.socket() as probe_socket:
        probe_socket.settimeout(0.4)
        return probe_socket.connect_ex((host, port)) == 0


def probe(port: int, host: str = "127.0.0.1", key: str = ""):
    """Which paper, if any, the thing already on this port is serving.

    Carries the key as a cookie rather than in the URL: a keyed URL answers
    with the redirect that sets the cookie, not with the JSON, and the whole
    point here is to read the JSON.
    """
    try:
        import urllib.request

        request = urllib.request.Request(
            f"http://{host}:{port}/_pa/hello",
            headers={"Cookie": f"{KEY_COOKIE}={key}"} if key else {},
        )
        with urllib.request.urlopen(request, timeout=2) as reply:
            return json.loads(reply.read().decode("utf-8")).get("paper") or ""
    except Exception:  # noqa: BLE001 - anything at all means "not one of ours"
        return ""


def mount(work: Path, slug: str):
    """Everything the handler needs to serve one paper, resolved once.

    The root is per paper and is the folder holding both the review page and
    the package it points at -- the page's images live next door, so serving
    annotated/ alone gives a page with every figure missing.
    """
    config, paper_root, notes_dir, annotated = workspace.load_workspace(work)
    index_file, inside, root = workspace.mount_index(work)
    if not index_file.is_file():
        raise SystemExit(f"找不到 {index_file}，請先執行 build_html.py")
    # percent-encoded: http.server writes headers in latin-1, so a Chinese
    # directory name in the redirect target would crash the redirect handlers
    return {
        "slug": slug,
        "work": work,
        "paper_root": paper_root,
        "notes": notes_dir,
        "annotated": annotated,
        "root": root,
        "title": library.paper_title(paper_root)[0],
        # a highlight may sit on the paper or on its translation, and either
        # file is one this paper already declares -- never a path from a request
        "sources": {Path(p).as_posix() for p in (config.get("sources") or [])}
        | {translation.mark_file(paper_root, notes_dir, p) for p in (config.get("sources") or [])},
        "index_url": f"/p/{quote(slug)}/{quote(inside)}",
    }


def collect(argv, args):
    """Which papers this run serves, and which is the default.

    Two modes, and the single-paper one is unchanged on purpose: every launcher
    already written points at `serve.py <work>`, and those must keep working
    exactly as they did.
    """
    if "--library" in argv:
        start = Path(args[0]).resolve() if args else Path(".").resolve()
        registry = library.find_registry(start)
        if registry is None:
            raise SystemExit(
                f"從 {start} 往上找不到 papers.yml。\n"
                "對任何一篇論文執行 probe.py 就會建立一份，或改用 serve.py <論文路徑>。"
            )
        papers, skipped = {}, []
        for entry in library.entries(registry):
            if not entry["alive"]:
                skipped.append((entry["slug"], "登記的位置找不到筆記"))
                continue
            try:
                papers[entry["slug"]] = mount(entry["work"], entry["slug"])
            except SystemExit as why:
                skipped.append((entry["slug"], str(why)))
        if not papers:
            raise SystemExit("登記簿裡沒有任何一篇是可以服務的（都還沒 build？）")
        return papers, "", registry, skipped

    work = Path(args[0] if args else ".").resolve()
    slug = library.paper_name(work)
    return {slug: mount(work, slug)}, slug, None, []


def main(argv) -> int:
    # --port takes a value: skip it, or "--port 9000 <work>" reads 9000 as work
    args = cli.positionals(argv, value_flags={"--port", "--host", "--public-url"})
    port = int(cli.flag(argv, "port", "8975"))
    host = cli.flag(argv, "host", "127.0.0.1") or "127.0.0.1"
    # Behind a proxy the server stays on loopback, and every request it sees
    # comes from 127.0.0.1 -- including the phone's. Loopback being the gate
    # is then no gate at all, so a public URL turns the key on exactly as
    # --host does. The URL is only ever printed and compared; nothing here
    # starts, configures or knows which proxy it is (docs/adr/0006).
    public = (cli.flag(argv, "public-url", "") or "").rstrip("/")
    if public:
        bits = urlsplit(public)
        if bits.scheme not in ("http", "https") or not bits.netloc:
            raise SystemExit(f"--public-url 要是完整網址，例如 https://機器.網域：{public}")
        public = f"{bits.scheme}://{bits.netloc}"
    # Loopback stays exactly as it was, key and all: the everyday case must not
    # grow a step because a second, opt-in case exists.
    remote = host not in LOOPBACK or bool(public)

    if "--launcher" in argv:
        if "--library" in argv:
            start = Path(args[0]).resolve() if args else Path(".").resolve()
            registry = library.find_registry(start)
            if registry is None:
                raise SystemExit(
                    f"從 {start} 往上找不到 {library.REGISTRY_NAME}，還沒有任何論文登記。"
                )
            print(f"啟動器       {write_library_launcher(registry, port)}")
            print("             點兩下就會起 server 並開書房頁")
            return 0
        work = Path(args[0] if args else ".").resolve()
        _, _, _, annotated = workspace.load_workspace(work)
        print(f"啟動器       {write_launcher(work, annotated, port)}")
        print("             點兩下就會起 server 並開複習頁")
        return 0

    papers, default, registry, skipped = collect(argv, args)
    Handler.token = secrets.token_urlsafe(24)
    if remote:
        Handler.key = load_key("--new-key" in argv)
    Handler.public_origin = public
    Handler.hosts = None if remote else {"127.0.0.1", "localhost", "::1"}
    Handler.papers = papers
    Handler.default = default
    # One paper goes straight to its page; a shelf full of them lands on the
    # shelf. Either way "/" is somewhere useful rather than a directory listing.
    Handler.home_url = papers[default]["index_url"] if default else "/_pa/shelf"
    if not default:
        shelf = registry.parent / "library.html"
        if not shelf.is_file():
            raise SystemExit(
                f"找不到書房頁 {shelf}，請先執行：\n"
                f"    python <scripts>/build_library.py"
            )
        Handler.shelf = shelf
        Handler.registry = registry

    # "Every interface" is a binding, not a destination -- a browser cannot be
    # sent to 0.0.0.0, so the local way in is still loopback.
    reach = "127.0.0.1" if host in ANY else host
    url = f"http://{reach}:{port}/"
    keyed = f"{url}?k={Handler.key}" if remote else url
    # Double-clicking the launcher twice is the common case, and "address
    # already in use" tells the reader nothing. Ask whoever holds the port who
    # they are before deciding what to say.
    if taken(port, reach):
        holder = probe(port, reach, Handler.key)
        if default and holder == papers[default]["work"].name:
            print(f"複習頁       {url}")
            print("             這篇已經在跑了，直接用這條網址就好")
            if "--no-open" not in argv:
                webbrowser.open(url)
            return 0
        if holder:
            raise SystemExit(
                f"port {port} 正在服務另一篇論文（{holder}）。\n"
                f"請換一個，例如 --port {port + 1}"
            )
        raise SystemExit(f"port {port} 被其他程式佔用了，請換一個，例如 --port {port + 1}")

    # No shared directory= is passed: translate_path resolves every request
    # inside the one paper it names, and never against a root spanning them.
    try:
        server = ThreadingHTTPServer((host, port), Handler)
    except OSError as why:
        raise SystemExit(
            f"綁不上 {host}:{port}（{why}）。\n"
            "位址打錯，或那張網路介面還沒起來——Tailscale 沒連的時候，"
            "它給的位址也還不存在。"
        )
    if default:
        paper = papers[default]
        print(f"複習頁       {url}")
        print(f"             畫記會直接寫進 {paper['notes'] / 'marks'}，並重建複習頁")
        where = "（只有本機連得到）" if not remote else f"（開在 {host}）"
        print(f"             檔案根目錄 {paper['root']}{where}")
    else:
        real = [s for s in papers if s != "_shelf"]
        print(f"書房         {url}")
        print(f"             {len(real)} 篇論文，各自只開放自己的資料夾")
        for slug in sorted(real):
            print(f"               {slug:<16} {papers[slug]['root']}")
        for slug, why in skipped:
            print(f"             🟡 略過 {slug}：{why}")
    print("             評分與畫記存檔都需要這個視窗開著")
    if remote:
        print()
        phone = f"{public}/?k={Handler.key}" if public else keyed
        print(f"手機         {phone}")
        print("             手機瀏覽器開這一條，開過一次就記住了；建議加到主畫面")
        print("             這條網址等於鑰匙，進得來的人看得到全部筆記，也改得了卡片")
        print(f"             金鑰存在 {KEY_FILE}；要換一把就加 --new-key")
        # Every browser refuses to register a service worker on plain http
        # away from localhost. Saying it here is the only place it helps: the
        # phone just silently does not install.
        if not public.startswith("https://"):
            print("             想裝成主畫面 app 要 https——tailscale serve 可以給你一個")
        else:
            print("             是 https，可以裝成 app：開過之後從瀏覽器選單「加到主畫面」")
        if host in ANY:
            print("             🟡 綁的是所有介面，同一個 Wi-Fi 的人都連得到這個 port，"
                  "只剩金鑰擋著")
        print()
    print("             Ctrl+C 結束")
    if "--no-open" not in argv:
        webbrowser.open(keyed)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已結束。")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
