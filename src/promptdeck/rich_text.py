"""Cached QTextDocument Markdown rendering for PromptDeck cards.

Rendering runs in four clear stages:

1. Preprocess plain prose newlines into Markdown hard breaks while leaving
   fenced code blocks and list continuations untouched.
2. Parse Markdown into a :class:`SafeMarkdownDocument` with raw HTML and
   external resource loading disabled.
3. Run focused styling passes for fenced code blocks, tables, headings,
   inline code/links, and custom-painted blockquote/rule metadata.
4. Draw the cached layout clipped cleanly to whole lines with a plain
   ellipsis when body text overflows.
"""

import re
from collections import OrderedDict
from dataclasses import dataclass
from typing import NamedTuple

from PySide6.QtCore import QRectF, Qt, QUrl
from PySide6.QtGui import (
    QAbstractTextDocumentLayout,
    QColor,
    QFont,
    QFontMetricsF,
    QPainter,
    QPalette,
    QPen,
    QTextBlock,
    QTextBlockFormat,
    QTextCharFormat,
    QTextCursor,
    QTextDocument,
    QTextFormat,
    QTextFrameFormat,
    QTextLength,
    QTextOption,
    QTextTable,
    QTextTableFormat,
)

from .syntax import tokenize_code

MAX_CACHED_DOCUMENTS = 128

HEADING_SCALES: dict[int, float] = {1: 1.18, 2: 1.10}
CODE_FONT_SCALE = 0.90
TABLE_FONT_SCALE = 0.90
BLOCKQUOTE_STEP_PX = 10.0

FENCE_OPEN_RE = re.compile(r"^ {0,3}(?P<marker>`{3,}|~{3,})(?P<info>[^\n]*)$")
STRUCTURAL_LINE_RE = re.compile(
    r"^ {0,3}(?:"
    r"#{1,6}(?:\s|$)"
    r"|(?:-{3,}|\*{3,}|_{3,})[ \t]*$"
    r"|[-*+](?:\s|$)"
    r"|\d+[.)](?:\s|$)"
    r"|\|.*"
    r"|```|~~~"
    r")"
)
QUOTE_PREFIX_RE = re.compile(r"^(?P<prefix>(?:\s*>\s?)+)(?P<rest>.*)$")
LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")


class BlockquoteSpan(NamedTuple):
    """Contiguous range of blocks sharing a blockquote nesting depth.

    Attributes
    ----------
    depth : int
        One-based blockquote nesting level.
    start_block : int
        First Qt block number in the quoted run.
    end_block : int
        Last Qt block number in the quoted run, inclusive.
    """

    depth: int
    start_block: int
    end_block: int


class CodeLineSpan(NamedTuple):
    """Mapping between a line inside joined code text and its Qt document offset.

    Attributes
    ----------
    text_start : int
        Inclusive offset of the line inside the joined code string.
    text_end : int
        Exclusive offset of the line inside the joined code string.
    doc_position : int
        Starting character position of the corresponding Qt block.
    """

    text_start: int
    text_end: int
    doc_position: int


