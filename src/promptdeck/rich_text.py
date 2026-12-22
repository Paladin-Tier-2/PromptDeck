"""Cached QTextDocument Markdown and syntax-highlighting renderer."""

import re
from collections import OrderedDict
from dataclasses import dataclass

from PySide6.QtCore import QRectF, Qt, QUrl
from PySide6.QtGui import (
    QAbstractTextDocumentLayout,
    QColor,
    QFont,
    QFontMetricsF,
    QPainter,
    QPalette,
    QPen,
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

_MAX_DOC_CACHE = 128

_FENCE_OPEN_RE = re.compile(r"^ {0,3}(?P<marker>`{3,}|~{3,})(?P<info>[^\n]*)$")
_STRUCTURAL_LINE_RE = re.compile(
    r"^ {0,3}(?:"
    r"#{1,6}(?:\s|$)"
    r"|(?:-{3,}|\*{3,}|_{3,})[ \t]*$"
    r"|[-*+](?:\s|$)"
    r"|\d+[.)](?:\s|$)"
    r"|\|.*"
    r"|```|~~~"
    r")"
)
_QUOTE_PREFIX_RE = re.compile(r"^(?P<prefix>(?:\s*>\s?)+)(?P<rest>.*)$")
_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")

_LANG_ALIASES = {
    "py": "python",
    "python": "python",
    "python3": "python",
    "sh": "shell",
    "bash": "shell",
    "zsh": "shell",
    "fish": "shell",
    "shell": "shell",
    "console": "shell",
    "c": "clike",
    "h": "clike",
    "cpp": "clike",
    "c++": "clike",
    "cc": "clike",
    "cxx": "clike",
    "hpp": "clike",
    "rs": "clike",
    "rust": "clike",
    "go": "clike",
    "java": "clike",
    "js": "clike",
    "javascript": "clike",
    "ts": "clike",
    "typescript": "clike",
    "css": "clike",
    "json": "config",
    "toml": "config",
    "yaml": "config",
    "yml": "config",
    "ini": "config",
    "cfg": "config",
    "tex": "latex",
    "latex": "latex",
    "sql": "sql",
}

_KEYWORDS = {
    "python": (
        "and|as|assert|async|await|break|class|continue|def|del|elif|else|except|"
        "False|finally|for|from|global|if|import|in|is|lambda|None|nonlocal|not|"
        "or|pass|raise|return|True|try|while|with|yield|match|case"
    ),
    "shell": (
        "if|then|elif|else|fi|for|in|do|done|while|until|case|esac|function|"
        "return|exit|local|export|unset|set|trap|readonly|shift|true|false"
    ),
    "clike": (
        "auto|bool|break|case|catch|char|class|const|constexpr|continue|default|"
        "delete|do|double|else|enum|export|extern|false|float|fn|for|func|if|"
        "impl|import|in|int|interface|let|long|match|mod|mut|namespace|new|null|"
        "nullptr|package|private|pub|public|return|self|short|signed|sizeof|"
        "static|struct|switch|template|this|throw|trait|true|try|type|typedef|"
        "typename|unsigned|use|using|var|virtual|void|while|yield|async|await"
    ),
    "config": "true|false|null|yes|no|on|off",
    "sql": (
        "SELECT|FROM|WHERE|INSERT|INTO|VALUES|UPDATE|SET|DELETE|CREATE|TABLE|"
        "DROP|ALTER|JOIN|LEFT|RIGHT|INNER|OUTER|ON|GROUP|BY|ORDER|LIMIT|AS|AND|"
        "OR|NOT|NULL|DISTINCT|HAVING|UNION|INDEX"
    ),
}

_TOKEN_RES = {
    "python": re.compile(
        r"(?P<comment>#[^\n]*)"
        r"|(?P<string>\"\"\"[\s\S]*?\"\"\"|'''[\s\S]*?'''|\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*')"
        r"|(?P<decorator>@[A-Za-z_]\w*)"
        rf"|(?P<keyword>\b(?:{_KEYWORDS['python']})\b)"
        r"|(?P<number>\b(?:0[xXbBoO][\da-fA-F_]+|\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\b)"
        r"|(?P<func>\b[A-Za-z_]\w*(?=\s*\())"
    ),
    "clike": re.compile(
        r"(?P<comment>//[^\n]*|/\*[\s\S]*?\*/)"
        r"|(?P<string>\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)"
        rf"|(?P<keyword>\b(?:{_KEYWORDS['clike']})\b)"
        r"|(?P<type>\b[A-Z][A-Za-z0-9_]*\b)"
        r"|(?P<number>\b(?:0[xXbBoO][\da-fA-F]+|\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\b)"
        r"|(?P<func>\b[A-Za-z_]\w*(?=\s*\())"
    ),
    "shell": re.compile(
        r"(?P<comment>#[^\n]*)"
        r"|(?P<string>\"(?:\\.|[^\"\\])*\"|'[^']*')"
        r"|(?P<var>\$(?:\{[^}]+\}|[A-Za-z_]\w*|\d|[?!@#$*]))"
        rf"|(?P<keyword>\b(?:{_KEYWORDS['shell']})\b)"
        r"|(?P<number>\b\d+(?:\.\d+)?\b)"
    ),
    "config": re.compile(
        r"(?P<comment>#[^\n]*)"
        r"|(?P<string>\"(?:\\.|[^\"\\])*\"|'[^']*')"
        r"|(?P<key>^\s*[A-Za-z0-9_.-]+(?=\s*[:=]))"
        rf"|(?P<keyword>\b(?:{_KEYWORDS['config']})\b)"
        r"|(?P<number>\b\d+(?:\.\d+)?\b)",
        re.MULTILINE,
    ),
    "latex": re.compile(
        r"(?P<comment>%[^\n]*)"
        r"|(?P<keyword>\\[A-Za-z@]+)"
        r"|(?P<number>\b\d+(?:\.\d+)?\b)"
    ),
    "sql": re.compile(
        r"(?P<comment>--[^\n]*|/\*[\s\S]*?\*/)"
        r"|(?P<string>'(?:''|[^'])*')"
        rf"|(?P<keyword>\b(?:{_KEYWORDS['sql']})\b)"
        r"|(?P<number>\b\d+(?:\.\d+)?\b)",
        re.IGNORECASE,
    ),
    "generic": re.compile(
        r"(?P<comment>(?:#|//)[^\n]*)"
        r"|(?P<string>\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*')"
        r"|(?P<number>\b\d+(?:\.\d+)?\b)"
    ),
}

_HEADING_SCALES = {1: 1.18, 2: 1.10}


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
        """Return a hashable key representing this palette."""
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
        dark_text = _relative_luminance(base_text) < 0.35

        if dark_text:
            code_bg = QColor(0, 0, 0, 26)
            inline_code_bg = QColor(0, 0, 0, 22)
            inline_code_fg = QColor("#0b2239")
            table_border = QColor(0, 0, 0, 62)
            table_header_bg = QColor(0, 0, 0, 30)
            blockquote_border = QColor(0, 0, 0, 90)
            rule_color = QColor(0, 0, 0, 68)
            heading = QColor(base_text)
            overflow_fg = QColor(0, 0, 0, 175)
            link_fg = QColor("#072a4f")
            syntax = {
                "keyword": QColor("#0a2e5c"),
                "string": QColor("#113d29"),
                "comment": QColor("#262f3b"),
                "number": QColor("#5e1f0c"),
                "type": QColor("#35136e"),
                "func": QColor("#083644"),
                "decorator": QColor("#3b0764"),
                "var": QColor("#631515"),
                "key": QColor("#083644"),
            }
        else:
            code_bg = QColor(255, 255, 255, 20)
            inline_code_bg = QColor(255, 255, 255, 24)
            inline_code_fg = QColor("#e2f1ff")
            table_border = theme.alpha(theme.muted, 150)
            table_header_bg = QColor(255, 255, 255, 24)
            blockquote_border = theme.alpha(base_text, 115)
            rule_color = theme.alpha(theme.muted, 140)
            heading = QColor(base_text)
            overflow_fg = theme.alpha(base_text, 175)
            link_fg = QColor("#7dd3fc")
            syntax = {
                "keyword": QColor("#7dd3fc"),
                "string": QColor("#86efac"),
                "comment": QColor("#a3b3c6"),
                "number": QColor("#fdba74"),
                "type": QColor("#c4b5fd"),
                "func": QColor("#67e8f9"),
                "decorator": QColor("#f0abfc"),
                "var": QColor("#fca5a5"),
                "key": QColor("#93c5fd"),
            }

        return cls(
            text=QColor(base_text),
            heading=heading,
            code_bg=code_bg,
            inline_code_bg=inline_code_bg,
            inline_code_fg=inline_code_fg,
            table_border=table_border,
            table_header_bg=table_header_bg,
            blockquote_border=blockquote_border,
            rule_color=rule_color,
            overflow_fg=overflow_fg,
            link_fg=link_fg,
            syntax=syntax,
        )


def _relative_luminance(color: QColor) -> float:
    def linear(channel: int) -> float:
        norm = channel / 255.0
        return norm / 12.92 if norm <= 0.04045 else ((norm + 0.055) / 1.055) ** 2.4

    return (
        0.2126 * linear(color.red())
        + 0.7152 * linear(color.green())
        + 0.0722 * linear(color.blue())
    )


def _lru_put(cache: OrderedDict, key, value, max_size: int) -> None:
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > max_size:
        cache.popitem(last=False)


def _is_plain_prose_line(line: str) -> bool:
    return bool(line.strip()) and _STRUCTURAL_LINE_RE.match(line) is None


def _preserve_line_breaks(source: str) -> str:
    """Turn meaningful single newlines into Markdown hard breaks outside code and lists."""
    lines = source.split("\n")
    out: list[str] = []
    fence_char = ""
    fence_len = 0
    in_list = False

    for idx, line in enumerate(lines):
        if fence_char:
            out.append(line)
            close_match = re.match(rf"^ {{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*$", line)
            if close_match:
                fence_char = ""
                fence_len = 0
            continue

        open_match = _FENCE_OPEN_RE.match(line)
        if open_match:
            marker = open_match.group("marker")
            fence_char = marker[0]
            fence_len = len(marker)
            in_list = False
            out.append(line)
            continue

        if not line.strip():
            in_list = False
            out.append(line)
            continue

        if _LIST_ITEM_RE.match(line):
            in_list = True
            out.append(line)
            continue

        if _STRUCTURAL_LINE_RE.match(line):
            in_list = False
            out.append(line)
            continue

        # Qt's md4c parser splits a list item into a new item on any hard break.
        if in_list:
            out.append(line)
            continue

        if idx + 1 < len(lines):
            nxt = lines[idx + 1]
            cur_quote = _QUOTE_PREFIX_RE.match(line)
            nxt_quote = _QUOTE_PREFIX_RE.match(nxt)
            if cur_quote and nxt_quote:
                if (
                    cur_quote.group("prefix").strip() == nxt_quote.group("prefix").strip()
                    and _is_plain_prose_line(cur_quote.group("rest"))
                    and _is_plain_prose_line(nxt_quote.group("rest"))
                ):
                    out.append(line.rstrip() + "  ")
                    continue
            elif (
                cur_quote is None
                and nxt_quote is None
                and _is_plain_prose_line(line)
                and _is_plain_prose_line(nxt)
            ):
                out.append(line.rstrip() + "  ")
                continue

        out.append(line)

    return "\n".join(out)


class SafeMarkdownDocument(QTextDocument):
    """QTextDocument that unconditionally blocks all external resource loads."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setBaseUrl(QUrl())
        self.blockquote_runs: list[tuple[int, int, int]] = []
        self.rule_blocks: list[int] = []

    def loadResource(self, resource_type: int, name: QUrl):
        """Deny every external or local resource request."""
        return None


def _code_font_for(body_font: QFont) -> QFont:
    body_pt = body_font.pointSizeF()
    if body_pt <= 0:
        body_pt = float(max(1, body_font.pointSize()))

    font = QFont()
    font.setFamilies(["JetBrains Mono", "Monospace"])
    font.setStyleHint(QFont.Monospace)
    font.setFixedPitch(True)
    font.setPointSizeF(body_pt * 0.90)
    return font


def _highlight_code_blocks(
    doc: QTextDocument,
    palette: RichTextPalette,
    code_font: QFont,
) -> None:
    block = doc.begin()
    code_run: list = []

    def flush_run(blocks: list) -> None:
        if not blocks:
            return

        raw_lang = blocks[0].blockFormat().stringProperty(QTextFormat.BlockCodeLanguage).strip().lower()
        family = _LANG_ALIASES.get(raw_lang, "generic")
        regex = _TOKEN_RES[family]
        full_text = "\n".join(b.text() for b in blocks)

        base_fmt = QTextCharFormat()
        base_fmt.setFont(code_font)
        base_fmt.setForeground(palette.text)

        cursor = QTextCursor(doc)
        offsets: list[tuple[int, int, int]] = []
        running = 0
        for idx, b in enumerate(blocks):
            bf = b.blockFormat()
            bf.setNonBreakableLines(False)
            bf.setBackground(palette.code_bg)
            bf.setLeftMargin(8.0)
            bf.setRightMargin(8.0)
            bf.setTopMargin(4.0 if idx == 0 else 0.0)
            bf.setBottomMargin(4.0 if idx == len(blocks) - 1 else 0.0)
            cursor.setPosition(b.position())
            cursor.setBlockFormat(bf)

            text_len = len(b.text())
            if text_len:
                cursor.setPosition(b.position())
                cursor.setPosition(b.position() + text_len, QTextCursor.KeepAnchor)
                cursor.setCharFormat(base_fmt)
            offsets.append((running, running + text_len, b.position()))
            running += text_len + 1

        if not full_text:
            return

        for match in regex.finditer(full_text):
            kind = match.lastgroup
            color = palette.syntax.get(kind) if kind else None
            if color is None:
                continue

            fmt = QTextCharFormat()
            fmt.setForeground(color)
            if kind == "keyword":
                fmt.setFontWeight(QFont.DemiBold)
            elif kind == "comment":
                fmt.setFontItalic(True)

            m_start, m_end = match.start(), match.end()
            for r_start, r_end, doc_pos in offsets:
                if r_end <= m_start:
                    continue
                if r_start >= m_end:
                    break
                seg_start = max(m_start, r_start) - r_start
                seg_end = min(m_end, r_end) - r_start
                if seg_end > seg_start:
                    cursor.setPosition(doc_pos + seg_start)
                    cursor.setPosition(doc_pos + seg_end, QTextCursor.KeepAnchor)
                    cursor.mergeCharFormat(fmt)

    current_lang: str | None = None
    while block.isValid():
        bf = block.blockFormat()
        if bf.stringProperty(QTextFormat.BlockCodeFence):
            lang = bf.stringProperty(QTextFormat.BlockCodeLanguage).strip().lower()
            if code_run and lang != current_lang:
                flush_run(code_run)
                code_run = []
            current_lang = lang
            code_run.append(block)
        else:
            flush_run(code_run)
            code_run = []
            current_lang = None
        block = block.next()
    flush_run(code_run)


def _list_indent_width(doc: QTextDocument, body_font: QFont) -> float:
    fm = QFontMetricsF(body_font)
    sample_marker = "9."
    seen_lists: set[int] = set()
    block = doc.begin()
    while block.isValid():
        text_list = block.textList()
        if text_list is not None:
            list_id = id(text_list)
            if list_id not in seen_lists:
                seen_lists.add(list_id)
                if text_list.format().style().name == "ListDecimal" and text_list.count() >= 10:
                    sample_marker = "99."
                    break
        block = block.next()

    body_pt = body_font.pointSizeF()
    if body_pt <= 0:
        body_pt = float(max(1, body_font.pointSize()))
    # Leave space for Qt's built-in marker-to-text gap (~0.58 * pt) plus 3px left margin.
    marker_gap = max(8.0, body_pt * 0.60)
    return float(int(fm.horizontalAdvance(sample_marker) + marker_gap + 4.0))


def _style_tables_and_blocks(
    doc: SafeMarkdownDocument,
    body_font: QFont,
    code_font: QFont,
    palette: RichTextPalette,
    max_width: float,
) -> None:
    body_pt = body_font.pointSizeF()
    if body_pt <= 0:
        body_pt = float(max(1, body_font.pointSize()))

    heading_top_margin = body_pt * 0.40
    paragraph_bottom_margin = body_pt * 0.30
    list_item_bottom_margin = body_pt * 0.12
    table_pt = body_pt * 0.90
    doc.setIndentWidth(_list_indent_width(doc, body_font))
    cursor = QTextCursor(doc)
    table_block_numbers: set[int] = set()

    for frame in doc.rootFrame().childFrames():
        if not isinstance(frame, QTextTable):
            continue

        cols = max(1, frame.columns())
        tf = QTextTableFormat()
        tf.setBorder(0.75)
        tf.setBorderBrush(palette.table_border)
        tf.setBorderStyle(QTextFrameFormat.BorderStyle_Solid)
        tf.setBorderCollapse(True)
        tf.setCellPadding(max(2.5, body_pt * 0.22))
        tf.setCellSpacing(0.0)
        tf.setTopMargin(3.0)
        tf.setBottomMargin(3.0)
        tf.setWidth(QTextLength(QTextLength.FixedLength, max(10.0, max_width - 2.0)))
        tf.setColumnWidthConstraints(
            [QTextLength(QTextLength.PercentageLength, 100.0 / cols) for _ in range(cols)]
        )
        frame.setFormat(tf)

        for row in range(frame.rows()):
            for col in range(frame.columns()):
                cell = frame.cellAt(row, col)
                if row == 0:
                    cell_fmt = cell.format()
                    cell_fmt.setBackground(palette.table_header_bg)
                    cell.setFormat(cell_fmt)
                it = cell.begin()
                while not it.atEnd():
                    b = it.currentBlock()
                    if b.isValid():
                        table_block_numbers.add(b.blockNumber())
                        b_len = len(b.text())
                        if b_len:
                            c_cur = QTextCursor(b)
                            c_cur.setPosition(b.position() + b_len, QTextCursor.KeepAnchor)
                            cell_text_fmt = QTextCharFormat()
                            cell_text_fmt.setFontPointSize(table_pt)
                            if row == 0:
                                cell_text_fmt.setFontWeight(QFont.DemiBold)
                            c_cur.mergeCharFormat(cell_text_fmt)
                    it += 1

    blockquote_runs: list[tuple[int, int, int]] = []
    rule_blocks: list[int] = []
    open_quotes: dict[int, int] = {}

    def close_quotes_above(level: int, end_bnum: int) -> None:
        for depth in sorted(list(open_quotes.keys()), reverse=True):
            if depth > level:
                blockquote_runs.append((depth, open_quotes.pop(depth), end_bnum))

    prev_bnum = 0
    block = doc.begin()
    while block.isValid():
        bf = block.blockFormat()
        bnum = block.blockNumber()

        if bf.stringProperty(QTextFormat.BlockCodeFence):
            close_quotes_above(0, prev_bnum)
            prev_bnum = bnum
            block = block.next()
            continue

        if bf.hasProperty(QTextFormat.BlockTrailingHorizontalRulerWidth):
            close_quotes_above(0, prev_bnum)
            bf.clearProperty(QTextFormat.BlockTrailingHorizontalRulerWidth)
            bf.setTopMargin(4.0)
            bf.setBottomMargin(4.0)
            bf.setLineHeight(6.0, QTextBlockFormat.FixedHeight.value)
            cursor.setPosition(block.position())
            cursor.setBlockFormat(bf)
            rule_blocks.append(bnum)
            prev_bnum = bnum
            block = block.next()
            continue

        quote_level = bf.intProperty(QTextFormat.BlockQuoteLevel)
        close_quotes_above(quote_level, prev_bnum)
        if quote_level > 0:
            for depth in range(1, quote_level + 1):
                open_quotes.setdefault(depth, bnum)
            bf.setLeftMargin(10.0 * quote_level)
            bf.setRightMargin(0.0)

        level = bf.headingLevel()
        in_table = bnum in table_block_numbers
        in_list = block.textList() is not None
        if level > 0:
            bf.setTopMargin(heading_top_margin if bnum > 0 else 0.0)
            bf.setBottomMargin(body_pt * 0.16)
            cursor.setPosition(block.position())
            cursor.setBlockFormat(bf)

            scale = _HEADING_SCALES.get(level, 1.00)
            fmt = QTextCharFormat()
            fmt.setFontFamilies([body_font.family()])
            # Clear Qt's Markdown heading size adjustment so point size is exact.
            fmt.setProperty(QTextFormat.FontSizeAdjustment, 0)
            fmt.setFontPointSize(body_pt * scale)
            fmt.setFontWeight(QFont.DemiBold)
            fmt.setForeground(palette.heading)
            cursor.setPosition(block.position())
            cursor.setBlockCharFormat(fmt)
            text_len = len(block.text())
            if text_len:
                cursor.setPosition(block.position())
                cursor.setPosition(block.position() + text_len, QTextCursor.KeepAnchor)
                cursor.mergeCharFormat(fmt)
        else:
            bf.setTopMargin(0.0)
            if in_table:
                bf.setBottomMargin(0.0)
            elif in_list:
                bf.setBottomMargin(list_item_bottom_margin)
            else:
                bf.setBottomMargin(paragraph_bottom_margin)
            cursor.setPosition(block.position())
            cursor.setBlockFormat(bf)

            it = block.begin()
            while not it.atEnd():
                frag = it.fragment()
                if frag.isValid():
                    frag_fmt = frag.charFormat()
                    cursor.setPosition(frag.position())
                    cursor.setPosition(frag.position() + frag.length(), QTextCursor.KeepAnchor)
                    if frag_fmt.fontFixedPitch():
                        fmt = QTextCharFormat()
                        fmt.setFont(code_font)
                        fmt.setBackground(palette.inline_code_bg)
                        fmt.setForeground(palette.inline_code_fg)
                        cursor.mergeCharFormat(fmt)
                    else:
                        fmt = QTextCharFormat()
                        fmt.setFontFamilies([body_font.family()])
                        if frag_fmt.isAnchor():
                            fmt.setForeground(palette.link_fg)
                        cursor.mergeCharFormat(fmt)
                it += 1

        prev_bnum = bnum
        block = block.next()

    close_quotes_above(0, prev_bnum)

    doc.blockquote_runs = blockquote_runs
    doc.rule_blocks = rule_blocks


def _last_clean_line_bottom(doc: QTextDocument, max_height: float) -> float:
    bottom = 0.0
    doc_layout = doc.documentLayout()
    block = doc.begin()
    while block.isValid():
        pos_y = doc_layout.blockBoundingRect(block).top()
        layout = block.layout()
        if pos_y <= max_height:
            for i in range(layout.lineCount()):
                line = layout.lineAt(i)
                line_bottom = pos_y + line.position().y() + line.height()
                if line_bottom <= max_height:
                    bottom = max(bottom, line_bottom)
        block = block.next()
    return bottom if bottom > 0 else max_height


class RichTextCache:
    """Bounded cache for parsed, styled, and highlighted QTextDocuments."""

    def __init__(self, max_docs: int = _MAX_DOC_CACHE):
        self.max_docs = max_docs
        self._docs: OrderedDict[tuple, tuple[SafeMarkdownDocument, RichTextPalette]] = OrderedDict()

    def build_document(
        self,
        source: str,
        body_font: QFont,
        palette: RichTextPalette,
        width: float,
    ) -> SafeMarkdownDocument:
        """Parse Markdown and build a styled, wrapped document."""
        doc = SafeMarkdownDocument()
        doc.setDocumentMargin(0.0)
        doc.setDefaultFont(body_font)

        option = doc.defaultTextOption()
        option.setWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        doc.setDefaultTextOption(option)

        prepared = _preserve_line_breaks(source)
        doc.setMarkdown(
            prepared,
            QTextDocument.MarkdownDialectGitHub | QTextDocument.MarkdownNoHTML,
        )

        code_font = _code_font_for(body_font)
        _highlight_code_blocks(doc, palette, code_font)
        _style_tables_and_blocks(doc, body_font, code_font, palette, width)
        doc.setTextWidth(width)
        return doc

    def get_document(
        self,
        source: str,
        body_font: QFont,
        theme,
        selected: bool,
        width: float,
    ) -> tuple[SafeMarkdownDocument, RichTextPalette]:
        """Return a cached document matching source, font, width, and theme."""
        palette = RichTextPalette.from_theme(theme, selected)
        width_px = max(1, int(width))
        key = (
            source,
            body_font.family(),
            body_font.pointSizeF(),
            width_px,
            palette.cache_key,
        )
        if key in self._docs:
            self._docs.move_to_end(key)
            return self._docs[key]

        doc = self.build_document(source, body_font, palette, float(width_px))
        entry = (doc, palette)
        _lru_put(self._docs, key, entry, self.max_docs)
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
        """Draw a card body inside ``rect`` and return full document height."""
        if rect.width() <= 1 or rect.height() <= 1:
            return 0.0

        doc, palette = self.get_document(source, body_font, theme, selected, rect.width())
        full_height = doc.size().height()
        overflows = show_ellipsis and scroll_y <= 0.0 and full_height > rect.height() + 0.5
        clip_h = rect.height()
        if overflows:
            ellipsis_h = QFontMetricsF(body_font).lineSpacing()
            clip_h = _last_clean_line_bottom(doc, max(0.0, rect.height() - ellipsis_h))

        painter.save()
        painter.setClipRect(QRectF(rect.left(), rect.top(), rect.width(), clip_h))
        painter.translate(rect.left(), rect.top() - scroll_y)
        clip_rect = QRectF(0.0, max(0.0, scroll_y), rect.width(), clip_h)

        doc_layout = doc.documentLayout()
        context = QAbstractTextDocumentLayout.PaintContext()
        context.clip = clip_rect
        context.palette.setColor(QPalette.Text, palette.text)
        doc_layout.draw(painter, context)

        if doc.blockquote_runs:
            bar_pen = QPen(palette.blockquote_border, 2.0)
            bar_pen.setCapStyle(Qt.RoundCap)
            painter.setPen(bar_pen)
            for level, start_num, end_num in doc.blockquote_runs:
                start_rect = doc_layout.blockBoundingRect(doc.findBlockByNumber(start_num))
                end_rect = doc_layout.blockBoundingRect(doc.findBlockByNumber(end_num))
                x = (level - 1) * 10.0 + 2.0
                painter.drawLine(
                    int(round(x)),
                    int(round(start_rect.top() + 2.0)),
                    int(round(x)),
                    int(round(end_rect.bottom() - 2.0)),
                )

        if doc.rule_blocks:
            painter.setPen(QPen(palette.rule_color, 1.0))
            for bnum in doc.rule_blocks:
                r = doc_layout.blockBoundingRect(doc.findBlockByNumber(bnum))
                y = (r.top() + r.bottom()) * 0.5
                painter.drawLine(0, int(round(y)), int(round(rect.width())), int(round(y)))

        painter.restore()

        if overflows:
            ellipsis_rect = QRectF(
                rect.left(),
                rect.top() + clip_h,
                rect.width(),
                max(0.0, rect.bottom() - (rect.top() + clip_h)),
            )
            painter.setPen(QPen(palette.overflow_fg))
            painter.setFont(body_font)
            painter.drawText(ellipsis_rect, Qt.AlignLeft | Qt.AlignTop, "…")

        return full_height
