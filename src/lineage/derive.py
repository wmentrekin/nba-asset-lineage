"""Rebuilds the derived lineage tables from raw payloads plus the curated data files.

`build_graph` is a pure function of its inputs - no database, no clock, no network - so the
whole derivation is testable offline and two runs over identical inputs produce identical
output. `load_graph` is the thin DB half: truncate, then insert in a fixed order.
"""

import datetime as dt
import json
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from lineage.corrections import (
    CorrectionError,
    Corrections,
    apply_drop_rows,
    apply_movement_corrections,
    load_corrections,
)
from lineage.parse import (
    CONTRACT_TEN_DAY,
    KIND_TRADE,
    DRAFT_POOL,
    FREE_AGENCY,
    KIND_WAIVER,
    PICK_USED,
    FeedParseError,
    FeedRow,
    MovementSpec,
    PlayerRef,
    Transaction,
    feed_rows,
    group_to_transaction,
    memphis_groups,
    try_player_ref,
)
from lineage.events import (
    UNCURATED_NOTE,
    CuratedEvents,
    CuratedEventsError,
    PickIn,
    PickOut,
    check_pick_trade_id,
    draft_transaction_id,
    expiry_transaction_id,
    horizon_transaction_id,
    load_curated_events,
    parse_pick_id,
    synthetic_player_id,
)
from lineage.snapshot import (
    Snapshot,
    UnresolvedPlayerError,
    load_snapshot,
    pick_id_for,
    resolve_person_ids,
)
from lineage.teams import MEM, MEM_TEAM_ID, TEAM_ID_TO_TRICODE
from lineage.timeline import (
    Movement,
    by_asset,
    movement_sort_key,
    resolve_from_holders,
)

KIND_BASELINE = "baseline"
KIND_DRAFT_SELECTION = "draft_selection"
KIND_EXPIRY = "expiry"
KIND_CONTRACT_VOID = "contract_void"
KIND_PICK_HORIZON = "pick_horizon"

# Picks for a draft year are tradeable up to this many drafts out.
PICK_HORIZON_YEARS = 7
# Holder a pick enters from when its draft year first becomes tradeable (pick_horizon only).
HOLDER_NEW = "NEW"

HOLDER_VOID = "VOID"
CONTRACT_DRAFT_RIGHTS = "draft_rights"

# Marks the notes `_skip_unheld_waivers` records; validate's W7 keys off it.
SKIPPED_WAIVER_MARKER = ": skipped waiver of "

# Marks the notes `_signed_elsewhere_expiries` records for an in-season gap; validate's W8
# keys off it.
EXPIRY_FALLBACK_MARKER = ": no June 30 between "

BASELINE_DESCRIPTION = "Opening-night roster and owned pick inventory"

SOURCE_FEED = "nba_player_movement"
SOURCE_SNAPSHOT = "curated_snapshot"
SOURCE_EVENTS = "curated_events"
SOURCE_CORRECTIONS = "curated_corrections"

SOURCE_KEY_FEED = "feed"
SOURCE_KEY_SNAPSHOT = "snapshot"
SOURCE_KEY_EVENTS = "events"

# The baseline: the window opens at this snapshot's as_of.
SNAPSHOT_FILE = "opening_snapshot_2024_25.json"
# Later audited opening nights. validate checks the derived holdings against each (E9), so a
# broken trade chain between the baseline and a checkpoint fails loudly.
CHECKPOINT_FILES = ("opening_snapshot_2025_26.json",)

CURATED_SOURCES: dict[str, tuple[str, str]] = {
    SOURCE_KEY_SNAPSHOT: (SOURCE_SNAPSHOT, SNAPSHOT_FILE),
    SOURCE_KEY_EVENTS: (SOURCE_EVENTS, "curated_events.json"),
    "corrections": (SOURCE_CORRECTIONS, "corrections.json"),
}

# Child tables first: D1 enforces foreign keys.
DELETE_SQL = (
    "DELETE FROM asset_movement",
    'DELETE FROM "transaction"',
    "DELETE FROM pick",
    "DELETE FROM player",
)
INSERT_PLAYER_SQL = "INSERT INTO player (id, full_name, slug) VALUES "
INSERT_PICK_SQL = (
    "INSERT INTO pick (id, draft_year, round, original_team, protections) VALUES "
)
INSERT_TRANSACTION_SQL = (
    'INSERT INTO "transaction" '
    "(id, occurred_on, kind, description, group_key, source_record_id, counterparties, note) "
    "VALUES "
)
INSERT_MOVEMENT_SQL = (
    "INSERT INTO asset_movement "
    "(transaction_id, asset_type, asset_id, from_holder, to_holder, contract_type, note) "
    "VALUES "
)

