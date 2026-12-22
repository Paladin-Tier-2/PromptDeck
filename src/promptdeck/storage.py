"""Source-aware, non-destructive TOML editing, archiving, and undo via tomlkit."""

import glob
import hashlib
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

from .config import Deck, DeckConfigError, _include_patterns, _parse_decks, _read_toml


class StorageError(ValueError):
    """Raised when a card management operation cannot safely edit TOML."""


class ExternalModificationError(StorageError):
    """Raised when a TOML file changed on disk after it was loaded."""


@dataclass(frozen=True)
class FileSnapshot:
    """Captured raw bytes and digest for one TOML file."""

    path: Path
    content: bytes
    sha256: str


@dataclass(frozen=True)
class DeckLocation:
    """Origin of one deck inside its defining TOML file."""

    file_path: Path
    deck_index: int
    deck_name: str


@dataclass(frozen=True)
class CardLocation:
    """Origin of one card inside its defining TOML file."""

    file_path: Path
    deck_index: int
    card_index: int
    deck_name: str


@dataclass(frozen=True)
class LoadedSources:
    """Loaded decks alongside source file mappings and snapshots."""

    decks: list[Deck]
    deck_locations: list[DeckLocation]
    card_locations: list[list[CardLocation]]
    snapshots: dict[Path, FileSnapshot]


@dataclass(frozen=True)
class UndoEntry:
    """Reversible multi-file TOML mutation and overlay selection state."""

    label: str
    before_files: dict[Path, bytes | None]
    after_hashes: dict[Path, str | None]
    deck_index: int
    card_index: int


@dataclass(frozen=True)
class ArchivedCard:
    """Archived card metadata plus serialized TOML for lossless restoration."""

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


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _snapshot_file(path: Path) -> FileSnapshot:
    resolved = path.resolve()
    data = resolved.read_bytes()
    return FileSnapshot(path=resolved, content=data, sha256=_sha256(data))


def _read_optional_file(path: Path) -> bytes | None:
    return path.read_bytes() if path.exists() else None


def _digest_optional(data: bytes | None) -> str | None:
    return _sha256(data) if data is not None else None


def _verify_file_bytes(path: Path, expected: bytes | None) -> None:
    if _digest_optional(_read_optional_file(path)) != _digest_optional(expected):
        raise ExternalModificationError(f"External modification detected in {path.name}")


def _verify_snapshot(snapshot: FileSnapshot) -> None:
    if not snapshot.path.is_file():
        raise ExternalModificationError(f"File removed externally: {snapshot.path.name}")
    if _sha256(snapshot.path.read_bytes()) != snapshot.sha256:
        raise ExternalModificationError(f"External modification detected in {snapshot.path.name}")


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode if path.exists() else None
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink()
        raise


def _write_with_rollback(
    targets: dict[Path, bytes | None],
    rollback: dict[Path, bytes | None],
) -> None:
    written: list[Path] = []
    try:
        for path, payload in targets.items():
            if payload is None:
                if path.exists():
                    path.unlink()
            else:
                _atomic_write_bytes(path, payload)
            written.append(path)
    except Exception:
        for path in reversed(written):
            prev = rollback[path]
            if prev is None:
                if path.exists():
                    path.unlink()
            else:
                _atomic_write_bytes(path, prev)
        raise


def _commit_writes(
    expected_bytes: dict[Path, bytes | None],
    new_contents: dict[Path, bytes | None],
    deck_index: int,
    card_index: int,
    label: str,
) -> UndoEntry:
    for path, expected in expected_bytes.items():
        _verify_file_bytes(path, expected)

    _write_with_rollback(new_contents, expected_bytes)
    after_hashes = {path: _digest_optional(payload) for path, payload in new_contents.items()}
    return UndoEntry(
        label=label,
        before_files=dict(expected_bytes),
        after_hashes=after_hashes,
        deck_index=deck_index,
        card_index=card_index,
    )


def _validate_card_inputs(title: str, body: str) -> tuple[str, str]:
    clean_title = title.strip()
    clean_body = body.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not clean_title:
        raise StorageError("Title cannot be empty")
    if not clean_body:
        raise StorageError("Body cannot be empty")
    return clean_title, clean_body


def _encode_doc(doc, path: Path, newline: str = "\n") -> bytes:
    import tomlkit

    rendered = tomlkit.dumps(doc)
    if newline == "\r\n":
        rendered = rendered.replace("\r\n", "\n").replace("\n", "\r\n")
    try:
        tomllib.loads(rendered)
    except tomllib.TOMLDecodeError as exc:
        raise StorageError(f"Generated invalid TOML for {path.name}: {exc}") from exc
    return rendered.encode("utf-8")


