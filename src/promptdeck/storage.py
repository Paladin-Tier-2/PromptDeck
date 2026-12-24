"""Source-aware, non-destructive TOML editing, archiving, and undo.

PromptDeck keeps user TOML files as the single source of truth. Every mutation
follows the same safety contract:

1. ``tomlkit`` is imported lazily inside write functions so normal overlay
   startup pays zero parser overhead.
2. Loaded files are SHA-256 snapshotted and re-checked immediately before
   writing so external edits are never overwritten silently.
3. All file updates are atomic (temp file + ``fsync`` + ``os.replace``) with
   automatic multi-file rollback on failure.
4. Every operation returns an :class:`UndoEntry` capable of reversing both
   on-disk TOML edits and overlay selection state.
"""

import glob
import hashlib
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple
from uuid import uuid4

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

from .config import (
    Deck,
    DeckConfigError,
    _deck_order,
    _include_patterns,
    _parse_decks,
    _read_toml,
    order_by_deck_names,
)


class StorageError(ValueError):
    """Raised when a card management operation cannot safely edit TOML."""


class ExternalModificationError(StorageError):
    """Raised when a TOML file changed on disk after it was loaded."""


@dataclass(frozen=True)
class FileSnapshot:
    """Captured raw bytes and digest for one TOML source file.

    Attributes
    ----------
    path : Path
        Resolved absolute path of the file.
    content : bytes
        Exact raw bytes read when the deck tree was scanned.
    sha256 : str
        Hex-encoded SHA-256 digest of ``content``.
    """

    path: Path
    content: bytes
    sha256: str


@dataclass(frozen=True)
class DeckLocation:
    """Origin of one deck inside its defining TOML file.

    Attributes
    ----------
    file_path : Path
        Resolved TOML file containing the deck.
    deck_index : int
        Zero-based index inside that file's ``decks`` array.
    deck_name : str
        Human-readable deck name parsed from TOML.
    """

    file_path: Path
    deck_index: int
    deck_name: str


@dataclass(frozen=True)
class CardLocation:
    """Origin of one card inside its defining TOML file.

    Attributes
    ----------
    file_path : Path
        Resolved TOML file containing the card.
    deck_index : int
        Zero-based index of the owning deck inside ``file_path``.
    card_index : int
        Zero-based index of the card inside that deck's ``cards`` array.
    deck_name : str
        Name of the owning deck.
    """

    file_path: Path
    deck_index: int
    card_index: int
    deck_name: str


@dataclass(frozen=True)
class LoadedSources:
    """Loaded decks alongside source file mappings and snapshots.

    Attributes
    ----------
    decks : list[Deck]
        Flat ordered list of decks matching :func:`promptdeck.config.load_decks`.
    deck_locations : list[DeckLocation]
        Source location for each deck in ``decks``.
    card_locations : list[list[CardLocation]]
        Source location for each card, indexed as ``[deck_index][card_index]``.
    snapshots : dict[Path, FileSnapshot]
        Raw bytes and SHA-256 digest captured for every visited TOML file.
    """

    decks: list[Deck]
    deck_locations: list[DeckLocation]
    card_locations: list[list[CardLocation]]
    snapshots: dict[Path, FileSnapshot]


@dataclass(frozen=True)
class UndoEntry:
    """Reversible multi-file TOML mutation and overlay selection state.

    Attributes
    ----------
    label : str
        Short description shown in status notifications after undoing.
    before_files : dict[Path, bytes or None]
        Exact file bytes before the mutation (``None`` means the file did not
        exist and should be deleted on undo).
    after_hashes : dict[Path, str or None]
        Expected SHA-256 digests after the mutation used to detect external
        edits before applying undo.
    deck_index : int
        Overlay deck index to restore on undo.
    card_index : int
        Overlay card index to restore on undo.
    """

    label: str
    before_files: dict[Path, bytes | None]
    after_hashes: dict[Path, str | None]
    deck_index: int
    card_index: int


@dataclass(frozen=True)
class ArchivedCard:
    """Archived card metadata plus serialized TOML for lossless restoration.

    Attributes
    ----------
    id : str
        Unique 12-character hex identifier for this archive entry.
    deck_name : str
        Original deck name.
    deck_file : Path
        Original TOML file path from which the card was archived.
    deck_index_in_file : int
        Original zero-based deck position inside ``deck_file``.
    deck_raw : str or None
        Serialized single-deck TOML preserved when archiving removed the
        deck's last card, or ``None`` if the deck remained on disk.
    card_index : int
        Original zero-based card position inside the deck.
    card_raw : str
        Serialized single-card TOML preserving comments and custom fields.
    title : str
        Card title displayed in the restore selector.
    key : str
        Optional single-character card shortcut.
    body : str
        Card prompt text without trailing newline.
    archived_at : str
        UTC ISO-8601 timestamp recorded when the card was archived.
    """

    id: str
    deck_name: str
    deck_file: Path
    deck_index_in_file: int
    deck_raw: str | None
    card_index: int
    card_raw: str
    title: str
    key: str
    body: str
    archived_at: str


class RestoreResult(NamedTuple):
    """Outcome returned by :func:`restore_archived_card`.

    Attributes
    ----------
    undo : UndoEntry
        Undo record reversing the restore and re-adding the archive entry.
    deck_index : int or None
        Existing global deck index when restored into a live deck, or ``None``
        when the owning deck had to be recreated in its original file.
    card_index : int
        Zero-based card index inside the target deck.
    """

    undo: UndoEntry
    deck_index: int | None
    card_index: int


def _sha256(data: bytes) -> str:
    """Compute a lowercase hex SHA-256 digest for ``data``.

    Parameters
    ----------
    data : bytes
        Raw byte sequence to hash.

    Returns
    -------
    str
        64-character hex SHA-256 digest.
    """
    return hashlib.sha256(data).hexdigest()


def _snapshot_file(path: Path) -> FileSnapshot:
    """Read a file from disk and capture its bytes and SHA-256 digest.

    Parameters
    ----------
    path : Path
        Path to an existing TOML file.

    Returns
    -------
    FileSnapshot
        Resolved path, raw bytes, and SHA-256 digest.
    """
    resolved = path.resolve()
    content = resolved.read_bytes()

    return FileSnapshot(path=resolved, content=content, sha256=_sha256(content))


def _read_optional_file(path: Path) -> bytes | None:
    """Read ``path`` if it exists, otherwise return ``None``.

    Parameters
    ----------
    path : Path
        File path to inspect.

    Returns
    -------
    bytes or None
        File bytes when ``path`` exists, otherwise ``None``.
    """
    return path.read_bytes() if path.exists() else None


def _digest_optional(data: bytes | None) -> str | None:
    """Return the SHA-256 digest of ``data`` or ``None`` when absent.

    Parameters
    ----------
    data : bytes or None
        Raw file bytes, or ``None`` for a non-existent file.

    Returns
    -------
    str or None
        Hex digest for ``bytes``, or ``None``.
    """
    return _sha256(data) if data is not None else None


