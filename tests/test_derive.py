"""Tests for lineage.derive: build_graph on the captured feed plus the curated data files."""

import datetime as dt
import hashlib
import json

import pytest

from lineage.derive import (
    CONTRACT_DRAFT_RIGHTS,
    HOLDER_VOID,
    DELETE_SQL,
    INSERT_MOVEMENT_SQL,
    INSERT_PICK_SQL,
    INSERT_PLAYER_SQL,
    INSERT_TRANSACTION_SQL,
    MAX_STATEMENT_BYTES,
    MAX_STATEMENT_PARAMS,
    DeriveError,
    build_graph,
    graph_to_dict,
    graph_to_json,
    load_graph,
    select_feed_payload,
)
from lineage.config import BackendError
from lineage.db import utc_timestamp
from lineage.fetch import store_payload
from lineage.corrections import Corrections, DropRow
from lineage.events import CuratedEvents, PickIn
from lineage.parse import FeedParseError
from lineage.snapshot import Snapshot, UnresolvedPlayerError
from lineage.timeline import Segment, build_timelines

BASELINE_ID = "OPENING-2024-25"


@pytest.fixture
def graph(feed_payload, resolvable_inputs):
    snapshot, curated, corrections = resolvable_inputs
    return build_graph(feed_payload, snapshot, curated, corrections)


def test_build_graph_fails_loudly_on_an_unresolvable_snapshot_player(
    feed_payload, curated_inputs
):
    snapshot, curated, corrections = curated_inputs
    snapshot = snapshot.model_copy(deep=True)
    # Brandon Clarke never appears by name or slug in the captured fixture, so nulling his
    # person_id here (regardless of what data/opening_snapshot_2024_25.json currently has)
    # reliably exercises the unresolvable-player path.
    clarke = next(player for player in snapshot.players if player.name == "Brandon Clarke")
    clarke.person_id = None

    with pytest.raises(UnresolvedPlayerError, match="Brandon Clarke"):
        build_graph(feed_payload, snapshot, curated, corrections)


def test_baseline_node_holds_the_whole_opening_inventory(graph):
    baseline = next(t for t in graph.transactions if t.id == BASELINE_ID)
    movements = [m for m in graph.movements if m.transaction_id == BASELINE_ID]

    assert baseline.kind == "baseline"
    assert baseline.occurred_on == dt.date(2024, 10, 23)
    assert baseline.description == "Opening-night roster and owned pick inventory"
    assert baseline.group_key is None
    assert baseline.source_key == "snapshot"
    assert sum(1 for m in movements if m.asset_type == "player") == 17
    assert sum(1 for m in movements if m.asset_type == "pick") == 12
    assert all(m.from_holder is None and m.to_holder == "MEM" for m in movements)


def test_baseline_is_first_and_the_first_feed_transaction_is_huffs_re_signing(graph):
    assert graph.transactions[0].id == BASELINE_ID

    first_feed = graph.transactions[1]

    assert first_feed.id == "Signing-1123692"
    assert first_feed.occurred_on == dt.date(2024, 10, 28)
    assert first_feed.kind == "signing"
    assert first_feed.source_key == "feed"


def test_pre_window_feed_rows_are_excluded(graph):
    transaction_ids = {t.id for t in graph.transactions}

    # Summer and preseason 2024 moves: the July trades, signings and the camp cuts.
    for excluded in ("Trade-2024006", "Trade-2024014", "Signing-1119742", "Waive-1122313"):
        assert excluded not in transaction_ids
    # The window's own June/July 2025 trades (the Bane and Huff deals) are now inside it.
    assert {"Trade-2024042", "Trade-2025003"} <= transaction_ids
    assert min(t.occurred_on for t in graph.transactions) == dt.date(2024, 10, 23)


def test_landale_moves_from_his_summer_signing_to_utah(graph):
    timelines = build_timelines(graph.movements)

    assert timelines[("player", "1629111")] == [
        Segment(
            from_node="Signing-1135875",
            to_node="Trade-2025022",
            holder="MEM",
            contract_type="standard",
        ),
        Segment(
            from_node="Trade-2025022", to_node=None, holder="UTA", contract_type=None
        ),
    ]