@dataclass(frozen=True)
class RichTextPalette:
    """Contrast-safe colors for Markdown, code blocks, tables, and chrome.

    Attributes
    ----------
    text : QColor
        Default body and list text color.
    heading : QColor
        Markdown heading text color.
    code_bg : QColor
        Subtle background fill for fenced code blocks.
    inline_code_bg : QColor
        Subtle background fill for inline code spans.
    inline_code_fg : QColor
        Foreground color for inline code spans.
    table_border : QColor
        Subtle border color for Markdown tables.
    table_header_bg : QColor
        Background fill for table header rows.
    blockquote_border : QColor
        Vertical accent bar color for blockquotes.
    rule_color : QColor
        Horizontal separator line color.
    overflow_fg : QColor
        Plain ellipsis color when body text overflows.
    link_fg : QColor
        Foreground color for Markdown links.
    syntax : dict[str, QColor]
        Token colors keyed by lexer group name.
    """

    text: QColor
    heading: QColor
    code_bg: QColor
    inline_code_bg: QColor
    inline_code_fg: QColor
    table_border: QColor
    table_header_bg: QColor
    blockquote_border: QColor
    rule_color: QColor
    overflow_fg: QColor
    link_fg: QColor
    syntax: dict[str, QColor]

    @property
    def cache_key(self) -> tuple[int, ...]:
        """Return a hashable tuple representing this palette.

        Returns
        -------
        tuple[int, ...]
            RGBA integer signature used as part of the document cache key.
        """
        return (
            self.text.rgba(),
            self.heading.rgba(),
            self.code_bg.rgba(),
            self.table_border.rgba(),
        )

    @classmethod
    def from_theme(cls, theme, selected: bool) -> "RichTextPalette":
        """Derive a contrast-safe rich-text palette from the active theme.

        Parameters
        ----------
        theme : ThemeColors
            Resolved overlay palette.
        selected : bool
            Whether the card is currently selected.

        Returns
        -------
        RichTextPalette
            Palette tuned for dark or light card foregrounds.
        """
        base_text = theme.selected_text if selected else theme.body_text
        uses_dark_text = _relative_luminance(base_text) < 0.35

        if uses_dark_text:
            return cls(
                text=QColor(base_text),
                heading=QColor(base_text),
                code_bg=QColor(0, 0, 0, 26),
                inline_code_bg=QColor(0, 0, 0, 22),
                inline_code_fg=QColor("#0b2239"),
                table_border=QColor(0, 0, 0, 62),
                table_header_bg=QColor(0, 0, 0, 30),
                blockquote_border=QColor(0, 0, 0, 90),
                rule_color=QColor(0, 0, 0, 68),
                overflow_fg=QColor(0, 0, 0, 175),
                link_fg=QColor("#072a4f"),
                syntax={
                    "keyword": QColor("#0a2e5c"),
                    "string": QColor("#113d29"),
                    "comment": QColor("#262f3b"),
                    "number": QColor("#5e1f0c"),
                    "type": QColor("#35136e"),
                    "func": QColor("#083644"),
                    "decorator": QColor("#3b0764"),
                    "var": QColor("#631515"),
                    "key": QColor("#083644"),
                },
            )

        return cls(
            text=QColor(base_text),
            heading=QColor(base_text),
            code_bg=QColor(255, 255, 255, 20),
            inline_code_bg=QColor(255, 255, 255, 24),
            inline_code_fg=QColor("#e2f1ff"),
            table_border=theme.alpha(theme.muted, 150),
            table_header_bg=QColor(255, 255, 255, 24),
            blockquote_border=theme.alpha(base_text, 115),
            rule_color=theme.alpha(theme.muted, 140),
            overflow_fg=theme.alpha(base_text, 175),
            link_fg=QColor("#7dd3fc"),
            syntax={
                "keyword": QColor("#7dd3fc"),
                "string": QColor("#86efac"),
                "comment": QColor("#a3b3c6"),
                "number": QColor("#fdba74"),
                "type": QColor("#c4b5fd"),
                "func": QColor("#67e8f9"),
                "decorator": QColor("#f0abfc"),
                "var": QColor("#fca5a5"),
                "key": QColor("#93c5fd"),
            },
        )


class SafeMarkdownDocument(QTextDocument):
    """QTextDocument that unconditionally blocks all external resource loads.

    Attributes
    ----------
    blockquote_runs : list[BlockquoteSpan]
        Recorded blockquote block ranges painted as subtle vertical bars.
    rule_blocks : list[int]
        Block numbers where Qt's built-in horizontal rule was replaced by a
        custom-painted divider.
    """

    def __init__(self, parent=None):
        """Initialize an empty document with no base URL.

        Parameters
        ----------
        parent : QObject or None, optional
            Optional Qt parent object.
        """
        super().__init__(parent)
        self.setBaseUrl(QUrl())
        self.blockquote_runs: list[BlockquoteSpan] = []
        self.rule_blocks: list[int] = []

    def loadResource(self, resource_type: int, name: QUrl):
        """Deny every external or local resource request.

        Parameters
        ----------
        resource_type : int
            Qt resource type constant requested during Markdown layout.
        name : QUrl
            Requested resource URL.

        Returns
        -------
        None
            Always returns ``None`` so images, stylesheets, and remote URLs
            are never fetched.
        """
        return None


def _relative_luminance(color: QColor) -> float:
    """Compute WCAG relative luminance for an sRGB color.

    Parameters
    ----------
    color : QColor
        Color whose luminance is evaluated.

    Returns
    -------
    float
        Relative luminance in ``[0.0, 1.0]``.
    """
    def linearize(channel: int) -> float:
        normalized = channel / 255.0
        if normalized <= 0.04045:
            return normalized / 12.92

        return ((normalized + 0.055) / 1.055) ** 2.4

    red = linearize(color.red())
    green = linearize(color.green())
    blue = linearize(color.blue())
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def _font_point_size(font: QFont) -> float:
    """Return a positive floating-point size for ``font``.

    Parameters
    ----------
    font : QFont
        Font whose point size should be inspected.

    Returns
    -------
    float
        Point size in points, falling back to integer ``pointSize()`` when
        ``pointSizeF()`` is unset.
    """
    point_size = font.pointSizeF()
    if point_size > 0:
        return point_size

    return float(max(1, font.pointSize()))