def _verify_file_bytes(path: Path, expected: bytes | None) -> None:
    """Ensure ``path`` on disk still matches ``expected`` bytes.

    Parameters
    ----------
    path : Path
        File path to check on disk.
    expected : bytes or None
        Bytes expected on disk (``None`` means the file must not exist).

    Returns
    -------
    None

    Raises
    ------
    ExternalModificationError
        If the current on-disk state differs from ``expected``.
    """
    actual_digest = _digest_optional(_read_optional_file(path))
    expected_digest = _digest_optional(expected)
    if actual_digest != expected_digest:
        raise ExternalModificationError(f"External modification detected in {path.name}")


def _verify_snapshot(snapshot: FileSnapshot) -> None:
    """Ensure a previously snapshotted TOML file has not changed externally.

    Parameters
    ----------
    snapshot : FileSnapshot
        Snapshot captured when sources were scanned.

    Returns
    -------
    None

    Raises
    ------
    ExternalModificationError
        If the file was deleted or modified after ``snapshot`` was taken.
    """
    if not snapshot.path.is_file():
        raise ExternalModificationError(f"File removed externally: {snapshot.path.name}")

    if _sha256(snapshot.path.read_bytes()) != snapshot.sha256:
        raise ExternalModificationError(
            f"External modification detected in {snapshot.path.name}"
        )


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """Atomically replace ``path`` with ``data`` while preserving file mode.

    Parameters
    ----------
    path : Path
        Destination file path.
    data : bytes
        Complete byte payload to write durably.

    Returns
    -------
    None
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    existing_mode = path.stat().st_mode if path.exists() else None
    descriptor, temp_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    temp_path = Path(temp_name)

    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if existing_mode is not None:
            os.chmod(temp_path, existing_mode)
        os.replace(temp_path, path)
    except Exception:
        if temp_path.exists():
            temp_path.unlink()
        raise


def _write_with_rollback(
    targets: dict[Path, bytes | None],
    rollback: dict[Path, bytes | None],
) -> None:
    """Write or delete multiple files, restoring ``rollback`` if any write fails.

    Parameters
    ----------
    targets : dict[Path, bytes or None]
        Desired new bytes for each path (``None`` deletes the file).
    rollback : dict[Path, bytes or None]
        Prior bytes for each path restored in reverse order on error.

    Returns
    -------
    None
    """
    written_paths: list[Path] = []
    try:
        for path, payload in targets.items():
            if payload is None:
                if path.exists():
                    path.unlink()
            else:
                _atomic_write_bytes(path, payload)
            written_paths.append(path)
    except Exception:
        for path in reversed(written_paths):
            previous_payload = rollback[path]
            if previous_payload is None:
                if path.exists():
                    path.unlink()
            else:
                _atomic_write_bytes(path, previous_payload)
        raise


def _commit_writes(
    expected_bytes: dict[Path, bytes | None],
    new_contents: dict[Path, bytes | None],
    deck_index: int,
    card_index: int,
    label: str,
) -> UndoEntry:
    """Verify untouched snapshots, write changes atomically, and return undo data.

    Parameters
    ----------
    expected_bytes : dict[Path, bytes or None]
        Expected current file bytes for every target path.
    new_contents : dict[Path, bytes or None]
        Replacement file bytes for every target path.
    deck_index : int
        Overlay deck index to restore on undo.
    card_index : int
        Overlay card index to restore on undo.
    label : str
        Human-readable label describing the operation.

    Returns
    -------
    UndoEntry
        Undo record reversing the committed disk writes and overlay focus.

    Raises
    ------
    ExternalModificationError
        If any target file changed externally before writing.
    """
    for path, expected in expected_bytes.items():
        _verify_file_bytes(path, expected)

    _write_with_rollback(new_contents, expected_bytes)
    after_hashes = {
        path: _digest_optional(payload) for path, payload in new_contents.items()
    }

    return UndoEntry(
        label=label,
        before_files=dict(expected_bytes),
        after_hashes=after_hashes,
        deck_index=deck_index,
        card_index=card_index,
    )


def _validate_card_inputs(title: str, body: str) -> tuple[str, str]:
    """Normalize and validate user-entered card title and body text.

    Parameters
    ----------
    title : str
        Raw title from the card editor.
    body : str
        Raw Markdown body from the card editor.

    Returns
    -------
    tuple[str, str]
        Trimmed title and newline-normalized body text.

    Raises
    ------
    StorageError
        If either ``title`` or ``body`` is empty after trimming.
    """
    clean_title = title.strip()
    clean_body = body.replace("\r\n", "\n").replace("\r", "\n").strip()

    if not clean_title:
        raise StorageError("Title cannot be empty")
    if not clean_body:
        raise StorageError("Body cannot be empty")

    return clean_title, clean_body


def _detect_newline(text: str) -> str:
    """Infer whether a TOML file predominantly uses CRLF or LF line endings.

    Parameters
    ----------
    text : str
        Decoded TOML file contents.

    Returns
    -------
    str
        ``"\\r\\n"`` when CRLF dominates; otherwise ``"\\n"``.
    """
    crlf_count = text.count("\r\n")
    lf_only_count = text.count("\n") - crlf_count

    return "\r\n" if crlf_count > lf_only_count else "\n"


def _encode_document(document, path: Path, newline: str = "\n") -> bytes:
    """Serialize a ``tomlkit`` document, normalize line endings, and verify TOML.

    Parameters
    ----------
    document : tomlkit.TOMLDocument
        Mutated TOML document to serialize.
    path : Path
        Target file path used in error reporting.
    newline : str, optional
        Line ending sequence to preserve (``"\\n"`` or ``"\\r\\n"``).

    Returns
    -------
    bytes
        UTF-8 encoded TOML bytes verified with ``tomllib.loads()``.

    Raises
    ------
    StorageError
        If the serialized output fails strict TOML parsing.
    """
    import tomlkit

    rendered = tomlkit.dumps(document)
    # Normalize mixed newlines introduced by tomlkit multiline strings on CRLF files.
    if newline == "\r\n":
        rendered = rendered.replace("\r\n", "\n").replace("\n", "\r\n")

    try:
        tomllib.loads(rendered)
    except tomllib.TOMLDecodeError as exc:
        raise StorageError(f"Generated invalid TOML for {path.name}: {exc}") from exc

    return rendered.encode("utf-8")


def _body_item(value: str, newline: str):
    """Build the cleanest ``tomlkit`` string item for a card prompt body.

    Single-line strings without quotes or backslashes stay compact basic
    strings. Multi-line prompts prefer literal triple-quoted strings (``'''``)
    when valid so backslashes and LaTeX stay unescaped, falling back to
    multiline basic strings (``\"\"\"``) otherwise.

    Parameters
    ----------
    value : str
        Card body text.
    newline : str
        Target line ending sequence (``"\\n"`` or ``"\\r\\n"``).

    Returns
    -------
    tomlkit.items.String
        Formatted TOML string item.
    """
    import tomlkit

    normalized = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    is_simple_single_line = (
        "\n" not in normalized and '"' not in normalized and "\\" not in normalized
    )
    if is_simple_single_line:
        return tomlkit.string(normalized)

    body_text = normalized.replace("\n", newline)
    has_control_chars = any(
        ord(char) < 0x20 and char not in ("\n", "\r", "\t") for char in body_text
    )
    can_use_literal = (
        not has_control_chars
        and "\x7f" not in body_text
        and "'''" not in body_text
        and not body_text.endswith("'")
    )
    if can_use_literal:
        return tomlkit.string(
            f"{newline}{body_text}{newline}",
            literal=True,
            multiline=True,
        )

    return tomlkit.string(f"{newline}{body_text}{newline}", multiline=True)


