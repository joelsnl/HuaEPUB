"""Offline tests for the in-app reader (EPUB vs cache, reading.json)."""

from pathlib import Path

from core.cache import NovelCache
from core.epub_builder import EPUBBuilder
from core.library import LibraryEntry, purge_novel_artifacts
from core.parser import Chapter, NovelInfo
from core.reader import (
    KIND_CACHE,
    KIND_EPUB,
    ReaderBook,
    ReaderChapter,
    ensure_chapter_html,
    find_local_epub,
    load_epub_chapter_html,
    html_needs_live_translate,
    next_cache_prefetch_index,
    reader_fetch_waits,
    resolve_reader_book,
    resume_index,
    sanitize_reader_html,
    trim_chapter_window,
)
from core.reading import clear_position, get_position, set_position


def _book(tmp_path: Path) -> Path:
    dest = tmp_path / "books"
    dest.mkdir(parents=True, exist_ok=True)
    epub = dest / "Test Book.epub"
    info = NovelInfo(title="Test Book", author="Author", source_url="https://example.com/book")
    chapters = [
        Chapter(title="Chapter 1", url="https://example.com/1", content="<p>Hello there.</p>"),
        Chapter(title="Chapter 2", url="https://example.com/2", content="<p>More words.</p>"),
    ]
    EPUBBuilder().build(info, chapters, str(epub))
    return epub


class TestSanitize:
    def test_strips_script_and_links(self):
        html = (
            '<p>Hi</p><script>alert(1)</script>'
            '<iframe src="https://evil.example/x"></iframe>'
            '<a href="https://evil.example/x">click</a>'
            '<img src="https://evil.example/x.png">'
        )
        out = sanitize_reader_html(html)
        assert "script" not in out.lower()
        assert "iframe" not in out.lower()
        assert "href" not in out.lower()
        assert "evil.example" not in out
        assert "Hi" in out
        assert "click" in out


class TestBreakRuns:
    @staticmethod
    def _paras(html):
        from lxml import html as lxml_html

        root = lxml_html.fromstring(sanitize_reader_html(html))
        return [" ".join("".join(p.itertext()).split()) for p in root.iter("p")]

    def test_div_of_text_and_breaks_becomes_paragraphs(self):
        assert self._paras("<div>One.<br><br>Two.<br>Three.</div>") == ["One.", "Two.", "Three."]

    def test_a_p_full_of_breaks_is_split_in_place(self):
        out = sanitize_reader_html("<div><h1>T</h1><p id='a' class='x'>One<br><br>Two<br><br>Three</p><p>After</p></div>")
        assert self._paras(out) == ["One", "Two", "Three", "After"]
        assert out.count("<h1>T</h1>") == 1 and out.count('id="a"') == 1 and out.count('class="x"') == 3

    def test_inline_markup_and_tails_survive(self):
        got = self._paras("<div>Start<br><b>Bold</b> tail <i>it</i><br>End</div>")
        assert got == ["Start", "Bold tail it", "End"]

    def test_real_paragraphs_a_lone_break_and_blocks_with_children_stay(self):
        keep = "<p>a<br>b</p>"  # one break is a line break, not a paragraph break
        assert self._paras(keep) == ["ab"]
        assert sanitize_reader_html(keep).count("<br>") == 1
        mixed = "<div><p>x</p>y<br><br>z</div>"
        assert sanitize_reader_html(mixed).count("<br>") == 2
        normal = "<p>One</p><p>Two</p>"
        assert self._paras(normal) == ["One", "Two"]

    def test_blank_runs_and_text_order_are_kept(self):
        got = self._paras("<div><br><br>First<br><br><br>Second<br><br></div>")
        assert got == ["First", "Second"]