def _code_font_for(body_font: QFont) -> QFont:
    """Build the monospace font used for inline code and fenced code blocks.

    Parameters
    ----------
    body_font : QFont
        Base card body font.

    Returns
    -------
    QFont
        Fixed-pitch font sized at 90% of ``body_font``.
    """
    font = QFont()
    font.setFamilies(["JetBrains Mono", "Monospace"])
    font.setStyleHint(QFont.Monospace)
    font.setFixedPitch(True)
    font.setPointSizeF(_font_point_size(body_font) * CODE_FONT_SCALE)

    return font


def _lru_put(cache: OrderedDict, key: tuple, value: object, max_size: int) -> None:
    """Insert or refresh an entry in a bounded LRU ordered dictionary.

    Parameters
    ----------
    cache : OrderedDict
        Target LRU mapping mutated in place.
    key : tuple
        Hashable cache key.
    value : object
        Cached value to store under ``key``.
    max_size : int
        Maximum number of entries retained before evicting oldest items.

    Returns
    -------
    None
    """
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > max_size:
        cache.popitem(last=False)


def _is_plain_prose_line(line: str) -> bool:
    """Check whether a line is ordinary prose rather than Markdown structure.

    Parameters
    ----------
    line : str
        Single line of Markdown source without its trailing newline.

    Returns
    -------
    bool
        ``True`` when ``line`` is non-empty and does not start a heading,
        list item, horizontal rule, table row, or code fence.
    """
    return bool(line.strip()) and STRUCTURAL_LINE_RE.match(line) is None


def _should_insert_hard_break(current_line: str, next_line: str) -> bool:
    """Decide whether a single newline between two prose lines needs a hard break.

    Parameters
    ----------
    current_line : str
        Line currently being emitted.
    next_line : str
        Immediately following line in the source text.

    Returns
    -------
    bool
        ``True`` when both lines are plain prose at the same blockquote depth.
    """
    current_quote = QUOTE_PREFIX_RE.match(current_line)
    next_quote = QUOTE_PREFIX_RE.match(next_line)

    if current_quote and next_quote:
        same_depth = current_quote.group("prefix").strip() == next_quote.group("prefix").strip()
        return (
            same_depth
            and _is_plain_prose_line(current_quote.group("rest"))
            and _is_plain_prose_line(next_quote.group("rest"))
        )

    if current_quote is None and next_quote is None:
        return _is_plain_prose_line(current_line) and _is_plain_prose_line(next_line)

    return False


def _preserve_line_breaks(source: str) -> str:
    """Convert meaningful single newlines into Markdown hard breaks.

    Prompt cards frequently contain line-oriented instructions where a single
    newline should stay visible. This pass appends two trailing spaces between
    consecutive prose lines while skipping fenced code blocks and active lists,
    because Qt's ``md4c`` parser splits list items on hard breaks.

    Parameters
    ----------
    source : str
        Raw Markdown source string.

    Returns
    -------
    str
        Markdown source ready for ``QTextDocument.setMarkdown()``.
    """
    lines = source.split("\n")
    output: list[str] = []
    fence_char = ""
    fence_length = 0
    in_list = False

    for index, line in enumerate(lines):
        if fence_char:
            output.append(line)
            close_pattern = rf"^ {{0,3}}{re.escape(fence_char)}{{{fence_length},}}[ \t]*$"
            if re.match(close_pattern, line):
                fence_char = ""
                fence_length = 0
            continue

        fence_open = FENCE_OPEN_RE.match(line)
        if fence_open:
            marker = fence_open.group("marker")
            fence_char = marker[0]
            fence_length = len(marker)
            in_list = False
            output.append(line)
            continue

        if not line.strip():
            in_list = False
            output.append(line)
            continue

        if LIST_ITEM_RE.match(line):
            in_list = True
            output.append(line)
            continue

        if STRUCTURAL_LINE_RE.match(line):
            in_list = False
            output.append(line)
            continue

        # Qt's md4c parser splits a list item into a new item on any hard break.
        if in_list:
            output.append(line)
            continue

        has_next_line = index + 1 < len(lines)
        if has_next_line and _should_insert_hard_break(line, lines[index + 1]):
            output.append(line.rstrip() + "  ")
            continue

        output.append(line)

    return "\n".join(output)


