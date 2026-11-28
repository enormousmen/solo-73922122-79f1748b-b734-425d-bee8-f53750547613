"""HTTP-level tests for the Flask drill page."""

from __future__ import annotations

import pytest

from app import create_app
from switch import Switch

LAYOUT = {1: 10, 2: 10, 3: 10, 4: 20, 5: 20}
A = "02:00:00:00:00:0a"
B = "02:00:00:00:00:0b"
UNKNOWN = "02:00:00:00:00:ff"


@pytest.fixture()
def client():
    app = create_app(Switch(LAYOUT))
    app.config.update(TESTING=True)
    with app.test_client() as test_client:
        yield test_client


def test_index_renders(client):
    res = client.get("/")
    assert res.status_code == 200
    html = res.get_data(as_text=True)
    assert "VLAN 换网演练" in html
    assert "VLAN 10 / 20" in html
    assert "每个出口最多 4 帧" in html


def test_state_endpoint(client):
    res = client.get("/api/state")
    assert res.status_code == 200
    body = res.get_json()
    assert len(body["ports"]) == 5
    assert body["queue_limit"] == 4
    assert body["preset_vlans"] == [10, 20]


def test_send_frame_and_read_state(client):
    res = client.post("/api/frames", json={"ingress": 1, "src": A, "dst": B})
    assert res.status_code == 200
    body = res.get_json()
    assert [t["egress"] for t in body["result"]["transmits"]] == [2, 3]
    assert any(row["mac"] == A and row["port"] == 1 for row in body["fdb"])


def test_send_rejects_bad_json(client):
    res = client.post("/api/frames", data="not json", content_type="text/plain")
    assert res.status_code == 400
    assert "error" in res.get_json()


def test_send_rejects_bad_mac(client):
    res = client.post("/api/frames", json={"ingress": 1, "src": "nope", "dst": B})
    assert res.status_code == 400


def test_pause_and_release(client):
    res = client.post("/api/ports/2/pause", json={"paused": True})
    assert res.status_code == 200
    assert res.get_json()["result"]["port"]["paused"] is True
    client.post("/api/frames", json={"ingress": 1, "src": A, "dst": UNKNOWN})
    state = client.get("/api/state").get_json()
    port2 = next(p for p in state["ports"] if p["number"] == 2)
    assert port2["queue_len"] == 1
    res = client.post("/api/ports/2/pause", json={"paused": False})
    assert len(res.get_json()["result"]["released"]) == 1


def test_pause_requires_flag(client):
    res = client.post("/api/ports/2/pause", json={})
    assert res.status_code == 400


def test_rehome_vlan_reports_counts(client):
    client.post("/api/frames", json={"ingress": 2, "src": B, "dst": A})
    client.post("/api/ports/2/pause", json={"paused": True})
    client.post("/api/frames", json={"ingress": 1, "src": A, "dst": UNKNOWN})
    res = client.post("/api/ports/2/vlan", json={"vlan": 20})
    assert res.status_code == 200
    result = res.get_json()["result"]
    assert result["old_vlan"] == 10
    assert result["new_vlan"] == 20
    assert result["invalidated_fdb"] == 1
    assert result["discarded_pending"] == 1
    state = res.get_json()
    port2 = next(p for p in state["ports"] if p["number"] == 2)
    assert port2["vlan"] == 20 and port2["queue_len"] == 0


def test_rehome_rejects_invalid_vlan(client):
    res = client.post("/api/ports/2/vlan", json={"vlan": 5000})
    assert res.status_code == 400


def test_reset(client):
    client.post("/api/ports/1/vlan", json={"vlan": 20})
    res = client.post("/api/reset", json={})
    assert res.status_code == 200
    port1 = next(p for p in res.get_json()["ports"] if p["number"] == 1)
    assert port1["vlan"] == 10


def test_unknown_api_returns_json_404(client):
    res = client.get("/api/nope")
    assert res.status_code == 404
    assert res.get_json()["error"]


def test_unknown_page_returns_html_404(client):
    res = client.get("/does-not-exist")
    assert res.status_code == 404
    assert "text/html" in res.content_type


def test_wrong_method_on_api_returns_json_405(client):
    res = client.get("/api/frames")
    assert res.status_code == 405
    assert res.get_json()["error"]
