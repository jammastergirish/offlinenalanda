"""Personal archives for OfflineNalanda: Gmail and Google Drive from Google Takeout, and the X (Twitter) archive.

Your archive files stay exactly where you keep them. OfflineNalanda never changes or moves them.
It builds a search index for each one in ~/OfflineNalanda/archives/<id>.db and reads the
original files whenever you open an email, a document or a tweet.
"""

from __future__ import annotations

import email
import email.policy
import email.utils
import hashlib
import html
import json
import mimetypes
import os
import re
import sqlite3
import subprocess
import threading
import time
import urllib.parse
import zipfile
from html.parser import HTMLParser
from pathlib import Path

# A page shown from an archive may not run scripts or load anything from the internet.
SANDBOX_CSP = (
    "sandbox allow-popups allow-popups-to-escape-sandbox; default-src 'none'; "
    "img-src {self} data:; media-src {self}; style-src 'unsafe-inline'; font-src data:"
)


def sandbox_csp(h) -> str:
    # A sandboxed page has no origin of its own, so 'self' would match nothing: name OfflineNalanda's address.
    return SANDBOX_CSP.format(self="http://" + h.headers.get("Host", "127.0.0.1"))
PAUSE = threading.Event()  # replaced by the app's own pause switch at startup
ARCHIVE_ID = re.compile(r"^[0-9a-f]{12}$")


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] archives: {msg}", flush=True)


# ---------------------------------------------------------------- small helpers


class _Strip(HTMLParser):
    SKIP = {"script", "style", "head", "title"}
    BLOCK = {
        "p",
        "div",
        "br",
        "li",
        "tr",
        "h1",
        "h2",
        "h3",
        "h4",
        "table",
        "blockquote",
    }

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self.skip = max(0, self.skip - 1)
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)


def html_to_text(s: str) -> str:
    p = _Strip()
    try:
        p.feed(s)
    except Exception:
        return re.sub(r"<[^>]+>", " ", s)
    t = re.sub(r"[ \t\xa0]+", " ", "".join(p.out))
    return re.sub(r"\n\s*\n+", "\n\n", t).strip()


def xml_text(data: bytes) -> str:
    """Text from Office XML. Paragraphs, cells and slides become separate lines, but
    formatting runs inside one word (common in Word files) stay joined."""
    data = re.sub(rb"</(?:w:p|a:p|text:p|si|c|row|text:h)>|<w:(?:tab|br)/>", b"\n", data)
    return html.unescape(re.sub(rb"<[^>]+>", b"", data).decode("utf-8", "replace"))


def fts_query(q: str) -> str:
    """Turn what someone typed into a safe full-text query: every word must appear."""
    words = re.findall(r"[\w@.'-]+", q, flags=re.UNICODE)
    return " ".join(
        '"' + w.replace('"', "") + '"' + ("*" if i == len(words) - 1 else "")
        for i, w in enumerate(words)
    )


def connect(db: Path) -> sqlite3.Connection:
    c = sqlite3.connect(db, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    return c


def send_bytes(h, data: bytes, ctype: str, extra: dict | None = None) -> None:
    """Send bytes, honouring Range requests (Safari needs them for video)."""
    size = len(data)
    start, end = 0, size - 1
    m = re.match(r"bytes=(\d*)-(\d*)$", h.headers.get("Range", ""))
    if m and (m.group(1) or m.group(2)) and size:
        if m.group(1):
            start, end = int(m.group(1)), min(int(m.group(2) or size - 1), size - 1)
        else:
            start = max(0, size - int(m.group(2)))
        h.send_response(206)
        h.send_header("Content-Range", f"bytes {start}-{end}/{size}")
    else:
        h.send_response(200)
    h.send_header("Content-Type", ctype)
    h.send_header("Accept-Ranges", "bytes")
    h.send_header("Content-Length", str(max(0, end - start + 1)))
    h.send_header("Cache-Control", "no-store" if ctype.startswith("text/html") else "private, max-age=3600")
    for k, v in (extra or {}).items():
        h.send_header(k, v)
    h.end_headers()
    try:
        h.wfile.write(data[start : end + 1])
    except (BrokenPipeError, ConnectionResetError):
        pass


def send_path(h, f: Path, extra: dict | None = None) -> None:
    ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
    if ctype.startswith("text/") and "charset" not in ctype:
        ctype += "; charset=utf-8"
    risky = ctype.split(";")[0] in (
        "text/html",
        "image/svg+xml",
        "application/xhtml+xml",
        "text/xml",
        "application/xml",
        "application/javascript",
        "text/javascript",
    )
    headers = {"X-Content-Type-Options": "nosniff", **(extra or {})}
    if risky:
        headers["Content-Security-Policy"] = sandbox_csp(h)
    size = f.stat().st_size
    if size > 64 << 20:  # big files: stream instead of reading into memory
        start, end = 0, size - 1
        m = re.match(r"bytes=(\d*)-(\d*)$", h.headers.get("Range", ""))
        if m and m.group(1):
            start, end = int(m.group(1)), min(int(m.group(2) or size - 1), size - 1)
            h.send_response(206)
            h.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            h.send_response(200)
        h.send_header("Content-Type", ctype)
        h.send_header("Accept-Ranges", "bytes")
        h.send_header("Content-Length", str(end - start + 1))
        for k, v in headers.items():
            h.send_header(k, v)
        h.end_headers()
        try:
            with open(f, "rb") as fh:
                fh.seek(start)
                left = end - start + 1
                while left > 0 and (chunk := fh.read(min(left, 1 << 20))):
                    h.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        return
    send_bytes(h, f.read_bytes(), ctype, headers)


# ---------------------------------------------------------------- Gmail (mbox)


def iter_mbox(path: Path, start: int = 0):
    """Yield (offset of the From_ line, message bytes) for each message, reading line by line."""
    with open(path, "rb") as f:
        f.seek(start)
        offset = start
        msg_at, buf, prev_blank = None, [], True
        for line in f:
            if line.startswith(b"From ") and prev_blank:
                if msg_at is not None:
                    yield msg_at, b"".join(buf)
                msg_at, buf = offset, []
            elif msg_at is not None:
                buf.append(line)
            prev_blank = line in (b"\n", b"\r\n")
            offset += len(line)
        if msg_at is not None:
            yield msg_at, b"".join(buf)


def _hdr(msg, name: str) -> str:
    try:
        return str(msg.get(name, "") or "")
    except Exception:
        raw = msg.get_all(name) or [""]
        return str(raw[0])


def _part_text(part) -> str:
    try:
        return part.get_content()
    except Exception:
        payload = part.get_payload(decode=True) or b""
        return payload.decode(part.get_content_charset() or "utf-8", "replace")


def message_body(msg) -> tuple[str, str]:
    """(plain text, html) of an email; either may be empty."""
    text = html_body = ""
    try:
        p = msg.get_body(preferencelist=("plain",))
        if p is not None:
            text = _part_text(p)
        h = msg.get_body(preferencelist=("html",))
        if h is not None:
            html_body = _part_text(h)
    except Exception:
        pass
    if not text and not html_body and not msg.is_multipart():
        text = _part_text(msg)
    if not text and html_body:
        text = html_to_text(html_body)
    return text, html_body


def attachments(msg) -> list[dict]:
    out = []
    for i, part in enumerate(msg.walk()):
        if part.is_multipart():
            continue
        name = part.get_filename()
        disp = part.get_content_disposition()
        if disp == "attachment" or name or part.get("Content-ID"):
            payload = part.get_payload(decode=True) or b""
            out.append(
                {
                    "i": i,
                    "name": name or f"part-{i}",
                    "type": part.get_content_type(),
                    "size": len(payload),
                    "cid": (part.get("Content-ID") or "").strip("<> "),
                    "inline": disp != "attachment" and bool(part.get("Content-ID")),
                }
            )
    return out


GMAIL_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY, src INTEGER, at INTEGER, len INTEGER, thread TEXT, date INTEGER,
  sender TEXT, recipients TEXT, subject TEXT, labels TEXT, snippet TEXT, files INTEGER,
  UNIQUE(src, at));