def _collect_code_runs(document: QTextDocument) -> list[tuple[str, list[QTextBlock]]]:
    """Group consecutive fenced code blocks that share a language label.

    Parameters
    ----------
    document : QTextDocument
        Parsed Markdown document.

    Returns
    -------
    list[tuple[str, list[QTextBlock]]]
        Ordered ``(language, blocks)`` pairs, splitting consecutive fences
        when their declared language changes.
    """
    runs: list[tuple[str, list[QTextBlock]]] = []
    current_language: str | None = None
    current_blocks: list[QTextBlock] = []

    block = document.begin()
    while block.isValid():
        block_format = block.blockFormat()
        is_code_fence = bool(block_format.stringProperty(QTextFormat.BlockCodeFence))

        if is_code_fence:
            language = block_format.stringProperty(QTextFormat.BlockCodeLanguage).strip().lower()
            if current_blocks and language != current_language:
                runs.append((current_language or "", current_blocks))
                current_blocks = []
            current_language = language
            current_blocks.append(block)
        elif current_blocks:
            runs.append((current_language or "", current_blocks))
            current_blocks = []
            current_language = None

        block = block.next()

    if current_blocks:
        runs.append((current_language or "", current_blocks))

    return runs


def _style_code_run(
    document: QTextDocument,
    blocks: list[QTextBlock],
    language: str,
    palette: RichTextPalette,
    code_font: QFont,
) -> None:
    """Apply container padding, monospace font, and syntax colors to one fence.

    Parameters
    ----------
    document : QTextDocument
        Target document owning ``blocks``.
    blocks : list[QTextBlock]
        Contiguous Qt blocks belonging to one fenced code block.
    language : str
        Normalized language label from the Markdown fence.
    palette : RichTextPalette
        Active theme-aware syntax and background colors.
    code_font : QFont
        Monospace font for code text.

    Returns
    -------
    None
    """
    base_format = QTextCharFormat()
    base_format.setFont(code_font)
    base_format.setForeground(palette.text)

    cursor = QTextCursor(document)
    line_spans: list[CodeLineSpan] = []
    text_offset = 0
    last_index = len(blocks) - 1

    for index, block in enumerate(blocks):
        block_format = block.blockFormat()
        # Allow long code lines to wrap cleanly inside narrow cards.
        block_format.setNonBreakableLines(False)
        block_format.setBackground(palette.code_bg)
        block_format.setLeftMargin(8.0)
        block_format.setRightMargin(8.0)
        block_format.setTopMargin(4.0 if index == 0 else 0.0)
        block_format.setBottomMargin(4.0 if index == last_index else 0.0)
        cursor.setPosition(block.position())
        cursor.setBlockFormat(block_format)

        line_length = len(block.text())
        if line_length:
            cursor.setPosition(block.position())
            cursor.setPosition(block.position() + line_length, QTextCursor.KeepAnchor)
            cursor.setCharFormat(base_format)

        line_spans.append(CodeLineSpan(text_offset, text_offset + line_length, block.position()))
        text_offset += line_length + 1

    full_source = "\n".join(block.text() for block in blocks)
    for token in tokenize_code(full_source, language):
        color = palette.syntax.get(token.kind)
        if color is None:
            continue

        token_format = QTextCharFormat()
        token_format.setForeground(color)
        if token.kind == "keyword":
            token_format.setFontWeight(QFont.DemiBold)
        elif token.kind == "comment":
            token_format.setFontItalic(True)

        for span in line_spans:
            if span.text_end <= token.start:
                continue
            if span.text_start >= token.end:
                break

            segment_start = max(token.start, span.text_start) - span.text_start
            segment_end = min(token.end, span.text_end) - span.text_start
            if segment_end > segment_start:
                cursor.setPosition(span.doc_position + segment_start)
                cursor.setPosition(span.doc_position + segment_end, QTextCursor.KeepAnchor)
                cursor.mergeCharFormat(token_format)


def _highlight_code_blocks(
    document: QTextDocument,
    palette: RichTextPalette,
    code_font: QFont,
) -> None:
    """Style and syntax-highlight every fenced code block in ``document``.

    Parameters
    ----------
    document : QTextDocument
        Parsed Markdown document to mutate in place.
    palette : RichTextPalette
        Active syntax and code background colors.
    code_font : QFont
        Monospace font applied to code blocks.

    Returns
    -------
    None
    """
    for language, blocks in _collect_code_runs(document):
        _style_code_run(document, blocks, language, palette, code_font)