def test_pj_hall_goes_from_a_two_way_signing_to_free_agency(graph):
    timelines = build_timelines(graph.movements)

    assert timelines[("player", "1641790")] == [
        Segment(
            from_node="Signing-1135917",
            to_node="Waive-1140530",
            holder="MEM",
            contract_type="two_way",
        ),
        Segment(
            from_node="Waive-1140530", to_node=None, holder="FA", contract_type=None
        ),
    ]


def test_basseys_ten_day_expires_ten_days_later_since_nothing_else_moves_him(graph):
    timelines = build_timelines(graph.movements)

    assert timelines[("player", "1629646")] == [
        Segment(
            from_node="Signing-1139430",
            to_node="Expire-1139430",
            holder="MEM",
            contract_type="ten_day",
        ),
        Segment(from_node="Expire-1139430", to_node=None, holder="FA", contract_type=None),
    ]
    expiry = next(t for t in graph.transactions if t.id == "Expire-1139430")
    assert expiry.kind == "expiry"
    assert expiry.occurred_on == dt.date(2025, 11, 6)
    assert expiry.description == "10-day contract expired"
    assert expiry.group_key is None
    assert expiry.counterparties == []
    assert expiry.source_key == "feed"
    expiry_movement = next(m for m in graph.movements if m.transaction_id == "Expire-1139430")
    assert (expiry_movement.from_holder, expiry_movement.to_holder) == ("MEM", "FA")
    assert expiry_movement.contract_type is None


def test_kolokos_two_ten_days_eleven_days_apart_each_get_their_own_expiry(graph):
    timelines = build_timelines(graph.movements)

    assert timelines[("player", "1631132")] == [
        Segment(
            from_node="Signing-1142557",
            to_node="Expire-1142557",
            holder="MEM",
            contract_type="ten_day",
        ),
        Segment(from_node="Expire-1142557", to_node="Signing-1143016", holder="FA", contract_type=None),
        Segment(
            from_node="Signing-1143016",
            to_node="Expire-1143016",
            holder="MEM",
            contract_type="ten_day",
        ),
        Segment(from_node="Expire-1143016", to_node=None, holder="FA", contract_type=None),
    ]
    first_expiry = next(t for t in graph.transactions if t.id == "Expire-1142557")
    second_expiry = next(t for t in graph.transactions if t.id == "Expire-1143016")
    assert first_expiry.occurred_on == dt.date(2026, 1, 1)  # 11 days > 10: expires first
    assert second_expiry.occurred_on == dt.date(2026, 1, 12)


def test_tyler_burtons_two_ten_days_eleven_days_apart_also_both_expire(graph):
    expiry_ids = {t.id for t in graph.transactions if t.id in ("Expire-1146960", "Expire-1147490")}
    assert expiry_ids == {"Expire-1146960", "Expire-1147490"}
    first_expiry = next(t for t in graph.transactions if t.id == "Expire-1146960")
    second_expiry = next(t for t in graph.transactions if t.id == "Expire-1147490")
    assert first_expiry.occurred_on == dt.date(2026, 3, 22)
    assert second_expiry.occurred_on == dt.date(2026, 4, 2)


def test_adama_bals_ten_days_exactly_ten_days_apart_supersede_instead_of_expiring(graph):
    """03-28 -> 04-07 is exactly 10 days: the second signing supersedes the first (a
    movement dated == the expiry date wins the tie), so only the second signing expires."""
    expiry_ids = {t.id for t in graph.transactions if t.id in ("Expire-1147703", "Expire-1148392")}
    assert expiry_ids == {"Expire-1148392"}

    timelines = build_timelines(graph.movements)
    assert timelines[("player", "1642380")] == [
        Segment(
            from_node="Signing-1147703",
            to_node="Signing-1148392",
            holder="MEM",
            contract_type="ten_day",
        ),
        Segment(
            from_node="Signing-1148392",
            to_node="Expire-1148392",
            holder="MEM",
            contract_type="ten_day",
        ),
        Segment(from_node="Expire-1148392", to_node=None, holder="FA", contract_type=None),
    ]


