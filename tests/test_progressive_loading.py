"""Viewport work, retained sessions and asynchronous search remain correct."""
import gc
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PySide6.QtCore import QCoreApplication, QEvent, QSettings
from PySide6.QtGui import QPalette, QTextCursor
from PySide6.QtWidgets import QApplication, QMessageBox

from main import MainWindow, MarkdownHighlighter
from viewport_layout import Heights


class HeightsTests(unittest.TestCase):
    def test_prefix_updates_and_position_lookup(self):
        heights = Heights([10., 20., 30., 40.])
        self.assertEqual([heights.prefix(i) for i in range(5)], [0, 10, 30, 60, 100])
        self.assertEqual([heights.at(y) for y in (-1, 0, 9, 10, 29, 30, 99, 1000)],
                         [0, 0, 0, 1, 1, 2, 3, 3])
        heights.set(1, 40.)
        self.assertEqual(heights.prefix(4), 120)
        self.assertEqual(heights.at(49), 1)
        self.assertEqual(heights.at(50), 2)


class ProgressiveLoadingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        settings = QSettings(str(self.root / 'settings.ini'), QSettings.Format.IniFormat)
        settings.setValue('project_tree_path', str(self.root))
        settings.setValue('spell_check', False)
        with patch('main.QSettings', return_value=settings):
            self.window = MainWindow()
        self.window.show()
        self.app.processEvents()

    def tearDown(self):
        self.window._updating = True
        self.window.close()
        self.window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.temp.cleanup()
        gc.collect()

    def note(self, name, source):
        path = self.root / name
        path.write_text(source)
        return path

    def test_large_file_formats_and_measures_only_a_viewport(self):
        w = self.window
        source = 'Ordinary prose.\n' * 5000
        path = self.note('large.md', source)
        original = MarkdownHighlighter.highlightBlock
        calls = []
        def highlight(highlighter, text):
            calls.append(text)
            return original(highlighter, text)
        with patch.object(MarkdownHighlighter, 'highlightBlock', highlight):
            w.open_file(path, focus_editor=False)
            self.app.processEvents()
        self.assertLess(len(calls), 200)
        layout = w.editor.document().documentLayout()
        self.assertLess(len(layout.measured), 100)
        self.assertEqual(w.editor.toPlainText(), source)
        self.assertFalse(w.has_unsaved_changes())

    def test_large_hidden_scratchpad_keeps_presentation_bounded(self):
        w = self.window
        source = '---\nscratch:' + 'Scratch text\n' * 5000 + '---\nMain body'
        w.open_file(self.note('scratch.md', source), focus_editor=False)
        self.app.processEvents()
        scratch = w.scratchpad_editor
        self.assertGreater(scratch.document().blockCount(), 4000)
        self.assertTrue(scratch.highlighter.progressive)
        self.assertLess(len(scratch.document().documentLayout().measured), 200)
        self.assertEqual(w.editor.toPlainText(), 'Main body')
        self.assertFalse(w.has_unsaved_changes())

    def test_repainting_an_unchanged_viewport_does_not_invalidate_layout(self):
        w = self.window
        w.open_file(self.note('idle.md', 'Ordinary prose\n' * 1000), focus_editor=False)
        for _ in range(4):
            self.app.processEvents()
        layout = w.editor.document().documentLayout()
        with patch.object(layout, 'documentChanged', wraps=layout.documentChanged) as changes:
            for _ in range(3):
                w.editor.viewport().repaint()
            changes.assert_not_called()

    def test_jump_into_offscreen_code_uses_indexed_fence_context(self):
        w = self.window
        w.open_file(self.note('code.md', 'Prose\n' * 500 + '```python\n' + 'x = 1\n' * 500 + '```\nEnd'))
        block = w.editor.document().findBlockByNumber(800)
        self.assertEqual(block.userState(), 1)
        w.editor.setTextCursor(QTextCursor(block))
        w.editor.ensureCursorVisible()
        self.app.processEvents()
        self.assertEqual(w.editor.block_data(block).presentation_generation, w.highlighter.generation)
        self.assertTrue(w.editor.viewport().rect().intersects(w.editor.cursorRect()))
        self.assertFalse(w.has_unsaved_changes())

    def test_text_is_drawn_at_the_same_position_as_hit_testing(self):
        w = self.window
        w.open_file(self.note('position.md', '\n' * 8 + 'XXXX' + '\n' * 200), focus_editor=False)
        self.app.processEvents()
        editor = w.editor
        editor.dismiss_cursor()
        block = editor.document().lastBlock()
        rect = editor.cursorRect(QTextCursor(block))
        image = editor.viewport().grab().toImage()
        background = editor.palette().color(QPalette.ColorRole.Base)
        ink = sum(image.pixelColor(x, y) != background
                  for x in range(rect.left(), rect.left() + 60)
                  for y in range(rect.top(), rect.bottom() + 1))
        self.assertGreater(ink, 20)

    def test_collapsed_rule_uses_its_text_height_and_separate_paragraph_spacing(self):
        w = self.window
        w.open_file(self.note('rule.md', 'Before\n---\nAfter' + '\n' * 200), focus_editor=False)
        self.app.processEvents()
        w.editor.dismiss_cursor()
        document = w.editor.document()
        layout = document.documentLayout()
        rule = document.findBlockByNumber(1)
        rect = layout.blockBoundingRect(rule)
        self.assertEqual(rect.height(), rule.layout().lineAt(0).height())
        following = layout.blockBoundingRect(rule.next())
        self.assertEqual(following.top(), rect.bottom() + w.editor.paragraph_spacing)

    def test_replacement_cache_reuses_documents_without_reads_or_full_highlights(self):
        w = self.window
        first = self.note('first.md', '# First\n' + '**Text**\n' * 500)
        second = self.note('second.md', 'Other note')
        w.open_file(first, replace_current=True)
        document, highlighter = w.editor.document(), w.highlighter
        w.open_file(second, replace_current=True)
        with patch.object(Path, 'read_bytes', side_effect=AssertionError('Unexpected disk read')):
            with patch.object(highlighter, 'rehighlight', side_effect=AssertionError('Full highlight')):
                w.open_file(first, replace_current=True)
                self.app.processEvents()
        self.assertIs(w.editor.document(), document)
        self.assertIs(w.highlighter, highlighter)

    def test_return_after_resize_preserves_the_reading_anchor_and_selection(self):
        w = self.window
        first = self.note('first.md', ('A long paragraph with words that wrap. ' * 12 + '\n') * 150)
        second = self.note('second.md', 'Other')
        w.open_file(first)
        editor = w.editor
        selected = editor.document().find('paragraph', editor.document().findBlockByNumber(60).position())
        editor.setTextCursor(selected)
        editor.ensureCursorVisible()
        self.app.processEvents()
        anchor = editor.cursorForPosition(editor.viewport().rect().topLeft())
        offset = editor.cursorRect(anchor).top()
        w.open_file(second)
        w.resize(720, 760)
        self.app.processEvents()
        w.activate_tab(0)
        self.app.processEvents()
        self.assertEqual(editor.textCursor().selectedText(), 'paragraph')
        self.assertLessEqual(abs(editor.cursorRect(anchor).top() - offset), 2)

    def test_external_change_invalidates_a_replaced_session(self):
        w = self.window
        first = self.note('first.md', 'Original')
        second = self.note('second.md', 'Other')
        w.open_file(first, replace_current=True)
        w.open_file(second, replace_current=True)
        first.write_text('Externally changed')
        w.open_file(first, replace_current=True)
        self.assertEqual(w.editor.toPlainText(), 'Externally changed')

    def test_change_during_read_does_not_cache_an_incorrect_disk_version(self):
        w = self.window
        first = self.note('first.md', 'Original')
        second = self.note('second.md', 'Other')
        read_bytes = Path.read_bytes
        def read_and_change(path):
            result = read_bytes(path)
            if path == first:
                first.write_text('Changed during read')
            return result
        with patch.object(Path, 'read_bytes', read_and_change):
            w.open_file(first, replace_current=True)
        self.assertEqual(w.editor.toPlainText(), 'Original')
        w.open_file(second, replace_current=True)
        w.open_file(first, replace_current=True)
        self.assertEqual(w.editor.toPlainText(), 'Changed during read')

    def test_discarded_draft_is_not_restored_from_cache(self):
        w = self.window
        first = self.note('first.md', 'Saved text')
        second = self.note('second.md', 'Other')
        w.open_file(first, replace_current=True)
        w.editor.insertPlainText('Unsaved draft')
        with patch.object(QMessageBox, 'exec', return_value=QMessageBox.StandardButton.Discard):
            w.open_file(second, replace_current=True)
        w.open_file(first, replace_current=True)
        self.assertEqual(w.editor.toPlainText(), 'Saved text')
        self.assertFalse(w.has_unsaved_changes())

    def test_cache_is_bounded(self):
        w = self.window
        for i in range(12):
            w.open_file(self.note(f'{i}.md', f'Note {i}'), replace_current=True)
        self.assertLessEqual(len(w._recent_sessions), 8)
        self.app.processEvents()

    def test_large_outline_populates_after_first_frame_without_reflow(self):
        w = self.window
        w.open_file(self.note('headings.md', ''.join(f'## Heading {i}\nBody\n' for i in range(2000))))
        self.assertEqual(len(w.headings), 2000)
        self.assertEqual(w.heading_list.count(), 0)
        self.assertTrue(w._load_details_pending)
        self.app.processEvents()
        geometry = w.editor.viewport().geometry()
        while w._load_details_pending:
            w.finish_load_details()
        self.assertEqual(w.heading_list.count(), 2000)
        self.assertEqual(w.editor.viewport().geometry(), geometry)
        w.open_file(self.note('replacement.md', 'Replacement'), replace_current=True)
        self.app.processEvents()
        self.assertEqual(w.heading_list.count(), 0)

    def test_cached_markdown_mode_is_independent_of_plain_text_files(self):
        w = self.window
        first = self.note('markdown.md', '# Heading\nBody')
        plain = self.note('plain.txt', '# Literal heading')
        w.open_file(first, replace_current=True)
        w.open_file(plain, replace_current=True)
        self.assertFalse(w.highlighter.enabled)
        w.open_file(first, replace_current=True)
        self.assertTrue(w.highlighter.enabled)

    def test_search_switch_and_edit_cancel_stale_results(self):
        w = self.window
        first = self.note('first.md', 'oldword\n' * 1000)
        second = self.note('second.md', 'newword\n' * 1000)
        w.open_find()
        w.find_input.setText('oldword')
        w.open_file(first, replace_current=True)
        self.assertIsNotNone(w._find_scan)
        w.open_file(second, replace_current=True)
        w.find_input.setText('newword')
        w.editor.insertPlainText('newword ')
        while w._find_scan is not None:
            w.continue_find_scan()
        self.assertEqual(len(w.find_matches), 1001)
        self.assertLess(len(w.editor._find_selections), 50)
        self.assertLess(len(w.editor.document().documentLayout().measured), 100)
        self.assertTrue(w.has_unsaved_changes())
        w.editor.undo()
        self.assertFalse(w.has_unsaved_changes())

    def test_replace_all_waits_for_complete_search_then_undo_restores_source(self):
        w = self.window
        source = '😀 cat catapult\n' * 500
        w.open_file(self.note('replace.md', source))
        w.open_replace()
        w.replace_search_input.setText('cat')
        w.replace_whole_word.setChecked(True)
        w.update_find_matches()
        w.replace_input.setText('dog')
        w.replace_all_matches()
        self.assertEqual(w.editor.toPlainText(), source)
        while w._find_scan is not None:
            w.continue_find_scan()
        self.assertEqual(len(w.find_matches), 500)
        w.replace_all_matches()
        self.assertEqual(w.editor.toPlainText(), source.replace('cat ', 'dog '))
        w.editor.undo()
        self.assertEqual(w.editor.toPlainText(), source)
        self.assertFalse(w.has_unsaved_changes())

    def test_closing_find_cancels_the_snapshot_and_clears_matches(self):
        w = self.window
        w.open_file(self.note('find.md', 'word\n' * 5000))
        w.open_find()
        w.find_input.setText('word')
        w.continue_find_scan()
        w.close_find()
        for _ in range(3):
            self.app.processEvents()
        self.assertIsNone(w._find_scan)
        self.assertIsNone(w._find_document)
        self.assertEqual(w.find_matches, [])
        self.assertEqual(w.editor._find_selections, [])

    def test_table_distant_rows_prepare_on_demand_without_column_shift(self):
        w = self.window
        source = '| A | B |\n| - | - |\n' + '| **value** | text |\n' * 1000
        w.open_file(self.note('table.md', source), focus_editor=False)
        self.app.processEvents()
        editor = w.editor
        layout = next(iter(editor._table_layouts.values()))
        widths = list(layout.natural)
        def prepared():
            return sum(getattr(docs, 'documents', None) is not None for _, docs in layout.rows)
        self.assertLess(prepared(), 40)
        block = editor.document().findBlockByNumber(900)
        editor.setTextCursor(QTextCursor(block))
        editor.ensureCursorVisible()
        self.app.processEvents()
        self.assertLess(prepared(), 80)
        self.assertEqual(layout.natural, widths)
        self.assertFalse(w.has_unsaved_changes())


if __name__ == '__main__':
    unittest.main()