def _list_indent_width(document: QTextDocument, body_font: QFont) -> float:
    """Compute a list indent wide enough to avoid clipping ordered markers.

    Parameters
    ----------
    document : QTextDocument
        Parsed Markdown document inspected for multi-digit ordered lists.
    body_font : QFont
        Base card body font used to measure marker glyph widths.

    Returns
    -------
    float
        List indent width in pixels passed to ``QTextDocument.setIndentWidth()``.
    """
    metrics = QFontMetricsF(body_font)
    sample_marker = "9."
    seen_list_ids: set[int] = set()

    block = document.begin()
    while block.isValid():
        text_list = block.textList()
        if text_list is not None:
            list_id = id(text_list)
            if list_id not in seen_list_ids:
                seen_list_ids.add(list_id)
                is_decimal = text_list.format().style().name == "ListDecimal"
                if is_decimal and text_list.count() >= 10:
                    sample_marker = "99."
                    break
        block = block.next()

    body_point_size = _font_point_size(body_font)
    # Leave space for Qt's built-in marker-to-text gap (~0.58 * pt) plus 4px left margin.
    marker_gap = max(8.0, body_point_size * 0.60)
    return float(int(metrics.horizontalAdvance(sample_marker) + marker_gap + 4.0))


def _style_tables(
    document: QTextDocument,
    body_point_size: float,
    palette: RichTextPalette,
    max_width: float,
) -> set[int]:
    """Constrain Markdown tables to the card width and style their cells.

    Parameters
    ----------
    document : QTextDocument
        Parsed Markdown document to mutate in place.
    body_point_size : float
        Base body font size in points.
    palette : RichTextPalette
        Active border and header fill colors.
    max_width : float
        Available card body width in pixels.

    Returns
    -------
    set[int]
        Block numbers belonging to table cells so block-margin styling can
        skip vertical paragraph spacing inside tables.
    """
    table_point_size = body_point_size * TABLE_FONT_SCALE
    table_block_numbers: set[int] = set()

    for frame in document.rootFrame().childFrames():
        if not isinstance(frame, QTextTable):
            continue

        column_count = max(1, frame.columns())
        table_format = QTextTableFormat()
        table_format.setBorder(0.75)
        table_format.setBorderBrush(palette.table_border)
        table_format.setBorderStyle(QTextFrameFormat.BorderStyle_Solid)
        table_format.setBorderCollapse(True)
        table_format.setCellPadding(max(2.5, body_point_size * 0.22))
        table_format.setCellSpacing(0.0)
        table_format.setTopMargin(3.0)
        table_format.setBottomMargin(3.0)
        table_format.setWidth(QTextLength(QTextLength.FixedLength, max(10.0, max_width - 2.0)))
        table_format.setColumnWidthConstraints(
            [
                QTextLength(QTextLength.PercentageLength, 100.0 / column_count)
                for _ in range(column_count)
            ]
        )
        frame.setFormat(table_format)

        for row in range(frame.rows()):
            for column in range(frame.columns()):
                cell = frame.cellAt(row, column)
                if row == 0:
                    cell_format = cell.format()
                    cell_format.setBackground(palette.table_header_bg)
                    cell.setFormat(cell_format)

                iterator = cell.begin()
                while not iterator.atEnd():
                    cell_block = iterator.currentBlock()
                    if cell_block.isValid():
                        table_block_numbers.add(cell_block.blockNumber())
                        text_length = len(cell_block.text())
                        if text_length:
                            cell_cursor = QTextCursor(cell_block)
                            cell_cursor.setPosition(
                                cell_block.position() + text_length,
                                QTextCursor.KeepAnchor,
                            )
                            cell_text_format = QTextCharFormat()
                            cell_text_format.setFontPointSize(table_point_size)
                            if row == 0:
                                cell_text_format.setFontWeight(QFont.DemiBold)
                            cell_cursor.mergeCharFormat(cell_text_format)
                    iterator += 1

    return table_block_numbers


def _style_heading_block(
    cursor: QTextCursor,
    block: QTextBlock,
    block_format: QTextBlockFormat,
    body_font: QFont,
    body_point_size: float,
    palette: RichTextPalette,
) -> None:
    """Apply exact relative sizing, weight, and spacing to a Markdown heading.

    Parameters
    ----------
    cursor : QTextCursor
        Reusable cursor positioned on ``document``.
    block : QTextBlock
        Heading block to style.
    block_format : QTextBlockFormat
        Mutable block format copied from ``block``.
    body_font : QFont
        Base body font supplying the family name.
    body_point_size : float
        Base body font size in points.
    palette : RichTextPalette
        Active heading foreground color.

    Returns
    -------
    None
    """
    heading_level = block_format.headingLevel()
    block_format.setTopMargin(body_point_size * 0.40 if block.blockNumber() > 0 else 0.0)
    block_format.setBottomMargin(body_point_size * 0.16)
    cursor.setPosition(block.position())
    cursor.setBlockFormat(block_format)

    scale = HEADING_SCALES.get(heading_level, 1.00)
    char_format = QTextCharFormat()
    char_format.setFontFamilies([body_font.family()])
    # Clear Qt's Markdown heading size adjustment so the explicit point size is exact.
    char_format.setProperty(QTextFormat.FontSizeAdjustment, 0)
    char_format.setFontPointSize(body_point_size * scale)
    char_format.setFontWeight(QFont.DemiBold)
    char_format.setForeground(palette.heading)

    cursor.setPosition(block.position())
    cursor.setBlockCharFormat(char_format)
    text_length = len(block.text())
    if text_length:
        cursor.setPosition(block.position())
        cursor.setPosition(block.position() + text_length, QTextCursor.KeepAnchor)
        cursor.mergeCharFormat(char_format)