def test_expiries_cover_ten_days_and_curated_contract_ends(graph):
    """Thirteen 10-day expiries (the fixture's MEM ten-day signings minus those superseded
    by a same- or next-day movement) plus five contract expirations at season end."""
    expiries = [t for t in graph.transactions if t.kind == "expiry"]
    assert len(expiries) == 18
    assert sum(1 for t in expiries if t.id.startswith("Expire-Contract-")) == 5
    # 80 feed-sourced transactions (parsed groups plus all 18 expiries), the baseline, and
    # 14 curated nodes: 2 pick horizons, 6 draft selections, 4 pick-only trades and 1
    # contract_void.
    assert len(graph.transactions) == 95


def test_movements_add_up_across_baseline_curated_trades_draft_and_void(graph):
    """Baseline (17 players + 12 picks), the curated pick movements of feed trades, the 4
    pick-only trades, 6 draft selections (a pick-used and a player-drafted movement each)
    and the 1 contract_void, on top of the feed's own non-baseline movements."""
    baseline_movements = [m for m in graph.movements if m.transaction_id == BASELINE_ID]
    assert len(baseline_movements) == 29

    curated_pick_ins = {
        (m.transaction_id, m.asset_id)
        for m in graph.movements
        if m.asset_type == "pick" and m.from_holder != "MEM" and m.to_holder == "MEM"
    }
    assert curated_pick_ins >= {
        ("Trade-2024032", "2025-R2-GSW"),
        ("Trade-2024042", "2025-R1-ORL"),
        ("Trade-2025022", "2027-R1-LAL"),
        ("Trade-2025022", "2031-R1-PHX"),
        ("Trade-2026006", "2029-R2-HOU"),
        ("Trade-2026006", "2029-R2-LAL"),
        ("Trade-2026006", "2030-R1-GSW"),
        ("Trade-2026006", "2033-R2-WAS"),
        ("Deal-2025-06-25-1", "2025-R1-POR"),
        ("Deal-2026-06-23-2", "2026-R1-MIN"),
    }

    draft_movements = [m for m in graph.movements if m.transaction_id.startswith("Draft-")]
    assert len(draft_movements) == 12  # 6 selections x (pick used + player drafted)

    deal_movements = [m for m in graph.movements if m.transaction_id.startswith("Deal-")]
    assert len(deal_movements) == 15

    void_movements = [m for m in graph.movements if m.transaction_id.startswith("Void-")]
    assert len(void_movements) == 1

    assert len(graph.movements) == 178


def test_trade_2025022_has_four_players_and_two_picks_in_each_direction(graph):
    movements = [m for m in graph.movements if m.transaction_id == "Trade-2025022"]

    players_in = [m for m in movements if m.asset_type == "player" and m.to_holder == "MEM"]
    players_out = [m for m in movements if m.asset_type == "player" and m.from_holder == "MEM"]
    picks_in = [m for m in movements if m.asset_type == "pick" and m.to_holder == "MEM"]

    assert len(players_in) == 4
    assert len(players_out) == 4
    assert len(picks_in) == 2
    assert len(movements) == 10


def test_trade_2026006_has_six_curated_pick_movements(graph):
    pick_movements = {
        m.asset_id: (m.from_holder, m.to_holder)
        for m in graph.movements
        if m.transaction_id == "Trade-2026006" and m.asset_type == "pick"
    }

    assert pick_movements == {
        "2029-R2-HOU": ("DAL", "MEM"),
        "2029-R2-LAL": ("WAS", "MEM"),
        "2030-R1-GSW": ("DAL", "MEM"),
        "2033-R2-WAS": ("WAS", "MEM"),
        # Acquired from DET in the June 2026 pick-only deal, sent back in this trade.
        "2031-R2-DAL": ("MEM", "DET"),
        "2032-R2-DET": ("MEM", "DET"),
    }


def test_a_trade_with_no_curated_picks_and_no_footnotes_keeps_the_uncurated_note(
    feed_payload, resolvable_inputs
):
    from lineage.events import UNCURATED_NOTE

    snapshot, curated, corrections = resolvable_inputs
    trade = next(t for t in curated.trades if t.group_key == "Trade 2025037")
    trade.footnotes = []

    graph = build_graph(feed_payload, snapshot, curated, corrections)
    transaction = next(t for t in graph.transactions if t.id == "Trade-2025037")

    assert transaction.note == UNCURATED_NOTE
    assert f"Trade-2025037: {UNCURATED_NOTE}" in graph.notes