CREATE INDEX IF NOT EXISTS messages_thread ON messages(thread);
CREATE INDEX IF NOT EXISTS messages_date ON messages(date);
CREATE TABLE IF NOT EXISTS labels (msg INTEGER, label TEXT);
CREATE INDEX IF NOT EXISTS labels_label ON labels(label);
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
  subject, sender, recipients, body, files, content='', contentless_delete=1,
  tokenize='unicode61 remove_diacritics 2');
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


def index_gmail(arc: dict, db: Path, progress) -> None:
    c = connect(db)
    c.executescript(GMAIL_SCHEMA)
    files = [Path(p) for p in arc["paths"]]
    total = sum(f.stat().st_size for f in files)
    done_before = 0
    for src, f in enumerate(files):
        size = f.stat().st_size
        row = c.execute("SELECT max(at) FROM messages WHERE src=?", (src,)).fetchone()
        start = row[0] or 0
        n = 0
        for at, raw in iter_mbox(f, start):
            if at == start and start:
                continue  # already indexed before the last stop
            msg = email.message_from_bytes(raw, policy=email.policy.default)
            text, _ = message_body(msg)
            atts = [a["name"] for a in attachments(msg) if not a["inline"]]
            try:
                date = int(
                    email.utils.parsedate_to_datetime(_hdr(msg, "Date")).timestamp()
                )
            except Exception:
                date = 0
            subject = _hdr(msg, "Subject")
            sender = _hdr(msg, "From")
            recipients = ", ".join(x for x in (_hdr(msg, "To"), _hdr(msg, "Cc")) if x)
            labels = [
                x.strip() for x in _hdr(msg, "X-Gmail-Labels").split(",") if x.strip()
            ]
            thread = _hdr(msg, "X-GM-THRID") or _hdr(msg, "Message-ID") or f"{src}:{at}"
            snippet = re.sub(r"\s+", " ", text)[:220]
            cur = c.execute(
                "INSERT OR IGNORE INTO messages (src, at, len, thread, date, sender, recipients, subject, labels,"
                " snippet, files) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    src,
                    at,
                    len(raw),
                    thread,
                    date,
                    sender,
                    recipients,
                    subject,
                    ",".join(labels),
                    snippet,
                    len(atts),
                ),
            )
            if cur.rowcount:
                mid = cur.lastrowid
                c.executemany(
                    "INSERT INTO labels VALUES (?,?)", [(mid, l) for l in labels]
                )
                c.execute(
                    "INSERT INTO messages_fts (rowid, subject, sender, recipients, body, files) VALUES (?,?,?,?,?,?)",
                    (mid, subject, sender, recipients, text[:30000], " ".join(atts)),
                )
            n += 1
            if n % 400 == 0:
                c.commit()
                progress(done_before + at - start if start else done_before + at, total)
        c.commit()
        done_before += size
    c.execute(
        "INSERT OR REPLACE INTO meta VALUES ('indexed_at', ?)", (str(time.time()),)
    )
    c.commit()
    c.close()


