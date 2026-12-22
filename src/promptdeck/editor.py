"""Minimal opaque expanded-card editor with Markdown highlighting and preview."""

import re
from collections.abc import Callable

from PySide6.QtCore import QEvent, QRectF, QTimer, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QPainter,
    QPalette,
    QPen,
    QSyntaxHighlighter,
    QTextBlockFormat,
    QTextCharFormat,
    QTextCursor,
)
from PySide6.QtWidgets import QLineEdit, QPlainTextEdit, QWidget

from .rich_text import RichTextCache, RichTextPalette

_INDENT_UNIT = "  "
_HEADING_RE = re.compile(r"^ {0,3}#{1,6}\s+.*$")
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_QUOTE_RE = re.compile(r"^ {0,3}(?:>\s?)+")
_LIST_RE = re.compile(r"^(\s*(?:[-*+]|\d+[.)])\s+)")
_LIST_ITEM_PARTS_RE = re.compile(r"^(?P<indent>[ \t]*)(?P<marker>[-*+]|\d+[.)])(?P<sep>[ \t]+)(?P<rest>.*)$")
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_BOLD_RE = re.compile(r"\*\*[^*\n]+\*\*|__[^_\n]+__")
_ITALIC_RE = re.compile(r"(?<!\*)\*[^*\n]+\*(?!\*)|(?<!_)_[^_\n]+_(?!_)")
_STRIKE_RE = re.compile(r"~~[^~\n]+~~")
_LINK_RE = re.compile(r"\[[^\]]+\]\([^)\s]+\)")


class _MarkdownSourceHighlighter(QSyntaxHighlighter):
    """Lightweight line-based highlighter that never alters caret geometry."""

    def __init__(self, document, theme):
        super().__init__(document)
        pal = RichTextPalette.from_theme(theme, selected=False)

        self.heading_fmt = QTextCharFormat()
        self.heading_fmt.setFontWeight(QFont.DemiBold)
        self.heading_fmt.setForeground(pal.heading)

        self.marker_fmt = QTextCharFormat()
        self.marker_fmt.setForeground(pal.syntax["keyword"])

        self.quote_fmt = QTextCharFormat()
        self.quote_fmt.setForeground(pal.syntax["comment"])

        self.code_block_fmt = QTextCharFormat()
        self.code_block_fmt.setForeground(pal.syntax["comment"])
        self.code_block_fmt.setBackground(pal.code_bg)

        self.inline_code_fmt = QTextCharFormat()
        self.inline_code_fmt.setForeground(pal.inline_code_fg)
        self.inline_code_fmt.setBackground(pal.inline_code_bg)

        self.bold_fmt = QTextCharFormat()
        self.bold_fmt.setFontWeight(QFont.DemiBold)

        self.italic_fmt = QTextCharFormat()
        self.italic_fmt.setFontItalic(True)

        self.strike_fmt = QTextCharFormat()
        self.strike_fmt.setFontStrikeOut(True)

        self.link_fmt = QTextCharFormat()
        self.link_fmt.setForeground(pal.link_fg)

    def highlightBlock(self, text: str) -> None:
        in_fence = self.previousBlockState() == 1
        fence_match = _FENCE_RE.match(text)
        if fence_match:
            self.setFormat(0, len(text), self.code_block_fmt)
            self.setCurrentBlockState(0 if in_fence else 1)
            return

        if in_fence:
            self.setFormat(0, len(text), self.code_block_fmt)
            self.setCurrentBlockState(1)
            return

        self.setCurrentBlockState(0)

        if _HEADING_RE.match(text):
            self.setFormat(0, len(text), self.heading_fmt)
            return

        quote_match = _QUOTE_RE.match(text)
        if quote_match:
            self.setFormat(0, quote_match.end(), self.quote_fmt)

        list_match = _LIST_RE.match(text)
        if list_match:
            self.setFormat(0, list_match.end(), self.marker_fmt)

        for pattern, fmt in (
            (_LINK_RE, self.link_fmt),
            (_BOLD_RE, self.bold_fmt),
            (_ITALIC_RE, self.italic_fmt),
            (_STRIKE_RE, self.strike_fmt),
            (_INLINE_CODE_RE, self.inline_code_fmt),
        ):
            for match in pattern.finditer(text):
                self.setFormat(match.start(), match.end() - match.start(), fmt)


