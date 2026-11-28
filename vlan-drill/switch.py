"""Simulated 802.1Q L2 switch used for VLAN re-homing drills.

Forwarding model
----------------
* Ports 1..N. Every port belongs to exactly one VLAN (the ingress VLAN).
* The MAC table maps (vlan, mac) -> ingress port of the *most recent* frame
  learned from that MAC in that VLAN. Moving a MAC's record is O(1); each port
  also keeps an index of the records learned on it, so invalidating a port is
  O(records on that port) and never scans records learned on other ports.
* A frame ingresses on one port and carries a destination MAC. The destination
  port is chosen inside the *ingress* VLAN only:
    - if the destination MAC is known in that VLAN -> that port (unless it is
      the ingress port itself; then it is filtered, not flooded),
    - otherwise -> every other port in the same VLAN (unknown unicast flood).
* Egress has a bounded pending-frame queue per port (default 4). When the queue
  is full the frame is dropped and the reason is recorded. Ports that are
  "paused" hold frames in the queue; "released" ports drain the whole queue.
* Re-homing a port to a new VLAN immediately:
    - invalidates every learned MAC entry whose learned port is this port,
    - discards every frame pending on this port (freeing queue slots),
    - never restores any of that state when the port is moved back.
  Re-homing work is O(entries learned on the moved port + frames queued on it),
  independent of how many MAC records exist for other ports.

Thread-safety: every mutation goes through ``Switch.lock``. The drill page is
single-user but the JSON API may be hit concurrently by a browser and tests.
"""

from __future__ import annotations

import re
import threading
from collections import deque
from dataclasses import dataclass, field
from typing import Iterable

MAC_RE = re.compile(r"^[0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5}$")
VLAN_MIN, VLAN_MAX = 1, 4094
DEFAULT_QUEUE_LIMIT = 4


class DrillError(Exception):
    """Validation / state error surfaced to the HTTP layer as 400."""

    status_code = 400


def normalize_mac(value: str) -> str:
    """Return a canonical lower-case ``aa:bb:cc:dd:ee:ff`` MAC."""
    if not isinstance(value, str):
        raise DrillError("MAC 地址必须是字符串")
    value = value.strip()
    if not MAC_RE.match(value):
        raise DrillError(f"MAC 地址格式无效: {value!r}（应形如 02:00:00:00:00:01）")
    return value.lower()


def parse_vlan(value, *, field_name: str = "VLAN") -> int:
    if isinstance(value, bool):
        raise DrillError(f"{field_name} 必须是整数")
    try:
        vlan = int(value)
    except (TypeError, ValueError):
        raise DrillError(f"{field_name} 必须是整数") from None
    if not (VLAN_MIN <= vlan <= VLAN_MAX):
        raise DrillError(f"{field_name} 必须在 {VLAN_MIN}-{VLAN_MAX} 之间")
    return vlan


def parse_port(value) -> int:
    if isinstance(value, bool):
        raise DrillError("端口号必须是整数")
    try:
        port = int(value)
    except (TypeError, ValueError):
        raise DrillError("端口号必须是整数") from None
    return port


@dataclass
class PendingFrame:
    seq: int
    vlan: int
    src: str
    dst: str
    ingress: int
    kind: str  # "known" | "flood"

    def as_dict(self) -> dict:
        return {
            "seq": self.seq,
            "vlan": self.vlan,
            "src": self.src,
            "dst": self.dst,
            "ingress": self.ingress,
            "kind": self.kind,
        }


@dataclass
class Port:
    number: int
    vlan: int
    paused: bool = False
    queue: deque[PendingFrame] = field(default_factory=deque)

    def as_dict(self, queue_limit: int) -> dict:
        return {
            "number": self.number,
            "vlan": self.vlan,
            "paused": self.paused,
            "queue": [frame.as_dict() for frame in self.queue],
            "queue_len": len(self.queue),
            "queue_limit": queue_limit,
        }


@dataclass
class TransmitEvent:
    """A frame actually leaving a port (for the UI log)."""

    seq: int
    egress: int
    vlan: int
    src: str
    dst: str
    ingress: int
    kind: str

    def as_dict(self) -> dict:
        return {
            "seq": self.seq,
            "egress": self.egress,
            "vlan": self.vlan,
            "src": self.src,
            "dst": self.dst,
            "ingress": self.ingress,
            "kind": self.kind,
        }


@dataclass
class DropEvent:
    seq: int
    vlan: int
    src: str
    dst: str
    ingress: int
    reason: str
    detail: str

    def as_dict(self) -> dict:
        return {
            "seq": self.seq,
            "vlan": self.vlan,
            "src": self.src,
            "dst": self.dst,
            "ingress": self.ingress,
            "reason": self.reason,
            "detail": self.detail,
        }