def _adapt_card_container(card_item, target_cards):
    """Convert a card table into the container style used by ``target_cards``.

    Parameters
    ----------
    card_item : Mapping
        Card fields extracted from a ``tomlkit`` document.
    target_cards : tomlkit.items.Array or tomlkit.items.AoT
        Destination ``cards`` collection indicating inline-table vs array-of-tables.

    Returns
    -------
    tomlkit.items.InlineTable or tomlkit.items.Table
        Container matching ``target_cards`` with all fields preserved.
    """
    import tomlkit
    from tomlkit.items import Array

    container = tomlkit.inline_table() if isinstance(target_cards, Array) else tomlkit.table()
    for field, value in card_item.items():
        container[field] = value

    return container


def _build_card_item(target_cards, title: str, key: str, body: str, newline: str):
    """Construct a new ``tomlkit`` card item matching the target deck's layout.

    Parameters
    ----------
    target_cards : tomlkit.items.Array or tomlkit.items.AoT
        Destination ``cards`` container inside the deck.
    title : str
        Validated card title.
    key : str
        Optional single-character shortcut key.
    body : str
        Validated card Markdown body.
    newline : str
        Line ending sequence used by the destination file.

    Returns
    -------
    tomlkit.items.InlineTable or tomlkit.items.Table
        Ready-to-insert card table.
    """
    import tomlkit
    from tomlkit.items import Array

    item = tomlkit.inline_table() if isinstance(target_cards, Array) else tomlkit.table()
    item["title"] = title

    clean_key = key.strip()
    if clean_key:
        item["key"] = clean_key

    item["body"] = _body_item(body, newline)
    return item


def _remove_card_from_document(
    document,
    deck_index: int,
    card_index: int,
    remove_empty_deck: bool,
) -> tuple[object, object | None]:
    """Remove one card from ``document`` and return detached card/deck snapshots.

    Parameters
    ----------
    document : tomlkit.TOMLDocument
        Parsed source document mutated in place.
    deck_index : int
        Zero-based deck index inside ``document["decks"]``.
    card_index : int
        Zero-based card index inside that deck's ``cards``.
    remove_empty_deck : bool
        Whether removing the deck's final card is permitted (which also removes
        the empty deck so ``config.py`` continues to parse cleanly).

    Returns
    -------
    tuple[object, object or None]
        Detached snapshot of the removed card, and a detached snapshot of the
        removed deck when the deck became empty (otherwise ``None``).

    Raises
    ------
    StorageError
        If removing the card would leave zero decks across the entire config.
    """
    import tomlkit

    decks = document["decks"]
    deck = decks[deck_index]
    cards = deck["cards"]
    removed_card = cards[card_index]
    card_snapshot = tomlkit.parse(tomlkit.dumps({"cards": [removed_card]}))["cards"][0]

    if len(cards) == 1:
        if not remove_empty_deck:
            raise StorageError("Cannot remove the last card in the only deck")

        deck_snapshot = tomlkit.parse(tomlkit.dumps({"decks": [deck]}))["decks"][0]
        # Deleting the last AoT entry via del decks[0] leaves `decks = []`; delete the key instead.
        if len(decks) == 1:
            del document["decks"]
        else:
            del decks[deck_index]
        return card_snapshot, deck_snapshot

    del cards[card_index]
    return card_snapshot, None


def _insert_card_into_deck(deck, card_item, card_index: int | None) -> None:
    """Insert ``card_item`` into ``deck["cards"]`` at ``card_index`` or the end.

    Parameters
    ----------
    deck : tomlkit.items.Table or tomlkit.items.InlineTable
        Target deck table mutated in place.
    card_item : Mapping
        Card table to adapt and insert.
    card_index : int or None
        Target zero-based index, or ``None`` to append at the end.

    Returns
    -------
    None
    """
    import tomlkit
    from tomlkit.items import Array

    if "cards" not in deck or (isinstance(deck["cards"], Array) and len(deck["cards"]) == 0):
        deck["cards"] = tomlkit.aot()

    cards = deck["cards"]
    adapted_card = _adapt_card_container(card_item, cards)
    if card_index is None or card_index >= len(cards):
        cards.append(adapted_card)
    else:
        cards.insert(max(0, card_index), adapted_card)


def _insert_deck_into_document(document, deck_item, deck_index: int) -> None:
    """Insert a recreated deck table into ``document["decks"]``.

    Parameters
    ----------
    document : tomlkit.TOMLDocument
        Target TOML document mutated in place.
    deck_item : Mapping
        Serialized deck table to reinsert.
    deck_index : int
        Preferred zero-based deck position inside the file.

    Returns
    -------
    None
    """
    import tomlkit
    from tomlkit.items import Array

    missing_decks = "decks" not in document or (
        isinstance(document["decks"], Array) and len(document["decks"]) == 0
    )
    if missing_decks:
        document["decks"] = tomlkit.aot()

    decks = document["decks"]
    if isinstance(decks, Array):
        adapted_deck = tomlkit.inline_table()
        for field, value in deck_item.items():
            adapted_deck[field] = value
    else:
        adapted_deck = deck_item

    if deck_index < len(decks):
        decks.insert(max(0, deck_index), adapted_deck)
    else:
        decks.append(adapted_deck)


def _last_leaf_table(table):
    """Return the deepest trailing ``Table`` owning inter-table trivia.

    In ``tomlkit``, blank lines and comments that sit after a ``[[decks]]``
    block are attached to the tail of its last nested ``[[decks.cards]]``
    table rather than the outer deck table itself.

    Parameters
    ----------
    table : tomlkit.items.Table
        Outer ``AoT`` table entry to inspect.

    Returns
    -------
    tomlkit.items.Table
        Innermost trailing table whose body holds the slot's trailing trivia.
    """
    from tomlkit.items import AoT

    for key, item in reversed(table.value.body):
        if key is not None:
            if isinstance(item, AoT) and item.body:
                return _last_leaf_table(item.body[-1])
            return table

    return table


def _detach_table_tail(table) -> tuple[object, list]:
    """Split trailing comments and blank lines off an ``AoT`` table entry.

    Also ensures the last key-value item ends with a newline so moving an
    EOF entry into an earlier slot never fuses onto the next table header.

    Parameters
    ----------
    table : tomlkit.items.Table
        ``AoT`` table entry to detach trailing trivia from.

    Returns
    -------
    tuple[tomlkit.items.Table, list]
        Leaf table mutated in place and its detached trailing ``(None, item)``
        body rows.
    """
    leaf = _last_leaf_table(table)
    body = leaf.value.body
    last_kv_index = -1

    for index, (key, _item) in enumerate(body):
        if key is not None:
            last_kv_index = index

    if last_kv_index >= 0:
        last_item = body[last_kv_index][1]
        if hasattr(last_item, "trivia") and not last_item.trivia.trail.endswith("\n"):
            last_item.trivia.trail += "\n"

    tail = list(body[last_kv_index + 1 :])
    leaf.value._body = list(body[: last_kv_index + 1])

    return leaf, tail