class _MarkdownPlainTextEdit(QPlainTextEdit):
    """Native QPlainTextEdit plus code-editor line ops and accent caret."""

    def __init__(self, parent: QWidget, caret_color: QColor):
        super().__init__(parent)
        self._caret_color = QColor(caret_color)
        self._caret_color.setAlpha(255)
        self._caret_visible = True
        self._blink_timer = QTimer(self)
        self._blink_timer.setInterval(530)
        self._blink_timer.timeout.connect(self._toggle_caret)

        self.setTabChangesFocus(False)
        self.setLineWrapMode(QPlainTextEdit.WidgetWidth)
        self.setUndoRedoEnabled(True)
        # Hide Qt's monochrome caret and paint a prominent accent caret in paintEvent.
        self.setCursorWidth(0)
        self.setCenterOnScroll(False)
        self.cursorPositionChanged.connect(self._reset_caret_blink)

    def _toggle_caret(self) -> None:
        self._caret_visible = not self._caret_visible
        self.viewport().update()

    def _reset_caret_blink(self) -> None:
        self._caret_visible = True
        if self.hasFocus():
            self._blink_timer.start()
        self.viewport().update()

    def focusInEvent(self, event) -> None:
        self._caret_visible = True
        self._blink_timer.start()
        super().focusInEvent(event)
        self.viewport().update()

    def focusOutEvent(self, event) -> None:
        self._blink_timer.stop()
        self._caret_visible = False
        super().focusOutEvent(event)
        self.viewport().update()

    def hideEvent(self, event) -> None:
        self._blink_timer.stop()
        super().hideEvent(event)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if not self.hasFocus() or not self._caret_visible or self.isReadOnly():
            return
        rect = self.cursorRect()
        painter = QPainter(self.viewport())
        painter.fillRect(rect.x(), rect.y() + 1, 3, max(8, rect.height() - 2), self._caret_color)

    def _selected_block_range(self, cursor: QTextCursor) -> tuple[int, int]:
        doc = self.document()
        start_pos = cursor.selectionStart()
        end_pos = cursor.selectionEnd()
        start_block = doc.findBlock(start_pos).blockNumber()
        end_block = doc.findBlock(end_pos).blockNumber()
        if cursor.hasSelection() and end_block > start_block:
            if end_pos == doc.findBlockByNumber(end_block).position():
                end_block -= 1
        return start_block, end_block

    def _indent_selection(self, dedent: bool) -> None:
        doc = self.document()
        cursor = self.textCursor()
        if not cursor.hasSelection() and not dedent:
            cursor.insertText(_INDENT_UNIT)
            self.setTextCursor(cursor)
            return

        start_b, end_b = self._selected_block_range(cursor)
        edit = QTextCursor(doc)
        edit.beginEditBlock()
        for bnum in range(start_b, end_b + 1):
            block = doc.findBlockByNumber(bnum)
            if not block.isValid():
                continue
            edit.setPosition(block.position())
            if dedent:
                text = block.text()
                if text.startswith("\t"):
                    remove = 1
                else:
                    remove = min(len(_INDENT_UNIT), len(text) - len(text.lstrip(" ")))
                if remove:
                    edit.movePosition(QTextCursor.Right, QTextCursor.KeepAnchor, remove)
                    edit.removeSelectedText()
            else:
                edit.insertText(_INDENT_UNIT)
        edit.endEditBlock()

    def _delete_current_line(self) -> None:
        doc = self.document()
        cursor = self.textCursor()
        start_b, end_b = self._selected_block_range(cursor)
        col = cursor.positionInBlock()
        first = doc.findBlockByNumber(start_b)
        last = doc.findBlockByNumber(end_b)
        last_num = doc.blockCount() - 1

        edit = QTextCursor(doc)
        edit.beginEditBlock()
        if end_b < last_num:
            edit.setPosition(first.position())
            edit.setPosition(doc.findBlockByNumber(end_b + 1).position(), QTextCursor.KeepAnchor)
            edit.removeSelectedText()
            target_block = doc.findBlockByNumber(min(start_b, doc.blockCount() - 1))
            edit.setPosition(target_block.position() + min(col, max(0, target_block.length() - 1)))
        elif start_b > 0:
            prev_block = doc.findBlockByNumber(start_b - 1)
            edit.setPosition(prev_block.position() + prev_block.length() - 1)
            edit.setPosition(last.position() + last.length() - 1, QTextCursor.KeepAnchor)
            edit.removeSelectedText()
        else:
            edit.setPosition(first.position())
            edit.setPosition(last.position() + last.length() - 1, QTextCursor.KeepAnchor)
            edit.removeSelectedText()
        edit.endEditBlock()
        self.setTextCursor(edit)

    def _move_lines(self, delta: int) -> None:
        doc = self.document()
        cursor = self.textCursor()
        start_b, end_b = self._selected_block_range(cursor)
        last_num = doc.blockCount() - 1
        if (delta < 0 and start_b == 0) or (delta > 0 and end_b >= last_num):
            return

        anchor_block = doc.findBlock(cursor.anchor()).blockNumber()
        anchor_col = cursor.anchor() - doc.findBlockByNumber(anchor_block).position()
        pos_block = doc.findBlock(cursor.position()).blockNumber()
        pos_col = cursor.position() - doc.findBlockByNumber(pos_block).position()

        lines = [doc.findBlockByNumber(i).text() for i in range(start_b, end_b + 1)]
        edit = QTextCursor(doc)
        edit.beginEditBlock()
        if delta < 0:
            neighbor = doc.findBlockByNumber(start_b - 1)
            neighbor_text = neighbor.text()
            end_block = doc.findBlockByNumber(end_b)
            edit.setPosition(neighbor.position())
            edit.setPosition(end_block.position() + end_block.length() - 1, QTextCursor.KeepAnchor)
            edit.insertText("\n".join([*lines, neighbor_text]))
        else:
            neighbor = doc.findBlockByNumber(end_b + 1)
            neighbor_text = neighbor.text()
            start_block = doc.findBlockByNumber(start_b)
            edit.setPosition(start_block.position())
            edit.setPosition(neighbor.position() + neighbor.length() - 1, QTextCursor.KeepAnchor)
            edit.insertText("\n".join([neighbor_text, *lines]))
        edit.endEditBlock()

        new_anchor = doc.findBlockByNumber(anchor_block + delta).position() + anchor_col
        new_pos = doc.findBlockByNumber(pos_block + delta).position() + pos_col
        restored = self.textCursor()
        restored.setPosition(new_anchor)
        restored.setPosition(new_pos, QTextCursor.KeepAnchor)
        self.setTextCursor(restored)
        self.ensureCursorVisible()

    def _delete_word(self, forward: bool) -> None:
        cursor = self.textCursor()
        if not cursor.hasSelection():
            move_op = QTextCursor.NextWord if forward else QTextCursor.PreviousWord
            cursor.movePosition(move_op, QTextCursor.KeepAnchor)
        cursor.removeSelectedText()
        self.setTextCursor(cursor)
        self.ensureCursorVisible()

    def _duplicate_lines(self, down: bool) -> None:
        doc = self.document()
        cursor = self.textCursor()
        start_b, end_b = self._selected_block_range(cursor)
        anchor_block = doc.findBlock(cursor.anchor()).blockNumber()
        anchor_col = cursor.anchor() - doc.findBlockByNumber(anchor_block).position()
        pos_block = doc.findBlock(cursor.position()).blockNumber()
        pos_col = cursor.position() - doc.findBlockByNumber(pos_block).position()

        lines = [doc.findBlockByNumber(i).text() for i in range(start_b, end_b + 1)]
        shift_b = len(lines) if down else 0
        first = doc.findBlockByNumber(start_b)
        last = doc.findBlockByNumber(end_b)

        edit = QTextCursor(doc)
        edit.beginEditBlock()
        edit.setPosition(first.position())
        edit.setPosition(last.position() + last.length() - 1, QTextCursor.KeepAnchor)
        edit.insertText("\n".join([*lines, *lines]))
        edit.endEditBlock()

        restored = self.textCursor()
        restored.setPosition(doc.findBlockByNumber(anchor_block + shift_b).position() + anchor_col)
        restored.setPosition(doc.findBlockByNumber(pos_block + shift_b).position() + pos_col, QTextCursor.KeepAnchor)
        self.setTextCursor(restored)
        self.ensureCursorVisible()

    def _insert_blank_line(self, above: bool) -> None:
        cursor = self.textCursor()
        block = cursor.block()
        text = block.text()
        indent = text[: len(text) - len(text.lstrip(" \t"))]

        edit = QTextCursor(self.document())
        edit.beginEditBlock()
        if above:
            edit.setPosition(block.position())
            edit.insertText(indent + "\n")
            edit.setPosition(block.position() + len(indent))
        else:
            edit.setPosition(block.position() + block.length() - 1)
            edit.insertText("\n" + indent)
        edit.endEditBlock()
        self.setTextCursor(edit)
        self.ensureCursorVisible()

    def _smart_home(self, select: bool) -> None:
        cursor = self.textCursor()
        block = cursor.block()
        text = block.text()
        first_non_ws = len(text) - len(text.lstrip(" \t"))
        col = cursor.positionInBlock()
        target_col = 0 if col == first_non_ws else first_non_ws
        mode = QTextCursor.KeepAnchor if select else QTextCursor.MoveAnchor
        cursor.setPosition(block.position() + target_col, mode)
        self.setTextCursor(cursor)
        self.ensureCursorVisible()

    def _toggle_wrap(self, marker: str) -> None:
        cursor = self.textCursor()
        mlen = len(marker)
        if not cursor.hasSelection():
            cursor.insertText(marker + marker)
            cursor.movePosition(QTextCursor.Left, QTextCursor.MoveAnchor, mlen)
            self.setTextCursor(cursor)
            return

        start = cursor.selectionStart()
        end = cursor.selectionEnd()
        selected = cursor.selectedText()
        doc = self.document()
        if selected.startswith(marker) and selected.endswith(marker) and len(selected) >= mlen * 2:
            inner = selected[mlen:-mlen]
            cursor.insertText(inner)
            cursor.setPosition(start)
            cursor.setPosition(start + len(inner), QTextCursor.KeepAnchor)
            self.setTextCursor(cursor)
            return

        # Unwrap when markers sit immediately outside the selection.
        if start >= mlen and end + mlen <= doc.characterCount() - 1:
            outer = QTextCursor(doc)
            outer.setPosition(start - mlen)
            outer.setPosition(end + mlen, QTextCursor.KeepAnchor)
            outer_text = outer.selectedText()
            if outer_text.startswith(marker) and outer_text.endswith(marker):
                outer.insertText(selected)
                outer.setPosition(start - mlen)
                outer.setPosition(end - mlen, QTextCursor.KeepAnchor)
                self.setTextCursor(outer)
                return

        cursor.insertText(f"{marker}{selected}{marker}")
        cursor.setPosition(start + mlen)
        cursor.setPosition(end + mlen, QTextCursor.KeepAnchor)
        self.setTextCursor(cursor)

    def _insert_smart_newline(self) -> bool:
        cursor = self.textCursor()
        if cursor.hasSelection():
            return False
        block = cursor.block()
        text = block.text()
        col = cursor.positionInBlock()

        item_match = _LIST_ITEM_PARTS_RE.match(text)
        if item_match and col >= len(item_match.group("indent")) + len(item_match.group("marker")):
            indent = item_match.group("indent")
            marker = item_match.group("marker")
            sep = item_match.group("sep")
            rest = item_match.group("rest")
            if not rest.strip():
                edit = QTextCursor(self.document())
                edit.setPosition(block.position())
                edit.setPosition(block.position() + len(text), QTextCursor.KeepAnchor)
                edit.removeSelectedText()
                self.setTextCursor(edit)
                return True
            if marker[0].isdigit():
                next_marker = f"{int(marker[:-1]) + 1}{marker[-1]}"
            else:
                next_marker = marker
            cursor.insertText(f"\n{indent}{next_marker}{sep}")
            self.setTextCursor(cursor)
            self.ensureCursorVisible()
            return True

        prefix = text[:col]
        indent = prefix[: len(prefix) - len(prefix.lstrip(" \t"))]
        if not indent:
            return False
        cursor.insertText("\n" + indent)
        self.setTextCursor(cursor)
        self.ensureCursorVisible()
        return True

    def keyPressEvent(self, event) -> None:
        key = event.key()
        mods = event.modifiers()
        ctrl = bool(mods & Qt.ControlModifier)
        shift = bool(mods & Qt.ShiftModifier)
        alt = bool(mods & Qt.AltModifier)

        if key == Qt.Key_Backtab or (key == Qt.Key_Tab and shift and not ctrl and not alt):
            self._indent_selection(dedent=True)
            return
        if key == Qt.Key_Tab and not ctrl and not alt:
            self._indent_selection(dedent=False)
            return
        if ctrl and shift and not alt and key == Qt.Key_K:
            self._delete_current_line()
            return
        if ctrl and not alt and not shift and key in (Qt.Key_B, Qt.Key_I):
            self._toggle_wrap("**" if key == Qt.Key_B else "*")
            return
        if alt and not ctrl and not shift and key in (Qt.Key_Backspace, Qt.Key_Delete):
            self._delete_word(forward=(key == Qt.Key_Delete))
            return
        if alt and not ctrl and key in (Qt.Key_Left, Qt.Key_Right):
            move_op = QTextCursor.WordLeft if key == Qt.Key_Left else QTextCursor.WordRight
            mode = QTextCursor.KeepAnchor if shift else QTextCursor.MoveAnchor
            cursor = self.textCursor()
            cursor.movePosition(move_op, mode)
            self.setTextCursor(cursor)
            self.ensureCursorVisible()
            return
        if alt and not ctrl and shift and key in (Qt.Key_Up, Qt.Key_Down):
            self._duplicate_lines(down=(key == Qt.Key_Down))
            return
        if alt and not ctrl and not shift and key == Qt.Key_Up:
            self._move_lines(-1)
            return
        if alt and not ctrl and not shift and key == Qt.Key_Down:
            self._move_lines(1)
            return
        if key == Qt.Key_Home and not ctrl and not alt:
            self._smart_home(select=shift)
            return
        if key in (Qt.Key_Return, Qt.Key_Enter) and ctrl and not alt:
            self._insert_blank_line(above=shift)
            return
        if key in (Qt.Key_Return, Qt.Key_Enter) and not ctrl and not alt and not shift:
            if self._insert_smart_newline():
                return

        super().keyPressEvent(event)


