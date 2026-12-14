"""Validates a DerivedGraph against the invariants the whole pipeline depends on.

`validate_graph` is a pure function of (DerivedGraph, Snapshot, CuratedEvents) - offline,
deterministic, no database - so it can run against a feed fixture or against the DB inputs
`derive` itself would read. Each check produces zero or more `Finding`s; errors fail the load,
warnings are informational (or fail it too, under `--strict`).
"""

import datetime as dt
import json
import pathlib
from dataclasses import dataclass

from lineage.blobstore import open_blobstore
from lineage.db import connect
from lineage.derive import (
    CONTRACT_DRAFT_RIGHTS,
    EXPIRY_FALLBACK_MARKER,
    SKIPPED_WAIVER_MARKER,
    KIND_BASELINE,
    KIND_CONTRACT_VOID,
    KIND_DRAFT_SELECTION,
    KIND_EXPIRY,
    KIND_PICK_HORIZON,
    HOLDER_NEW,
    DerivedGraph,
    build_graph,
    load_checkpoints,
    load_inputs,
    select_feed_payload,
)
from lineage.parse import (
    CONTRACT_TEN_DAY,
    DRAFT_POOL,
    FREE_AGENCY,
    KIND_SIGNING,
    KIND_TEN_DAY,
    KIND_TRADE,
    KIND_TWO_WAY_CONVERSION,
    KIND_TWO_WAY_SIGNING,
    KIND_WAIVER,
    CONTRACT_TWO_WAY,
    PICK_USED,
)
from lineage.events import CuratedEvents
from lineage.snapshot import Snapshot
from lineage.teams import MEM, TRICODES
from lineage.timeline import by_asset

TWO_WAY_CAP = 3

LEVEL_ERROR = "error"
LEVEL_WARN = "warn"

ALLOWED_KINDS = frozenset(
    {
        KIND_BASELINE,
        KIND_TRADE,
        KIND_WAIVER,
        KIND_SIGNING,
        KIND_TWO_WAY_SIGNING,
        KIND_TWO_WAY_CONVERSION,
        KIND_TEN_DAY,
        KIND_DRAFT_SELECTION,
        KIND_EXPIRY,
        KIND_CONTRACT_VOID,
        KIND_PICK_HORIZON,
    }
)

# Holders a first (origin) movement may legitimately carry: the entering-holder pool plus
# any non-Memphis NBA team. MEM itself is never a valid origin - an asset cannot arrive at
# MEM without a movement that says so.
_ENTERING_HOLDERS = frozenset({FREE_AGENCY, DRAFT_POOL}) | (TRICODES - {MEM})


@dataclass(frozen=True)
class Finding:
    level: str  # 'error' | 'warn'
    code: str
    message: str


def load_graph_for_validation(
    feed_fixture: str | None, data_dir: pathlib.Path
) -> tuple[DerivedGraph, Snapshot, CuratedEvents, list[Snapshot]]:
    """Build the graph to validate, offline from a fixture or from the DB inputs.

    Reuses derive's own input-loading helpers (`load_inputs`, `select_feed_payload`,
    `build_graph`) rather than re-reading the curated files or the feed a second way.
    """
    snapshot, curated, corrections = load_inputs(data_dir)
    if feed_fixture:
        feed_payload = json.loads(pathlib.Path(feed_fixture).read_text())
    else:
        with connect() as db:
            _, feed_payload = select_feed_payload(db, open_blobstore())
    graph = build_graph(feed_payload, snapshot, curated, corrections)
    return graph, snapshot, curated, load_checkpoints(data_dir)


def validate_graph(
    graph: DerivedGraph,
    snapshot: Snapshot,
    curated: CuratedEvents,
    checkpoints: list[Snapshot] | tuple[Snapshot, ...] = (),
) -> list[Finding]:
    """Run every check and return all findings, errors before warnings."""
    findings: list[Finding] = []
    findings += _check_chain_continuity(graph)  # E1
    findings += _check_no_duplicate_movements(graph)  # E2
    findings += _check_kinds_and_asset_existence(graph)  # E3
    findings += _check_baseline(graph, snapshot)  # E4
    findings += _check_draft_selection_movements(graph)  # E5
    findings += _check_ten_day_expiry(graph)  # E6
    findings += _check_two_way_cap(graph)  # E8
    findings += _check_checkpoints(graph, checkpoints)  # E9
    findings += _check_uncurated_draft_considerations(graph)  # W1
    findings += _check_null_player_id_draft_selections(curated)  # W2
    findings += _check_unverified_snapshot_players(snapshot)  # W3
    findings += _check_uncurated_trade_footnotes(curated)  # W5
    findings += _check_unverified_snapshot_picks(snapshot)  # W6
    findings += _check_skipped_waivers(graph)  # W7
    findings += _check_expiry_fallbacks(graph)  # W8
    return findings


