#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["pypdf>=5", "pmtiles>=3.4"]
# ///
"""OfflineNalanda (नालन्दा): an offline library for your Mac.

Offline Wikipedia and other books (via Kiwix), offline maps, chat with your local Ollama
models, Khan Academy-style lessons (via Kolibri), and search over your own Gmail, Google
Drive and X archives. Everything runs on this Mac and is reachable only from this Mac.

First time:  uv run offlinenalanda.py setup
  Copies the app into ~/OfflineNalanda/app, adds the `offlinenalanda` command to ~/.local/bin,
  starts it and opens the setup screen.

After that:
  offlinenalanda            start it (if it isn't running) and open it in your browser
  offlinenalanda stop       quit it
  offlinenalanda status     show what is installed and running
  offlinenalanda update     check for newer Wikipedia and books now
  offlinenalanda upgrade    install the newest version of OfflineNalanda itself
  offlinenalanda rollback   go back to the version you had before the last upgrade
  offlinenalanda version    print which version you have
  offlinenalanda run        run in the foreground, printing what it does (for debugging)

Whether OfflineNalanda starts when you log in is your choice, in Settings. It is off unless you turn it on.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import html
import io
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import tarfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
import sys
import webbrowser
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

NAME = "OfflineNalanda"
LABEL = "com.offlinenalanda.app"  # launchd job name
# HOME holds the app, your settings, saved chats and logs. It always stays on this Mac.
HOME = Path(os.environ.get("OFFLINENALANDA_HOME", Path.home() / NAME)).expanduser()
BIN = HOME / "bin"
LOGS = HOME / "logs"
VENDOR = HOME / "vendor"  # map libraries, fonts and icons, downloaded once
CHATS = HOME / "chats"  # one JSON file per saved conversation
CONFIG_FILE = HOME / "config.json"


def _data_dir() -> Path:
    try:
        d = json.loads(CONFIG_FILE.read_text()).get("data_dir")
    except Exception:
        d = None
    return Path(d) if d else HOME


# DATA holds the big downloads. It can live on an external drive (Settings → Storage).
DATA = _data_dir()
DATA_PARTS = ["library", "maps", "kolibri", "archives"]
LIBRARY = DATA / "library"
MAPS = DATA / "maps"
# Set while big data is being moved: every loop that writes data stops and waits.
PAUSE = threading.Event()


def data_available() -> bool:
    """False when the big data lives on a drive that isn't plugged in."""
    return DATA == HOME or DATA.is_dir()
APP_DIR = Path(__file__).resolve().parent
STATIC = APP_DIR / "static"
sys.path.insert(0, str(APP_DIR))
import archives as archive_store  # noqa: E402  (lives next to this file)
import mapsearch  # noqa: E402
VERSION = "0.3.3"
REPO = "jammastergirish/offlinenalanda"  # where new versions are published, as GitHub releases
USER_AGENT = f"{NAME}/{VERSION} (offline library)"

KIWIX_VERSION = "3.8.2"
ZIM_BASE = "https://download.kiwix.org/zim/"

DEFAULT_CONFIG = {
    "port": 8700,
    "kiwix_port": 8701,
    "kolibri_port": 8702,
    "ollama_url": "http://127.0.0.1:11434",
    "check_every_hours": 24,
    "check_app_updates": True,  # look for a newer OfflineNalanda once a day
    "keep_free_gb": 20,
    # Each collection is a folder on download.kiwix.org/zim/ plus a file-name prefix.
    # The updater keeps the newest dated file for each one.
    # Nothing downloads until you finish the setup screen (or Settings) and press Start.
    "setup_done": False,
    "collections": [],
    # Offline maps: a low-detail world map always, plus street-level detail for these areas.
    # Each area is {"name": ..., "bbox": [west, south, east, north]}.
    "maps": {"areas": [], "world_detail": False, "refresh_days": 90},
    "kolibri": False,  # Khan Academy-style lessons, served by Kolibri
    "archives": [],  # your own Gmail, Drive and X archives; the files stay where they are
}


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def load_config() -> dict:
    HOME.mkdir(parents=True, exist_ok=True)
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_FILE.exists():
        cfg.update(json.loads(CONFIG_FILE.read_text()))
    else:
        CONFIG_FILE.write_text(json.dumps(DEFAULT_CONFIG, indent=2) + "\n")
    return cfg


def save_config(cfg: dict) -> None:
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2) + "\n")


def http_get(
    url: str, timeout: float = 30, method: str = "GET", headers: dict | None = None
):
    req = urllib.request.Request(
        url, method=method, headers={"User-Agent": USER_AGENT, **(headers or {})}
    )
    return urllib.request.urlopen(req, timeout=timeout)


def online() -> bool:
    try:
        with http_get("https://download.kiwix.org/", timeout=8, method="HEAD"):
            return True
    except Exception:
        return False


# ---------------------------------------------------------------- kiwix-serve


def kiwix_bin() -> Path:
    return BIN / "kiwix-serve"


def install_kiwix() -> None:
    """Download Kiwix's own macOS build of kiwix-serve into ~/OfflineNalanda/bin."""
    if kiwix_bin().exists():
        return
    arch = "arm64" if platform.machine() == "arm64" else "x86_64"
    url = f"https://download.kiwix.org/release/kiwix-tools/kiwix-tools_macos-{arch}-{KIWIX_VERSION}.tar.gz"
    BIN.mkdir(parents=True, exist_ok=True)
    tgz = BIN / "kiwix-tools.tar.gz"
    log(f"Downloading kiwix-serve {KIWIX_VERSION} from {url}")
    with http_get(url, timeout=120) as r, open(tgz, "wb") as f:
        shutil.copyfileobj(r, f)
    with http_get(url + ".md5") as r:
        expected = r.read().decode().split()[0]
    if hashlib.md5(tgz.read_bytes()).hexdigest() != expected:
        tgz.unlink()
        raise SystemExit(
            "kiwix-tools download was corrupted (checksum mismatch); run again."
        )
    with tarfile.open(tgz) as t:
        member = next(m for m in t.getmembers() if m.name.endswith("/kiwix-serve"))
        member.name = "kiwix-serve"
        t.extract(member, BIN, filter="data")
    tgz.unlink()
    kiwix_bin().chmod(0o755)
    log("kiwix-serve installed")


class Kiwix:
    """Starts kiwix-serve on every .zim file in the library and restarts it when files change."""

    def __init__(self, port: int):
        self.port = port
        self.proc: subprocess.Popen | None = None
        self.lock = threading.Lock()

    @property
    def url(self) -> str:
        return f"http://[::1]:{self.port}"

    def zims(self) -> list[Path]:
        return sorted(LIBRARY.glob("*.zim"))

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def restart(self) -> None:
        with self.lock:
            self._stop()
            zims = self.zims()
            if not zims or not kiwix_bin().exists():
                return
            LOGS.mkdir(parents=True, exist_ok=True)
            out = open(LOGS / "kiwix-serve.log", "ab")
            self.proc = subprocess.Popen(
                [
                    str(kiwix_bin()),
                    # kiwix-serve 3.8.2 on macOS rejects 127.0.0.1 ("IP address is not available")
                    # but accepts ::1, the IPv6 loopback. Both keep it reachable from this Mac only.
                    "--address=::1",
                    f"--port={self.port}",
                    *map(str, zims),
                ],
                stdout=out,
                stderr=subprocess.STDOUT,
            )
            log(f"kiwix-serve started on {self.url} with {len(zims)} file(s)")

    def _stop(self) -> None:
        if self.running():
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None

    def stop(self) -> None:
        with self.lock:
            self._stop()

    def watch(self) -> None:
        """Restart kiwix-serve if it crashes."""
        while True:
            time.sleep(15)
            if not PAUSE.is_set() and not self.running() and self.zims():
                log("kiwix-serve is not running; starting it")
                self.restart()


# ---------------------------------------------------------------- updater


def zim_date(path_or_name: str) -> str:
    m = re.search(r"_(\d{4}-\d{2}[a-z]?)\.zim$", str(path_or_name))
    return m.group(1) if m else ""


def local_versions(name: str) -> list[Path]:
    pat = re.compile(rf"^{re.escape(name)}_\d{{4}}-\d{{2}}[a-z]?\.zim$")
    return sorted((f for f in LIBRARY.glob(f"{name}_*.zim") if pat.match(f.name)), key=zim_date)


def latest_remote(coll: dict) -> tuple[str, str, int]:
    """Return (file name, download URL, size in bytes) of the newest file for a collection."""
    folder = ZIM_BASE + coll["dir"] + "/"
    with http_get(folder) as r:
        listing = r.read().decode("utf-8", "replace")
    names = set(
        re.findall(rf'href="({re.escape(coll["name"])}_\d{{4}}-\d{{2}}[a-z]?\.zim)"', listing)
    )
    if not names:
        raise RuntimeError(f"no files named {coll['name']}_YYYY-MM.zim in {folder}")
    newest = max(names, key=zim_date)
    url = folder + newest
    with http_get(url, method="HEAD") as r:
        size = int(r.headers.get("Content-Length", 0))
    return newest, url, size


