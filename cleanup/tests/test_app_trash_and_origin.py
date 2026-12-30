"""Trash button, cluster merges, worker controls, and the cross-site write guard."""
from __future__ import annotations

import re
import sqlite3
import subprocess

import pytest

from cleanup.lib import scoreboard
from cleanup.lib.paths import get_paths as real_get_paths
from cleanup.tests.test_app_smoke import library_and_client  # noqa: F401

NOW = "2026-05-27T00:00:00Z"


@pytest.fixture
def trash_env(library_and_client, monkeypatch, tmp_path):  # noqa: F811
    """Library + client with calibredb faked out. `removed` collects the ids."""
    import cleanup.app as app_mod

    lib, client = library_and_client
    removed: list[int] = []

    class FakeDB:
        fail = False

        def __init__(self, *a, **kw):
            pass

        def remove(self, ids):
            if FakeDB.fail:
                raise subprocess.CalledProcessError(1, "calibredb")
            removed.extend(ids)

    monkeypatch.setattr(app_mod, "CalibreDB", FakeDB)
    monkeypatch.setattr(
        app_mod, "get_paths", lambda p: real_get_paths(p, cleanup_root=tmp_path / "out")
    )
    (lib / "A. Author" / "Test (1)" / "book.epub").write_bytes(b"x")
    with scoreboard.connect(lib / "scoreboard.db") as conn:
        conn.execute("UPDATE book SET status = 'junk_candidate' WHERE book_id = 1")
    return lib, client, FakeDB, removed


def _make_cluster(lib, member_ids):
    with scoreboard.connect(lib / "scoreboard.db") as conn:
        for bid in member_ids:
            if not scoreboard.get_book(conn, bid):
                scoreboard.merge_book_evidence(conn, bid, {"embedded": {"title": "Twin"}}, NOW)
        cur = conn.execute(
            "INSERT INTO cluster (signature, relationship, ai_confidence, ai_agreed, "
            "decision, created_at, updated_at) VALUES ('s', 'identical', 0.9, 1, 'pending', ?, ?)",
            (NOW, NOW),
        )
        cid = cur.lastrowid
        for bid in member_ids:
            conn.execute(
                "INSERT INTO cluster_member (cluster_id, book_id) VALUES (?, ?)", (cid, bid)
            )
    return cid


def test_every_page_script_exists(library_and_client):  # noqa: F811
    _, client = library_and_client
    html = client.get("/").text
    srcs = re.findall(r'<script src="([^"]+)"', html)
    assert srcs
    for src in srcs:
        assert client.get(src).status_code == 200
    assert "hx-" not in html


def test_trash_moves_files_and_leaves_the_queue(trash_env):
    lib, client, _, removed = trash_env
    assert 'data-book-id="1"' in client.get("/trash").text

    resp = client.post("/api/book/1/trash")

    assert resp.status_code == 200, resp.text
    assert removed == [1]
    assert not (lib / "A. Author" / "Test (1)").exists()
    assert list((lib / ".cleanup-trash").glob("*/book.epub"))
    assert 'data-book-id="1"' not in client.get("/trash").text


def test_trash_restores_files_when_calibre_refuses(trash_env):
    lib, client, db, _ = trash_env
    db.fail = True

    resp = client.post("/api/book/1/trash")

    assert resp.status_code == 500
    assert (lib / "A. Author" / "Test (1)" / "book.epub").exists()
    assert 'data-book-id="1"' in client.get("/trash").text


def test_trashed_book_leaves_its_cluster(trash_env):
    lib, client, _, _ = trash_env
    cid = _make_cluster(lib, [1, 2])
    page = client.get(f"/cluster/{cid}").text
    assert 'data-book-id="1"' in page
    # Inside the cluster <form>, a default-type button would submit it.
    assert '<button type="button" class="btn-trash"' in page

    client.post("/api/book/1/trash")

    page = client.get(f"/cluster/{cid}").text
    assert 'data-book-id="1"' not in page
    assert 'data-book-id="2"' in page
    resp = client.post(f"/api/cluster/{cid}/decision", json={"action": "merge", "winner_id": 2})
    assert resp.status_code == 400


# ----- merging a cluster: winner 1, losers 2 and 3 -----

