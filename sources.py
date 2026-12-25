"""Sources heard by the DIS sidecar: who, how often, first and last.

PURE: no sockets, no Kafka, no prometheus. dis_ingestor.py owns the wiring
and the metrics; this module owns the table, so it is unit-testable with
nothing but tuples.

WHAT A SOURCE IS
----------------
The (site, application) pair of a PDU's key entity id: the same two fields
the non-asset source rule reads. Never the entity number, and never the
sender's network address.

WHY THE TABLE IS BOUNDED AND NEVER EVICTS
-----------------------------------------
Site and application are sixteen bits each, and anyone who can put a
datagram on the exercise network chooses them. The table therefore holds at
most MAX_SOURCES pairs. A pair that finds no room is counted in an overflow
count and gets no row. Rows are never evicted: evicting would let a flood of
made-up pairs push the real sources out, while a full table that keeps its
first rows shows the flood as overflow.

WHAT "DECLARED" MEANS HERE
--------------------------
A sidecar with an admit list has said which entity ids are its own, and so
which sources it expects: a pair is declared when an admitted id carries it,
or when the non-asset source list names it. Only then is a pair compared,
and it reads DECLARED or UNDECLARED. A sidecar with a deny list, assignment
rules or no entity filter has named no sources, so every pair reads
NOT_DECLARED: that is a statement that nothing was compared, not a zero.

THIS MODULE DECIDES NOTHING ABOUT A PDU
---------------------------------------
observe() returns nothing. A caller cannot drop, hold or change a PDU on
what the table holds.
"""
from __future__ import annotations

import re
import threading
from typing import Iterable, NamedTuple

MAX_SOURCES = 256

DECLARED = "yes"
UNDECLARED = "no"
NOT_DECLARED = "not_declared"

_URN_RE = re.compile(r"^dis:(\d+):(\d+):(\d+)$")


class Declared:
    """The sources a sidecar's settings name."""

    __slots__ = ("_pairs", "_any_site_apps")

    def __init__(self, pairs: Iterable[tuple[int, int]],
                 any_site_apps: Iterable[int] = ()) -> None:
        self._pairs = frozenset(pairs)
        self._any_site_apps = frozenset(any_site_apps)

    def names(self, site: int, app: int) -> bool:
        return (site, app) in self._pairs or app in self._any_site_apps


def declared_sources(
    admitted: "frozenset[str] | None",
    non_asset: Iterable[tuple[int | None, int, int | None]] = (),
) -> Declared | None:
    """The declared sources, or None when the sidecar has named none.

    `admitted` is the admit list's entity URNs, or None for a sidecar that
    has no admit list (a deny list, assignment rules, or no entity filter).
    `non_asset` is the non-asset source list: (site, application, kind), with
    site None for any site. A kind-qualified entry names its pair for every
    kind: the question here is whether the source was expected at all.

    A URN of the wrong shape raises ValueError without quoting it.
    """
    if admitted is None:
        return None
    pairs: set[tuple[int, int]] = set()
    any_site_apps: set[int] = set()
    for urn in admitted:
        m = _URN_RE.match(urn) if isinstance(urn, str) else None
        if m is None:
            raise ValueError("an admitted id is not dis:<site>:<app>:<entity>")
        pairs.add((int(m.group(1)), int(m.group(2))))
    for site, app, _kind in non_asset:
        if site is None:
            any_site_apps.add(app)
        else:
            pairs.add((site, app))
    return Declared(pairs, any_site_apps)


class SourceRow(NamedTuple):
    site: int
    app: int
    first_seen: float
    last_seen: float
    count: int
    declared: str


class Snapshot(NamedTuple):
    rows: tuple[SourceRow, ...]
    overflow: dict[str, int]


class SourceTable:
    """At most `max_sources` (site, application) pairs, first come, kept."""

    def __init__(self, declared: Declared | None = None,
                 max_sources: int = MAX_SOURCES) -> None:
        if (isinstance(max_sources, bool) or not isinstance(max_sources, int)
                or max_sources < 1):
            raise ValueError("max_sources must be a whole number above zero")
        self._declared = declared
        self._max = max_sources
        # (site, app) -> [first_seen, last_seen, count, declared state]
        self._rows: dict[tuple[int, int], list] = {}
        states = (NOT_DECLARED,) if declared is None else (DECLARED, UNDECLARED)
        self._overflow: dict[str, int] = dict.fromkeys(states, 0)
        self._lock = threading.Lock()

    def _state(self, site: int, app: int) -> str:
        if self._declared is None:
            return NOT_DECLARED
        return DECLARED if self._declared.names(site, app) else UNDECLARED

    def observe(self, site: int, app: int, now: float) -> None:
        """Count one PDU from (site, app), heard at `now`.

        `now` is seconds since the epoch. Last seen never moves back, so a
        clock stepped backwards leaves it where it was.
        """
        key = (site, app)
        with self._lock:
            row = self._rows.get(key)
            if row is not None:
                row[2] += 1
                if now > row[1]:
                    row[1] = now
                return
            state = self._state(site, app)
            if len(self._rows) >= self._max:
                self._overflow[state] += 1
                return
            self._rows[key] = [now, now, 1, state]

    def snapshot(self) -> Snapshot:
        """A copy, rows ordered by (site, app). Changing it changes nothing."""
        with self._lock:
            rows = tuple(SourceRow(site, app, *row)
                         for (site, app), row in sorted(self._rows.items()))
            return Snapshot(rows, dict(self._overflow))