class Updater:
    def __init__(self, cfg: dict, kiwix: Kiwix | None):
        self.cfg = cfg
        self.kiwix = kiwix
        self.wake = threading.Event()
        self.lock = threading.Lock()
        self.state = {
            "status": "waiting",
            "message": "First check starts shortly",
            "progress": None,
            "last_check": None,
        }

    def set(self, **kw) -> None:
        with self.lock:
            self.state.update(kw)
        if "message" in kw and kw.get("status") not in ("downloading", "verifying"):
            log(f"updater: {kw['message']}")

    def snapshot(self) -> dict:
        with self.lock:
            return dict(self.state)

    def loop(self) -> None:
        self.wake.wait(20)  # let the web app come up first
        while True:
            self.wake.clear()
            if PAUSE.is_set():
                time.sleep(5)
                continue
            unfinished = self.check_all()
            hours = self.cfg["check_every_hours"]  # 0 means only when you press "Check for updates"
            # An interrupted download (usually: the Mac went offline) is retried after 15 minutes.
            self.wake.wait(15 * 60 if unfinished else (hours * 3600 if hours else None))

    def check_all(self) -> bool:
        """Check every collection once. Returns True if a download is still unfinished."""
        LIBRARY.mkdir(parents=True, exist_ok=True)
        if not self.cfg.get("setup_done"):
            self.set(status="setup", message="Choose what to download in Settings, then press Start", progress=None)
            return False
        self.set(
            status="checking", message="Checking for newer versions…", progress=None
        )
        if not online():
            self.set(
                status="offline",
                message="No internet connection; will check again later",
                last_check=time.time(),
            )
            return any(LIBRARY.glob("*.part"))
        unfinished = False
        todo = []
        for coll in list(self.cfg["collections"]):
            try:
                todo.append((coll, latest_remote(coll)))
            except Exception as e:
                unfinished = True
                self.set(status="error", message=f"{coll['name']}: {e}", progress=None)
        # Smallest first, so quick books aren't stuck behind a 120 GB Wikipedia download.
        for coll, remote in sorted(todo, key=lambda t: t[1][2]):
            if coll not in self.cfg["collections"]:
                continue  # removed meanwhile
            try:
                self.update_one(coll, remote)
            except Exception as e:  # keep going with the other collections
                unfinished = True
                self.set(status="error", message=f"{coll['name']}: {e}", progress=None)
        if not unfinished:
            self.set(
                status="idle",
                message="Everything is up to date",
                progress=None,
                last_check=time.time(),
            )
        return unfinished

    def update_one(self, coll: dict, remote: tuple[str, str, int]) -> None:
        name, url, size = remote
        have = local_versions(coll["name"])
        if have and zim_date(have[-1].name) >= zim_date(name):
            return
        dest = LIBRARY / name
        part = dest.with_name(name + ".part")
        already = part.stat().st_size if part.exists() else 0
        free = shutil.disk_usage(LIBRARY).free
        needed = size - already + self.cfg["keep_free_gb"] * 1e9
        if free < needed:
            raise RuntimeError(
                f"needs {needed / 1e9:.0f} GB free but only {free / 1e9:.0f} GB is free"
            )
        # Remove half-finished downloads of older versions.
        for stale in LIBRARY.glob(f"{coll['name']}_*.zim.part"):
            if stale != part:
                stale.unlink()
        self.download(url, part, size, name, lambda: coll in self.cfg["collections"])
        self.verify(url, part, name)
        if PAUSE.is_set():
            raise RuntimeError("paused while your data moves")
        part.rename(dest)
        log(f"updater: installed {name}")
        if self.kiwix:
            self.kiwix.restart()
        for old in local_versions(coll["name"]):
            if old != dest:
                log(f"updater: removing older version {old.name}")
                old.unlink()

    def download(self, url: str, part: Path, size: int, name: str, wanted=lambda: True) -> None:
        done = part.stat().st_size if part.exists() else 0
        if done >= size:
            return
        self.set(
            status="downloading",
            message=f"Downloading {name}",
            progress={"done": done, "total": size},
        )
        log(
            f"updater: downloading {name} ({size / 1e9:.1f} GB), resuming at {done / 1e9:.1f} GB"
        )
        try:
            r = http_get(url, timeout=60, headers={"Range": f"bytes={done}-"})
        except urllib.error.HTTPError as e:
            if e.code == 416:  # we already have every byte
                return
            raise
        with r:
            if r.status == 200:  # the server ignored the range; start again
                done = 0
            with open(part, "ab" if done else "wb") as f:
                last = 0.0
                while chunk := r.read(4 << 20):
                    if PAUSE.is_set():
                        raise RuntimeError("paused while your data moves")
                    if not wanted():
                        raise RuntimeError("removed from the library, so the download stopped")
                    f.write(chunk)
                    done += len(chunk)
                    if time.time() - last > 1:
                        last = time.time()
                        self.set(progress={"done": done, "total": size})
        if done < size:
            raise RuntimeError("download stopped early; it will resume later")

    def verify(self, url: str, part: Path, name: str) -> None:
        with http_get(url + ".sha256") as r:
            expected = r.read().decode().split()[0]
        total = part.stat().st_size
        self.set(
            status="verifying",
            message=f"Checking {name} is intact",
            progress={"done": 0, "total": total},
        )
        h = hashlib.sha256()
        done = 0
        with open(part, "rb") as f:
            while chunk := f.read(16 << 20):
                h.update(chunk)
                done += len(chunk)
                self.set(progress={"done": done, "total": total})
        if h.hexdigest() != expected:
            part.unlink()
            raise RuntimeError(
                "checksum did not match, so the file was deleted and will download again"
            )


# ---------------------------------------------------------------- offline Wikipedia lookup for Chat

STOPWORDS = set(
    [
        "a",
        "an",
        "the",
        "and",
        "or",
        "but",
        "if",
        "of",
        "to",
        "in",
        "on",
        "at",
        "by",
        "for",
        "with",
        "about",
        "from",
        "into",
        "over",
        "under",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "do",
        "does",
        "did",
        "have",
        "has",
        "had",
        "what",
        "which",
        "who",
        "whom",
        "whose",
        "when",
        "where",
        "why",
        "how",
        "can",
        "could",
        "should",
        "would",
        "will",
        "shall",
        "may",
        "might",
        "must",
        "i",
        "me",
        "my",
        "we",
        "our",
        "you",
        "your",
        "he",
        "she",
        "it",
        "its",
        "they",
        "them",
        "their",
        "this",
        "that",
        "these",
        "those",
        "tell",
        "explain",
        "please",
        "give",
        "show",
        "list",
        "describe",
        "there",
        "here",
        "not",
        "no",
        "yes",
        "than",
        "then",
        "so",
        "very",
        "much",
        "many",
        "more",
        "most",
        "some",
        "any",
        "all",
        "each",
        "just",
        "also",
    ]
)


class TextExtractor(HTMLParser):
    """Pull the readable paragraphs out of a Wikipedia article page."""

    KEEP = {"p", "li", "h2", "h3", "dd"}
    SKIP = {"script", "style", "table", "sup", "figure", "nav", "footer"}

    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self.keep = 0
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        elif tag in self.KEEP:
            self.keep += 1

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self.skip = max(0, self.skip - 1)
        elif tag in self.KEEP:
            self.keep = max(0, self.keep - 1)
            self.parts.append("\n")

    def handle_data(self, data):
        if self.keep and not self.skip:
            self.parts.append(data)

    def text(self) -> str:
        t = re.sub(r"[ \t]+", " ", "".join(self.parts))
        return re.sub(r"\n\s*\n+", "\n\n", t).strip()


def search_terms(question: str) -> list[str]:
    words = re.findall(r"[\w'-]+", question.lower())
    kept = [w for w in words if w not in STOPWORDS and len(w) > 1]
    return kept[:10] or [question[:200]]


def kiwix_search(kiwix: Kiwix, pattern: str, n: int) -> list[ET.Element]:
    params = [("pattern", pattern), ("format", "xml"), ("pageLength", str(n))]
    params += [("books.name", z.stem) for z in kiwix.zims()]
    with http_get(
        f"{kiwix.url}/search?{urllib.parse.urlencode(params)}", timeout=15
    ) as r:
        root = ET.fromstring(r.read())
    return [i for i in root.iter("item") if (i.findtext("link") or "").strip()]


def wiki_lookup(
    kiwix: Kiwix, question: str, n: int = 3, chars: int = 3500
) -> list[dict]:
    """Search every book kiwix-serve has open and return the top articles as plain text."""
    if not kiwix.running():
        return []
    # Kiwix only returns articles that contain every search word. Questions often carry
    # extra words ("in two sentences"), so drop words from the end until something matches.
    terms = search_terms(question)
    items: list[ET.Element] = []
    try:
        for k in range(len(terms), 0, -1):
            items = kiwix_search(kiwix, " ".join(terms[:k]), n)
            if items:
                break
    except Exception as e:
        log(f"chat: Wikipedia search failed: {e}")
        return []
    results = []
    for item in items:
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        if not link:
            continue
        try:
            with http_get(urllib.parse.urljoin(kiwix.url + "/", link), timeout=15) as r:
                p = TextExtractor()
                p.feed(r.read().decode("utf-8", "replace"))
            text = p.text()[:chars]
        except Exception:
            text = (item.findtext("description") or "").strip()
        # The link is a path like /content/<book>/<Article>, which OfflineNalanda serves itself.
        results.append({"title": title, "url": link, "text": text})
        if len(results) >= n:
            break
    return results


def sources_prompt(sources: list[dict]) -> str:
    blocks = "\n\n".join(
        f"[{i}] {s['title']}\n{s['text']}" for i, s in enumerate(sources, 1)
    )
    return (
        "You are the assistant inside OfflineNalanda, an offline library. The user's question was searched in "
        "offline Wikipedia, and the excerpts below came back. Use them when they are relevant and cite them "
        "inline as [1], [2], and so on. If they don't cover the question, say so briefly and answer from your "
        "own knowledge, making clear which parts come from the articles and which do not.\n\n"
        + blocks
    )


# ---------------------------------------------------------------- library pages
#
# OfflineNalanda serves Kiwix's pages itself, at the same paths kiwix-serve uses (/content/...),
# so every relative link inside an article keeps working. On the way through it adds its
# own stylesheet and header to each article page.

KIWIX_PATHS = ("/content/", "/skin/", "/raw/", "/random", "/suggest", "/catalog/")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # pass redirects back to the browser instead of following them


no_redirect = urllib.request.build_opener(_NoRedirect)
esc = html.escape


def nav_bar(query: str = "", active: str = "") -> str:
    def link(href, label):
        cls = ' class="on"' if active == label else ""
        return f'<a href="{href}"{cls}>{label}</a>'

    return (
        '<div class="nl-bar"><a class="nl-brand" href="/"><span class="dev">नालन्दा</span>'
        '<span class="lat">OfflineNalanda</span></a>'
        '<form class="nl-search" action="/library/search" role="search">'
        f'<input name="q" value="{esc(query)}" placeholder="Search the library…" autocomplete="off">'
        "</form><nav>"
        + link("/library", "Library")
        + link("/chat", "Chat")
        + link("/maps", "Maps")
        + link("/archives", "Archives")
        + link("/settings", "Settings")
        + "</nav></div>"
    )


def restyle(page: str) -> str:
    """Add OfflineNalanda's stylesheet and header to a Kiwix article page."""
    css = '<link rel="stylesheet" href="/static/bar.css"><link rel="stylesheet" href="/static/wiki.css">'
    page = re.sub(r"</head>", css + "</head>", page, count=1, flags=re.IGNORECASE)
    return re.sub(
        r"(<body\b[^>]*>)",
        lambda m: m.group(1) + nav_bar(),
        page,
        count=1,
        flags=re.IGNORECASE | re.DOTALL,
    )


def app_page(title: str, body: str, query: str = "", active: str = "") -> bytes:
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)} · OfflineNalanda</title>
<link rel="stylesheet" href="/static/style.css"><link rel="stylesheet" href="/static/bar.css">
</head><body>{nav_bar(query, active)}<main class="lib">{body}</main></body></html>""".encode()


def catalog(kiwix: Kiwix) -> list[dict]:
    """Title, description and size of every book kiwix-serve has open."""
    ns = {"a": "http://www.w3.org/2005/Atom"}
    info = {}
    try:
        with http_get(f"{kiwix.url}/catalog/v2/entries?count=500", timeout=10) as r:
            root = ET.fromstring(r.read())
        for e in root.findall("a:entry", ns):
            href = next(
                (
                    l.get("href")
                    for l in e.findall("a:link", ns)
                    if l.get("type") == "text/html"
                ),
                "",
            )
            info[href.rsplit("/", 1)[-1]] = {
                "title": e.findtext("a:title", "", ns),
                "summary": e.findtext("a:summary", "", ns),
                "articles": int(e.findtext("a:articleCount", "0", ns) or 0),
            }
    except Exception:
        pass
    books = []
    for z in kiwix.zims():
        b = info.get(z.stem, {"title": z.stem, "summary": "", "articles": 0})
        books.append(
            {**b, "id": z.stem, "size": z.stat().st_size, "date": zim_date(z.name)}
        )
    return books


def library_page(kiwix: Kiwix) -> bytes:
    books = catalog(kiwix)
    if not books:
        cards = '<p class="muted">No books yet. The updater downloads Wikipedia when the Mac is online; progress shows on the <a href="/">home page</a>.</p>'
    else:
        cards = "".join(
            f"""<article class="card book">
  <h2><a href="/content/{esc(b["id"])}">{esc(b["title"])}</a></h2>
  <p class="sub">{esc(b["summary"])}</p>
  <p class="small muted">{b["articles"]:,} articles · {b["size"] / 1e9:.1f} GB · version {esc(b["date"])}</p>
  <div class="actions"><a class="btn primary" href="/content/{esc(b["id"])}">Open</a>
  <a class="btn" href="/random?content={esc(b["id"])}">Random article</a></div>
