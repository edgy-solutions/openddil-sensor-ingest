"""The source table as the sidecar feeds it and serves it.

Every accept path counts the source of its key entity id once, after the site
filter. What the path then decides is the same with the table empty, full or
broken. The scrape shows the table, and reads "not_declared" whenever the
sidecar's settings name no sources.

Pure: PDUs are built and decoded in process. No socket, no Kafka.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

pytest.importorskip("opendis")
from opendis.dis7 import DetonationPdu  # noqa: E402
from prometheus_client import REGISTRY, generate_latest  # noqa: E402
from prometheus_client.parser import text_string_to_metric_families  # noqa: E402

import assign  # noqa: E402
import dis_ingestor  # noqa: E402
import sources  # noqa: E402
from sources import DECLARED, NOT_DECLARED, UNDECLARED  # noqa: E402


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_pdus = _load("_source_wiring_pdus", "tests/entity_filter/test_entity_filter.py")
_rules = _load("_source_wiring_rules", "tests/assignment/test_assignment.py")

FAMILIES = ("dis_source_pdus", "dis_source_first_seen_timestamp_seconds",
            "dis_source_last_seen_timestamp_seconds", "dis_source_table_overflow")


def _table(declared=None, max_sources: int = sources.MAX_SOURCES):
    return mock.patch.object(dis_ingestor, "DIS_SOURCES",
                             sources.SourceTable(declared, max_sources))


def _rows():
    return {(r.site, r.app): r for r in dis_ingestor.DIS_SOURCES.snapshot().rows}


def _filtered(reason: str) -> float:
    return dis_ingestor.DIS_PDUS_FILTERED.labels(reason=reason)._value.get()


def _stub(field: str, site: int, app: int):
    return SimpleNamespace(**{field: SimpleNamespace(siteID=site, applicationID=app, entityID=1)})


def _detonation_pdu(firing: tuple[int, int, int], target: tuple[int, int, int]) -> DetonationPdu:
    pdu = DetonationPdu()
    pdu.firingEntityID = _pdus._entity_id(*firing)
    pdu.targetEntityID = _pdus._entity_id(*target)
    return pdu


# Each path, a PDU whose KEY entity id is (1, 21) and whose other entity id,
# where it has one, is (1, 99): a path keyed on the wrong field counts 1:99.
PATHS = {
    "entity_state": lambda site_id, admitted: dis_ingestor._accept_entity_state(
        _pdus._entity_state_pdu(1, 21, 5), site_id, admitted),
    "emission": lambda site_id, admitted: dis_ingestor._accept_emission(
        _stub("emittingEntityID", 1, 21), site_id, admitted),
    "data": lambda site_id, admitted: dis_ingestor._accept_data(
        _stub("originatingEntityID", 1, 21), site_id, admitted),
    "remove_entity": lambda site_id, admitted: dis_ingestor._accept_remove_entity(
        _pdus._remove_entity_pdu((1, 99, 9), (1, 21, 5)), site_id, admitted),
    "fire": lambda site_id, admitted: dis_ingestor._accept_effector(
        _pdus._fire_pdu((1, 21, 5), (1, 99, 9)), site_id, admitted),
    # Fire and detonation share one accept function, keyed on the firing id.
    "detonation": lambda site_id, admitted: dis_ingestor._accept_effector(
        _detonation_pdu((1, 21, 5), (1, 99, 9)), site_id, admitted),
    "event_report": lambda site_id, admitted: dis_ingestor._accept_event_report(
        _pdus._event_report_pdu((1, 21, 5), (1, 99, 9)), site_id, admitted),
    "resupply": lambda site_id, admitted: dis_ingestor._accept_resupply_received(
        {"launcher_urn": "dis:1:21:5"}, site_id, admitted),
}


# --------------------------------------------------------------------------
# Every path counts its key source once, after the site filter
# --------------------------------------------------------------------------
@pytest.mark.parametrize("path", sorted(PATHS))
def test_each_path_counts_the_key_source_once(path):
    with _table():
        assert PATHS[path](None, None) is True
        rows = _rows()
    assert sorted(rows) == [(1, 21)]
    assert rows[(1, 21)].count == 1


@pytest.mark.parametrize("path", sorted(PATHS))
def test_a_pdu_the_site_filter_drops_is_not_counted(path):
    before = _filtered("site")
    with _table():
        assert PATHS[path](2, None) is False
        assert _rows() == {}
    assert _filtered("site") - before == 1


@pytest.mark.parametrize("path", sorted(PATHS))
def test_a_declared_non_asset_source_is_counted_and_still_dropped(path):
    before = _filtered("non_asset_source")
    with _table(), _pdus._with_sources("1:21"):
        assert PATHS[path](1, None) is False
        rows = _rows()
    assert rows[(1, 21)].count == 1
    assert _filtered("non_asset_source") - before == 1


@pytest.mark.parametrize("path", sorted(PATHS))
def test_a_source_the_admit_list_then_drops_was_counted_first(path):
    with _table():
        assert PATHS[path](1, frozenset({"dis:1:50:1"})) is False
        assert _rows()[(1, 21)].count == 1


def test_the_seven_accept_functions_are_the_ones_named_here():
    """Eight kinds of input reach the source rule through seven accept
    functions: fire and detonation share _accept_effector."""
    assert sorted(PATHS) == ["data", "detonation", "emission", "entity_state", "event_report",
                             "fire", "remove_entity", "resupply"]
    with _table():
        assert PATHS["fire"](None, None) is True
        assert PATHS["detonation"](None, None) is True
        rows = _rows()
    assert sorted(rows) == [(1, 21)] and rows[(1, 21)].count == 2


def test_the_time_stored_is_the_wall_clock():
    with _table(), mock.patch.object(dis_ingestor.time, "time", side_effect=[1700000000.5, 1700000009.0]):
        PATHS["emission"](None, None)
        PATHS["emission"](None, None)
        row = _rows()[(1, 21)]
    assert (row.first_seen, row.last_seen, row.count) == (1700000000.5, 1700000009.0, 2)


# --------------------------------------------------------------------------
# Counting decides nothing
# --------------------------------------------------------------------------
class _Broken:
    def observe(self, *_a):
        raise RuntimeError("MARKER-table-fault")

    def snapshot(self):
        return sources.Snapshot((), {NOT_DECLARED: 0})


def _decisions(site_id, admitted, non_asset=""):
    with _pdus._with_sources(non_asset):
        return {path: PATHS[path](site_id, admitted) for path in sorted(PATHS)}


@pytest.mark.parametrize("site_id,admitted,non_asset", [
    (None, None, ""),
    (1, None, ""),
    (2, None, ""),
    (1, frozenset({"dis:1:21:5"}), ""),
    (1, frozenset({"dis:1:50:1"}), ""),
    (1, None, "1:21"),
    (1, None, "*:21"),
])
def test_what_a_path_decides_is_the_same_with_the_table_empty_full_or_broken(
        site_id, admitted, non_asset):
    with _table():
        empty = _decisions(site_id, admitted, non_asset)
    full = sources.SourceTable(max_sources=1)
    full.observe(60000, 60000, 1.0)
    with mock.patch.object(dis_ingestor, "DIS_SOURCES", full):
        with_full = _decisions(site_id, admitted, non_asset)
    undeclared = sources.SourceTable(sources.declared_sources(frozenset({"dis:8:8:8"})))
    with mock.patch.object(dis_ingestor, "DIS_SOURCES", undeclared):
        with_undeclared = _decisions(site_id, admitted, non_asset)
    with mock.patch.object(dis_ingestor, "DIS_SOURCES", _Broken()):
        with_broken = _decisions(site_id, admitted, non_asset)
    assert empty == with_full == with_undeclared == with_broken


def test_a_fault_in_the_table_is_counted_and_never_raised(caplog):
    counter = dis_ingestor.DIS_SOURCE_NOTE_ERRORS
    before = counter._value.get()
    with mock.patch.object(dis_ingestor, "DIS_SOURCES", _Broken()), caplog.at_level(0):
        assert PATHS["entity_state"](None, None) is True
        assert PATHS["resupply"](None, None) is True
    assert counter._value.get() - before == 2
    # Nothing of the fault is logged: not its text, and no traceback either.
    assert "MARKER" not in caplog.text
    assert [r for r in caplog.records if r.exc_info] == []


# --------------------------------------------------------------------------
# Which settings name sources
# --------------------------------------------------------------------------
def test_an_admit_list_names_its_sources_and_the_non_asset_ones():
    entity_filter = dis_ingestor._build_entity_filter("dis:1:1:1 dis:1:2:7", "")
    non_asset = dis_ingestor._parse_non_asset_sources("*:40 5:9:2")
    declared = dis_ingestor._declared_sources(entity_filter, non_asset)
    assert declared.names(1, 1) and declared.names(1, 2)
    assert declared.names(77, 40) and declared.names(5, 9)
    assert not declared.names(1, 3) and not declared.names(9, 5)


def _no_compare_filters():
    deny = dis_ingestor._build_entity_filter("", "dis:1:1:1,dis:1:1:2")
    # The rules parser needs this edge's identity; name one here so the case
    # does not lean on a default in the module.
    with mock.patch.object(dis_ingestor, "OPENDDIL_EDGE_ID", "edge-a"):
        rules = dis_ingestor._build_entity_filter("", "", _rules.RULES_JSON, "edge-b")
    assert isinstance(deny, dis_ingestor.DenyFilter)
    assert isinstance(rules, assign.AssignmentFilter)
    return {"deny_list": deny, "assignment_rules": rules, "no_filter": None}


NO_COMPARE = sorted(_no_compare_filters())


@pytest.mark.parametrize("case", NO_COMPARE)
@pytest.mark.parametrize("non_asset", ["", "*:40 1:21"])
def test_a_deny_list_rules_or_no_filter_name_no_sources(case, non_asset):
    entity_filter = _no_compare_filters()[case]
    assert dis_ingestor._declared_sources(
        entity_filter, dis_ingestor._parse_non_asset_sources(non_asset)) is None


def test_the_table_made_at_import_compares_nothing_when_no_list_is_set():
    # The test process sets none of the filter variables.
    assert dis_ingestor.DIS_ADMITTED_ENTITY_IDS is None
    snap = dis_ingestor.DIS_SOURCES.snapshot()
    assert set(snap.overflow) == {NOT_DECLARED}
    assert {r.declared for r in snap.rows} <= {NOT_DECLARED}


# --------------------------------------------------------------------------
# The scrape
# --------------------------------------------------------------------------
def _scrape():
    """{family: {frozenset(labels): value}} for the four source families."""
    out = {name: {} for name in FAMILIES}
    text = generate_latest(REGISTRY).decode("utf-8")
    for family in text_string_to_metric_families(text):
        for sample in family.samples:
            for name in FAMILIES:
                if sample.name in (name, name + "_total"):
                    out[name][frozenset(sample.labels.items())] = sample.value
    return out, text


def _labels(**kw):
    return frozenset(kw.items())


def test_the_scrape_shows_each_source_with_its_count_times_and_word():
    declared = sources.declared_sources(frozenset({"dis:1:21:5"}))
    times = [1700000000.0, 1700000002.0, 1700000005.0]
    with _table(declared), mock.patch.object(dis_ingestor.time, "time", side_effect=times):
        PATHS["entity_state"](None, None)
        PATHS["fire"](None, None)
        dis_ingestor._source_dropped(SimpleNamespace(siteID=9, applicationID=9))
        got, text = _scrape()
    assert got["dis_source_pdus"] == {
        _labels(source="1:21", declared=DECLARED): 2.0,
        _labels(source="9:9", declared=UNDECLARED): 1.0,
    }
    assert got["dis_source_first_seen_timestamp_seconds"] == {
        _labels(source="1:21"): 1700000000.0, _labels(source="9:9"): 1700000005.0}
    assert got["dis_source_last_seen_timestamp_seconds"] == {
        _labels(source="1:21"): 1700000002.0, _labels(source="9:9"): 1700000005.0}
    assert got["dis_source_table_overflow"] == {
        _labels(declared=DECLARED): 0.0, _labels(declared=UNDECLARED): 0.0}
    assert f'declared="{NOT_DECLARED}"' not in text
    for name in FAMILIES:
        assert text.count(f"# HELP {name}") == 1


@pytest.mark.parametrize("case", NO_COMPARE)
def test_each_no_compare_case_reads_not_declared_on_every_series_and_never_zero(case):
    """With a deny list, assignment rules or no filter, nothing is compared.
    The scrape says so in words: there is no "no" series reading 0, and no
    "yes" series, for a reader to take as "no undeclared source was seen"."""
    entity_filter = _no_compare_filters()[case]
    declared = dis_ingestor._declared_sources(
        entity_filter, dis_ingestor._parse_non_asset_sources("*:40"))
    with _table(declared, max_sources=2):
        for app in (21, 40, 77):
            dis_ingestor._source_dropped(SimpleNamespace(siteID=1, applicationID=app))
        got, text = _scrape()
    assert got["dis_source_pdus"] == {
        _labels(source="1:21", declared=NOT_DECLARED): 1.0,
        _labels(source="1:40", declared=NOT_DECLARED): 1.0,
    }
    assert got["dis_source_table_overflow"] == {_labels(declared=NOT_DECLARED): 1.0}
    assert f'declared="{DECLARED}"' not in text
    assert f'declared="{UNDECLARED}"' not in text


def test_an_empty_table_still_serves_its_families_and_no_source_series():
    with _table():
        got, text = _scrape()
    assert got["dis_source_pdus"] == {}
    assert got["dis_source_table_overflow"] == {_labels(declared=NOT_DECLARED): 0.0}
    for name in FAMILIES:
        assert text.count(f"# HELP {name}") == 1


def test_at_the_default_bound_256_sources_are_served_and_the_257th_is_overflow():
    with _table():
        for app in range(256):
            dis_ingestor._source_dropped(SimpleNamespace(siteID=3, applicationID=app))
        got, _text = _scrape()
        assert len(got["dis_source_pdus"]) == 256
        assert got["dis_source_table_overflow"] == {_labels(declared=NOT_DECLARED): 0.0}
        dis_ingestor._source_dropped(SimpleNamespace(siteID=3, applicationID=256))
        got, _text = _scrape()
    assert len(got["dis_source_pdus"]) == 256
    assert _labels(source="3:256", declared=NOT_DECLARED) not in got["dis_source_pdus"]
    assert got["dis_source_table_overflow"] == {_labels(declared=NOT_DECLARED): 1.0}


def test_a_full_table_serves_at_most_its_bound_in_source_series():
    with _table(max_sources=4):
        for app in range(50):
            dis_ingestor._source_dropped(SimpleNamespace(siteID=3, applicationID=app))
        got, _text = _scrape()
    assert len(got["dis_source_pdus"]) == 4
    assert got["dis_source_table_overflow"] == {_labels(declared=NOT_DECLARED): 46.0}