# D1 limits: 100 bound parameters and 100 KB of SQL per statement.
MAX_STATEMENT_PARAMS = 100
MAX_STATEMENT_BYTES = 90_000


class DeriveError(ValueError):
    """Raised when the inputs cannot be turned into a consistent graph."""


# Every way a bad input can stop a derivation; the CLI reports these instead of traceback.
DERIVE_ERRORS = (
    CorrectionError,
    CuratedEventsError,
    DeriveError,
    FeedParseError,
    UnresolvedPlayerError,
)


@dataclass(frozen=True)
class Player:
    id: int
    full_name: str
    slug: str | None


@dataclass(frozen=True)
class Pick:
    id: str
    draft_year: int
    round: int
    original_team: str
    protections: str | None


@dataclass(frozen=True)
class TransactionRow:
    id: str
    occurred_on: dt.date
    kind: str
    description: str
    group_key: str | None
    source_key: str
    counterparties: list[str]
    note: str | None = None


@dataclass
class DerivedGraph:
    """Everything `derive` produces, in deterministic order."""

    players: list[Player] = field(default_factory=list)
    picks: list[Pick] = field(default_factory=list)
    transactions: list[TransactionRow] = field(default_factory=list)
    movements: list[Movement] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def build_graph(
    feed_payload: dict[str, Any],
    snapshot: Snapshot,
    curated: CuratedEvents,
    corrections: Corrections,
) -> DerivedGraph:
    """Derive the whole graph from raw payloads plus curated files. Pure and deterministic."""
    rows = apply_drop_rows(feed_rows(feed_payload), corrections)
    person_ids = resolve_person_ids(snapshot, rows)
    identity = _feed_identity(rows)

    notes: list[str] = []
    transactions: list[Transaction] = [_baseline_transaction(snapshot, person_ids)]
    transactions += [
        group_to_transaction(group) for group in memphis_groups(rows, snapshot.as_of)
    ]
    _attach_curated_trades(transactions, curated, notes)
    transactions += _pick_trade_transactions(curated)
    transactions += _draft_selection_transactions(curated, notes)
    transactions += _event_transactions(curated)
    transactions += _curated_expiry_transactions(curated)

    apply_movement_corrections(transactions, corrections)
    transactions += _expiry_transactions(transactions)
    transactions += _signed_elsewhere_expiries(transactions, rows, notes)
    transactions += _pick_horizon_transactions(transactions, snapshot, curated)

    transactions.sort(key=lambda transaction: (transaction.occurred_on, transaction.id))
    numbered = _number_movements(transactions)
    numbered, skipped_ids = _skip_unheld_waivers(numbered, transactions, notes)
    movements = resolve_from_holders(numbered)
    live_ids = {movement.transaction_id for movement in movements}
    transactions = [
        transaction
        for transaction in transactions
        if transaction.id in live_ids or transaction.id not in skipped_ids
    ]

    return DerivedGraph(
        players=_player_rows(movements, identity, snapshot, person_ids, curated),
        picks=_pick_rows(snapshot, curated, movements),
        transactions=[
            TransactionRow(
                id=transaction.id,
                occurred_on=transaction.occurred_on,
                kind=transaction.kind,
                description=transaction.description,
                group_key=transaction.group_key,
                source_key=transaction.source_key,
                counterparties=list(transaction.counterparties),
                note=transaction.note,
            )
            for transaction in transactions
        ],
        movements=movements,
        notes=notes,
    )


def _feed_identity(rows: list[FeedRow]) -> dict[int, PlayerRef]:
    """Player identity from every feed row, including rows before the window.

    Lenient for the same reason as `snapshot.feed_identity_index`: this scans the whole
    cumulative feed, so a description from an unrelated team that the extractor cannot read
    is skipped, leaving a later row for the same player free to supply the name. Memphis rows
    that become movements still go through the strict extractor in `parse`.
    """
    identity: dict[int, PlayerRef] = {}
    for row in rows:
        if row.player_id <= 0 or row.player_id in identity:
            continue
        ref = try_player_ref(row)
        if ref is not None:
            identity[row.player_id] = ref
    return identity