def test_a_trade_with_footnotes_but_no_curated_picks_gets_a_footnotes_only_note(graph):
    transaction = next(t for t in graph.transactions if t.id == "Trade-2025037")

    assert transaction.note.startswith("draft consideration: footnotes only: ")
    assert "Justinian Jessup" in transaction.note


def test_a_trade_with_curated_picks_folds_footnotes_after_the_marker_text(graph):
    transaction = next(t for t in graph.transactions if t.id == "Trade-2025022")

    assert transaction.note.startswith("draft consideration: MEM<-UTA")
    assert "footnotes:" in transaction.note
    assert "most favorable of UTA/CLE/MIN" in transaction.note


def test_a_trade_with_no_feed_markers_gets_a_plain_footnotes_note_and_no_w1(graph):
    """Trade 2025063 (Morant-to-Portland) moved no picks and has no feed draft-consideration
    leg at all, so it is not "uncurated": its note carries the footnote without the
    `draft consideration:` prefix that would make it look like an unresolved marker."""
    transaction = next(t for t in graph.transactions if t.id == "Trade-2025063")

    assert transaction.note == (
        "footnotes: No draft picks changed hands (Morant for Grant + Murray + $1M cash to POR)."
    )
    assert not transaction.note.startswith("draft consideration:")


def test_curated_draft_selection_becomes_a_node_with_two_movements(graph):
    node = next(t for t in graph.transactions if t.id == "Draft-2026-06-23-2026-R1-MEM")
    movements = {
        (m.asset_type, m.asset_id): (m.from_holder, m.to_holder, m.contract_type)
        for m in graph.movements
        if m.transaction_id == node.id
    }

    assert node.kind == "draft_selection"
    assert node.source_key == "events"
    assert node.description.startswith("Drafted Cameron Boozer #3 with 2026-R1-MEM.")
    assert movements[("pick", "2026-R1-MEM")] == ("MEM", "USED", None)
    assert movements[("player", "1643409")] == ("DRAFT", "MEM", CONTRACT_DRAFT_RIGHTS)


def test_saunders_draft_selection_uses_the_curated_real_player_id(graph):
    node = next(t for t in graph.transactions if t.id == "Draft-2026-06-24-2026-R2-IND")
    movement = next(
        m
        for m in graph.movements
        if m.transaction_id == node.id and m.asset_type == "player"
    )

    assert movement.asset_id == "1643563"
    assert movement.contract_type == CONTRACT_DRAFT_RIGHTS
    assert not any("synthetic" in note for note in graph.notes)
    assert any(p.full_name == "Richie Saunders" for p in graph.players if p.id == 1643563)
    assert not any(p.id < 0 for p in graph.players)


def test_saunders_two_way_signing_continues_his_draft_rights_strand(graph):
    assert [p.id for p in graph.players if p.full_name == "Richie Saunders"] == [1643563]
    movements = [m for m in graph.movements if m.asset_id == "1643563"]
    assert [(m.from_holder, m.to_holder, m.contract_type) for m in movements] == [
        ("DRAFT", "MEM", CONTRACT_DRAFT_RIGHTS),
        ("MEM", "MEM", "two_way"),
    ]
    assert build_timelines(graph.movements)[("player", "1643563")] == [
        Segment("Draft-2026-06-24-2026-R2-IND", "Signing-1157609", "MEM", CONTRACT_DRAFT_RIGHTS),
        Segment("Signing-1157609", None, "MEM", "two_way"),
    ]


# The captured feed carries training-camp cuts whose camp signing is absent: Collins was
# never signed by Memphis in the feed; Lovering's last Memphis movement is his February
# 10-day, which expires to FA long before his September waiver.
CAMP_CUT_WAIVERS = (
    "Waive-1137300",
    "Waive-1137885",
    "Waive-1138135",
    "Waive-1138136",
    "Waive-1138137",
    "Waive-1138138",
    "Waive-1154381",
    "Waive-1154382",
    "Waive-1154383",
    "Waive-1154384",
    "Waive-1154444",
    "Waive-1155524",
)