def _swap_toml_sequence(sequence, first_index: int, second_index: int) -> None:
    """Swap two items inside a ``tomlkit`` ``AoT`` or inline ``Array``.

    For ``[[...]]`` arrays of tables, trailing inter-table comments stay anchored
    to their original file slots so EOF and section header comments never drift.

    Parameters
    ----------
    sequence : tomlkit.items.AoT or tomlkit.items.Array
        Collection mutated in place.
    first_index : int
        Zero-based index of the first item.
    second_index : int
        Zero-based index of the second item.

    Returns
    -------
    None
    """
    from tomlkit.items import AoT

    if not isinstance(sequence, AoT):
        sequence[first_index], sequence[second_index] = (
            sequence[second_index],
            sequence[first_index],
        )
        return

    first_table = sequence.body[first_index]
    second_table = sequence.body[second_index]
    first_leaf, first_tail = _detach_table_tail(first_table)
    second_leaf, second_tail = _detach_table_tail(second_table)

    sequence.body[first_index], sequence.body[second_index] = second_table, first_table
    # Keep each slot's trailing whitespace/comments anchored at its original position.
    second_leaf.value._body.extend(first_tail)
    first_leaf.value._body.extend(second_tail)


def scan_sources(deck_source: Path) -> LoadedSources:
    """Load decks along with source file locations and content snapshots.

    Follows the exact same recursive ``include`` traversal, filename sort
    order, and optional root ``deck_order`` as :func:`promptdeck.config.load_decks`
    so deck and card indices align one-to-one.

    Parameters
    ----------
    deck_source : Path
        Root deck TOML file containing ``decks`` or ``include`` patterns.

    Returns
    -------
    LoadedSources
        Loaded decks, source file coordinates, and SHA-256 file snapshots.

    Raises
    ------
    DeckConfigError
        If ``deck_source`` does not exist, contains invalid TOML, or yields no
        decks.
    """
    source = deck_source.expanduser().resolve()
    if not source.is_file():
        raise DeckConfigError(f"Configuration not found: {source}")

    deck_entries: list[tuple[Deck, DeckLocation, list[CardLocation]]] = []
    snapshots: dict[Path, FileSnapshot] = {}
    root_deck_order: list[str] = []

    def walk(path: Path, visited: set[Path], is_root: bool = False) -> None:
        nonlocal root_deck_order

        resolved = path.resolve()
        if resolved in visited:
            return
        visited.add(resolved)

        data = _read_toml(resolved)
        snapshots[resolved] = _snapshot_file(resolved)
        if is_root:
            root_deck_order = _deck_order(data.get("deck_order", []), resolved)

        parsed_decks = _parse_decks(data.get("decks", []), resolved)

        for local_deck_index, deck in enumerate(parsed_decks):
            location = DeckLocation(resolved, local_deck_index, deck.name)
            cards = [
                CardLocation(resolved, local_deck_index, local_card_index, deck.name)
                for local_card_index in range(len(deck.cards))
            ]
            deck_entries.append((deck, location, cards))

        for pattern in _include_patterns(data.get("include", []), resolved):
            matches = sorted(glob.glob(str(resolved.parent / pattern)))
            for match in matches:
                walk(Path(match), visited)

    walk(source, set(), is_root=True)
    if not deck_entries:
        raise DeckConfigError(f"No decks found in {source}")

    ordered_entries = order_by_deck_names(
        deck_entries,
        root_deck_order,
        lambda entry: entry[0].name,
    )

    return LoadedSources(
        decks=[entry[0] for entry in ordered_entries],
        deck_locations=[entry[1] for entry in ordered_entries],
        card_locations=[entry[2] for entry in ordered_entries],
        snapshots=snapshots,
    )


def archive_path_for(config_file: Path) -> Path:
    """Return the sibling ``archive.toml`` path for a configuration file.

    Parameters
    ----------
    config_file : Path
        Path to ``config.toml`` or a direct deck TOML file.

    Returns
    -------
    Path
        Resolved path to ``archive.toml`` in the same directory.
    """
    return config_file.expanduser().resolve().parent / "archive.toml"


def _read_archive_raw(archive_file: Path) -> tuple[bytes | None, list[ArchivedCard]]:
    """Read raw bytes and parsed entries from ``archive.toml``.

    Parameters
    ----------
    archive_file : Path
        Archive TOML path (may not exist yet).

    Returns
    -------
    tuple[bytes or None, list[ArchivedCard]]
        Raw file bytes (or ``None`` if absent) and parsed archive entries in
        oldest-first storage order.

    Raises
    ------
    StorageError
        If an existing archive file cannot be decoded or parsed as TOML.
    """
    raw_bytes = _read_optional_file(archive_file)
    if raw_bytes is None or not raw_bytes.strip():
        return raw_bytes, []

    try:
        parsed = tomllib.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise StorageError(f"Could not read archive {archive_file.name}: {exc}") from exc

    entries: list[ArchivedCard] = []
    for item in parsed.get("archived", []):
        if not isinstance(item, dict):
            continue
        entries.append(
            ArchivedCard(
                id=str(item["id"]),
                deck_name=str(item["deck_name"]),
                deck_file=Path(item["deck_file"]),
                deck_index_in_file=int(item["deck_index_in_file"]),
                deck_raw=item.get("deck_raw"),
                card_index=int(item["card_index"]),
                card_raw=str(item["card_raw"]),
                title=str(item["title"]),
                key=str(item.get("key", "")),
                body=str(item["body"]),
                archived_at=str(item.get("archived_at", "")),
            )
        )

    return raw_bytes, entries


def _serialize_archive(entries: list[ArchivedCard]) -> bytes | None:
    """Serialize archive entries to UTF-8 TOML bytes, or ``None`` when empty.

    Parameters
    ----------
    entries : list[ArchivedCard]
        Archive entries to persist.

    Returns
    -------
    bytes or None
        Encoded TOML bytes when non-empty, or ``None`` so empty archive files
        are deleted cleanly.
    """
    if not entries:
        return None

    import tomlkit

    document = tomlkit.document()
    archived_items = tomlkit.aot()

    for entry in entries:
        table = tomlkit.table()
        table["id"] = entry.id
        table["deck_name"] = entry.deck_name
        table["deck_file"] = str(entry.deck_file)
        table["deck_index_in_file"] = entry.deck_index_in_file
        table["card_index"] = entry.card_index
        table["archived_at"] = entry.archived_at
        table["title"] = entry.title
        if entry.key:
            table["key"] = entry.key
        table["body"] = _body_item(entry.body, "\n")
        table["card_raw"] = _body_item(entry.card_raw, "\n")
        if entry.deck_raw is not None:
            table["deck_raw"] = _body_item(entry.deck_raw, "\n")
        archived_items.append(table)

    document["archived"] = archived_items
    payload = tomlkit.dumps(document)
    tomllib.loads(payload)

    return payload.encode("utf-8")


