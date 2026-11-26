"""Memory-retention and detour-back regressions for guidance sessions.

These tests pin the session memory contract requested after the initial
platform build:

* only the remaining route and still-triggerable plans are stored;
* each directed segment uid has exactly one stored Edge;
* walked segments stay while a live fallback uses them (detour-back);
* outage switches to the planning-time contingency;
* rejected actions preserve route and plans;
* arrival releases every segment while history stays readable.
"""

from __future__ import annotations

import gc
import weakref

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.service import SESSIONS

client = TestClient(app)


@pytest.fixture(autouse=True)
def _clear_sessions():
    SESSIONS.clear()
    yield
    SESSIONS.clear()


def detour_back_payload() -> dict:
    return {
        "points": ["S", "A", "B", "H", "U", "D"],
        "start_point": "S",
        "destination_point": "D",
        "available_minutes": 10,
        "segments": [
            {"segment_id": "w1", "from_point": "S", "to_point": "A",
             "minutes": 1, "direction": "one_way"},
            {"segment_id": "w2-backbone", "from_point": "A", "to_point": "B",
             "minutes": 1, "direction": "two_way"},
            {"segment_id": "w3", "from_point": "B", "to_point": "H",
             "minutes": 1, "direction": "one_way"},
            {"segment_id": "elev", "from_point": "H", "to_point": "U",
             "minutes": 1, "direction": "one_way", "elevator_id": "1"},
            {"segment_id": "w4", "from_point": "U", "to_point": "D",
             "minutes": 1, "direction": "one_way"},
            # Fallback at H goes H->A then reuses the walked A->B directed uid.
            {"segment_id": "back-h-a", "from_point": "H", "to_point": "A",
             "minutes": 1, "direction": "one_way"},
            {"segment_id": "b-to-d", "from_point": "B", "to_point": "D",
             "minutes": 5, "direction": "one_way"},
        ],
    }


def reverse_detour_payload() -> dict:
    return {
        "points": ["S", "X", "H", "U", "D"],
        "start_point": "S",
        "destination_point": "D",
        "available_minutes": 9,
        "segments": [
            # Walked forward S->X; the detour uses its reverse twin X->S.
            {"segment_id": "sx", "from_point": "S", "to_point": "X",
             "minutes": 1, "direction": "two_way"},
            {"segment_id": "xh", "from_point": "X", "to_point": "H",
             "minutes": 1, "direction": "one_way"},
            {"segment_id": "elev", "from_point": "H", "to_point": "U",
             "minutes": 1, "direction": "one_way", "elevator_id": "1"},
            {"segment_id": "ud", "from_point": "U", "to_point": "D",
             "minutes": 1, "direction": "one_way"},
            {"segment_id": "hx", "from_point": "H", "to_point": "X",
             "minutes": 1, "direction": "one_way"},
            {"segment_id": "sd-safe", "from_point": "S", "to_point": "D",
             "minutes": 5, "direction": "one_way"},
        ],
    }


def two_elevator_payload() -> dict:
    return {
        "points": ["P0", "H1", "M1", "H2", "M2", "D"],
        "start_point": "P0",
        "destination_point": "D",
        "available_minutes": 10,
        "segments": [
            {"segment_id": "w0", "from_point": "P0", "to_point": "H1",
             "minutes": 1, "direction": "one_way"},
            {"segment_id": "e1", "from_point": "H1", "to_point": "M1",
             "minutes": 1, "direction": "one_way", "elevator_id": "1"},
            {"segment_id": "w1", "from_point": "M1", "to_point": "H2",
             "minutes": 1, "direction": "one_way"},
            {"segment_id": "e2", "from_point": "H2", "to_point": "M2",
             "minutes": 1, "direction": "one_way", "elevator_id": "2"},
            {"segment_id": "w2", "from_point": "M2", "to_point": "D",
             "minutes": 1, "direction": "one_way"},
            {"segment_id": "bypass1", "from_point": "H1", "to_point": "D",
             "minutes": 8, "direction": "one_way"},
            {"segment_id": "bypass2", "from_point": "H2", "to_point": "D",
             "minutes": 3, "direction": "one_way"},
        ],
    }


def plan_session(payload: dict) -> tuple[str, dict]:
    response = client.post("/api/guidance/plan", json=payload)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["guaranteed"], body
    return body["session_id"], body


def test_plan_stores_only_route_and_contingency_union_dedup_by_uid():
    sid, plan = plan_session(detour_back_payload())
    session = SESSIONS[sid]

    route_uids = [segment["edge_uid"] for segment in plan["segments"]]
    contingency_uids = set(plan["contingencies"][0]["fallback_edge_uids"])

    assert set(session.graph.by_uid) == set(route_uids) | contingency_uids
    # edge-2-forward belongs to both route and fallback but is one stored Edge.
    assert len([uid for uid in session.graph.by_uid if uid == "edge-2-forward"]) == 1
    assert session.graph.refcounts["edge-2-forward"] == 2
    # The submitted request/full graph must not be retained by the session.
    assert not hasattr(session, "request")


