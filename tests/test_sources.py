"""The source table: who was heard, how often, first and last.

Pure: plain tuples, no socket, no Kafka, no metrics client. The last tests
read the service's source as text, so they need none of its dependencies.
"""
from __future__ import annotations

import ast
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import sources  # noqa: E402
from sources import DECLARED, NOT_DECLARED, UNDECLARED  # noqa: E402


def _rows(table):
    return {(r.site, r.app): r for r in table.snapshot().rows}


# --------------------------------------------------------------------------
# Counting
# --------------------------------------------------------------------------
def test_the_first_pdu_makes_a_row_with_first_and_last_the_same():
    t = sources.SourceTable()
    t.observe(1, 2, 100.0)
    assert t.snapshot().rows == (sources.SourceRow(1, 2, 100.0, 100.0, 1, NOT_DECLARED),)


def test_later_pdus_count_and_move_last_seen_only():
    t = sources.SourceTable()
    for now in (100.0, 101.5, 107.25):
        t.observe(1, 2, now)
    row = _rows(t)[(1, 2)]
    assert (row.first_seen, row.last_seen, row.count) == (100.0, 107.25, 3)


def test_last_seen_never_moves_back_and_first_seen_never_moves():
    t = sources.SourceTable()
    t.observe(1, 2, 100.0)
    t.observe(1, 2, 90.0)  # the clock stepped back
    row = _rows(t)[(1, 2)]
    assert (row.first_seen, row.last_seen, row.count) == (100.0, 100.0, 2)


def test_site_and_application_are_not_interchangeable():
    t = sources.SourceTable()
    t.observe(1, 2, 1.0)
    t.observe(2, 1, 2.0)
    t.observe(1, 2, 3.0)
    rows = _rows(t)
    assert rows[(1, 2)].count == 2 and rows[(2, 1)].count == 1


def test_observe_answers_nothing_so_a_caller_cannot_decide_on_it():
    t = sources.SourceTable(max_sources=1)
    assert t.observe(1, 2, 1.0) is None
    assert t.observe(1, 2, 2.0) is None
    assert t.observe(9, 9, 3.0) is None  # no room: still nothing


# --------------------------------------------------------------------------
# The bound
# --------------------------------------------------------------------------
def test_the_default_bound_is_256():
    assert sources.MAX_SOURCES == 256
    t = sources.SourceTable()
    for app in range(300):
        t.observe(1, app, float(app))
    snap = t.snapshot()
    assert len(snap.rows) == 256
    assert snap.overflow == {NOT_DECLARED: 44}


def test_256_pairs_fit_with_no_overflow_and_the_257th_overflows_by_one():
    t = sources.SourceTable()
    for app in range(256):
        t.observe(1, app, 1.0)
    snap = t.snapshot()
    assert len(snap.rows) == 256
    assert snap.overflow == {NOT_DECLARED: 0}
    t.observe(1, 256, 2.0)
    snap = t.snapshot()
    assert len(snap.rows) == 256
    assert snap.overflow == {NOT_DECLARED: 1}
    assert (1, 256) not in {(r.site, r.app) for r in snap.rows}
    # A pair that holds a row still counts with the table full.
    t.observe(1, 255, 3.0)
    snap = t.snapshot()
    assert snap.overflow == {NOT_DECLARED: 1}
    assert snap.rows[-1] == sources.SourceRow(1, 255, 1.0, 3.0, 2, NOT_DECLARED)


def test_a_pair_with_no_room_is_counted_as_overflow_and_gets_no_row():
    t = sources.SourceTable(max_sources=2)
    t.observe(1, 1, 1.0)
    t.observe(1, 2, 2.0)
    t.observe(1, 3, 3.0)
    t.observe(1, 3, 4.0)
    snap = t.snapshot()
    assert [(r.site, r.app) for r in snap.rows] == [(1, 1), (1, 2)]
    assert snap.overflow == {NOT_DECLARED: 2}


def test_a_flood_of_new_pairs_never_pushes_an_early_row_out():
    t = sources.SourceTable(max_sources=3)
    for app in (1, 2, 3):
        t.observe(7, app, 1.0)
    for n in range(5000):
        t.observe(n % 65536, 60000, 2.0)
    for app in (1, 2, 3):
        t.observe(7, app, 3.0)
    rows = _rows(t)
    assert sorted(rows) == [(7, 1), (7, 2), (7, 3)]
    assert all(r.count == 2 and r.last_seen == 3.0 for r in rows.values())
    assert t.snapshot().overflow == {NOT_DECLARED: 5000}


def test_a_full_table_still_counts_the_pairs_it_holds():
    t = sources.SourceTable(max_sources=1)
    t.observe(1, 1, 1.0)
    t.observe(2, 2, 2.0)
    t.observe(1, 1, 3.0)
    assert _rows(t)[(1, 1)].count == 2