def test_camp_cut_waivers_of_unheld_players_are_skipped_with_a_note(graph):
    transaction_ids = {t.id for t in graph.transactions}
    assert not transaction_ids & set(CAMP_CUT_WAIVERS)
    assert 1641879 not in {p.id for p in graph.players}
    assert not any(m.asset_id == "1641879" for m in graph.movements)
    # Lovering keeps his real history: 10-day signing, then the February expiry.
    lovering = build_timelines(graph.movements)[("player", "1643133")]
    assert Segment("Expire-1145049", "Signing-1158839", "FA", None) in lovering
    skipped = [note for note in graph.notes if "skipped waiver" in note]
    assert [note.split(":")[0] for note in skipped] == list(CAMP_CUT_WAIVERS)
    assert (
        "Waive-1154381: skipped waiver of Yuri Collins (1641879): not held by MEM "
        "(camp signing absent from feed)"
    ) in skipped
    assert [m.sequence for m in graph.movements] == list(range(1, len(graph.movements) + 1))


def test_waivers_of_held_players_are_never_skipped(graph):
    # PJ Hall was on the roster when Memphis waived him on 2025-11-16.
    assert "Waive-1140530" in {t.id for t in graph.transactions}
    skipped = {note.split(":")[0] for note in graph.notes if "skipped waiver" in note}
    assert "Waive-1140530" not in skipped


def test_build_graph_is_deterministic_with_camp_cuts(feed_payload, resolvable_inputs):
    snapshot, curated, corrections = resolvable_inputs

    first = build_graph(feed_payload, snapshot, curated, corrections)
    second = build_graph(feed_payload, snapshot, curated, corrections)

    assert graph_to_json(first) == graph_to_json(second)


def test_boozer_and_lopez_re_sign_from_draft_rights_to_standard_at_mem(graph):
    timelines = build_timelines(graph.movements)

    boozer = timelines[("player", "1643409")]
    assert boozer[0].holder == "MEM" and boozer[0].contract_type == CONTRACT_DRAFT_RIGHTS
    assert boozer[1].holder == "MEM" and boozer[1].contract_type == "standard"
    assert boozer[1].from_node == "Signing-1153118"

    lopez = timelines[("player", "1643510")]
    assert lopez[0].holder == "MEM" and lopez[0].contract_type == CONTRACT_DRAFT_RIGHTS
    assert lopez[1].holder == "MEM" and lopez[1].contract_type == "standard"


def test_clarke_void_resolves_from_the_baseline_mem_holder(graph):
    timelines = build_timelines(graph.movements)

    assert timelines[("player", "1629634")] == [
        Segment(
            from_node=BASELINE_ID, to_node="Void-2026-07-03-1629634", holder="MEM",
            contract_type="standard",
        ),
        Segment(
            from_node="Void-2026-07-03-1629634", to_node=None, holder=HOLDER_VOID,
            contract_type=None,
        ),
    ]
    node = next(t for t in graph.transactions if t.id == "Void-2026-07-03-1629634")
    assert node.kind == "contract_void"
    assert node.source_key == "events"
    assert "Brandon Clarke" in node.description


def test_a_referenced_pick_outside_the_snapshot_is_created_from_its_id(
    feed_payload, resolvable_inputs
):
    snapshot, curated, corrections = resolvable_inputs
    trade = next(t for t in curated.trades if t.group_key == "Trade 2025022")
    trade.picks_in = trade.picks_in + [
        PickIn(pick_id="2031-R2-UTA", from_holder="UTA", protections="top-3")
    ]

    graph = build_graph(feed_payload, snapshot, curated, corrections)
    created = next(p for p in graph.picks if p.id == "2031-R2-UTA")
    movement = next(m for m in graph.movements if m.asset_id == "2031-R2-UTA")

    assert (created.draft_year, created.round, created.original_team) == (2031, 2, "UTA")
    assert created.protections == "top-3"
    assert (movement.from_holder, movement.to_holder) == ("UTA", "MEM")
    assert movement.transaction_id == "Trade-2025022"


def test_curated_events_naming_an_unknown_group_key_raises(feed_payload, resolvable_inputs):
    snapshot, curated, corrections = resolvable_inputs
    curated.trades[0].group_key = "Trade 9999999"

    with pytest.raises(ValueError, match="Trade 9999999"):
        build_graph(feed_payload, snapshot, curated, corrections)


