"""Tests for contract expiries (signed elsewhere, curated) and the two-way cap (E8)."""

import copy
import datetime as dt

from lineage.derive import build_graph, graph_to_json
from lineage.events import ExpirationEntry
from lineage.timeline import build_timelines
from lineage.validate import validate_graph

JEROME_ATL_ROW = {
    "TEAM_ID": 1610612737.0,
    "GroupSort": "Signing 1149999",
    "PLAYER_ID": 1629660.0,
    "TEAM_SLUG": "hawks",
    "PLAYER_SLUG": "ty-jerome",
    "Additional_Sort": 0.0,
    "TRANSACTION_DATE": "2026-03-20T00:00:00",
    "Transaction_Type": "Signing",
    "TRANSACTION_DESCRIPTION": "Atlanta Hawks signed guard Ty Jerome to a Contract.",
}
RUPERT_ID = "1641712"
# The captured feed carries both rows the two-way cap hinges on: Philadelphia signing Rupert
# on 2026-07-08 (which ends his Memphis two-way on June 30) and Memphis signing Carson
# Cooper to a two-way on 2026-09-28.
RUPERT_PHI_GROUP = "Signing 1153037"


def _build(payload, inputs, rows=(), drop_groups=()):
    snapshot, curated, corrections = inputs
    payload = copy.deepcopy(payload)
    feed_rows = payload["NBA_Player_Movement"]["rows"]
    feed_rows[:] = [row for row in feed_rows if row["GroupSort"] not in drop_groups]
    feed_rows += [dict(row) for row in rows]
    graph = build_graph(payload, snapshot, curated, corrections)
    return graph, validate_graph(graph, snapshot, curated)


def _codes(findings, code):
    return [f for f in findings if f.code == code]


def test_fixture_alone_expires_players_who_signed_elsewhere(feed_payload, resolvable_inputs):
    graph, findings = _build(feed_payload, resolvable_inputs)

    expiries = {
        t.id: (t.occurred_on, t.source_key)
        for t in graph.transactions
        if t.id.startswith("Expire-Contract-")
    }
    june_30_2025 = dt.date(2025, 6, 30)
    assert expiries == {
        "Expire-Contract-1628379-2025": (june_30_2025, "feed"),  # Kennard, ATL
        "Expire-Contract-1628963-2025": (june_30_2025, "feed"),  # WAS
        "Expire-Contract-1630205-2025": (june_30_2025, "events"),  # Lamar Stevens, curated
        "Expire-Contract-1642530-2025": (june_30_2025, "feed"),  # Kawamura, CHI
        "Expire-Contract-1641712-2026": (dt.date(2026, 6, 30), "feed"),  # Rupert, PHI
    }
    assert _codes(findings, "E8") == []
    assert _codes(findings, "W8") == []


def test_rupert_expires_on_june_30_when_philadelphia_signs_him(feed_payload, resolvable_inputs):
    graph, findings = _build(feed_payload, resolvable_inputs)

    expiry = next(t for t in graph.transactions if t.id == "Expire-Contract-1641712-2026")
    assert expiry.kind == "expiry"
    assert expiry.occurred_on == dt.date(2026, 6, 30)
    assert expiry.description == "Contract expired; next signed by PHI on 2026-07-08"
    assert expiry.source_key == "feed"
    movements = [m for m in graph.movements if m.transaction_id == expiry.id]
    assert [(m.asset_id, m.from_holder, m.to_holder, m.contract_type) for m in movements] == [
        (RUPERT_ID, "MEM", "FA", None)
    ]
    assert build_timelines(graph.movements)[("player", RUPERT_ID)][-1].holder == "FA"
    assert [f for f in findings if f.level == "error"] == []
    assert _codes(findings, "W8") == []


def test_in_season_gap_places_the_expiry_on_the_other_teams_date_with_w8(
    feed_payload, resolvable_inputs
):
    graph, findings = _build(feed_payload, resolvable_inputs, [JEROME_ATL_ROW])

    expiry = next(t for t in graph.transactions if t.id == "Expire-Contract-1629660-2026")
    assert expiry.occurred_on == dt.date(2026, 3, 20)
    assert expiry.description == "Contract expired; next signed by ATL on 2026-03-20"
    assert len(_codes(findings, "W8")) == 1
    assert "1629660" in _codes(findings, "W8")[0].message
    assert [f for f in findings if f.level == "error"] == []


def test_rows_about_memphis_from_other_teams_are_ignored(feed_payload, resolvable_inputs):
    row = dict(JEROME_ATL_ROW, Additional_Sort=1610612763.0)

    graph, _ = _build(feed_payload, resolvable_inputs, [row])

    assert "Expire-Contract-1629660-2026" not in {t.id for t in graph.transactions}


def test_curated_expiration_produces_an_expiry(feed_payload, resolvable_inputs):
    snapshot, curated, corrections = resolvable_inputs
    curated = curated.model_copy(
        update={
            "contract_expirations": [
                ExpirationEntry(
                    player_id=1641712,
                    player_name="Rayan Rupert",
                    date=dt.date(2026, 6, 30),
                    footnotes=["Two-way ran out."],
                )
            ]
        }
    )

    graph, _ = _build(
        feed_payload, (snapshot, curated, corrections), drop_groups=[RUPERT_PHI_GROUP]
    )

    expiry = next(t for t in graph.transactions if t.id == "Expire-Contract-1641712-2026")
    assert expiry.description == "Contract expired (curated) Two-way ran out."
    assert expiry.source_key == "events"


def test_curated_wins_over_the_automatic_rule_for_the_same_player_and_year(
    feed_payload, resolvable_inputs
):
    snapshot, curated, corrections = resolvable_inputs
    entry = ExpirationEntry(
        player_id=1641712, player_name="Rayan Rupert", date=dt.date(2026, 6, 29)
    )
    curated = curated.model_copy(update={"contract_expirations": [entry]})

    graph, findings = _build(feed_payload, (snapshot, curated, corrections))

    expiries = [t for t in graph.transactions if t.id.startswith("Expire-Contract-1641712")]
    assert [(t.id, t.occurred_on, t.source_key) for t in expiries] == [
        ("Expire-Contract-1641712-2026", dt.date(2026, 6, 29), "events")
    ]
    assert [f for f in findings if f.level == "error"] == []


def test_shipped_curated_events_lists_only_lamar_stevens(resolvable_inputs):
    assert [e.player_id for e in resolvable_inputs[1].contract_expirations] == [1630205]


def test_coopers_two_way_breaches_the_cap_without_ruperts_expiry(
    feed_payload, resolvable_inputs
):
    _, findings = _build(feed_payload, resolvable_inputs, drop_groups=[RUPERT_PHI_GROUP])

    e8 = _codes(findings, "E8")
    # Cooper's signing is the first breach; Saunders's two-way on 2026-11-07 is the second.
    assert [f.message[:10] for f in e8] == ["2026-09-28", "2026-11-07"]
    assert all(f.level == "error" for f in e8)
    assert "Carson Cooper" in e8[0].message and "Rayan Rupert" in e8[0].message


def test_cap_holds_with_ruperts_expiry(feed_payload, resolvable_inputs):
    _, findings = _build(feed_payload, resolvable_inputs)

    assert _codes(findings, "E8") == []


def test_build_is_deterministic_with_the_extra_rows(feed_payload, resolvable_inputs):
    first, _ = _build(feed_payload, resolvable_inputs, [JEROME_ATL_ROW])
    second, _ = _build(feed_payload, resolvable_inputs, [JEROME_ATL_ROW])

    assert graph_to_json(first) == graph_to_json(second)
