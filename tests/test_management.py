import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QFocusEvent, QKeyEvent
from PySide6.QtWidgets import QApplication

from promptdeck.app import PromptDeck
from promptdeck.config import load_app_config
from promptdeck.editor import CardEditorOverlay
from promptdeck.selector import QuickSelector
from promptdeck.storage import archive_path_for, load_archived_cards


def send_key(target, key, text="", modifiers=Qt.NoModifier):
    event = QKeyEvent(QEvent.KeyPress, key, modifiers, text)
    QApplication.sendEvent(target, event)


class CardManagementTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._widgets = []

    def tearDown(self):
        for widget in reversed(self._widgets):
            if getattr(widget, "active_modal", None) is not None:
                widget._close_modal()
            widget.close()
            widget.deleteLater()
        self._widgets.clear()
        self.app.processEvents()

    def make_overlay(self, root: Path) -> tuple[PromptDeck, Path]:
        (root / "decks").mkdir(exist_ok=True)
        cfg_file = root / "config.toml"
        cfg_file.write_text(
            'version = 1\ndeck_source = "decks.toml"\n'
            '[appearance]\n'
            'selected_background = "#2f8fbd"\n'
            'selected_border = "#9ad9ff"\n'
            'card_background = "#121418"\n'
            'card_border = "#5c6e82"\n'
            'card_text = "#f1f5f9"\n',
            encoding="utf-8",
        )
        (root / "decks.toml").write_text('include = ["decks/*.toml"]\n', encoding="utf-8")
        (root / "decks" / "00-ai.toml").write_text(
            '# AI deck comment\n'
            '[[decks]]\nname = "AI"\n\n'
            '[[decks.cards]]\ntitle = "Tone"\nkey = "T"\nbody = "Direct voice."\n\n'
            '[[decks.cards]]\ntitle = "Review"\nkey = "R"\nbody = "Check clarity."\n',
            encoding="utf-8",
        )
        (root / "decks" / "10-code.toml").write_text(
            '[[decks]]\nname = "Code"\n\n'
            '[[decks.cards]]\ntitle = "Debug"\nkey = "D"\nbody = "Find root cause."\n',
            encoding="utf-8",
        )
        cfg = load_app_config(cfg_file)
        widget = PromptDeck(cfg, daemon=True)
        widget.resize(1280, 720)
        widget.selection_visible = True
        self._widgets.append(widget)
        return widget, cfg_file

    def test_edit_focuses_body_toggles_preview_saves_and_undoes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            widget, cfg_file = self.make_overlay(root)

            send_key(widget, Qt.Key_E, "e", Qt.ControlModifier)
            editor = widget.active_modal
            self.assertIsInstance(editor, CardEditorOverlay)
            self.assertFalse(editor.preview_mode)
            self.assertEqual(editor.title_edit.text(), "Tone")
            self.assertEqual(editor.key_edit.text(), "T")
            self.assertEqual(editor.body_edit.toPlainText(), "Direct voice.")
            self.assertFalse(editor.body_edit.isHidden())
            self.assertTrue(editor.preview_widget.isHidden())

            # Focus-out while modal is open must not close the overlay.
            widget.has_been_active = True
            widget.focusOutEvent(QFocusEvent(QEvent.FocusOut))
            self.assertIs(widget.active_modal, editor)

            # Ctrl+P toggles preview on and back off cleanly.
            send_key(editor.body_edit, Qt.Key_P, "p", Qt.ControlModifier)
            self.assertTrue(editor.preview_mode)
            self.assertFalse(editor.preview_widget.isHidden())
            send_key(editor.preview_widget, Qt.Key_P, "p", Qt.ControlModifier)
            self.assertFalse(editor.preview_mode)
            self.assertFalse(editor.body_edit.isHidden())

            editor.title_edit.setText("Tone v2")
            editor.key_edit.setText("V")
            editor.body_edit.setPlainText("# Heading\n\nUpdated body.")
            send_key(editor.body_edit, Qt.Key_S, "s", Qt.ControlModifier)
            self.app.processEvents()

            self.assertIsNone(widget.active_modal)
            self.assertEqual(widget.card.title, "Tone v2")
            self.assertEqual(widget.card.key, "V")
            self.assertEqual(load_app_config(cfg_file).decks[0].cards[0].title, "Tone v2")

            # Undo restores both TOML and overlay state.
            send_key(widget, Qt.Key_Z, "z", Qt.ControlModifier)
            self.assertEqual(widget.card.title, "Tone")
            self.assertEqual(load_app_config(cfg_file).decks[0].cards[0].title, "Tone")

    def test_new_card_and_clipboard_new_card_and_escape_cancel(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            widget, cfg_file = self.make_overlay(root)
            self.app.clipboard().setText("Clipped prompt **body**")

            send_key(widget, Qt.Key_N, "n", Qt.ControlModifier | Qt.ShiftModifier)
            editor = widget.active_modal
            self.assertIsInstance(editor, CardEditorOverlay)
            self.assertEqual(editor.title_edit.text(), "")
            self.assertEqual(editor.body_edit.toPlainText(), "Clipped prompt **body**")

            # First Escape protects dirty content; second Escape discards without saving.
            editor.title_edit.setText("Discard me")
            send_key(editor.title_edit, Qt.Key_Escape)
            self.app.processEvents()
            self.assertIs(widget.active_modal, editor)
            self.assertTrue(editor._confirm_discard)
            send_key(editor.title_edit, Qt.Key_Escape)
            self.app.processEvents()
            self.assertIsNone(widget.active_modal)
            self.assertEqual(len(load_app_config(cfg_file).decks[0].cards), 2)

            # Ctrl+N creates and selects the new card; Ctrl+Z restores original card index.
            widget.card_index = 0
            send_key(widget, Qt.Key_N, "n", Qt.ControlModifier)
            editor2 = widget.active_modal
            editor2.title_edit.setText("Fresh")
            editor2.key_edit.setText("F")
            editor2.body_edit.setPlainText("Brand new body")
            send_key(editor2.body_edit, Qt.Key_S, "s", Qt.ControlModifier)
            self.app.processEvents()

            self.assertIsNone(widget.active_modal)
            self.assertEqual(widget.card_index, 2)
            self.assertEqual(widget.card.title, "Fresh")

            send_key(widget, Qt.Key_Z, "z", Qt.ControlModifier)
            self.assertEqual(widget.card_index, 0)
            self.assertEqual(len(load_app_config(cfg_file).decks[0].cards), 2)

    def test_save_keeps_editor_open_on_external_modification(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            widget, _ = self.make_overlay(root)
            ai_file = root / "decks" / "00-ai.toml"

            send_key(widget, Qt.Key_E, "e", Qt.ControlModifier)
            editor = widget.active_modal
            editor.body_edit.setPlainText("My unsaved edits")

            ai_file.write_text(ai_file.read_text(encoding="utf-8") + "# external\n", encoding="utf-8")
            send_key(editor.body_edit, Qt.Key_S, "s", Qt.ControlModifier)

            self.assertIs(widget.active_modal, editor)
            self.assertIn("External modification", editor.error_text)
            self.assertEqual(editor.body_edit.toPlainText(), "My unsaved edits")

    def test_move_selector_filters_navigates_with_ctrl_jk_and_moves_last_card(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            widget, cfg_file = self.make_overlay(root)
            widget.deck_index = 1
            widget.card_index = 0

            send_key(widget, Qt.Key_M, "m", Qt.ControlModifier)
            sel = widget.active_modal
            self.assertIsInstance(sel, QuickSelector)
            self.assertEqual([item.label for item in sel.filtered_items()], ["AI"])

            # Plain 'j' filters text instead of moving selection.
            send_key(sel, Qt.Key_J, "j")
            self.assertEqual(sel.query, "j")
            self.assertEqual(sel.filtered_items(), [])
            send_key(sel, Qt.Key_Backspace)
            self.assertEqual(sel.query, "")

            # Ctrl+J / Ctrl+K navigate cleanly and Enter confirms move.
            send_key(sel, Qt.Key_J, "", Qt.ControlModifier)
            send_key(sel, Qt.Key_K, "", Qt.ControlModifier)
            send_key(sel, Qt.Key_Return)
            self.app.processEvents()

            self.assertIsNone(widget.active_modal)
            self.assertEqual([d.name for d in load_app_config(cfg_file).decks], ["AI"])
            self.assertEqual([c.title for c in widget.decks[0].cards], ["Tone", "Review", "Debug"])
            self.assertIn("Moved 'Debug' to AI", widget.status)

            send_key(widget, Qt.Key_Z, "z", Qt.ControlModifier)
            self.assertEqual([d.name for d in load_app_config(cfg_file).decks], ["AI", "Code"])
            self.assertEqual(widget.deck_index, 1)

    def test_archive_immediate_restore_selector_and_undo(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            widget, cfg_file = self.make_overlay(root)

            send_key(widget, Qt.Key_D, "d", Qt.ControlModifier)
            self.assertIn("Archived 'Tone'", widget.status)
            self.assertEqual([c.title for c in widget.decks[0].cards], ["Review"])
            self.assertEqual(len(load_archived_cards(cfg_file)), 1)

            # Ctrl+R opens restore selector and restores Tone back to index 0.
            send_key(widget, Qt.Key_R, "r", Qt.ControlModifier)
            sel = widget.active_modal
            self.assertIsInstance(sel, QuickSelector)
            self.assertEqual(sel.filtered_items()[0].label, "Tone")
            self.assertEqual(sel.filtered_items()[0].meta, "AI")
            send_key(sel, Qt.Key_Return)
            self.app.processEvents()

            self.assertIsNone(widget.active_modal)
            self.assertEqual([c.title for c in widget.decks[0].cards], ["Tone", "Review"])
            self.assertEqual((widget.deck_index, widget.card_index), (0, 0))
            self.assertFalse(archive_path_for(cfg_file).exists())

            # Undo restore re-archives; second undo restores original state.
            send_key(widget, Qt.Key_Z, "z", Qt.ControlModifier)
            self.assertEqual(len(load_archived_cards(cfg_file)), 1)
            send_key(widget, Qt.Key_Z, "z", Qt.ControlModifier)
            self.assertFalse(archive_path_for(cfg_file).exists())
            self.assertEqual([c.title for c in widget.decks[0].cards], ["Tone", "Review"])

    def test_selector_scrolls_when_more_than_max_rows(self):
        items_count = 12
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            widget, _ = self.make_overlay(root)
            from promptdeck.selector import SelectorItem

            items = [SelectorItem(str(i), f"Item {i}", "Deck") for i in range(items_count)]
            sel = QuickSelector(widget, widget.theme, items, "Find...", lambda _: None, lambda: None)
            self._widgets.append(sel)
            for _ in range(10):
                send_key(sel, Qt.Key_J, "", Qt.ControlModifier)
            start, visible, selected = sel._visible_window(sel.filtered_items())
            self.assertEqual(selected, 10)
            self.assertTrue(start <= selected < start + len(visible))

    def test_no_stacking_while_modal_open(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            widget, _ = self.make_overlay(root)
            send_key(widget, Qt.Key_E, "e", Qt.ControlModifier)
            editor = widget.active_modal
            send_key(widget, Qt.Key_M, "m", Qt.ControlModifier)
            send_key(widget, Qt.Key_R, "r", Qt.ControlModifier)
            send_key(widget, Qt.Key_D, "d", Qt.ControlModifier)
            self.assertIs(widget.active_modal, editor)
            self.assertEqual(len(widget.decks[0].cards), 2)

    def test_editor_native_mechanics_preview_state_and_undo_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            widget, cfg_file = self.make_overlay(root)
            widget.show()
            widget.has_been_active = True

            send_key(widget, Qt.Key_E, "e", Qt.ControlModifier)
            ed = widget.active_modal
            body = ed.body_edit

            # Tab/Shift+Tab indent and outdent inside body; Enter preserves indentation.
            body.setPlainText("alpha\nbeta\ngamma")
            cur = body.textCursor()
            cur.setPosition(0)
            body.setTextCursor(cur)
            send_key(body, Qt.Key_Tab, "\t")
            self.assertTrue(body.toPlainText().startswith("  alpha"))
            send_key(body, Qt.Key_End)
            send_key(body, Qt.Key_Return, "\r")
            self.assertEqual(body.toPlainText(), "  alpha\n  \nbeta\ngamma")
            send_key(body, Qt.Key_Backtab)
            self.assertEqual(body.toPlainText(), "  alpha\n\nbeta\ngamma")

            # Ctrl+Shift+K deletes current line cleanly; Alt+Down moves line down.
            send_key(body, Qt.Key_K, "", Qt.ControlModifier | Qt.ShiftModifier)
            self.assertEqual(body.toPlainText(), "  alpha\nbeta\ngamma")
            send_key(body, Qt.Key_Down, "", Qt.AltModifier)
            self.assertEqual(body.toPlainText(), "  alpha\ngamma\nbeta")

            # Ctrl+Z inside editor performs text undo, NOT card-management undo.
            send_key(body, Qt.Key_Z, "z", Qt.ControlModifier)
            self.assertEqual(body.toPlainText(), "  alpha\nbeta\ngamma")
            self.assertEqual(load_app_config(cfg_file).decks[0].cards[0].body, "Direct voice.\n")

            # Modifier keys alone and focus loss never close editor or lose unsaved edits.
            for mod_key in (Qt.Key_Control, Qt.Key_Shift, Qt.Key_Alt, Qt.Key_Meta):
                send_key(body, mod_key)
            widget.focusOutEvent(QFocusEvent(QEvent.FocusOut))
            self.assertIs(widget.active_modal, ed)
            self.assertEqual(body.toPlainText(), "  alpha\nbeta\ngamma")

            # Preview toggle preserves exact cursor selection and scroll offset.
            long_text = "\n".join(f"Line {i}: some **bold** and `code`" for i in range(60))
            body.setPlainText(long_text)
            sel = body.textCursor()
            sel.setPosition(30)
            sel.setPosition(48, sel.MoveMode.KeepAnchor)
            body.setTextCursor(sel)
            body.verticalScrollBar().setValue(180)
            saved_scroll = body.verticalScrollBar().value()

            send_key(body, Qt.Key_P, "p", Qt.ControlModifier)
            self.assertTrue(ed.preview_mode)
            send_key(ed.preview_widget, Qt.Key_P, "p", Qt.ControlModifier)
            self.assertFalse(ed.preview_mode)
            self.assertEqual((body.textCursor().anchor(), body.textCursor().position()), (30, 48))
            self.assertEqual(body.verticalScrollBar().value(), saved_scroll)

            # Card editor background is strictly opaque (zero bleed-through from behind).
            from PySide6.QtCore import QPoint
            from PySide6.QtGui import QColor, QImage, QPainter

            self.assertEqual(ed.card_bg.alpha(), 255)
            snap = QImage(ed.size(), QImage.Format_RGB32)
            snap.fill(QColor("#ff00ff"))
            painter = QPainter(snap)
            ed.render(painter, QPoint(0, 0))
            painter.end()
            rect = ed._card_rect()
            sample = snap.pixelColor(int(rect.right()) - 50, int(rect.bottom()) - 50)
            self.assertEqual(sample.rgb(), ed.card_bg.rgb())

            # Clean card closes on first Escape.
            ed._initial_state = (ed.title_edit.text(), ed.key_edit.text(), body.toPlainText())
            send_key(body, Qt.Key_Escape)
            self.app.processEvents()
            self.assertIsNone(widget.active_modal)

    def test_arrow_keys_move_between_title_and_body(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            widget, _ = self.make_overlay(root)
            widget.show()
            widget.has_been_active = True

            send_key(widget, Qt.Key_N, "n", Qt.ControlModifier)
            ed = widget.active_modal
            self.assertEqual(ed._focused_field, "title")
            send_key(ed.title_edit, Qt.Key_Down)
            self.assertEqual(ed._focused_field, "body")
            send_key(ed.body_edit, Qt.Key_Up)
            self.assertEqual(ed._focused_field, "title")
            send_key(ed.key_edit, Qt.Key_Down)
            self.assertEqual(ed._focused_field, "body")

    def test_alt_arrows_jump_by_word_in_editor(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            widget, _ = self.make_overlay(root)
            widget.show()
            widget.has_been_active = True

            send_key(widget, Qt.Key_E, "e", Qt.ControlModifier)
            ed = widget.active_modal
            body = ed.body_edit
            body.setPlainText("hello world again")
            cur = body.textCursor()
            cur.setPosition(0)
            body.setTextCursor(cur)

            send_key(body, Qt.Key_Right, "", Qt.AltModifier)
            self.assertEqual(body.textCursor().position(), 6)
            send_key(body, Qt.Key_Right, "", Qt.AltModifier | Qt.ShiftModifier)
            self.assertEqual(body.textCursor().selectedText(), "world ")
            send_key(body, Qt.Key_Left, "", Qt.AltModifier)
            self.assertEqual(body.textCursor().position(), 6)

            ed.title_edit.setText("one two three")
            ed.title_edit.setCursorPosition(0)
            send_key(ed.title_edit, Qt.Key_Right, "", Qt.AltModifier)
            self.assertGreater(ed.title_edit.cursorPosition(), 0)

    def test_vscode_editor_shortcuts_and_smart_lists(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            widget, _ = self.make_overlay(root)
            widget.show()
            widget.has_been_active = True

            send_key(widget, Qt.Key_E, "e", Qt.ControlModifier)
            ed = widget.active_modal
            body = ed.body_edit

            # Alt+Backspace and Alt+Delete delete previous/next word.
            body.setPlainText("alpha beta gamma")
            cur = body.textCursor()
            cur.setPosition(11)
            body.setTextCursor(cur)
            send_key(body, Qt.Key_Backspace, "", Qt.AltModifier)
            self.assertEqual(body.toPlainText(), "alpha gamma")
            send_key(body, Qt.Key_Delete, "", Qt.AltModifier)
            self.assertEqual(body.toPlainText(), "alpha ")

            # Alt+Shift+Down duplicates line; Ctrl+Enter / Ctrl+Shift+Enter insert lines.
            body.setPlainText("first\nsecond")
            cur = body.textCursor()
            cur.setPosition(0)
            body.setTextCursor(cur)
            send_key(body, Qt.Key_Down, "", Qt.AltModifier | Qt.ShiftModifier)
            self.assertEqual(body.toPlainText(), "first\nfirst\nsecond")
            send_key(body, Qt.Key_Return, "\r", Qt.ControlModifier)
            self.assertEqual(body.toPlainText(), "first\nfirst\n\nsecond")
            send_key(body, Qt.Key_Return, "\r", Qt.ControlModifier | Qt.ShiftModifier)
            self.assertEqual(body.toPlainText(), "first\nfirst\n\n\nsecond")

            # Smart Home toggles between first non-whitespace and column 0.
            body.setPlainText("    indented")
            cur = body.textCursor()
            cur.setPosition(12)
            body.setTextCursor(cur)
            send_key(body, Qt.Key_Home)
            self.assertEqual(body.textCursor().positionInBlock(), 4)
            send_key(body, Qt.Key_Home)
            self.assertEqual(body.textCursor().positionInBlock(), 0)
            send_key(body, Qt.Key_Home)
            self.assertEqual(body.textCursor().positionInBlock(), 4)

            # Smart lists continue numbered/bullet items and exit on empty item.
            body.setPlainText("1. First")
            cur = body.textCursor()
            cur.setPosition(len("1. First"))
            body.setTextCursor(cur)
            send_key(body, Qt.Key_Return, "\r")
            self.assertEqual(body.toPlainText(), "1. First\n2. ")
            send_key(body, Qt.Key_Return, "\r")
            self.assertEqual(body.toPlainText(), "1. First\n")

            body.setPlainText("  - item")
            cur = body.textCursor()
            cur.setPosition(len("  - item"))
            body.setTextCursor(cur)
            send_key(body, Qt.Key_Return, "\r")
            self.assertEqual(body.toPlainText(), "  - item\n  - ")

            # Ctrl+B / Ctrl+I wrap and unwrap selections cleanly.
            body.setPlainText("hello world")
            cur = body.textCursor()
            cur.setPosition(6)
            cur.setPosition(11, cur.MoveMode.KeepAnchor)
            body.setTextCursor(cur)
            send_key(body, Qt.Key_B, "b", Qt.ControlModifier)
            self.assertEqual(body.toPlainText(), "hello **world**")
            send_key(body, Qt.Key_B, "b", Qt.ControlModifier)
            self.assertEqual(body.toPlainText(), "hello world")
            send_key(body, Qt.Key_I, "i", Qt.ControlModifier)
            self.assertEqual(body.toPlainText(), "hello *world*")

    def test_keybinding_overlay_toggles_is_read_only_and_opaque(self):
        from PySide6.QtCore import QPoint, QPointF
        from PySide6.QtGui import QColor, QImage, QMouseEvent, QPainter
        from promptdeck.app import KeybindingsOverlay

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            widget, _ = self.make_overlay(root)
            widget.show()
            widget.has_been_active = True

            send_key(widget, Qt.Key_K, "k", Qt.ControlModifier)
            overlay = widget.active_modal
            self.assertIsInstance(overlay, KeybindingsOverlay)
            self.assertTrue(widget.isVisible())

            # Pure opaque black background with zero bleed-through from behind.
            snap = QImage(overlay.size(), QImage.Format_RGB32)
            snap.fill(QColor("#ff00ff"))
            painter = QPainter(snap)
            overlay.render(painter, QPoint(0, 0))
            painter.end()
            rect = overlay.panel_rect()
            sample = snap.pixelColor(int(rect.center().x()), int(rect.bottom()) - 6)
            self.assertEqual(sample.rgb(), QColor(0, 0, 0).rgb())

            # Inside cheat sheet: typing, Enter, and clicking inside do nothing.
            send_key(overlay, Qt.Key_Return)
            send_key(overlay, Qt.Key_A, "a")
            send_key(overlay, Qt.Key_D, "d", Qt.ControlModifier)
            center = rect.center()
            QApplication.sendEvent(
                overlay,
                QMouseEvent(
                    QEvent.MouseButtonPress,
                    center,
                    center,
                    Qt.LeftButton,
                    Qt.LeftButton,
                    Qt.NoModifier,
                ),
            )
            self.assertIs(widget.active_modal, overlay)
            self.assertEqual(len(widget.decks[0].cards), 2)

            # Ctrl+K toggles closed; Esc closes; clicking outside closes.
            send_key(overlay, Qt.Key_K, "k", Qt.ControlModifier)
            self.app.processEvents()
            self.assertIsNone(widget.active_modal)
            self.assertTrue(widget.isVisible())

            send_key(widget, Qt.Key_K, "k", Qt.ControlModifier)
            overlay2 = widget.active_modal
            send_key(overlay2, Qt.Key_Escape)
            self.app.processEvents()
            self.assertIsNone(widget.active_modal)

            send_key(widget, Qt.Key_K, "k", Qt.ControlModifier)
            overlay3 = widget.active_modal
            outside = QPointF(2.0, 2.0)
            QApplication.sendEvent(
                overlay3,
                QMouseEvent(
                    QEvent.MouseButtonPress,
                    outside,
                    outside,
                    Qt.LeftButton,
                    Qt.LeftButton,
                    Qt.NoModifier,
                ),
            )
            self.app.processEvents()
            self.assertIsNone(widget.active_modal)

            # Ctrl+K inside existing QuickSelector still moves selection up.
            send_key(widget, Qt.Key_M, "m", Qt.ControlModifier)
            sel = widget.active_modal
            self.assertIsInstance(sel, QuickSelector)
            sel.items = [sel.items[0], sel.items[0]]
            send_key(sel, Qt.Key_J, "", Qt.ControlModifier)
            self.assertEqual(sel.selected_index, 1)
            send_key(sel, Qt.Key_K, "", Qt.ControlModifier)
            self.assertIs(widget.active_modal, sel)
            self.assertEqual(sel.selected_index, 0)

    def test_alt_swaps_cards_and_decks_with_undo_and_boundary_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            widget, cfg_file = self.make_overlay(root)
            widget.show()
            widget.has_been_active = True

            # Add two more cards to AI so a 2x2 grid exists for vertical swaps too.
            from promptdeck.storage import create_card, scan_sources

            create_card(widget._ensure_sources(), 0, "Third", "3", "Three")
            create_card(scan_sources(widget.deck_source), 0, "Fourth", "4", "Four")
            widget._reload_sources(0, 0)
            self.assertEqual(
                [c.title for c in widget.deck.cards],
                ["Tone", "Review", "Third", "Fourth"],
            )

            # Boundary Alt+Left at index 0 is a safe no-op.
            send_key(widget, Qt.Key_Left, "", Qt.AltModifier)
            self.assertEqual(widget.card_index, 0)
            self.assertEqual(widget.undo_stack, [])

            # Alt+Right swaps Tone with Review, follows Tone to index 1, and starts glide animation.
            send_key(widget, Qt.Key_Right, "", Qt.AltModifier)
            self.assertEqual(widget.card_index, 1)
            self.assertEqual(widget._swap_pair, (0, 1))
            self.assertEqual(
                [c.title for c in widget.deck.cards],
                ["Review", "Tone", "Third", "Fourth"],
            )
            widget._on_swap_animation_finished()
            self.assertIsNone(widget._swap_pair)

            # Alt+Down swaps across grid row (index 1 <-> index 3 in 2x2 grid).
            send_key(widget, Qt.Key_Down, "", Qt.AltModifier)
            self.assertEqual(widget.card_index, 3)
            self.assertEqual(
                [c.title for c in load_app_config(cfg_file).decks[0].cards],
                ["Review", "Fourth", "Third", "Tone"],
            )

            # Ctrl+Z undoes the vertical card swap and restores card index 1.
            send_key(widget, Qt.Key_Z, "z", Qt.ControlModifier)
            self.assertEqual(widget.card_index, 1)
            self.assertEqual(
                [c.title for c in widget.deck.cards],
                ["Review", "Tone", "Third", "Fourth"],
            )

            # Alt+Shift+Right swaps AI deck right with Code and follows AI to deck 1.
            send_key(widget, Qt.Key_Right, "", Qt.AltModifier | Qt.ShiftModifier)
            self.assertEqual(widget.deck_index, 1)
            self.assertEqual(widget.card_index, 1)
            self.assertEqual([d.name for d in widget.decks], ["Code", "AI"])
            self.assertEqual([d.name for d in load_app_config(cfg_file).decks], ["Code", "AI"])

            # Boundary Alt+Shift+Right on last deck is a safe no-op.
            undo_depth = len(widget.undo_stack)
            send_key(widget, Qt.Key_Right, "", Qt.AltModifier | Qt.ShiftModifier)
            self.assertEqual(len(widget.undo_stack), undo_depth)

            # Ctrl+Z undoes deck swap and restores AI to deck 0.
            send_key(widget, Qt.Key_Z, "z", Qt.ControlModifier)
            self.assertEqual(widget.deck_index, 0)
            self.assertEqual([d.name for d in load_app_config(cfg_file).decks], ["AI", "Code"])

    def test_ctrl_t_creates_empty_deck_and_ctrl_o_opens_source_toml(self):
        from unittest.mock import patch
        from promptdeck.selector import TextPrompt

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            widget, cfg_file = self.make_overlay(root)
            widget.editor = "zed"
            widget.show()
            widget.has_been_active = True

            send_key(widget, Qt.Key_T, "t", Qt.ControlModifier)
            prompt = widget.active_modal
            self.assertIsInstance(prompt, TextPrompt)

            # Duplicate deck name shows error without closing prompt.
            prompt.value = "AI"
            send_key(prompt, Qt.Key_Return)
            self.assertIn("already exists", prompt.error_text)
            self.assertIs(widget.active_modal, prompt)

            # Valid deck name creates an empty deck immediately without forcing a card.
            prompt.value = "Research"
            send_key(prompt, Qt.Key_Return)
            self.app.processEvents()

            self.assertIsNone(widget.active_modal)
            self.assertEqual(widget.deck.name, "Research")
            self.assertEqual(widget.deck.cards, [])
            self.assertTrue((root / "decks" / "research.toml").is_file())
            self.assertIn("Research", [d.name for d in load_app_config(cfg_file).decks])

            # Ctrl+O launches the configured editor on the active deck's TOML file.
            with patch("promptdeck.app.subprocess.Popen") as popen:
                send_key(widget, Qt.Key_O, "o", Qt.ControlModifier)
                popen.assert_called_once_with(
                    ["zed", str((root / "decks" / "research.toml").resolve())],
                    start_new_session=True,
                )

            # Ctrl+N adds a first card cleanly to the empty deck.
            widget.show()
            send_key(widget, Qt.Key_N, "n", Qt.ControlModifier)
            editor = widget.active_modal
            self.assertIsInstance(editor, CardEditorOverlay)
            editor.title_edit.setText("Paper")
            editor.body_edit.setPlainText("Summarize key results.")
            send_key(editor.body_edit, Qt.Key_S, "s", Qt.ControlModifier)
            self.app.processEvents()
            self.assertEqual(widget.card.title, "Paper")

            # Undo card creation, then undo deck creation to remove the file cleanly.
            send_key(widget, Qt.Key_Z, "z", Qt.ControlModifier)
            self.assertEqual(widget.deck.cards, [])
            send_key(widget, Qt.Key_Z, "z", Qt.ControlModifier)
            self.assertEqual(widget.deck.name, "AI")
            self.assertFalse((root / "decks" / "research.toml").exists())

            # F2 renames the active deck and Ctrl+Z restores the original name.
            send_key(widget, Qt.Key_F2)
            rename_prompt = widget.active_modal
            self.assertIsInstance(rename_prompt, TextPrompt)
            self.assertEqual(rename_prompt.value, "AI")
            rename_prompt.value = "Prompts"
            send_key(rename_prompt, Qt.Key_Return)
            self.app.processEvents()
            self.assertIsNone(widget.active_modal)
            self.assertEqual(widget.deck.name, "Prompts")
            self.assertEqual(load_app_config(cfg_file).decks[0].name, "Prompts")

            send_key(widget, Qt.Key_Z, "z", Qt.ControlModifier)
            self.assertEqual(widget.deck.name, "AI")

    def test_opening_modals_while_active_does_not_close_overlay(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            widget, _ = self.make_overlay(root)
            widget.show()
            widget.has_been_active = True

            for key, text, mods in (
                (Qt.Key_E, "e", Qt.ControlModifier),
                (Qt.Key_N, "n", Qt.ControlModifier),
                (Qt.Key_N, "n", Qt.ControlModifier | Qt.ShiftModifier),
                (Qt.Key_M, "m", Qt.ControlModifier),
            ):
                send_key(widget, key, text, mods)
                self.assertTrue(widget.isVisible())
                self.assertIsNotNone(widget.active_modal)
                widget._close_modal()
                self.assertTrue(widget.isVisible())


if __name__ == "__main__":
    unittest.main()
