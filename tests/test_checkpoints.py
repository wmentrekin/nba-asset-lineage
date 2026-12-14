"""Tests for the 2025-26 checkpoint check (E9) and for curated pick-only trades."""

import dataclasses
import datetime as dt

import pytest

from lineage.derive import build_graph, load_checkpoints
from lineage.events import CuratedEventsError, PickIn, PickOut, PickTradeEntry
from lineage.timeline import build_timelines
from lineage.validate import validate_graph
from tests.conftest import DATA_DIR


@pytest.fixture
def checkpoints():
    return load_checkpoints(DATA_DIR)


@pytest.fixture
def graph(feed_payload, resolvable_inputs):
    snapshot, curated, corrections = resolvable_inputs
    return build_graph(feed_payload, snapshot, curated, corrections)


def _e9(graph, resolvable_inputs, checkpoints):
    snapshot, curated, _ = resolvable_inputs
    return [f for f in validate_graph(graph, snapshot, curated, checkpoints) if f.code == "E9"]


def test_the_checkpoint_is_the_2025_26_opening_night(checkpoints):
    assert [(c.season, c.as_of) for c in checkpoints] == [("2025-26", dt.date(2025, 10, 22))]


def test_the_derived_graph_matches_the_2025_26_checkpoint(
    graph, resolvable_inputs, checkpoints
):
    assert _e9(graph, resolvable_inputs, checkpoints) == []


def test_a_missing_checkpoint_pick_is_an_e9_error(graph, resolvable_inputs, checkpoints):
    # Drop the deal that brought 2025-R1-POR in: Memphis would still hold ORL's 2028 first.
    graph.movements = [m for m in graph.movements if m.transaction_id != "Deal-2025-06-25-1"]

    messages = [f.message for f in _e9(graph, resolvable_inputs, checkpoints)]

    assert any("2028-R1-ORL" in message for message in messages)
    assert all(message.startswith("checkpoint 2025-26 (2025-10-22): ") for message in messages)


def test_a_contract_type_mismatch_is_an_e9_error(graph, resolvable_inputs, checkpoints):
    morant = next(
        m for m in graph.movements if m.transaction_id == "OPENING-2024-25" and m.asset_id == "1629630"
    )
    graph.movements[graph.movements.index(morant)] = dataclasses.replace(
        morant, contract_type="two_way"
    )

    findings = _e9(graph, resolvable_inputs, checkpoints)

    assert [f.level for f in findings] == ["error"]
    assert "1629630" in findings[0].message or "Ja Morant" in findings[0].message


def test_no_checkpoints_means_no_e9(graph, resolvable_inputs):
    assert _e9(graph, resolvable_inputs, ()) == []


def test_a_pick_only_trade_becomes_a_trade_node_with_both_sides(graph):
    node = next(t for t in graph.transactions if t.id == "Deal-2025-06-25-1")
    movements = {
        m.asset_id: (m.from_holder, m.to_holder)
        for m in graph.movements
        if m.transaction_id == node.id
    }

    assert node.kind == "trade"
    assert node.source_key == "events"
    assert node.group_key is None
    assert node.counterparties == ["POR"]
    assert node.description.startswith("Pick-only trade with POR: received 2025-R1-POR")
    assert movements == {
        "2025-R1-POR": ("POR", "MEM"),
        "2025-R1-ORL": ("MEM", "POR"),
        "2027-R2-ATL": ("MEM", "POR"),
        "2028-R1-ORL": ("MEM", "POR"),
        "2028-R2-SAC": ("MEM", "POR"),
    }


def test_a_same_day_deal_precedes_the_selection_that_uses_its_pick(graph):
    ids = [t.id for t in graph.transactions]

    assert ids.index("Deal-2025-06-25-1") < ids.index("Draft-2025-06-25-2025-R1-POR")
    assert ids.index("Deal-2026-06-23-1") < ids.index("Deal-2026-06-23-2")
    assert ids.index("Deal-2026-06-23-2") < ids.index("Draft-2026-06-23-2026-R1-MIN")
    # The PHI first arrives in the first deal and leaves in the second, on the same day.
    phi = build_timelines(graph.movements)[("pick", "2026-R1-PHI")]
    assert [(s.from_node, s.holder) for s in phi] == [
        ("Deal-2026-06-23-1", "MEM"),
        ("Deal-2026-06-23-2", "DET"),
    ]


def test_pick_trade_footnotes_land_in_the_node_note(graph):
    node = next(t for t in graph.transactions if t.id == "Deal-2026-06-23-1")

    assert node.note.startswith("footnotes: ")


def test_a_pick_only_trade_that_moves_nothing_fails_loudly(feed_payload, resolvable_inputs):
    snapshot, curated, corrections = resolvable_inputs
    curated.pick_trades.append(
        PickTradeEntry(id="Deal-2026-08-01-1", date=dt.date(2026, 8, 1), counterparty="BOS")
    )

    with pytest.raises(CuratedEventsError, match="moves no picks"):
        build_graph(feed_payload, snapshot, curated, corrections)


def test_a_pick_only_trade_of_an_unheld_pick_breaks_the_chain(feed_payload, resolvable_inputs):
    snapshot, curated, corrections = resolvable_inputs
    curated.pick_trades.append(
        PickTradeEntry(
            id="Deal-2026-08-01-1",
            date=dt.date(2026, 8, 1),
            counterparty="BOS",
            picks_in=[PickIn(pick_id="2032-R2-BOS", from_holder="BOS")],
            picks_out=[PickOut(pick_id="2025-R1-MEM", to_holder="BOS")],
        )
    )
    graph = build_graph(feed_payload, snapshot, curated, corrections)

    findings = validate_graph(graph, snapshot, curated)

    assert any(f.code == "E1" and "2025-R1-MEM" in f.message for f in findings)
