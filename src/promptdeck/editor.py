"""Minimal opaque expanded-card editor with Markdown highlighting and preview.

The module is organized into four small pieces:

1. :class:`_MarkdownSourceHighlighter`: lightweight line-based syntax
   highlighting that preserves uniform font metrics so caret geometry never shifts.
2. :class:`_MarkdownPlainTextEdit`: native ``QPlainTextEdit`` extended with a
   custom accent caret and VS Code-style keyboard editing operations.
3. :class:`_MarkdownPreview`: scrollable read-only preview backed by
   :class:`promptdeck.rich_text.RichTextCache`.
4. :class:`CardEditorOverlay`: opaque expanded-card container coordinating
   title, shortcut badge, body editor, preview toggle, and dirty-state guards.
"""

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

INDENT_UNIT = "  "
CARET_BLINK_MS = 530
CARD_PADDING_PX = 34
HEADER_TOP_PADDING_PX = 28
TITLE_HEIGHT_PX = 46

HEADING_RE = re.compile(r"^ {0,3}#{1,6}\s+.*$")
FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
QUOTE_RE = re.compile(r"^ {0,3}(?:>\s?)+")
LIST_RE = re.compile(r"^(\s*(?:[-*+]|\d+[.)])\s+)")
LIST_ITEM_PARTS_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?P<marker>[-*+]|\d+[.)])(?P<sep>[ \t]+)(?P<rest>.*)$"
)
INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
BOLD_RE = re.compile(r"\*\*[^*\n]+\*\*|__[^_\n]+__")
ITALIC_RE = re.compile(r"(?<!\*)\*[^*\n]+\*(?!\*)|(?<!_)_[^_\n]+_(?!_)")
STRIKE_RE = re.compile(r"~~[^~\n]+~~")
LINK_RE = re.compile(r"\[[^\]]+\]\([^)\s]+\)")


class _MarkdownSourceHighlighter(QSyntaxHighlighter):
    """Lightweight line-based Markdown highlighter that never alters line height."""

    def __init__(self, document, theme):
        """Build character formats derived from the active card palette.

        Parameters
        ----------
        document : QTextDocument
            Editor text document to highlight.
        theme : ThemeColors
            Active overlay theme.
        """
        super().__init__(document)
        palette = RichTextPalette.from_theme(theme, selected=False)

        self.heading_fmt = QTextCharFormat()
        self.heading_fmt.setFontWeight(QFont.DemiBold)
        self.heading_fmt.setForeground(palette.heading)

        self.marker_fmt = QTextCharFormat()
        self.marker_fmt.setForeground(palette.syntax["keyword"])

        self.quote_fmt = QTextCharFormat()
        self.quote_fmt.setForeground(palette.syntax["comment"])

        self.code_block_fmt = QTextCharFormat()
        self.code_block_fmt.setForeground(palette.syntax["comment"])
        self.code_block_fmt.setBackground(palette.code_bg)

        self.inline_code_fmt = QTextCharFormat()
        self.inline_code_fmt.setForeground(palette.inline_code_fg)
        self.inline_code_fmt.setBackground(palette.inline_code_bg)

        self.bold_fmt = QTextCharFormat()
        self.bold_fmt.setFontWeight(QFont.DemiBold)

        self.italic_fmt = QTextCharFormat()
        self.italic_fmt.setFontItalic(True)

        self.strike_fmt = QTextCharFormat()
        self.strike_fmt.setFontStrikeOut(True)

        self.link_fmt = QTextCharFormat()
        self.link_fmt.setForeground(palette.link_fg)

    def highlightBlock(self, text: str) -> None:
        """Apply syntax formatting to one Markdown source line.

        Block state ``1`` indicates the cursor is inside a fenced code block;
        state ``0`` represents normal Markdown lines.

        Parameters
        ----------
        text : str
            Plain text of the current Qt text block.

        Returns
        -------
        None
        """
        in_fence = self.previousBlockState() == 1
        if FENCE_RE.match(text):
            self.setFormat(0, len(text), self.code_block_fmt)
            self.setCurrentBlockState(0 if in_fence else 1)
            return

        if in_fence:
            self.setFormat(0, len(text), self.code_block_fmt)
            self.setCurrentBlockState(1)
            return

        self.setCurrentBlockState(0)

        if HEADING_RE.match(text):
            self.setFormat(0, len(text), self.heading_fmt)
            return

        quote_match = QUOTE_RE.match(text)
        if quote_match:
            self.setFormat(0, quote_match.end(), self.quote_fmt)

        list_match = LIST_RE.match(text)
        if list_match:
            self.setFormat(0, list_match.end(), self.marker_fmt)

        for pattern, char_format in (
            (LINK_RE, self.link_fmt),
            (BOLD_RE, self.bold_fmt),
            (ITALIC_RE, self.italic_fmt),
            (STRIKE_RE, self.strike_fmt),
            (INLINE_CODE_RE, self.inline_code_fmt),
        ):
            for match in pattern.finditer(text):
                self.setFormat(match.start(), match.end() - match.start(), char_format)