def _check_chain_continuity(graph: DerivedGraph) -> list[Finding]:
    """E1: every asset's movement chain is continuous."""
    findings: list[Finding] = []
    horizon_ids = {t.id for t in graph.transactions if t.kind == KIND_PICK_HORIZON}
    for (asset_type, asset_id), movements in by_asset(graph.movements).items():
        previous_to_holder: str | None = None
        for index, movement in enumerate(movements):
            if index == 0:
                new_ok = (
                    movement.from_holder == HOLDER_NEW
                    and movement.transaction_id in horizon_ids
                )
                if (
                    movement.from_holder is not None
                    and movement.from_holder not in _ENTERING_HOLDERS
                    and not new_ok
                ):
                    findings.append(
                        Finding(
                            LEVEL_ERROR,
                            "E1",
                            f"{asset_type} {asset_id}: first movement ({movement.transaction_id}) "
                            f"has from_holder {movement.from_holder!r}, which is neither "
                            "baseline (null) nor an entering holder",
                        )
                    )
            elif movement.from_holder != previous_to_holder:
                findings.append(
                    Finding(
                        LEVEL_ERROR,
                        "E1",
                        f"{asset_type} {asset_id}: {movement.transaction_id} has from_holder "
                        f"{movement.from_holder!r}, but the prior movement left it at "
                        f"{previous_to_holder!r}",
                    )
                )
            previous_to_holder = movement.to_holder
    return findings


def _check_no_duplicate_movements(graph: DerivedGraph) -> list[Finding]:
    """E2: no asset has two movements in the same transaction."""
    findings: list[Finding] = []
    seen: set[tuple[str, str, str]] = set()
    for movement in graph.movements:
        key = (movement.transaction_id, movement.asset_type, movement.asset_id)
        if key in seen:
            findings.append(
                Finding(
                    LEVEL_ERROR,
                    "E2",
                    f"duplicate movement for {movement.asset_type} {movement.asset_id} in "
                    f"transaction {movement.transaction_id}",
                )
            )
        seen.add(key)
    return findings


def _check_kinds_and_asset_existence(graph: DerivedGraph) -> list[Finding]:
    """E3: every transaction kind is allowed; every movement asset exists."""
    findings: list[Finding] = []
    for transaction in graph.transactions:
        if transaction.kind not in ALLOWED_KINDS:
            findings.append(
                Finding(
                    LEVEL_ERROR,
                    "E3",
                    f"transaction {transaction.id} has unknown kind {transaction.kind!r}",
                )
            )

    player_ids = {str(player.id) for player in graph.players}
    pick_ids = {pick.id for pick in graph.picks}
    for movement in graph.movements:
        known_ids = player_ids if movement.asset_type == "player" else pick_ids
        if movement.asset_id not in known_ids:
            findings.append(
                Finding(
                    LEVEL_ERROR,
                    "E3",
                    f"transaction {movement.transaction_id} moves {movement.asset_type} "
                    f"{movement.asset_id}, which does not exist",
                )
            )
    return findings


def _check_baseline(graph: DerivedGraph, snapshot: Snapshot) -> list[Finding]:
    """E4: exactly one baseline transaction, dated as_of, one movement per snapshot row."""
    findings: list[Finding] = []
    baselines = [t for t in graph.transactions if t.kind == KIND_BASELINE]
    if len(baselines) != 1:
        findings.append(
            Finding(
                LEVEL_ERROR, "E4", f"expected exactly one baseline transaction, found {len(baselines)}"
            )
        )
        return findings

    baseline = baselines[0]
    if baseline.occurred_on != snapshot.as_of:
        findings.append(
            Finding(
                LEVEL_ERROR,
                "E4",
                f"baseline {baseline.id} is dated {baseline.occurred_on}, expected "
                f"snapshot as_of {snapshot.as_of}",
            )
        )

    movements = [m for m in graph.movements if m.transaction_id == baseline.id]
    player_count = sum(1 for m in movements if m.asset_type == "player")
    pick_count = sum(1 for m in movements if m.asset_type == "pick")
    if player_count != len(snapshot.players):
        findings.append(
            Finding(
                LEVEL_ERROR,
                "E4",
                f"baseline has {player_count} player movements, expected "
                f"{len(snapshot.players)} (one per snapshot player)",
            )
        )
    if pick_count != len(snapshot.picks):
        findings.append(
            Finding(
                LEVEL_ERROR,
                "E4",
                f"baseline has {pick_count} pick movements, expected {len(snapshot.picks)} "
                "(one per snapshot pick)",
            )
        )
    return findings


