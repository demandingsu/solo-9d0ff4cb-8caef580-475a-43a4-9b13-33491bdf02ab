"""Snapshot / block-reading behaviour: short reads from long reels, concurrent
overwrites mid-read, and old databases created by the first release.
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session, sessionmaker

from app import database, models, services
from app.material_store import BLOCK_FRAMES

LEGACY_SCHEMA = """
CREATE TABLE materials (id VARCHAR(128) NOT NULL PRIMARY KEY,
    frame_count INTEGER NOT NULL, brightness_json JSON NOT NULL,
    created_at DATETIME);
CREATE TABLE edit_lists (id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
    version INTEGER NOT NULL UNIQUE, name VARCHAR(255) NOT NULL,
    note TEXT NOT NULL, created_at DATETIME);
CREATE TABLE segments (id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
    edit_list_id INTEGER NOT NULL, position INTEGER NOT NULL,
    segment_no INTEGER NOT NULL, material_id VARCHAR(128) NOT NULL,
    src_start INTEGER NOT NULL, src_end INTEGER NOT NULL,
    UNIQUE(edit_list_id, segment_no));
CREATE TABLE review_lists (id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
    edit_list_id INTEGER NOT NULL, window_size INTEGER NOT NULL,
    stride INTEGER NOT NULL, threshold FLOAT NOT NULL,
    max_allowed INTEGER NOT NULL, total_frames INTEGER NOT NULL,
    flagged_count INTEGER NOT NULL, created_at DATETIME);
CREATE TABLE review_windows (id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
    review_list_id INTEGER NOT NULL, start_frame INTEGER NOT NULL,
    end_frame INTEGER NOT NULL, window_key VARCHAR(64) NOT NULL,
    jump_count INTEGER NOT NULL, cut_jump_count INTEGER NOT NULL,
    contains_cut BOOLEAN NOT NULL, inherited BOOLEAN NOT NULL,
    UNIQUE(review_list_id, window_key));
CREATE TABLE window_jumps (id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
    window_id INTEGER NOT NULL, pair_index INTEGER NOT NULL,
    timeline_frame INTEGER NOT NULL, brightness_before FLOAT NOT NULL,
    brightness_after FLOAT NOT NULL, abs_diff FLOAT NOT NULL,
    is_cut BOOLEAN NOT NULL, cut_segment_no INTEGER,
    left_material_id VARCHAR(128), left_src_frame INTEGER,
    right_material_id VARCHAR(128), right_src_frame INTEGER);
CREATE TABLE window_reviews (id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
    window_key VARCHAR(64) NOT NULL UNIQUE, status VARCHAR(16) NOT NULL,
    note TEXT NOT NULL, created_at DATETIME, updated_at DATETIME,
    last_seen_review_list_id INTEGER);