def test_rows_are_ordered_deterministically(graph):
    transaction_order = [(t.occurred_on, t.id) for t in graph.transactions]
    movement_order = [
        (m.occurred_on, m.transaction_id, m.asset_type, m.asset_id) for m in graph.movements
    ]

    assert transaction_order == sorted(transaction_order)
    assert movement_order == sorted(movement_order)
    assert [m.sequence for m in graph.movements] == list(range(1, len(graph.movements) + 1))
    assert [p.id for p in graph.players] == sorted(p.id for p in graph.players)
    assert [p.id for p in graph.picks] == sorted(p.id for p in graph.picks)


def test_build_graph_twice_yields_identical_serialized_output(
    feed_payload, resolvable_inputs
):
    snapshot, curated, corrections = resolvable_inputs

    first = graph_to_json(build_graph(feed_payload, snapshot, curated, corrections))
    second = graph_to_json(build_graph(feed_payload, snapshot, curated, corrections))

    assert first == second
    assert json.loads(first)["movements"][0]["transaction_id"] == BASELINE_ID


def test_every_movement_is_unique_per_transaction_and_asset(graph):
    keys = [(m.transaction_id, m.asset_type, m.asset_id) for m in graph.movements]

    assert len(set(keys)) == len(keys)


def test_corrections_can_drop_a_feed_row(feed_payload, resolvable_inputs):
    snapshot, curated, corrections = resolvable_inputs
    corrections.drop_rows = [DropRow(group_key="Waive 1140530", player_id=1641790)]

    graph = build_graph(feed_payload, snapshot, curated, corrections)

    assert "Waive-1140530" not in {t.id for t in graph.transactions}
    # With the waiver dropped, PJ Hall stays at MEM until his two-way runs out.
    hall = build_timelines(graph.movements)[("player", "1641790")]
    assert hall[0].holder == "MEM" and hall[0].to_node == "Expire-Contract-1641790-2025"


def test_players_are_named_from_the_feed(graph):
    names = {player.id: (player.full_name, player.slug) for player in graph.players}

    assert names[1629111] == ("Jock Landale", "jock-landale")
    assert names[1626156] == ("D'Angelo Russell", "dangelo-russell")
    assert names[203484] == ("Kentavious Caldwell-Pope", "kentavious-caldwell-pope")


def test_graph_to_dict_is_json_serializable(graph):
    json.dumps(graph_to_dict(graph))


SOURCE_IDS = {"snapshot": 11, "feed": 22, "events": 33, "corrections": 44}


class RecordingDatabase:
    """Delegates to a real database but remembers the statements each batch() carried."""

    def __init__(self, inner):
        self._inner = inner
        self.batches = []

    def query(self, sql, params=()):
        return self._inner.query(sql, params)

    def batch(self, statements):
        self.batches.append(list(statements))
        return self._inner.batch(statements)


def _seed_source_records(db):
    for record_id in SOURCE_IDS.values():
        db.query(
            "INSERT INTO source_record (id, source, source_url, fetched_at, payload_sha256, r2_key, byte_size) "
            "VALUES (?, 's', 'u', '2026-01-01T00:00:00.000000Z', ?, 'k', 1)",
            (record_id, f"sha{record_id}"),
        )


@pytest.fixture
def loaded(db, graph):
    _seed_source_records(db)
    recording = RecordingDatabase(db)
    load_graph(recording, graph, SOURCE_IDS)
    return recording


def test_load_graph_sends_one_batch_deleting_child_first_then_inserting(loaded, graph):
    assert len(loaded.batches) == 1
    statements = loaded.batches[0]

    assert [sql for sql, _ in statements[:4]] == list(DELETE_SQL)
    assert all(params == () for _, params in statements[:4])
    prefixes = [
        INSERT_PLAYER_SQL,
        INSERT_PICK_SQL,
        INSERT_TRANSACTION_SQL,
        INSERT_MOVEMENT_SQL,
    ]
    inserted = [sql for sql, _ in statements[4:]]
    order = [next(i for i, prefix in enumerate(prefixes) if sql.startswith(prefix)) for sql in inserted]
    assert order == sorted(order) and set(order) == {0, 1, 2, 3}


