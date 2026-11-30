"""Reading Gmail (mbox), Google Drive and X archives."""

import json
import sqlite3
import zipfile
from email.message import EmailMessage

import archives as a


def mbox_message(
    subject, body, thread, labels, frm="Asha <asha@example.com>", attach=None
):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = frm, "me@example.com", subject
    m["Date"] = "Mon, 04 Mar 2024 10:00:00 +0000"
    m["X-GM-THRID"], m["X-Gmail-Labels"] = thread, labels
    m.set_content(body)
    if attach:
        m.add_attachment(
            b"%PDF-1.4 test", maintype="application", subtype="pdf", filename=attach
        )
    return b"From 123@xxx Mon Mar 04 10:00:00 +0000 2024\n" + m.as_bytes() + b"\n"


def test_mbox_splits_messages_and_keeps_escaped_from_lines(tmp_path):
    box = tmp_path / "mail.mbox"
    box.write_bytes(
        mbox_message("One", "Hello\n>From the garden\n", "t1", "Inbox")
        + mbox_message("Two", "Bye", "t2", "Sent")
    )
    msgs = list(a.iter_mbox(box))
    assert len(msgs) == 2
    assert b">From the garden" in msgs[0][1]


def test_gmail_index_threads_labels_and_attachments(tmp_path):
    box = tmp_path / "mail.mbox"
    box.write_bytes(
        mbox_message("Seedlings", "Tomatoes are ready", "t1", "Inbox,Garden")
        + mbox_message(
            "Re: Seedlings", "Great", "t1", "Sent,Garden", frm="Me <me@example.com>"
        )
        + mbox_message("Statement", "Attached", "t2", "Inbox", attach="statement.pdf")
    )
    arc, db = {"paths": [str(box)]}, tmp_path / "g.db"
    a.index_gmail(arc, db, lambda *x: None)
    c = sqlite3.connect(db)
    assert c.execute("SELECT count(*) FROM messages").fetchone()[0] == 3
    assert c.execute("SELECT count(DISTINCT thread) FROM messages").fetchone()[0] == 2
    assert (
        c.execute("SELECT count(*) FROM labels WHERE label='Garden'").fetchone()[0] == 2
    )
    hits = c.execute(
        "SELECT subject FROM messages WHERE id IN (SELECT rowid FROM messages_fts "
        "WHERE messages_fts MATCH ?)",
        (a.fts_query("statement.pdf"),),
    ).fetchall()
    assert hits == [("Statement",)]
    row, msg = a.read_message(arc, db, 3)
    assert [x["name"] for x in a.attachments(msg)] == ["statement.pdf"]
    # Indexing again (for example after a restart) doesn't add duplicates.
    a.index_gmail(arc, db, lambda *x: None)
    assert c.execute("SELECT count(*) FROM messages").fetchone()[0] == 3


def test_fts_query_is_safe_with_quotes_and_operators():
    assert a.fts_query('he said "hi" OR') == '"he" "said" "hi" "OR"*'


def test_office_text_keeps_cells_apart_and_words_together():
    assert a.xml_text(
        b"<sst><si><t>Seeds</t></si><si><t>Irrigation hose</t></si></sst>"
    ).split() == ["Seeds", "Irrigation", "hose"]
    assert (
        a.xml_text(
            b"<w:p><w:r><w:t>Gar</w:t></w:r><w:r><w:t>den</w:t></w:r></w:p>"
        ).strip()
        == "Garden"
    )


def test_drive_paths_cannot_escape_the_archive(tmp_path):
    root = tmp_path / "Drive"
    (root / "Docs").mkdir(parents=True)
    (root / "Docs" / "a.txt").write_text("hi")
    arc = {"paths": [str(root)]}
    assert a.drive_resolve(arc, 0, "Docs/a.txt") == (root / "Docs" / "a.txt").resolve()
    assert a.drive_resolve(arc, 0, "../../etc/passwd") is None
    assert a.drive_resolve(arc, 5, "a.txt") is None


def test_drive_index_finds_words_inside_documents(tmp_path):
    root = tmp_path / "Drive"
    root.mkdir()
    with zipfile.ZipFile(root / "Plan.docx", "w") as z:
        z.writestr(
            "word/document.xml",
            "<w:p><w:r><w:t>Plant basil near tomatoes</w:t></w:r></w:p>",
        )
    (root / "notes.txt").write_text("compost and twine")
    db = tmp_path / "d.db"
    a.index_drive({"paths": [str(root)]}, db, lambda *x: None)
    c = sqlite3.connect(db)
    find = lambda q: [
        r[0]
        for r in c.execute(
            "SELECT path FROM files WHERE id IN (SELECT rowid FROM files_fts "
            "WHERE files_fts MATCH ?)",
            (a.fts_query(q),),
        )
    ]
    assert find("basil") == ["Plan.docx"]
    assert find("twine") == ["notes.txt"]
    (root / "notes.txt").unlink()  # deleted files leave the index on the next pass
    a.index_drive({"paths": [str(root)]}, db, lambda *x: None)
    assert find("twine") == []