@pytest.mark.parametrize("bad", [0, -1, True, False, "5", 1.5, None])
def test_a_bound_that_is_not_a_whole_number_above_zero_is_refused(bad):
    with pytest.raises(ValueError):
        sources.SourceTable(max_sources=bad)


# --------------------------------------------------------------------------
# The snapshot
# --------------------------------------------------------------------------
def test_the_snapshot_is_ordered_by_site_then_application():
    t = sources.SourceTable()
    for site, app in ((9, 1), (1, 9), (1, 2), (10, 0)):
        t.observe(site, app, 1.0)
    assert [(r.site, r.app) for r in t.snapshot().rows] == [(1, 2), (1, 9), (9, 1), (10, 0)]


def test_changing_a_snapshot_changes_nothing_in_the_table():
    t = sources.SourceTable(max_sources=1)
    t.observe(1, 1, 1.0)
    t.observe(2, 2, 1.0)
    snap = t.snapshot()
    snap.overflow[NOT_DECLARED] = 999
    snap.overflow["made_up"] = 1
    assert t.snapshot().overflow == {NOT_DECLARED: 1}
    assert t.snapshot().rows == snap.rows and t.snapshot().rows is not snap.rows


def test_a_snapshot_taken_while_another_thread_counts_is_whole():
    t = sources.SourceTable(max_sources=64)
    stop = threading.Event()
    faults: list[BaseException] = []

    def reader():
        try:
            while not stop.is_set():
                snap = t.snapshot()
                assert len(snap.rows) <= 64
                assert all(r.count >= 1 and r.last_seen >= r.first_seen for r in snap.rows)
        except BaseException as exc:  # noqa: BLE001 - reported below
            faults.append(exc)

    thread = threading.Thread(target=reader)
    thread.start()
    try:
        for n in range(20000):
            t.observe(n % 100, n % 7, float(n))
    finally:
        stop.set()
        thread.join(timeout=10)
    assert not thread.is_alive() and faults == []
    snap = t.snapshot()
    assert sum(r.count for r in snap.rows) + snap.overflow[NOT_DECLARED] == 20000


class _WatchedLock:
    """Stands in for the table's lock and says whether it is held."""

    def __init__(self) -> None:
        self.held = False
        self.entered = 0

    def __enter__(self):
        self.held = True
        self.entered += 1
        return self

    def __exit__(self, *_exc) -> None:
        self.held = False


class _RowsOnlyUnderLock(dict):
    """A rows mapping that refuses to be read or written with the lock free."""

    lock: _WatchedLock

    def _check(self) -> None:
        assert self.lock.held, "rows touched without the lock"

    def get(self, *a):
        self._check()
        return super().get(*a)

    def __setitem__(self, k, v) -> None:
        self._check()
        super().__setitem__(k, v)

    def __len__(self) -> int:
        self._check()
        return super().__len__()

    def items(self):
        self._check()
        return super().items()


def test_rows_are_read_and_written_only_with_the_lock_held():
    table = sources.SourceTable(max_sources=2)
    lock = _WatchedLock()
    rows = _RowsOnlyUnderLock()
    rows.lock = lock
    table._lock, table._rows = lock, rows
    for app in (1, 1, 2, 3):
        table.observe(1, app, 5.0)
    assert lock.entered == 4 and not lock.held
    lock.held = True
    assert len(rows) == 2
    lock.held = False
    snap = table.snapshot()
    assert lock.entered == 5 and not lock.held
    assert [(r.app, r.count) for r in snap.rows] == [(1, 2), (2, 1)]
    assert snap.overflow == {NOT_DECLARED: 1}


# --------------------------------------------------------------------------
# Declared sources
# --------------------------------------------------------------------------
NON_ASSET = frozenset({(5, 9, None), (None, 40, None), (1, 4, 2)})


@pytest.mark.parametrize("non_asset", [frozenset(), NON_ASSET])
def test_with_no_admit_list_nothing_is_declared(non_asset):
    assert sources.declared_sources(None, non_asset) is None


def test_an_admit_list_declares_the_pairs_its_ids_carry():
    d = sources.declared_sources(frozenset({"dis:1:2:3", "dis:1:2:4", "dis:7:1:1"}))
    assert d.names(1, 2) and d.names(7, 1)
    assert not d.names(2, 1) and not d.names(1, 3) and not d.names(1, 7)


def test_the_non_asset_list_declares_its_pairs_under_an_admit_list():
    d = sources.declared_sources(frozenset({"dis:1:1:1"}), NON_ASSET)
    assert d.names(5, 9)                       # a listed pair
    assert d.names(123, 40) and d.names(0, 40)  # any site, application 40
    assert d.names(1, 4)                       # listed for one kind: the pair is expected
    assert not d.names(9, 5) and not d.names(5, 40 + 1) and not d.names(40, 5)