def _baseline_transaction(snapshot: Snapshot, person_ids: dict[str, int]) -> Transaction:
    """The virtual opening-night node: every roster player and owned pick enters at MEM."""
    transaction = Transaction(
        id=f"OPENING-{snapshot.season}",
        occurred_on=snapshot.as_of,
        kind=KIND_BASELINE,
        description=BASELINE_DESCRIPTION,
        group_key=None,
        counterparties=[],
        source_key=SOURCE_KEY_SNAPSHOT,
    )
    for player in snapshot.players:
        transaction.movements.append(
            MovementSpec(
                asset_type="player",
                asset_id=str(person_ids[player.name]),
                to_holder=MEM,
                contract_type=player.contract_type,
            )
        )
    for pick in snapshot.picks:
        transaction.movements.append(
            MovementSpec(asset_type="pick", asset_id=pick.pick_id, to_holder=MEM)
        )
    return transaction


def _draft_consideration_note(transaction: Transaction) -> str:
    """Summarize a trade's draft-consideration legs as `draft consideration: MEM<-DAL; ...`.

    Order matches `transaction.draft_considerations`, i.e. the order the feed rows were
    parsed in, so the note is deterministic.
    """
    legs = "; ".join(
        f"{consideration.receiving}<-{consideration.sending}"
        for consideration in transaction.draft_considerations
    )
    return f"draft consideration: {legs}"


def _footnote_text(footnotes: list[str]) -> str:
    return "; ".join(footnotes)


def _pick_movements(picks_in: list[PickIn], picks_out: list[PickOut]) -> list[MovementSpec]:
    """Curated picks in (X -> MEM) and out (MEM -> X), each id checked for shape."""
    moves: list[MovementSpec] = []
    for pick_in in picks_in:
        parse_pick_id(pick_in.pick_id)
        moves.append(
            MovementSpec(
                asset_type="pick",
                asset_id=pick_in.pick_id,
                from_holder=pick_in.from_holder,
                to_holder=MEM,
                note=pick_in.source_url,
            )
        )
    for pick_out in picks_out:
        parse_pick_id(pick_out.pick_id)
        moves.append(
            MovementSpec(
                asset_type="pick",
                asset_id=pick_out.pick_id,
                from_holder=MEM,
                to_holder=pick_out.to_holder,
                note=pick_out.source_url,
            )
        )
    return moves


def _pick_trade_transactions(curated: CuratedEvents) -> list[Transaction]:
    """Turn curated pick-only trades (no feed row) into `trade` nodes with no group key."""
    transactions: list[Transaction] = []
    for entry in curated.pick_trades:
        check_pick_trade_id(entry)
        moves = _pick_movements(entry.picks_in, entry.picks_out)
        if not moves:
            raise CuratedEventsError(f"pick trade {entry.id} moves no picks")
        counterparties = sorted(
            {pick.from_holder for pick in entry.picks_in}
            | {pick.to_holder for pick in entry.picks_out}
        )
        received = ", ".join(pick.pick_id for pick in entry.picks_in) or "nothing"
        sent = ", ".join(pick.pick_id for pick in entry.picks_out) or "nothing"
        transaction = Transaction(
            id=entry.id,
            occurred_on=entry.date,
            kind=KIND_TRADE,
            description=(
                f"Pick-only trade with {entry.counterparty}: received {received}; sent {sent}."
            ),
            group_key=None,
            counterparties=counterparties,
            source_key=SOURCE_KEY_EVENTS,
            note=f"footnotes: {_footnote_text(entry.footnotes)}" if entry.footnotes else None,
        )
        transaction.movements.extend(moves)
        transactions.append(transaction)
    return transactions


def _attach_curated_trades(
    transactions: list[Transaction], curated: CuratedEvents, notes: list[str]
) -> None:
    """Attach curated pick movements (in and out) to the trade transactions they belong to.

    A trade with feed draft-consideration markers but no curated pick movements stays
    uncurated (W1): its note is the plain marker text when it has no footnotes either, or
    `"draft consideration: footnotes only: ..."` when the curator left a footnote instead of
    a pick row. A trade that does have curated pick movements gets the normal leg summary,
    with any footnotes folded in afterward so they persist onto the transaction.
    """
    by_group = {
        transaction.group_key: transaction
        for transaction in transactions
        if transaction.group_key is not None
    }
    for trade in curated.trades:
        transaction = by_group.get(trade.group_key)
        if transaction is None:
            raise CuratedEventsError(
                f"curated_events names group_key {trade.group_key!r}, which is not a parsed "
                "in-window Memphis transaction"
            )

        pick_moves = _pick_movements(trade.picks_in, trade.picks_out)

        has_markers = bool(transaction.draft_considerations)
        has_footnotes = bool(trade.footnotes)

        if pick_moves:
            transaction.movements.extend(pick_moves)
            note = _draft_consideration_note(transaction) if has_markers else None
            if has_footnotes:
                suffix = f"footnotes: {_footnote_text(trade.footnotes)}"
                note = f"{note}; {suffix}" if note else suffix
            transaction.note = note
        elif has_markers:
            if has_footnotes:
                transaction.note = (
                    f"draft consideration: footnotes only: {_footnote_text(trade.footnotes)}"
                )
            else:
                transaction.note = UNCURATED_NOTE
            notes.append(f"{transaction.id}: {transaction.note}")
        elif has_footnotes:
            transaction.note = f"footnotes: {_footnote_text(trade.footnotes)}"