def test_load_graph_statements_respect_d1_limits(loaded):
    for sql, params in loaded.batches[0]:
        assert len(params) <= MAX_STATEMENT_PARAMS
        assert sql.count("?") == len(params)
        assert len(sql.encode()) + sum(len(str(p).encode()) for p in params) < 100_000


def test_load_graph_populates_every_table_with_the_graph_rows(db, loaded, graph):
    assert db.query("SELECT count(*) FROM player") == [(len(graph.players),)]
    assert db.query("SELECT count(*) FROM pick") == [(len(graph.picks),)]
    assert db.query('SELECT count(*) FROM "transaction"') == [(len(graph.transactions),)]
    assert db.query("SELECT count(*) FROM asset_movement") == [(len(graph.movements),)]

    # The graph exercises every kind and contract type derive can emit.
    kinds = {row[0] for row in db.query('SELECT DISTINCT kind FROM "transaction"')}
    assert {"draft_selection", "contract_void"} <= kinds
    contract_types = {row[0] for row in db.query("SELECT DISTINCT contract_type FROM asset_movement")}
    assert "draft_rights" in contract_types


def test_load_graph_assigns_movement_ids_in_graph_order(db, loaded, graph):
    rows = db.query("SELECT id, transaction_id, asset_type, asset_id FROM asset_movement ORDER BY id")

    assert [row[0] for row in rows] == list(range(1, len(graph.movements) + 1))
    assert [row[1:] for row in rows] == [
        (m.transaction_id, m.asset_type, m.asset_id) for m in graph.movements
    ]


def test_load_graph_stamps_each_transaction_with_its_source_record(db, loaded):
    source_ids = dict(db.query('SELECT id, source_record_id FROM "transaction"'))

    assert source_ids[BASELINE_ID] == 11
    assert source_ids["Signing-1139430"] == 22
    assert source_ids["Draft-2026-06-23-2026-R1-MEM"] == 33
    assert source_ids["Void-2026-07-03-1629634"] == 33


def test_load_graph_stores_dates_as_iso_text_and_counterparties_as_json(db, loaded, graph):
    expected = next(t for t in graph.transactions if t.counterparties)
    occurred_on, counterparties = db.query(
        'SELECT occurred_on, counterparties FROM "transaction" WHERE id = ?', (expected.id,)
    )[0]

    assert occurred_on == expected.occurred_on.isoformat()
    assert json.loads(counterparties) == expected.counterparties
    assert db.query("SELECT count(*) FROM \"transaction\" WHERE json_valid(counterparties) = 0") == [(0,)]


def test_load_graph_inserts_each_transaction_note(db, loaded):
    notes = dict(db.query('SELECT id, note FROM "transaction"'))

    assert notes[BASELINE_ID] is None
    assert notes["Trade-2025022"].startswith("draft consideration: MEM<-UTA")
    assert notes["Trade-2026014"].startswith("draft consideration: footnotes only: ")


def test_load_graph_twice_replaces_rather_than_duplicates(db, loaded, graph):
    load_graph(db, graph, SOURCE_IDS)

    assert db.query("SELECT count(*) FROM asset_movement") == [(len(graph.movements),)]
    assert db.query("SELECT min(id), max(id) FROM asset_movement") == [(1, len(graph.movements))]


def test_a_failed_load_leaves_the_previous_graph_intact(db, loaded, graph):
    bad_ids = {**SOURCE_IDS, "feed": 9999}  # no such source_record: FK violation mid-batch

    with pytest.raises(BackendError):
        load_graph(db, graph, bad_ids)

    assert db.query("SELECT count(*) FROM asset_movement") == [(len(graph.movements),)]
    assert db.query('SELECT count(*) FROM "transaction"') == [(len(graph.transactions),)]


def test_load_graph_refuses_a_missing_source_record_id(db, graph):
    with pytest.raises(DeriveError, match="source key"):
        load_graph(db, graph, {"feed": 1})


def test_a_long_value_splits_a_chunk_under_the_byte_limit(db):
    from lineage.derive import _insert_statements

    rows = [(i, "x" * 40_000, None) for i in range(5)]

    statements = _insert_statements(INSERT_PLAYER_SQL, rows)

    assert len(statements) == 3
    for sql, params in statements:
        assert len(sql.encode()) + sum(len(str(p).encode()) for p in params) < MAX_STATEMENT_BYTES + 10_000


