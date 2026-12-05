"""End-to-end tests: cross-cut flicker detection and re-cut review handling.

Data (same frame rate, per-frame brightness):
  reel_A: frame 0 = 90.0, all other frames = 50.0
          -> pair A0->A1 is an intra-material jump of 40.
  reel_B: frame 0 = 20.0, all other frames = 50.0
          -> cutting onto B0 gives a cut jump of 30; B0->B1 is an intra
             jump of 30.

Edit list v1: seg1 = A[0..19], seg2 = B[0..19].
  Over-threshold pairs (D=20): 0->1 (intra, 40), 19->20 (cut 1->2, 30),
  20->21 (intra, 30). N=6 windows hold 5 pairs; with K=1 the windows with
  >1 jump AND a cut jump are starts 16..19.

Re-cut v2: prepend a whole new segment seg3 = B[5..9] (five flat frames);
  seg1/seg2 keep identical frame ranges. Every original frame shifts +5, so
  the four cut windows move to starts 21..24 with the same window_key and
  keep their submitted reviews. A brand-new cut 3->1 additionally flags
  windows 1..4.

Re-cut v3: same as v2 but seg2 starts at B1 instead of B0 (source frame
  replaced). The old cut becomes flat, so all v1 cut-window keys vanish:
  their submitted pages are returned and the new windows must be re-watched.
"""
from __future__ import annotations

import os
import tempfile

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


@pytest.fixture()
def client():
    tmpdir = tempfile.mkdtemp()
    db_path = os.path.join(tmpdir, "test.db")
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    TestingSessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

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


def _brightness_a() -> list[float]:
    vals = [50.0] * 40
    vals[0] = 90.0
    return vals


def _brightness_b() -> list[float]:
    vals = [50.0] * 20
    vals[0] = 20.0
    return vals


def _setup_materials(client):
    r = client.post("/materials", json={"material_id": "reel_A", "brightness": _brightness_a()})
    assert r.status_code == 201
    r = client.post("/materials", json={"material_id": "reel_B", "brightness": _brightness_b()})
    assert r.status_code == 201


