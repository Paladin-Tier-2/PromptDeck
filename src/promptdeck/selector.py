"""Reusable Rofi-inspired centered popup selector for card management."""

from collections.abc import Callable
from dataclasses import dataclass

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QPainter, QPen
from PySide6.QtWidgets import QWidget


@dataclass(frozen=True)
class SelectorItem:
    """One filterable row shown in :class:`QuickSelector`."""

    item_id: str
    label: str
    meta: str = ""
    group: str = ""


INPUT_H = 42.0
ROW_H = 38.0
HEADER_H = 22.0
LIST_PAD = 5.0


class QuickSelector(QWidget):
    """Centered compact popup selector supporting instant filtering and keys."""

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
        """Return items matching the query, ranking prefix matches first."""
        needle = self.query.strip().casefold()
        if not needle:
            return list(self.items)

        prefix: list[SelectorItem] = []
        substring: list[SelectorItem] = []
        for item in self.items:
            label_cf = item.label.casefold()
            if label_cf.startswith(needle):
                prefix.append(item)
            elif (
                needle in label_cf
                or needle in item.meta.casefold()
                or needle in item.group.casefold()
            ):
                substring.append(item)
        return prefix + substring

    def _layout_rows(
        self, visible: list[SelectorItem]
    ) -> tuple[list[tuple[int, float, str | None]], float]:
        """Return (row_pos, y_offset, group_header) slots and inner list height."""
        slots: list[tuple[int, float, str | None]] = []
        y = 0.0
        prev_group: str | None = None
        for pos, item in enumerate(visible):
            header = None
            if item.group and item.group != prev_group:
                header = item.group
                y += HEADER_H
                prev_group = item.group
            slots.append((pos, y, header))
            y += ROW_H
        return slots, y

    def popup_rect(self) -> QRectF:
        """Compute a compact centered rectangle fitted to the visible rows."""
        label_font = QFont("Inter", 13, QFont.DemiBold)
        meta_font = QFont("Inter", 11)
        label_fm = QFontMetricsF(label_font)
        meta_fm = QFontMetricsF(meta_font)

        matches = self.filtered_items()
        widest = label_fm.horizontalAdvance(self.placeholder) + 40.0
        for item in matches:
            row_w = label_fm.horizontalAdvance(item.label) + 44.0
            if item.meta:
                row_w += meta_fm.horizontalAdvance(item.meta) + 28.0
            widest = max(widest, row_w)

        max_w = min(680.0, max(320.0, self.width() * 0.60))
        width = max(300.0, min(max_w, widest))

        list_h = 0.0
        if matches:
            _, visible, _ = self._visible_window(matches)
            _, inner_h = self._layout_rows(visible)
            list_h = inner_h + LIST_PAD * 2.0
        height = INPUT_H + (8.0 + list_h if list_h else 0.0)

        left = (self.width() - width) * 0.5
        top = (self.height() - height) * 0.5
        return QRectF(left, top, width, height)

    def keyPressEvent(self, event) -> None:
        key = event.key()
        mods = event.modifiers()
        ctrl = bool(mods & Qt.ControlModifier)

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

        if key in (Qt.Key_Down,) or (ctrl and key == Qt.Key_J):
            matches = self.filtered_items()
            if matches:
                self.selected_index = (self.selected_index + 1) % len(matches)
                self.update()
            return

        if key in (Qt.Key_Up,) or (ctrl and key == Qt.Key_K):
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

        blocked = Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier
        text = event.text()
        if not text or not text.isprintable() or (mods & blocked):
            return

        self.query += text
        self.selected_index = 0
        self.update()

    def _visible_window(self, matches: list[SelectorItem]) -> tuple[int, list[SelectorItem], int]:
        selected = self.selected_index % len(matches)
        if len(matches) <= self.max_rows:
            return 0, matches, selected
        start = max(0, min(selected - self.max_rows + 1, len(matches) - self.max_rows))
        return start, matches[start : start + self.max_rows], selected

    def mousePressEvent(self, event) -> None:
        popup = self.popup_rect()
        if not popup.contains(event.position()):
            self.on_cancel()
            return
        matches = self.filtered_items()
        list_top = popup.top() + INPUT_H + 8.0 + LIST_PAD
        rel_y = event.position().y() - list_top
        if rel_y >= 0.0 and matches:
            window_start, visible, _ = self._visible_window(matches)
            slots, _ = self._layout_rows(visible)
            for pos, row_y, _ in slots:
                if row_y <= rel_y < row_y + ROW_H:
                    self.selected_index = window_start + pos
                    self.on_select(visible[pos])
                    return
        super().mousePressEvent(event)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.fillRect(self.rect(), QColor(0, 0, 0, 155))

        popup = self.popup_rect()
        matches = self.filtered_items()
        no_match = bool(self.query) and not matches

        input_rect = QRectF(popup.left(), popup.top(), popup.width(), 42.0)
        border = self.theme.error if no_match else self.theme.alpha(self.theme.muted, 210)
        painter.setPen(QPen(border, 1.5 if no_match else 1.0))
        painter.setBrush(self.theme.alpha(self.theme.card, 250))
        painter.drawRoundedRect(input_rect, 10, 10)

        input_font = QFont("Inter", 13, QFont.DemiBold)
        painter.setFont(input_font)
        display_text = self.query or self.placeholder
        text_color = self.theme.text if self.query else self.theme.alpha(self.theme.body_text, 150)
        painter.setPen(text_color)
        painter.drawText(input_rect.adjusted(14, 0, -14, 0), Qt.AlignVCenter, display_text)

        if not matches:
            return

        window_start, visible, selected = self._visible_window(matches)
        slots, inner_h = self._layout_rows(visible)
        panel = QRectF(
            popup.left(),
            input_rect.bottom() + 8.0,
            popup.width(),
            inner_h + LIST_PAD * 2.0,
        )
        painter.setPen(QPen(self.theme.alpha(self.theme.muted, 190), 1))
        painter.setBrush(self.theme.alpha(self.theme.card, 248))
        painter.drawRoundedRect(panel, 10, 10)

        header_font = QFont("Inter", 9, QFont.DemiBold)
        label_font = QFont("Inter", 12, QFont.DemiBold)
        meta_font = QFont("Inter", 11)
        label_fm = QFontMetricsF(label_font)
        meta_fm = QFontMetricsF(meta_font)
        tint = self.theme.alpha(self.theme.accent, 68)

        for pos, row_y, header in slots:
            item = visible[pos]
            if header:
                painter.setFont(header_font)
                painter.setPen(self.theme.alpha(self.theme.body_text, 130))
                painter.drawText(
                    QRectF(
                        panel.left() + 17.0,
                        panel.top() + LIST_PAD + row_y - HEADER_H + 2.0,
                        panel.width() - 34.0,
                        HEADER_H - 4.0,
                    ),
                    Qt.AlignBottom | Qt.AlignLeft,
                    header.upper(),
                )

            row = QRectF(
                panel.left() + LIST_PAD,
                panel.top() + LIST_PAD + row_y,
                panel.width() - LIST_PAD * 2.0,
                ROW_H,
            )
            # Stroke-accent framing with 1px transparent base border prevents row jitter.
            if window_start + pos == selected:
                painter.setPen(QPen(self.theme.selected_border, 1))
                painter.setBrush(tint)
            else:
                painter.setPen(QPen(Qt.transparent, 1))
                painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(row, 7, 7)

            meta_text = meta_fm.elidedText(item.meta, Qt.ElideRight, int(row.width() * 0.48)) if item.meta else ""
            meta_reserve = (meta_fm.horizontalAdvance(meta_text) + 20.0) if meta_text else 0.0
            label_avail = max(40.0, row.width() - 24.0 - meta_reserve)
            label_text = label_fm.elidedText(item.label, Qt.ElideRight, int(label_avail))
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