def _draft_selection_transactions(
    curated: CuratedEvents, notes: list[str]
) -> list[Transaction]:
    """Turn curated draft selections into nodes where a pick strand becomes a player strand."""
    transactions: list[Transaction] = []
    for selection in curated.draft_selections:
        parse_pick_id(selection.pick_id)
        if selection.player_id is not None:
            player_id = selection.player_id
        else:
            player_id = synthetic_player_id(selection)
            notes.append(
                f"draft selection {selection.player_name} on {selection.date.isoformat()} "
                f"has no NBA person id yet: assigned synthetic id {player_id}"
            )

        description = f"Drafted {selection.player_name} #{selection.pick_no} with {selection.pick_id}."
        if selection.footnotes:
            description = f"{description} {' '.join(selection.footnotes)}"

        transaction = Transaction(
            id=draft_transaction_id(selection),
            occurred_on=selection.date,
            kind=KIND_DRAFT_SELECTION,
            description=description,
            group_key=None,
            counterparties=[],
            source_key=SOURCE_KEY_EVENTS,
        )
        transaction.movements.append(
            MovementSpec(
                asset_type="pick",
                asset_id=selection.pick_id,
                from_holder=MEM,
                to_holder=PICK_USED,
            )
        )
        transaction.movements.append(
            MovementSpec(
                asset_type="player",
                asset_id=str(player_id),
                from_holder=DRAFT_POOL,
                to_holder=MEM,
                contract_type=CONTRACT_DRAFT_RIGHTS,
            )
        )
        transactions.append(transaction)
    return transactions


def _event_transactions(curated: CuratedEvents) -> list[Transaction]:
    """Turn curated roster events (e.g. a contract void) into transactions."""
    transactions: list[Transaction] = []
    for event in curated.events:
        description = event.description
        if event.footnotes:
            description = f"{description} {' '.join(event.footnotes)}"

        transaction = Transaction(
            id=event.id,
            occurred_on=event.date,
            kind=event.kind,
            description=description,
            group_key=None,
            counterparties=[],
            source_key=SOURCE_KEY_EVENTS,
        )
        transaction.movements.append(
            MovementSpec(
                asset_type="player",
                asset_id=str(event.player_id),
                to_holder=event.to_holder,
                from_holder_placeholder=True,
                entering_holder=MEM,
            )
        )
        transactions.append(transaction)
    return transactions


def _pick_horizon_transactions(
    transactions: list[Transaction], snapshot: Snapshot, curated: CuratedEvents
) -> list[Transaction]:
    """The day after each curated draft, Memphis's own R1/R2 for year + 7 enter the graph.

    Only drafts whose day-after date falls inside the window (after the snapshot's as_of,
    up to the last other transaction) produce a node; earlier years are in the snapshot.
    """
    window_end = max((t.occurred_on for t in transactions), default=snapshot.as_of)
    result: list[Transaction] = []
    for draft in curated.drafts:
        on = draft.round2_date + dt.timedelta(days=1)
        if not snapshot.as_of < on <= window_end:
            continue
        horizon_year = draft.year + PICK_HORIZON_YEARS
        transaction = Transaction(
            id=horizon_transaction_id(horizon_year),
            occurred_on=on,
            kind=KIND_PICK_HORIZON,
            description=f"{horizon_year} picks become tradeable",
            group_key=None,
            counterparties=[],
            source_key=SOURCE_KEY_EVENTS,
        )
        for round_ in (1, 2):
            transaction.movements.append(
                MovementSpec(
                    asset_type="pick",
                    asset_id=f"{horizon_year}-R{round_}-{MEM}",
                    from_holder=HOLDER_NEW,
                    to_holder=MEM,
                )
            )
        result.append(transaction)
    return result


