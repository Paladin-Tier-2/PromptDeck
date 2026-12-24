"""Qt overlay, palette handling, clipboard access, and daemon socket."""

import math
import os
import shlex
import shutil
import socket
import subprocess
import sys
from dataclasses import dataclass, replace

from PySide6.QtCore import QEasingCurve, QEvent, QRectF, QSocketNotifier, QTimer, QVariantAnimation, Qt
from PySide6.QtGui import (
    QBrush,
    QColor,
    QCursor,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QLinearGradient,
    QPainter,
    QPalette,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import QApplication, QWidget

from .config import AppConfig, Appearance, Card, Deck, load_app_config
from .editor import CardEditorOverlay
from .ipc import socket_path
from .keybindings import KEYBINDING_GROUPS, KeybindingsOverlay
from .rich_text import RichTextCache
from .selector import QuickSelector, SelectorItem, TextPrompt
from .storage import (
    ArchivedCard,
    LoadedSources,
    StorageError,
    UndoEntry,
    apply_undo,
    archive_card,
    create_card,
    create_deck,
    load_archived_cards,
    move_card,
    rename_deck,
    restore_archived_card,
    save_edited_card,
    scan_sources,
    swap_cards,
    swap_decks,
)

IS_WINDOWS = sys.platform == "win32"
SWAP_ANIMATION_MS = 140
SWAP_GLOW_PAD = 12


@dataclass(frozen=True)
class ThemeColors:
    """Colors derived from the active Qt palette and appearance settings.

    Attributes
    ----------
    text : QColor
        Primary text color.
    body_text : QColor
        Body text color.
    card : QColor
        Unselected card background.
    muted : QColor
        Muted border and badge color.
    accent : QColor
        Selected card background.
    selected_border : QColor
        Selected card outline.
    selected_text : QColor
        Automatically contrasting text for the selected card.
    error : QColor
        Error status color.
    """

    text: QColor
    body_text: QColor
    card: QColor
    muted: QColor
    accent: QColor
    selected_border: QColor
    selected_text: QColor
    error: QColor

    @classmethod
    def from_palette(
        cls, palette: QPalette, appearance: Appearance = Appearance()
    ) -> "ThemeColors":
        """Build overlay colors from a Qt palette and appearance settings.

        Parameters
        ----------
        palette : QPalette
            Desktop palette used for every ``system`` value.
        appearance : Appearance, optional
            User color overrides.

        Returns
        -------
        ThemeColors
            Resolved colors ready for painting.
        """
        def color(value: str, role: QPalette.ColorRole) -> QColor:
            """Resolve one configured color against the desktop palette.

            Parameters
            ----------
            value : str
                ``system`` or a hexadecimal color value.
            role : QPalette.ColorRole
                Palette role used when ``value`` is ``system``.

            Returns
            -------
            QColor
                Resolved Qt color.
            """
            if value == "system":
                return palette.color(role)

            return QColor(value)

        accent = color(appearance.selected_background, QPalette.Accent)

        def linear(channel: int) -> float:
            """Convert one sRGB channel into linear light.

            Parameters
            ----------
            channel : int
                Eight-bit sRGB channel value.

            Returns
            -------
            float
                Channel intensity in linear-light space.
            """
            normalized = channel / 255

            if normalized <= 0.04045:
                return normalized / 12.92

            return ((normalized + 0.055) / 1.055) ** 2.4

        red = linear(accent.red())
        green = linear(accent.green())
        blue = linear(accent.blue())
        luminance = 0.2126 * red + 0.7152 * green + 0.0722 * blue

        selected_text = QColor("#000000" if luminance > 0.179 else "#ffffff")

        return cls(
            text=color(appearance.card_text, QPalette.WindowText),
            body_text=color(appearance.card_text, QPalette.Text),
            card=color(appearance.card_background, QPalette.Button),
            muted=color(appearance.card_border, QPalette.Mid),
            accent=accent,
            selected_border=color(appearance.selected_border, QPalette.Accent),
            selected_text=selected_text,
            error=palette.color(QPalette.BrightText),
        )

    def alpha(self, color: QColor, opacity: int) -> QColor:
        """Return a color with a different opacity.

        Parameters
        ----------
        color : QColor
            Source color.
        opacity : int
            Alpha channel value from 0 through 255.

        Returns
        -------
        QColor
            Copy of ``color`` with the requested opacity.
        """
        result = QColor(color)
        result.setAlpha(opacity)

        return result


class PromptDeck(QWidget):
    """Qt widget that displays and controls the prompt deck UI."""

    def __init__(
        self,
        config: AppConfig,
        daemon: bool = False,
        parent: QWidget | None = None,
        embedded: bool = False,
    ):
        """Create a full overlay or an embedded setup preview.

        Parameters
        ----------
        config : AppConfig
            Resolved decks and appearance settings.
        daemon : bool, optional
            Hide instead of quitting when the window closes.
        parent : QWidget or None, optional
            Parent widget used by the setup preview.
        embedded : bool, optional
            Draw inside setup instead of creating a top-level overlay.
        """
        super().__init__(parent)
        self.config_path = config.path
        self.deck_source = config.deck_source
        self.decks = config.decks
        self.editor = config.editor
        self.sources: LoadedSources | None = None
        self.undo_stack: list[UndoEntry] = []
        self.active_modal: QWidget | None = None
        self.theme = ThemeColors.from_palette(
            QApplication.palette(), config.appearance
        )
        self.daemon = daemon
        self.embedded = embedded
        self.deck_index = 0
        self.card_index = 0
        self.deck_finder_open = False
        self.deck_query = ""
        self.deck_result_index = 0
        self.deck_origin_index = 0
        self.deck_origin_card_index = 0
        self.selection_visible = False
        self.has_been_active = False
        self.status = ""
        self.status_is_error = False
        self._status_timer = QTimer(self)
        self._status_timer.setSingleShot(True)
        self._status_timer.timeout.connect(self._clear_status)
        self.server_socket = None
        self.server_notifier = None
        self.rich_text = RichTextCache()
        self._swap_animation: QVariantAnimation | None = None
        self._swap_pair: tuple[int, int] | None = None
        self._swap_progress = 1.0
        self._swap_bg_pixmap: QPixmap | None = None
        self._swap_prev_pixmap: QPixmap | None = None
        self._swap_moving_pixmap: QPixmap | None = None
        self._swap_slot_rects: list[QRectF] = []

        if embedded:
            self.setFocusPolicy(Qt.NoFocus)
        else:
            self.setWindowTitle("Prompt Deck")
            self.setWindowFlags(
                Qt.Tool
                | Qt.FramelessWindowHint
                | Qt.WindowStaysOnTopHint
                | Qt.NoDropShadowWindowHint
            )
            self.setAttribute(Qt.WA_TranslucentBackground)
            self.setFocusPolicy(Qt.StrongFocus)
            self.move_to_cursor_screen()
            self.setWindowOpacity(1.0)

    @property
    def deck(self) -> Deck:
        """Return the currently selected deck.

        Returns
        -------
        Deck
            Deck at ``self.deck_index``.
        """
        return self.decks[self.deck_index]

    @property
    def card(self) -> Card:
        """Return the currently selected card.

        Returns
        -------
        Card
            Card at ``self.card_index`` inside the active deck.
        """
        return self.deck.cards[self.card_index]

    def move_to_cursor_screen(self):
        """Resize the window to the screen under the mouse cursor."""
        cursor_position = QCursor.pos()
        screen = QGuiApplication.screenAt(cursor_position)

        if screen is None:
            screen = QGuiApplication.primaryScreen()

        self.setGeometry(screen.availableGeometry())

    def show_deck(self):
        """Reload decks, show the window, and focus it for selection."""
        self._close_modal()
        try:
            config = load_app_config(self.config_path)
            self.deck_source = config.deck_source
            self.editor = config.editor
            self.sources = scan_sources(self.deck_source)
            self.decks = self.sources.decks
            palette = QApplication.palette()
            self.theme = ThemeColors.from_palette(
                palette,
                config.appearance,
            )
            self.deck_index = 0
            self.card_index = 0
            self._clear_status()
        except Exception as exc:
            self._notify(f"Load failed: {exc}", error=True, timeout_ms=4500)

        self.deck_finder_open = False
        self.deck_query = ""
        self.deck_result_index = 0
        self.deck_origin_index = 0
        self.deck_origin_card_index = 0
        self.has_been_active = False

        self.move_to_cursor_screen()
        self.show()
        self.raise_()
        self.activateWindow()

        self.selection_visible = True
        self.update()

    def _clear_status(self) -> None:
        """Clear any transient status pill message and stop its timer.

        Returns
        -------
        None
        """
        self._status_timer.stop()
        if self.status or self.status_is_error:
            self.status = ""
            self.status_is_error = False
            self.update()

    def _notify(self, message: str, error: bool = False, timeout_ms: int = 3000) -> None:
        """Display a transient status notification in the overlay header.

        Parameters
        ----------
        message : str
            Short human-readable feedback string.
        error : bool, optional
            Highlight the notification using ``theme.error`` when ``True``.
        timeout_ms : int, optional
            Milliseconds before the status message clears automatically.

        Returns
        -------
        None
        """
        self.status = message
        self.status_is_error = error
        self._status_timer.start(timeout_ms)
        self.update()

    def _ensure_sources(self) -> LoadedSources:
        """Lazily scan deck source files and return cached TOML snapshots.

        Returns
        -------
        LoadedSources
            Scanned deck tree, locations, and SHA-256 file snapshots.
        """
        if self.sources is None:
            self.sources = scan_sources(self.deck_source)
            self.decks = self.sources.decks
            self._clamp_selection()

        return self.sources

    def _clamp_selection(self) -> None:
        """Keep ``deck_index`` and ``card_index`` within valid bounds.

        Returns
        -------
        None
        """
        self.deck_index = max(0, min(len(self.decks) - 1, self.deck_index))
        if self.deck.cards:
            self.card_index = max(0, min(len(self.deck.cards) - 1, self.card_index))
        else:
            self.card_index = 0

    def _reload_sources(
        self,
        deck_index: int | None = None,
        card_index: int | None = None,
    ) -> None:
        """Rescan deck files after a write and update overlay selection.

        Parameters
        ----------
        deck_index : int or None, optional
            Target deck index to select after reloading.
        card_index : int or None, optional
            Target card index to select after reloading.

        Returns
        -------
        None
        """
        self._stop_swap_animation()
        self.sources = scan_sources(self.deck_source)
        self.decks = self.sources.decks
        if deck_index is not None:
            self.deck_index = deck_index
        if card_index is not None:
            self.card_index = card_index
        self._clamp_selection()
        self.selection_visible = True
        self.update()

    def _close_modal(self) -> None:
        """Dismiss any active modal overlay and restore keyboard focus.

        Returns
        -------
        None
        """
        modal = self.active_modal
        if modal is None:
            return

        self.active_modal = None
        modal.hide()
        modal.deleteLater()
        if not self.embedded:
            self.setFocus(Qt.ShortcutFocusReason)
        self.selection_visible = True
        self.update()

    def resizeEvent(self, event) -> None:
        """Keep any open modal overlay sized to the full window bounds.

        Parameters
        ----------
        event : QResizeEvent
            Qt resize event.

        Returns
        -------
        None
        """
        if self.active_modal is not None:
            self.active_modal.setGeometry(self.rect())
        super().resizeEvent(event)

    def card_body_font_size(self) -> int:
        """Compute the active card grid body font size in points.

        Returns
        -------
        int
            Clamped body point size used to keep the inline editor proportional
            to the current card grid.
        """
        count = max(1, len(self.deck.cards))
        columns, rows = self.grid_dimensions(count)
        margin_x = max(42, self.width() * 0.055)
        margin_y = max(42, self.height() * 0.075)
        gap = max(18, min(self.width(), self.height()) * 0.026)
        tile_width = (self.width() - margin_x * 2 - gap * (columns - 1)) / columns
        tile_height = (self.height() - margin_y * 2 - gap * (rows - 1)) / rows
        scale = min(tile_width / 360, tile_height / 245)

        return max(12, min(19, int(14 * scale)))

    def open_card_editor(self) -> None:
        """Open the inline editor focused on the selected card body.

        Returns
        -------
        None
        """
        if self.embedded or self.deck_finder_open or not self.deck.cards:
            return
        try:
            self._ensure_sources()
        except Exception as exc:
            self._notify(str(exc), error=True, timeout_ms=4500)
            return

        deck_index = self.deck_index
        card_index = self.card_index
        card = self.card

        def save(title: str, key: str, body: str) -> str | None:
            try:
                sources = self.sources or self._ensure_sources()
                undo = save_edited_card(sources, deck_index, card_index, title, key, body)
                self.undo_stack.append(undo)
                self._reload_sources(deck_index, card_index)
                self._close_modal()
                self._notify(f"Saved '{title.strip()}'")
                return None
            except Exception as exc:
                return str(exc)

        self._close_modal()
        self.active_modal = CardEditorOverlay(
            self,
            self.theme,
            self.rich_text,
            on_save=save,
            on_cancel=self._close_modal,
            title=card.title,
            key=card.key,
            body=card.body,
            focus_title=False,
            body_size=self.card_body_font_size(),
        )

    def open_new_card_editor(self, from_clipboard: bool = False) -> None:
        """Open the inline editor for a new card focused on the title.

        Parameters
        ----------
        from_clipboard : bool, optional
            Pre-populate the card body from the system clipboard when ``True``.

        Returns
        -------
        None
        """
        if self.embedded or self.deck_finder_open:
            return
        try:
            self._ensure_sources()
        except Exception as exc:
            self._notify(str(exc), error=True, timeout_ms=4500)
            return

        deck_index = self.deck_index
        origin_card_index = self.card_index
        initial_body = QApplication.clipboard().text() if from_clipboard else ""

        def save(title: str, key: str, body: str) -> str | None:
            try:
                sources = self.sources or self._ensure_sources()
                undo = create_card(sources, deck_index, title, key, body)
                self.undo_stack.append(
                    replace(undo, deck_index=deck_index, card_index=origin_card_index)
                )
                self._reload_sources(deck_index, None)
                self.card_index = len(self.deck.cards) - 1
                self._close_modal()
                self._notify(f"Created '{title.strip()}'")
                return None
            except Exception as exc:
                return str(exc)

        self._close_modal()
        self.active_modal = CardEditorOverlay(
            self,
            self.theme,
            self.rich_text,
            on_save=save,
            on_cancel=self._close_modal,
            body=initial_body,
            focus_title=True,
            body_size=self.card_body_font_size(),
        )

    def open_new_deck_prompt(self) -> None:
        """Prompt for a new deck name and create an empty deck immediately.

        Returns
        -------
        None
        """
        if self.embedded or self.deck_finder_open:
            return
        try:
            self._ensure_sources()
        except Exception as exc:
            self._notify(str(exc), error=True, timeout_ms=4500)
            return

        origin_deck_index = self.deck_index
        origin_card_index = self.card_index

        def submit_name(raw_name: str) -> str | None:
            clean_name = raw_name.strip()
            if not clean_name:
                return "Deck name cannot be empty"
            if any(deck.name.casefold() == clean_name.casefold() for deck in self.decks):
                return f"Deck '{clean_name}' already exists"

            try:
                sources = self.sources or self._ensure_sources()
                undo = create_deck(self.deck_source, sources, clean_name)
                self.undo_stack.append(
                    replace(
                        undo,
                        deck_index=origin_deck_index,
                        card_index=origin_card_index,
                    )
                )
                self._reload_sources()
                new_index = next(
                    (
                        index
                        for index, deck in enumerate(self.decks)
                        if deck.name == clean_name
                    ),
                    len(self.decks) - 1,
                )
                self.deck_index = new_index
                self.card_index = 0
                self._close_modal()
                self._notify(f"Created deck '{clean_name}'")
                return None
            except Exception as exc:
                return str(exc)

        self._close_modal()
        self.active_modal = TextPrompt(
            self,
            self.theme,
            placeholder="New deck name...",
            on_submit=submit_name,
            on_cancel=self._close_modal,
        )

    def open_source_in_editor(self) -> None:
        """Open the active deck's source TOML file in the configured editor.

        Uses ``config.toml``'s ``editor`` value when set (for example ``"zed"``),
        otherwise falls back to ``$VISUAL``, ``$EDITOR``, or ``xdg-open``.

        Returns
        -------
        None
        """
        if self.embedded or self.deck_finder_open:
            return
        try:
            sources = self._ensure_sources()
            source_path = sources.deck_locations[self.deck_index].file_path
            editor_setting = self.editor.strip()

            if editor_setting and editor_setting != "system":
                command = [*shlex.split(editor_setting), str(source_path)]
                subprocess.Popen(command, start_new_session=True)
            elif IS_WINDOWS:
                os.startfile(str(source_path))
            else:
                env_editor = os.environ.get("VISUAL") or os.environ.get("EDITOR")
                if env_editor:
                    command = [*shlex.split(env_editor), str(source_path)]
                else:
                    command = ["xdg-open", str(source_path)]
                subprocess.Popen(command, start_new_session=True)

            self.close()
        except Exception as exc:
            self._notify(f"Open failed: {exc}", error=True, timeout_ms=4500)

    def open_rename_deck_prompt(self) -> None:
        """Open a single-line prompt pre-filled with the active deck name.

        Returns
        -------
        None
        """
        if self.embedded or self.deck_finder_open:
            return
        try:
            self._ensure_sources()
        except Exception as exc:
            self._notify(str(exc), error=True, timeout_ms=4500)
            return

        deck_index = self.deck_index
        card_index = self.card_index
        old_name = self.deck.name

        def submit_name(raw_name: str) -> str | None:
            clean_name = raw_name.strip()
            if not clean_name:
                return "Deck name cannot be empty"
            if clean_name == old_name:
                self._close_modal()
                return None
            try:
                sources = self.sources or self._ensure_sources()
                undo = rename_deck(
                    self.deck_source,
                    sources,
                    deck_index,
                    clean_name,
                    current_card_index=card_index,
                )
                self.undo_stack.append(undo)
                self._reload_sources(deck_index, card_index)
                self._close_modal()
                self._notify(f"Renamed deck to '{clean_name}'")
                return None
            except Exception as exc:
                return str(exc)

        self._close_modal()
        self.active_modal = TextPrompt(
            self,
            self.theme,
            placeholder="Rename deck...",
            on_submit=submit_name,
            on_cancel=self._close_modal,
            initial_value=old_name,
        )

    def archive_selected(self) -> None:
        """Archive the selected card immediately without a confirmation dialog.

        Returns
        -------
        None
        """
        if self.embedded or self.deck_finder_open or not self.deck.cards:
            return
        try:
            sources = self._ensure_sources()
            title = self.card.title
            undo = archive_card(self.config_path, sources, self.deck_index, self.card_index)
            self.undo_stack.append(undo)
            self._reload_sources()
            self._notify(f"Archived '{title}' · Ctrl+Z to undo")
        except Exception as exc:
            self._notify(str(exc), error=True, timeout_ms=4500)

    def open_move_selector(self) -> None:
        """Open the quick selector to move the current card to another deck.

        Returns
        -------
        None
        """
        if self.embedded or self.deck_finder_open or not self.deck.cards:
            return
        if len(self.decks) < 2:
            self._notify("No other decks")
            return
        try:
            self._ensure_sources()
        except Exception as exc:
            self._notify(str(exc), error=True, timeout_ms=4500)
            return

        source_deck_index = self.deck_index
        source_card_index = self.card_index
        card_title = self.card.title
        items = [
            SelectorItem(
                str(index),
                deck.name,
                "1 card" if len(deck.cards) == 1 else f"{len(deck.cards)} cards",
            )
            for index, deck in enumerate(self.decks)
            if index != source_deck_index
        ]

        def choose(item: SelectorItem) -> None:
            target_deck_index = int(item.item_id)
            target_name = self.decks[target_deck_index].name
            self._close_modal()
            try:
                sources = self._ensure_sources()
                undo = move_card(
                    sources,
                    source_deck_index,
                    source_card_index,
                    target_deck_index,
                )
                self.undo_stack.append(undo)
                self._reload_sources()
                self._notify(f"Moved '{card_title}' to {target_name}")
            except Exception as exc:
                self._notify(str(exc), error=True, timeout_ms=4500)

        self._close_modal()
        self.active_modal = QuickSelector(
            self,
            self.theme,
            items=items,
            placeholder=f"Move '{card_title}' to...",
            on_select=choose,
            on_cancel=self._close_modal,
        )

    def open_restore_selector(self) -> None:
        """Open the quick selector to restore a previously archived card.

        Returns
        -------
        None
        """
        if self.embedded or self.deck_finder_open:
            return
        try:
            archived = load_archived_cards(self.config_path)
            self._ensure_sources()
        except Exception as exc:
            self._notify(str(exc), error=True, timeout_ms=4500)
            return

        if not archived:
            self._notify("No archived cards")
            return

        archived_by_id: dict[str, ArchivedCard] = {entry.id: entry for entry in archived}
        items = [
            SelectorItem(entry.id, entry.title, entry.deck_name)
            for entry in archived
        ]

        def choose(item: SelectorItem) -> None:
            entry = archived_by_id[item.item_id]
            self._close_modal()
            try:
                sources = self._ensure_sources()
                result = restore_archived_card(
                    self.config_path,
                    sources,
                    entry,
                    self.deck_index,
                    self.card_index,
                )
                self.undo_stack.append(result.undo)
                self._reload_sources()
                if result.deck_index is not None:
                    self.deck_index = result.deck_index
                    self.card_index = result.card_index
                else:
                    restored_match = next(
                        (
                            index
                            for index, location in enumerate(self.sources.deck_locations)
                            if location.file_path == entry.deck_file.resolve()
                            and location.deck_name == entry.deck_name
                        ),
                        0,
                    )
                    self.deck_index = restored_match
                    self.card_index = min(entry.card_index, len(self.deck.cards) - 1)
                self._clamp_selection()
                self._notify(f"Restored '{entry.title}'")
            except Exception as exc:
                self._notify(str(exc), error=True, timeout_ms=4500)

        self._close_modal()
        self.active_modal = QuickSelector(
            self,
            self.theme,
            items=items,
            placeholder="Restore archived card...",
            on_select=choose,
            on_cancel=self._close_modal,
        )

    def open_keybindings(self) -> None:
        """Toggle the read-only keyboard shortcut cheat sheet.

        Returns
        -------
        None
        """
        if self.embedded or self.deck_finder_open:
            return
        if isinstance(self.active_modal, KeybindingsOverlay):
            self._close_modal()
            return

        self._close_modal()
        self.active_modal = KeybindingsOverlay(
            self,
            self.theme,
            on_close=self._close_modal,
        )

    def _stop_swap_animation(self) -> None:
        """Stop any in-flight card-swap animation and release cached pixmaps.

        Returns
        -------
        None
        """
        if self._swap_animation is not None:
            self._swap_animation.stop()
            self._swap_animation.deleteLater()
            self._swap_animation = None
        self._swap_pair = None
        self._swap_progress = 1.0
        self._swap_bg_pixmap = None
        self._swap_prev_pixmap = None
        self._swap_moving_pixmap = None
        self._swap_slot_rects = []

    def _card_slot_rects(self) -> list[QRectF]:
        """Compute the grid slot rectangles for all cards in the active deck.

        Returns
        -------
        list[QRectF]
            One bounding rectangle per card in display order.
        """
        count = len(self.deck.cards)
        columns, rows = self.grid_dimensions(count)

        margin_x = max(42, self.width() * 0.055)
        margin_y = max(42, self.height() * 0.075)
        gap = max(18, min(self.width(), self.height()) * 0.026)

        tile_w = (self.width() - margin_x * 2 - gap * (columns - 1)) / columns
        tile_h = (self.height() - margin_y * 2 - gap * (rows - 1)) / rows

        return [
            QRectF(
                margin_x + (index % columns) * (tile_w + gap),
                margin_y + (index // columns) * (tile_h + gap),
                tile_w,
                tile_h,
            )
            for index in range(count)
        ]

    def _render_card_pixmap(self, index: int, slot_rect: QRectF, dpr: float) -> QPixmap:
        """Rasterize a single card (with selection glow padding) into a pixmap.

        Parameters
        ----------
        index : int
            Card index inside the active deck.
        slot_rect : QRectF
            Card dimensions used for layout scaling.
        dpr : float
            Device pixel ratio of the overlay window.

        Returns
        -------
        QPixmap
            HiDPI pixmap ready for fast blitting during swap animation frames.
        """
        logical_w = int(math.ceil(slot_rect.width() + SWAP_GLOW_PAD * 2))
        logical_h = int(math.ceil(slot_rect.height() + SWAP_GLOW_PAD * 2))
        pixmap = QPixmap(int(round(logical_w * dpr)), int(round(logical_h * dpr)))
        pixmap.setDevicePixelRatio(dpr)
        pixmap.fill(Qt.transparent)

        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.Antialiasing)
        local_rect = QRectF(SWAP_GLOW_PAD, SWAP_GLOW_PAD, slot_rect.width(), slot_rect.height())
        self.draw_card(painter, index, local_rect)
        painter.end()

        return pixmap

    def _start_swap_animation(self, previous_index: int, target_index: int) -> None:
        """Pre-render swap layers into pixmaps and animate the card glide.

        Pre-rendering avoids re-running ``QTextDocument`` layout/painting on
        every frame so the glide stays smooth even on HiDPI 240Hz displays.

        Parameters
        ----------
        previous_index : int
            Original slot of the selected card (now holding the displaced card).
        target_index : int
            Destination slot of the selected card.

        Returns
        -------
        None
        """
        self._stop_swap_animation()
        slot_rects = self._card_slot_rects()
        if not (0 <= previous_index < len(slot_rects) and 0 <= target_index < len(slot_rects)):
            return

        dpr = max(1.0, float(self.devicePixelRatioF()))
        bg_pixmap = QPixmap(
            int(round(max(1, self.width()) * dpr)),
            int(round(max(1, self.height()) * dpr)),
        )
        bg_pixmap.setDevicePixelRatio(dpr)
        bg_pixmap.fill(Qt.transparent)

        bg_painter = QPainter(bg_pixmap)
        bg_painter.setRenderHint(QPainter.Antialiasing)
        if not self.embedded:
            self.draw_header(bg_painter)
        for index, rect in enumerate(slot_rects):
            if index not in (previous_index, target_index):
                self.draw_card(bg_painter, index, rect)
        bg_painter.end()

        self._swap_slot_rects = slot_rects
        self._swap_bg_pixmap = bg_pixmap
        self._swap_prev_pixmap = self._render_card_pixmap(
            previous_index,
            slot_rects[previous_index],
            dpr,
        )
        self._swap_moving_pixmap = self._render_card_pixmap(
            target_index,
            slot_rects[target_index],
            dpr,
        )
        self._swap_pair = (previous_index, target_index)
        self._swap_progress = 0.0

        animation = QVariantAnimation(self)
        animation.setDuration(SWAP_ANIMATION_MS)
        animation.setStartValue(0.0)
        animation.setEndValue(1.0)
        animation.setEasingCurve(QEasingCurve.OutCubic)
        animation.valueChanged.connect(self._on_swap_animation_step)
        animation.finished.connect(self._on_swap_animation_finished)
        self._swap_animation = animation
        animation.start()

    def _on_swap_animation_step(self, value: float) -> None:
        """Advance card-swap interpolation progress and repaint.

        Parameters
        ----------
        value : float
            Eased animation progress in ``[0.0, 1.0]``.

        Returns
        -------
        None
        """
        self._swap_progress = float(value)
        self.update()

    def _on_swap_animation_finished(self) -> None:
        """Clear swap animation state and cached pixmaps once finished.

        Returns
        -------
        None
        """
        self._stop_swap_animation()
        self.update()

    def swap_selected_card(self, delta: int) -> None:
        """Swap the selected card with a grid neighbor and animate the exchange.

        Parameters
        ----------
        delta : int
            Signed card-index offset (``±1`` horizontally or ``±columns``
            vertically). Out-of-bounds swaps are ignored safely.

        Returns
        -------
        None
        """
        if self.embedded or self.deck_finder_open:
            return

        previous_index = self.card_index
        target_index = previous_index + delta
        if not (0 <= target_index < len(self.deck.cards)):
            return

        try:
            sources = self._ensure_sources()
            undo = swap_cards(sources, self.deck_index, previous_index, target_index)
            self.undo_stack.append(undo)
            self._reload_sources(self.deck_index, target_index)
            self._start_swap_animation(previous_index, target_index)
        except Exception as exc:
            self._notify(str(exc), error=True, timeout_ms=4500)

    def swap_current_deck(self, direction: int) -> None:
        """Swap the active deck with its left or right neighbor and follow it.

        Parameters
        ----------
        direction : int
            ``-1`` to swap with the previous deck; ``+1`` to swap with the next
            deck. Out-of-bounds swaps are ignored safely.

        Returns
        -------
        None
        """
        if self.embedded or self.deck_finder_open:
            return

        target_index = self.deck_index + direction
        if not (0 <= target_index < len(self.decks)):
            return

        try:
            sources = self._ensure_sources()
            current_card = self.card_index
            undo = swap_decks(
                self.deck_source,
                sources,
                self.deck_index,
                target_index,
                current_card_index=current_card,
            )
            self.undo_stack.append(undo)
            self._reload_sources(target_index, current_card)
        except Exception as exc:
            self._notify(str(exc), error=True, timeout_ms=4500)

    def undo_last_action(self) -> None:
        """Undo the most recent card management action on disk and in the UI.

        Returns
        -------
        None
        """
        if self.embedded or self.deck_finder_open:
            return
        if not self.undo_stack:
            self._notify("Nothing to undo")
            return

        entry = self.undo_stack[-1]
        try:
            apply_undo(entry)
            self.undo_stack.pop()
            self._reload_sources(entry.deck_index, entry.card_index)
            self._notify(f"Undid {entry.label}")
        except StorageError as exc:
            self._notify(str(exc), error=True, timeout_ms=4500)
        except Exception as exc:
            self._notify(f"Undo failed: {exc}", error=True, timeout_ms=4500)

    def set_appearance(self, appearance: Appearance) -> None:
        """Apply appearance settings to the overlay renderer.

        Parameters
        ----------
        appearance : Appearance
            Values to resolve against the active desktop palette.
        """
        palette = QApplication.palette()
        self.theme = ThemeColors.from_palette(palette, appearance)
        self.update()

    def start_server(self):
        """Start the local socket server used by daemon mode."""
        path = socket_path()
        path.parent.mkdir(parents=True, exist_ok=True)

        if path.exists():
            path.unlink()

        server_socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server_socket.setblocking(False)
        server_socket.bind(str(path))

        if not IS_WINDOWS:
            os.chmod(path, 0o600)

        server_socket.listen(8)
        self.server_socket = server_socket

        self.server_notifier = QSocketNotifier(
            server_socket.fileno(),
            QSocketNotifier.Read,
            self,
        )
        self.server_notifier.activated.connect(self.handle_server_request)

    def handle_server_request(self):
        """Handle pending daemon requests and show the deck window."""
        if self.server_socket is None:
            return
        while True:
            try:
                connection, _ = self.server_socket.accept()
            except BlockingIOError:
                return

            with connection:
                connection.recv(64)

            self.show_deck()

    def keyPressEvent(self, event):
        """Handle keyboard navigation, deck switching, and copying.

        Parameters
        ----------
        event : QKeyEvent
            Qt key press event passed by the window system.
        """
        self.selection_visible = True
        key = event.key()
        mods = event.modifiers()

        if self.active_modal is not None:
            return

        if self.deck_finder_open:
            self.handle_deck_finder_key(event)
            return

        if not self.embedded and (mods & Qt.ControlModifier):
            if key == Qt.Key_E:
                self.open_card_editor()
                return
            if key == Qt.Key_N:
                self.open_new_card_editor(from_clipboard=bool(mods & Qt.ShiftModifier))
                return
            if key == Qt.Key_T:
                self.open_new_deck_prompt()
                return
            if key == Qt.Key_D:
                self.archive_selected()
                return
            if key == Qt.Key_M:
                self.open_move_selector()
                return
            if key == Qt.Key_R:
                self.open_restore_selector()
                return
            if key == Qt.Key_Z:
                self.undo_last_action()
                return
            if key == Qt.Key_K:
                self.open_keybindings()
                return
            if key == Qt.Key_O:
                self.open_source_in_editor()
                return
            return

        if mods & Qt.AltModifier:
            if not self.embedded and not (mods & Qt.ControlModifier):
                if mods & Qt.ShiftModifier:
                    if key in (Qt.Key_Right, Qt.Key_L):
                        self.swap_current_deck(1)
                        return
                    if key in (Qt.Key_Left, Qt.Key_H):
                        self.swap_current_deck(-1)
                        return
                    return

                if key in (Qt.Key_Right, Qt.Key_L):
                    self.swap_selected_card(1)
                    return
                if key in (Qt.Key_Left, Qt.Key_H):
                    self.swap_selected_card(-1)
                    return
                if key in (Qt.Key_Down, Qt.Key_J, Qt.Key_Up, Qt.Key_K):
                    columns, _ = self.grid_dimensions(len(self.deck.cards))
                    step = columns if key in (Qt.Key_Down, Qt.Key_J) else -columns
                    self.swap_selected_card(step)
                    return
            return

        if not self.embedded and key == Qt.Key_F2:
            self.open_rename_deck_prompt()
            return

        if key == Qt.Key_Slash or event.text() == "/":
            self.open_deck_finder()
            return

        if key in (Qt.Key_Escape, Qt.Key_Backspace):
            self.close()
            return

        if key in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            self.copy_selected()
            return

        if key in (Qt.Key_Right, Qt.Key_L):
            self.move_selection(1)
            return

        if key in (Qt.Key_Left, Qt.Key_H):
            self.move_selection(-1)
            return

        if key in (Qt.Key_Down, Qt.Key_J, Qt.Key_Up, Qt.Key_K):
            columns, _ = self.grid_dimensions(len(self.deck.cards))
            step = columns if key in (Qt.Key_Down, Qt.Key_J) else -columns
            self.move_selection(step)
            return

        if key == Qt.Key_Tab:
            direction = -1 if event.modifiers() & Qt.ShiftModifier else 1
            self.switch_deck(direction)
            return

        text = event.text().upper()
        if not text:
            super().keyPressEvent(event)
            return

        if text.isdigit():
            index = int(text) - 1
            if text == "0":
                index = 9

            if 0 <= index < len(self.deck.cards):
                self.card_index = index
                self.update()
                return

        matching_cards: list[int] = []
        for index, card in enumerate(self.deck.cards):
            title_matches = card.title.upper().startswith(text)
            key_matches = card.key.upper() == text

            if title_matches or key_matches:
                matching_cards.append(index)

        if matching_cards:
            self.card_index = next(
                (index for index in matching_cards if index > self.card_index),
                matching_cards[0],
            )
            self.update()
            return

        super().keyPressEvent(event)

    @property
    def matching_deck_indices(self) -> list[int]:
        """Return alphabetical deck indices matching the query prefix.

        Returns
        -------
        list[int]
            Matching deck indices sorted by name and configured order.
        """
        query = self.deck_query.strip().casefold()
        return sorted(
            (
                index
                for index, deck in enumerate(self.decks)
                if deck.name.casefold().startswith(query)
            ),
            key=lambda index: (self.decks[index].name.casefold(), index),
        )

    @property
    def matching_deck_index(self) -> int | None:
        """Return the first matching deck for a non-empty query.

        Returns
        -------
        int or None
            Matching deck index, or ``None`` for an empty or unmatched query.
        """
        if not self.deck_query.strip():
            return None

        matches = self.matching_deck_indices
        if not matches:
            return None

        result_index = self.deck_result_index % len(matches)
        return matches[result_index]

    def open_deck_finder(self) -> None:
        """Open search and remember the exact card shown before previewing."""
        self.deck_finder_open = True
        self.deck_query = ""
        self.deck_origin_index = self.deck_index
        self.deck_origin_card_index = self.card_index

        matching_indices = self.matching_deck_indices
        self.deck_result_index = matching_indices.index(self.deck_index)
        self.update()

    def close_deck_finder(self, restore: bool = False) -> None:
        """Close search, optionally restoring its original card.

        Parameters
        ----------
        restore : bool, optional
            Restore the deck and card visible when search opened.
        """
        if restore:
            self.deck_index = self.deck_origin_index
            self.card_index = self.deck_origin_card_index

        self.deck_finder_open = False
        self.deck_query = ""
        self.update()

    def preview_deck_query(self) -> None:
        """Preview the first match or restore the original card."""
        match = self.matching_deck_index
        if match is None:
            self.deck_index = self.deck_origin_index
            self.card_index = self.deck_origin_card_index
        else:
            self.deck_index = match
            self.card_index = 0

        self.update()

    def handle_deck_finder_key(self, event) -> None:
        """Handle one key while the deck finder is active.

        Parameters
        ----------
        event : QKeyEvent
            Qt key press event passed by the window system.
        """
        key = event.key()

        if key == Qt.Key_Escape:
            self.close_deck_finder(restore=True)
            return

        if key == Qt.Key_Backspace:
            if not self.deck_query:
                self.close_deck_finder(restore=True)
                return

            self.deck_query = self.deck_query[:-1]

            if self.deck_query:
                self.deck_result_index = 0
            else:
                matching_indices = self.matching_deck_indices
                self.deck_result_index = matching_indices.index(
                    self.deck_origin_index
                )

            self.preview_deck_query()
            return

        if key in (Qt.Key_Up, Qt.Key_Down):
            matches = self.matching_deck_indices
            if matches:
                delta = -1 if key == Qt.Key_Up else 1
                self.deck_result_index = (self.deck_result_index + delta) % len(matches)
                self.deck_index = matches[self.deck_result_index]
                self.card_index = 0
                self.update()

            return

        if key in (Qt.Key_Return, Qt.Key_Enter):
            has_match = self.matching_deck_index is not None
            if not self.deck_query or has_match:
                self.close_deck_finder()

            return

        blocked = Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier
        text = event.text()
        if not text or not text.isprintable() or (event.modifiers() & blocked):
            return

        self.deck_query += text
        self.deck_result_index = 0
        self.preview_deck_query()

    def changeEvent(self, event):
        """Update selection visibility when window activation changes.

        Parameters
        ----------
        event : QEvent
            Qt change event passed by the window system.
        """
        if event.type() == QEvent.ActivationChange:
            self.selection_visible = self.isActiveWindow()
            self.update()

        super().changeEvent(event)

    def focusOutEvent(self, event):
        """Close after real focus loss, not a denied startup activation.

        Parameters
        ----------
        event : QFocusEvent
            Qt focus event passed by the window system.
        """
        if self.embedded:
            self.selection_visible = True
            self.update()
            super().focusOutEvent(event)
            return

        focus_widget = QApplication.focusWidget()
        if self.active_modal is not None or (
            focus_widget is not None and self.isAncestorOf(focus_widget)
        ):
            super().focusOutEvent(event)
            return

        self.selection_visible = False
        self.update()

        if self.has_been_active:
            self.close()

        super().focusOutEvent(event)

    def focusInEvent(self, event):
        """Show selection when the window receives focus.

        Parameters
        ----------
        event : QFocusEvent
            Qt focus event passed by the window system.
        """
        self.has_been_active = True
        self.selection_visible = True
        self.update()
        super().focusInEvent(event)

    def move_selection(self, delta: int):
        """Move the selected card by a signed offset.

        Parameters
        ----------
        delta : int
            Number of card positions to move. Positive moves forward;
            negative moves backward.
        """
        if not self.deck.cards:
            return
        last_card_index = len(self.deck.cards) - 1
        self.card_index = max(0, min(last_card_index, self.card_index + delta))
        self.status = ""
        self.update()

    def switch_deck(self, direction: int):
        """Switch to another deck.

        Parameters
        ----------
        direction : int
            Signed deck offset. ``1`` moves to the next deck and ``-1``
            moves to the previous deck.
        """
        self._stop_swap_animation()
        requested_index = self.deck_index + direction
        self.deck_index = requested_index % len(self.decks)
        self.card_index = 0
        self.status = ""
        self.update()

    def copy_selected(self):
        """Copy the selected card body to the system clipboard."""
        if not self.deck.cards:
            return
        text = self.card.body

        try:
            clipboard = QApplication.clipboard()
            clipboard.setText(text)

            use_wayland_clipboard = not self.daemon and not IS_WINDOWS
            if use_wayland_clipboard and shutil.which("wl-copy"):
                subprocess.run(["wl-copy"], input=text, text=True, check=True)

            self.close()
        except Exception as exc:
            self.status = f"Copy failed: {exc}"
            self.update()

    def closeEvent(self, event):
        """Handle close requests, hiding instead of quitting in daemon mode.

        Parameters
        ----------
        event : QCloseEvent
            Qt close event passed by the window system.
        """
        if self.daemon:
            event.ignore()
            self.hide()
            return

        super().closeEvent(event)

    def paintEvent(self, event):
        """Paint the prompt deck window.

        Parameters
        ----------
        event : QPaintEvent
            Qt paint event passed by the window system.
        """
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)

        if (
            self._swap_pair is not None
            and self._swap_bg_pixmap is not None
            and self._swap_prev_pixmap is not None
            and self._swap_moving_pixmap is not None
        ):
            previous_index, target_index = self._swap_pair
            prev_rect = self._swap_slot_rects[previous_index]
            target_rect = self._swap_slot_rects[target_index]
            progress = self._swap_progress

            painter.drawPixmap(0, 0, self._swap_bg_pixmap)
            displaced_x = target_rect.x() + (prev_rect.x() - target_rect.x()) * progress - SWAP_GLOW_PAD
            displaced_y = target_rect.y() + (prev_rect.y() - target_rect.y()) * progress - SWAP_GLOW_PAD
            moving_x = prev_rect.x() + (target_rect.x() - prev_rect.x()) * progress - SWAP_GLOW_PAD
            moving_y = prev_rect.y() + (target_rect.y() - prev_rect.y()) * progress - SWAP_GLOW_PAD
            painter.drawPixmap(int(round(displaced_x)), int(round(displaced_y)), self._swap_prev_pixmap)
            painter.drawPixmap(int(round(moving_x)), int(round(moving_y)), self._swap_moving_pixmap)
            self.draw_status(painter)
            return

        if not self.embedded:
            self.draw_header(painter)

        self.draw_cards(painter)
        self.draw_status(painter)

        if self.deck_finder_open:
            self.draw_deck_search(painter)

    def draw_header(self, painter: QPainter):
        """Draw the active deck name and position.

        Parameters
        ----------
        painter : QPainter
            Painter used to draw on the overlay.
        """
        font = QFont("Inter", 13, QFont.DemiBold)
        painter.setFont(font)

        label = f"{self.deck.name}  ·  {self.deck_index + 1}/{len(self.decks)}"
        metrics = QFontMetrics(font)
        width = metrics.horizontalAdvance(label) + 28
        pill = QRectF(18, 8, width, 34)

        painter.setPen(QPen(self.theme.alpha(self.theme.muted, 190), 1))
        painter.setBrush(self.theme.alpha(self.theme.card, 240))
        painter.drawRoundedRect(pill, 10, 10)

        painter.setPen(self.theme.alpha(self.theme.text, 225))
        painter.drawText(pill, Qt.AlignCenter, label)

    def draw_status(self, painter: QPainter):
        """Draw a brief transient notification or error message."""
        if not self.status:
            return

        color = self.theme.error if self.status_is_error else self.theme.alpha(self.theme.text, 220)
        painter.setPen(color)
        painter.setFont(QFont("Inter", 12, QFont.DemiBold))

        rect = QRectF(30, self.height() - 38, self.width() - 60, 24)
        painter.drawText(rect, Qt.AlignCenter, self.status)

    def draw_deck_search(self, painter: QPainter) -> None:
        """Draw the active deck search field at the top center.

        Parameters
        ----------
        painter : QPainter
            Painter used to draw on the overlay.
        """
        search_width = min(680.0, max(280.0, self.width() * 0.45))

        search_left = (self.width() - search_width) / 2
        search = QRectF(search_left, 8, search_width, 34)

        no_match = bool(self.deck_query) and self.matching_deck_index is None
        border = self.theme.error if no_match else self.theme.alpha(self.theme.muted, 210)
        border_width = 2 if no_match else 1

        painter.setPen(QPen(border, border_width))
        painter.setBrush(self.theme.alpha(self.theme.card, 255))
        painter.drawRoundedRect(search, 10, 10)

        painter.setFont(QFont("Inter", 13, QFont.DemiBold))

        search_text = self.deck_query or "Find a deck..."
        search_text_color = (
            self.theme.text
            if self.deck_query
            else self.theme.alpha(self.theme.body_text, 150)
        )

        painter.setPen(search_text_color)
        search_text_rect = search.adjusted(16, 0, -16, 0)
        painter.drawText(search_text_rect, Qt.AlignVCenter, search_text)

        matches = self.matching_deck_indices
        if not matches:
            return

        row_height = 40.0
        max_rows = max(1, min(8, int((self.height() - 64) / row_height)))
        visible_matches = matches[:max_rows]

        panel = QRectF(
            search.left(),
            search.bottom() + 6,
            search.width(),
            len(visible_matches) * row_height + 8,
        )

        painter.setPen(QPen(self.theme.alpha(self.theme.muted, 190), 1))
        painter.setBrush(self.theme.alpha(self.theme.card, 250))
        painter.drawRoundedRect(panel, 10, 10)

        selected_result = self.deck_result_index % len(matches)
        selected_deck_index = matches[selected_result]

        for position, deck_index in enumerate(visible_matches):
            row = QRectF(
                panel.left() + 4,
                panel.top() + 4 + position * row_height,
                panel.width() - 8,
                row_height,
            )

            if deck_index == selected_deck_index:
                painter.setPen(Qt.NoPen)
                painter.setBrush(self.theme.accent)
                painter.drawRoundedRect(row, 7, 7)
                text_color = self.theme.selected_text
            else:
                text_color = self.theme.text

            deck = self.decks[deck_index]

            painter.setPen(text_color)
            painter.setFont(QFont("Inter", 12, QFont.DemiBold))

            name_rect = row.adjusted(12, 0, -110, 0)
            painter.drawText(name_rect, Qt.AlignVCenter, deck.name)

            count = len(deck.cards)
            label = f"{count} card" if count == 1 else f"{count} cards"

            painter.setFont(QFont("Inter", 10, QFont.DemiBold))
            count_rect = row.adjusted(0, 0, -12, 0)
            painter.drawText(
                count_rect,
                Qt.AlignVCenter | Qt.AlignRight,
                label,
            )

    def draw_cards(self, painter: QPainter):
        """Draw all cards for the active deck, or an empty-deck hint.

        Parameters
        ----------
        painter : QPainter
            Painter used to draw on the widget.
        """
        if not self.deck.cards:
            painter.setFont(QFont("Inter", 15, QFont.Normal))
            painter.setPen(self.theme.alpha(self.theme.text, 165))
            painter.drawText(
                self.rect(),
                Qt.AlignCenter,
                "Empty deck  ·  Ctr+N to add a card",
            )
            return

        for index, card_rect in enumerate(self._card_slot_rects()):
            self.draw_card(painter, index, card_rect)

    def grid_dimensions(self, count: int) -> tuple[int, int]:
        """Calculate a grid size for a number of cards.

        Parameters
        ----------
        count : int
            Number of cards to place in the grid.

        Returns
        -------
        tuple[int, int]
            Number of columns and rows.
        """
        aspect = max(0.35, self.width() / max(1, self.height()))
        columns = max(1, math.ceil(math.sqrt(count * aspect)))
        rows = math.ceil(count / columns)

        while columns > 1 and (columns - 1) * rows >= count:
            columns -= 1
            rows = math.ceil(count / columns)

        return columns, rows

    def draw_card(self, painter: QPainter, index: int, rect: QRectF):
        """Draw one card tile.

        Parameters
        ----------
        painter : QPainter
            Painter used to draw on the widget.
        index : int
            Card index inside the active deck.
        rect : QRectF
            Rectangle where the card should be drawn.
        """
        card = self.deck.cards[index]
        selected = self.selection_visible and index == self.card_index

        horizontal_scale = rect.width() / 360
        vertical_scale = rect.height() / 245
        scale = min(horizontal_scale, vertical_scale)

        pad = 22 * scale
        body_size = max(12, min(19, int(14 * scale)))
        title_size = round(body_size * 1.50)

        if selected:
            fill = QLinearGradient(rect.topLeft(), rect.bottomRight())
            fill.setColorAt(0.0, self.theme.accent.lighter(120))
            fill.setColorAt(0.52, self.theme.accent)
            fill.setColorAt(1.0, self.theme.accent.darker(145))

            border = self.theme.selected_border
            title_color = self.theme.selected_text
        else:
            fill = self.theme.alpha(self.theme.card, 224)
            border = self.theme.alpha(self.theme.muted, 205)
            title_color = self.theme.text

        if selected:
            painter.setPen(QPen(self.theme.alpha(self.theme.selected_border, 110), 8))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(rect.adjusted(-4, -4, 4, 4), 15, 15)

        border_width = 3 if selected else 1

        painter.setPen(QPen(border, border_width))
        painter.setBrush(QBrush(fill))
        painter.drawRoundedRect(rect, 12, 12)

        badge_number = index + 1 if index < 9 else 0
        badge_text = str(badge_number)
        badge = QRectF(
            rect.right() - 46 * scale,
            rect.top() + 16 * scale,
            30 * scale,
            26 * scale,
        )

        painter.setPen(Qt.NoPen)

        badge_color = self.theme.accent.darker(170) if selected else self.theme.muted
        badge_text_color = self.theme.selected_text if selected else self.theme.text

        painter.setBrush(badge_color)
        painter.drawRoundedRect(badge, 7 * scale, 7 * scale)

        badge_font_size = max(9, int(12 * scale))
        painter.setPen(badge_text_color)
        painter.setFont(QFont("Inter", badge_font_size, QFont.Bold))
        painter.drawText(badge, Qt.AlignCenter, badge_text)

        title_font = QFont("Inter", title_size, QFont.DemiBold)
        painter.setPen(title_color)
        painter.setFont(title_font)

        title_rect = rect.adjusted(pad, 20 * scale, -58 * scale, 0)
        title_metrics = QFontMetrics(title_font)
        title_height = title_metrics.lineSpacing() * 2
        title_lines = self.fit_lines(
            card.title,
            title_metrics,
            title_rect.width(),
            title_height,
        )
        painter.drawText(title_rect, Qt.AlignTop, "\n".join(title_lines))

        body_font = QFont("Inter", body_size)
        title_block_height = len(title_lines) * title_metrics.lineSpacing()
        body_top = 20 * scale + title_block_height + 16 * scale
        body_rect = rect.adjusted(pad, body_top, -pad, -20 * scale)

        self.rich_text.draw_body(
            painter,
            card.body,
            body_rect,
            body_font,
            self.theme,
            selected,
        )

    def fit_lines(
        self,
        text: str,
        metrics: QFontMetrics,
        width: float,
        height: float,
        max_lines: int | None = None,
    ) -> list[str]:
        """Wrap text to fit inside a rectangle.

        Parameters
        ----------
        text : str
            Text to wrap.
        metrics : QFontMetrics
            Font metrics used to measure text width and line height.
        width : float
            Maximum line width in pixels.
        height : float
            Maximum text block height in pixels.
        max_lines : int or None, optional
            Optional cap on the number of returned lines.

        Returns
        -------
        list[str]
            Wrapped lines, elided when needed to fit the available space.
        """
        line_spacing = metrics.lineSpacing()
        available_lines = int(height // line_spacing)
        available_lines = max(1, available_lines)

        line_limit = available_lines
        if max_lines is not None:
            line_limit = min(max_lines, available_lines)

        lines: list[str] = []
        paragraphs = text.splitlines()
        if not paragraphs:
            paragraphs = [text]

        for paragraph in paragraphs:
            current = ""

            for word in paragraph.split():
                candidate = f"{current} {word}".strip()

                if metrics.horizontalAdvance(candidate) <= width:
                    current = candidate
                    continue

                if current:
                    lines.append(current)
                    current = word
                else:
                    elided_word = metrics.elidedText(
                        word,
                        Qt.ElideRight,
                        int(width),
                    )
                    lines.append(elided_word)

                if len(lines) == line_limit:
                    lines[-1] = metrics.elidedText(
                        lines[-1],
                        Qt.ElideRight,
                        int(width),
                    )
                    return lines

            if current:
                lines.append(current)

                if len(lines) == line_limit:
                    lines[-1] = metrics.elidedText(
                        lines[-1],
                        Qt.ElideRight,
                        int(width),
                    )
                    return lines

        return lines