def _style_inline_fragments(
    cursor: QTextCursor,
    block: QTextBlock,
    body_font: QFont,
    code_font: QFont,
    palette: RichTextPalette,
) -> None:
    """Style inline code spans and hyperlinks inside a non-heading block.

    Parameters
    ----------
    cursor : QTextCursor
        Reusable cursor positioned on ``document``.
    block : QTextBlock
        Paragraph, list item, blockquote, or table cell block.
    body_font : QFont
        Base card body font.
    code_font : QFont
        Monospace font for inline code fragments.
    palette : RichTextPalette
        Active inline code and link colors.

    Returns
    -------
    None
    """
    iterator = block.begin()
    while not iterator.atEnd():
        fragment = iterator.fragment()
        if fragment.isValid():
            fragment_format = fragment.charFormat()
            cursor.setPosition(fragment.position())
            cursor.setPosition(fragment.position() + fragment.length(), QTextCursor.KeepAnchor)

            updated_format = QTextCharFormat()
            if fragment_format.fontFixedPitch():
                updated_format.setFont(code_font)
                updated_format.setBackground(palette.inline_code_bg)
                updated_format.setForeground(palette.inline_code_fg)
            else:
                updated_format.setFontFamilies([body_font.family()])
                if fragment_format.isAnchor():
                    updated_format.setForeground(palette.link_fg)
            cursor.mergeCharFormat(updated_format)

        iterator += 1


def _style_blocks_and_decorations(
    document: SafeMarkdownDocument,
    body_font: QFont,
    code_font: QFont,
    palette: RichTextPalette,
    table_blocks: set[int],
) -> None:
    """Apply block spacing, headings, inline styling, and track decorations.

    Qt's built-in horizontal rules and blockquote borders ignore card theme
    colors, so this pass strips Qt's rule property and records exact block
    ranges on ``document`` for custom painting during ``draw_body()``.

    Parameters
    ----------
    document : SafeMarkdownDocument
        Parsed document whose non-code blocks are styled in place.
    body_font : QFont
        Base card body font.
    code_font : QFont
        Monospace font for inline code spans.
    palette : RichTextPalette
        Active typography and chrome colors.
    table_blocks : set[int]
        Block numbers inside Markdown tables that must keep zero bottom margin.

    Returns
    -------
    None
    """
    body_point_size = _font_point_size(body_font)
    paragraph_bottom_margin = body_point_size * 0.30
    list_item_bottom_margin = body_point_size * 0.12

    document.setIndentWidth(_list_indent_width(document, body_font))
    cursor = QTextCursor(document)

    blockquote_runs: list[BlockquoteSpan] = []
    rule_blocks: list[int] = []
    open_quotes: dict[int, int] = {}

    def close_quotes_above(active_depth: int, closing_block: int) -> None:
        for depth in sorted(list(open_quotes.keys()), reverse=True):
            if depth > active_depth:
                start_block = open_quotes.pop(depth)
                blockquote_runs.append(BlockquoteSpan(depth, start_block, closing_block))

    previous_block = 0
    block = document.begin()
    while block.isValid():
        block_format = block.blockFormat()
        block_number = block.blockNumber()

        if block_format.stringProperty(QTextFormat.BlockCodeFence):
            close_quotes_above(0, previous_block)
            previous_block = block_number
            block = block.next()
            continue

        if block_format.hasProperty(QTextFormat.BlockTrailingHorizontalRulerWidth):
            close_quotes_above(0, previous_block)
            block_format.clearProperty(QTextFormat.BlockTrailingHorizontalRulerWidth)
            block_format.setTopMargin(4.0)
            block_format.setBottomMargin(4.0)
            block_format.setLineHeight(6.0, QTextBlockFormat.FixedHeight.value)
            cursor.setPosition(block.position())
            cursor.setBlockFormat(block_format)
            rule_blocks.append(block_number)
            previous_block = block_number
            block = block.next()
            continue

        quote_depth = block_format.intProperty(QTextFormat.BlockQuoteLevel)
        close_quotes_above(quote_depth, previous_block)
        if quote_depth > 0:
            for depth in range(1, quote_depth + 1):
                open_quotes.setdefault(depth, block_number)
            block_format.setLeftMargin(BLOCKQUOTE_STEP_PX * quote_depth)
            block_format.setRightMargin(0.0)

        if block_format.headingLevel() > 0:
            _style_heading_block(
                cursor,
                block,
                block_format,
                body_font,
                body_point_size,
                palette,
            )
        else:
            block_format.setTopMargin(0.0)
            if block_number in table_blocks:
                block_format.setBottomMargin(0.0)
            elif block.textList() is not None:
                block_format.setBottomMargin(list_item_bottom_margin)
            else:
                block_format.setBottomMargin(paragraph_bottom_margin)

            cursor.setPosition(block.position())
            cursor.setBlockFormat(block_format)
            _style_inline_fragments(cursor, block, body_font, code_font, palette)

        previous_block = block_number
        block = block.next()

    close_quotes_above(0, previous_block)
    document.blockquote_runs = blockquote_runs
    document.rule_blocks = rule_blocks


