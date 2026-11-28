"""Unit tests for the switch forwarding model (no HTTP)."""

from __future__ import annotations

import pytest

from switch import DEFAULT_QUEUE_LIMIT, DrillError, Switch

LAYOUT = {1: 10, 2: 10, 3: 10, 4: 20, 5: 20}
A = "02:00:00:00:00:0a"
B = "02:00:00:00:00:0b"
C = "02:00:00:00:00:0c"
UNKNOWN = "02:00:00:00:00:ff"


def make_switch(**kwargs) -> Switch:
    kwargs.setdefault("queue_limit", DEFAULT_QUEUE_LIMIT)
    return Switch(LAYOUT, **kwargs)


def egresses(result) -> list[int]:
    return [t["egress"] for t in result["transmits"]]


def drop_reasons(result) -> list[str]:
    return [d["reason"] for d in result["drops"]]


def test_unknown_unicast_floods_within_vlan_only():
    sw = make_switch()
    result = sw.send(1, A, B)
    assert egresses(result) == [2, 3]
    assert result["drops"] == []


def test_learning_is_per_vlan_and_last_ingress_wins():
    sw = make_switch()
    sw.send(1, A, C)
    assert sw.fdb[(10, A)] == 1
    # Same MAC now seen on port 2 in the same VLAN: record moves.
    sw.send(2, A, C)
    assert sw.fdb[(10, A)] == 2
    # Known unicast goes only to the learned port.
    result = sw.send(3, C, A)
    assert egresses(result) == [2]


def test_same_vlan_only_never_crosses_vlans():
    sw = make_switch()
    # Port 4 is VLAN 20; a frame from VLAN 10 must never egress there.
    result = sw.send(1, A, UNKNOWN)
    assert set(egresses(result)) == {2, 3}
    sw.set_paused(1, True)
    sw.set_paused(2, True)
    result = sw.send(4, B, UNKNOWN)
    assert egresses(result) == [5]


def test_destination_learned_in_other_vlan_is_unknown_here():
    sw = make_switch()
    sw.send(4, A, UNKNOWN)  # A learned in VLAN 20 only
    assert (20, A) in sw.fdb and (10, A) not in sw.fdb
    result = sw.send(1, B, A)  # from VLAN 10, A is unknown -> flood
    assert egresses(result) == [2, 3]


def test_destination_on_ingress_port_is_filtered_not_flooded():
    sw = make_switch()
    sw.send(1, A, B)
    # B is not learned anywhere yet; first frame to B from 2 learns B on 2 and
    # floods. Then a frame from 2 to B is a same-port hit.
    sw.send(2, B, C)
    result = sw.send(2, B, B)
    assert result["transmits"] == []
    assert drop_reasons(result) == ["same_port"]


def test_queue_limit_is_four_and_overflow_reports_queue_full():
    sw = make_switch()
    sw.set_paused(2, True)
    for i in range(4):
        result = sw.send(1, f"02:00:00:00:01:{i:02x}", UNKNOWN)
        assert 2 not in egresses(result)  # port 2 paused: no egress
        assert "queue_full" not in drop_reasons(result)
    assert len(sw.ports[2].queue) == 4
    over = sw.send(1, "02:00:00:00:01:99", UNKNOWN)
    assert "queue_full" in drop_reasons(over)
    assert len(sw.ports[2].queue) == 4
    # Port 3 was never paused: it forwarded all five frames.
    assert sum(1 for e in sw.events if e.egress == 3) == 5


def test_release_drains_queue_in_order():
    sw = make_switch()
    sw.set_paused(2, True)
    seqs = []
    for i in range(4):
        seqs.append(sw.send(1, f"02:00:00:00:02:{i:02x}", UNKNOWN)["seq"])
    assert len(sw.ports[2].queue) == 4
    released = sw.set_paused(2, False)["released"]
    assert [r["seq"] for r in released] == seqs
    assert sw.ports[2].queue == __import__("collections").deque()


def test_rehome_invalidates_learned_records_and_pending_frames():
    sw = make_switch()
    sw.send(1, A, B)
    sw.send(2, B, A)  # B learned on port 2
    sw.set_paused(2, True)
    for i in range(3):
        sw.send(1, f"02:00:00:00:03:{i:02x}", UNKNOWN)
    assert sw.fdb[(10, A)] == 1  # learned on another port: must survive
    assert len(sw.ports[2].queue) == 3

    result = sw.set_vlan(2, 20)
    assert result["changed"] is True
    assert result["invalidated_fdb"] == 1
    assert result["discarded_pending"] == 3
    assert sw.ports[2].queue == __import__("collections").deque()
    assert (10, B) not in sw.fdb
    assert sw.fdb[(10, A)] == 1


def test_move_back_does_not_restore_state():
    sw = make_switch()
    sw.send(2, B, A)
    sw.set_paused(2, True)
    sw.send(1, A, C)
    sw.set_vlan(2, 20)
    sw.set_vlan(2, 10)
    assert (10, B) not in sw.fdb
    assert len(sw.ports[2].queue) == 0
    # B behaves as unknown again -> flooded within VLAN 10.
    sw.set_paused(2, False)
    result = sw.send(1, A, B)
    assert set(egresses(result)) == {2, 3}