def _expiry_transaction(
    transaction_id: str,
    occurred_on: dt.date,
    description: str,
    player_id: str,
    source_key: str,
    note: str | None = None,
) -> Transaction:
    """A contract-ran-out node: one MEM -> FA movement."""
    expiry = Transaction(
        id=transaction_id,
        occurred_on=occurred_on,
        kind=KIND_EXPIRY,
        description=description,
        group_key=None,
        counterparties=[],
        source_key=source_key,
        note=note,
    )
    expiry.movements.append(
        MovementSpec(
            asset_type="player", asset_id=player_id, from_holder=MEM, to_holder=FREE_AGENCY
        )
    )
    return expiry


def _curated_expiry_transactions(curated: CuratedEvents) -> list[Transaction]:
    """Turn curated contract expirations into `expiry` nodes."""
    transactions: list[Transaction] = []
    for entry in curated.contract_expirations:
        description = "Contract expired (curated)"
        if entry.footnotes:
            description = f"{description} {' '.join(entry.footnotes)}"
        transactions.append(
            _expiry_transaction(
                expiry_transaction_id(entry.player_id, entry.date.year),
                entry.date,
                description,
                str(entry.player_id),
                SOURCE_KEY_EVENTS,
            )
        )
    return transactions


def _latest_june_30(after: dt.date, on_or_before: dt.date) -> dt.date | None:
    """The latest June 30 with after < date <= on_or_before, or None."""
    year = on_or_before.year
    candidate = dt.date(year, 6, 30)
    if candidate > on_or_before:
        candidate = dt.date(year - 1, 6, 30)
    return candidate if candidate > after else None


def _signed_elsewhere_expiries(
    transactions: list[Transaction], rows: list[FeedRow], notes: list[str]
) -> list[Transaction]:
    """End the Memphis strand of a player whose contract ran out, as the feed shows it.

    The feed never records a contract expiring. When a player Memphis still holds next
    appears in the feed on another team (a signing, trade receipt or claim dated after his
    last Memphis movement), his deal must have ended: the expiry lands on the latest June 30
    in (last Memphis movement, that row's date]. With no June 30 in that interval (an
    in-season departure the feed missed) it lands on the other team's date and a note is
    recorded for validate's W8. Rows about Memphis itself are already handled elsewhere, and a
    player whose last movement is already an exit (including a curated expiry, which wins) is
    left alone.
    """
    last_movement: dict[str, tuple[dt.date, str, str]] = {}
    for transaction in sorted(transactions, key=lambda t: (t.occurred_on, t.id)):
        for spec in transaction.movements:
            if spec.asset_type == "player":
                last_movement[spec.asset_id] = (
                    transaction.occurred_on,
                    transaction.id,
                    spec.to_holder,
                )
    existing_ids = {transaction.id for transaction in transactions}

    expiries: list[Transaction] = []
    for asset_id in sorted(last_movement, key=int):
        last_date, _, holder = last_movement[asset_id]
        if holder != MEM:
            continue
        candidates = [
            row
            for row in rows
            if row.player_id == int(asset_id)
            and row.team_id != MEM_TEAM_ID
            and row.additional_sort != MEM_TEAM_ID
            and row.team_id in TEAM_ID_TO_TRICODE
            and row.occurred_on > last_date
        ]
        if not candidates:
            continue
        other = min(candidates, key=lambda row: row.sort_key)
        expiry_date = _latest_june_30(last_date, other.occurred_on)
        fallback = expiry_date is None
        if expiry_date is None:
            expiry_date = other.occurred_on
        expiry_id = expiry_transaction_id(asset_id, expiry_date.year)
        if expiry_id in existing_ids:
            continue
        tricode = TEAM_ID_TO_TRICODE[other.team_id]
        note = None
        if fallback:
            note = (
                f"no June 30 between {last_date.isoformat()} and "
                f"{other.occurred_on.isoformat()}: expiry placed on the {tricode} row's date"
            )
            notes.append(
                f"{expiry_id}{EXPIRY_FALLBACK_MARKER}{last_date.isoformat()} and "
                f"{other.occurred_on.isoformat()} (player {asset_id}): expiry placed on "
                f"the {tricode} row's date"
            )
        expiries.append(
            _expiry_transaction(
                expiry_id,
                expiry_date,
                f"Contract expired; next signed by {tricode} on {other.occurred_on.isoformat()}",
                asset_id,
                SOURCE_KEY_FEED,
                note,
            )
        )
    return expiries