class Switch:
    def __init__(
        self,
        port_vlans: dict[int, int],
        *,
        queue_limit: int = DEFAULT_QUEUE_LIMIT,
        event_log_limit: int = 200,
    ) -> None:
        if queue_limit < 1:
            raise ValueError("queue_limit must be >= 1")
        if not port_vlans:
            raise ValueError("at least one port is required")
        self.lock = threading.RLock()
        parsed_layout = {parse_port(number): parse_vlan(vlan)
                         for number, vlan in port_vlans.items()}
        self.ports: dict[int, Port] = {
            number: Port(number=number, vlan=vlan)
            for number, vlan in sorted(parsed_layout.items())
        }
        # Forwarding database keyed by (vlan, mac) -> port number.
        self.fdb: dict[tuple[int, str], int] = {}
        # Per-port index of learned (vlan, mac) keys; makes re-homing scale with
        # the moved port's own records only.
        self._port_macs: dict[int, set[tuple[int, str]]] = {
            number: set() for number in self.ports
        }
        self.initial_layout: dict[int, int] = {
            number: port.vlan for number, port in self.ports.items()
        }
        self.queue_limit = queue_limit
        self.event_log_limit = event_log_limit
        self._seq = 0
        self.events: list[TransmitEvent] = []
        self.drops: list[DropEvent] = []
        # Work counters, useful to prove the re-home complexity claim.
        self.rehome_work: dict[int, int] = {}  # port -> FDB keys + frames touched

    # ------------------------------------------------------------------ util
    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _require_port(self, port: int) -> Port:
        try:
            return self.ports[port]
        except KeyError:
            raise DrillError(f"端口 {port} 不存在") from None

    def _record_event(self, event) -> None:
        log = self.events if isinstance(event, TransmitEvent) else self.drops
        log.append(event)
        overflow = len(log) - self.event_log_limit
        if overflow > 0:
            del log[:overflow]

    def _ports_in_vlan(self, vlan: int, *, exclude: int | None = None) -> Iterable[Port]:
        return (
            p for p in self.ports.values() if p.vlan == vlan and p.number != exclude
        )

    # -------------------------------------------------------------- learning
    def _learn(self, vlan: int, mac: str, port: int) -> None:
        key = (vlan, mac)
        previous = self.fdb.get(key)
        if previous == port:
            return
        if previous is not None:
            self._port_macs[previous].discard(key)
        self.fdb[key] = port
        self._port_macs[port].add(key)

    def _invalidate_port(self, port_number: int) -> int:
        """Drop FDB entries learned on ``port_number``.

        Cost is O(number of records learned on that port); records learned on
        every other port are not touched.
        """
        keys = self._port_macs[port_number]
        count = 0
        for key in keys:
            if self.fdb.get(key) == port_number:
                del self.fdb[key]
                count += 1
        keys.clear()
        return count

    # -------------------------------------------------------------- transmit
    def send(self, ingress: int, src: str, dst: str, *, vlan: int | None = None) -> dict:
        """Ingress one frame and process it synchronously.

        ``vlan`` is an optional assertion of the ingress VLAN; if supplied it
        must match the port's current VLAN (the UI uses it to catch stale forms
        submitted while a port was being re-homed).
        """
        with self.lock:
            src = normalize_mac(src)
            dst = normalize_mac(dst)
            in_port = self._require_port(parse_port(ingress))
            if vlan is not None and parse_vlan(vlan) != in_port.vlan:
                raise DrillError(
                    f"端口 {in_port.number} 当前属于 VLAN {in_port.vlan}，"
                    f"拒绝以 VLAN {vlan} 发帧"
                )
            vlan_now = in_port.vlan
            seq = self._next_seq()

            # 1. Learn the source on the ingress port / VLAN.
            self._learn(vlan_now, src, in_port.number)

            # 2. Resolve the destination within the same VLAN.
            target = self.fdb.get((vlan_now, dst))
            if target is not None and target == in_port.number:
                # Learned on the ingress port: 802.1D filters it, no flood.
                drop = DropEvent(
                    seq=seq,
                    vlan=vlan_now,
                    src=src,
                    dst=dst,
                    ingress=in_port.number,
                    reason="same_port",
                    detail=f"目的 MAC 学到在入口 {in_port.number}，不回发入口",
                )
                self._record_event(drop)
                return self._result(seq, ingress=in_port.number, vlan=vlan_now,
                                    transmits=[], drops=[drop.as_dict()])

            if target is not None:
                egress_ports = [self.ports[target]]
                kind = "known"
            else:
                egress_ports = list(self._ports_in_vlan(vlan_now, exclude=in_port.number))
                kind = "flood"

            transmits: list[dict] = []
            drops: list[dict] = []
            if not egress_ports:
                drop = DropEvent(
                    seq=seq,
                    vlan=vlan_now,
                    src=src,
                    dst=dst,
                    ingress=in_port.number,
                    reason="no_other_port",
                    detail=f"VLAN {vlan_now} 内没有其它端口可转发",
                )
                self._record_event(drop)
                drops.append(drop.as_dict())
                return self._result(seq, ingress=in_port.number, vlan=vlan_now,
                                    transmits=[], drops=drops)

            for out_port in egress_ports:
                frame = PendingFrame(
                    seq=seq, vlan=vlan_now, src=src, dst=dst,
                    ingress=in_port.number, kind=kind,
                )
                if len(out_port.queue) >= self.queue_limit:
                    drop = DropEvent(
                        seq=seq,
                        vlan=out_port.vlan,
                        src=src,
                        dst=dst,
                        ingress=in_port.number,
                        reason="queue_full",
                        detail=(
                            f"出口 {out_port.number} 队列已满 "
                            f"({len(out_port.queue)}/{self.queue_limit})"
                        ),
                    )
                    self._record_event(drop)
                    drops.append(drop.as_dict())
                    continue
                if out_port.paused:
                    out_port.queue.append(frame)
                else:
                    transmits.append(self._emit(out_port, frame).as_dict())

            return self._result(seq, ingress=in_port.number, vlan=vlan_now,
                                transmits=transmits, drops=drops)

    @staticmethod
    def _result(seq: int, *, ingress: int, vlan: int, transmits, drops) -> dict:
        return {
            "seq": seq,
            "ingress": ingress,
            "vlan": vlan,
            "transmits": transmits,
            "drops": drops,
        }

    def _emit(self, port: Port, frame: PendingFrame) -> TransmitEvent:
        event = TransmitEvent(
            seq=frame.seq,
            egress=port.number,
            vlan=port.vlan,
            src=frame.src,
            dst=frame.dst,
            ingress=frame.ingress,
            kind=frame.kind,
        )
        self._record_event(event)
        return event

    # ------------------------------------------------------------- port ops
    def set_paused(self, port: int, paused: bool) -> dict:
        with self.lock:
            p = self._require_port(parse_port(port))
            p.paused = bool(paused)
            released: list[dict] = []
            if not p.paused:
                # Release drains everything, oldest first.
                while p.queue:
                    released.append(self._emit(p, p.queue.popleft()).as_dict())
            return {"port": p.as_dict(self.queue_limit), "released": released}

    def set_vlan(self, port: int, vlan) -> dict:
        with self.lock:
            p = self._require_port(parse_port(port))
            new_vlan = parse_vlan(vlan)
            old_vlan = p.vlan
            if new_vlan == old_vlan:
                return {
                    "port": p.as_dict(self.queue_limit),
                    "old_vlan": old_vlan,
                    "new_vlan": new_vlan,
                    "changed": False,
                    "invalidated_fdb": 0,
                    "discarded_pending": 0,
                    "work": 0,
                }
            # 1. Drop learned records that point at this port. Its index holds
            #    exactly those keys, so other ports' records are never scanned.
            invalidated = self._invalidate_port(p.number)
            # 2. Discard frames queued on this port; queue slots are freed.
            discarded = len(p.queue)
            while p.queue:
                frame = p.queue.popleft()
                self._record_event(
                    DropEvent(
                        seq=frame.seq,
                        vlan=frame.vlan,
                        src=frame.src,
                        dst=frame.dst,
                        ingress=frame.ingress,
                        reason="port_rehomed",
                        detail=(
                            f"端口 {p.number} 从 VLAN {old_vlan} 改到 VLAN {new_vlan}，"
                            "待发帧作废"
                        ),
                    )
                )
            # 3. Re-home the port.
            p.vlan = new_vlan
            work = invalidated + discarded
            self.rehome_work[p.number] = work
            return {
                "port": p.as_dict(self.queue_limit),
                "old_vlan": old_vlan,
                "new_vlan": new_vlan,
                "changed": True,
                "invalidated_fdb": invalidated,
                "discarded_pending": discarded,
                "work": work,
            }

    def reset(self, port_vlans: dict[int, int] | None = None) -> dict:
        with self.lock:
            if port_vlans is None:
                port_vlans = dict(self.initial_layout)
            fresh = Switch(
                port_vlans,
                queue_limit=self.queue_limit,
                event_log_limit=self.event_log_limit,
            )
            self.ports = fresh.ports
            self.fdb = fresh.fdb
            self._port_macs = fresh._port_macs
            self.initial_layout = fresh.initial_layout
            self._seq = 0
            self.events = []
            self.drops = []
            self.rehome_work = {}
            return self._snapshot_locked()

    # --------------------------------------------------------------- snapshot
    def snapshot(self) -> dict:
        with self.lock:
            return self._snapshot_locked()

    def _snapshot_locked(self) -> dict:
        fdb = [
            {"vlan": vlan, "mac": mac, "port": port}
            for (vlan, mac), port in sorted(self.fdb.items())
        ]
        return {
            "ports": [p.as_dict(self.queue_limit) for p in self.ports.values()],
            "fdb": fdb,
            "queue_limit": self.queue_limit,
            "events": [e.as_dict() for e in self.events],
            "drops": [d.as_dict() for d in self.drops],
            "seq": self._seq,
            "rehome_work": dict(self.rehome_work),
        }