def _check_draft_selection_movements(graph: DerivedGraph) -> list[Finding]:
    """E5: every draft_selection transaction has exactly its pick-used + player-drafted pair,
    the player movement carrying `contract_type=draft_rights`."""
    findings: list[Finding] = []
    for transaction in graph.transactions:
        if transaction.kind != KIND_DRAFT_SELECTION:
            continue
        movements = [m for m in graph.movements if m.transaction_id == transaction.id]
        pick_used = [
            m
            for m in movements
            if m.asset_type == "pick" and m.from_holder == MEM and m.to_holder == PICK_USED
        ]
        player_drafted = [
            m
            for m in movements
            if m.asset_type == "player"
            and m.from_holder == DRAFT_POOL
            and m.to_holder == MEM
            and m.contract_type == CONTRACT_DRAFT_RIGHTS
        ]
        if len(movements) != 2 or len(pick_used) != 1 or len(player_drafted) != 1:
            findings.append(
                Finding(
                    LEVEL_ERROR,
                    "E5",
                    f"draft selection {transaction.id} does not have exactly one MEM->USED "
                    "pick movement and one DRAFT->MEM contract_type=draft_rights player "
                    "movement",
                )
            )
    return findings


def _check_ten_day_expiry(graph: DerivedGraph) -> list[Finding]:
    """E6: every ten_day MEM movement is followed, per asset, by a movement on/before the
    10-day mark - a real move that supersedes it, or the synthetic `expiry` transaction
    derive guarantees for one that isn't. This is an error, not a warning, because derive
    itself is responsible for emitting that expiry; failing here means derive's own
    invariant broke.
    """
    findings: list[Finding] = []
    for (asset_type, asset_id), movements in by_asset(graph.movements).items():
        if asset_type != "player":
            continue
        for index, movement in enumerate(movements):
            if movement.contract_type != CONTRACT_TEN_DAY or movement.to_holder != MEM:
                continue
            expiry_date = movement.occurred_on + dt.timedelta(days=10)
            next_movement = movements[index + 1] if index + 1 < len(movements) else None
            if next_movement is None or next_movement.occurred_on > expiry_date:
                findings.append(
                    Finding(
                        LEVEL_ERROR,
                        "E6",
                        f"player {asset_id}: ten_day signing {movement.transaction_id} on "
                        f"{movement.occurred_on} has no superseding movement or expiry by "
                        f"{expiry_date}",
                    )
                )
    return findings


def _check_two_way_cap(graph: DerivedGraph) -> list[Finding]:
    """E8: no more than TWO_WAY_CAP players held by MEM on two-way contracts on any date.

    Each date is checked on its end-of-day state, where every player's holder and contract
    come from his last movement on or before that date (so a same-day departure has already
    happened before the arrival that would fill the slot). One finding is raised when a
    breach starts or its set of players changes, not once per day it persists.
    """
    names = {str(player.id): player.full_name for player in graph.players}
    by_date: dict[dt.date, list] = {}
    for movement in graph.movements:
        if movement.asset_type == "player":
            by_date.setdefault(movement.occurred_on, []).append(movement)

    state: dict[str, tuple[str, str | None]] = {}
    findings: list[Finding] = []
    previous_breach: frozenset[str] = frozenset()
    for day in sorted(by_date):
        for movement in sorted(by_date[day], key=lambda m: m.sequence):
            state[movement.asset_id] = (movement.to_holder, movement.contract_type)
        holders = frozenset(
            asset_id
            for asset_id, (holder, contract) in state.items()
            if holder == MEM and contract == CONTRACT_TWO_WAY
        )
        breach = holders if len(holders) > TWO_WAY_CAP else frozenset()
        if breach and breach != previous_breach:
            listed = ", ".join(
                f"{names.get(asset_id, asset_id)} ({asset_id})"
                for asset_id in sorted(breach, key=int)
            )
            findings.append(
                Finding(
                    LEVEL_ERROR,
                    "E8",
                    f"{day.isoformat()}: {len(breach)} players on two-way contracts at MEM "
                    f"(cap {TWO_WAY_CAP}): {listed}",
                )
            )
        previous_breach = breach
    return findings