def _expiry_transactions(transactions: list[Transaction]) -> list[Transaction]:
    """Synthesize an `expiry` transaction for every ten-day signing nothing else resolves.

    An NBA 10-day contract runs 10 days (or 3 games, whichever is longer); we approximate
    with a flat 10 days since the feed never records the expiration itself. A signing is
    skipped here when the same player has any other movement dated after the signing and
    on/before the would-be expiry date - a second 10-day, a rest-of-season deal, a waiver, a
    trade - since that movement already ends the 10-day strand (a movement dated exactly on
    the 10th day wins the tie). For a second consecutive 10-day, this naturally attaches the
    expiry to the second signing instead of the first, because each ten-day movement is
    checked independently against the real movements already in `transactions`.
    """
    expiries: list[Transaction] = []
    for transaction in transactions:
        for movement in transaction.movements:
            if (
                movement.asset_type != "player"
                or movement.contract_type != CONTRACT_TEN_DAY
                or movement.to_holder != MEM
            ):
                continue
            expiry_date = transaction.occurred_on + dt.timedelta(days=10)
            if _has_superseding_movement(
                transactions, movement.asset_id, transaction.occurred_on, expiry_date
            ):
                continue
            digits = transaction.group_key.split()[-1]
            expiry = Transaction(
                id=f"Expire-{digits}",
                occurred_on=expiry_date,
                kind=KIND_EXPIRY,
                description="10-day contract expired",
                group_key=None,
                counterparties=[],
                source_key=transaction.source_key,
            )
            expiry.movements.append(
                MovementSpec(
                    asset_type="player",
                    asset_id=movement.asset_id,
                    from_holder=MEM,
                    to_holder=FREE_AGENCY,
                )
            )
            expiries.append(expiry)
    return expiries


def _has_superseding_movement(
    transactions: list[Transaction],
    asset_id: str,
    signing_date: dt.date,
    expiry_date: dt.date,
) -> bool:
    """True if `asset_id` has a player movement after `signing_date` and up to `expiry_date`."""
    for other in transactions:
        if not (signing_date < other.occurred_on <= expiry_date):
            continue
        if any(
            spec.asset_type == "player" and spec.asset_id == asset_id
            for spec in other.movements
        ):
            return True
    return False


def _number_movements(transactions: list[Transaction]) -> list[Movement]:
    """Flatten, order and number every movement (holder placeholders still unresolved)."""
    flattened: list[Movement] = []
    for transaction in transactions:
        for spec in transaction.movements:
            flattened.append(
                Movement(
                    transaction_id=transaction.id,
                    occurred_on=transaction.occurred_on,
                    asset_type=spec.asset_type,
                    asset_id=spec.asset_id,
                    to_holder=spec.to_holder,
                    from_holder=spec.from_holder,
                    contract_type=spec.contract_type,
                    note=spec.note,
                    from_holder_placeholder=spec.from_holder_placeholder,
                    entering_holder=spec.entering_holder,
                )
            )

    flattened.sort(
        key=lambda movement: (
            movement.occurred_on,
            movement.transaction_id,
            movement.asset_type,
            movement.asset_id,
        )
    )
    _reject_duplicates(flattened)
    return [
        Movement(**{**asdict(movement), "sequence": index})
        for index, movement in enumerate(flattened, start=1)
    ]


def _skip_unheld_waivers(
    movements: list[Movement], transactions: list[Transaction], notes: list[str]
) -> tuple[list[Movement], set[str]]:
    """Drop waiver movements for players Memphis does not hold at that point in their timeline.

    The feed omits training-camp signings but lists the camp cuts, so a waiver can leave a
    player with no prior Memphis movement (or one that already ended at FA). Only waivers are
    skipped: any other kind leaving an unheld player stays in the graph so validate E1 fails
    loudly. Each player's movements are walked in canonical timeline order, and a skipped
    movement does not count as "prior". Returns the kept movements and the ids of transactions
    that lost a row, so the caller can drop any left empty.
    """
    kinds = {transaction.id: transaction.kind for transaction in transactions}
    names = {
        str(player.id): player.full_name
        for transaction in transactions
        for player in transaction.players
    }
    skipped: list[Movement] = []
    for (asset_type, asset_id), asset_movements in by_asset(movements).items():
        if asset_type != "player":
            continue
        holder: str | None = None
        for movement in asset_movements:
            if (
                kinds[movement.transaction_id] == KIND_WAIVER
                and movement.from_holder == MEM
                and holder != MEM
            ):
                skipped.append(movement)
                continue
            holder = movement.to_holder

    skipped_sequences = {movement.sequence for movement in skipped}
    for movement in sorted(skipped, key=movement_sort_key):
        notes.append(
            f"{movement.transaction_id}{SKIPPED_WAIVER_MARKER}{names[movement.asset_id]} "
            f"({movement.asset_id}): not held by MEM (camp signing absent from feed)"
        )
    kept = [
        replace(movement, sequence=index)
        for index, movement in enumerate(
            (m for m in movements if m.sequence not in skipped_sequences), start=1
        )
    ]
    return kept, {movement.transaction_id for movement in skipped}