class TestResolveEpub:
    def test_loads_epub_under_books(self, tmp_path):
        epub = _book(tmp_path)
        result = resolve_reader_book(
            source_url="https://example.com/book",
            title="Test Book",
            output_path=str(epub),
            output_dir=str(tmp_path / "books"),
        )
        assert result.error == ""
        assert result.book is not None
        assert result.book.kind == KIND_EPUB
        titles = [c.title for c in result.book.chapters]
        assert "Chapter 1" in titles
        assert "Chapter 2" in titles
        body = " ".join(c.html for c in result.book.chapters)
        assert "Hello there" in body

    def test_rejects_epub_outside_books(self, tmp_path):
        epub = tmp_path / "outside.epub"
        info = NovelInfo(title="Nope", author="A", source_url="https://example.com/x")
        chapters = [
            Chapter(title="Ch", url="https://example.com/x/1", content="<p>secret</p>"),
        ]
        EPUBBuilder().build(info, chapters, str(epub))
        books = tmp_path / "books"
        books.mkdir()
        result = resolve_reader_book(
            source_url="https://example.com/x",
            title="Nope",
            output_path=str(epub),
            output_dir=str(books),
        )
        assert result.book is None or result.book.kind != KIND_EPUB
        assert find_local_epub(
            output_path=str(epub), output_dir=str(books)
        ) is None

    def test_nothing_to_read_without_epub_or_toc(self, tmp_path):
        books = tmp_path / "books"
        books.mkdir()
        result = resolve_reader_book(
            source_url="https://example.com/book",
            title="Book",
            output_dir=str(books),
        )
        assert result.book is None
        assert result.error


class TestResolveCache:
    def test_uses_toc_without_preloading_html(self, tmp_path):
        """Opening a cache-backed book builds the chapter list from the TOC alone:
        no chapter's HTML is pulled into memory until it is actually read (a long
        book must not load every cached chapter's text just to be opened).
        """
        cache = NovelCache(tmp_path / "cache.db", max_bytes=0)
        url = "https://example.com/book"
        cache.put_chapter_list(
            url,
            [
                {"url": "https://example.com/1", "title": "Ch 1"},
                {"url": "https://example.com/2", "title": "Ch 2"},
            ],
        )
        cache.put_chapter(url, "https://example.com/1", "Ch 1", "<p>cached one</p>")
        try:
            result = resolve_reader_book(
                source_url=url,
                title="Book",
                output_dir=str(tmp_path / "books"),
                cache=cache,
            )
            assert result.book is not None
            assert result.book.kind == KIND_CACHE
            assert result.book.chapters[0].html == ""
            assert result.book.chapters[1].html == ""
            assert result.book.chapters[0].url == "https://example.com/1"
            assert result.book.chapters[1].url == "https://example.com/2"
        finally:
            cache.close()


class TestTrimChapterWindow:
    def test_keeps_only_nearby_chapters(self):
        book = ReaderBook(
            source_url="https://example.com/book",
            title="Book",
            kind=KIND_CACHE,
            chapters=[
                ReaderChapter(title=f"Ch {i}", key=str(i), index=i, html=f"<p>{i}</p>")
                for i in range(10)
            ],
        )
        trim_chapter_window(book, 5, radius=2)
        kept = {ch.index for ch in book.chapters if ch.html}
        assert kept == {3, 4, 5, 6, 7}

    def test_leaves_an_epub_book_without_its_file_alone(self):
        book = ReaderBook(
            source_url="https://example.com/book",
            title="Book",
            kind=KIND_EPUB,
            chapters=[
                ReaderChapter(title=f"Ch {i}", key=str(i), index=i, html=f"<p>{i}</p>")
                for i in range(5)
            ],
        )
        trim_chapter_window(book, 0, radius=2)
        assert all(ch.html for ch in book.chapters)

    def test_cache_open_uses_stored_english_titles(self, tmp_path):
        cache = NovelCache(tmp_path / "cache.db", max_bytes=0)
        url = "https://example.com/book"
        cache.put_chapter_list(
            url,
            [
                {"url": "https://example.com/1", "title": "第一章"},
                {"url": "https://example.com/2", "title": "第二章"},
            ],
        )
        cache.put_english_chapter_titles(url, [{"url": "https://example.com/1", "title": "The Gate"}])
        try:
            result = resolve_reader_book(
                source_url=url, title="Book", output_dir=str(tmp_path / "books"), cache=cache,
            )
            assert result.book.chapters[0].title == "The Gate"
            assert result.book.chapters[1].title == "第二章"
        finally:
            cache.close()

    def test_missing_everything_errors(self, tmp_path):
        result = resolve_reader_book(
            source_url="https://example.com/none",
            title="None",
            output_dir=str(tmp_path / "books"),
        )
        assert result.book is None
        assert "Nothing to read" in result.error

    def test_resume_index_by_url(self, tmp_path):
        cache = NovelCache(tmp_path / "cache.db", max_bytes=0)
        url = "https://example.com/book"
        cache.put_chapter_list(
            url,
            [
                {"url": "https://example.com/1", "title": "A"},
                {"url": "https://example.com/2", "title": "B"},
            ],
        )
        try:
            book = resolve_reader_book(
                source_url=url, title="Book", cache=cache, output_dir=str(tmp_path)
            ).book
            idx = resume_index(book, {"chapter_url": "https://example.com/2", "chapter_index": 0})
            assert idx == 1
            assert resume_index(book, {"chapter_index": 99}) == 1
            assert resume_index(book, None) == 0
        finally:
            cache.close()