</article>"""
            for b in books
        )
    body = f"""<div class="lib-head"><h1>Library</h1><a class="btn" href="/library/add">+ Add books</a></div>
<form class="big-search" action="/library/search"><input name="q" placeholder="Search every book…" autofocus></form>
<section class="cards">{cards}</section>"""
    return app_page("Library", body, active="Library")


def search_page(kiwix: Kiwix, q: str, start: int) -> bytes:
    per = 20
    hits, total = [], 0
    if q.strip():
        params = [
            ("pattern", q),
            ("format", "xml"),
            ("pageLength", str(per)),
            ("start", str(start)),
        ]
        params += [("books.name", z.stem) for z in kiwix.zims()]
        try:
            with http_get(
                f"{kiwix.url}/search?{urllib.parse.urlencode(params)}", timeout=20
            ) as r:
                root = ET.fromstring(r.read())
            total = int(
                root.findtext(".//{http://a9.com/-/spec/opensearch/1.1/}totalResults")
                or 0
            )
            for it in root.iter("item"):
                snippet = (it.findtext("description") or "").split(
                    " Hidden categories:"
                )[0]
                # Kiwix marks matching words with <b>; keep those and escape everything else.
                snippet = (
                    esc(snippet)
                    .replace("&lt;b&gt;", "<b>")
                    .replace("&lt;/b&gt;", "</b>")
                )
                hits.append(
                    (
                        it.findtext("title") or "",
                        it.findtext("link") or "",
                        snippet,
                        it.findtext("book/title") or "",
                    )
                )
        except Exception as e:
            log(f"library search failed: {e}")
    if not q.strip():
        body = "<h1>Search</h1><p class='muted'>Type something in the search box above.</p>"
    elif not hits:
        body = f"<h1>No results for “{esc(q)}”</h1><p class='muted'>Try fewer or different words.</p>"
    else:
        items = "".join(
            f'<li><a href="{esc(link)}">{esc(title)}</a><p>{snip}</p><span class="small muted">{esc(book)}</span></li>'
            for title, link, snip, book in hits
        )
        qs = lambda s: "/library/search?" + urllib.parse.urlencode({"q": q, "start": s})
        pager = ""
        if start > 0:
            pager += f'<a class="btn" href="{qs(max(0, start - per))}">← Previous</a>'
        if start + per < total:
            pager += f'<a class="btn" href="{qs(start + per)}">Next →</a>'
        body = (
            f"<h1>Results for “{esc(q)}”</h1><p class='small muted'>{total:,} articles · "
            f"showing {start + 1}–{start + len(hits)}</p><ol class='results'>{items}</ol>"
            f"<div class='actions'>{pager}</div>"
        )
    return app_page(f"Search: {q}", body, query=q)


# ---------------------------------------------------------------- offline maps
#
# Map data comes from Protomaps' daily OpenStreetMap builds (one 140 GB file for the world).
# The pmtiles tool cuts out just the parts we want, fetching only those bytes:
#   overview.pmtiles  the whole world, zoom 0-6 (countries, regions, big cities)
#   detail.pmtiles    street-level detail (zoom 0-15) for the areas you choose
# The browser draws them with MapLibre, straight from these files; no map server needed.

PMTILES_VERSION = "1.31.2"
OVERTURE_VERSION = "2.1.1"  # Overture Maps' download tool, run through uv for street addresses
PMTILES_SHA256 = {  # from GitHub's record of the release files
    "arm64": "40528f7f616fcbf91207cd48c8fc023d213f6d86c0cbf1f748732803d1880f3d",
    "x86_64": "1f0dc02eee6c58312dd6c509faee1b5c32f0596568af1bf51f1b034e7a88a65b",
}
NPM_PACKAGES = [  # (package, version, files to keep)
    ("maplibre-gl", "5.24.1", ["dist/maplibre-gl.js", "dist/maplibre-gl.css"]),
    ("pmtiles", "4.5.0", ["dist/pmtiles.js"]),
    ("@protomaps/basemaps", "5.7.2", ["dist/basemaps.js"]),
]
ASSETS_URL = (
    "https://github.com/protomaps/basemaps-assets/archive/refs/heads/main.tar.gz"
)
BUILDS_URL = "https://build-metadata.protomaps.dev/builds.json"
OVERVIEW_ZOOM = 6
DETAIL_ZOOM = 15


def pmtiles_bin() -> Path:
    return BIN / "pmtiles"


def install_map_tools() -> None:
    """Download the pmtiles tool, the map libraries, and the fonts and icons maps use."""
    BIN.mkdir(parents=True, exist_ok=True)
    VENDOR.mkdir(parents=True, exist_ok=True)
    if not pmtiles_bin().exists():
        arch = "arm64" if platform.machine() == "arm64" else "x86_64"
        base = f"https://github.com/protomaps/go-pmtiles/releases/download/v{PMTILES_VERSION}/"
        name = f"go-pmtiles-{PMTILES_VERSION}_Darwin_{arch}.zip"
        log(f"Downloading the pmtiles tool {PMTILES_VERSION}")
        with http_get(base + name, timeout=120) as r:
            data = r.read()
        if hashlib.sha256(data).hexdigest() != PMTILES_SHA256[arch]:
            raise RuntimeError("pmtiles download failed its checksum")
        zf = zipfile.ZipFile(io.BytesIO(data))
        pmtiles_bin().write_bytes(zf.read("pmtiles"))
        pmtiles_bin().chmod(0o755)
    for pkg, version, files in NPM_PACKAGES:
        dest = VENDOR / pkg.split("/")[-1]
        if all((dest / Path(f).name).exists() for f in files):
            continue
        log(f"Downloading {pkg} {version}")
        with http_get(f"https://registry.npmjs.org/{pkg}/{version}") as r:
            dist = json.load(r)["dist"]
        with http_get(dist["tarball"], timeout=120) as r:
            data = r.read()
        algo, digest = dist["integrity"].split("-", 1)
        if base64.b64encode(hashlib.new(algo, data).digest()).decode() != digest:
            raise RuntimeError(f"{pkg} download failed its checksum")
        dest.mkdir(parents=True, exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(data)) as t:
            for f in files:
                (dest / Path(f).name).write_bytes(t.extractfile(f"package/{f}").read())
    assets = VENDOR / "basemaps-assets"
    if not (assets / "fonts").exists():
        log("Downloading map fonts and icons")
        with http_get(ASSETS_URL, timeout=120) as r:
            data = r.read()
        with tarfile.open(fileobj=io.BytesIO(data)) as t:
            for m in t.getmembers():
                parts = m.name.split("/", 1)
                if len(parts) == 2 and (
                    parts[1].startswith("fonts/") or parts[1].startswith("sprites/v4/")
                ):
                    m.name = parts[1]
                    t.extract(m, assets, filter="data")


def latest_map_build() -> dict:
    with http_get(BUILDS_URL) as r:
        builds = json.load(r)
    b = builds[-1]
    return {
        "key": b["key"],
        "url": "https://build.protomaps.com/" + b["key"],
        "size": b["size"],
        "md5": b.get("md5sum", ""),
    }


def areas_geojson(areas: list[dict]) -> dict:
    polys = [
        [[[w, s], [e, s], [e, n], [w, n], [w, s]]]
        for w, s, e, n in (a["bbox"] for a in areas)
    ]
    return {
        "type": "Feature",
        "properties": {},
        "geometry": {"type": "MultiPolygon", "coordinates": polys},
    }


class MapUpdater:
    """Keeps overview.pmtiles and detail.pmtiles in step with the config and fresh data."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.wake = threading.Event()
        self.lock = threading.Lock()
        self.state = {
            "status": "waiting",
            "message": "Maps start shortly",
            "progress": None,
        }

    @property
    def meta_file(self) -> Path:
        return MAPS / "maps.json"

    def meta(self) -> dict:
        try:
            return json.loads(self.meta_file.read_text())
        except Exception:
            return {}

    def set(self, **kw) -> None:
        with self.lock:
            self.state.update(kw)
        if "message" in kw and kw.get("status") != "downloading":
            log(f"maps: {kw['message']}")

    def snapshot(self) -> dict:
        with self.lock:
            s = dict(self.state)
        m = self.meta()
        files = {n: (MAPS / f"{n}.pmtiles") for n in ("overview", "detail")}
        s["files"] = {
            n: {"size": f.stat().st_size, "build": m.get(n, {}).get("build")}
            for n, f in files.items()
            if f.exists()
        }
        s["areas"] = self.cfg["maps"]["areas"]
        s["world_detail"] = self.cfg["maps"]["world_detail"]
        return s

    def areas_key(self) -> str:
        m = self.cfg["maps"]
        return (
            "world"
            if m["world_detail"]
            else hashlib.sha1(
                json.dumps(m["areas"], sort_keys=True).encode()
            ).hexdigest()
        )

    def loop(self) -> None:
        self.wake.wait(25)
        while True:
            self.wake.clear()
            if PAUSE.is_set():
                time.sleep(5)
                continue
            ok = self.check()
            self.wake.wait(6 * 3600 if ok else 15 * 60)

    def check(self) -> bool:
        MAPS.mkdir(parents=True, exist_ok=True)
        if not self.cfg.get("setup_done"):
            self.set(status="setup", message="Maps start once you press Start in Settings", progress=None)
            return False
        try:
            install_map_tools()
        except Exception as e:
            self.set(status="error", message=f"Could not install map tools yet: {e}")
            return False
        meta = self.meta()
        stale = lambda part: (
            time.time() - meta.get(part, {}).get("at", 0)
            > self.cfg["maps"]["refresh_days"] * 86400
        )
        overview = MAPS / "overview.pmtiles"
        detail = MAPS / "detail.pmtiles"
        want_detail = self.cfg["maps"]["world_detail"] or bool(
            self.cfg["maps"]["areas"]
        )
        need_overview = not overview.exists() or stale("overview")
        need_detail = want_detail and (
            not detail.exists()
            or stale("detail")
            or meta.get("detail", {}).get("areas") != self.areas_key()
        )
        if not self.cfg["maps"]["world_detail"]:
            (MAPS / "detail.pmtiles.world.part").unlink(missing_ok=True)
        if not want_detail and detail.exists():
            detail.unlink()
            meta.pop("detail", None)
            self.meta_file.write_text(json.dumps(meta))
        if not (need_overview or need_detail):
            self.index_places()
            self.set(status="idle", message="Maps are up to date", progress=None)
            return True
        if not online():
            self.set(
                status="offline",
                message="No internet connection; maps will update later",
                progress=None,
            )
            return False
        try:
            build = latest_map_build()
            if need_overview:
                self.set(
                    status="downloading",
                    message="Downloading the world overview map",
                    progress=None,
                )
                self.extract(build, overview, ["--maxzoom", str(OVERVIEW_ZOOM)])
                meta["overview"] = {"build": build["key"], "at": time.time()}
                self.meta_file.write_text(json.dumps(meta))
            if need_detail:
                key = (
                    self.areas_key()
                )  # read before downloading, in case areas change meanwhile
                if self.cfg["maps"]["world_detail"]:
                    self.set(
                        status="downloading",
                        message="Downloading the whole world in detail",
                        progress={"done": 0, "total": build["size"]},
                    )
                    self.download_world(build, detail)
                else:
                    region = MAPS / "areas.geojson"
                    region.write_text(
                        json.dumps(areas_geojson(self.cfg["maps"]["areas"]))
                    )
                    self.set(
                        status="downloading",
                        message="Downloading street-level detail for your areas",
                        progress=None,
                    )
                    self.extract(
                        build,
                        detail,
                        ["--region", str(region), "--maxzoom", str(DETAIL_ZOOM)],
                    )
                meta["detail"] = {
                    "build": build["key"],
                    "at": time.time(),
                    "areas": key,
                }
                self.meta_file.write_text(json.dumps(meta))
            self.index_places()
            self.set(status="idle", message="Maps are up to date", progress=None)
            return self.areas_key() == meta.get("detail", {}).get(
                "areas", self.areas_key()
            )
        except Exception as e:
            self.set(status="error", message=f"Map download failed: {e}", progress=None)
            return False

    def address_file(self, area: dict) -> Path:
        w, s_, e, n = area["bbox"]
        return MAPS / "addresses" / f"{hashlib.sha1(f'{w},{s_},{e},{n}'.encode()).hexdigest()[:12]}.jsonl"

    def fetch_addresses(self) -> list[Path]:
        """Street addresses for each area on your list, from Overture Maps (largely OpenAddresses data).
        Each area's file is kept and refreshed when the maps are. With the whole world in detail the
        list still counts: it says where you want addresses (the world's would be hundreds of gigabytes)."""
        files = []
        wanted = {self.address_file(a) for a in self.cfg["maps"]["areas"]}
        for old in (MAPS / "addresses").glob("*.jsonl"):
            if old not in wanted:
                old.unlink()  # that area was removed
        for area in self.cfg["maps"]["areas"]:
            f = self.address_file(area)
            fresh = f.exists() and time.time() - f.stat().st_mtime < self.cfg["maps"]["refresh_days"] * 86400
            if not fresh and online() and not PAUSE.is_set():
                self.set(status="downloading", message=f"Downloading street addresses for {area['name']}…", progress=None)
                f.parent.mkdir(parents=True, exist_ok=True)
                part = f.with_suffix(".part")
                w, s_, e, n = area["bbox"]
                with open(LOGS / "addresses.log", "ab") as out:
                    r = subprocess.run([uv_path(), "tool", "run", f"overturemaps@{OVERTURE_VERSION}", "download",
                                        f"--bbox={w},{s_},{e},{n}", "-f", "geojsonseq", "--type=address",
                                        "-o", str(part)], stdout=out, stderr=subprocess.STDOUT)
                for leftover in f.parent.glob("*.state"):
                    leftover.unlink()  # the download tool's own resume file
                if r.returncode == 0 and part.exists():
                    mapsearch.compact_addresses(part, f)  # keep only what search needs: about a tenth of the size
                    part.unlink()
                    log(f"maps: downloaded addresses for {area['name']}")
                else:
                    part.unlink(missing_ok=True)
                    log(f"maps: couldn't download addresses for {area['name']} (see {LOGS / 'addresses.log'})")
            if f.exists():
                files.append(f)
        return files

    @staticmethod
    def _stale(db: Path, sources: list[Path]) -> bool:
        """True when an index is missing, older than its source files, or built from a different set."""
        existing = [f for f in sources if f.exists()]
        listed = db.with_suffix(".sources")
        names = "\n".join(sorted(str(f) for f in existing))
        newest = max((f.stat().st_mtime for f in existing), default=0)
        return not (db.exists() and db.stat().st_mtime >= newest and listed.exists() and listed.read_text() == names)

    @staticmethod
    def _mark_built(db: Path, sources: list[Path]) -> None:
        db.with_suffix(".sources").write_text("\n".join(sorted(str(f) for f in sources if f.exists())))

    def index_places(self) -> None:
        """Keep the two search indexes current: map places (slow to build) and street addresses (fast).
        They're separate so adding an area for addresses doesn't mean re-reading every map tile."""
        maps = [MAPS / "overview.pmtiles", MAPS / "detail.pmtiles"]
        places_db = MAPS / "places.db"
        if any(f.exists() for f in maps) and self._stale(places_db, maps):
            world = self.cfg["maps"]["world_detail"]
            self.set(status="indexing", message="Building the place search index…", progress=None)
            files = [(maps[0], None, {"places"}),
                     # The whole world in detail is too big to index every shop and street: towns only.
                     (maps[1], 10 if world else None, {"places"} if world else mapsearch.LAYERS)]
            try:
                n = mapsearch.build_index(files, places_db, lambda name, done: self.set(
                    message=f"Building the place search index… {done:,} map tiles read"))
                self._mark_built(places_db, maps)
                log(f"maps: indexed {n:,} places for search")
            except Exception as e:
                log(f"maps: place index failed: {e}")
        try:
            addresses = self.fetch_addresses()
        except Exception as e:
            log(f"maps: address download failed: {e}")
            addresses = sorted((MAPS / "addresses").glob("*.jsonl"))
        addresses_db = MAPS / "addresses.db"
        if not addresses:
            addresses_db.unlink(missing_ok=True)
            addresses_db.with_suffix(".sources").unlink(missing_ok=True)
        elif self._stale(addresses_db, addresses):
            self.set(status="indexing", message="Adding street addresses to search…", progress=None)
            try:
                n = mapsearch.build_addresses(addresses, addresses_db)
                self._mark_built(addresses_db, addresses)
                log(f"maps: indexed {n:,} street addresses for search")
            except Exception as e:
                log(f"maps: address index failed: {e}")

    def extract(self, build: dict, dest: Path, args: list[str]) -> None:
        part = dest.with_name(dest.name + ".part")
        part.unlink(missing_ok=True)
        LOGS.mkdir(parents=True, exist_ok=True)
        with open(LOGS / "pmtiles.log", "ab") as out:
            proc = subprocess.Popen(
                [
                    str(pmtiles_bin()),
                    "extract",
                    build["url"],
                    str(part),
                    *args,
                    "--download-threads",
                    "8",
                ],
                stdout=out,
                stderr=subprocess.STDOUT,
            )
            while proc.poll() is None:
                time.sleep(2)
                if PAUSE.is_set():
                    proc.kill()
                    raise RuntimeError("paused while your data moves")
                size = part.stat().st_size if part.exists() else 0
                self.set(progress={"done": size, "total": 0})
        if proc.returncode != 0 or not part.exists():
            raise RuntimeError(f"pmtiles extract failed (see {LOGS / 'pmtiles.log'})")
        part.replace(dest)

    def download_world(self, build: dict, dest: Path) -> None:
        part = dest.with_name(dest.name + ".world.part")
        free = shutil.disk_usage(MAPS).free
        if free < build["size"] + self.cfg["keep_free_gb"] * 1e9:
            raise RuntimeError(
                f"needs {build['size'] / 1e9:.0f} GB free; only {free / 1e9:.0f} GB is free"
            )
        done = part.stat().st_size if part.exists() else 0
        try:
            r = http_get(build["url"], timeout=60, headers={"Range": f"bytes={done}-"})
        except urllib.error.HTTPError as e:
            if e.code != 416:
                raise
            r = None
        if r:
            with r:
                if r.status == 200:
                    done = 0
                with open(part, "ab" if done else "wb") as f:
                    last = 0.0
                    while chunk := r.read(4 << 20):
                        if PAUSE.is_set():
                            raise RuntimeError("paused while your data moves")
                        if not self.cfg["maps"]["world_detail"]:
                            raise RuntimeError("whole-world download was switched off")
                        f.write(chunk)
                        done += len(chunk)
                        if time.time() - last > 1:
                            last = time.time()
                            self.set(progress={"done": done, "total": build["size"]})
        if part.stat().st_size < build["size"]:
            raise RuntimeError("download stopped early; it will resume later")
        if build["md5"]:
            self.set(message="Checking the world map is intact", progress=None)
            h = hashlib.md5()
            with open(part, "rb") as f:
                while chunk := f.read(16 << 20):
                    h.update(chunk)
            if base64.b64encode(h.digest()).decode() != build["md5"]:
                part.unlink()
                raise RuntimeError(
                    "checksum did not match, so the file was deleted and will download again"
                )
        part.replace(dest)


