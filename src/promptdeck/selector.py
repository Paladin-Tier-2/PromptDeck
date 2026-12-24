"""Reusable Rofi-inspired centered popup selector for card management."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import NamedTuple

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QPainter, QPen
from PySide6.QtWidgets import QWidget

INPUT_HEIGHT = 42.0
ROW_HEIGHT = 38.0
PANEL_GAP = 8.0
LIST_PADDING = 5.0


@dataclass(frozen=True)
class SelectorItem:
    """One filterable row shown in :class:`QuickSelector`.

    Attributes
    ----------
    item_id : str
        Opaque identifier returned to the selection callback.
    label : str
        Primary display text aligned to the left of the row.
    meta : str, optional
        Secondary right-aligned metadata (for example deck name or card count).
    """

    item_id: str
    label: str
    meta: str = ""


class VisibleWindow(NamedTuple):
    """Slice of filtered selector rows currently visible on screen.

    Attributes
    ----------
    start : int
        Index of the first visible item within the full filtered list.
    items : list[SelectorItem]
        Items rendered inside the visible sliding window.
    selected : int
        Wrapped index of the highlighted item within the full filtered list.
    """

    start: int
    items: list[SelectorItem]
    selected: int


class QuickSelector(QWidget):
    """Centered compact popup selector supporting instant filtering and keys.

    Attributes
    ----------
    theme : ThemeColors
        Active overlay colors.
    items : list[SelectorItem]
        Unfiltered candidate entries.
    placeholder : str
        Prompt displayed in the filter box when ``query`` is empty.
    on_select : Callable[[SelectorItem], None]
        Callback invoked when the user confirms a row.
    on_cancel : Callable[[], None]
        Callback invoked when the user cancels or clicks outside the popup.
    max_rows : int
        Maximum number of rows displayed simultaneously before scrolling.
    query : str
        Current filter text typed by the user.
    selected_index : int
        Index of the active row within the filtered results.
    """

    def __init__(
        self,
        parent: QWidget,
        theme,
        items: list[SelectorItem],
        placeholder: str,
        on_select: Callable[[SelectorItem], None],
        on_cancel: Callable[[], None],
        max_rows: int = 8,
    ):
        """Create, size, show, and focus a popup selector over ``parent``.

        Parameters
        ----------
        parent : QWidget
            Owning overlay widget whose bounds contain the selector backdrop.
        theme : ThemeColors
            Resolved overlay color palette.
        items : list[SelectorItem]
            Entries available for filtering and selection.
        placeholder : str
            Placeholder prompt shown inside the empty search box.
        on_select : Callable[[SelectorItem], None]
            Handler called with the chosen :class:`SelectorItem`.
        on_cancel : Callable[[], None]
            Handler called when the selector is dismissed without choosing.
        max_rows : int, optional
            Maximum rows shown at once before sliding the list window.
        """
        super().__init__(parent)
        self.theme = theme
        self.items = items
        self.placeholder = placeholder
        self.on_select = on_select
        self.on_cancel = on_cancel
        self.max_rows = max_rows
        self.query = ""
        self.selected_index = 0

        self.setFocusPolicy(Qt.StrongFocus)
        self.setGeometry(parent.rect())
        self.show()
        self.setFocus(Qt.ShortcutFocusReason)

    def filtered_items(self) -> list[SelectorItem]:
        """Return items matching ``self.query``, ranking prefix matches first.

        Returns
        -------
        list[SelectorItem]
            Prefix-matched items followed by substring matches on ``label`` or
            ``meta``. Returns all items unchanged when the query is blank.
        """
        needle = self.query.strip().casefold()
        if not needle:
            return list(self.items)

        prefix_matches: list[SelectorItem] = []
        substring_matches: list[SelectorItem] = []

        for item in self.items:
            label_lower = item.label.casefold()
            meta_lower = item.meta.casefold()
            if label_lower.startswith(needle):
                prefix_matches.append(item)
            elif needle in label_lower or needle in meta_lower:
                substring_matches.append(item)

        return prefix_matches + substring_matches

    def popup_rect(self) -> QRectF:
        """Compute a compact centered rectangle fitted to the visible rows.

        Returns
        -------
        QRectF
            Combined bounding box covering the search input and result panel.
        """
        label_metrics = QFontMetricsF(QFont("Inter", 13, QFont.DemiBold))
        meta_metrics = QFontMetricsF(QFont("Inter", 11))

        matches = self.filtered_items()
        widest_row = label_metrics.horizontalAdvance(self.placeholder) + 40.0
        for item in matches:
            row_width = label_metrics.horizontalAdvance(item.label) + 44.0
            if item.meta:
                row_width += meta_metrics.horizontalAdvance(item.meta) + 28.0
            widest_row = max(widest_row, row_width)

        max_width = min(680.0, max(320.0, self.width() * 0.60))
        width = max(300.0, min(max_width, widest_row))

        visible_count = min(self.max_rows, len(matches))
        list_height = (
            visible_count * ROW_HEIGHT + LIST_PADDING * 2.0
            if visible_count
            else 0.0
        )
        height = INPUT_HEIGHT + (PANEL_GAP + list_height if list_height else 0.0)

        left = (self.width() - width) * 0.5
        top = (self.height() - height) * 0.5
        return QRectF(left, top, width, height)

    def _visible_window(self, matches: list[SelectorItem]) -> VisibleWindow:
        """Compute the sliding window of rows that keeps selection in view.

        Parameters
        ----------
        matches : list[SelectorItem]
            Non-empty list of currently matched items.

        Returns
        -------
        VisibleWindow
            Window start index, visible slice, and wrapped selected index.
        """
        selected = self.selected_index % len(matches)
        if len(matches) <= self.max_rows:
            return VisibleWindow(0, matches, selected)

        max_start = len(matches) - self.max_rows
        start = max(0, min(selected - self.max_rows + 1, max_start))
        return VisibleWindow(start, matches[start : start + self.max_rows], selected)

    def keyPressEvent(self, event) -> None:
        """Handle instant typing, Ctrl+J/K or arrow navigation, Enter, and Esc.

        Parameters
        ----------
        event : QKeyEvent
            Qt key press event received while the selector has focus.

        Returns
        -------
        None
        """
        key = event.key()
        modifiers = event.modifiers()
        ctrl = bool(modifiers & Qt.ControlModifier)

        if key == Qt.Key_Escape:
            self.on_cancel()
            return

        if key == Qt.Key_Backspace:
            if not self.query:
                self.on_cancel()
                return
            self.query = self.query[:-1]
            self.selected_index = 0
            self.update()
            return

        if key == Qt.Key_Down or (ctrl and key == Qt.Key_J):
            matches = self.filtered_items()
            if matches:
                self.selected_index = (self.selected_index + 1) % len(matches)
                self.update()
            return

        if key == Qt.Key_Up or (ctrl and key == Qt.Key_K):
            matches = self.filtered_items()
            if matches:
                self.selected_index = (self.selected_index - 1) % len(matches)
                self.update()
            return

        if key in (Qt.Key_Return, Qt.Key_Enter):
            matches = self.filtered_items()
            if matches:
                self.on_select(matches[self.selected_index % len(matches)])
            return

        blocked_modifiers = Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier
        text = event.text()
        if not text or not text.isprintable() or (modifiers & blocked_modifiers):
            return

        self.query += text
        self.selected_index = 0
        self.update()

    def mousePressEvent(self, event) -> None:
        """Select a clicked row or cancel when clicking outside the popup.

        Parameters
        ----------
        event : QMouseEvent
            Qt mouse press event inside the selector overlay.

        Returns
        -------
        None
        """
        popup = self.popup_rect()
        if not popup.contains(event.position()):
            self.on_cancel()
            return

        matches = self.filtered_items()
        list_top = popup.top() + INPUT_HEIGHT + PANEL_GAP + LIST_PADDING
        if event.position().y() >= list_top and matches:
            window = self._visible_window(matches)
            row_index = int((event.position().y() - list_top) // ROW_HEIGHT)
            if 0 <= row_index < len(window.items):
                self.selected_index = window.start + row_index
                self.on_select(window.items[row_index])
                return

        super().mousePressEvent(event)

    def paintEvent(self, event) -> None:
        """Paint the dimmed backdrop, filter box, and stroke-accented rows.

        Parameters
        ----------
        event : QPaintEvent
            Qt paint event for the overlay surface.

        Returns
        -------
        None
        """
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.fillRect(self.rect(), QColor(0, 0, 0, 155))

        popup = self.popup_rect()
        matches = self.filtered_items()
        no_match = bool(self.query) and not matches

        input_rect = QRectF(popup.left(), popup.top(), popup.width(), INPUT_HEIGHT)
        border_color = (
            self.theme.error if no_match else self.theme.alpha(self.theme.muted, 210)
        )
        painter.setPen(QPen(border_color, 1.5 if no_match else 1.0))
        painter.setBrush(self.theme.alpha(self.theme.card, 250))
        painter.drawRoundedRect(input_rect, 10, 10)

        painter.setFont(QFont("Inter", 13, QFont.DemiBold))
        display_text = self.query or self.placeholder
        text_color = (
            self.theme.text
            if self.query
            else self.theme.alpha(self.theme.body_text, 150)
        )
        painter.setPen(text_color)
        painter.drawText(
            input_rect.adjusted(14, 0, -14, 0),
            Qt.AlignVCenter,
            display_text,
        )

        if not matches:
            return

        window = self._visible_window(matches)
        panel = QRectF(
            popup.left(),
            input_rect.bottom() + PANEL_GAP,
            popup.width(),
            len(window.items) * ROW_HEIGHT + LIST_PADDING * 2.0,
        )
        painter.setPen(QPen(self.theme.alpha(self.theme.muted, 190), 1))
        painter.setBrush(self.theme.alpha(self.theme.card, 248))
        painter.drawRoundedRect(panel, 10, 10)

        label_font = QFont("Inter", 12, QFont.DemiBold)
        meta_font = QFont("Inter", 11)
        label_metrics = QFontMetricsF(label_font)
        meta_metrics = QFontMetricsF(meta_font)
        selection_fill = self.theme.alpha(self.theme.accent, 68)

        for position, item in enumerate(window.items):
            row = QRectF(
                panel.left() + LIST_PADDING,
                panel.top() + LIST_PADDING + position * ROW_HEIGHT,
                panel.width() - LIST_PADDING * 2.0,
                ROW_HEIGHT,
            )
            # Stroke-accent framing with 1px transparent base border prevents row jitter.
            if window.start + position == window.selected:
                painter.setPen(QPen(self.theme.selected_border, 1))
                painter.setBrush(selection_fill)
            else:
                painter.setPen(QPen(Qt.transparent, 1))
                painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(row, 7, 7)

            meta_text = (
                meta_metrics.elidedText(item.meta, Qt.ElideRight, int(row.width() * 0.40))
                if item.meta
                else ""
            )
            meta_reserve = (
                meta_metrics.horizontalAdvance(meta_text) + 20.0 if meta_text else 0.0
            )
            label_width = max(40.0, row.width() - 24.0 - meta_reserve)
            label_text = label_metrics.elidedText(item.label, Qt.ElideRight, int(label_width))

            painter.setFont(label_font)
            painter.setPen(self.theme.text)
            painter.drawText(
                row.adjusted(12.0, 0.0, -(12.0 + meta_reserve), 0.0),
                Qt.AlignVCenter | Qt.AlignLeft,
                label_text,
            )

            if meta_text:
                painter.setFont(meta_font)
                painter.setPen(self.theme.alpha(self.theme.body_text, 175))
                painter.drawText(
                    row.adjusted(12.0, 0.0, -12.0, 0.0),
                    Qt.AlignVCenter | Qt.AlignRight,
                    meta_text,
                )


class TextPrompt(QWidget):
    """Minimal centered single-line text prompt matching :class:`QuickSelector`.

    Attributes
    ----------
    theme : ThemeColors
        Active overlay color palette.
    placeholder : str
        Prompt displayed while ``value`` is empty.
    on_submit : Callable[[str], str or None]
        Callback receiving the entered text and returning an error string if
        invalid or ``None`` on success.
    on_cancel : Callable[[], None]
        Callback invoked on ``Esc`` or outside click.
    value : str
        Current text typed by the user.
    error_text : str
        Validation error displayed below the input box when submission fails.
    """

    def __init__(
        self,
        parent: QWidget,
        theme,
        placeholder: str,
        on_submit: Callable[[str], str | None],
        on_cancel: Callable[[], None],
        initial_value: str = "",
    ):
        """Create, show, and focus a single-line prompt over ``parent``.

        Parameters
        ----------
        parent : QWidget
            Owning overlay widget.
        theme : ThemeColors
            Resolved overlay color palette.
        placeholder : str
            Placeholder prompt shown when the input is empty.
        on_submit : Callable[[str], str or None]
            Handler called on ``Enter``; returns an error message or ``None``.
        on_cancel : Callable[[], None]
            Handler called on ``Esc`` or outside click.
        initial_value : str, optional
            Pre-populated text value (for example when renaming a deck).
        """
        super().__init__(parent)
        self.theme = theme
        self.placeholder = placeholder
        self.on_submit = on_submit
        self.on_cancel = on_cancel
        self.value = initial_value
        self.error_text = ""

        self.setFocusPolicy(Qt.StrongFocus)
        self.setGeometry(parent.rect())
        self.show()
        self.setFocus(Qt.ShortcutFocusReason)

    def input_rect(self) -> QRectF:
        """Compute the centered input box rectangle.

        Returns
        -------
        QRectF
            Bounding rectangle for the single-line input field.
        """
        width = min(460.0, max(280.0, self.width() * 0.42))
        left = (self.width() - width) * 0.5
        top = (self.height() - INPUT_HEIGHT) * 0.5
        return QRectF(left, top, width, INPUT_HEIGHT)

    def keyPressEvent(self, event) -> None:
        """Handle text input, Backspace, Enter submission, and Esc cancel.

        Parameters
        ----------
        event : QKeyEvent
            Qt key press event.

        Returns
        -------
        None
        """
        key = event.key()
        modifiers = event.modifiers()

        if key == Qt.Key_Escape:
            self.on_cancel()
            return

        if key == Qt.Key_Backspace:
            if not self.value:
                self.on_cancel()
                return
            self.value = self.value[:-1]
            self.error_text = ""
            self.update()
            return

        if key in (Qt.Key_Return, Qt.Key_Enter):
            error = self.on_submit(self.value)
            if error:
                self.error_text = error
                self.update()
            return

        blocked = Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier
        text = event.text()
        if not text or not text.isprintable() or (modifiers & blocked):
            return

        self.value += text
        self.error_text = ""
        self.update()

    def mousePressEvent(self, event) -> None:
        """Dismiss the prompt when clicking outside the input box.

        Parameters
        ----------
        event : QMouseEvent
            Qt mouse press event.

        Returns
        -------
        None
        """
        if not self.input_rect().contains(event.position()):
            self.on_cancel()

    def paintEvent(self, event) -> None:
        """Paint the dimmed backdrop, accent-bordered input box, and optional error.

        Parameters
        ----------
        event : QPaintEvent
            Qt paint event.

        Returns
        -------
        None
        """
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.fillRect(self.rect(), QColor(0, 0, 0, 155))

        rect = self.input_rect()
        border = self.theme.error if self.error_text else self.theme.selected_border
        painter.setPen(QPen(border, 1.5))
        painter.setBrush(self.theme.alpha(self.theme.card, 250))
        painter.drawRoundedRect(rect, 10, 10)

        painter.setFont(QFont("Inter", 13, QFont.DemiBold))
        display_text = self.value or self.placeholder
        text_color = (
            self.theme.text
            if self.value
            else self.theme.alpha(self.theme.body_text, 150)
        )
        painter.setPen(text_color)
        painter.drawText(rect.adjusted(14, 0, -14, 0), Qt.AlignVCenter, display_text)

        if self.error_text:
            painter.setFont(QFont("Inter", 11, QFont.DemiBold))
            painter.setPen(self.theme.error)
            error_rect = QRectF(rect.left() + 6, rect.bottom() + 8, rect.width() - 12, 20)
            painter.drawText(error_rect, Qt.AlignVCenter | Qt.AlignLeft, self.error_text)