class _MarkdownPreview(QWidget):
    """Scrollable preview surface backed by the card Markdown renderer."""

    def __init__(self, rich_text: RichTextCache, theme, body_font: QFont, parent: QWidget):
        super().__init__(parent)
        self.rich_text = rich_text
        self.theme = theme
        self.body_font = body_font
        self.source = ""
        self.scroll_y = 0.0
        self.content_height = 0.0
        self.setFocusPolicy(Qt.StrongFocus)

    def set_source(self, source: str, scroll_fraction: float = 0.0) -> None:
        self.source = source
        doc, _ = self.rich_text.get_document(source, self.body_font, self.theme, False, max(1.0, float(self.width())))
        self.content_height = doc.size().height()
        max_scroll = max(0.0, self.content_height - self.height())
        self.scroll_y = max(0.0, min(max_scroll, max_scroll * scroll_fraction))
        self.update()

    def scroll_by(self, delta: float) -> None:
        max_scroll = max(0.0, self.content_height - self.height())
        self.scroll_y = max(0.0, min(max_scroll, self.scroll_y + delta))
        self.update()

    def wheelEvent(self, event) -> None:
        self.scroll_by(-event.angleDelta().y() * 0.6)
        event.accept()

    def keyPressEvent(self, event) -> None:
        key = event.key()
        if key in (Qt.Key_Down, Qt.Key_J):
            self.scroll_by(42.0)
            return
        if key in (Qt.Key_Up, Qt.Key_K):
            self.scroll_by(-42.0)
            return
        if key == Qt.Key_PageDown:
            self.scroll_by(max(80.0, self.height() * 0.85))
            return
        if key == Qt.Key_PageUp:
            self.scroll_by(-max(80.0, self.height() * 0.85))
            return
        if key == Qt.Key_Home:
            self.scroll_y = 0.0
            self.update()
            return
        if key == Qt.Key_End:
            self.scroll_y = max(0.0, self.content_height - self.height())
            self.update()
            return
        super().keyPressEvent(event)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.fillRect(self.rect(), self.theme.alpha(self.theme.card, 255))
        self.content_height = self.rich_text.draw_body(
            painter,
            self.source,
            QRectF(0.0, 0.0, float(self.width()), float(self.height())),
            self.body_font,
            self.theme,
            selected=False,
            scroll_y=self.scroll_y,
            show_ellipsis=False,
        )