def estimate_area(bbox: list[float]) -> int:
    """Ask pmtiles how many bytes an area would take, without downloading it."""
    build = latest_map_build()
    w, s, e, n = bbox
    out = subprocess.run(
        [
            str(pmtiles_bin()),
            "extract",
            build["url"],
            "/dev/null",
            "--dry-run",
            f"--bbox={w},{s},{e},{n}",
            "--maxzoom",
            str(DETAIL_ZOOM),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    text = out.stdout + out.stderr
    m = re.search(r"archive size of ([\d.]+) ?([kKMGT]?B)", text)
    if not m:
        raise RuntimeError(text.strip()[-300:] or "pmtiles gave no estimate")
    mult = {"B": 1, "KB": 1e3, "kB": 1e3, "MB": 1e6, "GB": 1e9, "TB": 1e12}[m.group(2)]
    return int(float(m.group(1)) * mult)


# ---------------------------------------------------------------- lessons (Kolibri)
#
# Kolibri is Learning Equality's offline learning app (Khan Academy and much more).
# OfflineNalanda installs it into its own Python environment and keeps it running while the
# Lessons setting is on. You pick courses inside Kolibri itself.

KOLIBRI_VERSION = "0.19.5"
KOLIBRI_DIR = DATA / "kolibri"


class Lessons:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.proc: subprocess.Popen | None = None
        self.wake = threading.Event()
        self.state = {"status": "off", "message": "Lessons are switched off"}

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.cfg['kolibri_port']}"

    @property
    def exe(self) -> Path:
        return KOLIBRI_DIR / "venv" / "bin" / "kolibri"

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def install(self) -> None:
        uv = shutil.which("uv") or str(Path.home() / ".local" / "bin" / "uv")
        self.state = {"status": "installing", "message": "Installing Kolibri (about 270 MB)…"}
        log("lessons: installing Kolibri")
        venv = KOLIBRI_DIR / "venv"
        subprocess.run([uv, "venv", "-q", "--python", "3.13", str(venv)], check=True)
        subprocess.run([uv, "pip", "install", "-q", "--python", str(venv / "bin" / "python"),
                        f"kolibri=={KOLIBRI_VERSION}"], check=True)

    def start(self) -> None:
        env = {
            **os.environ,
            "KOLIBRI_HOME": str(KOLIBRI_DIR / "data"),
            "KOLIBRI_HTTP_PORT": str(self.cfg["kolibri_port"]),
            "KOLIBRI_LISTEN_ADDRESS": "127.0.0.1",  # this Mac only
            "KOLIBRI_ZEROCONF_ENABLED": "False",    # don't announce itself on the network
            "KOLIBRI_DISABLE_PING": "True",         # don't send usage reports to Kolibri's makers
        }
        LOGS.mkdir(parents=True, exist_ok=True)
        out = open(LOGS / "kolibri.log", "ab")
        self.proc = subprocess.Popen([str(self.exe), "start", "--foreground"], env=env,
                                     stdout=out, stderr=subprocess.STDOUT)
        log(f"lessons: Kolibri started on {self.url}")

    def stop(self) -> None:
        if self.running():
            self.proc.terminate()
            try:
                self.proc.wait(20)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None

    def loop(self) -> None:
        while True:
            want = self.cfg.get("kolibri") and self.cfg.get("setup_done") and not PAUSE.is_set()
            try:
                if want and not self.exe.exists():
                    if not online():
                        self.state = {"status": "offline", "message": "Kolibri installs once the Mac is online"}
                    else:
                        self.install()
                if want and self.exe.exists() and not self.running():
                    self.start()
                if want and self.running():
                    self.state = {"status": "on", "message": "Kolibri is running"}
                if not want and self.running():
                    self.stop()
                if not want:
                    self.state = {"status": "off", "message": "Lessons are switched off in Settings"}
            except Exception as e:
                self.state = {"status": "error", "message": f"Kolibri problem: {e}"}
                log(f"lessons: {e}")
            self.wake.wait(30)
            self.wake.clear()


# ---------------------------------------------------------------- book catalog
#
# Kiwix publishes a catalog of every book it offers. OfflineNalanda keeps a copy (so the
# "Add books" page still works offline) and suggests a short list of useful ones.

CATALOG_URL = "https://library.kiwix.org/catalog/v2/entries?lang={lang}&count=-1"
CATALOG_FILE = HOME / "catalog.json"
FEATURED = [
    ("Reference", ["wikipedia_en_medicine_maxi", "wiktionary_en_all_nopic", "wikivoyage_en_all_maxi",
                   "wikiquote_en_all_maxi", "wikisource_en_all_maxi", "wikibooks_en_all_maxi",
                   "wikiversity_en_all_maxi", "wikipedia_hi_all_maxi"]),
    ("Practical", ["ifixit_en_all", "zimgit-post-disaster_en", "zimgit-medicine_en", "zimgit-water_en",
                   "zimgit-food-preparation_en", "zimgit-knots_en", "appropedia_en_all_maxi",
                   "diy.stackexchange.com_en_all", "gardening.stackexchange.com_en_all",
                   "cooking.stackexchange.com_en_all", "outdoors.stackexchange.com_en_all"]),
    ("Books and learning", ["gutenberg_en_all", "phet_en_all", "khanacademy_en_all"]),
    ("Programming", ["stackoverflow.com_en_all", "devdocs_en_python"]),
]
_catalog_lock = threading.Lock()


def fetch_catalog() -> list[dict]:
    ns = {"a": "http://www.w3.org/2005/Atom"}
    books = {}
    for lang in ("eng", "hin"):
        with http_get(CATALOG_URL.format(lang=lang), timeout=60) as r:
            root = ET.fromstring(r.read())
        for e in root.findall("a:entry", ns):
            acq = [l for l in e.findall("a:link", ns) if l.get("type") == "application/x-zim"]
            if not acq:
                continue
            m = re.search(r"/zim/([^/]+)/(.+)_(\d{4}-\d{2}[a-z]?)\.zim", acq[0].get("href", ""))
            if not m:
                continue
            books[m.group(2)] = {
                "dir": m.group(1), "name": m.group(2), "date": m.group(3),
                "title": e.findtext("a:title", "", ns), "summary": e.findtext("a:summary", "", ns),
                "flavour": e.findtext("a:flavour", "", ns), "language": lang,
                "size": int(acq[0].get("length") or 0),
                "articles": int(e.findtext("a:articleCount", "0", ns) or 0),
            }
    return sorted(books.values(), key=lambda b: (b["title"].lower(), b["name"]))


def catalog_books() -> dict:
    """The cached catalog, refreshed when older than a day and the Mac is online."""
    with _catalog_lock:
        cached = json.loads(CATALOG_FILE.read_text()) if CATALOG_FILE.exists() else {"at": 0, "books": []}
        if time.time() - cached["at"] > 86400:
            try:
                cached = {"at": time.time(), "books": fetch_catalog()}
                CATALOG_FILE.write_text(json.dumps(cached))
            except Exception as e:
                log(f"catalog: could not refresh ({e}); using the saved copy")
        return cached


def book_state(cfg: dict, b: dict) -> dict:
    wanted = any(c["name"] == b["name"] for c in cfg["collections"])
    have = local_versions(b["name"])
    return {**b, "wanted": wanted, "installed": bool(have)}


FLAVOURS = {"maxi": "with pictures", "nopic": "no pictures", "mini": "short version"}


# ---------------------------------------------------------------- settings

WIKIPEDIA = re.compile(r"^wikipedia_en_all_(maxi|nopic|mini)$")
WIKI_CHOICES = {
    "maxi": "Full, with pictures",
    "nopic": "Full, without pictures",
    "mini": "Short version: the opening of every article",
    "none": "No Wikipedia",
}


def folder_size(path: Path) -> int:
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file()) if path.exists() else 0