"""


@pytest.fixture()
def db_factory(tmp_path):
    """Isolated file-backed engine + sessions (so concurrent writes are real)."""
    engine = create_engine(
        f"sqlite:///{tmp_path / 'fest.db'}",
        connect_args={"check_same_thread": False, "timeout": 5},
        future=True,
    )
    database.Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    try:
        yield engine, factory
    finally:
        engine.dispose()


@pytest.fixture()
def client(tmp_path):
    db_path = os.path.join(tmp_path, "test.db")
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
        poolclass=__import__("sqlalchemy.pool", fromlist=["StaticPool"]).StaticPool,
        future=True,
    )
    TestingSessionLocal = sessionmaker(
        bind=engine, autoflush=False, expire_on_commit=False
    )

    from app.database import Base, get_db
    from app.main import app

    Base.metadata.create_all(bind=engine)

    def _override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()
    engine.dispose()


def _make_material(db: Session, material_id: str, brightness: list[float]):
    from app.material_store import write_upload

    upload, _ = write_upload(db, material_id, brightness)
    db.commit()
    return upload


def _windows(db: Session, rl: models.ReviewList) -> list[models.ReviewWindow]:
    return list(
        db.scalars(
            select(models.ReviewWindow)
            .where(models.ReviewWindow.review_list_id == rl.id)
            .order_by(models.ReviewWindow.start_frame)
        ).all()
    )


def _jumps(db: Session, window: models.ReviewWindow) -> list[models.WindowJump]:
    return list(
        db.scalars(
            select(models.WindowJump)
            .where(models.WindowJump.window_id == window.id)
            .order_by(models.WindowJump.pair_index)
        ).all()
    )


def _pairs_by_timeline_frame(
    db: Session, rl: models.ReviewList
) -> dict[int, models.WindowJump]:
    """All persisted jumps of a list, keyed by their timeline pair frame."""
    windows = _windows(db, rl)
    return {
        jump.timeline_frame: jump
        for window in windows
        for jump in _jumps(db, window)
    }


def _make_edit_list(db: Session, segments: list[dict]) -> models.EditList:
    version = (db.scalar(select(func.max(models.EditList.version))) or 0) + 1
    el = models.EditList(version=version, name="t", note="")
    db.add(el)
    db.flush()
    for position, seg in enumerate(segments):
        db.add(
            models.Segment(
                edit_list_id=el.id,
                position=position,
                segment_no=seg["segment_no"],
                material_id=seg["material_id"],
                src_start=seg["src_start"],
                src_end=seg["src_end"],
            )
        )
    db.flush()
    return el


def test_long_reel_short_read_touches_only_needed_blocks(db_factory):
    """A short excerpt near the end of a long reel reads only its own blocks."""
    engine, factory = db_factory
    long_frames = 3000
    brightness = [50.0] * long_frames
    brightness[2500] = 90.0  # spike inside the 31-frame excerpt

    with factory() as db:
        long_upload = _make_material(db, "reel_long", brightness)
        short = [50.0] * 20
        short[0] = 90.0  # makes the cut onto the short reel an over-threshold jump
        short_upload = _make_material(db, "reel_short", short)

        statements: list[str] = []

        @event.listens_for(engine, "before_cursor_execute")
        def _capture(conn, cursor, statement, params, context, executemany):
            statements.append(statement)

        # Two segments -> a real cut at timeline pair 30 (the long reel
        # contributes 31 frames 2490..2520, then the short reel starts).
        # The rest of the long reel's 3000 frames are never selected.
        el = _make_edit_list(
            db,
            [
                {"segment_no": 1, "material_id": "reel_long", "src_start": 2490, "src_end": 2520},
                {"segment_no": 2, "material_id": "reel_short", "src_start": 0, "src_end": 19},
            ],
        )
        db.commit()
        rl = services.compute_review_list(db, el, n=6, d=20.0, k=0)
        db.commit()

        block_reads = [
            s
            for s in statements
            if "material_blocks" in s and "SELECT" in s.upper()
        ]
        # One block query per distinct reel: the long reel contributes only
        # the blocks intersecting 2490..2520 (block 9), the short reel block 0.
        assert len(block_reads) == 2
        assert all("material_blocks.block_index IN" in s for s in block_reads)
        # No whole-reel brightness_json selection happened.
        assert not any(
            "brightness_json" in s and "SELECT" in s.upper() for s in statements
        )
        assert rl.total_frames == 51

        # Only windows containing the cut at timeline 30 are listed (K=0):
        # the excerpt's own spike at timeline 10 has no cut and is not flagged.
        # Pair 30 (cut, 50->90) sits in windows 26..30.
        starts = [w.start_frame for w in _windows(db, rl)]
        assert starts == [26, 27, 28, 29, 30]
        cut_window = next(w for w in _windows(db, rl) if w.start_frame == 30)
        cut_jumps = [j for j in _jumps(db, cut_window) if j.is_cut]
        assert cut_jumps[0].left_src_frame == 2520
        assert cut_jumps[0].right_src_frame == 0

    # The long reel is stored as 12 blocks, but the short read touched one.
    assert (long_frames + BLOCK_FRAMES - 1) // BLOCK_FRAMES == 12
    assert long_upload.id != short_upload.id


def test_concurrent_overwrite_mid_read_uses_single_upload(db_factory):
    engine, factory = db_factory
    old = [50.0] * 40
    old[0] = 90.0
    new = [50.0] * 40
    new[0] = 10.0  # same length, different brightness: overwrite during read

    with factory() as compute_db, factory() as writer_db:
        _make_material(compute_db, "reel_A", old)
        el = _make_edit_list(
            compute_db,
            [
                {"segment_no": 1, "material_id": "reel_A", "src_start": 0, "src_end": 19},
                {"segment_no": 2, "material_id": "reel_A", "src_start": 0, "src_end": 19},
            ],
        )
        compute_db.commit()

        # Intercept the first brightness-block read and, before returning it,
        # commit an overwrite of the same material from another session.
        fired = {"count": 0}

        @event.listens_for(engine, "before_cursor_execute")
        def _intercept(conn, cursor, statement, params, context, executemany):
            if (
                "material_blocks" in statement
                and "SELECT" in statement.upper()
                and fired["count"] == 0
            ):
                fired["count"] = 1
                from app.material_store import write_upload

                writer_db.commit()  # release any implicit tx first
                new_upload, _ = write_upload(writer_db, "reel_A", new)
                writer_db.commit()
                # Sanity: the current pointer now names the new upload.
                assert writer_db.get(models.Material, "reel_A").current_upload_id == new_upload.id

        rl = services.compute_review_list(compute_db, el, n=6, d=20.0, k=1)
        compute_db.commit()

        # The scan used the pinned (old) upload.
        assert rl.total_frames == 40
        assert fired["count"] == 1
        pairs = _pairs_by_timeline_frame(compute_db, rl)
        # Pinned old data: the cut A19 -> A0 reads 50 -> 90.
        assert pairs[19].brightness_after == 90.0
        assert pairs[19].abs_diff == 40.0
        # The overwrite (10 at frame 0) was committed before block 0 was read,
        # yet never leaked into this scan.
        assert all(p.brightness_before != 10.0 for p in pairs.values())

        # A fresh computation after the overwrite sees the new data.
        fresh_rl = services.compute_review_list(compute_db, el, n=6, d=20.0, k=1)
        compute_db.commit()
        fresh_pairs = _pairs_by_timeline_frame(compute_db, fresh_rl)
        assert fresh_pairs[19].brightness_after == 10.0
        assert fresh_pairs[19].abs_diff == 40.0


def test_out_of_range_read_rolls_back_and_keeps_history(db_factory):
    engine, factory = db_factory
    with factory() as db:
        _make_material(db, "reel_A", [50.0] * 40)
        el = _make_edit_list(
            db,
            [
                {"segment_no": 1, "material_id": "reel_A", "src_start": 0, "src_end": 19},
                {"segment_no": 2, "material_id": "reel_A", "src_start": 20, "src_end": 39},
            ],
        )
        db.commit()
        first = services.compute_review_list(db, el, n=6, d=20.0, k=1)
        db.commit()
        first_id = first.id
        prior_review = models.WindowReview(window_key="pre-existing", status="submitted")
        db.add(prior_review)
        db.commit()

        # The edit list still says 0..39, but a shorter overwrite lands after
        # the edit list was accepted (e.g. an old edit list reused).
        _make_material(db, "reel_A", [50.0] * 20)

        before = {
            "lists": db.scalar(select(models.ReviewList.id).where(models.ReviewList.id == first_id)),
            "reviews": db.scalar(select(models.WindowReview.status).where(models.WindowReview.id == prior_review.id)),
        }
        assert before == {"lists": first_id, "reviews": "submitted"}

        stray = models.ReviewList(
            edit_list_id=el.id,
            window_size=6,
            stride=1,
            threshold=20.0,
            max_allowed=1,
            total_frames=1,
            flagged_count=0,
        )
        db.add(stray)
        db.flush()
        with pytest.raises(services.EditError):
            services.compute_review_list(db, el, n=6, d=20.0, k=1)
        db.rollback()

        # The previous list and the review ledger are untouched; no partial
        # new list / window rows survive the failed computation.
        assert db.get(models.ReviewList, first_id) is not None
        assert db.get(models.WindowReview, prior_review.id).status == "submitted"
        list_ids = db.scalars(select(models.ReviewList.id)).all()
        assert sorted(list_ids) == sorted([first_id])
        assert db.scalar(select(models.WindowReview.status).where(
            models.WindowReview.window_key == "pre-existing")) == "submitted"


def test_legacy_database_backfills_and_stays_usable():
    path = tempfile.mktemp(suffix=".db")
    values = [50.0] * 40
    values[0] = 90.0
    conn = sqlite3.connect(path)
    conn.executescript(LEGACY_SCHEMA)
    conn.execute(
        "INSERT INTO materials VALUES ('reel_A', 40, ?, '2026-01-01')",
        (json.dumps(values),),
    )
    conn.commit()
    conn.close()

    engine = create_engine(f"sqlite:///{path}", future=True)

    # Run the real startup path against the legacy file.
    database.init_db(target_engine=engine, db_path=path)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    with factory() as db:
        material = db.get(models.Material, "reel_A")
        assert material.frame_count == 40
        assert material.current_upload_id is not None
        upload = db.get(models.MaterialUpload, material.current_upload_id)
        assert upload.frame_count == 40
        assert upload.revision == 1
        assert len(upload.blocks) == 1

        # The legacy 90.0 spike at source frame 0 is preserved through the
        # backfilled blocks and drives the cut jump A39(50) -> A0(90).
        el = _make_edit_list(
            db,
            [
                {"segment_no": 1, "material_id": "reel_A", "src_start": 0, "src_end": 39},
                {"segment_no": 2, "material_id": "reel_A", "src_start": 0, "src_end": 9},
            ],
        )
        db.commit()
        rl = services.compute_review_list(db, el, n=6, d=20.0, k=1)
        db.commit()
        assert rl.total_frames == 50
        pairs = _pairs_by_timeline_frame(db, rl)
        assert pairs[39].brightness_before == 50.0
        assert pairs[39].brightness_after == 90.0
        assert pairs[39].is_cut is True

        # The old file accepts a brand-new reel too (legacy brightness_json is
        # NOT NULL there, so the insert must satisfy it without a whole array).
        from app.material_store import write_upload

        upload, _ = write_upload(db, "reel_new", [50.0] * 12)
        db.commit()
        assert upload.revision == 1
        assert upload.frame_count == 12
        assert db.get(models.Material, "reel_new").brightness_json == []
    engine.dispose()


def test_edit_list_acceptance_reads_only_frame_counts(db_factory):
    """Accepting an edit list checks ranges against frame counts only."""
    engine, factory = db_factory
    with factory() as db:
        _make_material(db, "reel_A", [50.0] * 3000)

        statements: list[str] = []

        @event.listens_for(engine, "before_cursor_execute")
        def _capture(conn, cursor, statement, params, context, executemany):
            statements.append(statement)

        el = _make_edit_list(
            db,
            [{"segment_no": 1, "material_id": "reel_A", "src_start": 2900, "src_end": 2999}],
        )
        db.commit()
        services.build_timeline(db, el)  # same call the POST /edit-lists makes

        assert not any("material_blocks" in s for s in statements)
        assert not any("brightness_json" in s for s in statements)
        frame_count_queries = [
            s for s in statements
            if "material_uploads.frame_count" in s and "SELECT" in s.upper()
        ]
        assert len(frame_count_queries) == 1

        # Range past the count is rejected without any brightness read.
        bad = _make_edit_list(
            db,
            [{"segment_no": 1, "material_id": "reel_A", "src_start": 0, "src_end": 3000}],
        )
        db.commit()
        with pytest.raises(services.EditError):
            services.build_timeline(db, bad)
        assert not any("material_blocks" in s for s in statements)


def test_repeated_segment_reuses_same_blocks(db_factory):
    """The same reel pulled twice reuses cached blocks: one block query."""
    engine, factory = db_factory
    with factory() as db:
        _make_material(db, "reel_A", [50.0] * 3000)

        statements: list[str] = []

        @event.listens_for(engine, "before_cursor_execute")
        def _capture(conn, cursor, statement, params, context, executemany):
            statements.append(statement)

        el = _make_edit_list(
            db,
            [
                {"segment_no": 1, "material_id": "reel_A", "src_start": 2700, "src_end": 2799},
                {"segment_no": 2, "material_id": "reel_A", "src_start": 2700, "src_end": 2799},
            ],
        )
        db.commit()
        services.compute_review_list(db, el, n=6, d=20.0, k=1)
        db.commit()

        block_reads = [
            s for s in statements
            if "material_blocks" in s and "SELECT" in s.upper()
        ]
        assert len(block_reads) == 1
        # 2700..2799 falls inside block 10 (2560..2815); block 11 is not read.
        assert "material_blocks.block_index IN" in block_reads[0]


def test_overwrite_to_shorter_during_read_trips_bound(db_factory):
    """An overwrite committed *during* the read cannot shrink the pinned data.

    The pinned upload keeps its own frame count and blocks, so a same-name
    reel shrinking from 40 to 10 frames mid-read still yields the full 40-frame
    result; only an edit list that was *already* out of range relative to the
    pinned upload is refused.
    """
    engine, factory = db_factory
    with factory() as compute_db, factory() as writer_db:
        _make_material(compute_db, "reel_A", [50.0] * 40)
        el = _make_edit_list(
            compute_db,
            [
                {"segment_no": 1, "material_id": "reel_A", "src_start": 0, "src_end": 19},
                {"segment_no": 2, "material_id": "reel_A", "src_start": 20, "src_end": 39},
            ],
        )
        compute_db.commit()

        fired = {"count": 0}

        @event.listens_for(engine, "before_cursor_execute")
        def _intercept(conn, cursor, statement, params, context, executemany):
            if (
                "material_blocks" in statement
                and "SELECT" in statement.upper()
                and fired["count"] == 0
            ):
                fired["count"] = 1
                from app.material_store import write_upload

                writer_db.commit()
                write_upload(writer_db, "reel_A", [50.0] * 10)
                writer_db.commit()

        rl = services.compute_review_list(compute_db, el, n=6, d=20.0, k=1)
        compute_db.commit()
        assert fired["count"] == 1
        assert rl.total_frames == 40  # pinned upload, not the shrunk one

        # The edit list is still valid against the *new* current upload?  No:
        # 0..39 exceeds 10 frames, so a later computation is refused cleanly.
        with pytest.raises(services.EditError, match="超出本次计算固定上传"):
            services.compute_review_list(compute_db, el, n=6, d=20.0, k=1)
        compute_db.rollback()
        assert compute_db.get(models.ReviewList, rl.id) is not None


def test_http_overwrite_and_out_of_range_keep_history(client):
    """API level: overwrite -> next computation uses new data; too-short
    overwrite after edit-list acceptance -> 422 with old list + ledger kept."""
    frames = [50.0] * 40
    frames[0] = 90.0
    assert client.post(
        "/materials", json={"material_id": "reel_A", "brightness": frames}
    ).status_code == 201

    edl = client.post(
        "/edit-lists",
        json={
            "segments": [
                {"segment_no": 1, "material_id": "reel_A", "src_start": 0, "src_end": 39},
                {"segment_no": 2, "material_id": "reel_A", "src_start": 0, "src_end": 9},
            ]
        },
    ).json()

    first = client.post(
        "/review-lists",
        json={"edit_list_id": edl["id"], "n": 6, "d": 20.0, "k": 1},
    )
    assert first.status_code == 201
    first_list = first.json()
    assert first_list["total_frames"] == 50
    first_cut = next(
        j
        for w in first_list["windows"]
        for j in w["jumps"]
        if j["is_cut"]
    )
    assert first_cut["brightness_after"] == 90.0

    key = first_list["windows"][0]["window_key"]
    assert client.post(
        "/reviews", json={"window_key": key, "note": "已看"}
    ).status_code == 200

    # Same-length overwrite -> next computation reads the new brightness.
    frames2 = [50.0] * 40
    frames2[0] = 10.0
    assert client.post(
        "/materials", json={"material_id": "reel_A", "brightness": frames2}
    ).status_code == 201
    second = client.post(
        "/review-lists",
        json={"edit_list_id": edl["id"], "n": 6, "d": 20.0, "k": 1},
    )
    assert second.status_code == 201
    second_list = second.json()
    cut2 = next(
        j
        for w in second_list["windows"]
        for j in w["jumps"]
        if j["is_cut"]
    )
    assert cut2["brightness_after"] == 10.0

    # Both lists remain queryable and the ledger still has the submission.
    assert client.get(f"/review-lists/{first_list['id']}").status_code == 200
    ledger = {r["window_key"]: r for r in client.get("/reviews").json()}
    assert ledger[key]["status"] == "submitted"

    # A shorter overwrite makes the accepted edit list out of range.  The
    # computation is refused (422) and previous lists / ledger are untouched.
    assert client.post(
        "/materials", json={"material_id": "reel_A", "brightness": [50.0] * 20}
    ).status_code == 201
    bad = client.post(
        "/review-lists",
        json={"edit_list_id": edl["id"], "n": 6, "d": 20.0, "k": 1},
    )
    assert bad.status_code == 422
    assert "超出本次计算固定上传" in bad.json()["detail"]
    summaries = client.get("/review-lists").json()
    assert [s["id"] for s in summaries] == [first_list["id"], second_list["id"]]
    assert client.get(f"/review-lists/{second_list['id']}").status_code == 200
    ledger = {r["window_key"]: r for r in client.get("/reviews").json()}
    assert ledger[key]["status"] == "submitted"


def test_docs_and_openapi(client):
    assert client.get("/docs").status_code == 200
    schema = client.get("/openapi.json").json()
    for path in ("/materials", "/edit-lists", "/review-lists", "/reviews"):
        assert path in schema["paths"]


def test_upload_response_and_reupload_revision(client):
    vals = [50.0] * 40
    vals[0] = 90.0
    r = client.post("/materials", json={"material_id": "reel_A", "brightness": vals})
    assert r.status_code == 201
    body = r.json()
    assert set(body) == {"material_id", "frame_count", "created_at"}
    assert body["material_id"] == "reel_A"
    assert body["frame_count"] == 40

    shorter = [50.0] * 10
    shorter[0] = 90.0
    r = client.post("/materials", json={"material_id": "reel_A", "brightness": shorter})
    assert r.status_code == 201
    assert r.json()["frame_count"] == 10

    r = client.post("/materials", json={"material_id": "reel_A", "brightness": []})
    assert r.status_code == 422