def _check_checkpoints(
    graph: DerivedGraph, checkpoints: list[Snapshot] | tuple[Snapshot, ...]
) -> list[Finding]:
    """E9: on each checkpoint's as_of, the derived Memphis holdings match the audited snapshot.

    State is end of day on as_of: every asset's last movement on or before that date. Players
    count when held on anything but draft rights, and a known contract type must match; picks count when held. Every missing, extra or mismatched asset is an error,
    because it means a chain between the baseline and the checkpoint is broken or uncurated.
    A player's contract type carries forward until he leaves Memphis; a trade arrival has none.
    """
    names = {str(player.id): player.full_name for player in graph.players}
    ids_by_name = {player.full_name: str(player.id) for player in graph.players}
    findings: list[Finding] = []
    for checkpoint in checkpoints:
        label = f"checkpoint {checkpoint.season} ({checkpoint.as_of.isoformat()})"
        state: dict[tuple[str, str], tuple[str, str | None]] = {}
        for asset_key, movements in by_asset(graph.movements).items():
            contract: str | None = None
            holder: str | None = None
            for movement in movements:
                if movement.occurred_on > checkpoint.as_of:
                    break
                if movement.from_holder != MEM:
                    contract = None  # a new arrival: its contract comes with this movement
                holder = movement.to_holder
                contract = movement.contract_type or contract
            if holder is not None:
                state[asset_key] = (holder, contract)

        # A trade carries no contract type, so a player traded in counts as on the roster
        # with an unknown (None) contract, which matches whatever the snapshot says.
        derived_players = {
            asset_id: contract
            for (asset_type, asset_id), (holder, contract) in state.items()
            if asset_type == "player" and holder == MEM and contract != CONTRACT_DRAFT_RIGHTS
        }
        expected_players: dict[str, str] = {}
        for player in checkpoint.players:
            asset_id = (
                str(player.person_id)
                if player.person_id is not None
                else ids_by_name.get(player.name)
            )
            if asset_id is None:
                findings.append(
                    Finding(LEVEL_ERROR, "E9", f"{label}: {player.name!r} has no person id")
                )
                continue
            expected_players[asset_id] = player.contract_type

        for asset_id in sorted(set(expected_players) | set(derived_players), key=int):
            name = names.get(asset_id, asset_id)
            expected = expected_players.get(asset_id)
            derived = derived_players.get(asset_id)
            if expected is None:
                problem = f"derived on the roster ({derived}) but not in the snapshot"
            elif asset_id not in derived_players:
                holder = state.get(("player", asset_id), ("never held", None))
                problem = (
                    f"in the snapshot ({expected}) but derived at "
                    f"{holder[0]} ({holder[1]})"
                )
            elif derived is not None and expected != derived:
                problem = f"snapshot says {expected}, derived {derived}"
            else:
                continue
            findings.append(
                Finding(LEVEL_ERROR, "E9", f"{label}: player {name} ({asset_id}) {problem}")
            )

        derived_picks = {
            asset_id
            for (asset_type, asset_id), (holder, _) in state.items()
            if asset_type == "pick" and holder == MEM
        }
        expected_picks = {pick.pick_id for pick in checkpoint.picks}
        for pick_id in sorted(expected_picks - derived_picks):
            holder = state.get(("pick", pick_id), ("never held", None))[0]
            findings.append(
                Finding(
                    LEVEL_ERROR,
                    "E9",
                    f"{label}: pick {pick_id} in the snapshot but derived at {holder}",
                )
            )
        for pick_id in sorted(derived_picks - expected_picks):
            findings.append(
                Finding(
                    LEVEL_ERROR,
                    "E9",
                    f"{label}: pick {pick_id} derived at MEM but not in the snapshot",
                )
            )
    return findings