def load_archived_cards(config_file: Path) -> list[ArchivedCard]:
    """Return archived cards newest-first for the given configuration file.

    Parameters
    ----------
    config_file : Path
        Path to ``config.toml`` or a direct deck TOML file.

    Returns
    -------
    list[ArchivedCard]
        Archived cards ordered from most recently archived to oldest.
    """
    _, entries = _read_archive_raw(archive_path_for(config_file))

    return list(reversed(entries))


def save_edited_card(
    sources: LoadedSources,
    deck_index: int,
    card_index: int,
    title: str,
    key: str,
    body: str,
) -> UndoEntry:
    """Update one card in its source TOML file without disturbing surroundings.

    Parameters
    ----------
    sources : LoadedSources
        Scanned deck tree and file snapshots.
    deck_index : int
        Global zero-based index of the card's deck.
    card_index : int
        Zero-based index of the card inside its deck.
    title : str
        New card title.
    key : str
        New single-character shortcut key, or empty string to remove ``key``.
    body : str
        New Markdown prompt body.

    Returns
    -------
    UndoEntry
        Undo record reversing the edit.

    Raises
    ------
    StorageError
        If ``title`` or ``body`` is empty or TOML serialization fails.
    ExternalModificationError
        If the source TOML file changed on disk since ``sources`` was loaded.
    """
    import tomlkit

    clean_title, clean_body = _validate_card_inputs(title, body)
    location = sources.card_locations[deck_index][card_index]
    snapshot = sources.snapshots[location.file_path]
    _verify_snapshot(snapshot)

    raw_text = snapshot.content.decode("utf-8")
    newline = _detect_newline(raw_text)
    document = tomlkit.parse(raw_text)
    card_table = document["decks"][location.deck_index]["cards"][location.card_index]

    card_table["title"] = clean_title
    clean_key = key.strip()
    if clean_key:
        card_table["key"] = clean_key
    elif "key" in card_table:
        del card_table["key"]
    card_table["body"] = _body_item(clean_body, newline)

    updated_bytes = _encode_document(document, location.file_path, newline)
    return _commit_writes(
        expected_bytes={location.file_path: snapshot.content},
        new_contents={location.file_path: updated_bytes},
        deck_index=deck_index,
        card_index=card_index,
        label=f"edit '{clean_title}'",
    )


def create_card(
    sources: LoadedSources,
    deck_index: int,
    title: str,
    key: str,
    body: str,
) -> UndoEntry:
    """Append a new card to the target deck in its source TOML file.

    Parameters
    ----------
    sources : LoadedSources
        Scanned deck tree and file snapshots.
    deck_index : int
        Global zero-based index of the destination deck.
    title : str
        New card title.
    key : str
        Optional single-character shortcut key.
    body : str
        New Markdown prompt body.

    Returns
    -------
    UndoEntry
        Undo record removing the newly created card.

    Raises
    ------
    StorageError
        If ``title`` or ``body`` is empty or TOML serialization fails.
    ExternalModificationError
        If the target TOML file changed on disk since ``sources`` was loaded.
    """
    import tomlkit

    clean_title, clean_body = _validate_card_inputs(title, body)
    deck_location = sources.deck_locations[deck_index]
    snapshot = sources.snapshots[deck_location.file_path]
    _verify_snapshot(snapshot)

    raw_text = snapshot.content.decode("utf-8")
    newline = _detect_newline(raw_text)
    document = tomlkit.parse(raw_text)
    deck_table = document["decks"][deck_location.deck_index]
    from tomlkit.items import Array

    if "cards" not in deck_table or (
        isinstance(deck_table["cards"], Array) and len(deck_table["cards"]) == 0
    ):
        deck_table["cards"] = tomlkit.aot()
    cards = deck_table["cards"]
    cards.append(_build_card_item(cards, clean_title, key, clean_body, newline))

    updated_bytes = _encode_document(document, deck_location.file_path, newline)
    return _commit_writes(
        expected_bytes={deck_location.file_path: snapshot.content},
        new_contents={deck_location.file_path: updated_bytes},
        deck_index=deck_index,
        card_index=len(sources.decks[deck_index].cards) - 1,
        label=f"create '{clean_title}'",
    )


def move_card(
    sources: LoadedSources,
    deck_index: int,
    card_index: int,
    target_deck_index: int,
) -> UndoEntry:
    """Move one card from its source deck to another deck atomically.

    Handles both intra-file and cross-file moves. If moving removes the last
    card in the source deck, the empty deck is removed cleanly so config
    validation still succeeds.

    Parameters
    ----------
    sources : LoadedSources
        Scanned deck tree and file snapshots.
    deck_index : int
        Global zero-based index of the source deck.
    card_index : int
        Zero-based index of the card to move.
    target_deck_index : int
        Global zero-based index of the destination deck.

    Returns
    -------
    UndoEntry
        Undo record restoring both source and destination files.

    Raises
    ------
    StorageError
        If ``deck_index == target_deck_index`` or serialization fails.
    ExternalModificationError
        If either involved file changed on disk since ``sources`` was loaded.
    """
    import tomlkit

    if deck_index == target_deck_index:
        raise StorageError("Card is already in that deck")

    source_location = sources.card_locations[deck_index][card_index]
    destination_location = sources.deck_locations[target_deck_index]
    source_snapshot = sources.snapshots[source_location.file_path]
    destination_snapshot = sources.snapshots[destination_location.file_path]

    _verify_snapshot(source_snapshot)
    if destination_location.file_path != source_location.file_path:
        _verify_snapshot(destination_snapshot)

    card = sources.decks[deck_index].cards[card_index]
    remove_empty = len(sources.decks) > 1

    if source_location.file_path == destination_location.file_path:
        raw_text = source_snapshot.content.decode("utf-8")
        newline = _detect_newline(raw_text)
        document = tomlkit.parse(raw_text)
        moved_item, _ = _remove_card_from_document(
            document,
            source_location.deck_index,
            source_location.card_index,
            remove_empty,
        )

        # Shift the destination index down when removing an earlier empty deck in the same file.
        adjusted_destination = destination_location.deck_index
        removed_source_deck = len(sources.decks[deck_index].cards) == 1
        if removed_source_deck and destination_location.deck_index > source_location.deck_index:
            adjusted_destination -= 1

        _insert_card_into_deck(document["decks"][adjusted_destination], moved_item, None)
        updated_bytes = _encode_document(document, source_location.file_path, newline)
        return _commit_writes(
            expected_bytes={source_location.file_path: source_snapshot.content},
            new_contents={source_location.file_path: updated_bytes},
            deck_index=deck_index,
            card_index=card_index,
            label=f"move '{card.title}'",
        )

    source_text = source_snapshot.content.decode("utf-8")
    destination_text = destination_snapshot.content.decode("utf-8")
    source_document = tomlkit.parse(source_text)
    destination_document = tomlkit.parse(destination_text)

    moved_item, _ = _remove_card_from_document(
        source_document,
        source_location.deck_index,
        source_location.card_index,
        remove_empty,
    )
    _insert_card_into_deck(
        destination_document["decks"][destination_location.deck_index],
        moved_item,
        None,
    )

    destination_bytes = _encode_document(
        destination_document,
        destination_location.file_path,
        _detect_newline(destination_text),
    )
    source_bytes = _encode_document(
        source_document,
        source_location.file_path,
        _detect_newline(source_text),
    )

    return _commit_writes(
        expected_bytes={
            destination_location.file_path: destination_snapshot.content,
            source_location.file_path: source_snapshot.content,
        },
        new_contents={
            destination_location.file_path: destination_bytes,
            source_location.file_path: source_bytes,
        },
        deck_index=deck_index,
        card_index=card_index,
        label=f"move '{card.title}'",
    )