def read_message(arc: dict, db: Path, mid: int):
    c = connect(db)
    row = c.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
    c.close()
    if not row:
        return None, None
    with open(arc["paths"][row["src"]], "rb") as f:
        f.seek(row["at"])
        f.readline()  # the From_ line
        raw = f.read(row["len"])
    return row, email.message_from_bytes(raw, policy=email.policy.default)


# ---------------------------------------------------------------- Google Drive (folder)

TEXT_EXT = {
    ".txt",
    ".md",
    ".csv",
    ".tsv",
    ".json",
    ".log",
    ".py",
    ".js",
    ".ts",
    ".rtf",
    ".tex",
    ".yaml",
    ".yml",
}
HTML_EXT = {".html", ".htm"}


def extract_text(f: Path) -> str:
    ext = f.suffix.lower()
    try:
        if ext in TEXT_EXT:
            return f.read_bytes()[:2_000_000].decode("utf-8", "replace")
        if ext in HTML_EXT:
            return html_to_text(f.read_bytes()[:2_000_000].decode("utf-8", "replace"))
        if ext in (".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp"):
            with zipfile.ZipFile(f) as z:
                names = z.namelist()
                if ext == ".docx":
                    parts = ["word/document.xml"]
                elif ext == ".xlsx":
                    parts = ["xl/sharedStrings.xml"] + [
                        n for n in names if n.startswith("xl/worksheets/sheet")
                    ][:5]
                elif ext == ".pptx":
                    parts = sorted(
                        n for n in names if re.match(r"ppt/slides/slide\d+\.xml$", n)
                    )
                else:
                    parts = ["content.xml"]
                return "\n".join(xml_text(z.read(p)) for p in parts if p in names)
        if ext == ".pdf":
            from pypdf import PdfReader  # imported here: only needed for PDFs

            reader = PdfReader(str(f))
            out = []
            for page in reader.pages[:150]:
                out.append(page.extract_text() or "")
                if sum(map(len, out)) > 200_000:
                    break
            return "\n".join(out)
    except Exception as e:
        log(f"could not read text from {f.name}: {e}")
    return ""


DRIVE_SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
  id INTEGER PRIMARY KEY, root INTEGER, path TEXT, name TEXT, size INTEGER, mtime REAL, excerpt TEXT,
  UNIQUE(root, path));
CREATE VIRTUAL TABLE IF NOT EXISTS files_fts USING fts5(
  name, path, body, content='', contentless_delete=1, tokenize='unicode61 remove_diacritics 2');
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


def walk_files(roots: list[Path]):
    for ri, root in enumerate(roots):
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for name in filenames:
                if name.startswith("."):
                    continue
                f = Path(dirpath) / name
                yield ri, f, f.relative_to(root).as_posix()


def index_drive(arc: dict, db: Path, progress) -> None:
    c = connect(db)
    c.executescript(DRIVE_SCHEMA)
    roots = [Path(p) for p in arc["paths"]]
    known = {
        (r["root"], r["path"]): (r["id"], r["size"], r["mtime"])
        for r in c.execute("SELECT id, root, path, size, mtime FROM files")
    }
    all_files = list(walk_files(roots))
    seen = set()
    for n, (ri, f, rel) in enumerate(all_files, 1):
        seen.add((ri, rel))
        st = f.stat()
        old = known.get((ri, rel))
        if old and old[1] == st.st_size and abs(old[2] - st.st_mtime) < 1:
            continue
        text = extract_text(f)
        if old:
            c.execute("DELETE FROM files WHERE id=?", (old[0],))
            c.execute("DELETE FROM files_fts WHERE rowid=?", (old[0],))
        excerpt = re.sub(r"\s+", " ", text)[:300]
        cur = c.execute(
            "INSERT INTO files (root, path, name, size, mtime, excerpt) VALUES (?,?,?,?,?,?)",
            (ri, rel, f.name, st.st_size, st.st_mtime, excerpt),
        )
        c.execute(
            "INSERT INTO files_fts (rowid, name, path, body) VALUES (?,?,?,?)",
            (cur.lastrowid, f.name, rel, text[:300_000]),
        )
        if n % 50 == 0:
            c.commit()
            progress(n, len(all_files))
    for key, (fid, _, _) in known.items():
        if key not in seen:  # the file was deleted or moved
            c.execute("DELETE FROM files WHERE id=?", (fid,))
            c.execute("DELETE FROM files_fts WHERE rowid=?", (fid,))
    c.execute(
        "INSERT OR REPLACE INTO meta VALUES ('indexed_at', ?)", (str(time.time()),)
    )
    c.commit()
    c.close()


def drive_resolve(arc: dict, root: int, rel: str) -> Path | None:
    """The real path of a file inside an archive, refusing anything that escapes it."""
    try:
        base = Path(arc["paths"][root]).resolve()
    except (IndexError, ValueError):
        return None
    target = (base / rel).resolve()
    return target if target == base or base in target.parents else None


# ---------------------------------------------------------------- X (Twitter) archive


class XSource:
    """Reads an X archive whether it is still a .zip or has been unzipped into a folder."""

    def __init__(self, path: str):
        self.path = Path(path)
        self.zip = zipfile.ZipFile(self.path) if self.path.is_file() else None
        names = (
            self.zip.namelist()
            if self.zip
            else [
                p.relative_to(self.path).as_posix()
                for p in self.path.rglob("*")
                if p.is_file()
            ]
        )
        # Some archives wrap everything in one top folder; find where data/ lives.
        tops = {
            n.split("data/")[0] for n in names if "data/" in n and n.endswith(".js")
        }
        self.prefix = min(tops, key=len) if tops else ""
        self.names = [n[len(self.prefix) :] for n in names if n.startswith(self.prefix)]

    def read(self, name: str) -> bytes:
        full = self.prefix + name
        return self.zip.read(full) if self.zip else (self.path / full).read_bytes()

    def exists(self, name: str) -> bool:
        if not hasattr(self, "_nameset"):
            self._nameset = set(self.names)
        return name in self._nameset

    def js(self, name: str):
        """Archive data files are JavaScript: 'window.YTD.tweets.part0 = [ ... ]'."""
        raw = self.read(name).decode("utf-8", "replace")
        return json.loads(raw[raw.index("=") + 1 :])

    def close(self):
        if self.zip:
            self.zip.close()