def test_confirm_releases_edges_incrementally_and_keeps_detour_back_edge():
    sid, _ = plan_session(detour_back_payload())

    client.post(f"/api/sessions/{sid}/confirm", json={})  # w1
    session = SESSIONS[sid]
    assert "edge-1-forward" not in session.graph.by_uid

    client.post(f"/api/sessions/{sid}/confirm", json={})  # w2
    # Walked edge still used by the live contingency: retained with one ref.
    assert "edge-2-forward" in session.graph.by_uid
    assert session.graph.refcounts["edge-2-forward"] == 1

    client.post(f"/api/sessions/{sid}/confirm", json={})  # w3
    assert "edge-3-forward" not in session.graph.by_uid
    assert "edge-2-forward" in session.graph.by_uid
    # Future route + contingency are still stored.
    assert {"edge-4-forward", "edge-5-forward", "edge-6-forward",
            "edge-7-forward"} <= set(session.graph.by_uid)


def test_released_edge_is_garbage_collectable():
    sid, _ = plan_session(detour_back_payload())
    session = SESSIONS[sid]

    weak_edge_1 = weakref.ref(session.graph.by_uid["edge-1-forward"])
    weak_edge_2 = weakref.ref(session.graph.by_uid["edge-2-forward"])

    client.post(f"/api/sessions/{sid}/confirm", json={})  # release edge-1
    gc.collect()
    assert weak_edge_1() is None  # no plan/session structure retains it

    client.post(f"/api/sessions/{sid}/confirm", json={})  # edge-2 walked
    gc.collect()
    assert weak_edge_2() is not None  # contingency fallback still uses it


def test_failed_confirm_validation_preserves_route_and_plans():
    sid, plan = plan_session(detour_back_payload())
    client.post(f"/api/sessions/{sid}/confirm", json={})  # at A

    before_uids = list(SESSIONS[sid].edge_uids)
    response = client.post(
        f"/api/sessions/{sid}/confirm", json={"edge_uid": "edge-999-forward"}
    )
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "STALE_EDGE_UID"

    session = SESSIONS[sid]
    assert session.edge_uids == before_uids
    assert "edge-4-forward" in session.contingencies
    assert session.current_point == "A"

    # The valid confirmation still advances exactly once.
    ok = client.post(f"/api/sessions/{sid}/confirm", json={})
    assert ok.status_code == 200
    assert ok.json()["current_point"] == "B"


def test_failed_outage_validation_preserves_planned_contingency():
    sid, plan = plan_session(detour_back_payload())
    for _ in range(3):
        client.post(f"/api/sessions/{sid}/confirm", json={})
    fallback_uids = plan["contingencies"][0]["fallback_edge_uids"]

    wrong_id = client.post(
        f"/api/sessions/{sid}/outage", json={"elevator_id": "does-not-exist"}
    )
    assert wrong_id.status_code == 409
    assert wrong_id.json()["detail"]["code"] == "OUTAGE_ELEVATOR_MISMATCH"

    stale_uid = client.post(
        f"/api/sessions/{sid}/outage", json={"edge_uid": "edge-1-forward"}
    )
    assert stale_uid.status_code == 409
    assert stale_uid.json()["detail"]["code"] == "STALE_EDGE_UID"

    session = SESSIONS[sid]
    assert session.reported_outage_elevator_id is None
    assert "edge-4-forward" in session.contingencies
    assert session.contingencies["edge-4-forward"].fallback_uids == fallback_uids

    # A valid report then switches to exactly the preserved planned plan.
    outage = client.post(f"/api/sessions/{sid}/outage", json={})
    assert outage.status_code == 200
    assert [s["edge_uid"] for s in outage.json()["route_segments"]] == fallback_uids


def test_outage_keeps_only_detour_segments_and_allows_rewalk():
    sid, plan = plan_session(detour_back_payload())
    for _ in range(3):
        client.post(f"/api/sessions/{sid}/confirm", json={})

    outage = client.post(f"/api/sessions/{sid}/outage", json={})
    body = outage.json()
    fallback_uids = plan["contingencies"][0]["fallback_edge_uids"]
    assert [s["edge_uid"] for s in body["route_segments"]] == fallback_uids

    session = SESSIONS[sid]
    assert set(session.graph.by_uid) == set(fallback_uids)
    assert session.contingencies == {}

    # H -> A
    first = client.post(f"/api/sessions/{sid}/confirm", json={})
    assert first.json()["current_point"] == "A"
    # Re-walk the already walked A -> B directed segment.
    second = client.post(
        f"/api/sessions/{sid}/confirm", json={"edge_uid": "edge-2-forward"}
    )
    assert second.status_code == 200, second.text
    assert second.json()["current_point"] == "B"
    assert second.json()["elapsed_minutes"] == 5

    finish = client.post(f"/api/sessions/{sid}/confirm", json={})
    assert finish.json()["status"] == "arrived"


