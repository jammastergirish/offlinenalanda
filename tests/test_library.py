"""The Wikipedia and book updater, the chat's Wikipedia lookup, and app versions."""

from conftest import FakeResponse


def test_zim_dates_include_same_month_rebuilds(on):
    assert on.zim_date("wikipedia_en_all_maxi_2026-08.zim") == "2026-08"
    assert on.zim_date("vikidia_en_all_nopic_2026-09a.zim") == "2026-09a"
    assert on.zim_date("not-a-zim.txt") == ""


def test_local_versions_only_match_the_exact_book(on):
    for name in (
        "wikipedia_en_all_maxi_2026-02.zim",
        "wikipedia_en_all_maxi_2026-08.zim",
        "wikipedia_en_all_maxi_2026-08a.zim",
        "wikipedia_en_all_mini_2026-08.zim",
        "wikipedia_en_all_maxi_2026-09.zim.part",
    ):
        (on.LIBRARY / name).parent.mkdir(parents=True, exist_ok=True)
        (on.LIBRARY / name).write_bytes(b"x")
    found = [p.name for p in on.local_versions("wikipedia_en_all_maxi")]
    assert found == [
        "wikipedia_en_all_maxi_2026-02.zim",
        "wikipedia_en_all_maxi_2026-08.zim",
        "wikipedia_en_all_maxi_2026-08a.zim",
    ]


def test_latest_remote_picks_the_newest_file(on, monkeypatch):
    listing = b"""<a href="wikipedia_en_all_maxi_2026-02.zim">x</a>
                  <a href="wikipedia_en_all_maxi_2026-08.zim">x</a>
                  <a href="wikipedia_en_all_maxi_2026-08.zim.sha256">x</a>
                  <a href="wikipedia_en_all_mini_2026-11.zim">x</a>"""

    def fake_get(url, timeout=30, method="GET", headers=None):
        if method == "HEAD":
            return FakeResponse(headers={"Content-Length": "123"})
        return FakeResponse(listing)

    monkeypatch.setattr(on, "http_get", fake_get)
    name, url, size = on.latest_remote(
        {"dir": "wikipedia", "name": "wikipedia_en_all_maxi"}
    )
    assert name == "wikipedia_en_all_maxi_2026-08.zim"
    assert url.endswith("/zim/wikipedia/wikipedia_en_all_maxi_2026-08.zim")
    assert size == 123


def test_search_terms_drop_filler_words(on):
    assert on.search_terms("What is the uncertainty principle?") == [
        "uncertainty",
        "principle",
    ]
    assert on.search_terms("the") == [
        "the"
    ]  # nothing left: fall back to the question itself


def test_version_comparison(on):
    v = on.version_tuple
    assert v("v0.10.0") > v("0.9.9")
    assert v("1.0") == v("1.0.0")
    assert v("v0.2.0") == v("0.2.0")