def test_rehome_frees_queue_slots():
    sw = make_switch()
    sw.set_paused(2, True)
    for i in range(4):
        sw.send(1, f"02:00:00:00:04:{i:02x}", UNKNOWN)
    over = sw.send(1, "02:00:00:00:04:ff", UNKNOWN)
    assert "queue_full" in drop_reasons(over)
    sw.set_vlan(2, 20)  # discards the four pending frames
    sw.set_vlan(2, 10)
    # Slots are available again.
    ok = sw.send(1, "02:00:00:00:04:aa", UNKNOWN)
    assert "queue_full" not in drop_reasons(ok)
    assert len(sw.ports[2].queue) == 1


def test_rehome_work_is_independent_of_other_ports_records():
    sw = make_switch()
    # Load many records on port 1 (other port).
    for i in range(200):
        sw.send(1, f"02:00:00:09:{i // 256:02x}:{i % 256:02x}", UNKNOWN)
    sw.send(2, B, A)
    result = sw.set_vlan(2, 20)
    # Only port 2's own single record is touched.
    assert result["invalidated_fdb"] == 1
    assert result["work"] == 1
    assert len(sw.fdb) == 200  # port 1's records untouched


def test_other_ports_keep_forwarding_during_rehome_of_one_port():
    sw = make_switch()
    sw.send(1, A, B)
    sw.send(2, B, A)
    sw.set_vlan(2, 20)
    # Port 3 (still VLAN 10) can flood to port 1 but not to 2.
    sw.set_paused(1, True)
    result = sw.send(3, C, UNKNOWN)
    assert egresses(result) == []
    assert len(sw.ports[1].queue) == 1


def test_vlan_assertion_mismatch_is_rejected():
    sw = make_switch()
    sw.set_vlan(2, 20)
    with pytest.raises(DrillError, match="VLAN 10"):
        sw.send(2, A, B, vlan=10)


@pytest.mark.parametrize("bad_mac", ["", "aa:bb", "02:00:00:00:00", "zz:00:00:00:00:00", None, 12])
def test_invalid_mac_rejected(bad_mac):
    sw = make_switch()
    with pytest.raises(DrillError):
        sw.send(1, bad_mac, B)


@pytest.mark.parametrize("bad_vlan", [0, 4095, -1, "abc", None, True])
def test_invalid_vlan_rejected(bad_vlan):
    sw = make_switch()
    with pytest.raises(DrillError):
        sw.set_vlan(1, bad_vlan)


def test_unknown_port_rejected():
    sw = make_switch()
    with pytest.raises(DrillError, match="端口 99"):
        sw.send(99, A, B)


def test_last_port_in_vlan_reports_no_other_port():
    sw = Switch({1: 10, 2: 20})
    sw.set_vlan(1, 20)
    sw.set_vlan(2, 30)
    result = sw.send(1, A, UNKNOWN)  # only port in VLAN 30
    assert drop_reasons(result) == ["no_other_port"]


def test_event_log_is_bounded():
    sw = make_switch(event_log_limit=10)
    for i in range(50):
        sw.send(1, f"02:00:00:00:05:{i:02x}", UNKNOWN)
    assert len(sw.events) <= 10


def test_snapshot_shape():
    sw = make_switch()
    sw.send(1, A, B)
    snap = sw.snapshot()
    assert {p["number"] for p in snap["ports"]} == set(LAYOUT)
    for port in snap["ports"]:
        assert port["queue_limit"] == 4
    assert {"vlan", "mac", "port"} <= set(snap["fdb"][0])


def test_reset_restores_initial_layout():
    sw = make_switch()
    sw.set_vlan(1, 20)
    sw.send(1, A, B)
    sw.reset()
    assert sw.ports[1].vlan == 10
    assert sw.fdb == {}
    assert sw.ports[1].queue == __import__("collections").deque()


def test_concurrent_sends_get_unique_sequence_and_full_fdb():
    from concurrent.futures import ThreadPoolExecutor

    sw = make_switch()

    def worker(i: int):
        return sw.send(1, f"02:00:00:00:0b:{i:02x}", UNKNOWN)

    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(worker, range(200)))
    assert sorted(r["seq"] for r in results) == list(range(1, 201))
    assert len(sw.fdb) == 200
    assert all(port == 1 for port in sw.fdb.values())


def test_no_fdb_entry_points_at_rehomed_port_after_moves():
    sw = make_switch()
    for i in range(20):
        sw.send(2, f"02:00:00:00:0c:{i:02x}", UNKNOWN)
    sw.set_vlan(2, 20)
    assert not any(port == 2 for port in sw.fdb.values())
    sw.set_vlan(2, 10)
    assert not any(port == 2 for port in sw.fdb.values())
    # Re-learn works normally after the round trip.
    sw.send(2, B, A)
    assert sw.fdb[(10, B)] == 2