def _last_clean_line_bottom(document: QTextDocument, max_height: float) -> float:
    """Find the lowest line bottom that fits cleanly inside ``max_height``.

    Parameters
    ----------
    document : QTextDocument
        Laid-out document whose visual lines are inspected.
    max_height : float
        Available vertical height in pixels above the overflow ellipsis.

    Returns
    -------
    float
        Clip height in pixels that avoids slicing through a line of text.
    """
    clean_bottom = 0.0
    document_layout = document.documentLayout()

    block = document.begin()
    while block.isValid():
        block_top = document_layout.blockBoundingRect(block).top()
        block_layout = block.layout()
        if block_top <= max_height:
            for line_index in range(block_layout.lineCount()):
                line = block_layout.lineAt(line_index)
                line_bottom = block_top + line.position().y() + line.height()
                if line_bottom <= max_height:
                    clean_bottom = max(clean_bottom, line_bottom)
        block = block.next()

    return clean_bottom if clean_bottom > 0 else max_height


def _draw_decorations(
    painter: QPainter,
    document: SafeMarkdownDocument,
    palette: RichTextPalette,
    width: float,
) -> None:
    """Paint custom blockquote vertical bars and horizontal divider rules.

    Parameters
    ----------
    painter : QPainter
        Active painter translated into document coordinates.
    document : SafeMarkdownDocument
        Styled document carrying ``blockquote_runs`` and ``rule_blocks``.
    palette : RichTextPalette
        Active chrome colors.
    width : float
        Document width in pixels for horizontal rules.

    Returns
    -------
    None
    """
    document_layout = document.documentLayout()

    if document.blockquote_runs:
        bar_pen = QPen(palette.blockquote_border, 2.0)
        bar_pen.setCapStyle(Qt.RoundCap)
        painter.setPen(bar_pen)
        for span in document.blockquote_runs:
            start_rect = document_layout.blockBoundingRect(
                document.findBlockByNumber(span.start_block)
            )
            end_rect = document_layout.blockBoundingRect(
                document.findBlockByNumber(span.end_block)
            )
            bar_x = (span.depth - 1) * BLOCKQUOTE_STEP_PX + 2.0
            painter.drawLine(
                int(round(bar_x)),
                int(round(start_rect.top() + 2.0)),
                int(round(bar_x)),
                int(round(end_rect.bottom() - 2.0)),
            )

    if document.rule_blocks:
        painter.setPen(QPen(palette.rule_color, 1.0))
        for block_number in document.rule_blocks:
            rule_rect = document_layout.blockBoundingRect(
                document.findBlockByNumber(block_number)
            )
            mid_y = (rule_rect.top() + rule_rect.bottom()) * 0.5
            painter.drawLine(0, int(round(mid_y)), int(round(width)), int(round(mid_y)))


