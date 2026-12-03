import json

import pytest
import requests

import built
import chunk
import index
import ingest

BODY = "*** START OF THE PROJECT GUTENBERG EBOOK X ***\n" + "word " * 500 + "\n*** END OF THE PROJECT GUTENBERG EBOOK X ***\n"


@pytest.fixture
def tree(tmp_path, monkeypatch):
    raw = tmp_path / "data" / "raw"
    raw.mkdir(parents=True)
    books = tmp_path / "dist" / "books"
    books.mkdir(parents=True)
    monkeypatch.setattr(ingest, "ROOT", tmp_path)
    monkeypatch.setattr(ingest, "RAW_DIR", raw)
    monkeypatch.setattr(built, "DIST_BOOKS", books)
    monkeypatch.setattr(index, "DIST_DIR", tmp_path / "dist")
    monkeypatch.setattr(index, "BOOKS_DIR", books)
    monkeypatch.setattr(index, "CATALOG_OUT", tmp_path / "dist" / "catalog.json")
    monkeypatch.setattr(index, "STATS_OUT", tmp_path / "dist" / "index-stats.json")
    monkeypatch.setattr(ingest, "fetch_metadata_rdf", lambda book_id: {})
    monkeypatch.setattr(ingest, "download_text", lambda book_id: BODY)
    return tmp_path


def write_built(tree, book_id, map_version="v1", **fields):
    out = tree / "dist" / "books" / str(book_id)
    out.mkdir(parents=True)
    meta = {"id": book_id, "map_version": map_version, **fields}
    (out / "meta.json").write_text(json.dumps(meta))
    return out / "meta.json"


def forbidden(*args, **kwargs):
    raise requests.HTTPError("403 Client Error: Forbidden")


def test_top_ids_fall_back_to_catalog_order(monkeypatch):
    monkeypatch.setattr(ingest.SESSION, "get", forbidden)
    catalog = {"books": {"84": {}, "1342": {}, "11": {}}}
    assert ingest.fetch_top_ids(2, catalog) == [84, 1342]


def test_short_gutendex_listing_is_topped_up_from_the_catalog(monkeypatch):
    class Page:
        def raise_for_status(self):
            pass

        def json(self):
            return {"results": [{"id": 1342}, {"id": 11}], "next": "https://gutendex.com/books/?page=2"}

    pages = iter([Page()])

    def get(url, timeout):
        try:
            return next(pages)
        except StopIteration:
            raise requests.ConnectionError("read timed out")

    monkeypatch.setattr(ingest.SESSION, "get", get)
    monkeypatch.setattr(ingest.time, "sleep", lambda seconds: None)
    catalog = {"books": {"84": {}, "1342": {}, "2701": {}, "98": {}}}
    assert ingest.fetch_top_ids(4, catalog) == [1342, 11, 84, 2701]


def test_untitled_built_books_are_listed_for_a_metadata_refresh(tree):
    write_built(tree, 105)
    write_built(tree, 84)
    catalog = {"books": {"105": {"id": 105}, "84": {"id": 84, "title": "Frankenstein"}, "36": {"id": 36}}}
    assert ingest.untitled_built_ids(catalog) == [105]


def test_untitled_built_books_go_first_and_only_once(tree, monkeypatch):
    write_built(tree, 105)
    write_built(tree, 11)
    catalog_path = tree / "data" / "gutenberg-catalog.json"
    catalog_path.write_text(json.dumps({"books": {"84": {"id": 84, "title": "Frankenstein"}, "11": {"id": 11}, "105": {"id": 105}}}))
    monkeypatch.setattr(ingest, "CATALOG_PATH", catalog_path)
    monkeypatch.setattr(built, "MAP_PATH", tree / "antonym-map.json")
    monkeypatch.setattr(ingest, "fetch_top_ids", lambda limit, catalog: [84, 11])
    monkeypatch.setattr(ingest.time, "sleep", lambda seconds: None)
    visited = []
    monkeypatch.setattr(ingest, "ingest_book", lambda book_id, *args, **kwargs: visited.append(book_id))
    monkeypatch.setattr("sys.argv", ["ingest.py"])
    ingest.main()
    assert visited == [11, 105, 84]


def test_top_ids_exit_when_no_source_has_titles(monkeypatch):
    monkeypatch.setattr(ingest.SESSION, "get", forbidden)
    with pytest.raises(SystemExit):
        ingest.fetch_top_ids(500, {"books": {}})


def test_failed_download_raises_and_leaves_catalog_alone(tree, monkeypatch):
    monkeypatch.setattr(ingest, "download_text", lambda book_id: None)
    catalog = {"books": {"84": {"id": 84, "title": "Frankenstein"}}}
    with pytest.raises(ingest.DownloadError):
        ingest.ingest_book(84, catalog, "v1")
    assert catalog["books"]["84"] == {"id": 84, "title": "Frankenstein"}