def _body_item(value: str, newline: str):
    import tomlkit

    normalized = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    if "\n" not in normalized and '"' not in normalized and "\\" not in normalized:
        return tomlkit.string(normalized)

    body_nl = normalized.replace("\n", newline)
    has_bad_control = any(ord(ch) < 0x20 and ch not in ("\n", "\r", "\t") for ch in body_nl)
    if not has_bad_control and "\x7f" not in body_nl and "'''" not in body_nl and not body_nl.endswith("'"):
        return tomlkit.string(f"{newline}{body_nl}{newline}", literal=True, multiline=True)
    return tomlkit.string(f"{newline}{body_nl}{newline}", multiline=True)


def _newline_for(text: str) -> str:
    return "\r\n" if text.count("\r\n") > text.count("\n") - text.count("\r\n") else "\n"


def _as_card_container(item, target_cards):
    import tomlkit
    from tomlkit.items import Array

    container = tomlkit.inline_table() if isinstance(target_cards, Array) else tomlkit.table()
    for field, value in item.items():
        container[field] = value
    return container


def _build_card_item(target_cards, title: str, key: str, body: str, newline: str):
    import tomlkit
    from tomlkit.items import Array

    item = tomlkit.inline_table() if isinstance(target_cards, Array) else tomlkit.table()
    item["title"] = title
    clean_key = key.strip()
    if clean_key:
        item["key"] = clean_key
    item["body"] = _body_item(body, newline)
    return item


def _remove_card(doc, deck_index: int, card_index: int, remove_empty_deck: bool) -> tuple[object, object | None]:
    import tomlkit

    decks = doc["decks"]
    deck = decks[deck_index]
    cards = deck["cards"]
    removed_card = cards[card_index]
    snapshot_card = tomlkit.parse(tomlkit.dumps({"cards": [removed_card]}))["cards"][0]

    if len(cards) == 1:
        if not remove_empty_deck:
            raise StorageError("Cannot remove the last card in the only deck")
        snapshot_deck = tomlkit.parse(tomlkit.dumps({"decks": [deck]}))["decks"][0]
        if len(decks) == 1:
            del doc["decks"]
        else:
            del decks[deck_index]
        return snapshot_card, snapshot_deck

    del cards[card_index]
    return snapshot_card, None


def _insert_card(deck, card_item, card_index: int | None) -> None:
    cards = deck["cards"]
    adapted = _as_card_container(card_item, cards)
    if card_index is None or card_index >= len(cards):
        cards.append(adapted)
    else:
        cards.insert(max(0, card_index), adapted)


def _insert_deck(doc, deck_item, deck_index: int) -> None:
    import tomlkit
    from tomlkit.items import Array

    if "decks" not in doc or (isinstance(doc["decks"], Array) and len(doc["decks"]) == 0):
        doc["decks"] = tomlkit.aot()

    decks = doc["decks"]
    if isinstance(decks, Array):
        item = tomlkit.inline_table()
        for field, value in deck_item.items():
            item[field] = value
    else:
        item = deck_item

    if deck_index < len(decks):
        decks.insert(max(0, deck_index), item)
    else:
        decks.append(item)


def scan_sources(deck_source: Path) -> LoadedSources:
    """Load decks along with source file locations and content snapshots."""
    source = deck_source.expanduser().resolve()
    if not source.is_file():
        raise DeckConfigError(f"Configuration not found: {source}")

    decks: list[Deck] = []
    deck_locations: list[DeckLocation] = []
    card_locations: list[list[CardLocation]] = []
    snapshots: dict[Path, FileSnapshot] = {}

    def walk(path: Path, visited: set[Path]) -> None:
        resolved = path.resolve()
        if resolved in visited:
            return
        visited.add(resolved)

        data = _read_toml(resolved)
        snapshots[resolved] = _snapshot_file(resolved)
        parsed_decks = _parse_decks(data.get("decks", []), resolved)

        for local_deck_index, deck in enumerate(parsed_decks):
            decks.append(deck)
            deck_locations.append(DeckLocation(resolved, local_deck_index, deck.name))
            card_locations.append(
                [
                    CardLocation(resolved, local_deck_index, local_card_index, deck.name)
                    for local_card_index in range(len(deck.cards))
                ]
            )

        for pattern in _include_patterns(data.get("include", []), resolved):
            matches = sorted(glob.glob(str(resolved.parent / pattern)))
            for match in matches:
                walk(Path(match), visited)

    walk(source, set())
    if not decks:
        raise DeckConfigError(f"No decks found in {source}")

    return LoadedSources(
        decks=decks,
        deck_locations=deck_locations,
        card_locations=card_locations,
        snapshots=snapshots,
    )


def archive_path_for(config_file: Path) -> Path:
    """Return the sibling archive TOML path for a configuration file."""
    return config_file.expanduser().resolve().parent / "archive.toml"