def _check_uncurated_draft_considerations(graph: DerivedGraph) -> list[Finding]:
    """W1: a trade with feed draft-consideration markers but no curated pick movements.

    Fires iff markers exist and no pick movements were attached: `_attach_curated_trades`
    only ever writes a `"draft consideration: ..."`-prefixed note on a trade that has
    markers, and only leaves that trade without a pick movement when none was curated.
    """
    pick_movement_transactions = {
        m.transaction_id for m in graph.movements if m.asset_type == "pick"
    }
    return [
        Finding(LEVEL_WARN, "W1", f"{transaction.id}: {transaction.note}")
        for transaction in graph.transactions
        if transaction.kind == KIND_TRADE
        and transaction.note is not None
        and transaction.note.startswith("draft consideration:")
        and transaction.id not in pick_movement_transactions
    ]


def _check_null_player_id_draft_selections(curated: CuratedEvents) -> list[Finding]:
    """W2: a draft_selections entry with a null player_id (synthetic id in use)."""
    return [
        Finding(
            LEVEL_WARN,
            "W2",
            f"draft selection of {selection.player_name} on {selection.date.isoformat()} "
            "has a null player_id (synthetic id in use)",
        )
        for selection in curated.draft_selections
        if selection.player_id is None
    ]


def _check_unverified_snapshot_players(snapshot: Snapshot) -> list[Finding]:
    """W3: a snapshot row with verified: false."""
    return [
        Finding(LEVEL_WARN, "W3", f"snapshot player {player.name!r} is not verified")
        for player in snapshot.players
        if not player.verified
    ]


def _check_uncurated_trade_footnotes(curated: CuratedEvents) -> list[Finding]:
    """W5: a trade footnote flags an asset that is not (yet) modelled - a soft reminder."""
    markers = ("not modelled", "unverified", "years not found")
    entries = [(trade.group_key, trade.footnotes) for trade in curated.trades]
    entries += [(deal.id, deal.footnotes) for deal in curated.pick_trades]
    findings: list[Finding] = []
    for key, footnotes in entries:
        if any(marker in footnote.lower() for footnote in footnotes for marker in markers):
            findings.append(
                Finding(LEVEL_WARN, "W5", f"{key}: footnote flags an uncurated asset")
            )
    return findings


def _check_unverified_snapshot_picks(snapshot: Snapshot) -> list[Finding]:
    """W6: a snapshot pick row with verified: false."""
    return [
        Finding(LEVEL_WARN, "W6", f"snapshot pick {pick.pick_id!r} is not verified")
        for pick in snapshot.picks
        if not pick.verified
    ]


def _check_skipped_waivers(graph: DerivedGraph) -> list[Finding]:
    """W7: derive skipped a waiver of a player Memphis never held in the feed (camp cut)."""
    return [
        Finding(LEVEL_WARN, "W7", note)
        for note in graph.notes
        if SKIPPED_WAIVER_MARKER in note
    ]


def _check_expiry_fallbacks(graph: DerivedGraph) -> list[Finding]:
    """W8: an expiry placed on the other team's date because no June 30 fell in the gap."""
    return [
        Finding(LEVEL_WARN, "W8", note)
        for note in graph.notes
        if EXPIRY_FALLBACK_MARKER in note
    ]


def format_report(findings: list[Finding]) -> str:
    """A readable report grouped by level, ordered and counted."""
    errors = [f for f in findings if f.level == LEVEL_ERROR]
    warnings = [f for f in findings if f.level == LEVEL_WARN]

    lines = [f"Errors ({len(errors)}):"]
    lines += [f"  [{f.code}] {f.message}" for f in errors] or ["  (none)"]
    lines.append(f"Warnings ({len(warnings)}):")
    lines += [f"  [{f.code}] {f.message}" for f in warnings] or ["  (none)"]
    return "\n".join(lines)


def run_validate(feed_fixture: str | None, data_dir: pathlib.Path, strict: bool) -> int:
    """Build, validate and print a report; return the process exit code."""
    graph, snapshot, curated, checkpoints = load_graph_for_validation(feed_fixture, data_dir)
    findings = validate_graph(graph, snapshot, curated, checkpoints)
    print(format_report(findings))

    has_errors = any(f.level == LEVEL_ERROR for f in findings)
    has_warnings = any(f.level == LEVEL_WARN for f in findings)
    if has_errors or (strict and has_warnings):
        return 1
    return 0