class CardEditorOverlay(QWidget):
    """Opaque expanded-card overlay for editing or creating a prompt card."""

    def __init__(
        self,
        parent: QWidget,
        theme,
        rich_text: RichTextCache,
        on_save: Callable[[str, str, str], str | None],
        on_cancel: Callable[[], None],
        title: str = "",
        key: str = "",
        body: str = "",
        focus_title: bool = False,
        body_size: int = 16,
    ):
        super().__init__(parent)
        self.theme = theme
        self.rich_text = rich_text
        self.on_save = on_save
        self.on_cancel = on_cancel
        self.preview_mode = False
        self.error_text = ""
        self._confirm_discard = False
        self._focused_field = "title" if focus_title else "body"
        self._initial_state = (title, key, body.rstrip("\n"))
        self._saved_cursor: tuple[int, int] = (0, 0)
        self._saved_scroll_y = 0

        self.card_bg = QColor(self.theme.card)
        self.card_bg.setAlpha(255)
        self._accent_line = QColor(self.theme.selected_border)
        self._accent_line.setAlpha(255)
        self.setFocusPolicy(Qt.StrongFocus)

        clamped_body_size = max(16, min(20, int(body_size)))
        self.body_font = QFont("Inter", clamped_body_size)
        self.title_font = QFont("Inter", round(clamped_body_size * 1.40), QFont.DemiBold)
        self.key_font = QFont("Inter", max(12, round(clamped_body_size * 0.78)), QFont.Bold)

        card_hex = self.card_bg.name()
        text_hex = self.theme.text.name()
        body_hex = self.theme.body_text.name()
        muted_opaque = QColor(self.theme.muted)
        muted_opaque.setAlpha(255)
        muted_hex = muted_opaque.name()
        sel_bg_hex = self.theme.accent.name()
        sel_fg_hex = self.theme.selected_text.name()
        placeholder_color = self.theme.alpha(self.theme.text, 180)

        self.title_edit = QLineEdit(self)
        self.title_edit.setFont(self.title_font)
        self.title_edit.setText(title)
        self.title_edit.setPlaceholderText("Title")
        self.title_edit.setFrame(False)
        self.title_edit.setStyleSheet(
            f"QLineEdit {{ background: {card_hex}; color: {text_hex}; "
            f"border: 0px; padding: 2px 0px; "
            f"selection-background-color: {sel_bg_hex}; selection-color: {sel_fg_hex}; }}"
        )

        self.key_edit = QLineEdit(self)
        self.key_edit.setFont(self.key_font)
        self.key_edit.setMaxLength(1)
        self.key_edit.setAlignment(Qt.AlignCenter)
        self.key_edit.setText(key)
        self.key_edit.setPlaceholderText("–")
        self.key_edit.setFrame(False)
        key_pal = self.key_edit.palette()
        key_pal.setColor(QPalette.PlaceholderText, self.theme.alpha(self.theme.text, 175))
        self.key_edit.setPalette(key_pal)
        self._update_key_badge_style()

        self.body_edit = _MarkdownPlainTextEdit(self, self._accent_line)
        self.body_edit.setFont(self.body_font)
        self.body_edit.setPlainText(body.rstrip("\n"))
        self.body_edit.setPlaceholderText("...")
        self.body_edit.setFrameShape(QPlainTextEdit.NoFrame)
        self.body_edit.setViewportMargins(4, 4, 12, 4)
        self.body_edit.document().setDocumentMargin(2.0)
        self._apply_line_spacing()
        self.body_edit.document().clearUndoRedoStacks()

        body_pal = self.body_edit.palette()
        body_pal.setColor(QPalette.Base, self.card_bg)
        body_pal.setColor(QPalette.Text, self.theme.body_text)
        body_pal.setColor(QPalette.Highlight, self.theme.accent)
        body_pal.setColor(QPalette.HighlightedText, self.theme.selected_text)
        body_pal.setColor(QPalette.PlaceholderText, placeholder_color)
        self.body_edit.setPalette(body_pal)
        self.body_edit.setStyleSheet(
            f"QPlainTextEdit {{ background: {card_hex}; color: {body_hex}; "
            f"border: 0px; padding: 0px; "
            f"selection-background-color: {sel_bg_hex}; selection-color: {sel_fg_hex}; }}"
            f"QScrollBar:vertical {{ background: {card_hex}; width: 6px; margin: 0px; }}"
            f"QScrollBar::handle:vertical {{ background: {muted_hex}; "
            f"border-radius: 3px; min-height: 28px; }}"
            f"QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0px; }}"
            f"QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: {card_hex}; }}"
        )
        self.body_edit.viewport().setAutoFillBackground(True)

        self._highlighter = _MarkdownSourceHighlighter(self.body_edit.document(), theme)

        title_pal = self.title_edit.palette()
        title_pal.setColor(QPalette.PlaceholderText, placeholder_color)
        self.title_edit.setPalette(title_pal)

        self.preview_widget = _MarkdownPreview(rich_text, theme, self.body_font, self)
        self.preview_widget.hide()

        self.setTabOrder(self.title_edit, self.key_edit)
        self.setTabOrder(self.key_edit, self.body_edit)

        self.title_edit.textChanged.connect(self._clear_transient_message)
        self.key_edit.textChanged.connect(self._on_key_changed)
        # Ignore format-only updates from QSyntaxHighlighter that also emit textChanged.
        self.body_edit.document().contentsChange.connect(self._on_body_contents_change)

        for child in (self.title_edit, self.key_edit, self.body_edit, self.preview_widget):
            child.installEventFilter(self)

        self.setGeometry(parent.rect())
        self._layout_card()
        self.show()

        if focus_title:
            self.title_edit.setFocus(Qt.ShortcutFocusReason)
            self.title_edit.end(False)
        else:
            self.body_edit.setFocus(Qt.ShortcutFocusReason)
            cursor = self.body_edit.textCursor()
            cursor.movePosition(QTextCursor.Start)
            self.body_edit.setTextCursor(cursor)
            self.body_edit.verticalScrollBar().setValue(0)

    def _apply_line_spacing(self) -> None:
        cursor = QTextCursor(self.body_edit.document())
        cursor.select(QTextCursor.Document)
        fmt = QTextBlockFormat()
        fmt.setLineHeight(135, QTextBlockFormat.ProportionalHeight.value)
        cursor.mergeBlockFormat(fmt)

    def _on_key_changed(self) -> None:
        self._update_key_badge_style()
        self._clear_transient_message()

    def _update_key_badge_style(self) -> None:
        card_hex = self.card_bg.name()
        text_hex = self.theme.text.name()
        muted_opaque = QColor(self.theme.muted)
        muted_opaque.setAlpha(255)
        accent_hex = self._accent_line.name()
        sel_bg_hex = self.theme.accent.name()
        sel_fg_hex = self.theme.selected_text.name()
        empty_border = self.theme.alpha(self.theme.selected_border, 155).name(QColor.HexArgb)
        focus_fill = self.theme.alpha(self.theme.accent, 60).name(QColor.HexArgb)
        has_key = bool(self.key_edit.text())

        idle_bg = muted_opaque.name() if has_key else card_hex
        idle_border = f"1px solid {muted_opaque.name()}" if has_key else f"1px dashed {empty_border}"
        self.key_edit.setStyleSheet(
            f"QLineEdit {{ background: {idle_bg}; color: {text_hex}; "
            f"border: {idle_border}; border-radius: 9px; padding: 0px; "
            f"selection-background-color: {sel_bg_hex}; selection-color: {sel_fg_hex}; }}"
            f"QLineEdit:focus {{ background: {focus_fill}; border: 2px solid {accent_hex}; }}"
        )

    def _on_body_contents_change(self, _pos: int, chars_removed: int, chars_added: int) -> None:
        if chars_removed or chars_added:
            self._clear_transient_message()

    def _clear_transient_message(self) -> None:
        if self.error_text or self._confirm_discard:
            self.error_text = ""
            self._confirm_discard = False
            self._layout_card()
            self.update()

    def is_dirty(self) -> bool:
        """Return whether title, shortcut, or body changed since opening."""
        current = (
            self.title_edit.text(),
            self.key_edit.text(),
            self.body_edit.toPlainText(),
        )
        return current != self._initial_state

    def _card_rect(self) -> QRectF:
        width = min(980.0, max(440.0, self.width() * 0.72))
        height = min(700.0, max(340.0, self.height() * 0.76))
        left = (self.width() - width) * 0.5
        top = (self.height() - height) * 0.5
        return QRectF(left, top, width, height)

    def _layout_card(self) -> None:
        rect = self._card_rect()
        pad = 34
        top_pad = 28
        key_w = 40
        key_h = 34
        title_h = 46
        top_y = int(rect.top()) + top_pad

        key_x = int(rect.right()) - pad - key_w
        self.key_edit.setGeometry(key_x, top_y + 6, key_w, key_h)
        self.title_edit.setGeometry(
            int(rect.left()) + pad,
            top_y,
            max(80, key_x - (int(rect.left()) + pad) - 18),
            title_h,
        )

        body_top = top_y + title_h + 18
        bottom_reserve = 38 if (self.error_text or self._confirm_discard) else 28
        body_w = max(80, int(rect.width()) - pad * 2)
        body_h = max(80, int(rect.bottom()) - body_top - bottom_reserve)
        self.body_edit.setGeometry(int(rect.left()) + pad, body_top, body_w, body_h)
        self.preview_widget.setGeometry(int(rect.left()) + pad, body_top, body_w, body_h)

    def resizeEvent(self, event) -> None:
        self._layout_card()
        super().resizeEvent(event)

    def _handle_editor_shortcut(self, event) -> bool:
        mods = event.modifiers()
        key = event.key()
        pure_ctrl = (
            bool(mods & Qt.ControlModifier)
            and not (mods & (Qt.ShiftModifier | Qt.AltModifier | Qt.MetaModifier))
        )
        if pure_ctrl and key == Qt.Key_S:
            self.save()
            return True
        if pure_ctrl and key == Qt.Key_P:
            self.toggle_preview()
            return True
        if key == Qt.Key_Escape:
            self.cancel()
            return True
        if self._confirm_discard and key not in (
            Qt.Key_Control,
            Qt.Key_Shift,
            Qt.Key_Alt,
            Qt.Key_Meta,
        ):
            self._confirm_discard = False
            self.update()
        return False

    def eventFilter(self, obj, event) -> bool:
        if event.type() == QEvent.FocusIn:
            if obj is self.title_edit:
                self._focused_field = "title"
            elif obj is self.key_edit:
                self._focused_field = "key"
            elif obj is self.body_edit:
                self._focused_field = "body"
            elif obj is self.preview_widget:
                self._focused_field = "preview"
            self.update()
        if event.type() == QEvent.KeyPress:
            if self._handle_editor_shortcut(event):
                return True
            mods = event.modifiers()
            key = event.key()
            no_nav_mods = not (mods & (Qt.ControlModifier | Qt.ShiftModifier | Qt.AltModifier | Qt.MetaModifier))
            if obj is self.title_edit and (mods & Qt.AltModifier) and not (mods & Qt.ControlModifier):
                if key in (Qt.Key_Left, Qt.Key_Right):
                    self.title_edit.cursorWordBackward(bool(mods & Qt.ShiftModifier)) if key == Qt.Key_Left else self.title_edit.cursorWordForward(bool(mods & Qt.ShiftModifier))
                    return True
                if not (mods & Qt.ShiftModifier) and key in (Qt.Key_Backspace, Qt.Key_Delete):
                    if not self.title_edit.hasSelectedText():
                        self.title_edit.cursorWordBackward(True) if key == Qt.Key_Backspace else self.title_edit.cursorWordForward(True)
                    self.title_edit.del_()
                    return True
            if no_nav_mods:
                if obj in (self.title_edit, self.key_edit) and key == Qt.Key_Down:
                    self._focused_field = "body"
                    self.body_edit.setFocus(Qt.ShortcutFocusReason)
                    self.update()
                    return True
                if obj is self.body_edit and key == Qt.Key_Up:
                    cur = self.body_edit.textCursor()
                    if cur.blockNumber() == 0:
                        layout = cur.block().layout()
                        line = layout.lineForTextPosition(cur.positionInBlock()) if layout else None
                        if line is None or line.lineNumber() == 0:
                            self._focused_field = "title"
                            self.title_edit.setFocus(Qt.ShortcutFocusReason)
                            self.update()
                            return True
        return super().eventFilter(obj, event)

    def keyPressEvent(self, event) -> None:
        if self._handle_editor_shortcut(event):
            return
        super().keyPressEvent(event)

    def toggle_preview(self) -> None:
        """Toggle preview while preserving cursor, selection, and scroll offset."""
        self.preview_mode = not self.preview_mode
        if self.preview_mode:
            cursor = self.body_edit.textCursor()
            self._saved_cursor = (cursor.anchor(), cursor.position())
            bar = self.body_edit.verticalScrollBar()
            self._saved_scroll_y = bar.value()
            fraction = (bar.value() / bar.maximum()) if bar.maximum() > 0 else 0.0

            self.body_edit.hide()
            self.preview_widget.show()
            self.preview_widget.set_source(self.body_edit.toPlainText(), scroll_fraction=fraction)
            self.preview_widget.setFocus(Qt.ShortcutFocusReason)
        else:
            self.preview_widget.hide()
            self.body_edit.show()
            anchor, pos = self._saved_cursor
            max_pos = max(0, self.body_edit.document().characterCount() - 1)
            cursor = self.body_edit.textCursor()
            cursor.setPosition(min(anchor, max_pos))
            cursor.setPosition(min(pos, max_pos), QTextCursor.KeepAnchor)
            self.body_edit.setTextCursor(cursor)
            self.body_edit.verticalScrollBar().setValue(self._saved_scroll_y)
            self.body_edit.setFocus(Qt.ShortcutFocusReason)
        self.update()

    def save(self) -> None:
        """Validate and persist editor contents, keeping the editor open on error."""
        self._confirm_discard = False
        error = self.on_save(
            self.title_edit.text(),
            self.key_edit.text(),
            self.body_edit.toPlainText(),
        )
        if error:
            self.error_text = error
            self._layout_card()
            self.update()

    def cancel(self) -> None:
        """Close immediately when clean; require a second Escape when dirty."""
        if self.is_dirty() and not self._confirm_discard:
            self._confirm_discard = True
            self.error_text = ""
            self._layout_card()
            self.update()
            return
        self.on_cancel()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)

        painter.fillRect(self.rect(), QColor(0, 0, 0, 200))

        rect = self._card_rect()
        painter.setPen(QPen(self._accent_line, 2))
        painter.setBrush(self.card_bg)
        painter.drawRoundedRect(rect, 12, 12)

        pad = 34
        sep_y = int(rect.top()) + 28 + 46 + 10
        line_left = int(rect.left()) + pad
        line_right = int(rect.right()) - pad
        painter.setPen(QPen(self.theme.alpha(self._accent_line, 190), 1.5))
        painter.drawLine(line_left, sep_y, line_right, sep_y)

        if self._focused_field == "title":
            painter.setPen(QPen(self._accent_line, 2.5))
            painter.drawLine(self.title_edit.x(), sep_y, self.title_edit.x() + self.title_edit.width(), sep_y)
        elif self._focused_field == "key":
            painter.setPen(QPen(self._accent_line, 2.5))
            painter.drawLine(self.key_edit.x(), sep_y, self.key_edit.x() + self.key_edit.width(), sep_y)

        if self.error_text:
            painter.setPen(self.theme.error)
            painter.setFont(QFont("Inter", 11, QFont.DemiBold))
            msg_rect = QRectF(rect.left() + pad, rect.bottom() - 30, rect.width() - pad * 2, 20)
            painter.drawText(msg_rect, Qt.AlignLeft | Qt.AlignVCenter, self.error_text)
        elif self._confirm_discard:
            painter.setPen(self.theme.alpha(self.theme.text, 220))
            painter.setFont(QFont("Inter", 11, QFont.DemiBold))
            msg_rect = QRectF(rect.left() + pad, rect.bottom() - 30, rect.width() - pad * 2, 20)
            painter.drawText(
                msg_rect,
                Qt.AlignLeft | Qt.AlignVCenter,
                "Unsaved changes · Esc again to discard · Ctrl+S to save",
            )
