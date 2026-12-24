import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from promptdeck.config import load_app_config, load_decks
from promptdeck.storage import (
    ExternalModificationError,
    StorageError,
    apply_undo,
    archive_card,
    archive_path_for,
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


class StorageTests(unittest.TestCase):
    def make_multi_file_config(self, root: Path) -> Path:
        (root / "decks").mkdir()
        config_file = root / "config.toml"
        config_file.write_text(
            'version = 1\ndeck_source = "decks.toml"\n',
            encoding="utf-8",
        )
        (root / "decks.toml").write_text(
            '# Root include comment\ninclude = ["decks/*.toml"]\n',
            encoding="utf-8",
        )
        (root / "decks" / "00-ai.toml").write_text(
            '# Header comment stays\n'
            '[[decks]]\n'
            'name = "AI"\n'
            'icon = "🤖"\n'
            '\n'
            '# First card note\n'
            '[[decks.cards]]\n'
            'title = "Tone" # inline comment\n'
            'key = "T"\n'
            'body = """\n'
            'Be direct.\n'
            '"""\n'
            '[[decks.cards]]\n'
            'title = "Second"\n'
            'body = "Keep tight."\n'
            '\n'
            '# Trailing file comment stays\n',
            encoding="utf-8",
        )
        (root / "decks" / "10-solo.toml").write_text(
            '# Solo deck header\n'
            '[[decks]]\n'
            'name = "Solo"\n'
            'custom_flag = true\n'
            '\n'
            '[[decks.cards]]\n'
            'title = "Only"\n'
            'key = "O"\n'
            'body ="""\n'
            'Single card body.\n'
            '"""\n',
            encoding="utf-8",
        )
        return config_file

    def test_tomlkit_is_imported_lazily(self):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, promptdeck.app, promptdeck.storage; assert 'tomlkit' not in sys.modules",
            ],
            env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_edit_preserves_comments_unknown_fields_and_untouched_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_file = self.make_multi_file_config(root)
            solo_path = root / "decks" / "10-solo.toml"
            ai_path = root / "decks" / "00-ai.toml"
            solo_before = solo_path.read_bytes()

            sources = scan_sources(root / "decks.toml")
            undo = save_edited_card(
                sources,
                deck_index=0,
                card_index=0,
                title="Tone Updated",
                key="Q",
                body='Line 1 with """triple""" and \'\'\'lit\'\'\' and C:\\Users\\demo\\x"',
            )

            self.assertEqual(solo_path.read_bytes(), solo_before)
            ai_text = ai_path.read_text(encoding="utf-8")
            self.assertIn("# Header comment stays", ai_text)
            self.assertIn('icon = "🤖"', ai_text)
            self.assertIn("# First card note", ai_text)
            self.assertIn("# inline comment", ai_text)
            self.assertIn("# Trailing file comment stays", ai_text)
            self.assertIn('title = "Second"', ai_text)

            reloaded = load_app_config(cfg_file)
            card = reloaded.decks[0].cards[0]
            self.assertEqual(card.title, "Tone Updated")
            self.assertEqual(card.key, "Q")
            self.assertEqual(
                card.body,
                'Line 1 with """triple""" and \'\'\'lit\'\'\' and C:\\Users\\demo\\x"\n',
            )

            apply_undo(undo)
            reverted = load_app_config(cfg_file)
            self.assertEqual(reverted.decks[0].cards[0].title, "Tone")
            self.assertEqual(reverted.decks[0].cards[0].key, "T")

    def test_create_card_and_remove_key_on_edit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_file = self.make_multi_file_config(root)
            ai_path = root / "decks" / "00-ai.toml"
            sources = scan_sources(root / "decks.toml")

            create_card(sources, 0, "Added", "A", "New prompt body")
            reloaded = load_app_config(cfg_file)
            self.assertEqual(len(reloaded.decks[0].cards), 3)
            self.assertEqual(reloaded.decks[0].cards[2].title, "Added")
            self.assertIn("# Trailing file comment stays", ai_path.read_text(encoding="utf-8"))

            sources2 = scan_sources(root / "decks.toml")
            save_edited_card(sources2, 0, 2, "Added", "", "Updated body")
            reloaded2 = load_app_config(cfg_file)
            self.assertEqual(reloaded2.decks[0].cards[2].key, "")
            self.assertEqual(reloaded2.decks[0].cards[2].body, "Updated body\n")

    def test_move_card_across_files_including_last_card_in_deck(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_file = self.make_multi_file_config(root)
            solo_path = root / "decks" / "10-solo.toml"
            solo_before = solo_path.read_text(encoding="utf-8")
            sources = scan_sources(root / "decks.toml")

            undo = move_card(sources, deck_index=1, card_index=0, target_deck_index=0)
            reloaded = load_app_config(cfg_file)
            self.assertEqual([d.name for d in reloaded.decks], ["AI"])
            self.assertEqual([c.title for c in reloaded.decks[0].cards], ["Tone", "Second", "Only"])
            solo_after = solo_path.read_text(encoding="utf-8")
            self.assertIn("# Solo deck header", solo_after)
            self.assertNotIn("decks = []", solo_after)

            apply_undo(undo)
            self.assertEqual(solo_path.read_text(encoding="utf-8"), solo_before)
            self.assertEqual([d.name for d in load_decks(root / "decks.toml")], ["AI", "Solo"])

    def test_archive_restore_and_undo_preserve_position_and_deck_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_file = self.make_multi_file_config(root)
            ai_path = root / "decks" / "00-ai.toml"
            solo_path = root / "decks" / "10-solo.toml"

            sources = scan_sources(root / "decks.toml")
            undo_arch = archive_card(cfg_file, sources, deck_index=0, card_index=0)
            self.assertEqual([c.title for c in load_decks(root / "decks.toml")[0].cards], ["Second"])
            archived = load_archived_cards(cfg_file)
            self.assertEqual(len(archived), 1)
            self.assertEqual(archived[0].card_index, 0)

            sources2 = scan_sources(root / "decks.toml")
            undo_restore, r_deck, r_card = restore_archived_card(cfg_file, sources2, archived[0], 0, 0)
            self.assertEqual((r_deck, r_card), (0, 0))
            self.assertEqual([c.title for c in load_decks(root / "decks.toml")[0].cards], ["Tone", "Second"])
            self.assertFalse(archive_path_for(cfg_file).exists())
            self.assertIn("# inline comment", ai_path.read_text(encoding="utf-8"))

            apply_undo(undo_restore)
            self.assertEqual(len(load_archived_cards(cfg_file)), 1)
            apply_undo(undo_arch)
            self.assertFalse(archive_path_for(cfg_file).exists())

            sources3 = scan_sources(root / "decks.toml")
            archive_card(cfg_file, sources3, deck_index=1, card_index=0)
            self.assertEqual([d.name for d in load_decks(root / "decks.toml")], ["AI"])
            solo_after = solo_path.read_text(encoding="utf-8")
            self.assertNotIn("decks = []", solo_after)
            solo_archived = load_archived_cards(cfg_file)[0]
            self.assertIsNotNone(solo_archived.deck_raw)
            self.assertIn("custom_flag = true", solo_archived.deck_raw)

            sources4 = scan_sources(root / "decks.toml")
            restore_archived_card(cfg_file, sources4, solo_archived, 0, 0)
            self.assertEqual([d.name for d in load_decks(root / "decks.toml")], ["AI", "Solo"])
            self.assertIn("custom_flag = true", solo_path.read_text(encoding="utf-8"))
            self.assertIn("# Solo deck header", solo_path.read_text(encoding="utf-8"))

    def test_refuses_archiving_last_card_in_only_deck(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_file = root / "decks.toml"
            cfg_file.write_text(
                '[[decks]]\nname = "Only"\n[[decks.cards]]\ntitle = "A"\nbody = "B"\n',
                encoding="utf-8",
            )
            sources = scan_sources(cfg_file)
            with self.assertRaisesRegex(StorageError, "only deck"):
                archive_card(cfg_file, sources, 0, 0)

    def test_detects_external_modification_before_save_and_undo(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_file = self.make_multi_file_config(root)
            ai_path = root / "decks" / "00-ai.toml"
            sources = scan_sources(root / "decks.toml")

            ai_path.write_text(ai_path.read_text(encoding="utf-8") + "# external\n", encoding="utf-8")
            with self.assertRaises(ExternalModificationError):
                save_edited_card(sources, 0, 0, "Clash", "T", "Body")

            sources2 = scan_sources(root / "decks.toml")
            undo = save_edited_card(sources2, 0, 0, "Mine", "T", "Body")
            ai_path.write_text(ai_path.read_text(encoding="utf-8") + "# later edit\n", encoding="utf-8")
            with self.assertRaises(ExternalModificationError):
                apply_undo(undo)

    def test_edits_creates_archives_and_moves_inline_cards_array(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_file = root / "decks.toml"
            cfg_file.write_text(
                '[[decks]]\nname = "Inline"\n'
                'cards = [{ title = "A", body = "Alpha" }, { title = "B", body = "Beta" }]\n\n'
                '[[decks]]\nname = "Standard"\n'
                '[[decks.cards]]\ntitle = "S"\nbody = "Std"\n',
                encoding="utf-8",
            )
            sources = scan_sources(cfg_file)
            save_edited_card(sources, 0, 0, "A2", "A", "Updated alpha")
            self.assertEqual(load_decks(cfg_file)[0].cards[0].title, "A2")

            sources2 = scan_sources(cfg_file)
            create_card(sources2, 0, "C", "", "Gamma")
            self.assertEqual([c.title for c in load_decks(cfg_file)[0].cards], ["A2", "B", "C"])

            sources3 = scan_sources(cfg_file)
            move_card(sources3, 0, 1, 1)
            reloaded = load_decks(cfg_file)
            self.assertEqual([c.title for c in reloaded[0].cards], ["A2", "C"])
            self.assertEqual([c.title for c in reloaded[1].cards], ["S", "B"])

            sources4 = scan_sources(cfg_file)
            archive_card(cfg_file, sources4, 0, 0)
            archived = load_archived_cards(cfg_file)[0]
            sources5 = scan_sources(cfg_file)
            restore_archived_card(cfg_file, sources5, archived, 0, 0)
            self.assertEqual([c.title for c in load_decks(cfg_file)[0].cards], ["A2", "C"])

    def test_edits_inline_decks_array_and_quoted_headers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inline_file = root / "inline.toml"
            inline_file.write_text(
                'decks = [{ name = "One", cards = [{ title = "A", body = "Old" }] }]\n',
                encoding="utf-8",
            )
            sources = scan_sources(inline_file)
            save_edited_card(sources, 0, 0, "A+", "A", "New")
            self.assertEqual(load_decks(inline_file)[0].cards[0].title, "A+")

            quoted_file = root / "quoted.toml"
            quoted_file.write_text(
                '[["decks"]]\nname = "Quoted"\n'
                '[["decks"."cards"]]\ntitle = "Q"\nbody = "Before"\n',
                encoding="utf-8",
            )
            qsources = scan_sources(quoted_file)
            save_edited_card(qsources, 0, 0, "Q2", "Q", "After")
            self.assertEqual(load_decks(quoted_file)[0].cards[0].body, "After\n")

    def test_preserves_crlf_line_endings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_file = root / "decks.toml"
            cfg_file.write_bytes(
                b'[[decks]]\r\nname = "Win"\r\n[[decks.cards]]\r\ntitle = "A"\r\nbody = "Old"\r\n'
            )
            sources = scan_sources(cfg_file)
            save_edited_card(sources, 0, 0, "A", "", "Line 1\nLine 2")
            raw = cfg_file.read_bytes()
            self.assertIn(b"\r\n", raw)
            self.assertNotIn(b"\n", raw.replace(b"\r\n", b""))

    def test_multiple_decks_in_same_file_move_last_card_of_first_deck(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_file = root / "decks.toml"
            cfg_file.write_text(
                '[[decks]]\nname = "First"\n[[decks.cards]]\ntitle = "One"\nbody = "1"\n\n'
                '[[decks]]\nname = "Second"\n[[decks.cards]]\ntitle = "Two"\nbody = "2"\n',
                encoding="utf-8",
            )
            sources = scan_sources(cfg_file)
            undo = move_card(sources, 0, 0, 1)
            reloaded = load_decks(cfg_file)
            self.assertEqual([d.name for d in reloaded], ["Second"])
            self.assertEqual([c.title for c in reloaded[0].cards], ["Two", "One"])
            apply_undo(undo)
            self.assertEqual([d.name for d in load_decks(cfg_file)], ["First", "Second"])

    def test_swap_cards_preserves_comments_inline_arrays_and_undo(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_file = self.make_multi_file_config(root)
            ai_path = root / "decks" / "00-ai.toml"
            ai_before = ai_path.read_text(encoding="utf-8")

            sources = scan_sources(root / "decks.toml")
            undo = swap_cards(sources, deck_index=0, first_index=0, second_index=1)
            reloaded = load_app_config(cfg_file)
            self.assertEqual([c.title for c in reloaded.decks[0].cards], ["Second", "Tone"])

            ai_after = ai_path.read_text(encoding="utf-8")
            self.assertIn("# Header comment stays", ai_after)
            self.assertIn("# inline comment", ai_after)
            self.assertTrue(ai_after.rstrip().endswith("# Trailing file comment stays"))

            apply_undo(undo)
            self.assertEqual(ai_path.read_text(encoding="utf-8"), ai_before)

            # Inline cards array and EOF-without-newline AoT both swap cleanly.
            inline_file = root / "inline.toml"
            inline_file.write_text(
                '[[decks]]\nname = "In"\n'
                'cards = [{ title = "A", body = "1" }, { title = "B", body = "2" }]\n',
                encoding="utf-8",
            )
            swap_cards(scan_sources(inline_file), 0, 0, 1)
            self.assertEqual([c.title for c in load_decks(inline_file)[0].cards], ["B", "A"])

            no_eof_nl = root / "no_nl.toml"
            no_eof_nl.write_text(
                '[[decks]]\nname = "Tight"\n'
                '[[decks.cards]]\ntitle = "A"\nbody = "1"\n'
                '[[decks.cards]]\ntitle = "B"\nbody = "2"',
                encoding="utf-8",
            )
            swap_cards(scan_sources(no_eof_nl), 0, 0, 1)
            self.assertEqual([c.title for c in load_decks(no_eof_nl)[0].cards], ["B", "A"])

    def test_swap_decks_across_files_and_same_file_with_undo(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_file = self.make_multi_file_config(root)
            decks_root = root / "decks.toml"
            decks_before = decks_root.read_text(encoding="utf-8")

            # Cross-file swap writes deck_order into decks.toml and preserves comments.
            sources = scan_sources(decks_root)
            undo = swap_decks(decks_root, sources, 0, 1)
            self.assertEqual([d.name for d in load_app_config(cfg_file).decks], ["Solo", "AI"])
            self.assertEqual([d.name for d in scan_sources(decks_root).decks], ["Solo", "AI"])
            self.assertIn("# Root include comment", decks_root.read_text(encoding="utf-8"))

            apply_undo(undo)
            self.assertEqual(decks_root.read_text(encoding="utf-8"), decks_before)
            self.assertEqual([d.name for d in load_decks(decks_root)], ["AI", "Solo"])

            # Same-file swap without deck_order reorders [[decks]] directly in place.
            single = root / "single.toml"
            single.write_text(
                '# Header\n[[decks]]\nname = "One"\n'
                '[[decks.cards]]\ntitle = "A"\nbody = "1"\n\n'
                '[[decks]]\nname = "Two"\n'
                '[[decks.cards]]\ntitle = "B"\nbody = "2"\n\n'
                '# EOF\n',
                encoding="utf-8",
            )
            single_before = single.read_text(encoding="utf-8")
            undo_single = swap_decks(single, scan_sources(single), 0, 1)
            self.assertEqual([d.name for d in load_decks(single)], ["Two", "One"])
            single_after = single.read_text(encoding="utf-8")
            self.assertNotIn("deck_order", single_after)
            self.assertTrue(single_after.rstrip().endswith("# EOF"))
            apply_undo(undo_single)
            self.assertEqual(single.read_text(encoding="utf-8"), single_before)

            # Duplicate deck names across separate files fail clearly instead of silently misordering.
            dup_root = root / "dup.toml"
            (root / "dup_parts").mkdir()
            dup_root.write_text('include = ["dup_parts/*.toml"]\n', encoding="utf-8")
            for fname in ("a.toml", "b.toml"):
                (root / "dup_parts" / fname).write_text(
                    '[[decks]]\nname = "Same"\n[[decks.cards]]\ntitle = "X"\nbody = "Y"\n',
                    encoding="utf-8",
                )
            with self.assertRaisesRegex(StorageError, "duplicate names"):
                swap_decks(dup_root, scan_sources(dup_root), 0, 1)

    def test_create_deck_multi_file_single_file_and_undo(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_file = self.make_multi_file_config(root)
            decks_root = root / "decks.toml"

            # Multi-file include setup creates decks/notes.toml and deletes it on undo.
            undo = create_deck(
                decks_root,
                scan_sources(decks_root),
                deck_name="Notes",
                title="First note",
                key="N",
                body="Remember this.",
            )
            created_file = root / "decks" / "notes.toml"
            self.assertTrue(created_file.is_file())
            self.assertIn("Notes", [d.name for d in load_app_config(cfg_file).decks])

            with self.assertRaisesRegex(StorageError, "already exists"):
                create_deck(decks_root, scan_sources(decks_root), "notes", "T", "", "B")

            apply_undo(undo)
            self.assertFalse(created_file.exists())
            self.assertNotIn("Notes", [d.name for d in load_app_config(cfg_file).decks])

            # Single-file config appends [[decks]] directly and reverts cleanly on undo.
            single = root / "single.toml"
            single.write_text(
                '[[decks]]\nname = "One"\n[[decks.cards]]\ntitle = "A"\nbody = "1"\n',
                encoding="utf-8",
            )
            before = single.read_text(encoding="utf-8")
            undo_single = create_deck(single, scan_sources(single), "Two", "B", "", "2")
            self.assertEqual([d.name for d in load_decks(single)], ["One", "Two"])
            apply_undo(undo_single)
            self.assertEqual(single.read_text(encoding="utf-8"), before)

    def test_rename_deck_updates_deck_order_and_undoes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_file = self.make_multi_file_config(root)
            decks_root = root / "decks.toml"
            swap_decks(decks_root, scan_sources(decks_root), 0, 1)
            self.assertEqual([d.name for d in load_app_config(cfg_file).decks], ["Solo", "AI"])

            undo = rename_deck(decks_root, scan_sources(decks_root), 0, "Personal")
            self.assertEqual([d.name for d in load_app_config(cfg_file).decks], ["Personal", "AI"])
            self.assertIn("Personal", decks_root.read_text(encoding="utf-8"))

            with self.assertRaisesRegex(StorageError, "already exists"):
                rename_deck(decks_root, scan_sources(decks_root), 0, "ai")

            apply_undo(undo)
            self.assertEqual([d.name for d in load_app_config(cfg_file).decks], ["Solo", "AI"])


if __name__ == "__main__":
    unittest.main()