def test_takeout_folders_are_found_even_when_split(tmp_path):
    (tmp_path / "Takeout" / "Mail").mkdir(parents=True)
    (tmp_path / "Takeout" / "Mail" / "All mail.mbox").write_bytes(b"")
    (tmp_path / "Takeout" / "Drive").mkdir()
    (tmp_path / "Takeout 2" / "Drive").mkdir(parents=True)
    mboxes, drives = a.find_takeout(tmp_path)
    assert [m.name for m in mboxes] == ["All mail.mbox"]
    assert [d.parent.name for d in drives] == ["Takeout", "Takeout 2"]


def js(var, data):
    return f"window.YTD.{var}.part0 = " + json.dumps(data)


def test_x_archive_from_a_zip_with_a_top_folder(tmp_path):
    z = tmp_path / "twitter.zip"
    tweet = {
        "tweet": {
            "id_str": "1",
            "created_at": "Wed Oct 10 20:19:24 +0000 2018",
            "full_text": "Harvest https://t.co/p",
            "favorite_count": "2",
            "retweet_count": "0",
            "entities": {"urls": []},
            "extended_entities": {
                "media": [
                    {
                        "type": "photo",
                        "url": "https://t.co/p",
                        "media_url_https": "https://pbs.twimg.com/media/abc.jpg",
                    }
                ]
            },
        }
    }
    with zipfile.ZipFile(z, "w") as f:
        f.writestr(
            "archive/data/account.js",
            js("account", [{"account": {"username": "sam", "accountId": "9"}}]),
        )
        f.writestr("archive/data/tweets.js", js("tweets", [tweet]))
        f.writestr("archive/data/tweets_media/1-abc.jpg", b"jpg")
        f.writestr(
            "archive/data/tweet-headers.js", js("tweet_headers", [])
        )  # must not be read as tweets
    assert a.is_x_archive(z)
    db = tmp_path / "x.db"
    a.index_x({"paths": [str(z)]}, db, lambda *x: None)
    c = sqlite3.connect(db)
    text, media = c.execute("SELECT text, media FROM tweets").fetchone()
    assert text.startswith("Harvest")
    assert json.loads(media)[0]["file"] == "data/tweets_media/1-abc.jpg"
    assert a.XSource(str(z)).read("data/tweets_media/1-abc.jpg") == b"jpg"


def test_x_calendar_counts_and_date_filter(tmp_path, monkeypatch):
    monkeypatch.setenv("TZ", "UTC")  # calendar days use the Mac's time zone; pin it for the test
    import time as _time
    _time.tzset()
    z = tmp_path / "twitter.zip"
    tweets = [{"tweet": {"id_str": str(i), "created_at": when, "full_text": f"post {i}", "favorite_count": "0",
                         "retweet_count": "0", "entities": {"urls": []}}}
              for i, when in enumerate(["Wed Oct 10 20:19:24 +0000 2018", "Thu Oct 11 08:00:00 +0000 2018",
                                        "Thu Oct 11 09:00:00 +0000 2018", "Mon Jan 07 12:00:00 +0000 2019"])]
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("data/tweets.js", js("tweets", tweets))
    archives = a.Archives({"archives": []}, tmp_path, lambda cfg: None)
    arc = archives.add("x", "X archive", [str(z)])
    archives.dir.mkdir(parents=True, exist_ok=True)  # the app makes this before indexing
    a.index_x(arc, archives.db(arc["id"]), lambda *x: None)

    class H:
        headers = {}

        def send_json(self, obj, code=200):
            self.out = obj

        def send_error(self, code):
            self.out = code

    def get(path, **qs):
        h = H()
        archives.route(h, "GET", f"/api/archives/{arc['id']}{path}", {k: [v] for k, v in qs.items()}, {})
        return h.out

    cal = get("/calendar", month="2018-10")
    assert cal["months"] == [{"ym": "2018-10", "n": 3}, {"ym": "2019-01", "n": 1}]
    assert cal["days"] == [{"d": "2018-10-10", "n": 1}, {"d": "2018-10-11", "n": 2}]
    assert [t["text"] for t in get("/tweets", period="2018-10-11")["tweets"]] == ["post 2", "post 1"]
    assert len(get("/tweets", period="2018-10")["tweets"]) == 3
    assert len(get("/tweets", period="nonsense")["tweets"]) == 4  # a bad period is ignored, not an error
    assert get("/calendar", q="post 3")["months"] == [{"ym": "2019-01", "n": 1}]  # counts follow the search