class _MarkdownPlainTextEdit(QPlainTextEdit):
    """Native QPlainTextEdit plus VS Code line commands and an accent caret."""

    def __init__(self, parent: QWidget, caret_color: QColor):
        """Initialize the editor viewport and focus-gated caret blink timer.

        Parameters
        ----------
        parent : QWidget
            Owning :class:`CardEditorOverlay`.
        caret_color : QColor
            Accent color used to paint the 3px caret.
        """
        super().__init__(parent)
        self._caret_color = QColor(caret_color)
        self._caret_color.setAlpha(255)
        self._caret_visible = True
        self._blink_timer = QTimer(self)
        self._blink_timer.setInterval(CARET_BLINK_MS)
        self._blink_timer.timeout.connect(self._toggle_caret)

        self.setTabChangesFocus(False)
        self.setLineWrapMode(QPlainTextEdit.WidgetWidth)
        self.setUndoRedoEnabled(True)
        # Hide Qt's monochrome caret and paint a prominent accent caret in paintEvent.
        self.setCursorWidth(0)
        self.setCenterOnScroll(False)
        self.cursorPositionChanged.connect(self._reset_caret_blink)

    def _toggle_caret(self) -> None:
        """Flip caret visibility on blink timer tick.

        Returns
        -------
        None
        """
        self._caret_visible = not self._caret_visible
        self.viewport().update()

    def _reset_caret_blink(self) -> None:
        """Keep the caret solidly visible immediately after cursor movement.

        Returns
        -------
        None
        """
        self._caret_visible = True
        if self.hasFocus():
            self._blink_timer.start()
        self.viewport().update()

    def focusInEvent(self, event) -> None:
        """Start caret blinking when the body editor receives keyboard focus.

        Parameters
        ----------
        event : QFocusEvent
            Qt focus-in event.

        Returns
        -------
        None
        """
        self._caret_visible = True
        self._blink_timer.start()
        super().focusInEvent(event)
        self.viewport().update()

    def focusOutEvent(self, event) -> None:
        """Stop caret blinking immediately on focus loss to stay idle at 0% CPU.

        Parameters
        ----------
        event : QFocusEvent
            Qt focus-out event.

        Returns
        -------
        None
        """
        self._blink_timer.stop()
        self._caret_visible = False
        super().focusOutEvent(event)
        self.viewport().update()

    def hideEvent(self, event) -> None:
        """Ensure the blink timer stops whenever the editor is hidden.

        Parameters
        ----------
        event : QHideEvent
            Qt hide event.

        Returns
        -------
        None
        """
        self._blink_timer.stop()
        super().hideEvent(event)

    def paintEvent(self, event) -> None:
        """Paint the native text buffer followed by the 3px accent caret.

        Parameters
        ----------
        event : QPaintEvent
            Qt paint event for the viewport.

        Returns
        -------
        None
        """
        super().paintEvent(event)
        if not self.hasFocus() or not self._caret_visible or self.isReadOnly():
            return

        rect = self.cursorRect()
        painter = QPainter(self.viewport())
        painter.fillRect(
            rect.x(),
            rect.y() + 1,
            3,
            max(8, rect.height() - 2),
            self._caret_color,
        )

    def _selected_block_range(self, cursor: QTextCursor) -> tuple[int, int]:
        """Return the inclusive ``(start_block, end_block)`` covered by ``cursor``.

        When a selection ends cleanly at column 0 of the following line, that
        trailing empty line is excluded so line commands affect only visually
        highlighted lines.

        Parameters
        ----------
        cursor : QTextCursor
            Current editor cursor or selection.

        Returns
        -------
        tuple[int, int]
            Inclusive first and last zero-based block numbers.
        """
        document = self.document()
        start_pos = cursor.selectionStart()
        end_pos = cursor.selectionEnd()
        start_block = document.findBlock(start_pos).blockNumber()
        end_block = document.findBlock(end_pos).blockNumber()

        if cursor.hasSelection() and end_block > start_block:
            if end_pos == document.findBlockByNumber(end_block).position():
                end_block -= 1

        return start_block, end_block

    def _indent_selection(self, dedent: bool) -> None:
        """Indent or outdent the current line or every selected line.

        Parameters
        ----------
        dedent : bool
            Remove up to two leading spaces (or one tab) when ``True``;
            insert :data:`INDENT_UNIT` when ``False``.

        Returns
        -------
        None
        """
        document = self.document()
        cursor = self.textCursor()
        if not cursor.hasSelection() and not dedent:
            cursor.insertText(INDENT_UNIT)
            self.setTextCursor(cursor)
            return

        start_block, end_block = self._selected_block_range(cursor)
        edit = QTextCursor(document)
        edit.beginEditBlock()

        for block_number in range(start_block, end_block + 1):
            block = document.findBlockByNumber(block_number)
            if not block.isValid():
                continue

            edit.setPosition(block.position())
            if dedent:
                line_text = block.text()
                if line_text.startswith("\t"):
                    remove_count = 1
                else:
                    leading_spaces = len(line_text) - len(line_text.lstrip(" "))
                    remove_count = min(len(INDENT_UNIT), leading_spaces)

                if remove_count:
                    edit.movePosition(QTextCursor.Right, QTextCursor.KeepAnchor, remove_count)
                    edit.removeSelectedText()
            else:
                edit.insertText(INDENT_UNIT)

        edit.endEditBlock()

    def _delete_current_line(self) -> None:
        """Delete the active line (or all lines touched by selection) atomically.

        Returns
        -------
        None
        """
        document = self.document()
        cursor = self.textCursor()
        start_block, end_block = self._selected_block_range(cursor)
        column = cursor.positionInBlock()
        first_block = document.findBlockByNumber(start_block)
        last_block = document.findBlockByNumber(end_block)
        last_block_number = document.blockCount() - 1

        edit = QTextCursor(document)
        edit.beginEditBlock()

        if end_block < last_block_number:
            next_block = document.findBlockByNumber(end_block + 1)
            edit.setPosition(first_block.position())
            edit.setPosition(next_block.position(), QTextCursor.KeepAnchor)
            edit.removeSelectedText()

            target_block = document.findBlockByNumber(min(start_block, document.blockCount() - 1))
            clamped_col = min(column, max(0, target_block.length() - 1))
            edit.setPosition(target_block.position() + clamped_col)
        elif start_block > 0:
            previous_block = document.findBlockByNumber(start_block - 1)
            edit.setPosition(previous_block.position() + previous_block.length() - 1)
            edit.setPosition(last_block.position() + last_block.length() - 1, QTextCursor.KeepAnchor)
            edit.removeSelectedText()
        else:
            edit.setPosition(first_block.position())
            edit.setPosition(last_block.position() + last_block.length() - 1, QTextCursor.KeepAnchor)
            edit.removeSelectedText()

        edit.endEditBlock()
        self.setTextCursor(edit)

    def _move_lines(self, delta: int) -> None:
        """Swap the selected line block one line up or down while keeping selection.

        Parameters
        ----------
        delta : int
            ``-1`` to move lines up; ``+1`` to move lines down.

        Returns
        -------
        None
        """
        document = self.document()
        cursor = self.textCursor()
        start_block, end_block = self._selected_block_range(cursor)
        last_block_number = document.blockCount() - 1

        if (delta < 0 and start_block == 0) or (delta > 0 and end_block >= last_block_number):
            return

        anchor_block = document.findBlock(cursor.anchor()).blockNumber()
        anchor_column = cursor.anchor() - document.findBlockByNumber(anchor_block).position()
        caret_block = document.findBlock(cursor.position()).blockNumber()
        caret_column = cursor.position() - document.findBlockByNumber(caret_block).position()

        selected_lines = [
            document.findBlockByNumber(index).text()
            for index in range(start_block, end_block + 1)
        ]

        edit = QTextCursor(document)
        edit.beginEditBlock()
        if delta < 0:
            neighbor = document.findBlockByNumber(start_block - 1)
            end_target = document.findBlockByNumber(end_block)
            edit.setPosition(neighbor.position())
            edit.setPosition(end_target.position() + end_target.length() - 1, QTextCursor.KeepAnchor)
            edit.insertText("\n".join([*selected_lines, neighbor.text()]))
        else:
            neighbor = document.findBlockByNumber(end_block + 1)
            start_target = document.findBlockByNumber(start_block)
            edit.setPosition(start_target.position())
            edit.setPosition(neighbor.position() + neighbor.length() - 1, QTextCursor.KeepAnchor)
            edit.insertText("\n".join([neighbor.text(), *selected_lines]))
        edit.endEditBlock()

        new_anchor = document.findBlockByNumber(anchor_block + delta).position() + anchor_column
        new_caret = document.findBlockByNumber(caret_block + delta).position() + caret_column
        restored = self.textCursor()
        restored.setPosition(new_anchor)
        restored.setPosition(new_caret, QTextCursor.KeepAnchor)
        self.setTextCursor(restored)
        self.ensureCursorVisible()

    def _delete_word(self, forward: bool) -> None:
        """Delete the current selection, or the previous/next word when collapsed.

        Parameters
        ----------
        forward : bool
            Delete the next word when ``True``; delete the previous word when
            ``False``.

        Returns
        -------
        None
        """
        cursor = self.textCursor()
        if not cursor.hasSelection():
            move_op = QTextCursor.NextWord if forward else QTextCursor.PreviousWord
            cursor.movePosition(move_op, QTextCursor.KeepAnchor)

        cursor.removeSelectedText()
        self.setTextCursor(cursor)
        self.ensureCursorVisible()

    def _duplicate_lines(self, down: bool) -> None:
        """Duplicate the active line or selected block above or below itself.

        Parameters
        ----------
        down : bool
            Move the cursor onto the lower copy when ``True``; keep the cursor
            on the upper copy when ``False``.

        Returns
        -------
        None
        """
        document = self.document()
        cursor = self.textCursor()
        start_block, end_block = self._selected_block_range(cursor)
        anchor_block = document.findBlock(cursor.anchor()).blockNumber()
        anchor_column = cursor.anchor() - document.findBlockByNumber(anchor_block).position()
        caret_block = document.findBlock(cursor.position()).blockNumber()
        caret_column = cursor.position() - document.findBlockByNumber(caret_block).position()

        selected_lines = [
            document.findBlockByNumber(index).text()
            for index in range(start_block, end_block + 1)
        ]
        block_shift = len(selected_lines) if down else 0
        first_block = document.findBlockByNumber(start_block)
        last_block = document.findBlockByNumber(end_block)

        edit = QTextCursor(document)
        edit.beginEditBlock()
        edit.setPosition(first_block.position())
        edit.setPosition(last_block.position() + last_block.length() - 1, QTextCursor.KeepAnchor)
        edit.insertText("\n".join([*selected_lines, *selected_lines]))
        edit.endEditBlock()

        restored = self.textCursor()
        restored.setPosition(
            document.findBlockByNumber(anchor_block + block_shift).position() + anchor_column
        )
        restored.setPosition(
            document.findBlockByNumber(caret_block + block_shift).position() + caret_column,
            QTextCursor.KeepAnchor,
        )
        self.setTextCursor(restored)
        self.ensureCursorVisible()

    def _insert_blank_line(self, above: bool) -> None:
        """Insert an indented blank line above or below the current block.

        Parameters
        ----------
        above : bool
            Insert before the current line when ``True``; after when ``False``.

        Returns
        -------
        None
        """
        cursor = self.textCursor()
        block = cursor.block()
        line_text = block.text()
        indent = line_text[: len(line_text) - len(line_text.lstrip(" \t"))]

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
        """Toggle cursor between the first non-whitespace column and column 0.

        Parameters
        ----------
        select : bool
            Extend the current selection when ``True``; move only when ``False``.

        Returns
        -------
        None
        """
        cursor = self.textCursor()
        block = cursor.block()
        line_text = block.text()
        first_non_ws = len(line_text) - len(line_text.lstrip(" \t"))
        target_column = 0 if cursor.positionInBlock() == first_non_ws else first_non_ws
        move_mode = QTextCursor.KeepAnchor if select else QTextCursor.MoveAnchor

        cursor.setPosition(block.position() + target_column, move_mode)
        self.setTextCursor(cursor)
        self.ensureCursorVisible()

    def _toggle_wrap(self, marker: str) -> None:
        """Wrap or unwrap the active selection with a symmetric Markdown delimiter.

        Parameters
        ----------
        marker : str
            Delimiter string such as ``"**"`` (bold) or ``"*"`` (italic).

        Returns
        -------
        None
        """
        cursor = self.textCursor()
        marker_len = len(marker)

        if not cursor.hasSelection():
            cursor.insertText(marker + marker)
            cursor.movePosition(QTextCursor.Left, QTextCursor.MoveAnchor, marker_len)
            self.setTextCursor(cursor)
            return

        start = cursor.selectionStart()
        end = cursor.selectionEnd()
        selected_text = cursor.selectedText()
        document = self.document()

        is_wrapped_inside = (
            selected_text.startswith(marker)
            and selected_text.endswith(marker)
            and len(selected_text) >= marker_len * 2
        )
        if is_wrapped_inside:
            inner_text = selected_text[marker_len:-marker_len]
            cursor.insertText(inner_text)
            cursor.setPosition(start)
            cursor.setPosition(start + len(inner_text), QTextCursor.KeepAnchor)
            self.setTextCursor(cursor)
            return

        # Also unwrap when matching markers sit immediately outside the selection.
        if start >= marker_len and end + marker_len <= document.characterCount() - 1:
            outer = QTextCursor(document)
            outer.setPosition(start - marker_len)
            outer.setPosition(end + marker_len, QTextCursor.KeepAnchor)
            outer_text = outer.selectedText()
            if outer_text.startswith(marker) and outer_text.endswith(marker):
                outer.insertText(selected_text)
                outer.setPosition(start - marker_len)
                outer.setPosition(end - marker_len, QTextCursor.KeepAnchor)
                self.setTextCursor(outer)
                return

        cursor.insertText(f"{marker}{selected_text}{marker}")
        cursor.setPosition(start + marker_len)
        cursor.setPosition(end + marker_len, QTextCursor.KeepAnchor)
        self.setTextCursor(cursor)

    def _insert_smart_newline(self) -> bool:
        """Continue Markdown lists or preserve indentation on plain ``Enter``.

        Pressing ``Enter`` on an empty bullet/numbered item strips the marker
        to exit the list cleanly.

        Returns
        -------
        bool
            ``True`` if handled here; ``False`` to fall through to Qt's default
            newline behavior.
        """
        cursor = self.textCursor()
        if cursor.hasSelection():
            return False

        block = cursor.block()
        line_text = block.text()
        column = cursor.positionInBlock()

        item_match = LIST_ITEM_PARTS_RE.match(line_text)
        if item_match:
            marker_end = len(item_match.group("indent")) + len(item_match.group("marker"))
            if column >= marker_end:
                indent = item_match.group("indent")
                marker = item_match.group("marker")
                separator = item_match.group("sep")
                rest = item_match.group("rest")

                if not rest.strip():
                    edit = QTextCursor(self.document())
                    edit.setPosition(block.position())
                    edit.setPosition(block.position() + len(line_text), QTextCursor.KeepAnchor)
                    edit.removeSelectedText()
                    self.setTextCursor(edit)
                    return True

                next_marker = (
                    f"{int(marker[:-1]) + 1}{marker[-1]}"
                    if marker[0].isdigit()
                    else marker
                )
                cursor.insertText(f"\n{indent}{next_marker}{separator}")
                self.setTextCursor(cursor)
                self.ensureCursorVisible()
                return True

        prefix = line_text[:column]
        indent = prefix[: len(prefix) - len(prefix.lstrip(" \t"))]
        if not indent:
            return False

        cursor.insertText("\n" + indent)
        self.setTextCursor(cursor)
        self.ensureCursorVisible()
        return True

    def keyPressEvent(self, event) -> None:
        """Dispatch VS Code-inspired editing shortcuts before native Qt handling.

        Parameters
        ----------
        event : QKeyEvent
            Qt key press event received by the body editor.

        Returns
        -------
        None
        """
        key = event.key()
        modifiers = event.modifiers()
        ctrl = bool(modifiers & Qt.ControlModifier)
        shift = bool(modifiers & Qt.ShiftModifier)
        alt = bool(modifiers & Qt.AltModifier)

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
    """Scrollable preview surface backed by :class:`RichTextCache`."""

    def __init__(self, rich_text: RichTextCache, theme, body_font: QFont, parent: QWidget):
        """Initialize an empty Markdown preview widget.

        Parameters
        ----------
        rich_text : RichTextCache
            Shared document cache used by the card grid.
        theme : ThemeColors
            Active overlay theme.
        body_font : QFont
            Font size matched to the editor body.
        parent : QWidget
            Owning :class:`CardEditorOverlay`.
        """
        super().__init__(parent)
        self.rich_text = rich_text
        self.theme = theme
        self.body_font = body_font
        self.source = ""
        self.scroll_y = 0.0
        self.content_height = 0.0
        self.setFocusPolicy(Qt.StrongFocus)

    def set_source(self, source: str, scroll_fraction: float = 0.0) -> None:
        """Render ``source`` and match the editor's proportional scroll offset.

        Parameters
        ----------
        source : str
            Current Markdown text from the editor.
        scroll_fraction : float, optional
            Normalized vertical scroll offset in ``[0.0, 1.0]``.

        Returns
        -------
        None
        """
        self.source = source
        document, _ = self.rich_text.get_document(
            source,
            self.body_font,
            self.theme,
            False,
            max(1.0, float(self.width())),
        )
        self.content_height = document.size().height()
        max_scroll = max(0.0, self.content_height - self.height())
        self.scroll_y = max(0.0, min(max_scroll, max_scroll * scroll_fraction))
        self.update()

    def scroll_by(self, delta: float) -> None:
        """Clamp and apply a vertical scroll delta in pixels.

        Parameters
        ----------
        delta : float
            Signed vertical offset in pixels.

        Returns
        -------
        None
        """
        max_scroll = max(0.0, self.content_height - self.height())
        self.scroll_y = max(0.0, min(max_scroll, self.scroll_y + delta))
        self.update()

    def wheelEvent(self, event) -> None:
        """Scroll the rendered preview on mouse-wheel input.

        Parameters
        ----------
        event : QWheelEvent
            Qt wheel event.

        Returns
        -------
        None
        """
        self.scroll_by(-event.angleDelta().y() * 0.6)
        event.accept()

    def keyPressEvent(self, event) -> None:
        """Support keyboard scrolling inside preview mode.

        Parameters
        ----------
        event : QKeyEvent
            Qt key press event.

        Returns
        -------
        None
        """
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
        """Paint the opaque card background and scrolled Markdown document.

        Parameters
        ----------
        event : QPaintEvent
            Qt paint event for the preview viewport.

        Returns
        -------
        None
        """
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
    """Opaque expanded-card overlay for editing or creating a prompt card.

    Attributes
    ----------
    theme : ThemeColors
        Active overlay color palette.
    rich_text : RichTextCache
        Shared Markdown renderer used in preview mode.
    on_save : Callable[[str, str, str], str or None]
        Persistence callback returning ``None`` on success or an error message.
    on_cancel : Callable[[], None]
        Dismissal callback invoked when closing without saving.
    preview_mode : bool
        ``True`` while rendered Markdown preview is shown instead of source.
    error_text : str
        Inline error text displayed along the bottom edge when saving fails.
    card_bg : QColor
        Fully opaque card background fill (alpha 255).
    title_edit : QLineEdit
        Direct card title input field.
    key_edit : QLineEdit
        Single-character shortcut badge input field.
    body_edit : _MarkdownPlainTextEdit
        Multi-line Markdown source editor.
    preview_widget : _MarkdownPreview
        Rendered Markdown preview widget toggled by ``Ctrl+P``.
    """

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
        """Construct, style, lay out, and focus the card editor overlay.

        Parameters
        ----------
        parent : QWidget
            Owning overlay widget.
        theme : ThemeColors
            Active theme colors.
        rich_text : RichTextCache
            Shared rich-text cache for live preview.
        on_save : Callable[[str, str, str], str or None]
            Callback accepting ``(title, key, body)`` and returning an error
            string on failure or ``None`` on success.
        on_cancel : Callable[[], None]
            Callback closing the editor overlay.
        title : str, optional
            Initial card title.
        key : str, optional
            Initial optional shortcut character.
        body : str, optional
            Initial Markdown prompt body.
        focus_title : bool, optional
            Focus the title field (new cards) when ``True``, or the body
            (editing existing cards) when ``False``.
        body_size : int, optional
            Target body font point size matched to the active card grid.
        """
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

        placeholder_color = self.theme.alpha(self.theme.text, 180)
        self.title_edit = self._build_title_field(title, placeholder_color)
        self.key_edit = self._build_key_field(key)
        self.body_edit = self._build_body_editor(body, placeholder_color)
        self._highlighter = _MarkdownSourceHighlighter(self.body_edit.document(), theme)

        self.preview_widget = _MarkdownPreview(rich_text, theme, self.body_font, self)
        self.preview_widget.hide()

        self._wire_signals_and_focus(parent, focus_title)

    def _build_title_field(self, title: str, placeholder_color: QColor) -> QLineEdit:
        """Create and style the frameless card title input.

        Parameters
        ----------
        title : str
            Initial card title text.
        placeholder_color : QColor
            High-contrast placeholder color matching the card foreground.

        Returns
        -------
        QLineEdit
            Configured title input widget.
        """
        field = QLineEdit(self)
        field.setFont(self.title_font)
        field.setText(title)
        field.setPlaceholderText("Title")
        field.setFrame(False)
        field.setStyleSheet(
            f"QLineEdit {{ background: {self.card_bg.name()}; color: {self.theme.text.name()}; "
            f"border: 0px; padding: 2px 0px; "
            f"selection-background-color: {self.theme.accent.name()}; "
            f"selection-color: {self.theme.selected_text.name()}; }}"
        )

        palette = field.palette()
        palette.setColor(QPalette.PlaceholderText, placeholder_color)
        field.setPalette(palette)

        return field

    def _build_key_field(self, key: str) -> QLineEdit:
        """Create and style the single-character shortcut badge input.

        Parameters
        ----------
        key : str
            Initial shortcut character, or empty string.

        Returns
        -------
        QLineEdit
            Configured shortcut badge input widget.
        """
        field = QLineEdit(self)
        field.setFont(self.key_font)
        field.setMaxLength(1)
        field.setAlignment(Qt.AlignCenter)
        field.setText(key)
        field.setPlaceholderText("–")
        field.setFrame(False)

        palette = field.palette()
        palette.setColor(QPalette.PlaceholderText, self.theme.alpha(self.theme.text, 175))
        field.setPalette(palette)
        self.key_edit = field
        self._update_key_badge_style()

        return field

    def _build_body_editor(
        self,
        body: str,
        placeholder_color: QColor,
    ) -> _MarkdownPlainTextEdit:
        """Create and style the multi-line Markdown body editor.

        Parameters
        ----------
        body : str
            Initial prompt body text.
        placeholder_color : QColor
            Placeholder foreground color when the body is empty.

        Returns
        -------
        _MarkdownPlainTextEdit
            Configured Markdown text editor with line spacing and clean undo history.
        """
        card_hex = self.card_bg.name()
        muted_opaque = QColor(self.theme.muted)
        muted_opaque.setAlpha(255)
        muted_hex = muted_opaque.name()

        editor = _MarkdownPlainTextEdit(self, self._accent_line)
        editor.setFont(self.body_font)
        editor.setPlainText(body.rstrip("\n"))
        editor.setPlaceholderText("...")
        editor.setFrameShape(QPlainTextEdit.NoFrame)
        editor.setViewportMargins(4, 4, 12, 4)
        editor.document().setDocumentMargin(2.0)

        self.body_edit = editor
        self._apply_line_spacing()
        editor.document().clearUndoRedoStacks()

        palette = editor.palette()
        palette.setColor(QPalette.Base, self.card_bg)
        palette.setColor(QPalette.Text, self.theme.body_text)
        palette.setColor(QPalette.Highlight, self.theme.accent)
        palette.setColor(QPalette.HighlightedText, self.theme.selected_text)
        palette.setColor(QPalette.PlaceholderText, placeholder_color)
        editor.setPalette(palette)
        editor.setStyleSheet(
            f"QPlainTextEdit {{ background: {card_hex}; color: {self.theme.body_text.name()}; "
            f"border: 0px; padding: 0px; "
            f"selection-background-color: {self.theme.accent.name()}; "
            f"selection-color: {self.theme.selected_text.name()}; }}"
            f"QScrollBar:vertical {{ background: {card_hex}; width: 6px; margin: 0px; }}"
            f"QScrollBar::handle:vertical {{ background: {muted_hex}; "
            f"border-radius: 3px; min-height: 28px; }}"
            f"QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0px; }}"
            f"QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: {card_hex}; }}"
        )
        editor.viewport().setAutoFillBackground(True)

        return editor

    def _wire_signals_and_focus(self, parent: QWidget, focus_title: bool) -> None:
        """Connect signals, event filters, geometry, and initial keyboard focus.

        Parameters
        ----------
        parent : QWidget
            Owning overlay widget supplying full bounds.
        focus_title : bool
            Focus title when creating a new card; focus body when editing.

        Returns
        -------
        None
        """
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
        """Apply comfortable 135% proportional line height across the body document.

        Returns
        -------
        None
        """
        cursor = QTextCursor(self.body_edit.document())
        cursor.select(QTextCursor.Document)
        block_format = QTextBlockFormat()
        block_format.setLineHeight(135, QTextBlockFormat.ProportionalHeight.value)
        cursor.mergeBlockFormat(block_format)

    def _on_key_changed(self) -> None:
        """Refresh the shortcut badge style and clear transient status banners.

        Returns
        -------
        None
        """
        self._update_key_badge_style()
        self._clear_transient_message()

    def _update_key_badge_style(self) -> None:
        """Style the shortcut badge as solid when populated or dashed when empty.

        Returns
        -------
        None
        """
        card_hex = self.card_bg.name()
        text_hex = self.theme.text.name()
        muted_opaque = QColor(self.theme.muted)
        muted_opaque.setAlpha(255)
        accent_hex = self._accent_line.name()
        empty_border = self.theme.alpha(self.theme.selected_border, 155).name(QColor.HexArgb)
        focus_fill = self.theme.alpha(self.theme.accent, 60).name(QColor.HexArgb)
        has_key = bool(self.key_edit.text())

        idle_bg = muted_opaque.name() if has_key else card_hex
        idle_border = (
            f"1px solid {muted_opaque.name()}"
            if has_key
            else f"1px dashed {empty_border}"
        )
        self.key_edit.setStyleSheet(
            f"QLineEdit {{ background: {idle_bg}; color: {text_hex}; "
            f"border: {idle_border}; border-radius: 9px; padding: 0px; "
            f"selection-background-color: {self.theme.accent.name()}; "
            f"selection-color: {self.theme.selected_text.name()}; }}"
            f"QLineEdit:focus {{ background: {focus_fill}; border: 2px solid {accent_hex}; }}"
        )

    def _on_body_contents_change(
        self,
        _position: int,
        chars_removed: int,
        chars_added: int,
    ) -> None:
        """Clear discard/error notices only on genuine text edits.

        Parameters
        ----------
        _position : int
            Document character offset where the edit occurred.
        chars_removed : int
            Number of removed characters.
        chars_added : int
            Number of inserted characters.

        Returns
        -------
        None
        """
        if chars_removed or chars_added:
            self._clear_transient_message()

    def _clear_transient_message(self) -> None:
        """Dismiss any visible error or unsaved-changes confirmation prompt.

        Returns
        -------
        None
        """
        if self.error_text or self._confirm_discard:
            self.error_text = ""
            self._confirm_discard = False
            self._layout_card()
            self.update()

    def is_dirty(self) -> bool:
        """Return whether title, shortcut, or body changed since opening.

        Returns
        -------
        bool
            ``True`` when any editable field differs from ``_initial_state``.
        """
        current = (
            self.title_edit.text(),
            self.key_edit.text(),
            self.body_edit.toPlainText(),
        )
        return current != self._initial_state

    def _card_rect(self) -> QRectF:
        """Compute the centered expanded-card bounding box.

        Returns
        -------
        QRectF
            Card rectangle fitted comfortably within the overlay bounds.
        """
        width = min(980.0, max(440.0, self.width() * 0.72))
        height = min(700.0, max(340.0, self.height() * 0.76))
        left = (self.width() - width) * 0.5
        top = (self.height() - height) * 0.5
        return QRectF(left, top, width, height)

    def _layout_card(self) -> None:
        """Position the title, shortcut badge, body editor, and preview widgets.

        Returns
        -------
        None
        """
        rect = self._card_rect()
        key_width = 40
        key_height = 34
        top_y = int(rect.top()) + HEADER_TOP_PADDING_PX

        key_x = int(rect.right()) - CARD_PADDING_PX - key_width
        self.key_edit.setGeometry(key_x, top_y + 6, key_width, key_height)
        self.title_edit.setGeometry(
            int(rect.left()) + CARD_PADDING_PX,
            top_y,
            max(80, key_x - (int(rect.left()) + CARD_PADDING_PX) - 18),
            TITLE_HEIGHT_PX,
        )

        body_top = top_y + TITLE_HEIGHT_PX + 18
        bottom_reserve = 38 if (self.error_text or self._confirm_discard) else 28
        body_width = max(80, int(rect.width()) - CARD_PADDING_PX * 2)
        body_height = max(80, int(rect.bottom()) - body_top - bottom_reserve)

        self.body_edit.setGeometry(
            int(rect.left()) + CARD_PADDING_PX,
            body_top,
            body_width,
            body_height,
        )
        self.preview_widget.setGeometry(
            int(rect.left()) + CARD_PADDING_PX,
            body_top,
            body_width,
            body_height,
        )

    def resizeEvent(self, event) -> None:
        """Reflow internal fields when the parent overlay resizes.

        Parameters
        ----------
        event : QResizeEvent
            Qt resize event.

        Returns
        -------
        None
        """
        self._layout_card()
        super().resizeEvent(event)

    def _handle_editor_shortcut(self, event) -> bool:
        """Handle modal-wide shortcuts (Ctrl+S, Ctrl+P, Esc) before child widgets.

        Parameters
        ----------
        event : QKeyEvent
            Qt key press event.

        Returns
        -------
        bool
            ``True`` when the event was consumed.
        """
        modifiers = event.modifiers()
        key = event.key()
        pure_ctrl = bool(modifiers & Qt.ControlModifier) and not (
            modifiers & (Qt.ShiftModifier | Qt.AltModifier | Qt.MetaModifier)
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

        modifier_keys = (Qt.Key_Control, Qt.Key_Shift, Qt.Key_Alt, Qt.Key_Meta)
        if self._confirm_discard and key not in modifier_keys:
            self._confirm_discard = False
            self.update()

        return False

    def _handle_title_word_shortcut(self, event) -> bool:
        """Support Alt word navigation and word deletion inside ``title_edit``.

        Parameters
        ----------
        event : QKeyEvent
            Qt key press event directed at ``self.title_edit``.

        Returns
        -------
        bool
            ``True`` if handled.
        """
        modifiers = event.modifiers()
        key = event.key()
        if not (modifiers & Qt.AltModifier) or (modifiers & Qt.ControlModifier):
            return False

        select = bool(modifiers & Qt.ShiftModifier)
        if key == Qt.Key_Left:
            self.title_edit.cursorWordBackward(select)
            return True
        if key == Qt.Key_Right:
            self.title_edit.cursorWordForward(select)
            return True

        if not select and key in (Qt.Key_Backspace, Qt.Key_Delete):
            if not self.title_edit.hasSelectedText():
                if key == Qt.Key_Backspace:
                    self.title_edit.cursorWordBackward(True)
                else:
                    self.title_edit.cursorWordForward(True)
            self.title_edit.del_()
            return True

        return False

    def _handle_vertical_field_navigation(self, obj: QWidget, event) -> bool:
        """Allow plain Up/Down arrows to move seamlessly between title and body.

        Parameters
        ----------
        obj : QWidget
            Focused child widget receiving the key press.
        event : QKeyEvent
            Qt key press event.

        Returns
        -------
        bool
            ``True`` if focus moved between fields.
        """
        modifiers = event.modifiers()
        has_modifiers = bool(
            modifiers & (Qt.ControlModifier | Qt.ShiftModifier | Qt.AltModifier | Qt.MetaModifier)
        )
        if has_modifiers:
            return False

        key = event.key()
        if obj in (self.title_edit, self.key_edit) and key == Qt.Key_Down:
            self._focused_field = "body"
            self.body_edit.setFocus(Qt.ShortcutFocusReason)
            self.update()
            return True

        if obj is self.body_edit and key == Qt.Key_Up:
            cursor = self.body_edit.textCursor()
            if cursor.blockNumber() == 0:
                layout = cursor.block().layout()
                line = layout.lineForTextPosition(cursor.positionInBlock()) if layout else None
                if line is None or line.lineNumber() == 0:
                    self._focused_field = "title"
                    self.title_edit.setFocus(Qt.ShortcutFocusReason)
                    self.update()
                    return True

        return False

    def eventFilter(self, obj, event) -> bool:
        """Track focused field highlights and intercept editor-level key events.

        Parameters
        ----------
        obj : QObject
            Watched child widget.
        event : QEvent
            Incoming Qt event.

        Returns
        -------
        bool
            ``True`` when the event is handled and stopped here.
        """
        if event.type() == QEvent.FocusIn:
            field_names = {
                self.title_edit: "title",
                self.key_edit: "key",
                self.body_edit: "body",
                self.preview_widget: "preview",
            }
            if obj in field_names:
                self._focused_field = field_names[obj]
            self.update()
            return False

        if event.type() == QEvent.KeyPress:
            if self._handle_editor_shortcut(event):
                return True
            if obj is self.title_edit and self._handle_title_word_shortcut(event):
                return True
            if self._handle_vertical_field_navigation(obj, event):
                return True

        return super().eventFilter(obj, event)

    def keyPressEvent(self, event) -> None:
        """Handle modal shortcuts even when the backdrop container has focus.

        Parameters
        ----------
        event : QKeyEvent
            Qt key press event.

        Returns
        -------
        None
        """
        if self._handle_editor_shortcut(event):
            return
        super().keyPressEvent(event)

    def toggle_preview(self) -> None:
        """Toggle Markdown preview while preserving cursor, selection, and scroll.

        Returns
        -------
        None
        """
        self.preview_mode = not self.preview_mode
        if self.preview_mode:
            cursor = self.body_edit.textCursor()
            self._saved_cursor = (cursor.anchor(), cursor.position())
            scrollbar = self.body_edit.verticalScrollBar()
            self._saved_scroll_y = scrollbar.value()
            scroll_fraction = (
                scrollbar.value() / scrollbar.maximum()
                if scrollbar.maximum() > 0
                else 0.0
            )

            self.body_edit.hide()
            self.preview_widget.show()
            self.preview_widget.set_source(
                self.body_edit.toPlainText(),
                scroll_fraction=scroll_fraction,
            )
            self.preview_widget.setFocus(Qt.ShortcutFocusReason)
        else:
            self.preview_widget.hide()
            self.body_edit.show()
            anchor, position = self._saved_cursor
            max_position = max(0, self.body_edit.document().characterCount() - 1)
            cursor = self.body_edit.textCursor()
            cursor.setPosition(min(anchor, max_position))
            cursor.setPosition(min(position, max_position), QTextCursor.KeepAnchor)
            self.body_edit.setTextCursor(cursor)
            self.body_edit.verticalScrollBar().setValue(self._saved_scroll_y)
            self.body_edit.setFocus(Qt.ShortcutFocusReason)

        self.update()

    def save(self) -> None:
        """Validate and persist editor contents, keeping the editor open on error.

        Returns
        -------
        None
        """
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
        """Close immediately when clean; require a second Escape when dirty.

        Returns
        -------
        None
        """
        if self.is_dirty() and not self._confirm_discard:
            self._confirm_discard = True
            self.error_text = ""
            self._layout_card()
            self.update()
            return

        self.on_cancel()

    def paintEvent(self, event) -> None:
        """Paint the dimmed backdrop, opaque card, focus divider, and status line.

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
        painter.fillRect(self.rect(), QColor(0, 0, 0, 200))

        rect = self._card_rect()
        painter.setPen(QPen(self._accent_line, 2))
        painter.setBrush(self.card_bg)
        painter.drawRoundedRect(rect, 12, 12)

        separator_y = int(rect.top()) + HEADER_TOP_PADDING_PX + TITLE_HEIGHT_PX + 10
        line_left = int(rect.left()) + CARD_PADDING_PX
        line_right = int(rect.right()) - CARD_PADDING_PX
        painter.setPen(QPen(self.theme.alpha(self._accent_line, 190), 1.5))
        painter.drawLine(line_left, separator_y, line_right, separator_y)

        if self._focused_field == "title":
            painter.setPen(QPen(self._accent_line, 2.5))
            painter.drawLine(
                self.title_edit.x(),
                separator_y,
                self.title_edit.x() + self.title_edit.width(),
                separator_y,
            )
        elif self._focused_field == "key":
            painter.setPen(QPen(self._accent_line, 2.5))
            painter.drawLine(
                self.key_edit.x(),
                separator_y,
                self.key_edit.x() + self.key_edit.width(),
                separator_y,
            )

        message_rect = QRectF(
            rect.left() + CARD_PADDING_PX,
            rect.bottom() - 30,
            rect.width() - CARD_PADDING_PX * 2,
            20,
        )
        if self.error_text:
            painter.setPen(self.theme.error)
            painter.setFont(QFont("Inter", 11, QFont.DemiBold))
            painter.drawText(message_rect, Qt.AlignLeft | Qt.AlignVCenter, self.error_text)
        elif self._confirm_discard:
            painter.setPen(self.theme.alpha(self.theme.text, 220))
            painter.setFont(QFont("Inter", 11, QFont.DemiBold))
            painter.drawText(
                message_rect,
                Qt.AlignLeft | Qt.AlignVCenter,
                "Unsaved changes · Esc again to discard · Ctrl+S to save",
            )