def wiki_choice(cfg: dict) -> str:
    for c in cfg["collections"]:
        m = WIKIPEDIA.match(c["name"])
        if m:
            return m.group(1)
    return "none"


def remove_collection(cfg: dict, name: str, kiwix: Kiwix | None) -> None:
    cfg["collections"] = [c for c in cfg["collections"] if c["name"] != name]
    files = local_versions(name) + list(LIBRARY.glob(f"{name}_*.zim.part"))
    for f in files:
        f.unlink(missing_ok=True)
    if files and kiwix:
        kiwix.restart()


def settings_view(cfg: dict) -> dict:
    books = {b["name"]: b for b in catalog_books()["books"]}
    sizes = {k: books.get(f"wikipedia_en_all_{k}", {}).get("size", 0) for k in ("maxi", "nopic", "mini")}
    others = [{"name": c["name"], "title": books.get(c["name"], {}).get("title", c["name"]),
               "size": books.get(c["name"], {}).get("size", 0), "installed": bool(local_versions(c["name"]))}
              for c in cfg["collections"] if not WIKIPEDIA.match(c["name"])]
    return {
        "setup_done": cfg.get("setup_done", False),
        "wikipedia": wiki_choice(cfg),
        "wiki_choices": [{"id": k, "label": v, "size": sizes.get(k, 0)} for k, v in WIKI_CHOICES.items()],
        "books": others,
        "maps": cfg["maps"],
        "kolibri": cfg.get("kolibri", False),
        "start_at_login": login_item_on(),
        "check_every_hours": cfg["check_every_hours"],
        "keep_free_gb": cfg["keep_free_gb"],
        "ollama_url": cfg["ollama_url"],
        "home": str(HOME),
        "app": APP_UPDATE,
        "check_app_updates": cfg.get("check_app_updates", True),
        "data": {"path": str(DATA), "on_this_mac": DATA == HOME, "missing": not data_available(), "move": MOVE_STATE},
        "storage": {"Wikipedia and books": folder_size(LIBRARY), "Maps": folder_size(MAPS),
                    "Lessons": folder_size(KOLIBRI_DIR), "Saved chats": folder_size(CHATS),
                    "Archive search indexes": folder_size(DATA / "archives"),
                    "free": shutil.disk_usage(DATA if data_available() else HOME).free},
    }


def apply_settings(cfg: dict, body: dict, kiwix: Kiwix | None) -> None:
    if "wikipedia" in body and body["wikipedia"] in WIKI_CHOICES and body["wikipedia"] != wiki_choice(cfg):
        for c in list(cfg["collections"]):
            if WIKIPEDIA.match(c["name"]):
                remove_collection(cfg, c["name"], kiwix)
        if body["wikipedia"] != "none":
            cfg["collections"].insert(0, {"dir": "wikipedia", "name": f"wikipedia_en_all_{body['wikipedia']}"})
    if "check_every_hours" in body:
        cfg["check_every_hours"] = max(0, int(body["check_every_hours"]))
    if "keep_free_gb" in body:
        cfg["keep_free_gb"] = max(0, int(body["keep_free_gb"]))
    if "ollama_url" in body and re.match(r"^https?://[\w.\[\]:-]+/?$", str(body["ollama_url"])):
        cfg["ollama_url"] = str(body["ollama_url"]).rstrip("/")
    if "start_at_login" in body:
        set_login_item(bool(body["start_at_login"]))
    if "check_app_updates" in body:
        cfg["check_app_updates"] = bool(body["check_app_updates"])
    if "kolibri" in body:
        cfg["kolibri"] = bool(body["kolibri"])
    if "world_detail" in body:
        cfg["maps"]["world_detail"] = bool(body["world_detail"])
    if body.get("setup_done"):
        cfg["setup_done"] = True
    save_config(cfg)


# ---------------------------------------------------------------- moving big data to another drive

MOVE_STATE: dict = {"status": "idle"}


def restart_self(app) -> None:
    """Stop helper programs and start this app again in the same process (new settings, new code)."""
    for proc in (app.kiwix.proc, app.lessons.proc):
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(10)
            except Exception:
                proc.kill()
    log(f"{NAME} is restarting")
    script = app_script() if app_script().exists() else Path(__file__).resolve()
    os.execv(uv_path(), [uv_path(), "run", "--quiet", "--script", str(script), "run"])


def same_device(a: Path, b: Path) -> bool:
    return os.stat(a).st_dev == os.stat(b).st_dev