def test_reverse_twin_of_walked_two_way_segment_supports_detour_back():
    sid, plan = plan_session(reverse_detour_payload())
    fallback_uids = plan["contingencies"][0]["fallback_edge_uids"]
    assert "edge-1-reverse" in fallback_uids

    # Confirm S->X (forward); forward uid is released, reverse stays for plan.
    client.post(f"/api/sessions/{sid}/confirm", json={})
    session = SESSIONS[sid]
    assert "edge-1-forward" not in session.graph.by_uid
    assert "edge-1-reverse" in session.graph.by_uid

    client.post(f"/api/sessions/{sid}/confirm", json={})  # X->H
    outage = client.post(f"/api/sessions/{sid}/outage", json={})
    assert outage.status_code == 200, outage.text
    assert outage.json()["route_points"] == ["H", "X", "S", "D"]

    for expected_point in ("X", "S", "D"):
        response = client.post(f"/api/sessions/{sid}/confirm", json={})
        assert response.status_code == 200, response.text
        assert response.json()["current_point"] == expected_point
    assert response.json()["status"] == "arrived"


def test_first_elevator_confirmation_releases_only_its_contingency():
    sid, _ = plan_session(two_elevator_payload())

    client.post(f"/api/sessions/{sid}/confirm", json={})  # P0->H1
    ride_e1 = client.post(f"/api/sessions/{sid}/confirm", json={})
    assert ride_e1.json()["current_point"] == "M1"

    session = SESSIONS[sid]
    # bypass1 and elevator 1 are gone with contingency 1.
    assert "edge-6-forward" not in session.graph.by_uid  # bypass1
    assert "edge-2-forward" not in session.graph.by_uid  # e1
    assert set(session.contingencies) == {"edge-4-forward"}

    # Reporting an outage now is rejected (next step is the walking segment),
    # and state / remaining contingency are untouched.
    rejected = client.post(
        f"/api/sessions/{sid}/outage", json={"elevator_id": "1"}
    )
    assert rejected.status_code == 409
    assert rejected.json()["detail"]["code"] == "NOT_AN_ELEVATOR_SEGMENT"
    assert "1" in session.ridden_elevators
    assert set(session.contingencies) == {"edge-4-forward"}

    client.post(f"/api/sessions/{sid}/confirm", json={})  # M1->H2
    outage = client.post(f"/api/sessions/{sid}/outage", json={})
    assert outage.status_code == 200, outage.text
    assert outage.json()["route_points"] == ["H2", "D"]
    assert set(SESSIONS[sid].graph.by_uid) == {"edge-7-forward"}  # bypass2


def test_arrival_releases_all_segments_but_history_stays_queryable():
    sid, _ = plan_session(detour_back_payload())
    # Nominal route has five segments.
    for _ in range(5):
        response = client.post(f"/api/sessions/{sid}/confirm", json={})
    assert response.json()["status"] == "arrived"

    session = SESSIONS[sid]
    assert session.graph.by_uid == {}
    assert session.edge_uids == []
    assert session.contingencies == {}

    got = client.get(f"/api/sessions/{sid}")
    assert got.status_code == 200
    body = got.json()
    assert body["status"] == "arrived"
    assert body["route_segments"] == []
    assert len(body["history"]) >= 6
    assert [event["type"] for event in body["history"]].count("segment_completed") == 5
    assert any(event["type"] == "arrived" for event in body["history"])

    # Further confirmation is rejected by state, not by missing segment data.
    again = client.post(f"/api/sessions/{sid}/confirm", json={})
    assert again.status_code == 409
    assert again.json()["detail"]["code"] == "SESSION_ALREADY_ARRIVED"


def test_elevator_free_route_drops_each_walked_edge_immediately():
    simple = {
        "points": ["a", "b", "c"],
        "start_point": "a",
        "destination_point": "c",
        "available_minutes": 5,
        "segments": [
            {"segment_id": "ab", "from_point": "a", "to_point": "b",
             "minutes": 2, "direction": "one_way"},
            {"segment_id": "bc", "from_point": "b", "to_point": "c",
             "minutes": 2, "direction": "one_way"},
        ],
    }
    sid, plan = plan_session(simple)
    assert plan["contingencies"] == []
    assert len(SESSIONS[sid].graph.by_uid) == 2

    client.post(f"/api/sessions/{sid}/confirm", json={})
    assert set(SESSIONS[sid].graph.by_uid) == {"edge-2-forward"}
    client.post(f"/api/sessions/{sid}/confirm", json={})
    assert SESSIONS[sid].graph.by_uid == {}


def test_irrelevant_decoy_edges_are_not_stored_in_session():
    payload = detour_back_payload()
    # Many expensive parallel decoys between existing points.
    for index in range(120):
        payload["segments"].append(
            {
                "segment_id": f"decoy-{index}",
                "from_point": "S",
                "to_point": "D",
                "minutes": 50 + index,
                "direction": "one_way",
            }
        )
    sid, plan = plan_session(payload)
    session = SESSIONS[sid]

    union = {s["edge_uid"] for s in plan["segments"]}
    union |= {
        uid
        for contingency in plan["contingencies"]
        for uid in contingency["fallback_edge_uids"]
    }
    assert len(payload["segments"]) > 100
    assert set(session.graph.by_uid) == union
    assert len(session.graph.by_uid) <= 8