def _reject_duplicates(movements: list[Movement]) -> None:
    seen: set[tuple[str, str, str]] = set()
    for movement in movements:
        key = (movement.transaction_id, movement.asset_type, movement.asset_id)
        if key in seen:
            raise DeriveError(f"duplicate movement for {key}")
        seen.add(key)


def _player_rows(
    movements: list[Movement],
    identity: dict[int, PlayerRef],
    snapshot: Snapshot,
    person_ids: dict[str, int],
    curated: CuratedEvents,
) -> list[Player]:
    """One row per player that appears in a movement, named from the feed where possible."""
    snapshot_names = {person_id: name for name, person_id in person_ids.items()}
    curated_names = {
        (selection.player_id if selection.player_id is not None else synthetic_player_id(selection)): (
            selection.player_name
        )
        for selection in curated.draft_selections
    }
    curated_names.update(
        {event.player_id: event.player_name for event in curated.events}
    )
    curated_names.update(
        {entry.player_id: entry.player_name for entry in curated.contract_expirations}
    )

    players: list[Player] = []
    for person_id in sorted(
        {int(movement.asset_id) for movement in movements if movement.asset_type == "player"}
    ):
        ref = identity.get(person_id)
        if ref is not None:
            players.append(Player(id=person_id, full_name=ref.full_name, slug=ref.slug or None))
            continue
        full_name = snapshot_names.get(person_id) or curated_names.get(person_id)
        if full_name is None:
            raise DeriveError(f"no name available for player id {person_id}")
        players.append(Player(id=person_id, full_name=full_name, slug=None))
    return players


def _pick_rows(
    snapshot: Snapshot, curated: CuratedEvents, movements: list[Movement]
) -> list[Pick]:
    """Snapshot inventory plus any pick referenced in-window, parsed from its natural key."""
    picks: dict[str, Pick] = {}
    for snapshot_pick in snapshot.picks:
        picks[snapshot_pick.pick_id] = Pick(
            id=snapshot_pick.pick_id,
            draft_year=snapshot_pick.draft_year,
            round=snapshot_pick.round,
            original_team=snapshot_pick.original_team,
            protections=snapshot_pick.protections,
        )

    protections: dict[str, str | None] = {}
    for trade in [*curated.trades, *curated.pick_trades]:
        for pick_in in trade.picks_in:
            protections[pick_in.pick_id] = pick_in.protections
        for pick_out in trade.picks_out:
            protections[pick_out.pick_id] = pick_out.protections
    for movement in movements:
        if movement.asset_type != "pick" or movement.asset_id in picks:
            continue
        draft_year, round_, original_team = parse_pick_id(movement.asset_id)
        picks[movement.asset_id] = Pick(
            id=pick_id_for(draft_year, round_, original_team),
            draft_year=draft_year,
            round=round_,
            original_team=original_team,
            protections=protections.get(movement.asset_id),
        )
    return [picks[pick_id] for pick_id in sorted(picks)]


def graph_to_dict(graph: DerivedGraph) -> dict[str, Any]:
    """Serialize a graph deterministically, for --dry-run output and equality checks."""
    return {
        "players": [asdict(player) for player in graph.players],
        "picks": [asdict(pick) for pick in graph.picks],
        "transactions": [
            {**asdict(transaction), "occurred_on": transaction.occurred_on.isoformat()}
            for transaction in graph.transactions
        ],
        "movements": [
            {
                "sequence": movement.sequence,
                "transaction_id": movement.transaction_id,
                "occurred_on": movement.occurred_on.isoformat(),
                "asset_type": movement.asset_type,
                "asset_id": movement.asset_id,
                "from_holder": movement.from_holder,
                "to_holder": movement.to_holder,
                "contract_type": movement.contract_type,
                "note": movement.note,
            }
            for movement in graph.movements
        ],
        "notes": list(graph.notes),
    }