@pytest.fixture
def merge_env(trash_env, monkeypatch):
    """Three-book cluster and a fake calibredb that edits metadata.db."""
    import cleanup.app as app_mod

    lib, client, _, _ = trash_env
    with sqlite3.connect(lib / "metadata.db") as conn:
        conn.execute("INSERT INTO data VALUES (1, 'EPUB')")
        for bid in (2, 3):
            path = f"A. Author/Twin ({bid})"
            conn.execute(
                "INSERT INTO books (id, title, path, has_cover) VALUES (?, 'Twin', ?, 0)",
                (bid, path),
            )
            (lib / path).mkdir()
            (lib / path / "book.pdf").write_bytes(b"x")

    class FakeDB:
        added: list[tuple[int, str]] = []
        add_fails = False
        remove_fails_after: int | None = None  # number of books removed first

        def __init__(self, *a, **kw):
            pass

        def add_format(self, book_id, f, replace=True):
            if FakeDB.add_fails:
                raise subprocess.CalledProcessError(1, "calibredb", stderr="bad format")
            FakeDB.added.append((book_id, f.name))

        def remove(self, ids):
            limit = FakeDB.remove_fails_after
            with sqlite3.connect(lib / "metadata.db") as conn:
                for bid in ids[:limit]:
                    conn.execute("DELETE FROM books WHERE id = ?", (bid,))
            if limit is not None:
                raise subprocess.CalledProcessError(1, "calibredb", stderr="library is locked")

    monkeypatch.setattr(app_mod, "CalibreDB", FakeDB)
    cid = _make_cluster(lib, [1, 2, 3])

    def merge():
        return client.post(
            f"/api/cluster/{cid}/decision", json={"action": "merge", "winner_id": 1}
        )

    def decision():
        with scoreboard.connect(lib / "scoreboard.db") as conn:
            return conn.execute(
                "SELECT decision FROM cluster WHERE cluster_id = ?", (cid,)
            ).fetchone()["decision"]

    return lib, FakeDB, merge, decision


def _files(lib, bid):
    return (lib / f"A. Author/Twin ({bid})" / "book.pdf").exists()


def test_merge_success(merge_env):
    lib, db, merge, decision = merge_env
    resp = merge()
    assert resp.status_code == 200, resp.text
    assert decision() == "accepted"
    assert db.added == [(1, "book.pdf")]
    assert not _files(lib, 2) and not _files(lib, 3)
    assert len(list((lib / ".cleanup-trash").glob("*/book.pdf"))) == 2


def test_merge_restores_everything_when_remove_fails(merge_env):
    lib, db, merge, decision = merge_env
    db.remove_fails_after = 0
    resp = merge()
    assert resp.status_code == 500
    assert "library is locked" in resp.json()["detail"]
    assert decision() == "pending"
    assert _files(lib, 2) and _files(lib, 3)


def test_merge_retry_works_after_a_failure(merge_env):
    lib, db, merge, decision = merge_env
    db.remove_fails_after = 0
    assert merge().status_code == 500
    db.remove_fails_after = None
    assert merge().status_code == 200
    assert decision() == "accepted"


def test_merge_partial_remove_restores_only_surviving_books(merge_env):
    lib, db, merge, decision = merge_env
    db.remove_fails_after = 1
    assert merge().status_code == 500
    assert decision() == "pending"
    assert not _files(lib, 2)  # Calibre dropped it; files stay in the trash
    assert _files(lib, 3)
    assert len(list((lib / ".cleanup-trash").glob("*/book.pdf"))) == 1


def test_merge_stops_before_touching_files_when_add_format_fails(merge_env):
    lib, db, merge, decision = merge_env
    db.add_fails = True
    resp = merge()
    assert resp.status_code == 500
    assert "bad format" in resp.json()["detail"]
    assert decision() == "pending"
    assert _files(lib, 2) and _files(lib, 3)


def test_merge_never_removes_a_book_it_could_not_trash(merge_env, monkeypatch):
    import cleanup.app as app_mod

    lib, _, merge, decision = merge_env
    real = app_mod.Trash.move_book_dir

    def flaky(self, src, book_id, *a, **kw):
        if book_id == 3:
            raise OSError("disk full")
        return real(self, src, book_id, *a, **kw)

    monkeypatch.setattr(app_mod.Trash, "move_book_dir", flaky)
    assert merge().status_code == 500
    assert decision() == "pending"
    assert _files(lib, 2) and _files(lib, 3)
    with sqlite3.connect(lib / "metadata.db") as conn:
        assert conn.execute("SELECT COUNT(*) FROM books").fetchone()[0] == 3


# ----- cross-site guard -----

@pytest.mark.parametrize("headers", [
    {"Sec-Fetch-Site": "cross-site"},
    {"Sec-Fetch-Site": "same-site"},
    {"Origin": "https://evil.example"},
    {"Origin": "null"},
])
def test_cross_site_writes_are_blocked(trash_env, headers):
    lib, client, _, removed = trash_env
    resp = client.post("/api/book/1/trash", headers=headers)
    assert resp.status_code == 403
    assert removed == []
    assert (lib / "A. Author" / "Test (1)").exists()


@pytest.mark.parametrize("headers", [
    {},
    {"Sec-Fetch-Site": "same-origin", "Origin": "http://testserver"},
    {"Origin": "http://testserver"},
])
def test_same_origin_and_scripted_writes_are_allowed(trash_env, headers):
    _, client, _, removed = trash_env
    assert client.post("/api/book/1/trash", headers=headers).status_code == 200
    assert removed == [1]


def test_cross_site_reads_still_work(library_and_client):  # noqa: F811
    _, client = library_and_client
    assert client.get("/", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 200