def test_bookmark_survives_saving_the_place(tmp_path):
    from core.reading import get_bookmarks, set_position, toggle_bookmark

    url = "https://example.com/book"
    assert toggle_bookmark(url, chapter_url="https://example.com/2", chapter_index=1, scroll=0.4,
                           data_dir=tmp_path) is True
    assert toggle_bookmark(url, chapter_url="https://example.com/2", chapter_index=1, scroll=0.4,
                           data_dir=tmp_path) is False
    assert toggle_bookmark(url, chapter_url="https://example.com/2", chapter_index=1, scroll=0.4,
                           data_dir=tmp_path) is True
    set_position(url, chapter_url="https://example.com/3", chapter_index=2, scroll=0.1, data_dir=tmp_path)
    marks = get_bookmarks(url, data_dir=tmp_path)
    assert len(marks) == 1 and marks[0]["chapter_index"] == 1


def test_reader_fetch_waits_for_the_same_site():
    assert reader_fetch_waits(None, False, "https://a.example/1") is False
    job = {"source_url": "https://a.example/book"}
    assert reader_fetch_waits(job, True, "https://a.example/1") is True
    assert reader_fetch_waits(job, True, "https://b.example/1") is False
    assert reader_fetch_waits({}, True, "https://a.example/1") is True


class TestReadingJson:
    def test_roundtrip_and_clear(self, tmp_path):
        url = "https://example.com/book"
        set_position(
            url,
            chapter_url="https://example.com/3",
            chapter_index=2,
            scroll=0.4,
            data_dir=tmp_path,
        )
        pos = get_position(url, data_dir=tmp_path)
        assert pos is not None
        assert pos["chapter_url"] == "https://example.com/3"
        assert pos["chapter_index"] == 2
        assert abs(pos["scroll"] - 0.4) < 1e-6
        tmp = tmp_path / "reading.json.tmp"
        assert not tmp.exists()
        clear_position(url, data_dir=tmp_path)
        assert get_position(url, data_dir=tmp_path) is None

    def test_purge_clears_position(self, tmp_path):
        url = "https://example.com/book"
        set_position(url, chapter_index=4, data_dir=tmp_path)
        books = tmp_path / "books"
        books.mkdir()
        entry = LibraryEntry(source_url=url, title="Book")
        purge_novel_artifacts(entry, extra_dirs=[books], data_dir=tmp_path)
        assert get_position(url, data_dir=tmp_path) is None


def test_next_cache_prefetch_index():
    book = ReaderBook(
        source_url="https://example.com/book",
        title="T",
        kind=KIND_CACHE,
        chapters=[
            ReaderChapter(title="1", key="a", index=0, html="<p>hi</p>", url="https://x/1"),
            ReaderChapter(title="2", key="b", index=1, html="", url="https://x/2"),
        ],
    )
    assert next_cache_prefetch_index(book, 0) == 1
    assert next_cache_prefetch_index(book, 1) is None
    book.chapters[1].html = "<p>next</p>"
    assert next_cache_prefetch_index(book, 0) is None


def test_html_needs_live_translate():
    assert html_needs_live_translate("") is False
    assert html_needs_live_translate("<p>Hello there.</p>") is False
    assert html_needs_live_translate("<p>这是一段用于测试的中文正文内容</p>") is True


def _build(dest: Path, numbers) -> None:
    info = NovelInfo(title="Shifting Book", author="A", source_url="https://example.com/shift")
    chapters = [Chapter(title=f"Chapter {n}", url=f"https://example.com/shift/{n}",
                        content=f"<p>Text of chapter {n}.</p>") for n in numbers]
    EPUBBuilder().build(info, chapters, str(dest))


def _reopen(dest: Path, data_dir: Path) -> int:
    from core.reader import load_epub_chapters

    book = ReaderBook(source_url="https://example.com/shift", title="Shifting Book",
                      kind=KIND_EPUB, chapters=load_epub_chapters(dest))
    return resume_index(book, get_position("https://example.com/shift", data_dir=data_dir))