def _read_archive_raw(archive_file: Path) -> tuple[bytes | None, list[ArchivedCard]]:
    raw = _read_optional_file(archive_file)
    if raw is None or not raw.strip():
        return raw, []
    try:
        parsed = tomllib.loads(raw.decode("utf-8"))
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
    return raw, entries


def _serialize_archive(entries: list[ArchivedCard]) -> bytes | None:
    if not entries:
        return None
    import tomlkit

    doc = tomlkit.document()
    items = tomlkit.aot()
    for entry in entries:
        tbl = tomlkit.table()
        tbl["id"] = entry.id
        tbl["deck_name"] = entry.deck_name
        tbl["deck_file"] = str(entry.deck_file)
        tbl["deck_index_in_file"] = entry.deck_index_in_file
        tbl["card_index"] = entry.card_index
        tbl["archived_at"] = entry.archived_at
        tbl["title"] = entry.title
        if entry.key:
            tbl["key"] = entry.key
        tbl["body"] = _body_item(entry.body, "\n")
        tbl["card_raw"] = _body_item(entry.card_raw, "\n")
        if entry.deck_raw is not None:
            tbl["deck_raw"] = _body_item(entry.deck_raw, "\n")
        items.append(tbl)
    doc["archived"] = items
    payload = tomlkit.dumps(doc)
    tomllib.loads(payload)
    return payload.encode("utf-8")