def _store_feed(db, store, payload, fetched_at):
    raw = json.dumps(payload).encode()
    sha = hashlib.sha256(raw).hexdigest()
    key = f"raw/nba_player_movement/{sha}.json"
    store.put(key, raw)
    db.query(
        "INSERT INTO source_record (source, source_url, fetched_at, payload_sha256, r2_key, byte_size) "
        "VALUES ('nba_player_movement', 'u', ?, ?, ?, ?) RETURNING id",
        (fetched_at, sha, key, len(raw)),
    )


def test_select_feed_payload_reads_the_newest_record_and_its_blob(db, store):
    old = {"NBA_Player_Movement": {"rows": [1]}}
    new = {"NBA_Player_Movement": {"rows": [2]}}
    _store_feed(db, store, old, "2026-01-01T00:00:00.000000Z")
    _store_feed(db, store, new, "2026-01-02T00:00:00.000000Z")

    assert select_feed_payload(db, store) == (2, new)


def test_select_feed_payload_breaks_fetched_at_ties_by_id(db, store):
    first = {"NBA_Player_Movement": {"rows": [1]}}
    second = {"NBA_Player_Movement": {"rows": [2]}}
    _store_feed(db, store, first, "2026-01-01T00:00:00.000000Z")
    _store_feed(db, store, second, "2026-01-01T00:00:00.000000Z")

    assert select_feed_payload(db, store) == (2, second)


def test_a_fresh_row_outranks_a_backfilled_row_with_a_later_id(db, store):
    # Backfill keeps the old database's original ids and normalized timestamps, so a backfilled row can
    # have a *higher* id than a fresh row yet an older fetched_at.
    backfilled = {"NBA_Player_Movement": {"rows": ["backfilled"]}}
    fresh = {"NBA_Player_Movement": {"rows": ["fresh"]}}
    _store_feed(db, store, fresh, utc_timestamp())
    raw = json.dumps(backfilled).encode()
    sha = hashlib.sha256(raw).hexdigest()
    store.put(f"raw/nba_player_movement/{sha}.json", raw)
    db.query(
        "INSERT INTO source_record (id, source, source_url, fetched_at, payload_sha256, r2_key, byte_size) "
        "VALUES (500, 'nba_player_movement', 'u', '2025-11-30T12:34:56.123456Z', ?, ?, ?)",
        (sha, f"raw/nba_player_movement/{sha}.json", len(raw)),
    )

    assert select_feed_payload(db, store) == (1, fresh)


def test_select_feed_payload_ignores_other_sources(db, store):
    store_payload(db, store, b"{}", "u", "curated_events")

    with pytest.raises(DeriveError, match="lineage fetch"):
        select_feed_payload(db, store)


def test_select_feed_payload_raises_when_nothing_is_stored(db, store):
    with pytest.raises(DeriveError, match="lineage fetch"):
        select_feed_payload(db, store)



def test_d1_binding_types_never_put_numbers_in_text_columns(loaded):
    """D1 binds JSON numbers as REAL, so an int bound to a TEXT column would be stored as '123.0'.

    Every number load_graph binds must target an INTEGER column, and no bools are bound at all.
    """
    import re

    text_columns = {
        "player": {"full_name", "slug"},
        "pick": {"id", "original_team", "protections"},
        '"transaction"': {"id", "occurred_on", "kind", "description", "group_key", "counterparties", "note"},
        "asset_movement": {"transaction_id", "asset_type", "asset_id", "from_holder", "to_holder", "contract_type", "note"},
    }
    checked = 0
    for sql, params in loaded.batches[0]:
        match = re.match(r'\s*INSERT INTO\s+("?\w+"?)\s*\(([^)]*)\)', sql, re.I)
        if not (match and params):
            continue
        table = match.group(1)
        cols = [c.strip() for c in match.group(2).split(",")]
        for i, value in enumerate(params):
            column = cols[i % len(cols)]
            checked += 1
            assert not isinstance(value, bool), (table, column)
            if column in text_columns[table]:
                assert value is None or isinstance(value, str), (table, column, value)
    assert checked