class RichTextCache:
    """Bounded LRU cache for parsed, styled, and highlighted QTextDocuments.

    Attributes
    ----------
    max_docs : int
        Maximum number of laid-out documents kept in memory.
    """

    def __init__(self, max_docs: int = MAX_CACHED_DOCUMENTS):
        """Initialize an empty document cache.

        Parameters
        ----------
        max_docs : int, optional
            Upper bound on cached ``(document, palette)`` entries.
        """
        self.max_docs = max_docs
        self._docs: OrderedDict[tuple, tuple[SafeMarkdownDocument, RichTextPalette]] = OrderedDict()

    def build_document(
        self,
        source: str,
        body_font: QFont,
        palette: RichTextPalette,
        width: float,
    ) -> SafeMarkdownDocument:
        """Parse Markdown and run all styling passes for a target card width.

        Parameters
        ----------
        source : str
            Raw card Markdown source.
        body_font : QFont
            Base card body font.
        palette : RichTextPalette
            Theme-aware rich-text colors.
        width : float
            Layout width in pixels.

        Returns
        -------
        SafeMarkdownDocument
            Laid-out document ready for painting.
        """
        document = SafeMarkdownDocument()
        document.setDocumentMargin(0.0)
        document.setDefaultFont(body_font)

        text_option = document.defaultTextOption()
        text_option.setWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        document.setDefaultTextOption(text_option)

        prepared_markdown = _preserve_line_breaks(source)
        document.setMarkdown(
            prepared_markdown,
            QTextDocument.MarkdownDialectGitHub | QTextDocument.MarkdownNoHTML,
        )

        body_point_size = _font_point_size(body_font)
        code_font = _code_font_for(body_font)

        _highlight_code_blocks(document, palette, code_font)
        table_blocks = _style_tables(document, body_point_size, palette, width)
        _style_blocks_and_decorations(document, body_font, code_font, palette, table_blocks)
        document.setTextWidth(width)

        return document

    def get_document(
        self,
        source: str,
        body_font: QFont,
        theme,
        selected: bool,
        width: float,
    ) -> tuple[SafeMarkdownDocument, RichTextPalette]:
        """Return a cached document matching source, font, width, and theme.

        Parameters
        ----------
        source : str
            Raw card Markdown source.
        body_font : QFont
            Base card body font.
        theme : ThemeColors
            Active overlay theme.
        selected : bool
            Whether the card is currently selected.
        width : float
            Target card body width in pixels.

        Returns
        -------
        tuple[SafeMarkdownDocument, RichTextPalette]
            Cached document and the resolved palette used to build it.
        """
        palette = RichTextPalette.from_theme(theme, selected)
        width_px = max(1, int(width))
        cache_key = (
            source,
            body_font.family(),
            body_font.pointSizeF(),
            width_px,
            palette.cache_key,
        )

        if cache_key in self._docs:
            self._docs.move_to_end(cache_key)
            return self._docs[cache_key]

        document = self.build_document(source, body_font, palette, float(width_px))
        entry = (document, palette)
        _lru_put(self._docs, cache_key, entry, self.max_docs)

        return entry

    def draw_body(
        self,
        painter: QPainter,
        source: str,
        rect: QRectF,
        body_font: QFont,
        theme,
        selected: bool,
        scroll_y: float = 0.0,
        show_ellipsis: bool = True,
    ) -> float:
        """Draw a card body inside ``rect`` and return full document height.

        Parameters
        ----------
        painter : QPainter
            Active painter targeting the card or preview surface.
        source : str
            Raw card Markdown source.
        rect : QRectF
            Destination bounding rectangle in painter coordinates.
        body_font : QFont
            Base card body font.
        theme : ThemeColors
            Active overlay theme.
        selected : bool
            Whether the card is currently selected.
        scroll_y : float, optional
            Vertical scroll offset in pixels used by the editor preview.
        show_ellipsis : bool, optional
            Clip to whole lines and paint a trailing ellipsis when overflowing.

        Returns
        -------
        float
            Full laid-out document height in pixels.
        """
        if rect.width() <= 1 or rect.height() <= 1:
            return 0.0

        document, palette = self.get_document(source, body_font, theme, selected, rect.width())
        full_height = document.size().height()
        overflows = show_ellipsis and scroll_y <= 0.0 and full_height > rect.height() + 0.5

        clip_height = rect.height()
        if overflows:
            ellipsis_height = QFontMetricsF(body_font).lineSpacing()
            clip_height = _last_clean_line_bottom(document, max(0.0, rect.height() - ellipsis_height))

        painter.save()
        painter.setClipRect(QRectF(rect.left(), rect.top(), rect.width(), clip_height))
        painter.translate(rect.left(), rect.top() - scroll_y)

        context = QAbstractTextDocumentLayout.PaintContext()
        context.clip = QRectF(0.0, max(0.0, scroll_y), rect.width(), clip_height)
        context.palette.setColor(QPalette.Text, palette.text)
        document.documentLayout().draw(painter, context)
        _draw_decorations(painter, document, palette, rect.width())
        painter.restore()

        if overflows:
            ellipsis_rect = QRectF(
                rect.left(),
                rect.top() + clip_height,
                rect.width(),
                max(0.0, rect.bottom() - (rect.top() + clip_height)),
            )
            painter.setPen(QPen(palette.overflow_fg))
            painter.setFont(body_font)
            painter.drawText(ellipsis_rect, Qt.AlignLeft | Qt.AlignTop, "…")

        return full_height