def load_archived_cards(config_file: Path) -> list[ArchivedCard]:
    """Return archived cards newest-first for the given configuration file."""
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
    """Update one card in its source TOML file without disturbing surroundings."""
    import tomlkit

    clean_title, clean_body = _validate_card_inputs(title, body)
    location = sources.card_locations[deck_index][card_index]
    snapshot = sources.snapshots[location.file_path]
    _verify_snapshot(snapshot)

    text = snapshot.content.decode("utf-8")
    newline = _newline_for(text)
    doc = tomlkit.parse(text)
    card = doc["decks"][location.deck_index]["cards"][location.card_index]
    card["title"] = clean_title
    clean_key = key.strip()
    if clean_key:
        card["key"] = clean_key
    elif "key" in card:
        del card["key"]
    card["body"] = _body_item(clean_body, newline)

    return _commit_writes(
        expected_bytes={location.file_path: snapshot.content},
        new_contents={location.file_path: _encode_doc(doc, location.file_path, newline)},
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
    """Append a new card to the target deck in its source TOML file."""
    import tomlkit

    clean_title, clean_body = _validate_card_inputs(title, body)
    deck_loc = sources.deck_locations[deck_index]
    snapshot = sources.snapshots[deck_loc.file_path]
    _verify_snapshot(snapshot)

    text = snapshot.content.decode("utf-8")
    newline = _newline_for(text)
    doc = tomlkit.parse(text)
    cards = doc["decks"][deck_loc.deck_index]["cards"]
    cards.append(_build_card_item(cards, clean_title, key, clean_body, newline))

    return _commit_writes(
        expected_bytes={deck_loc.file_path: snapshot.content},
        new_contents={deck_loc.file_path: _encode_doc(doc, deck_loc.file_path, newline)},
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
    """Move one card from its source deck to another deck atomically."""
    import tomlkit

    if deck_index == target_deck_index:
        raise StorageError("Card is already in that deck")

    src_loc = sources.card_locations[deck_index][card_index]
    dst_loc = sources.deck_locations[target_deck_index]
    src_snap = sources.snapshots[src_loc.file_path]
    dst_snap = sources.snapshots[dst_loc.file_path]
    _verify_snapshot(src_snap)
    if dst_loc.file_path != src_loc.file_path:
        _verify_snapshot(dst_snap)

    card = sources.decks[deck_index].cards[card_index]
    remove_empty = len(sources.decks) > 1

    if src_loc.file_path == dst_loc.file_path:
        raw_text = src_snap.content.decode("utf-8")
        newline = _newline_for(raw_text)
        doc = tomlkit.parse(raw_text)
        moved_item, _ = _remove_card(doc, src_loc.deck_index, src_loc.card_index, remove_empty)
        adjusted_dst = dst_loc.deck_index
        if len(sources.decks[deck_index].cards) == 1 and dst_loc.deck_index > src_loc.deck_index:
            adjusted_dst -= 1
        _insert_card(doc["decks"][adjusted_dst], moved_item, None)
        return _commit_writes(
            expected_bytes={src_loc.file_path: src_snap.content},
            new_contents={src_loc.file_path: _encode_doc(doc, src_loc.file_path, newline)},
            deck_index=deck_index,
            card_index=card_index,
            label=f"move '{card.title}'",
        )

    src_text = src_snap.content.decode("utf-8")
    dst_text = dst_snap.content.decode("utf-8")
    src_doc = tomlkit.parse(src_text)
    dst_doc = tomlkit.parse(dst_text)
    moved_item, _ = _remove_card(src_doc, src_loc.deck_index, src_loc.card_index, remove_empty)
    _insert_card(dst_doc["decks"][dst_loc.deck_index], moved_item, None)

    return _commit_writes(
        expected_bytes={
            dst_loc.file_path: dst_snap.content,
            src_loc.file_path: src_snap.content,
        },
        new_contents={
            dst_loc.file_path: _encode_doc(dst_doc, dst_loc.file_path, _newline_for(dst_text)),
            src_loc.file_path: _encode_doc(src_doc, src_loc.file_path, _newline_for(src_text)),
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
    """Archive one card immediately and remove it from its source deck."""
    import tomlkit

    src_loc = sources.card_locations[deck_index][card_index]
    src_snap = sources.snapshots[src_loc.file_path]
    _verify_snapshot(src_snap)

    archive_file = archive_path_for(config_file)
    archive_raw, entries = _read_archive_raw(archive_file)
    card = sources.decks[deck_index].cards[card_index]

    src_text = src_snap.content.decode("utf-8")
    src_doc = tomlkit.parse(src_text)
    removed_card, removed_deck = _remove_card(
        src_doc,
        src_loc.deck_index,
        src_loc.card_index,
        remove_empty_deck=len(sources.decks) > 1,
    )
    card_raw = tomlkit.dumps({"cards": [removed_card]})
    deck_raw = tomlkit.dumps({"decks": [removed_deck]}) if removed_deck is not None else None

    entries.append(
        ArchivedCard(
            id=uuid4().hex[:12],
            deck_name=src_loc.deck_name,
            deck_file=src_loc.file_path,
            deck_index_in_file=src_loc.deck_index,
            deck_raw=deck_raw,
            card_index=src_loc.card_index,
            card_raw=card_raw,
            title=card.title,
            key=card.key,
            body=card.body.rstrip("\n"),
            archived_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
    )
    return _commit_writes(
        expected_bytes={
            archive_file: archive_raw,
            src_loc.file_path: src_snap.content,
        },
        new_contents={
            archive_file: _serialize_archive(entries),
            src_loc.file_path: _encode_doc(src_doc, src_loc.file_path, _newline_for(src_text)),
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
) -> tuple[UndoEntry, int, int]:
    """Restore one archived card to its original deck and position."""
    import tomlkit

    archive_file = archive_path_for(config_file)
    archive_raw, entries = _read_archive_raw(archive_file)
    remaining = [entry for entry in entries if entry.id != archived.id]
    if len(remaining) == len(entries):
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
    doc = tomlkit.parse(target_text)

    live_deck_idx = next(
        (
            idx
            for idx, loc in enumerate(sources.deck_locations)
            if loc.file_path == target_file and loc.deck_name == archived.deck_name
        ),
        None,
    )
    if live_deck_idx is not None:
        loc = sources.deck_locations[live_deck_idx]
        target_pos = min(archived.card_index, len(sources.decks[live_deck_idx].cards))
        card_item = tomlkit.parse(archived.card_raw)["cards"][0]
        _insert_card(doc["decks"][loc.deck_index], card_item, target_pos)
        restored_deck_idx = live_deck_idx
        restored_card_idx = target_pos
    else:
        if archived.deck_raw is not None:
            deck_item = tomlkit.parse(archived.deck_raw)["decks"][0]
        else:
            deck_item = tomlkit.table()
            deck_item["name"] = archived.deck_name
            deck_item["cards"] = tomlkit.aot()
            deck_item["cards"].append(tomlkit.parse(archived.card_raw)["cards"][0])
        _insert_deck(doc, deck_item, archived.deck_index_in_file)
        restored_deck_idx = -1
        restored_card_idx = 0

    undo = _commit_writes(
        expected_bytes={
            target_file: expected_target,
            archive_file: archive_raw,
        },
        new_contents={
            target_file: _encode_doc(doc, target_file, _newline_for(target_text)),
            archive_file: _serialize_archive(remaining),
        },
        deck_index=current_deck_index,
        card_index=current_card_index,
        label=f"restore '{archived.title}'",
    )
    return undo, restored_deck_idx, restored_card_idx


def apply_undo(entry: UndoEntry) -> None:
    """Restore every file touched by ``entry`` if none changed externally."""
    current_files: dict[Path, bytes | None] = {}
    for path, expected_hash in entry.after_hashes.items():
        actual = _read_optional_file(path)
        if _digest_optional(actual) != expected_hash:
            raise ExternalModificationError(f"Cannot undo: {path.name} changed externally")
        current_files[path] = actual

    _write_with_rollback(entry.before_files, current_files)
