"""Read-only centered keyboard shortcut cheat sheet for PromptDeck."""

from collections.abc import Callable
from dataclasses import dataclass

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import QWidget

KEYBINDING_GROUPS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    (
        "Navigation",
        (
            ("Select card", "1–9 / 0"),
            ("Navigate", "↑ ↓ ← →"),
            ("Jump to card", "A–Z"),
            ("Copy", "Enter"),
            ("Switch deck", "Tab / ⇧+Tab"),
            ("Find deck", "/"),
            ("Shortcuts", "Ctr+K"),
            ("Close", "Esc"),
        ),
    ),
    (
        "Card management",
        (
            ("Edit", "Ctr+E"),
            ("New", "Ctr+N"),
            ("New deck", "Ctr+T"),
            ("Rename deck", "F2"),
            ("Open TOML", "Ctr+O"),
            ("From clipboard", "Ctr+⇧+N"),
            ("Archive", "Ctr+D"),
            ("Restore", "Ctr+R"),
            ("Move", "Ctr+M"),
            ("Swap card", "Alt+↑ ↓ ← →"),
            ("Swap deck", "Alt+⇧+←/→"),
            ("Undo", "Ctr+Z"),
        ),
    ),
    (
        "Editing",
        (
            ("Save", "Ctr+S"),
            ("Preview", "Ctr+P"),
            ("Delete line", "Ctr+⇧+K"),
            ("Move line", "Alt+↑/↓"),
            ("Duplicate line", "Alt+⇧+↑/↓"),
            ("Insert below", "Ctr+Enter"),
            ("Insert above", "Ctr+⇧+Enter"),
        ),
    ),
    (
        "Text manipulation",
        (
            ("Jump word", "Alt+←/→"),
            ("Select word", "Alt+⇧+←/→"),
            ("Delete word", "Alt+⌫ / Del"),
            ("Bold", "Ctr+B"),
            ("Italic", "Ctr+I"),
            ("Indent", "Tab"),
            ("Unindent", "⇧+Tab"),
        ),
    ),
)


@dataclass(frozen=True)
class CheatSheetLayout:
    """Computed geometry and typography for :class:`KeybindingsOverlay`.

    Attributes
    ----------
    panel : QRectF
        Centered bounding box of the black cheat-sheet popup.
    column_width : float
        Width of each of the two shortcut columns in pixels.
    column_gap : float
        Horizontal gutter between the left and right columns in pixels.
    padding_x : float
        Horizontal inner padding on both sides of the panel in pixels.
    padding_y : float
        Vertical inner padding at top and bottom of the panel in pixels.
    group_gap : float
        Vertical separation between the top and bottom group rows in pixels.
    header_height : float
        Vertical height reserved for each group heading in pixels.
    row_height : float
        Vertical height of each shortcut row in pixels.
    header_font : QFont
        Semibold accent font for section headings.
    action_font : QFont
        Regular-weight font for left-aligned action descriptions.
    key_font : QFont
        Slightly smaller font for right-aligned shortcut chords.
    """

    panel: QRectF
    column_width: float
    column_gap: float
    padding_x: float
    padding_y: float
    group_gap: float
    header_height: float
    row_height: float
    header_font: QFont
    action_font: QFont
    key_font: QFont