def test_full_flow_cross_cut_and_recut(client):
    _setup_materials(client)

    # ---- edit list v1 -----------------------------------------------------
    r = client.post(
        "/edit-lists",
        json={
            "name": "初剪",
            "segments": [
                {"segment_no": 1, "material_id": "reel_A", "src_start": 0, "src_end": 19},
                {"segment_no": 2, "material_id": "reel_B", "src_start": 0, "src_end": 19},
            ],
        },
    )
    assert r.status_code == 201
    edl1 = r.json()
    assert edl1["version"] == 1

    # ---- compute list 1: N=6 D=20 K=1 ------------------------------------
    r = client.post(
        "/review-lists",
        json={"edit_list_id": edl1["id"], "n": 6, "d": 20.0, "k": 1},
    )
    assert r.status_code == 201
    list1 = r.json()
    assert list1["edit_list_id"] == edl1["id"]
    assert list1["edit_list_version"] == 1
    assert list1["window_size"] == 6
    assert list1["threshold"] == 20.0
    assert list1["max_allowed"] == 1

    starts = sorted(w["start_frame"] for w in list1["windows"])
    assert starts == [16, 17, 18, 19]
    assert list1["flagged_count"] == 4

    for w in list1["windows"]:
        assert w["jump_count"] == 2
        assert w["review_status"] == "pending"
        cut_jumps = [j for j in w["jumps"] if j["is_cut"]]
        assert len(cut_jumps) == 1
        cj = cut_jumps[0]
        assert cj["cut_segment_no"] == 1
        assert (cj["left_material_id"], cj["left_src_frame"]) == ("reel_A", 19)
        assert (cj["right_material_id"], cj["right_src_frame"]) == ("reel_B", 0)
        assert cj["abs_diff"] == 30.0
        intra = next(j for j in w["jumps"] if not j["is_cut"])
        assert (intra["left_material_id"], intra["left_src_frame"]) == ("reel_B", 0)
        assert (intra["right_material_id"], intra["right_src_frame"]) == ("reel_B", 1)
        assert intra["abs_diff"] == 30.0

    # A window with over-threshold pairs but no cut jump must not be listed.
    assert 10 not in starts

    w16 = next(w for w in list1["windows"] if w["start_frame"] == 16)
    key_kept = w16["window_key"]
    w19 = next(w for w in list1["windows"] if w["start_frame"] == 19)
    key_gone = w19["window_key"]
    assert key_kept != key_gone

    # ---- submit two reviews ------------------------------------------------
    r = client.post("/reviews", json={"window_key": key_kept, "note": "剪口闪动确认"})
    assert r.status_code == 200 and r.json()["status"] == "submitted"
    r = client.post("/reviews", json={"window_key": key_gone, "note": "已复看"})
    assert r.status_code == 200 and r.json()["status"] == "submitted"
    assert client.post("/reviews", json={"window_key": "deadbeef", "note": "x"}).status_code == 404

    # ---- v2 re-cut: whole-segment prepend, ranges unchanged ----------------
    r = client.post(
        "/edit-lists",
        json={
            "name": "改剪v2-平移",
            "segments": [
                {"segment_no": 3, "material_id": "reel_B", "src_start": 5, "src_end": 9},
                {"segment_no": 1, "material_id": "reel_A", "src_start": 0, "src_end": 19},
                {"segment_no": 2, "material_id": "reel_B", "src_start": 0, "src_end": 19},
            ],
        },
    )
    assert r.status_code == 201
    edl2 = r.json()
    assert edl2["version"] == 2

    # previous list stays queryable before the new list is computed
    r = client.get(f"/review-lists/{list1['id']}")
    assert r.status_code == 200 and r.json()["edit_list_version"] == 1

    r = client.post(
        "/review-lists",
        json={"edit_list_id": edl2["id"], "n": 6, "d": 20.0, "k": 1},
    )
    assert r.status_code == 201
    list2 = r.json()
    assert list2["edit_list_version"] == 2
    starts2 = sorted(w["start_frame"] for w in list2["windows"])
    # New cut 3->1 at pair 4->5 (40) with spike pair 5->6: starts 1..4.
    # Original cut shifted +5 to pair 24->25: starts 21..24 mirror v1 16..19.
    assert starts2 == [1, 2, 3, 4, 21, 22, 23, 24]

    # The v1 start=16 window moves to start=21 with the identical content key
    # and inherits its submitted review despite the shift.
    shifted = next(w for w in list2["windows"] if w["window_key"] == key_kept)
    assert shifted["start_frame"] == 21
    assert shifted["inherited"] is True
    assert shifted["review_status"] == "submitted"
    cut = next(j for j in shifted["jumps"] if j["is_cut"])
    assert cut["cut_segment_no"] == 1
    assert (cut["left_material_id"], cut["left_src_frame"]) == ("reel_A", 19)
    assert (cut["right_material_id"], cut["right_src_frame"]) == ("reel_B", 0)

    # All four moved cut windows keep the same content keys as v1's windows.
    moved = [w for w in list2["windows"] if w["start_frame"] >= 21]
    v1_keys = {w["window_key"] for w in list1["windows"]}
    assert len(moved) == 4
    assert {w["window_key"] for w in moved} == v1_keys
    # The two that were submitted in v1 carry the inherited flag; all four
    # keep their previous review status (submitted / pending).
    inherited = {w["window_key"] for w in moved if w["inherited"]}
    assert inherited == {key_kept, key_gone}
    statuses = {w["window_key"]: w["review_status"] for w in moved}
    assert statuses[key_kept] == "submitted"
    assert statuses[key_gone] == "submitted"
    # The four new-cut windows have never been seen before.
    fresh = [w for w in list2["windows"] if w["start_frame"] <= 4]
    assert all(not w["inherited"] and w["review_status"] == "pending" for w in fresh)

    # ---- v3 re-cut: seg2 source frame replaced -> re-watch + return --------
    r = client.post(
        "/edit-lists",
        json={
            "name": "改剪v3-换源帧",
            "segments": [
                {"segment_no": 3, "material_id": "reel_B", "src_start": 5, "src_end": 9},
                {"segment_no": 1, "material_id": "reel_A", "src_start": 0, "src_end": 19},
                {"segment_no": 2, "material_id": "reel_B", "src_start": 1, "src_end": 19},
            ],
        },
    )
    assert r.status_code == 201
    edl3 = r.json()
    assert edl3["version"] == 3

    r = client.post(
        "/review-lists",
        json={"edit_list_id": edl3["id"], "n": 6, "d": 20.0, "k": 1},
    )
    assert r.status_code == 201
    list3 = r.json()
    # The old cut is flat now that B0 is removed: only new-cut windows remain.
    assert sorted(w["start_frame"] for w in list3["windows"]) == [1, 2, 3, 4]

    # Every v1 cut-window key vanished: submitted pages returned.
    v3_keys = {w["window_key"] for w in list3["windows"]}
    assert all(w["window_key"] not in v3_keys for w in list1["windows"])
    r = client.get("/reviews")
    reviews = {row["window_key"]: row for row in r.json()}
    assert reviews[key_kept]["status"] == "returned"
    assert reviews[key_gone]["status"] == "returned"
    assert client.post(
        "/reviews", json={"window_key": key_gone, "note": "再交"}
    ).status_code == 409

    # v3 windows are brand new content and must be re-watched.
    assert all(
        w["review_status"] == "pending" and not w["inherited"]
        for w in list3["windows"]
    )

    # ---- every list names the edit list it was based on -------------------
    r = client.get("/review-lists")
    summaries = r.json()
    assert [s["edit_list_version"] for s in summaries] == [1, 2, 3]
    assert [s["flagged_count"] for s in summaries] == [4, 8, 4]

    # All history lists remain fully available after each recomputation.
    r = client.get(f"/review-lists/{list1['id']}")
    assert r.status_code == 200 and len(r.json()["windows"]) == 4
    r = client.get(f"/review-lists/{list2['id']}")
    assert r.status_code == 200 and len(r.json()["windows"]) == 8
    r = client.get(f"/review-lists/{list3['id']}")
    assert r.status_code == 200 and len(r.json()["windows"]) == 4