def graph_to_json(graph: DerivedGraph) -> str:
    """Pretty, stable JSON for `lineage derive --dry-run`."""
    return json.dumps(graph_to_dict(graph), indent=2, sort_keys=True)


def _insert_statements(prefix: str, rows: list[tuple]) -> list[tuple[str, tuple]]:
    """Chunk `rows` into multi-row INSERTs that respect D1's per-statement limits."""
    if not rows:
        return []
    group = "(" + ", ".join("?" * len(rows[0])) + ")"
    statements: list[tuple[str, tuple]] = []
    chunk: list[tuple] = []
    chunk_params = 0
    chunk_bytes = len(prefix)
    for row in rows:
        row_bytes = len(group) + 2 + sum(len(str(value).encode()) for value in row if value is not None)
        if chunk and (
            chunk_params + len(row) > MAX_STATEMENT_PARAMS
            or chunk_bytes + row_bytes > MAX_STATEMENT_BYTES
        ):
            statements.append(_chunk_statement(prefix, group, chunk))
            chunk, chunk_params, chunk_bytes = [], 0, len(prefix)
        chunk.append(row)
        chunk_params += len(row)
        chunk_bytes += row_bytes
    statements.append(_chunk_statement(prefix, group, chunk))
    return statements


def _chunk_statement(prefix: str, group: str, chunk: list[tuple]) -> tuple[str, tuple]:
    params = tuple(value for row in chunk for value in row)
    return prefix + ", ".join([group] * len(chunk)), params


def load_graph(db, graph: DerivedGraph, source_record_ids: dict[str, int]) -> None:
    """Delete the derived tables child-first and reinsert the whole graph in one batch."""
    missing = sorted(
        {transaction.source_key for transaction in graph.transactions}
        - set(source_record_ids)
    )
    if missing:
        raise DeriveError(f"no source_record id for source key(s): {', '.join(missing)}")

    statements: list[tuple[str, tuple]] = [(sql, ()) for sql in DELETE_SQL]
    statements += _insert_statements(
        INSERT_PLAYER_SQL,
        [(player.id, player.full_name, player.slug) for player in graph.players],
    )
    statements += _insert_statements(
        INSERT_PICK_SQL,
        [
            (pick.id, pick.draft_year, pick.round, pick.original_team, pick.protections)
            for pick in graph.picks
        ],
    )
    statements += _insert_statements(
        INSERT_TRANSACTION_SQL,
        [
            (
                transaction.id,
                transaction.occurred_on.isoformat(),
                transaction.kind,
                transaction.description,
                transaction.group_key,
                source_record_ids[transaction.source_key],
                json.dumps(transaction.counterparties),
                transaction.note,
            )
            for transaction in graph.transactions
        ],
    )
    statements += _insert_statements(
        INSERT_MOVEMENT_SQL,
        [
            (
                movement.transaction_id,
                movement.asset_type,
                movement.asset_id,
                movement.from_holder,
                movement.to_holder,
                movement.contract_type,
                movement.note,
            )
            for movement in graph.movements
        ],
    )
    db.batch(statements)


def select_feed_payload(db, store) -> tuple[int, dict[str, Any]]:
    """Return (source_record id, payload) for the most recently fetched feed record."""
    rows = db.query(
        "SELECT id, r2_key FROM source_record WHERE source = ? "
        "ORDER BY fetched_at DESC, id DESC LIMIT 1",
        (SOURCE_FEED,),
    )
    if not rows:
        raise DeriveError(
            f"no source_record with source={SOURCE_FEED!r}; run `lineage fetch` first"
        )
    source_record_id, r2_key = rows[0]
    return source_record_id, json.loads(store.get(r2_key))


def load_inputs(data_dir: Path) -> tuple[Snapshot, CuratedEvents, Corrections]:
    """Read the three curated data files."""
    return (
        load_snapshot(data_dir / SNAPSHOT_FILE),
        load_curated_events(data_dir / "curated_events.json"),
        load_corrections(data_dir / "corrections.json"),
    )


def load_checkpoints(data_dir: Path) -> list[Snapshot]:
    """Read the audited later opening-night snapshots, oldest first."""
    return [load_snapshot(data_dir / name) for name in CHECKPOINT_FILES]


def print_counts(graph: DerivedGraph) -> None:
    """Print the derived row counts, plus any notes validate should look at."""
    print(
        f"players={len(graph.players)} picks={len(graph.picks)} "
        f"transactions={len(graph.transactions)} movements={len(graph.movements)}"
    )
    for note in graph.notes:
        print(f"note: {note}")