class KeybindingsOverlay(QWidget):
    """Centered read-only two-column keyboard shortcut cheat sheet.

    Attributes
    ----------
    theme : ThemeColors
        Active overlay color palette.
    on_close : Callable[[], None]
        Callback invoked when the user toggles ``Ctrl+K``, presses ``Esc``,
        or clicks outside the popup.
    """

    def __init__(self, parent: QWidget, theme, on_close: Callable[[], None]):
        """Create, show, and focus the shortcut reference over ``parent``.

        Parameters
        ----------
        parent : QWidget
            Owning overlay widget supplying the full viewport bounds.
        theme : ThemeColors
            Resolved overlay color palette.
        on_close : Callable[[], None]
            Handler called to close the cheat sheet.
        """
        super().__init__(parent)
        self.theme = theme
        self.on_close = on_close

        self.setFocusPolicy(Qt.StrongFocus)
        self.setGeometry(parent.rect())
        self.show()
        self.setFocus(Qt.ShortcutFocusReason)

    def _compute_layout(self) -> CheatSheetLayout:
        """Fit all four shortcut groups on screen at the largest crisp size.

        Returns
        -------
        CheatSheetLayout
            Resolved panel geometry, column metrics, and scaled fonts.
        """
        margin_x = max(24.0, self.width() * 0.05)
        margin_y = max(24.0, self.height() * 0.06)
        available_width = max(480.0, min(1240.0, self.width() - margin_x * 2.0))
        available_height = max(360.0, self.height() - margin_y * 2.0)
        top_rows = max(len(KEYBINDING_GROUPS[0][1]), len(KEYBINDING_GROUPS[1][1]))
        bottom_rows = max(len(KEYBINDING_GROUPS[2][1]), len(KEYBINDING_GROUPS[3][1]))
        total_rows = top_rows + bottom_rows

        # Pick the largest crisp font size that fits all 2x2 groups without scrolling.
        base_point_size = min(18, max(10, int(available_height / 34.0)))
        while base_point_size > 10:
            action_metrics = QFontMetrics(QFont("Inter", base_point_size, QFont.Normal))
            header_metrics = QFontMetrics(QFont("Inter", base_point_size + 1, QFont.DemiBold))
            row_height = action_metrics.height() * 1.72
            header_height = header_metrics.height() * 1.65
            padding_y = max(20.0, base_point_size * 1.7)
            group_gap = max(18.0, base_point_size * 1.5)
            required_height = padding_y * 2.0 + 2.0 * header_height + total_rows * row_height + group_gap
            if required_height <= available_height:
                break
            base_point_size -= 1

        action_font = QFont("Inter", base_point_size, QFont.Normal)
        key_font = QFont("Inter", max(10, base_point_size - 1), QFont.Normal)
        header_font = QFont("Inter", base_point_size + 1, QFont.DemiBold)
        action_metrics = QFontMetrics(action_font)
        key_metrics = QFontMetrics(key_font)
        header_metrics = QFontMetrics(header_font)

        row_height = action_metrics.height() * 1.72
        header_height = header_metrics.height() * 1.65
        padding_y = max(20.0, base_point_size * 1.7)
        padding_x = max(28.0, base_point_size * 2.1)
        group_gap = max(18.0, base_point_size * 1.5)
        column_gap = max(32.0, base_point_size * 2.5)
        height = padding_y * 2.0 + 2.0 * header_height + total_rows * row_height + group_gap

        min_column_width = 0.0
        for title, rows in KEYBINDING_GROUPS:
            min_column_width = max(min_column_width, header_metrics.horizontalAdvance(title))
            for action, keys in rows:
                pair_width = (
                    action_metrics.horizontalAdvance(action)
                    + 32.0
                    + key_metrics.horizontalAdvance(keys)
                )
                min_column_width = max(min_column_width, pair_width)

        natural_width = padding_x * 2.0 + column_gap + 2.0 * min_column_width
        width = min(available_width, max(natural_width, min(available_width, height * 1.62)))
        column_width = (width - padding_x * 2.0 - column_gap) * 0.5

        panel = QRectF(
            (self.width() - width) * 0.5,
            (self.height() - height) * 0.5,
            width,
            height,
        )

        return CheatSheetLayout(
            panel=panel,
            column_width=column_width,
            column_gap=column_gap,
            padding_x=padding_x,
            padding_y=padding_y,
            group_gap=group_gap,
            header_height=header_height,
            row_height=row_height,
            header_font=header_font,
            action_font=action_font,
            key_font=key_font,
        )

    def panel_rect(self) -> QRectF:
        """Return the centered bounding box of the cheat-sheet panel.

        Returns
        -------
        QRectF
            Panel rectangle in widget coordinates.
        """
        return self._compute_layout().panel

    def keyPressEvent(self, event) -> None:
        """Close the cheat sheet on ``Esc`` or ``Ctrl+K`` and ignore other keys.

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
        if key == Qt.Key_Escape or ((modifiers & Qt.ControlModifier) and key == Qt.Key_K):
            self.on_close()
            return

    def mousePressEvent(self, event) -> None:
        """Dismiss the cheat sheet when the user clicks outside its panel.

        Parameters
        ----------
        event : QMouseEvent
            Qt mouse press event.

        Returns
        -------
        None
        """
        if not self.panel_rect().contains(event.position()):
            self.on_close()

    def paintEvent(self, event) -> None:
        """Paint the dimmed backdrop, opaque black card, and 2x2 shortcut grid.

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

        layout = self._compute_layout()
        panel = layout.panel

        painter.setPen(QPen(self.theme.selected_border, 1.5))
        painter.setBrush(QColor(0, 0, 0, 255))
        painter.drawRoundedRect(panel, 14, 14)

        key_color = self.theme.alpha(self.theme.body_text, 205)
        top_rows = max(len(KEYBINDING_GROUPS[0][1]), len(KEYBINDING_GROUPS[1][1]))
        top_block_height = layout.header_height + top_rows * layout.row_height

        for group_index, (title, rows) in enumerate(KEYBINDING_GROUPS):
            column = group_index % 2
            row_group = group_index // 2
            left = panel.left() + layout.padding_x + column * (layout.column_width + layout.column_gap)
            top = panel.top() + layout.padding_y + row_group * (top_block_height + layout.group_gap)

            painter.setFont(layout.header_font)
            painter.setPen(self.theme.selected_border)
            painter.drawText(
                QRectF(left, top, layout.column_width, layout.header_height),
                Qt.AlignVCenter | Qt.AlignLeft,
                title,
            )

            row_y = top + layout.header_height
            for action, keys in rows:
                row_rect = QRectF(left, row_y, layout.column_width, layout.row_height)
                painter.setFont(layout.action_font)
                painter.setPen(self.theme.text)
                painter.drawText(row_rect, Qt.AlignVCenter | Qt.AlignLeft, action)

                painter.setFont(layout.key_font)
                painter.setPen(key_color)
                painter.drawText(row_rect, Qt.AlignVCenter | Qt.AlignRight, keys)
                row_y += layout.row_height