def x_date(s: str) -> int:
    try:
        return int(
            email.utils.parsedate_to_datetime(s).timestamp()
        )  # "Wed Oct 10 20:19:24 +0000 2018"
    except Exception:
        try:
            return int(
                time.mktime(time.strptime(s[:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone
            )
        except Exception:
            return 0


X_SCHEMA = """
CREATE TABLE IF NOT EXISTS tweets (id TEXT PRIMARY KEY, date INTEGER, text TEXT, reply_to TEXT, retweet INTEGER,
  likes INTEGER, retweets INTEGER, urls TEXT, media TEXT);
CREATE INDEX IF NOT EXISTS tweets_date ON tweets(date);
CREATE VIRTUAL TABLE IF NOT EXISTS tweets_fts USING fts5(text, content='', contentless_delete=1,
  tokenize='unicode61 remove_diacritics 2');
CREATE TABLE IF NOT EXISTS likes (n INTEGER PRIMARY KEY, id TEXT, text TEXT, url TEXT);
CREATE VIRTUAL TABLE IF NOT EXISTS likes_fts USING fts5(text, content='', contentless_delete=1);
CREATE TABLE IF NOT EXISTS dms (n INTEGER PRIMARY KEY, conv TEXT, id TEXT, sender TEXT, recipient TEXT,
  date INTEGER, text TEXT, media TEXT);
CREATE INDEX IF NOT EXISTS dms_conv ON dms(conv, date);
CREATE VIRTUAL TABLE IF NOT EXISTS dms_fts USING fts5(text, content='', contentless_delete=1);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


def index_x(arc: dict, db: Path, progress) -> None:
    db.unlink(missing_ok=True)  # small enough to rebuild from scratch each time
    c = connect(db)
    c.executescript(X_SCHEMA)
    src = XSource(arc["paths"][0])
    try:
        account = {}
        if src.exists("data/account.js"):
            account = src.js("data/account.js")[0]["account"]
        c.execute(
            "INSERT OR REPLACE INTO meta VALUES ('account', ?)", (json.dumps(account),)
        )
        media_files = [
            n
            for n in src.names
            if n.startswith("data/tweets_media/") or n.startswith("data/tweet_media/")
        ]
        by_tweet: dict[str, list[str]] = {}
        for n in media_files:
            by_tweet.setdefault(n.rsplit("/", 1)[-1].split("-", 1)[0], []).append(n)

        tweet_files = [
            n for n in src.names if re.match(r"^data/tweets?(-part\d+)?\.js$", n)
        ]
        for fi, name in enumerate(tweet_files):
            for item in src.js(name):
                t = item.get("tweet", item)
                tid = t.get("id_str") or t.get("id")
                text = t.get("full_text") or t.get("text") or ""
                urls = [
                    {
                        "url": u.get("url"),
                        "expanded": u.get("expanded_url"),
                        "display": u.get("display_url"),
                    }
                    for u in (t.get("entities") or {}).get("urls", [])
                ]
                media = []
                for m in (t.get("extended_entities") or t.get("entities") or {}).get(
                    "media", []
                ):
                    kind = m.get("type", "photo")
                    want = m.get("media_url_https", "").rsplit("/", 1)[-1]
                    if kind in ("video", "animated_gif"):
                        variants = [
                            v
                            for v in (m.get("video_info") or {}).get("variants", [])
                            if v.get("content_type") == "video/mp4"
                        ]
                        if variants:
                            best = max(variants, key=lambda v: int(v.get("bitrate", 0)))
                            want = best["url"].split("?")[0].rsplit("/", 1)[-1]
                    local = next(
                        (n for n in by_tweet.get(tid, []) if n.endswith(want)), None
                    )
                    media.append({"type": kind, "file": local, "tco": m.get("url")})
                c.execute(
                    "INSERT OR REPLACE INTO tweets VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        tid,
                        x_date(t.get("created_at", "")),
                        text,
                        t.get("in_reply_to_screen_name"),
                        int(text.startswith("RT @")),
                        int(t.get("favorite_count") or 0),
                        int(t.get("retweet_count") or 0),
                        json.dumps(urls),
                        json.dumps(media),
                    ),
                )
                c.execute(
                    "INSERT INTO tweets_fts (rowid, text) VALUES ((SELECT rowid FROM tweets WHERE id=?), ?)",
                    (tid, text),
                )
            progress(fi + 1, len(tweet_files) + 2)

        if src.exists("data/like.js"):
            for item in src.js("data/like.js"):
                lk = item.get("like", {})
                cur = c.execute(
                    "INSERT INTO likes (id, text, url) VALUES (?,?,?)",
                    (
                        lk.get("tweetId"),
                        lk.get("fullText") or "",
                        lk.get("expandedUrl"),
                    ),
                )
                c.execute(
                    "INSERT INTO likes_fts (rowid, text) VALUES (?,?)",
                    (cur.lastrowid, lk.get("fullText") or ""),
                )

        dm_media = [
            n
            for n in src.names
            if n.startswith("data/direct_messages_media/")
            or n.startswith("data/direct_messages_group_media/")
        ]
        for name in [
            n
            for n in src.names
            if re.match(r"^data/direct-messages(-group)?(-part\d+)?\.js$", n)
        ]:
            for item in src.js(name):
                conv = item.get("dmConversation", {})
                for ev in conv.get("messages", []):
                    mc = ev.get("messageCreate")
                    if not mc:
                        continue
                    files = [
                        n
                        for n in dm_media
                        if n.rsplit("/", 1)[-1].startswith(str(mc.get("id")) + "-")
                    ]
                    cur = c.execute(
                        "INSERT INTO dms (conv, id, sender, recipient, date, text, media) VALUES (?,?,?,?,?,?,?)",
                        (
                            conv.get("conversationId"),
                            mc.get("id"),
                            mc.get("senderId"),
                            mc.get("recipientId"),
                            x_date(mc.get("createdAt", "")),
                            mc.get("text") or "",
                            json.dumps(files),
                        ),
                    )
                    c.execute(
                        "INSERT INTO dms_fts (rowid, text) VALUES (?,?)",
                        (cur.lastrowid, mc.get("text") or ""),
                    )
        c.execute(
            "INSERT OR REPLACE INTO meta VALUES ('indexed_at', ?)", (str(time.time()),)
        )
        c.commit()
    finally:
        src.close()
        c.close()


# ---------------------------------------------------------------- finding archives on disk


def find_takeout(folder: Path) -> tuple[list[Path], list[Path]]:
    """Mail .mbox files and Drive folders inside an unzipped Google Takeout folder.
    Unzipping several Takeout zips separately makes Takeout, Takeout 2, ... so look through all of them."""
    mboxes, drives = [], []
    candidates = [folder] + sorted(
        p for p in folder.iterdir() if p.is_dir() and p.name.lower().startswith("takeout")
    )
    for base in candidates:
        mail = base / "Mail"
        if mail.is_dir():
            mboxes += sorted(mail.glob("*.mbox"))
        if (base / "Drive").is_dir():
            drives.append(base / "Drive")
    if folder.suffix == ".mbox":
        mboxes = [folder]
    return mboxes, drives


def is_x_archive(path: Path) -> bool:
    try:
        src = XSource(str(path))
        ok = any(
            re.match(r"^data/tweets?(-part\d+)?\.js$", n) for n in src.names
        ) or src.exists("data/account.js")
        src.close()
        return ok
    except Exception:
        return False


def pick_path(kind: str) -> str | None:
    """Show the Mac's own Open dialog. Returns None if the person cancels."""
    prompts = {
        "takeout": 'choose folder with prompt "Choose your unzipped Google Takeout folder"',
        "mbox": 'choose file with prompt "Choose a Gmail .mbox file"',
        "drive": 'choose folder with prompt "Choose a Google Drive folder"',
        "x": 'choose file with prompt "Choose your X archive (.zip)" of type {"zip", "public.zip-archive"}',
        "xfolder": 'choose folder with prompt "Choose your unzipped X archive folder"',
        "datadir": 'choose folder with prompt "Choose where to keep OfflineNalanda\'s downloads (for example an external drive)"',
    }
    script = f'tell application "System Events"\nactivate\nset p to POSIX path of ({prompts[kind]})\nend tell\nreturn p'
    r = subprocess.run(
        ["osascript", "-e", script], capture_output=True, text=True, timeout=600
    )
    if r.returncode != 0:
        if "-128" in r.stderr:  # user pressed Cancel
            return None
        raise RuntimeError(r.stderr.strip() or "the Open dialog failed")
    return r.stdout.strip().rstrip("/") or None


# ---------------------------------------------------------------- the manager

KIND_NAMES = {"gmail": "Gmail", "drive": "Google Drive", "x": "X archive"}
INDEXERS = {"gmail": index_gmail, "drive": index_drive, "x": index_x}


class Archives:
    def __init__(self, cfg: dict, home: Path, save_config):
        self.cfg = cfg
        self.dir = home / "archives"
        self.save_config = save_config
        self.state: dict[str, dict] = {}
        self.wake = threading.Event()
        self.cfg.setdefault("archives", [])
        self._sources: dict[str, tuple[float, "XSource"]] = {}
        self._sources_lock = threading.Lock()

    def x_source(self, arc: dict) -> "XSource":
        """An opened X archive, reused across requests, reopened if the archive changes on disk."""
        path = arc["paths"][0]
        stamp = Path(path).stat().st_mtime
        with self._sources_lock:
            cached = self._sources.get(path)
            if not cached or cached[0] != stamp:
                if cached:
                    cached[1].close()
                self._sources[path] = (stamp, XSource(path))
            return self._sources[path][1]

    # ---- registry
    def all(self) -> list[dict]:
        return self.cfg["archives"]

    def get(self, aid: str) -> dict | None:
        return next((a for a in self.all() if a["id"] == aid), None)

    def db(self, aid: str) -> Path:
        return self.dir / f"{aid}.db"

    def add(self, kind: str, name: str, paths: list[str]) -> dict:
        aid = hashlib.sha1(f"{kind}:{'|'.join(paths)}".encode()).hexdigest()[:12]
        existing = self.get(aid)
        if existing:
            return existing
        arc = {
            "id": aid,
            "kind": kind,
            "name": name,
            "paths": paths,
            "added": time.time(),
        }
        self.all().append(arc)
        self.save_config(self.cfg)
        self.wake.set()
        return arc

    def remove(self, aid: str) -> None:
        self.cfg["archives"] = [a for a in self.all() if a["id"] != aid]
        self.save_config(self.cfg)
        for suffix in ("", "-wal", "-shm"):
            Path(str(self.db(aid)) + suffix).unlink(missing_ok=True)
        self.state.pop(aid, None)

    def add_from_path(self, kind: str, path: str) -> list[dict]:
        p = Path(path).expanduser()
        if not p.exists():
            raise ValueError(f"{p} doesn't exist")
        added = []
        if kind in ("takeout", "mbox"):
            mboxes, drives = (
                find_takeout(p)
                if p.is_dir()
                else ([p] if p.suffix == ".mbox" else [], [])
            )
            if not mboxes and not drives:
                raise ValueError(
                    "No Mail (.mbox) or Drive folder found there. Choose the folder that "
                    "contains the unzipped Takeout folders."
                )
            if mboxes:
                added.append(self.add("gmail", "Gmail", [str(m) for m in mboxes]))
            if drives:
                added.append(
                    self.add("drive", "Google Drive", [str(d) for d in drives])
                )
        elif kind == "drive":
            if not p.is_dir():
                raise ValueError("Choose a folder")
            added.append(self.add("drive", p.name, [str(p)]))
        elif kind in ("x", "xfolder"):
            if not is_x_archive(p):
                raise ValueError(
                    "That doesn't look like an X archive: there's no data/tweets.js inside."
                )
            added.append(self.add("x", "X archive", [str(p)]))
        return added

    # ---- indexing
    def available(self, arc: dict) -> bool:
        return all(Path(p).exists() for p in arc["paths"])

    def loop(self) -> None:
        while True:
            self.wake.clear()
            if PAUSE.is_set():
                time.sleep(5)
                continue
            for arc in list(self.all()):
                if not self.available(arc):
                    self.state[arc["id"]] = {
                        "status": "missing",
                        "message": "Can't find the files. Is the drive connected, or did they move?",
                    }
                    continue
                if self.needs_index(arc):
                    self.index(arc)
            self.wake.wait(3600)

    def needs_index(self, arc: dict) -> bool:
        db = self.db(arc["id"])
        if not db.exists():
            return True
        try:
            c = connect(db)
            row = c.execute("SELECT value FROM meta WHERE key='indexed_at'").fetchone()
            c.close()
        except Exception:
            return True
        if not row:
            return True
        indexed = float(row[0])
        newest = max(Path(p).stat().st_mtime for p in arc["paths"])
        return newest > indexed or (
            arc["kind"] == "drive" and time.time() - indexed > 86400
        )

    def index(self, arc: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        aid = arc["id"]
        started = time.time()

        def progress(done, total):
            if PAUSE.is_set():
                raise RuntimeError("paused while your data moves")
            self.state[aid] = {
                "status": "indexing",
                "message": "Building the search index…",
                "progress": {"done": done, "total": total},
            }

        progress(0, 0)
        log(f"indexing {arc['name']} ({arc['kind']})")
        try:
            INDEXERS[arc["kind"]](arc, self.db(aid), progress)
            self.state[aid] = {"status": "ready", "message": "Ready"}
            log(f"indexed {arc['name']} in {time.time() - started:.0f} s")
        except Exception as e:
            self.state[aid] = {"status": "error", "message": f"Indexing stopped: {e}"}
            log(f"indexing {arc['name']} failed: {e}")

    def counts(self, arc: dict) -> dict:
        db = self.db(arc["id"])
        if not db.exists():
            return {}
        try:
            c = connect(db)
            tables = {
                "gmail": ["messages"],
                "drive": ["files"],
                "x": ["tweets", "likes", "dms"],
            }[arc["kind"]]
            out = {
                t: c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in tables
            }
            c.close()
            return out
        except Exception:
            return {}

    def summary(self) -> list[dict]:
        out = []
        for a in self.all():
            st = self.state.get(a["id"]) or (
                {"status": "ready", "message": "Ready"}
                if self.db(a["id"]).exists()
                else {"status": "waiting", "message": "Waiting to index"}
            )
            out.append(
                {
                    **a,
                    **st,
                    "kind_name": KIND_NAMES[a["kind"]],
                    "counts": self.counts(a),
                    "size": sum(
                        Path(p).stat().st_size if Path(p).is_file() else 0
                        for p in a["paths"]
                        if Path(p).exists()
                    ),
                }
            )
        return out

    # ---- web routes
    def route(self, h, method: str, path: str, qs: dict, body: dict) -> bool:
        """Handle /api/archives... and /archives/<id>/... requests. Returns False if not ours."""
        q = lambda k, d="": (qs.get(k) or [d])[0]
        if path == "/api/archives" and method == "GET":
            h.send_json({"archives": self.summary()})
            return True
        if path == "/api/archives/pick" and method == "POST":
            try:
                h.send_json({"path": pick_path(body.get("kind", "takeout"))})
            except Exception as e:
                h.send_json({"error": str(e)}, 500)
            return True
        if path == "/api/archives/add" and method == "POST":
            try:
                added = self.add_from_path(
                    body.get("kind", "takeout"), str(body.get("path", ""))
                )
                h.send_json({"added": added})
            except ValueError as e:
                h.send_json({"error": str(e)}, 400)
            return True
        if path == "/api/archives/remove" and method == "POST":
            self.remove(str(body.get("id")))
            h.send_json({"ok": True})
            return True
        if path == "/api/archives/reindex" and method == "POST":
            arc = self.get(str(body.get("id")))
            if arc:
                Path(self.db(arc["id"])).unlink(missing_ok=True)
                self.wake.set()
            h.send_json({"ok": True})
            return True

        m = re.match(r"^/(?:api/)?archives/([0-9a-f]{12})(/.*)?$", path)
        if not m:
            return False
        arc = self.get(m.group(1))
        sub = m.group(2) or "/"
        if not arc:
            h.send_error(404)
            return True
        if not self.db(arc["id"]).exists():
            h.send_json({"error": "This archive is still being indexed."}, 409)
            return True
        handler = {
            "gmail": self.gmail_route,
            "drive": self.drive_route,
            "x": self.x_route,
        }[arc["kind"]]
        if not handler(h, arc, sub, q, method, body):
            h.send_error(404)
        return True

    # ---- Gmail pages
    def gmail_route(self, h, arc, sub, q, method, body) -> bool:
        db = self.db(arc["id"])
        if sub == "/labels":
            c = connect(db)
            rows = c.execute(
                "SELECT label, count(*) n FROM labels GROUP BY label ORDER BY n DESC"
            ).fetchall()
            c.close()
            h.send_json({"labels": [dict(r) for r in rows]})
            return True
        if sub == "/threads":
            page = int(q("page", "0") or 0)
            per = 50
            where, args = [], []
            if q("label"):
                where.append("m.id IN (SELECT msg FROM labels WHERE label=?)")
                args.append(q("label"))
            if q("q").strip():
                where.append(
                    "m.id IN (SELECT rowid FROM messages_fts WHERE messages_fts MATCH ?)"
                )
                args.append(fts_query(q("q")))
            sql = (
                "SELECT m.thread, max(m.date) AS date, m.subject, m.sender, m.snippet, count(*) AS n, "
                "max(m.files) AS files, m.labels FROM messages m "
                + ("WHERE " + " AND ".join(where) if where else "")
                + " GROUP BY m.thread ORDER BY date DESC LIMIT ? OFFSET ?"
            )
            c = connect(db)
            try:
                rows = c.execute(sql, args + [per + 1, page * per]).fetchall()
            except sqlite3.OperationalError:
                rows = []
            c.close()
            h.send_json(
                {"threads": [dict(r) for r in rows[:per]], "more": len(rows) > per}
            )
            return True
        if sub.startswith("/thread/"):
            thread = urllib.parse.unquote(sub[len("/thread/") :])
            c = connect(db)
            rows = c.execute(
                "SELECT id, date, sender, recipients, subject, labels, files FROM messages "
                "WHERE thread=? ORDER BY date",
                (thread,),
            ).fetchall()
            c.close()
            h.send_json({"messages": [dict(r) for r in rows]})
            return True
        m = re.match(r"^/msg/(\d+)(/html|/part/(\d+))?$", sub)
        if m:
            row, msg = read_message(arc, db, int(m.group(1)))
            if not row:
                h.send_error(404)
                return True
            text, html_body = message_body(msg)
            atts = attachments(msg)
            if m.group(2) == "/html":
                for a in atts:
                    if a["cid"]:
                        html_body = html_body.replace(
                            f"cid:{a['cid']}", f"part/{a['i']}"
                        )
                page = (
                    '<!doctype html><meta charset="utf-8"><base target="_blank">'
                    "<style>html{background:#fff;color:#111;color-scheme:light}body{font:15px/1.5 -apple-system,sans-serif;margin:0;padding:8px;word-wrap:break-word}"
                    "img{max-width:100%;height:auto}</style>" + html_body
                )
                send_bytes(
                    h,
                    page.encode("utf-8", "replace"),
                    "text/html; charset=utf-8",
                    {"Content-Security-Policy": sandbox_csp(h)},
                )
                return True
            if m.group(3):
                part = list(msg.walk())[int(m.group(3))]
                data = part.get_payload(decode=True) or b""
                name = part.get_filename() or f"part-{m.group(3)}"
                ctype = part.get_content_type()
                inline = (
                    ctype.startswith("image/")
                    and ctype != "image/svg+xml"
                    or ctype == "application/pdf"
                )
                disp = "inline" if inline else "attachment"
                send_bytes(
                    h,
                    data,
                    ctype if inline else "application/octet-stream",
                    {
                        "Content-Disposition": f"{disp}; filename*=UTF-8''{urllib.parse.quote(name)}",
                        "Content-Security-Policy": sandbox_csp(h),
                        "X-Content-Type-Options": "nosniff",
                    },
                )
                return True
            h.send_json(
                {
                    **dict(row),
                    "cc": _hdr(msg, "Cc"),
                    "to": _hdr(msg, "To"),
                    "text": text,
                    "has_html": bool(html_body),
                    "attachments": [a for a in atts if not a["inline"]],
                }
            )
            return True
        return False

    # ---- Drive pages
    def drive_route(self, h, arc, sub, q, method, body) -> bool:
        db = self.db(arc["id"])
        roots = [Path(p) for p in arc["paths"]]
        if sub == "/list":
            rel = q("dir").strip("/")
            folders, files = {}, []
            for ri, root in enumerate(roots):
                d = drive_resolve(arc, ri, rel)
                if not d or not d.is_dir():
                    continue
                for e in sorted(os.scandir(d), key=lambda e: e.name.lower()):
                    if e.name.startswith("."):
                        continue
                    child = (rel + "/" + e.name).strip("/")
                    if e.is_dir():
                        folders[e.name] = child
                    else:
                        st = e.stat()
                        files.append(
                            {
                                "name": e.name,
                                "path": child,
                                "root": ri,
                                "size": st.st_size,
                                "mtime": st.st_mtime,
                            }
                        )
            h.send_json(
                {
                    "dir": rel,
                    "folders": [
                        {"name": k, "path": v}
                        for k, v in sorted(
                            folders.items(), key=lambda kv: kv[0].lower()
                        )
                    ],
                    "files": files,
                }
            )
            return True
        if sub == "/search":
            c = connect(db)
            try:
                rows = c.execute(
                    "SELECT f.root, f.path, f.name, f.size, f.mtime, f.excerpt FROM files f WHERE f.id IN "
                    "(SELECT rowid FROM files_fts WHERE files_fts MATCH ? ORDER BY rank LIMIT 200)",
                    (fts_query(q("q")),),
                ).fetchall()
            except sqlite3.OperationalError:
                rows = []
            c.close()
            h.send_json({"files": [dict(r) for r in rows]})
            return True
        if sub == "/file":
            f = drive_resolve(arc, int(q("root", "0") or 0), q("path"))
            if not f or not f.is_file():
                h.send_error(404)
                return True
            send_path(h, f)
            return True
        if sub == "/text":
            f = drive_resolve(arc, int(q("root", "0") or 0), q("path"))
            if not f or not f.is_file():
                h.send_error(404)
                return True
            h.send_json({"text": extract_text(f)[:100_000]})
            return True
        if sub == "/open" and method == "POST":
            f = drive_resolve(arc, int(body.get("root", 0)), str(body.get("path", "")))
            if not f or not f.exists():
                h.send_error(404)
                return True
            subprocess.run(
                ["open", "-R", str(f)] if body.get("reveal") else ["open", str(f)]
            )
            h.send_json({"ok": True})
            return True
        return False

    # ---- X pages
    def x_route(self, h, arc, sub, q, method, body) -> bool:
        db = self.db(arc["id"])
        page, per = int(q("page", "0") or 0), 40
        c = connect(db)
        try:
            if sub == "/account":
                row = c.execute("SELECT value FROM meta WHERE key='account'").fetchone()
                h.send_json(json.loads(row[0]) if row else {})
                return True
            # Posts are filtered the same way for the list and the calendar, so their counts agree.
            where, args = [], []
            if q("q").strip():
                where.append("rowid IN (SELECT rowid FROM tweets_fts WHERE tweets_fts MATCH ?)")
                args.append(fts_query(q("q")))
            if q("show") == "media":
                where.append("media != '[]'")
            elif q("show") != "all":
                where.append("reply_to IS NULL")
            local = "date, 'unixepoch', 'localtime'"  # calendar days in this Mac's time zone
            if sub == "/calendar":
                cond = ("WHERE " + " AND ".join(where)) if where else ""
                try:
                    months = c.execute(f"SELECT strftime('%Y-%m', {local}) AS ym, count(*) AS n FROM tweets {cond} "
                                       "GROUP BY ym ORDER BY ym", args).fetchall()
                    days = []
                    if re.match(r"^\d{4}-\d{2}$", q("month")):
                        days = c.execute(f"SELECT strftime('%Y-%m-%d', {local}) AS d, count(*) AS n FROM tweets "
                                         f"{cond + ' AND' if cond else 'WHERE'} strftime('%Y-%m', {local}) = ? "
                                         "GROUP BY d ORDER BY d", args + [q("month")]).fetchall()
                except sqlite3.OperationalError:
                    months, days = [], []
                h.send_json({"months": [dict(r) for r in months], "days": [dict(r) for r in days]})
                return True
            if sub == "/tweets":
                period = q("period")  # "2018-10" for a month, "2018-10-10" for a day
                if re.match(r"^\d{4}-\d{2}(-\d{2})?$", period):
                    fmt = "%Y-%m-%d" if len(period) == 10 else "%Y-%m"
                    where.append(f"strftime('{fmt}', {local}) = ?")
                    args.append(period)
                try:
                    rows = c.execute(
                        "SELECT * FROM tweets "
                        + ("WHERE " + " AND ".join(where) if where else "")
                        + " ORDER BY date DESC LIMIT ? OFFSET ?",
                        args + [per + 1, page * per],
                    ).fetchall()
                except sqlite3.OperationalError:
                    rows = []
                h.send_json(
                    {"tweets": [dict(r) for r in rows[:per]], "more": len(rows) > per}
                )
                return True
            if sub == "/likes":
                args, where = [], ""
                if q("q").strip():
                    where, args = (
                        "WHERE n IN (SELECT rowid FROM likes_fts WHERE likes_fts MATCH ?)",
                        [fts_query(q("q"))],
                    )
                try:
                    rows = c.execute(
                        f"SELECT * FROM likes {where} ORDER BY n LIMIT ? OFFSET ?",
                        args + [per + 1, page * per],
                    ).fetchall()
                except sqlite3.OperationalError:
                    rows = []
                h.send_json(
                    {"likes": [dict(r) for r in rows[:per]], "more": len(rows) > per}
                )
                return True
            if sub == "/dms":
                rows = c.execute(
                    "SELECT conv, max(date) date, count(*) n, text, sender FROM dms GROUP BY conv "
                    "ORDER BY date DESC"
                ).fetchall()
                h.send_json({"conversations": [dict(r) for r in rows]})
                return True
            if sub.startswith("/dms/"):
                conv = urllib.parse.unquote(sub[5:])
                rows = c.execute(
                    "SELECT * FROM dms WHERE conv=? ORDER BY date", (conv,)
                ).fetchall()
                h.send_json({"messages": [dict(r) for r in rows]})
                return True
        finally:
            c.close()
        if sub.startswith("/media/"):
            name = urllib.parse.unquote(sub[len("/media/") :])
            if not re.match(r"^data/[\w-]+/[\w.\-]+$", name):
                h.send_error(404)
                return True
            # Listing an archive's files is slow (a zip's index, or thousands of files in a folder),
            # so each archive is opened once and reused for every photo and video.
            src = self.x_source(arc)
            if not src.exists(name):
                h.send_error(404)
                return True
            ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
            send_bytes(
                h, src.read(name), ctype, {"X-Content-Type-Options": "nosniff"}
            )
            return True
        return False