def test_same_material_reusable_and_segment_numbering(client):
    _setup_materials(client)
    # The same material is pulled twice via independent segment numbers.
    r = client.post(
        "/edit-lists",
        json={
            "segments": [
                {"segment_no": 7, "material_id": "reel_A", "src_start": 0, "src_end": 9},
                {"segment_no": 9, "material_id": "reel_A", "src_start": 0, "src_end": 9},
            ]
        },
    )
    assert r.status_code == 201
    edl = r.json()
    assert [s["segment_no"] for s in edl["segments"]] == [7, 9]

    r = client.post(
        "/review-lists",
        json={"edit_list_id": edl["id"], "n": 6, "d": 20.0, "k": 1},
    )
    assert r.status_code == 201
    data = r.json()
    # Windows 6..9 contain the spike pair of the second copy (A0->A1) and the
    # cut 7->9 pair (A9=50 -> A0=90, a 40 jump sitting on the cut).
    assert data["flagged_count"] == 4
    for w in data["windows"]:
        assert w["jump_count"] == 2
        cut = next(j for j in w["jumps"] if j["is_cut"])
        assert cut["cut_segment_no"] == 7
        assert (cut["left_material_id"], cut["left_src_frame"]) == ("reel_A", 9)
        assert (cut["right_material_id"], cut["right_src_frame"]) == ("reel_A", 0)


def test_validation_errors(client):
    _setup_materials(client)
    r = client.post(
        "/edit-lists",
        json={
            "segments": [
                {"segment_no": 1, "material_id": "reel_A", "src_start": 0, "src_end": 99}
            ]
        },
    )
    assert r.status_code == 422
    r = client.post(
        "/edit-lists",
        json={
            "segments": [
                {"segment_no": 1, "material_id": "reel_X", "src_start": 0, "src_end": 1}
            ]
        },
    )
    assert r.status_code == 422
    r = client.post(
        "/edit-lists",
        json={
            "segments": [
                {"segment_no": 1, "material_id": "reel_A", "src_start": 0, "src_end": 1},
                {"segment_no": 1, "material_id": "reel_B", "src_start": 0, "src_end": 1},
            ]
        },
    )
    assert r.status_code == 422
