"""End-to-end re-homing drill scenarios, exercising the public switch API.

These mirror the steps a user performs on the drill page:

  1. learn A on port 1 and B on port 2 (VLAN 10)
  2. pause port 2 and fill its pending queue
  3. re-home port 2 to VLAN 20  -> B's record and port 2's queue are discarded
  4. from port 1, B is unknown again -> flood only inside VLAN 10
  5. move port 2 back -> nothing is restored
  6. port 2 is reachable from VLAN 20, and its empty queue accepts frames again
"""

from __future__ import annotations

import time

from switch import Switch

LAYOUT = {1: 10, 2: 10, 3: 10, 4: 20, 5: 20}
A = "02:00:00:00:00:0a"
B = "02:00:00:00:00:0b"
C = "02:00:00:00:00:0c"
UNKNOWN = "02:00:00:00:00:ff"


def egresses(result):
    return sorted(t["egress"] for t in result["transmits"])


def test_full_rehome_drill():
    sw = Switch(LAYOUT)

    # 1. Learn A on 1, B on 2 (both in VLAN 10).
    sw.send(1, A, B)          # unknown -> floods to 2, 3
    sw.send(2, B, A)          # known -> only port 1
    assert sw.fdb[(10, A)] == 1 and sw.fdb[(10, B)] == 2

    # 2. Pause port 2 and queue four frames bound for B.
    sw.set_paused(2, True)
    queued = []
    for i in range(4):
        r = sw.send(1, C, B)
        queued.extend(t["seq"] for t in r["transmits"] if t["egress"] != 3)
        assert 2 not in [t["egress"] for t in r["transmits"]]
    port2 = sw.ports[2]
    assert len(port2.queue) == 4
    assert [f.seq for f in port2.queue] == [3, 4, 5, 6]
    assert len(queued) == 0  # frames to the paused port were held, not sent
    overflow = sw.send(1, C, B)
    assert [d["reason"] for d in overflow["drops"]] == ["queue_full"]

    # 3. Re-home port 2 to VLAN 20.
    moved = sw.set_vlan(2, 20)
    assert moved["old_vlan"] == 10 and moved["new_vlan"] == 20
    assert moved["invalidated_fdb"] == 1   # B's record
    assert moved["discarded_pending"] == 4
    assert (10, B) not in sw.fdb
    assert (10, A) in sw.fdb               # learned on another port: kept
    assert len(sw.ports[2].queue) == 0

    # 4. From port 1, B is unknown in VLAN 10: flood to port 3 only.
    r = sw.send(1, C, B)
    assert egresses(r) == [3]

    # 5. Move back to VLAN 10: records and queue are not restored.
    back = sw.set_vlan(2, 10)
    assert back["invalidated_fdb"] == 0
    assert back["discarded_pending"] == 0
    assert (10, B) not in sw.fdb
    assert len(sw.ports[2].queue) == 0

    # The port is still paused; release it and flood again in VLAN 10.
    sw.set_paused(2, False)
    r = sw.send(1, C, B)
    assert egresses(r) == [2, 3]

    # 6. Re-home to VLAN 20 again: the port accepts frames and forwards there.
    sw.set_vlan(2, 20)
    r = sw.send(4, C, B)      # B unknown in VLAN 20 -> flood to 2 and 5
    assert egresses(r) == [2, 5]
    sw.send(2, B, C)          # B learned in VLAN 20 on port 2
    r = sw.send(4, C, B)
    assert egresses(r) == [2]
    # Port 2 no longer floods VLAN 10 traffic.
    r = sw.send(1, A, UNKNOWN)
    assert egresses(r) == [3]


def test_rehome_work_does_not_scale_with_other_ports():
    sw = Switch(LAYOUT)
    # Populate port 1 with 2000 learned MACs (other port, same VLAN).
    for i in range(2000):
        sw.send(1, f"02:00:01:{i // 65536:02x}:{i // 256 % 256:02x}:{i % 256:02x}", UNKNOWN)
    assert len(sw.fdb) >= 2000
    sw.send(2, B, A)
    sw.set_paused(2, True)
    sw.send(1, A, B)  # one pending frame on port 2

    t0 = time.perf_counter()
    result = sw.set_vlan(2, 20)
    elapsed = time.perf_counter() - t0
    assert result["invalidated_fdb"] == 1
    assert result["work"] == result["invalidated_fdb"] + result["discarded_pending"]
    # elapsed is a wall-clock sanity check only; the structural guarantee is
    # `work`, which counts only the moved port's own records/frames.
    assert elapsed < 0.5

    # Other ports are unaffected by the re-home: port 1 still knows its MACs.
    r = sw.send(3, C, list(sw.fdb)[0][1] if sw.fdb else UNKNOWN)
    assert 1 in egresses(r)
