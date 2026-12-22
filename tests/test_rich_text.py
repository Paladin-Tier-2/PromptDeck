import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QRectF, Qt, QUrl
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPalette, QTextDocument, QTextTable
from PySide6.QtWidgets import QApplication

from promptdeck.app import PromptDeck, ThemeColors
from promptdeck.config import AppConfig, Appearance, Card, Deck, load_app_config
from promptdeck.rich_text import (
    RichTextCache,
    RichTextPalette,
    SafeMarkdownDocument,
    _preserve_line_breaks,
    _relative_luminance,
)

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "rich_text_regression.toml"

SAMPLE_RICH_BODY = """# Overview

Use **bold**, *italic*, ~~strike~~, and `inline_code()`.

- First item
- Second item

| Var | Meaning |
| --- | --- |
| k | Wavevector |
| E | Energy |

```python
@cache
def energy(k):
    # dispersion
    return k ** 2
```

Inline $x_{i} + y_{j}$ and display:

$$\\int_{-\\infty}^{\\infty} e^{-x^2}\\,dx = \\sqrt{\\pi}$$
"""


def contrast_ratio(fg: QColor, bg: QColor) -> float:
    l1 = _relative_luminance(fg)
    l2 = _relative_luminance(bg)
    lighter, darker = max(l1, l2), min(l1, l2)
    return (lighter + 0.05) / (darker + 0.05)


def make_dark_theme() -> ThemeColors:
    palette = QPalette()
    palette.setColor(QPalette.WindowText, QColor("#e5e7eb"))
    palette.setColor(QPalette.Window, QColor("#111827"))
    return ThemeColors.from_palette(
        palette,
        Appearance(
            selected_background="#2f8fbd",
            selected_border="#9ad9ff",
            card_background="#121418",
            card_border="#5c6e82",
            card_text="#f1f5f9",
        ),
    )


def make_light_theme() -> ThemeColors:
    palette = QPalette()
    palette.setColor(QPalette.WindowText, QColor("#111827"))
    palette.setColor(QPalette.Window, QColor("#f8fafc"))
    return ThemeColors.from_palette(
        palette,
        Appearance(
            selected_background="#0e4a73",
            selected_border="#082f49",
            card_background="#ffffff",
            card_border="#94a3b8",
            card_text="#0f172a",
        ),
    )


class RichTextTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.dark_theme = make_dark_theme()
        cls.light_theme = make_light_theme()

    def test_typography_ratios_and_weights(self):
        cache = RichTextCache()
        body_font = QFont("Inter", 14)
        source = (
            "# H1\n## H2\n### H3\n#### H4\n##### H5\n###### H6\n\n"
            "Body with `inline()`\n\n"
            "```py\nx = 1\n```\n\n"
            "| A | B |\n| --- | --- |\n| 1 | 2 |"
        )
        doc, _ = cache.get_document(source, body_font, self.dark_theme, False, 400)

        sizes: dict[str, tuple[float, int]] = {}
        block = doc.begin()
        while block.isValid():
            text = block.text().strip()
            it = block.begin()
            if text in {"H1", "H2", "H3", "H4", "H5", "H6", "x = 1", "A", "1"} and not it.atEnd():
                fmt = it.fragment().charFormat()
                sizes[text] = (fmt.fontPointSize(), fmt.fontWeight())
            elif text.startswith("Body"):
                while not it.atEnd():
                    frag = it.fragment()
                    if frag.text() == "inline()":
                        fmt = frag.charFormat()
                        sizes["inline"] = (fmt.fontPointSize(), fmt.fontWeight())
                        self.assertTrue(fmt.fontFixedPitch())
                    elif frag.text().startswith("Body"):
                        fmt = frag.charFormat()
                        sizes["body"] = (fmt.fontPointSize() or body_font.pointSizeF(), fmt.fontWeight())
                    it += 1
            block = block.next()

        self.assertAlmostEqual(sizes["H1"][0], 14 * 1.18, places=2)
        self.assertAlmostEqual(sizes["H2"][0], 14 * 1.10, places=2)
        for key in ("H3", "H4", "H5", "H6"):
            self.assertAlmostEqual(sizes[key][0], 14 * 1.00, places=2)
            self.assertEqual(sizes[key][1], QFont.DemiBold)
        self.assertEqual(sizes["H1"][1], QFont.DemiBold)
        self.assertEqual(sizes["H2"][1], QFont.DemiBold)
        self.assertAlmostEqual(sizes["inline"][0], 14 * 0.90, places=2)
        self.assertAlmostEqual(sizes["x = 1"][0], 14 * 0.90, places=2)
        self.assertAlmostEqual(sizes["A"][0], 14 * 0.90, places=2)
        self.assertEqual(sizes["A"][1], QFont.DemiBold)
        self.assertAlmostEqual(sizes["1"][0], 14 * 0.90, places=2)
        self.assertEqual(sizes["1"][1], QFont.Normal)

        # Card title scale at 150% of body size stays strictly above H1.
        title_size = round(14 * 1.50)
        self.assertEqual(title_size, 21)
        self.assertGreater(title_size, sizes["H1"][0])

    def test_preserve_line_breaks_handles_prose_quotes_and_code(self):
        source = (
            "Line 1\nLine 2\n\n"
            "# Heading\nNext\n"
            "> Quote 1\n> Quote 2\n"
            "```py\na = 1\nb = 2\n```"
        )
        converted = _preserve_line_breaks(source)
        self.assertIn("Line 1  \nLine 2", converted)
        self.assertIn("# Heading\nNext", converted)
        self.assertIn("> Quote 1  \n> Quote 2", converted)
        self.assertIn("```py\na = 1\nb = 2\n```", converted)

    def test_list_continuations_do_not_split_ordered_items(self):
        source = (
            "1. Avoid Raw HTTP Requests First\n"
            "  They are heavily protected by\n"
            "  Cloudflare and return 403.\n\n"
            "2. Next step\n"
            "Lazy continuation line here.\n"
        )
        cache = RichTextCache()
        doc, _ = cache.get_document(source, QFont("Inter", 19), self.dark_theme, False, 520)
        items = []
        block = doc.begin()
        while block.isValid():
            if block.textList() is not None:
                items.append((block.textList().itemNumber(block), block.text()))
            block = block.next()
        self.assertEqual(len(items), 2)
        self.assertIn("protected by Cloudflare", items[0][1])
        self.assertIn("Lazy continuation line here.", items[1][1])

    def test_ordered_list_markers_not_clipped_across_font_sizes(self):
        cache = RichTextCache()
        for pt in (12, 14, 16, 19):
            for source in ("1. First\n2. Second", "\n".join(f"{i}. Item" for i in range(1, 11))):
                font = QFont("Inter", pt)
                doc, _ = cache.get_document(source, font, self.light_theme, False, 300)
                img = QImage(300, 320, QImage.Format_ARGB32_Premultiplied)
                img.fill(Qt.white)
                painter = QPainter(img)
                doc.drawContents(painter)
                painter.end()
                lit_x = [
                    x
                    for x in range(4)
                    if any(img.pixelColor(x, y).red() < 240 for y in range(img.height()))
                ]
                self.assertEqual(lit_x, [], f"Marker clipped at x={lit_x} for pt={pt}")

    def test_heading_and_paragraph_em_spacing(self):
        cache = RichTextCache()
        body_pt = 19.0
        source = "Intro paragraph.\n\n## Section\n\nBody paragraph.\n\n- List item"
        doc, _ = cache.get_document(source, QFont("Inter", int(body_pt)), self.dark_theme, False, 400)
        blocks = []
        block = doc.begin()
        while block.isValid():
            blocks.append((block.text(), block.blockFormat(), block.textList() is not None))
            block = block.next()
        self.assertAlmostEqual(blocks[0][1].bottomMargin(), body_pt * 0.30, places=2)
        self.assertAlmostEqual(blocks[1][1].topMargin(), body_pt * 0.40, places=2)
        self.assertAlmostEqual(blocks[2][1].bottomMargin(), body_pt * 0.30, places=2)
        self.assertTrue(blocks[3][2])
        self.assertLess(blocks[3][1].bottomMargin(), blocks[2][1].bottomMargin())

    def test_renders_headings_lists_tables_and_highlighted_code(self):
        cache = RichTextCache()
        font = QFont("Inter", 12)
        doc, palette = cache.get_document(SAMPLE_RICH_BODY, font, self.dark_theme, False, 420)

        has_heading = False
        has_list = False
        code_colors = set()
        block = doc.begin()
        while block.isValid():
            if block.blockFormat().headingLevel() == 1:
                has_heading = True
            if block.textList() is not None:
                has_list = True
            if block.text().strip() in ("def energy(k):", "# dispersion", "return k ** 2"):
                it = block.begin()
                while not it.atEnd():
                    frag = it.fragment()
                    if frag.isValid():
                        code_colors.add(frag.charFormat().foreground().color().rgba())
                    it += 1
            block = block.next()

        tables = [f for f in doc.rootFrame().childFrames() if isinstance(f, QTextTable)]
        self.assertTrue(has_heading)
        self.assertTrue(has_list)
        self.assertEqual(len(tables), 1)
        self.assertEqual(tables[0].columns(), 2)
        self.assertIn(palette.syntax["keyword"].rgba(), code_colors)
        self.assertIn(palette.syntax["comment"].rgba(), code_colors)

    def test_unknown_code_language_falls_back_to_generic_highlighting(self):
        cache = RichTextCache()
        source = '```unknown_lang\n# note\nval = "hello" + 42\n  indented()\n```'
        doc, palette = cache.get_document(source, QFont("Inter", 12), self.dark_theme, False, 360)
        colors = set()
        indented_text = []
        block = doc.begin()
        while block.isValid():
            if "indented" in block.text():
                indented_text.append(block.text())
            it = block.begin()
            while not it.atEnd():
                frag = it.fragment()
                if frag.isValid():
                    colors.add(frag.charFormat().foreground().color().rgba())
                it += 1
            block = block.next()
        self.assertIn(palette.syntax["comment"].rgba(), colors)
        self.assertIn(palette.syntax["string"].rgba(), colors)
        self.assertIn(palette.syntax["number"].rgba(), colors)
        self.assertEqual(indented_text, ["  indented()"])

    def test_syntax_and_text_contrast_across_themes_and_selection(self):
        cases = [
            (self.dark_theme, False, self.dark_theme.card),
            (self.dark_theme, True, self.dark_theme.accent),
            (self.light_theme, False, self.light_theme.card),
            (self.light_theme, True, self.light_theme.accent),
        ]
        for theme, selected, bg in cases:
            palette = RichTextPalette.from_theme(theme, selected)
            self.assertGreaterEqual(contrast_ratio(palette.text, bg), 4.5)
            self.assertGreaterEqual(contrast_ratio(palette.heading, bg), 4.5)
            self.assertGreaterEqual(contrast_ratio(palette.link_fg, bg), 3.0)
            for token, color in palette.syntax.items():
                ratio = contrast_ratio(color, bg)
                self.assertGreaterEqual(
                    ratio,
                    3.0,
                    f"Low contrast {ratio:.2f} for {token} on selected={selected} bg={bg.name()}",
                )

    def test_consecutive_code_blocks_split_by_language_and_wrap(self):
        cache = RichTextCache()
        source = '```python\ndef f():\n    return 1\n```\n\n```sh\nexport X="ok"\n```'
        doc, palette = cache.get_document(source, QFont("Inter", 12), self.dark_theme, False, 320)
        sh_colors = set()
        block = doc.begin()
        while block.isValid():
            bf = block.blockFormat()
            if "export X" in block.text():
                self.assertFalse(bf.nonBreakableLines())
                it = block.begin()
                while not it.atEnd():
                    frag = it.fragment()
                    if frag.isValid():
                        sh_colors.add(frag.charFormat().foreground().color().rgba())
                    it += 1
            block = block.next()
        self.assertIn(palette.syntax["keyword"].rgba(), sh_colors)

    def test_raw_latex_stays_source_without_compilation(self):
        cache = RichTextCache()
        doc, _ = cache.get_document(SAMPLE_RICH_BODY, QFont("Inter", 12), self.dark_theme, False, 400)
        plain = doc.toPlainText()
        self.assertIn("$x_{i} + y_{j}$", plain)
        # CommonMark unescapes "\," to "," because "," is ASCII punctuation.
        self.assertIn(r"$$\int_{-\infty}^{\infty} e^{-x^2},dx = \sqrt{\pi}$$", plain)
        self.assertNotIn("latex://", doc.toHtml())

    def test_blockquotes_and_rules_tracked_without_default_margins(self):
        cache = RichTextCache()
        source = "> Line 1\n> Line 2\n>> Nested\n\n---\n\nAfter."
        doc, _ = cache.get_document(source, QFont("Inter", 12), self.dark_theme, False, 340)
        self.assertIn((1, 0, 2), doc.blockquote_runs)
        self.assertIn((2, 2, 2), doc.blockquote_runs)
        self.assertEqual(len(doc.rule_blocks), 1)
        first_quote = doc.findBlockByNumber(0)
        self.assertEqual(first_quote.blockFormat().leftMargin(), 10.0)

    def test_wide_table_constrained_to_card_width(self):
        cache = RichTextCache()
        source = (
            "| Col1 | Col2 | Col3 | Col4 | Col5 | Col6 |\n"
            "| --- | --- | --- | --- | --- | --- |\n"
            "| alpha | beta | gamma | delta | epsilon | superlongunbrokencellvalue |\n"
        )
        doc, _ = cache.get_document(source, QFont("Inter", 12), self.dark_theme, False, 300)
        tables = [f for f in doc.rootFrame().childFrames() if isinstance(f, QTextTable)]
        self.assertEqual(len(tables), 1)
        self.assertLessEqual(tables[0].format().width().rawValue(), 300.0)

    def test_blocks_external_resources_and_raw_html(self):
        doc = SafeMarkdownDocument()
        self.assertIsNone(doc.loadResource(QTextDocument.ImageResource, QUrl("https://evil.example/a.png")))
        self.assertIsNone(doc.loadResource(QTextDocument.ImageResource, QUrl("http://evil.example/a.png")))
        self.assertIsNone(doc.loadResource(QTextDocument.ImageResource, QUrl("file:///etc/passwd")))
        self.assertIsNone(doc.loadResource(QTextDocument.ImageResource, QUrl("latex://eq-0")))
        self.assertIsNone(doc.loadResource(QTextDocument.StyleSheetResource, QUrl("https://evil.example/s.css")))

        cache = RichTextCache()
        rendered, _ = cache.get_document(
            'Hi <img src="https://evil.example/x.png">',
            QFont("Inter", 12),
            self.dark_theme,
            False,
            300,
        )
        self.assertIn('<img src="https://evil.example/x.png">', rendered.toPlainText())

    def test_copy_preserves_original_markdown_and_latex_source(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "decks.toml"
            config = AppConfig(
                path,
                path,
                Appearance(),
                [Deck("Rich", [Card("Equation", SAMPLE_RICH_BODY)])],
            )
            widget = PromptDeck(config, daemon=True)
            try:
                widget.copy_selected()
                self.assertEqual(self.app.clipboard().text(), SAMPLE_RICH_BODY)
            finally:
                widget.close()
                widget.deleteLater()
                self.app.processEvents()

    def test_caches_document_layout_across_navigation_and_repaints(self):
        cache = RichTextCache()
        font = QFont("Inter", 12)
        image = QImage(500, 300, QImage.Format_ARGB32_Premultiplied)
        image.fill(Qt.transparent)
        painter = QPainter(image)
        rect = QRectF(10, 10, 360, 220)

        with patch.object(cache, "build_document", wraps=cache.build_document) as spy:
            cache.draw_body(painter, SAMPLE_RICH_BODY, rect, font, self.dark_theme, False)
            cache.draw_body(painter, SAMPLE_RICH_BODY, rect, font, self.dark_theme, True)
            self.assertEqual(spy.call_count, 2)

            for selected in (False, True, False, True, False):
                cache.draw_body(painter, SAMPLE_RICH_BODY, rect, font, self.dark_theme, selected)
            self.assertEqual(spy.call_count, 2)

        painter.end()

    def test_overflow_stays_clipped_inside_body_rect_and_draws_ellipsis(self):
        cache = RichTextCache()
        long_body = "\n\n".join(
            f"Paragraph {i}: Some **rich** text that wraps across lines."
            for i in range(1, 20)
        )
        image = QImage(400, 240, QImage.Format_ARGB32_Premultiplied)
        image.fill(Qt.transparent)
        painter = QPainter(image)
        body_rect = QRectF(20, 20, 260, 120)
        with patch.object(painter, "drawText", wraps=painter.drawText) as draw_text:
            cache.draw_body(painter, long_body, body_rect, QFont("Inter", 12), self.dark_theme, False)
            ellipsis_calls = [c for c in draw_text.call_args_list if len(c.args) >= 3 and c.args[2] == "…"]
            self.assertEqual(len(ellipsis_calls), 1)
        painter.end()

        for y in range(145, 240, 5):
            for x in range(0, 400, 10):
                self.assertEqual(image.pixelColor(x, y).alpha(), 0)
        for x in range(285, 400, 5):
            for y in range(0, 240, 10):
                self.assertEqual(image.pixelColor(x, y).alpha(), 0)

    def test_regression_fixture_loads_all_18_cases_and_renders_across_matrix(self):
        config = load_app_config(FIXTURE_PATH)
        cards = [card for deck in config.decks for card in deck.cards]
        self.assertEqual(len(cards), 18)

        cache = RichTextCache()
        for theme in (self.dark_theme, self.light_theme):
            for selected in (False, True):
                for width, height in ((240, 160), (420, 280)):
                    for dpr in (1.0, 1.25, 1.5, 2.0):
                        image = QImage(
                            int(round((width + 20) * dpr)),
                            int(round((height + 20) * dpr)),
                            QImage.Format_ARGB32_Premultiplied,
                        )
                        image.setDevicePixelRatio(dpr)
                        image.fill(Qt.transparent)
                        painter = QPainter(image)
                        font = QFont("Inter", 12)
                        rect = QRectF(10, 10, width, height)
                        for card in cards:
                            cache.draw_body(painter, card.body, rect, font, theme, selected)
                        painter.end()


if __name__ == "__main__":
    unittest.main()