def move_data(app, parent: Path) -> None:
    """Copy the big data into parent/"OfflineNalanda Data" (or back into HOME), check it, then delete the old copy."""
    target = HOME if parent == HOME else parent / f"{NAME} Data"
    MOVE_STATE.update(status="moving", message="Pausing downloads…", done=0, total=0, error=None)
    PAUSE.set()
    try:
        app.kiwix.stop()
        app.lessons.stop()
        time.sleep(6)  # let downloads and indexing notice the pause and stop writing
        parts = [DATA / n for n in DATA_PARTS if (DATA / n).exists()]
        total = sum(folder_size(p) for p in parts)
        # Check space before creating anything, so a refused move leaves no empty folder behind.
        free = shutil.disk_usage(parent).free
        same_drive = same_device(parent, DATA)
        needed = total * 1.05 + 100e6  # a little room to spare
        if not same_drive and free < needed:
            raise RuntimeError(f"it needs {needed / 1e9:.1f} GB free there, but only {free / 1e9:.1f} GB is free")
        target.mkdir(parents=True, exist_ok=True)
        MOVE_STATE.update(total=total, message=f"Moving {total / 1e9:.1f} GB…")
        done = 0
        for src in parts:
            dst = target / src.name
            if dst.exists():
                raise RuntimeError(f"{dst} already exists; move it out of the way first")
            if same_drive:
                src.rename(dst)  # instant on the same drive
                done += folder_size(dst)
                continue
            for f in sorted(src.rglob("*")):
                rel = f.relative_to(src)
                if f.is_dir():
                    (dst / rel).mkdir(parents=True, exist_ok=True)
                    continue
                (dst / rel).parent.mkdir(parents=True, exist_ok=True)
                with open(f, "rb") as a, open(dst / rel, "wb") as b:
                    while chunk := a.read(8 << 20):
                        b.write(chunk)
                        done += len(chunk)
                        MOVE_STATE["done"] = done
                shutil.copystat(f, dst / rel)
            if folder_size(dst) != folder_size(src):
                raise RuntimeError(f"the copy of {src.name} doesn't match the original, so nothing was deleted")
        # Everything copied and checked: switch over, then remove the old copies.
        cfg = app.cfg
        if target == HOME:
            cfg.pop("data_dir", None)
        else:
            cfg["data_dir"] = str(target)
        save_config(cfg)
        if not same_drive:
            MOVE_STATE["message"] = "Removing the old copy…"
            for src in parts:
                shutil.rmtree(src, ignore_errors=True)
        if DATA != HOME and not any(DATA.iterdir()):
            DATA.rmdir()
        MOVE_STATE.update(status="restarting", message="Done. Restarting…")
        time.sleep(1)
        restart_self(app)
    except Exception as e:
        log(f"move failed: {e}")
        MOVE_STATE.update(status="error", message=f"The move stopped: {e}. Your data is still in {DATA}.")
        PAUSE.clear()
        app.kiwix.restart()


def watch_drive(app) -> None:
    """If the data drive is unplugged while running, pause everything and wait for it to come back."""
    while data_available():
        time.sleep(15)
    log(f"The data drive was disconnected ({DATA}); pausing")
    PAUSE.set()
    app.kiwix.stop()
    app.lessons.stop()
    wait_for_drive(app)


def wait_for_drive(app) -> None:
    """While the data drive is unplugged, check every 10 seconds; restart once it's back."""
    log(f"The data folder {DATA} isn't available. Is the drive plugged in? Waiting for it…")
    while not data_available():
        time.sleep(10)
    log("The data drive is back")
    restart_self(app)


# ---------------------------------------------------------------- updating OfflineNalanda itself
#
# New versions are published as GitHub releases. Installing one downloads that release,
# swaps it in for the app in ~/OfflineNalanda/app, keeps the old copy as app.previous
# (so `offlinenalanda rollback` can undo it), and restarts. Your downloads and settings
# are untouched.

APP_UPDATE: dict = {"current": VERSION, "latest": None, "available": False, "checked": None, "status": "idle"}


def version_tuple(v: str) -> tuple:
    nums = [int(x) for x in re.findall(r"\d+", v)[:3]]
    return tuple(nums + [0] * (3 - len(nums)))


def check_app_update() -> dict:
    try:
        with http_get(f"https://api.github.com/repos/{REPO}/releases/latest", timeout=15,
                      headers={"Accept": "application/vnd.github+json"}) as r:
            rel = json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise RuntimeError("no versions have been published yet") from None
        raise
    tag = rel["tag_name"]
    APP_UPDATE.update(latest=tag.lstrip("v"), tag=tag, notes=rel.get("body") or "",
                      available=version_tuple(tag) > version_tuple(VERSION), checked=time.time())
    return APP_UPDATE


def download_app(tag: str) -> Path:
    """Download a release into ~/OfflineNalanda/app.new and return that folder."""
    new = HOME / "app.new"
    shutil.rmtree(new, ignore_errors=True)
    new.mkdir(parents=True)
    with http_get(f"https://codeload.github.com/{REPO}/tar.gz/refs/tags/{tag}", timeout=120) as r:
        data = r.read()
    with tarfile.open(fileobj=io.BytesIO(data)) as t:
        for m in t.getmembers():
            parts = m.name.split("/", 1)
            if len(parts) < 2 or not parts[1]:
                continue
            m.name = parts[1]  # drop GitHub's top folder, e.g. offlinenalanda-0.3.0/
            t.extract(m, new, filter="data")
    if not (new / "offlinenalanda.py").exists():
        shutil.rmtree(new, ignore_errors=True)
        raise RuntimeError("the downloaded release doesn't contain offlinenalanda.py")
    return new


def swap_in(new: Path) -> None:
    app_dir, previous = HOME / "app", HOME / "app.previous"
    shutil.rmtree(previous, ignore_errors=True)
    if app_dir.exists():
        app_dir.rename(previous)
    new.rename(app_dir)


def app_update_loop(cfg: dict) -> None:
    time.sleep(60)
    while True:
        if cfg.get("check_app_updates", True):
            try:
                check_app_update()
                if APP_UPDATE["available"]:
                    log(f"A new version of {NAME} is available: {APP_UPDATE['latest']}")
            except Exception:
                pass  # offline, or no releases yet
        time.sleep(86400)


def install_app_update(app) -> None:
    try:
        APP_UPDATE["status"] = "installing"
        tag = APP_UPDATE.get("tag") or check_app_update()["tag"]
        swap_in(download_app(tag))
        log(f"Installed {NAME} {tag}; restarting")
        APP_UPDATE["status"] = "restarting"
        time.sleep(1)
        restart_self(app)
    except Exception as e:
        APP_UPDATE.update(status="error", error=str(e))
        log(f"update failed: {e}")


# ---------------------------------------------------------------- saved chats

CHAT_ID = re.compile(r"^[0-9a-f-]{8,40}$")


def chat_file(chat_id: str) -> Path | None:
    return CHATS / f"{chat_id}.json" if CHAT_ID.match(chat_id) else None


def list_chats() -> list[dict]:
    out = []
    for f in CHATS.glob("*.json"):
        try:
            c = json.loads(f.read_text())
            out.append(
                {
                    "id": c["id"],
                    "title": c.get("title", "Untitled"),
                    "updated": c.get("updated", 0),
                }
            )
        except Exception:
            continue
    return sorted(out, key=lambda c: c["updated"], reverse=True)


def save_chat(chat_id: str, chat: dict) -> None:
    f = chat_file(chat_id)
    old = json.loads(f.read_text()) if f.exists() else {}
    chat = {
        "id": chat_id,
        "title": str(chat.get("title") or "Untitled")[:200],
        "created": old.get("created", time.time()),
        "updated": time.time(),
        "messages": chat.get("messages", []),
    }
    CHATS.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(chat, ensure_ascii=False, indent=1))
    tmp.replace(f)  # write then rename, so a crash never leaves half a file


# ---------------------------------------------------------------- web app


class App:
    def __init__(self, cfg: dict, kiwix: Kiwix, updater: Updater, maps: MapUpdater, lessons: Lessons,
                 archives: "archive_store.Archives"):
        self.cfg, self.kiwix, self.updater, self.maps, self.lessons = cfg, kiwix, updater, maps, lessons
        self.archives = archives
        self.quit = lambda: os._exit(0)  # replaced in cmd_run

    def ollama(self, path: str, body: dict | None = None, timeout: float = 10):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.cfg["ollama_url"] + path,
            data=data,
            headers={"Content-Type": "application/json"},
        )
        return urllib.request.urlopen(req, timeout=timeout)

    def models(self) -> list[dict]:
        with self.ollama("/api/tags") as r:
            models = json.load(r)["models"]
        out = []
        for m in models:
            caps = m.get("capabilities") or ["completion"]
            if "completion" not in caps:  # skip embedding-only models
                continue
            d = m.get("details") or {}
            out.append(
                {
                    "name": m["name"],
                    "size": m.get("size", 0),
                    "params": d.get("parameter_size", ""),
                    "capabilities": caps,
                }
            )
        return sorted(out, key=lambda m: m["name"])

    def status(self) -> dict:
        try:
            n_models = len(self.models())
            ollama_ok = True
        except Exception:
            n_models, ollama_ok = 0, False
        books = [
            {
                "file": z.name,
                "size": z.stat().st_size,
                "url": f"/content/{z.stem}",
            }
            for z in self.kiwix.zims()
        ]
        return {
            "name": NAME,
            "kiwix": {
                "running": self.kiwix.running(),
                "url": "/library",
                "books": books,
            },
            "update": self.updater.snapshot(),
            "ollama": {"running": ollama_ok, "models": n_models},
            "maps": self.maps.snapshot(),
            "lessons": {**self.lessons.state, "url": self.lessons.url},
            "free_bytes": shutil.disk_usage(DATA if data_available() else HOME).free,
            "data": {"path": str(DATA), "missing": not data_available(), "move": MOVE_STATE},
            "app": APP_UPDATE,
        }