def test_an_empty_admit_list_compares_and_declares_only_the_non_asset_pairs():
    d = sources.declared_sources(frozenset(), NON_ASSET)
    assert d is not None
    assert d.names(5, 9) and not d.names(1, 1)


@pytest.mark.parametrize("bad", ["dis:1:2", "dis:1:2:3:4", "DIS:1:2:3", "dis:a:2:3",
                                 "MARKER-urn-text", 5, None, ("dis:1:2:3",)])
def test_an_admitted_id_of_the_wrong_shape_is_refused_without_quoting_it(bad):
    with pytest.raises(ValueError) as exc:
        sources.declared_sources(frozenset({"dis:1:1:1", bad}))
    assert "MARKER" not in str(exc.value)
    assert str(exc.value) == "an admitted id is not dis:<site>:<app>:<entity>"


def test_with_nothing_declared_every_row_reads_not_declared_and_never_yes_or_no():
    t = sources.SourceTable(None, max_sources=2)
    for app in (1, 2, 3):
        t.observe(1, app, 1.0)
    snap = t.snapshot()
    assert {r.declared for r in snap.rows} == {NOT_DECLARED}
    assert snap.overflow == {NOT_DECLARED: 1}  # no "yes" or "no" key at all


def test_under_a_declaration_rows_read_yes_or_no_and_never_not_declared():
    d = sources.declared_sources(frozenset({"dis:1:1:1"}), frozenset({(None, 40, None)}))
    t = sources.SourceTable(d)
    t.observe(1, 1, 1.0)
    t.observe(3, 40, 1.0)
    t.observe(9, 9, 1.0)
    rows = _rows(t)
    assert rows[(1, 1)].declared == DECLARED
    assert rows[(3, 40)].declared == DECLARED
    assert rows[(9, 9)].declared == UNDECLARED
    assert t.snapshot().overflow == {DECLARED: 0, UNDECLARED: 0}


def test_overflow_under_a_declaration_is_counted_by_yes_and_no():
    d = sources.declared_sources(frozenset({"dis:1:1:1", "dis:1:2:1"}))
    t = sources.SourceTable(d, max_sources=1)
    t.observe(8, 8, 1.0)            # takes the only row
    t.observe(1, 1, 2.0)            # declared, no room
    t.observe(1, 2, 2.0)            # declared, no room
    t.observe(9, 9, 2.0)            # undeclared, no room
    assert t.snapshot().overflow == {DECLARED: 2, UNDECLARED: 1}


def test_the_three_words_are_distinct_and_none_is_a_number():
    words = {DECLARED, UNDECLARED, NOT_DECLARED}
    assert words == {"yes", "no", "not_declared"}
    for word in words:
        with pytest.raises(ValueError):
            float(word)


# --------------------------------------------------------------------------
# The module is pure, and the service only writes to the table
# --------------------------------------------------------------------------
def _imports(tree):
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            out.add((node.module or "").split(".")[0])
    return out


def test_the_module_imports_nothing_but_the_standard_library():
    tree = ast.parse((ROOT / "sources.py").read_text(encoding="utf-8"))
    assert _imports(tree) == {"__future__", "re", "threading", "typing"}


def _service():
    return ast.parse((ROOT / "dis_ingestor.py").read_text(encoding="utf-8"))


def _owners(tree, wanted):
    """Top-level definitions whose body mentions the name `wanted`."""
    owners = []
    for node in tree.body:
        for sub in ast.walk(node):
            if isinstance(sub, ast.Name) and sub.id == wanted:
                owners.append(getattr(node, "name", type(node).__name__))
    return owners


def test_the_service_reads_the_table_only_to_serve_it():
    owners = _owners(_service(), "DIS_SOURCES")
    assert sorted(set(owners)) == ["Assign", "_SourceCollector", "_note_source"]
    assert owners.count("Assign") == 1  # the one place it is made


def test_the_service_counts_a_source_in_two_places_and_uses_no_answer():
    tree = _service()
    owners = _owners(tree, "_note_source")
    assert sorted(owners) == ["_accept_resupply_received", "_source_dropped"]
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "_note_source"):
            parents = [p for p in ast.walk(tree)
                       if isinstance(p, ast.Expr) and p.value is node]
            assert len(parents) == 1, "the call's answer is used"


def test_counting_a_source_cannot_raise_into_the_receive_path():
    tree = _service()
    fn = next(n for n in tree.body
              if isinstance(n, ast.FunctionDef) and n.name == "_note_source")
    body = [n for n in fn.body if not (isinstance(n, ast.Expr)
                                       and isinstance(n.value, ast.Constant))]
    assert len(body) == 1 and isinstance(body[0], ast.Try)
    handler = body[0].handlers[0]
    assert isinstance(handler.type, ast.Name) and handler.type.id == "Exception"
    assert not any(isinstance(n, ast.Raise) for n in ast.walk(fn))