def archive_card(
    config_file: Path,
    sources: LoadedSources,
    deck_index: int,
    card_index: int,
) -> UndoEntry:
    """Archive one card to ``archive.toml`` and remove it from its deck.

    Parameters
    ----------
    config_file : Path
        Active configuration file path locating sibling ``archive.toml``.
    sources : LoadedSources
        Scanned deck tree and file snapshots.
    deck_index : int
        Global zero-based index of the card's deck.
    card_index : int
        Zero-based index of the card to archive.

    Returns
    -------
    UndoEntry
        Undo record reversing both the archive write and deck edit.

    Raises
    ------
    StorageError
        If the card is the last card in the only remaining deck.
    ExternalModificationError
        If the source TOML file changed on disk since ``sources`` was loaded.
    """
    import tomlkit

    source_location = sources.card_locations[deck_index][card_index]
    source_snapshot = sources.snapshots[source_location.file_path]
    _verify_snapshot(source_snapshot)

    archive_file = archive_path_for(config_file)
    archive_bytes, entries = _read_archive_raw(archive_file)
    card = sources.decks[deck_index].cards[card_index]

    source_text = source_snapshot.content.decode("utf-8")
    source_document = tomlkit.parse(source_text)
    removed_card, removed_deck = _remove_card_from_document(
        source_document,
        source_location.deck_index,
        source_location.card_index,
        remove_empty_deck=len(sources.decks) > 1,
    )

    card_raw = tomlkit.dumps({"cards": [removed_card]})
    deck_raw = (
        tomlkit.dumps({"decks": [removed_deck]}) if removed_deck is not None else None
    )

    entries.append(
        ArchivedCard(
            id=uuid4().hex[:12],
            deck_name=source_location.deck_name,
            deck_file=source_location.file_path,
            deck_index_in_file=source_location.deck_index,
            deck_raw=deck_raw,
            card_index=source_location.card_index,
            card_raw=card_raw,
            title=card.title,
            key=card.key,
            body=card.body.rstrip("\n"),
            archived_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
    )

    updated_source = _encode_document(
        source_document,
        source_location.file_path,
        _detect_newline(source_text),
    )
    return _commit_writes(
        expected_bytes={
            archive_file: archive_bytes,
            source_location.file_path: source_snapshot.content,
        },
        new_contents={
            archive_file: _serialize_archive(entries),
            source_location.file_path: updated_source,
        },
        deck_index=deck_index,
        card_index=card_index,
        label=f"archive '{card.title}'",
    )


def restore_archived_card(
    config_file: Path,
    sources: LoadedSources,
    archived: ArchivedCard,
    current_deck_index: int,
    current_card_index: int,
) -> RestoreResult:
    """Restore one archived card to its original deck, file, and position.

    If the card's original deck still exists, the card is reinserted at its
    saved index. If archiving had removed the deck's final card, the full deck
    (including custom fields and comments) is recreated in its original file.

    Parameters
    ----------
    config_file : Path
        Active configuration file path locating sibling ``archive.toml``.
    sources : LoadedSources
        Scanned deck tree and file snapshots.
    archived : ArchivedCard
        Selected archive record to restore.
    current_deck_index : int
        Active overlay deck index saved in the returned undo record.
    current_card_index : int
        Active overlay card index saved in the returned undo record.

    Returns
    -------
    RestoreResult
        Named tuple ``(undo, deck_index, card_index)``. ``deck_index`` is
        ``None`` when the owning deck had to be recreated on disk.

    Raises
    ------
    StorageError
        If the archive entry no longer exists or its original TOML file is missing.
    ExternalModificationError
        If the target deck file changed externally before writing.
    """
    import tomlkit

    archive_file = archive_path_for(config_file)
    archive_bytes, entries = _read_archive_raw(archive_file)
    remaining_entries = [entry for entry in entries if entry.id != archived.id]
    if len(remaining_entries) == len(entries):
        raise StorageError("Archived card is no longer present")

    target_file = archived.deck_file.resolve()
    if not target_file.is_file():
        raise StorageError(f"Original deck file not found: {target_file.name}")

    expected_target = (
        sources.snapshots[target_file].content
        if target_file in sources.snapshots
        else target_file.read_bytes()
    )
    _verify_file_bytes(target_file, expected_target)

    target_text = expected_target.decode("utf-8")
    document = tomlkit.parse(target_text)

    live_deck_index = next(
        (
            index
            for index, location in enumerate(sources.deck_locations)
            if location.file_path == target_file
            and location.deck_name == archived.deck_name
        ),
        None,
    )

    if live_deck_index is not None:
        location = sources.deck_locations[live_deck_index]
        target_position = min(archived.card_index, len(sources.decks[live_deck_index].cards))
        card_item = tomlkit.parse(archived.card_raw)["cards"][0]
        _insert_card_into_deck(document["decks"][location.deck_index], card_item, target_position)
        restored_deck_index: int | None = live_deck_index
        restored_card_index = target_position
    else:
        if archived.deck_raw is not None:
            deck_item = tomlkit.parse(archived.deck_raw)["decks"][0]
        else:
            deck_item = tomlkit.table()
            deck_item["name"] = archived.deck_name
            deck_item["cards"] = tomlkit.aot()
            deck_item["cards"].append(tomlkit.parse(archived.card_raw)["cards"][0])
        _insert_deck_into_document(document, deck_item, archived.deck_index_in_file)
        restored_deck_index = None
        restored_card_index = 0

    updated_target = _encode_document(document, target_file, _detect_newline(target_text))
    undo = _commit_writes(
        expected_bytes={
            target_file: expected_target,
            archive_file: archive_bytes,
        },
        new_contents={
            target_file: updated_target,
            archive_file: _serialize_archive(remaining_entries),
        },
        deck_index=current_deck_index,
        card_index=current_card_index,
        label=f"restore '{archived.title}'",
    )

    return RestoreResult(undo, restored_deck_index, restored_card_index)


def swap_cards(
    sources: LoadedSources,
    deck_index: int,
    first_index: int,
    second_index: int,
) -> UndoEntry:
    """Swap two cards within the same deck in its source TOML file.

    Parameters
    ----------
    sources : LoadedSources
        Scanned deck tree and file snapshots.
    deck_index : int
        Global zero-based index of the owning deck.
    first_index : int
        Zero-based index of the currently selected card.
    second_index : int
        Zero-based index of the card to swap with.

    Returns
    -------
    UndoEntry
        Undo record restoring the original file bytes and ``first_index``.

    Raises
    ------
    StorageError
        If indices are identical or out of bounds, or TOML validation fails.
    ExternalModificationError
        If the deck's TOML file changed externally since ``sources`` was loaded.
    """
    import tomlkit

    cards_in_deck = sources.decks[deck_index].cards
    if first_index == second_index:
        raise StorageError("Cannot swap a card with itself")
    if not (0 <= first_index < len(cards_in_deck) and 0 <= second_index < len(cards_in_deck)):
        raise StorageError("Card index out of range")

    first_location = sources.card_locations[deck_index][first_index]
    second_location = sources.card_locations[deck_index][second_index]
    snapshot = sources.snapshots[first_location.file_path]
    _verify_snapshot(snapshot)

    raw_text = snapshot.content.decode("utf-8")
    newline = _detect_newline(raw_text)
    document = tomlkit.parse(raw_text)
    cards_seq = document["decks"][first_location.deck_index]["cards"]
    _swap_toml_sequence(cards_seq, first_location.card_index, second_location.card_index)

    updated_bytes = _encode_document(document, first_location.file_path, newline)
    card_title = cards_in_deck[first_index].title
    return _commit_writes(
        expected_bytes={first_location.file_path: snapshot.content},
        new_contents={first_location.file_path: updated_bytes},
        deck_index=deck_index,
        card_index=first_index,
        label=f"swap '{card_title}'",
    )


def swap_decks(
    deck_source: Path,
    sources: LoadedSources,
    first_index: int,
    second_index: int,
    current_card_index: int = 0,
) -> UndoEntry:
    """Swap the display order of two decks persistently.

    When both decks live in the same TOML file and the root file does not use
    an explicit ``deck_order`` override, the two ``decks`` entries are swapped
    directly in place. Across included files (or when ``deck_order`` is already
    present), ``deck_order`` in ``deck_source`` is updated non-destructively.

    Parameters
    ----------
    deck_source : Path
        Root deck TOML file (``decks.toml`` or direct deck file).
    sources : LoadedSources
        Scanned deck tree and file snapshots.
    first_index : int
        Global zero-based index of the active deck.
    second_index : int
        Global zero-based index of the deck to swap with.
    current_card_index : int, optional
        Selected card index saved in the returned undo record.

    Returns
    -------
    UndoEntry
        Undo record restoring the previous file bytes and ``first_index``.

    Raises
    ------
    StorageError
        If indices are invalid, or duplicate deck names prevent unambiguous
        cross-file ordering.
    ExternalModificationError
        If the target TOML file changed externally since ``sources`` was loaded.
    """
    import tomlkit

    deck_count = len(sources.decks)
    if first_index == second_index:
        raise StorageError("Cannot swap a deck with itself")
    if not (0 <= first_index < deck_count and 0 <= second_index < deck_count):
        raise StorageError("Deck index out of range")

    root_path = deck_source.expanduser().resolve()
    root_snapshot = sources.snapshots[root_path]
    _verify_snapshot(root_snapshot)

    first_location = sources.deck_locations[first_index]
    second_location = sources.deck_locations[second_index]
    root_text = root_snapshot.content.decode("utf-8")
    root_document = tomlkit.parse(root_text)
    has_explicit_order = "deck_order" in root_document
    deck_name = sources.decks[first_index].name

    if first_location.file_path == second_location.file_path and not has_explicit_order:
        file_snapshot = sources.snapshots[first_location.file_path]
        _verify_snapshot(file_snapshot)
        file_text = file_snapshot.content.decode("utf-8")
        file_newline = _detect_newline(file_text)
        document = tomlkit.parse(file_text)
        _swap_toml_sequence(
            document["decks"],
            first_location.deck_index,
            second_location.deck_index,
        )
        updated_bytes = _encode_document(document, first_location.file_path, file_newline)
        return _commit_writes(
            expected_bytes={first_location.file_path: file_snapshot.content},
            new_contents={first_location.file_path: updated_bytes},
            deck_index=first_index,
            card_index=current_card_index,
            label=f"swap deck '{deck_name}'",
        )

    reordered_names = [deck.name for deck in sources.decks]
    if len(set(reordered_names)) != len(reordered_names):
        raise StorageError("Cannot reorder decks with duplicate names across files")

    reordered_names[first_index], reordered_names[second_index] = (
        reordered_names[second_index],
        reordered_names[first_index],
    )
    root_document["deck_order"] = reordered_names
    root_newline = _detect_newline(root_text)
    updated_root = _encode_document(root_document, root_path, root_newline)

    return _commit_writes(
        expected_bytes={root_path: root_snapshot.content},
        new_contents={root_path: updated_root},
        deck_index=first_index,
        card_index=current_card_index,
        label=f"swap deck '{deck_name}'",
    )


def _slugify_deck_name(name: str) -> str:
    """Convert a deck name into a clean lowercase filename stem.

    Parameters
    ----------
    name : str
        Human-readable deck name.

    Returns
    -------
    str
        ASCII slug suitable for ``<slug>.toml``, falling back to ``"deck"``.
    """
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    return slug or "deck"


def _resolve_new_deck_file(root_path: Path, include_patterns: list[str], deck_name: str) -> Path | None:
    """Pick a non-colliding TOML path inside the first ``*.toml`` include directory.

    Parameters
    ----------
    root_path : Path
        Resolved root deck TOML file (``decks.toml``).
    include_patterns : list[str]
        Include glob patterns read from ``root_path``.
    deck_name : str
        Name of the new deck used to generate a readable filename.

    Returns
    -------
    Path or None
        New file path inside an included directory, or ``None`` if ``root_path``
        does not use ``*.toml`` directory includes.
    """
    for pattern in include_patterns:
        if pattern.endswith("/*.toml") and "*" not in pattern[:-7]:
            directory = (root_path.parent / pattern[:-7]).resolve()
            stem = _slugify_deck_name(deck_name)
            candidate = directory / f"{stem}.toml"
            suffix = 2
            while candidate.exists():
                candidate = directory / f"{stem}-{suffix}.toml"
                suffix += 1
            return candidate

    return None


def create_deck(
    deck_source: Path,
    sources: LoadedSources,
    deck_name: str,
    title: str = "",
    key: str = "",
    body: str = "",
) -> UndoEntry:
    """Create a new deck atomically, optionally with an initial card.

    For multi-file configs using ``include = ["decks/*.toml"]``, writes a new
    TOML file inside that directory (and appends the deck name to ``deck_order``
    if present). For single-file configs, appends a new ``[[decks]]`` table to
    ``deck_source``.

    Parameters
    ----------
    deck_source : Path
        Root deck TOML file (``decks.toml`` or direct deck file).
    sources : LoadedSources
        Scanned deck tree and file snapshots.
    deck_name : str
        Display name for the new deck.
    title : str, optional
        Title of an optional initial card.
    key : str, optional
        Optional single-character shortcut for the initial card.
    body : str, optional
        Markdown prompt body of an optional initial card.

    Returns
    -------
    UndoEntry
        Undo record removing the new deck file or reverting ``deck_source``.

    Raises
    ------
    StorageError
        If ``deck_name`` is empty, already exists, or only one of ``title``/``body``
        is provided.
    ExternalModificationError
        If ``deck_source`` changed externally since ``sources`` was loaded.
    """
    import tomlkit

    clean_name = deck_name.strip()
    if not clean_name:
        raise StorageError("Deck name cannot be empty")
    if any(deck.name.casefold() == clean_name.casefold() for deck in sources.decks):
        raise StorageError(f"Deck '{clean_name}' already exists")

    has_initial_card = bool(title.strip() or body.strip())
    clean_title = ""
    clean_body = ""
    if has_initial_card:
        clean_title, clean_body = _validate_card_inputs(title, body)

    root_path = deck_source.expanduser().resolve()
    root_snapshot = sources.snapshots[root_path]
    _verify_snapshot(root_snapshot)

    root_text = root_snapshot.content.decode("utf-8")
    root_newline = _detect_newline(root_text)
    root_data = _read_toml(root_path)
    include_patterns = _include_patterns(root_data.get("include", []), root_path)

    new_deck = tomlkit.table()
    new_deck["name"] = clean_name
    if has_initial_card:
        cards_aot = tomlkit.aot()
        cards_aot.append(_build_card_item(cards_aot, clean_title, key, clean_body, root_newline))
        new_deck["cards"] = cards_aot
    else:
        new_deck["cards"] = tomlkit.array()

    new_file = _resolve_new_deck_file(root_path, include_patterns, clean_name)
    if new_file is not None:
        deck_doc = tomlkit.document()
        decks_aot = tomlkit.aot()
        decks_aot.append(new_deck)
        deck_doc["decks"] = decks_aot
        deck_bytes = _encode_document(deck_doc, new_file, root_newline)

        expected_bytes: dict[Path, bytes | None] = {new_file: None}
        new_contents: dict[Path, bytes | None] = {new_file: deck_bytes}

        root_doc = tomlkit.parse(root_text)
        if "deck_order" in root_doc:
            order = list(root_doc["deck_order"])
            if clean_name not in order:
                order.append(clean_name)
            root_doc["deck_order"] = order
            expected_bytes[root_path] = root_snapshot.content
            new_contents[root_path] = _encode_document(root_doc, root_path, root_newline)

        return _commit_writes(
            expected_bytes=expected_bytes,
            new_contents=new_contents,
            deck_index=0,
            card_index=0,
            label=f"create deck '{clean_name}'",
        )

    root_doc = tomlkit.parse(root_text)
    _insert_deck_into_document(root_doc, new_deck, len(sources.decks))
    if "deck_order" in root_doc:
        order = list(root_doc["deck_order"])
        if clean_name not in order:
            order.append(clean_name)
        root_doc["deck_order"] = order

    updated_root = _encode_document(root_doc, root_path, root_newline)
    return _commit_writes(
        expected_bytes={root_path: root_snapshot.content},
        new_contents={root_path: updated_root},
        deck_index=0,
        card_index=0,
        label=f"create deck '{clean_name}'",
    )


def rename_deck(
    deck_source: Path,
    sources: LoadedSources,
    deck_index: int,
    new_name: str,
    current_card_index: int = 0,
) -> UndoEntry:
    """Rename an existing deck in its source TOML file and update ``deck_order``.

    Parameters
    ----------
    deck_source : Path
        Root deck TOML file (``decks.toml`` or direct deck file).
    sources : LoadedSources
        Scanned deck tree and file snapshots.
    deck_index : int
        Global zero-based index of the deck to rename.
    new_name : str
        Replacement display name for the deck.
    current_card_index : int, optional
        Selected card index saved in the returned undo record.

    Returns
    -------
    UndoEntry
        Undo record reverting both the deck file and any updated ``deck_order``.

    Raises
    ------
    StorageError
        If ``new_name`` is empty or already used by another deck.
    ExternalModificationError
        If an affected TOML file changed externally since ``sources`` was loaded.
    """
    import tomlkit

    clean_name = new_name.strip()
    if not clean_name:
        raise StorageError("Deck name cannot be empty")

    old_name = sources.decks[deck_index].name
    duplicate = any(
        index != deck_index and deck.name.casefold() == clean_name.casefold()
        for index, deck in enumerate(sources.decks)
    )
    if duplicate:
        raise StorageError(f"Deck '{clean_name}' already exists")

    location = sources.deck_locations[deck_index]
    deck_snapshot = sources.snapshots[location.file_path]
    _verify_snapshot(deck_snapshot)

    deck_text = deck_snapshot.content.decode("utf-8")
    deck_newline = _detect_newline(deck_text)
    deck_document = tomlkit.parse(deck_text)
    deck_document["decks"][location.deck_index]["name"] = clean_name

    root_path = deck_source.expanduser().resolve()
    if root_path == location.file_path:
        if "deck_order" in deck_document:
            deck_document["deck_order"] = [
                clean_name if name == old_name else name
                for name in deck_document["deck_order"]
            ]
        updated_bytes = _encode_document(deck_document, location.file_path, deck_newline)
        return _commit_writes(
            expected_bytes={location.file_path: deck_snapshot.content},
            new_contents={location.file_path: updated_bytes},
            deck_index=deck_index,
            card_index=current_card_index,
            label=f"rename deck '{old_name}'",
        )

    expected_bytes: dict[Path, bytes | None] = {location.file_path: deck_snapshot.content}
    new_contents: dict[Path, bytes | None] = {
        location.file_path: _encode_document(deck_document, location.file_path, deck_newline)
    }

    root_snapshot = sources.snapshots[root_path]
    _verify_snapshot(root_snapshot)
    root_text = root_snapshot.content.decode("utf-8")
    root_document = tomlkit.parse(root_text)
    if "deck_order" in root_document and old_name in root_document["deck_order"]:
        root_document["deck_order"] = [
            clean_name if name == old_name else name
            for name in root_document["deck_order"]
        ]
        expected_bytes[root_path] = root_snapshot.content
        new_contents[root_path] = _encode_document(
            root_document,
            root_path,
            _detect_newline(root_text),
        )

    return _commit_writes(
        expected_bytes=expected_bytes,
        new_contents=new_contents,
        deck_index=deck_index,
        card_index=current_card_index,
        label=f"rename deck '{old_name}'",
    )


def apply_undo(entry: UndoEntry) -> None:
    """Restore every file touched by ``entry`` if none changed externally.

    Parameters
    ----------
    entry : UndoEntry
        Undo record returned by an earlier storage mutation.

    Returns
    -------
    None

    Raises
    ------
    ExternalModificationError
        If any file touched by ``entry`` was edited after the operation.
    """
    current_files: dict[Path, bytes | None] = {}
    for path, expected_hash in entry.after_hashes.items():
        actual_bytes = _read_optional_file(path)
        if _digest_optional(actual_bytes) != expected_hash:
            raise ExternalModificationError(
                f"Cannot undo: {path.name} changed externally"
            )
        current_files[path] = actual_bytes

    _write_with_rollback(entry.before_files, current_files)