def make_handler(app: App):
    port = app.cfg["port"]
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    pages = {"/": "index.html", "/chat": "chat.html", "/maps": "maps.html", "/library/add": "add.html",
             "/settings": "settings.html", "/archives": "archives.html", "/archives/mail": "mail.html",
             "/archives/drive": "drive.html", "/archives/x": "x.html"}
    types = {
        ".html": "text/html; charset=utf-8",
        ".css": "text/css",
        ".js": "text/javascript",
        ".svg": "image/svg+xml",
    }

    class Handler(BaseHTTPRequestHandler):
        server_version = NAME

        def log_message(self, fmt, *args):
            pass

        def guard(self) -> bool:
            # Only answer pages opened on this Mac. This blocks other websites from reaching
            # the app through tricks that point their own domain name at 127.0.0.1.
            if self.headers.get("Host") not in allowed_hosts:
                self.send_error(403)
                return False
            return True

        def send_json(self, obj, code=200):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if not self.guard():
                return
            path = urllib.parse.urlparse(self.path).path
            if path == "/api/ping":
                return self.send_json({"name": NAME})
            if path.startswith(("/api/archives", "/archives/")):
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                if app.archives.route(self, "GET", path, qs, {}):
                    return
            if path == "/api/status":
                return self.send_json(app.status())
            if path == "/api/models":
                try:
                    return self.send_json({"models": app.models()})
                except Exception as e:
                    return self.send_json({"error": f"Can't reach Ollama: {e}"}, 502)
            if path in ("/api/books", "/api/books/search"):
                cat = catalog_books()
                by_name = {b["name"]: b for b in cat["books"]}
                if path == "/api/books":
                    groups = [{"group": g, "books": [book_state(app.cfg, by_name[n]) for n in names if n in by_name]}
                              for g, names in FEATURED]
                    mine = [book_state(app.cfg, by_name.get(c["name"], {"name": c["name"], "dir": c["dir"],
                            "title": c["name"], "summary": "", "size": 0, "flavour": "", "date": ""}))
                            for c in app.cfg["collections"]]
                    return self.send_json({"mine": mine, "featured": groups, "catalog_at": cat["at"],
                                           "flavours": FLAVOURS})
                q = (urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("q") or [""])[0].lower().split()
                hits = [b for b in cat["books"]
                        if q and all(w in f"{b['title']} {b['summary']} {b['name']}".lower() for w in q)]
                hits.sort(key=lambda b: (not all(w in b["title"].lower() for w in q), b["size"]))
                return self.send_json({"books": [book_state(app.cfg, b) for b in hits[:60]], "flavours": FLAVOURS})
            if path == "/api/settings":
                return self.send_json(settings_view(app.cfg))
            if path == "/" and not app.cfg.get("setup_done"):
                self.send_response(302)
                self.send_header("Location", "/settings?welcome")
                return self.end_headers()
            if path == "/api/chats":
                return self.send_json({"chats": list_chats()})
            if path.startswith("/api/chats/"):
                f = chat_file(path.removeprefix("/api/chats/"))
                if not f or not f.exists():
                    return self.send_error(404)
                return self.send_json(json.loads(f.read_text()))
            if path == "/library":
                return self.send_page(library_page(app.kiwix))
            if path == "/library/search":
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                start = int((qs.get("start") or ["0"])[0] or 0)
                return self.send_page(
                    search_page(app.kiwix, (qs.get("q") or [""])[0], max(0, start))
                )
            if path.startswith(KIWIX_PATHS):
                return self.proxy_kiwix()
            if path == "/api/maps/search":
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                g = lambda k: (qs.get(k) or [""])[0]
                try:
                    lon, lat = float(g("lon")), float(g("lat"))
                except ValueError:
                    lon = lat = None
                return self.send_json({"results": mapsearch.search(MAPS / "places.db", g("q"), lon, lat,
                                                                       addresses_db=MAPS / "addresses.db"),
                                       "indexed": (MAPS / "places.db").exists() or (MAPS / "addresses.db").exists()})
            if path == "/api/maps":
                return self.send_json(app.maps.snapshot())
            if path.startswith("/maps/files/"):
                name = path.removeprefix("/maps/files/")
                if name not in ("overview.pmtiles", "detail.pmtiles"):
                    return self.send_error(404)
                return self.send_file(MAPS / name, "application/octet-stream")
            if path.startswith("/vendor/"):
                target = (
                    VENDOR / urllib.parse.unquote(path.removeprefix("/vendor/"))
                ).resolve()
                if VENDOR.resolve() not in target.parents:
                    return self.send_error(404)
                ctype = types.get(
                    target.suffix,
                    "application/x-protobuf"
                    if target.suffix == ".pbf"
                    else "image/png"
                    if target.suffix == ".png"
                    else "application/json"
                    if target.suffix == ".json"
                    else "application/octet-stream",
                )
                return self.send_file(target, ctype, cache=True)
            file = pages.get(path) or (
                path.removeprefix("/static/") if path.startswith("/static/") else None
            )
            target = (STATIC / file).resolve() if file else None
            if (
                not target
                or not target.is_file()
                or STATIC.resolve() not in target.parents
            ):
                return self.send_error(404)
            body = target.read_bytes()
            if path in pages:  # pages may ask for the shared top bar
                body = body.replace(
                    b"<!--NAV-->", nav_bar(active=path.strip("/").split("/")[0].title()).encode()
                )
            self.send_response(200)
            self.send_header(
                "Content-Type", types.get(target.suffix, "application/octet-stream")
            )
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def send_file(self, f: Path, ctype: str, cache: bool = False):
            """Serve a file, honouring Range requests (the map viewer reads map files in pieces)."""
            if not f.is_file():
                return self.send_error(404)
            size = f.stat().st_size
            start, end = 0, size - 1
            m = re.match(r"bytes=(\d*)-(\d*)$", self.headers.get("Range", ""))
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
                else:  # "bytes=-N" means the last N bytes
                    start = max(0, size - int(m.group(2)))
                if start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    return self.end_headers()
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            else:
                self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Cache-Control", "max-age=86400" if cache else "no-cache")
            self.end_headers()
            try:
                with open(f, "rb") as fh:
                    fh.seek(start)
                    left = end - start + 1
                    while left > 0:
                        chunk = fh.read(min(left, 1 << 20))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        left -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def send_page(self, body: bytes):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def proxy_kiwix(self):
            headers = {"User-Agent": USER_AGENT}
            if self.headers.get("Range"):
                headers["Range"] = self.headers["Range"]
            req = urllib.request.Request(app.kiwix.url + self.path, headers=headers)
            try:
                r = no_redirect.open(req, timeout=30)
            except urllib.error.HTTPError as e:
                r = e  # redirects and 404s still carry a response to pass on
            except Exception:
                body = app_page(
                    "Library unavailable",
                    "<h1>The library isn't running</h1>"
                    "<p class='muted'>No books are downloaded yet, or kiwix-serve is restarting.</p>",
                )
                self.send_response(503)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                return self.wfile.write(body)
            with r:
                status = r.getcode()
                ctype = r.headers.get("Content-Type", "")
                body = None
                if (
                    status == 200
                    and "text/html" in ctype
                    and self.path.startswith("/content/")
                ):
                    body = restyle(r.read().decode("utf-8", "replace")).encode()
                self.send_response(status)
                for h in (
                    "Content-Type",
                    "Location",
                    "Cache-Control",
                    "ETag",
                    "Last-Modified",
                    "Accept-Ranges",
                    "Content-Range",
                ):
                    if r.headers.get(h):
                        self.send_header(h, r.headers[h])
                try:
                    if body is not None:
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                    else:
                        if r.headers.get("Content-Length"):
                            self.send_header(
                                "Content-Length", r.headers["Content-Length"]
                            )
                        self.end_headers()
                        shutil.copyfileobj(r, self.wfile, 1 << 16)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        def read_json(self) -> dict:
            length = int(self.headers.get("Content-Length", 0))
            return json.loads(self.rfile.read(length) or b"{}")

        def do_PUT(self):
            if not self.guard():
                return
            path = urllib.parse.urlparse(self.path).path
            f = (
                chat_file(path.removeprefix("/api/chats/"))
                if path.startswith("/api/chats/")
                else None
            )
            if not f:
                return self.send_error(404)
            save_chat(f.stem, self.read_json())
            self.send_json({"ok": True})

        def do_DELETE(self):
            if not self.guard():
                return
            path = urllib.parse.urlparse(self.path).path
            m = re.match(r"^/api/maps/areas/(\d+)$", path)
            if m:
                areas = app.cfg["maps"]["areas"]
                if int(m.group(1)) < len(areas):
                    areas.pop(int(m.group(1)))
                    save_config(app.cfg)
                    app.maps.wake.set()
                return self.send_json({"ok": True})
            f = (
                chat_file(path.removeprefix("/api/chats/"))
                if path.startswith("/api/chats/")
                else None
            )
            if not f:
                return self.send_error(404)
            f.unlink(missing_ok=True)
            self.send_json({"ok": True})

        def do_POST(self):
            if not self.guard():
                return
            path = urllib.parse.urlparse(self.path).path
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
            if path == "/api/quit":
                self.send_json({"ok": True})
                app.quit()
                return
            if path.startswith(("/api/archives", "/archives/")):
                if app.archives.route(self, "POST", path, {}, body):
                    return
            if path == "/api/maps/estimate":
                try:
                    return self.send_json({"bytes": estimate_area(body["bbox"])})
                except Exception as e:
                    return self.send_json({"error": str(e)}, 502)
            if path == "/api/maps/areas":
                bbox = [round(float(x), 5) for x in body["bbox"]]
                name = str(body.get("name") or "Area").strip()[:80] or "Area"
                app.cfg["maps"]["areas"].append({"name": name, "bbox": bbox})
                save_config(app.cfg)
                app.maps.wake.set()
                return self.send_json({"ok": True})
            if path == "/api/maps/world":
                app.cfg["maps"]["world_detail"] = bool(body.get("on"))
                save_config(app.cfg)
                app.maps.wake.set()
                return self.send_json({"ok": True})
            if path == "/api/app/check":
                try:
                    return self.send_json(check_app_update())
                except Exception as e:
                    return self.send_json({**APP_UPDATE, "error": f"Couldn't check: {e}"}, 502)
            if path == "/api/app/update":
                threading.Thread(target=install_app_update, args=(app,), daemon=True).start()
                return self.send_json({"ok": True})
            if path == "/api/data/pick":
                try:
                    return self.send_json({"path": archive_store.pick_path("datadir")})
                except Exception as e:
                    return self.send_json({"error": str(e)}, 500)
            if path == "/api/data/move":
                if MOVE_STATE.get("status") in ("moving", "restarting"):
                    return self.send_json({"error": "A move is already running"}, 409)
                parent = HOME if body.get("home") else Path(str(body.get("path", ""))).expanduser()
                if parent != HOME and (not parent.is_dir() or not os.access(parent, os.W_OK)):
                    return self.send_json({"error": "Choose a folder you can write to"}, 400)
                if parent != HOME and (parent == DATA or DATA in parent.parents):
                    return self.send_json({"error": "That's inside the current data folder"}, 400)
                threading.Thread(target=move_data, args=(app, parent), daemon=True).start()
                return self.send_json({"ok": True})
            if path == "/api/settings":
                apply_settings(app.cfg, body, app.kiwix)
                app.updater.wake.set()
                app.maps.wake.set()
                app.lessons.wake.set()
                return self.send_json(settings_view(app.cfg))
            if path == "/api/books/add":
                coll = {"dir": str(body["dir"]), "name": str(body["name"])}
                if not re.match(r"^[\w.@+-]+$", coll["dir"] + coll["name"]):
                    return self.send_json({"error": "bad book name"}, 400)
                if coll not in app.cfg["collections"]:
                    app.cfg["collections"].append(coll)
                    save_config(app.cfg)
                    app.updater.wake.set()
                return self.send_json({"ok": True})
            if path == "/api/books/remove":
                remove_collection(app.cfg, str(body["name"]), app.kiwix)
                save_config(app.cfg)
                return self.send_json({"ok": True})
            if path == "/api/update-now":
                app.updater.wake.set()
                return self.send_json({"ok": True})
            if path == "/api/chat":
                return self.chat(body)
            self.send_error(404)

        def chat(self, body: dict):
            # Saved chats also carry sources, thinking and model name; Ollama only needs these two.
            messages = [
                {"role": m["role"], "content": m.get("content", "")}
                for m in body.get("messages", [])
                if m.get("role") in ("user", "assistant")
            ]
            if not messages or not body.get("model"):
                return self.send_json({"error": "model and messages are required"}, 400)
            sources = []
            if body.get("wiki"):
                sources = wiki_lookup(app.kiwix, messages[-1]["content"])
            if sources:
                messages = [
                    {"role": "system", "content": sources_prompt(sources)}
                ] + messages
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                meta = {
                    "sources": [{"title": s["title"], "url": s["url"]} for s in sources]
                }
                self.wfile.write((json.dumps(meta) + "\n").encode())
                self.wfile.flush()
                with app.ollama(
                    "/api/chat",
                    {"model": body["model"], "messages": messages, "stream": True},
                    timeout=900,
                ) as r:
                    for line in r:
                        self.wfile.write(line)
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass  # the user pressed Stop; closing the Ollama stream stops generation
            except Exception as e:
                try:
                    self.wfile.write((json.dumps({"error": str(e)}) + "\n").encode())
                except Exception:
                    pass

    return Handler