def test_built_book_is_not_downloaded_again(tree, monkeypatch):
    write_built(tree, 84)
    monkeypatch.setattr(ingest, "download_text", lambda book_id: pytest.fail("downloaded"))
    catalog = {"books": {"84": {"id": 84, "title": "Frankenstein"}}}
    assert ingest.ingest_book(84, catalog, "v1") is False


def test_book_built_with_another_map_is_downloaded(tree):
    write_built(tree, 84, map_version="old")
    catalog = {"books": {"84": {"id": 84, "title": "Frankenstein"}}}
    assert ingest.ingest_book(84, catalog, "v1") is True
    assert (tree / "data" / "raw" / "84_stripped.txt").exists()


def test_unreachable_metadata_keeps_the_stored_title(tree):
    catalog = {"books": {"84": {"id": 84, "title": "Frankenstein", "author": "Shelley"}}}
    assert ingest.ingest_book(84, catalog, "v1") is True
    assert catalog["books"]["84"]["title"] == "Frankenstein"
    assert catalog["books"]["84"]["author"] == "Shelley"


def test_missing_title_is_refetched_for_a_built_book(tree, monkeypatch):
    write_built(tree, 84)
    monkeypatch.setattr(ingest, "fetch_metadata_rdf", lambda book_id: {"id": 84, "title": "Frankenstein"})
    catalog = {"books": {"84": {"id": 84}}}
    assert ingest.ingest_book(84, catalog, "v1") is True
    assert catalog["books"]["84"]["title"] == "Frankenstein"


def test_built_book_missing_from_the_catalog_is_left_out(tree, monkeypatch):
    write_built(tree, 84)
    monkeypatch.setattr(ingest, "fetch_metadata_rdf", lambda book_id: {"id": 84, "title": "Frankenstein"})
    catalog = {"books": {}}
    assert ingest.ingest_book(84, catalog, "v1") is False
    assert catalog["books"] == {}


def test_time_budget_defers_the_remaining_books(tree, monkeypatch, capsys):
    catalog_path = tree / "data" / "gutenberg-catalog.json"
    catalog_path.write_text(json.dumps({"books": {}}))
    monkeypatch.setattr(ingest, "CATALOG_PATH", catalog_path)
    monkeypatch.setattr(built, "MAP_PATH", tree / "antonym-map.json")
    clock = iter([0.0, 30.0, 90.0, 90.0, 90.0])
    monkeypatch.setattr(ingest.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(ingest.time, "sleep", lambda seconds: None)
    monkeypatch.setattr("sys.argv", ["ingest.py", "--ids", "84", "1342", "11", "--time-budget", "1"])
    ingest.main()
    assert "Changed: 1  Skipped: 0  Failed: 0  Deferred: 2" in capsys.readouterr().out
    assert list(json.loads(catalog_path.read_text())["books"]) == ["84"]


def test_recovered_metadata_is_kept_for_a_non_english_book(tree, monkeypatch):
    write_built(tree, 105)
    monkeypatch.setattr(ingest, "fetch_metadata_rdf", lambda book_id: {"id": 105, "title": "Candide", "language": "fr"})
    catalog = {"books": {"105": {"id": 105}}}
    assert ingest.ingest_book(105, catalog, "v1") is True
    assert ingest.untitled_built_ids(catalog) == []


def test_chunk_carries_a_recovered_title_into_a_built_book(tree):
    meta_path = write_built(tree, 84, title="Book 84", author="Unknown")
    chunk.refresh_metadata(meta_path, {"id": 84, "title": "Frankenstein", "author": "Shelley"})
    book_meta = json.loads(meta_path.read_text())
    assert (book_meta["title"], book_meta["author"]) == ("Frankenstein", "Shelley")


def test_chunk_leaves_a_corrupt_built_book_for_the_rebuild(tree):
    meta_path = write_built(tree, 84)
    meta_path.write_text("{")
    chunk.refresh_metadata(meta_path, {"id": 84, "title": "Frankenstein"})
    assert built.is_built(84, "v1") is False


def test_index_refuses_to_publish_fewer_books_than_before(tree, monkeypatch):
    write_built(tree, 84, title="Frankenstein")
    monkeypatch.setattr("sys.argv", ["index.py", "--min-books", "2"])
    with pytest.raises(SystemExit) as exc:
        index.main()
    assert exc.value.code not in (0, None)
    assert not (tree / "dist" / "catalog.json").exists()


def test_index_publishes_when_the_count_holds(tree, monkeypatch):
    write_built(tree, 84, title="Frankenstein")
    monkeypatch.setattr("sys.argv", ["index.py", "--min-books", "1"])
    index.main()
    assert [e["id"] for e in json.loads((tree / "dist" / "catalog.json").read_text())] == [84]


def test_map_version_follows_content_not_mtime(tmp_path, monkeypatch):
    map_path = tmp_path / "antonym-map.json"
    map_path.write_text('{"hot": "cold"}')
    monkeypatch.setattr(built, "MAP_PATH", map_path)
    first = built.get_map_version()
    map_path.touch()
    assert built.get_map_version() == first
    map_path.write_text('{"hot": "warm"}')
    assert built.get_map_version() != first