def _save_like_the_reader(dest: Path, data_dir: Path, index: int) -> None:
    from core.reader import load_epub_chapters

    ch = load_epub_chapters(dest)[index]
    set_position("https://example.com/shift", chapter_url=ch.url or ch.key,
                 chapter_index=index, scroll=0.4, data_dir=data_dir)


def test_update_that_shifts_the_chapter_list_reopens_at_the_same_chapter(tmp_path):
    dest = tmp_path / "Shifting Book.epub"
    _build(dest, [1, 2, 3, 4, 5])
    _save_like_the_reader(dest, tmp_path, 3)          # reading chapter 4
    _build(dest, [0, 1, 2, 3, 4, 5, 6, 7])            # site added a prologue and two new chapters
    assert _reopen(dest, tmp_path) == 4               # still chapter 4, now the fifth file


def test_cached_chapter_position_carries_into_the_rebuilt_epub(tmp_path):
    dest = tmp_path / "Shifting Book.epub"
    set_position("https://example.com/shift", chapter_url="https://example.com/shift/3",
                 chapter_index=0, data_dir=tmp_path)  # first in an older, shorter cached TOC
    _build(dest, [1, 2, 3])
    assert _reopen(dest, tmp_path) == 2


def test_position_saved_against_an_older_epub_keeps_its_chapter_number(tmp_path):
    dest = tmp_path / "Shifting Book.epub"
    _build(dest, [1, 2, 3, 4])
    set_position("https://example.com/shift", chapter_url="chapter_0002.xhtml",
                 chapter_index=2, data_dir=tmp_path)  # what a pre-3.1.6 reader saved
    _build(dest, [1, 2, 3, 4, 5])
    assert _reopen(dest, tmp_path) == 2


class TestEpubWindow:
    """A long EPUB must not stay whole in memory while it is read (a 512 MB Pi)."""

    @staticmethod
    def _long_book(tmp_path, count=12):
        dest = tmp_path / "books"
        dest.mkdir(parents=True, exist_ok=True)
        epub = dest / "Long.epub"
        info = NovelInfo(title="Long", author="A", source_url="https://example.com/long")
        chapters = [Chapter(title=f"Chapter {i}", url=f"https://example.com/long/{i}",
                            content=f"<p>Words of chapter {i}.</p>") for i in range(1, count + 1)]
        EPUBBuilder().build(info, chapters, str(epub))
        result = resolve_reader_book(source_url="https://example.com/long", title="Long",
                                     output_path=str(epub), output_dir=str(dest))
        return result.book

    def test_trims_epub_chapters_and_reads_them_back_from_the_file(self, tmp_path):
        book = self._long_book(tmp_path)
        assert book.kind == KIND_EPUB and book.epub_path
        from lxml import html as lxml_html

        def body(markup):
            return lxml_html.tostring(lxml_html.fromstring(sanitize_reader_html(markup)).body,
                                      encoding="unicode")

        before = {ch.index: body(ch.html) for ch in book.chapters}
        trim_chapter_window(book, 0, radius=2)
        assert {ch.index for ch in book.chapters if ch.html} == {0, 1, 2}
        far = len(book.chapters) - 1
        html = ensure_chapter_html(book, far)
        assert f"chapter {far + 1}." in html
        assert body(html) == before[far]

    def test_reads_one_chapter_from_the_zip(self, tmp_path):
        book = self._long_book(tmp_path, count=3)
        ch = book.chapters[1]
        assert "Words of chapter 2." in load_epub_chapter_html(book.epub_path, ch.key)


class TestSanitizeEpubChapters:
    def test_an_epub_chapter_with_an_xml_declaration_is_sanitized(self):
        chapter = (
            "<?xml version='1.0' encoding='utf-8'?>\n<!DOCTYPE html>\n"
            '<html xmlns="http://www.w3.org/1999/xhtml"><body>'
            '<p onclick="steal()">Hi</p><script>steal()</script>'
            '<a href="https://evil.example/x">away</a></body></html>'
        )
        out = sanitize_reader_html(chapter)
        assert "Hi" in out and "away" in out
        assert "<script" not in out and "onclick" not in out and "href" not in out

    def test_markup_that_will_not_parse_comes_back_as_escaped_text(self, monkeypatch):
        import core.reader as reader

        def refuse(_raw):
            raise ValueError("no")

        monkeypatch.setattr(reader.lxml_html, "fromstring", refuse)
        out = sanitize_reader_html('<p onclick="x()">Hello <b>there</b></p><script>x()</script>')
        assert "<script" not in out and "onclick" not in out
        assert out.startswith("<p>") and "Hello there x()" in out