# ---------------------------------------------------------------- commands


def cmd_run(_args) -> None:
    cfg = load_config()
    for d in (BIN, LOGS):
        d.mkdir(parents=True, exist_ok=True)
    available = data_available()
    if available:
        LIBRARY.mkdir(parents=True, exist_ok=True)
    try:
        install_kiwix()
    except Exception as e:
        log(
            f"Could not install kiwix-serve yet ({e}); the Library will start once it is installed."
        )
    kiwix = Kiwix(cfg["kiwix_port"])
    if available:
        kiwix.restart()
    updater = Updater(cfg, kiwix)
    maps = MapUpdater(cfg)
    lessons = Lessons(cfg)
    archives = archive_store.Archives(cfg, DATA, save_config)
    archive_store.PAUSE = PAUSE
    app = App(cfg, kiwix, updater, maps, lessons, archives)
    threading.Thread(target=app_update_loop, args=(cfg,), daemon=True).start()
    if available:
        threading.Thread(target=kiwix.watch, daemon=True).start()
        threading.Thread(target=updater.loop, daemon=True).start()
        threading.Thread(target=maps.loop, daemon=True).start()
        threading.Thread(target=lessons.loop, daemon=True).start()
        threading.Thread(target=archives.loop, daemon=True).start()
        if DATA != HOME:
            threading.Thread(target=watch_drive, args=(app,), daemon=True).start()
    else:
        # Don't create anything in the drive's place on this Mac's own disk: wait for the drive.
        threading.Thread(target=wait_for_drive, args=(app,), daemon=True).start()
    server = ThreadingHTTPServer(("127.0.0.1", cfg["port"]), make_handler(app))
    server.daemon_threads = True

    def shutdown(*_):
        # Don't take kiwix.lock here: a second signal arriving mid-shutdown would wait on it forever.
        procs = [p for p in (kiwix.proc, lessons.proc) if p and p.poll() is None]
        for p in procs:
            p.terminate()
        for p in procs:
            try:
                p.wait(10)
            except Exception:
                p.kill()
        os._exit(0)

    def quit_app():
        time.sleep(0.5)  # let the "quitting" reply reach the browser first
        if os.environ.get("XPC_SERVICE_NAME") == LABEL:
            # Started by the login item: unload it, or macOS would see us exit and treat it as a crash.
            subprocess.Popen(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"])
            time.sleep(5)
        shutdown()

    app.quit = lambda: threading.Thread(target=quit_app, daemon=True).start()
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    log(f"{NAME} is running at http://127.0.0.1:{cfg['port']}  (settings in {HOME}, downloads in {DATA})")
    server.serve_forever()


def cmd_update(_args) -> None:
    cfg = load_config()
    updater = Updater(cfg, None)
    stop = threading.Event()

    def show():
        while not stop.wait(2):
            s = updater.snapshot()
            if s["progress"]:
                p = s["progress"]
                print(
                    f"\r{s['message']}: {p['done'] / 1e9:.2f} / {p['total'] / 1e9:.2f} GB ",
                    end="",
                    flush=True,
                )

    threading.Thread(target=show, daemon=True).start()
    updater.check_all()
    stop.set()
    print()
    print(updater.snapshot()["message"])


def plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def uv_path() -> str:
    for c in (os.environ.get("UV"), shutil.which("uv"), str(Path.home() / ".local/bin/uv"),
              "/opt/homebrew/bin/uv", "/usr/local/bin/uv"):
        if c and Path(c).exists():
            return c
    raise RuntimeError("Can't find uv. Install it from https://docs.astral.sh/uv/")


def app_script() -> Path:
    return HOME / "app" / "offlinenalanda.py"


def login_item_on() -> bool:
    return plist_path().exists()


def set_login_item(on: bool) -> None:
    """Start OfflineNalanda when you log in, or stop doing that. Takes effect from the next login."""
    if not on:
        plist_path().unlink(missing_ok=True)
        return
    LOGS.mkdir(parents=True, exist_ok=True)
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "OFFLINENALANDA_HOME": str(HOME)}
    env_xml = "".join(f"<key>{k}</key><string>{v}</string>" for k, v in env.items())
    plist_path().parent.mkdir(parents=True, exist_ok=True)
    plist_path().write_text(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>{LABEL}</string>
  <key>ProgramArguments</key><array>
    <string>{uv_path()}</string><string>run</string><string>--script</string>
    <string>{app_script()}</string><string>run</string>
  </array>
  <key>EnvironmentVariables</key><dict>{env_xml}</dict>
  <key>RunAtLoad</key><true/>
  <key>ProcessType</key><string>Background</string>
  <key>StandardOutPath</key><string>{LOGS / "offlinenalanda.log"}</string>
  <key>StandardErrorPath</key><string>{LOGS / "offlinenalanda.log"}</string>
</dict></plist>
""")


def running_url(cfg: dict) -> str | None:
    url = f"http://127.0.0.1:{cfg['port']}"
    try:
        with http_get(url + "/api/ping", timeout=2) as r:
            return url if r.status == 200 else None
    except Exception:
        return None


def start_background(cfg: dict) -> str:
    """Start OfflineNalanda as a background process (unless it already runs) and return its address."""
    url = running_url(cfg)
    if url:
        return url
    LOGS.mkdir(parents=True, exist_ok=True)
    script = app_script() if app_script().exists() else Path(__file__).resolve()
    subprocess.Popen([uv_path(), "run", "--script", str(script), "run"],
                     env={**os.environ, "OFFLINENALANDA_HOME": str(HOME)},
                     stdout=open(LOGS / "offlinenalanda.log", "ab"), stderr=subprocess.STDOUT,
                     stdin=subprocess.DEVNULL, start_new_session=True)
    for _ in range(60):
        time.sleep(0.5)
        if running_url(cfg):
            break
    return f"http://127.0.0.1:{cfg['port']}"


def cmd_setup(_args) -> None:
    cfg = load_config()
    target = HOME / "app"
    if APP_DIR != target:
        shutil.rmtree(target, ignore_errors=True)
        shutil.copytree(APP_DIR, target, ignore=shutil.ignore_patterns("__pycache__", ".*"))
    print(f"App copied to {target}")
    # A short command, so people type `offlinenalanda` instead of the uv line.
    bindir = Path.home() / ".local" / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    launcher = bindir / "offlinenalanda"
    launcher.write_text(f'#!/bin/sh\n# Starts OfflineNalanda. Made by `offlinenalanda.py setup`.\n'
                        f'export OFFLINENALANDA_HOME="{HOME}"\n'
                        f'exec "{uv_path()}" run --quiet --script "{target / "offlinenalanda.py"}" "$@"\n')
    launcher.chmod(0o755)
    on_path = str(bindir) in os.environ.get("PATH", "").split(":")
    print(f"Added the `offlinenalanda` command ({launcher})"
          + ("" if on_path else f". Add {bindir} to your PATH to use it, or run: uv tool update-shell"))
    url = running_url(cfg)
    if url:
        print("OfflineNalanda is already running; quit it and start it again to use the new copy.")
    else:
        url = start_background(cfg)
    webbrowser.open(url + ("/" if cfg.get("setup_done") else "/settings?welcome"))
    print(f"OfflineNalanda is running at {url}")


def cmd_start(_args) -> None:
    cfg = load_config()
    url = start_background(cfg)
    webbrowser.open(url)
    print(f"OfflineNalanda is running at {url}")


def cmd_upgrade(_args) -> None:
    cfg = load_config()
    info = check_app_update()
    if not info["available"]:
        print(f"{NAME} {VERSION} is the newest version.")
        return
    print(f"Installing {NAME} {info['latest']} (you have {VERSION})…")
    swap_in(download_app(info["tag"]))
    restart_if_running(cfg)


def cmd_rollback(_args) -> None:
    cfg = load_config()
    previous = HOME / "app.previous"
    if not previous.exists():
        print("There's no previous version to go back to.")
        return
    current = HOME / "app"
    tmp = HOME / "app.rolling-back"
    current.rename(tmp)
    previous.rename(current)
    tmp.rename(previous)
    print("Switched back to the previous version.")
    restart_if_running(cfg)


def restart_if_running(cfg: dict) -> None:
    if running_url(cfg):
        cmd_stop(None)
        for _ in range(30):
            time.sleep(0.5)
            if not running_url(cfg):
                break
        start_background(cfg)
        print("Restarted.")
    print("Done. Run `offlinenalanda` to open it.")


def cmd_version(_args) -> None:
    print(f"{NAME} {VERSION}")


def cmd_stop(_args) -> None:
    cfg = load_config()
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{cfg['port']}/api/quit", data=b"{}", method="POST",
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=5).read()
        print("OfflineNalanda is quitting.")
    except Exception:
        print("OfflineNalanda isn't running.")


def cmd_status(_args) -> None:
    cfg = load_config()
    print(f"Settings and app:  {HOME}")
    print(f"Downloads:         {DATA}" + ("" if data_available() else "  (drive not connected)"))
    print(f"kiwix-serve:  {'installed' if kiwix_bin().exists() else 'not installed'}")
    print(f"Starts at login: {'yes' if login_item_on() else 'no'}")
    for z in sorted(LIBRARY.glob("*.zim*")):
        print(f"  {z.name}  {z.stat().st_size / 1e9:.2f} GB")
    try:
        with http_get(f"http://127.0.0.1:{cfg['port']}/api/status", timeout=3) as r:
            print(
                f"Running at http://127.0.0.1:{cfg['port']}: {json.load(r)['update']['message']}"
            )
    except Exception:
        print("Not running right now.")


def main() -> None:
    p = argparse.ArgumentParser(
        prog="offlinenalanda",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = p.add_subparsers(dest="cmd")
    for name, fn in [
        ("setup", cmd_setup),
        ("start", cmd_start),
        ("stop", cmd_stop),
        ("run", cmd_run),
        ("update", cmd_update),
        ("upgrade", cmd_upgrade),
        ("rollback", cmd_rollback),
        ("version", cmd_version),
        ("status", cmd_status),
    ]:
        sub.add_parser(name).set_defaults(fn=fn)
    args = p.parse_args()
    (getattr(args, "fn", None) or cmd_start)(args)  # no command means "start"


if __name__ == "__main__":
    main()
