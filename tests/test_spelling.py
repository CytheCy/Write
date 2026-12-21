"""Spelling integration and document preservation tests."""
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import tempfile
import unittest
from unittest.mock import patch

from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtGui import QContextMenuEvent, QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QTextEdit

from main import MainWindow
from spelling import prose_words


class SpellingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.temp = tempfile.TemporaryDirectory()
        QSettings.setDefaultFormat(QSettings.Format.IniFormat)
        QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, cls.temp.name)
        QSettings.setPath(QSettings.Format.NativeFormat, QSettings.Scope.UserScope, cls.temp.name)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def setUp(self):
        QSettings('Write', 'Write').clear()
        self.project_settings_temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.project_settings_temp.cleanup)
        QSettings('Write', 'Write').setValue('project_tree_path', self.project_settings_temp.name)
        self.window = MainWindow()
        self.editor = self.window.editor
        self.spelling = self.editor.spelling

    def tearDown(self):
        self.editor.document().setModified(False)
        self.window._saved_text = self.editor.toPlainText()
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()

    def marked(self):
        self.spelling.refresh()
        return [s.cursor.selectedText() for s in self.editor.extraSelections()]

    def test_unicode_and_formatting_preservation(self):
        self.editor.setPlainText('😀 **speling** hello')
        self.editor.moveCursor(QTextCursor.MoveOperation.End)
        self.editor.insertPlainText(' world')
        doc = self.editor.document()
        before = (self.editor.toPlainText(), doc.availableUndoSteps(), doc.isModified(), self.editor.textCursor().position())
        self.assertEqual(self.marked(), ['speling'])
        for theme in ('tokyo-night', 'everforest-dark'):
            self.window.set_theme(theme)
            self.assertEqual(self.marked(), ['speling'])
        after = (self.editor.toPlainText(), doc.availableUndoSteps(), doc.isModified(), self.editor.textCursor().position())
        self.assertEqual(before, after)

    def test_markdown_exclusions_and_plain_text(self):
        source = 'speling `typpo` [helo](typpo) https://typpo.test\n```python\ntyppo\n```\n    typpo\n'
        self.editor.setPlainText(source)
        self.assertEqual(self.marked(), ['speling', 'helo'])
        self.window.highlighter.enabled = False
        self.assertIn('typpo', self.marked())
        words = [word for _, _, word in prose_words("don't don’t user_name abc123 name@example.test")]
        self.assertEqual(words, ["don't", 'don’t'])

    def test_suggestion_replacement_is_one_undo_step(self):
        self.editor.setPlainText('😀 Speling and speling')
        self.assertIn('Spelling', self.spelling.suggestions('Speling'))
        self.spelling.refresh()
        selections = self.editor.extraSelections()
        cursor = QTextCursor(selections[0].cursor)
        self.spelling.replace(cursor, 'Spelling')
        self.assertEqual(self.editor.toPlainText(), '😀 Spelling and speling')
        self.editor.undo()
        self.assertEqual(self.editor.toPlainText(), '😀 Speling and speling')

    def test_personal_dictionary_ignore_and_toggle_persist(self):
        self.editor.setPlainText('speling typpo')
        self.spelling.accept_word('speling')
        self.spelling.accept_word('typpo', permanent=True)
        self.assertEqual(self.marked(), [])
        self.window.spell_check_action.setChecked(False)
        restored = MainWindow()
        try:
            self.assertFalse(restored.editor.spelling.enabled)
            self.assertIn('typpo', restored.editor.spelling.personal)
            self.assertNotIn('speling', restored.editor.spelling.ignored)
        finally:
            restored.close()
            restored.deleteLater()
        self.window.spell_check_action.setChecked(True)
        self.editor.setPlainText('helo')
        self.assertEqual(self.marked(), ['helo'])
        self.window.spell_check_action.setChecked(False)
        self.assertEqual(self.editor.extraSelections(), [])

    def test_context_menu_corrects_clicked_occurrence(self):
        self.window.show()
        self.editor.setPlainText('speling and speling')
        self.app.processEvents()
        cursor = QTextCursor(self.editor.document())
        cursor.setPosition(15)
        menu = self.spelling.context_menu(self.editor.cursorRect(cursor).center())
        try:
            action = next(a for a in menu.actions() if a.text() == 'spelling')
            action.trigger()
            self.assertEqual(self.editor.toPlainText(), 'speling and spelling')
        finally:
            menu.deleteLater()

    def test_menu_uses_underline_between_multiline_code_spans(self):
        self.window.show()
        self.editor.setPlainText('`code\nend` speling `start\ncode`')
        self.app.processEvents()
        self.assertEqual(self.marked(), ['speling'])
        cursor = self.editor.document().find('speling')
        cursor.setPosition(cursor.selectionStart() + 3)
        menu = self.spelling.context_menu(self.editor.cursorRect(cursor).center())
        try:
            self.assertIn('spelling', [action.text() for action in menu.actions()])
        finally:
            menu.deleteLater()

    def test_first_right_click_keeps_word_when_view_restores(self):
        self.window.show()
        editor = self.editor
        editor.setPlainText('hello world\n' * 10 + 'hello speling\n' + 'hello world\n' * 60)
        self.app.processEvents()
        self.assertEqual(self.marked(), ['speling'])
        clicked = editor.document().find('speling')
        clicked.setPosition(clicked.selectionStart() + 3)
        # A pending view restoration moves a different line under the mouse
        # during the press, before the platform sends the context menu event.
        editor.preserve_view_at(editor.textCursor())
        editor.verticalScrollBar().setValue(80)
        point = editor.cursorRect(clicked).center()
        self.assertTrue(editor.viewport().rect().contains(point))
        QTest.mouseClick(editor.viewport(), Qt.MouseButton.RightButton, pos=point)
        self.assertNotEqual(editor.cursorForPosition(point).position(), clicked.position())

        labels = []

        def correct():
            menu = self.app.activePopupWidget()
            try:
                for action in menu.actions():
                    labels.append(action.text())
                    if action.text() == 'spelling':
                        action.trigger()
                        break
            finally:
                menu.close()

        event = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, point,
                                  editor.viewport().mapToGlobal(point))
        QTimer.singleShot(0, correct)
        editor.contextMenuEvent(event)
        self.assertIn('spelling', labels)
        self.assertIn('hello spelling', editor.toPlainText())

    def test_right_click_does_not_reveal_markdown_at_dismissed_caret(self):
        self.window.show()
        self.app.processEvents()
        editor = self.editor
        for count in (80, 240):
            with self.subTest(count=count):
                line = '**Bold words** with *speling* and prose. ' * 9
                editor.setPlainText('\n'.join([line] * count),
                                    defer_presentation=count > 128)
                self.spelling.timer.stop()
                self.spelling.cancel_batch()
                editor.setFocus()
                editor.setTextCursor(QTextCursor(editor.document().firstBlock()))
                editor.dismiss_cursor()
                word = editor.document().find('speling',
                                             editor.document().findBlockByNumber(count // 2).position())
                anchor = QTextCursor(word)
                anchor.setPosition(word.selectionStart())
                for _ in range(4):
                    bar = editor.verticalScrollBar()
                    bar.setValue(bar.value() + editor.cursorRect(anchor).top() - 200)
                    self.app.processEvents()
                editor.viewport().repaint()
                before = editor.cursorRect(anchor)
                self.assertTrue(editor.viewport().rect().contains(before.center()))
                self.assertIsNone(editor.highlighter.active_block)
                QTest.mouseClick(editor.viewport(), Qt.MouseButton.RightButton,
                                 pos=before.center())
                self.app.processEvents()
                editor.viewport().repaint()
                self.assertIsNone(editor.highlighter.active_block)
                self.assertEqual(editor.cursorRect(anchor), before)
                # A subsequent normal click must still reveal source for editing.
                QTest.mouseClick(editor.viewport(), Qt.MouseButton.LeftButton,
                                 pos=before.center())
                self.assertFalse(editor._cursor_dismissed)
                self.assertEqual(editor.highlighter.active_block, editor.textCursor().block())

    def test_background_spelling_keeps_visible_word_in_place_during_popup(self):
        self.check_background_spelling_popup(150)

    def test_background_spelling_keeps_word_near_document_end_in_place(self):
        self.check_background_spelling_popup(235)

    def test_background_spelling_keeps_word_in_heading_document_in_place(self):
        self.check_background_spelling_popup(150, '# Heading with speling words. ' * 7)

    def check_background_spelling_popup(self, block_number, line=None):
        self.window.show()
        editor = self.editor
        if line is None:
            line = '**Bold words** with *speling* and prose. ' * 9
        source = '\n'.join([line] * 240)
        editor.setPlainText(source, defer_presentation=True)
        self.spelling.timer.stop()
        self.spelling.cancel_batch()
        editor.setFocus()
        editor.setTextCursor(QTextCursor(editor.document().firstBlock()))
        word = editor.document().find('speling',
                                     editor.document().findBlockByNumber(block_number).position())
        anchor = QTextCursor(word)
        anchor.setPosition(word.selectionStart())
        for _ in range(4):
            bar = editor.verticalScrollBar()
            bar.setValue(bar.value() + editor.cursorRect(anchor).top() - 200)
            self.app.processEvents()
        editor.viewport().repaint()
        before = editor.cursorRect(anchor)
        self.assertTrue(editor.viewport().rect().contains(before.center()))
        document = editor.document()
        document.setModified(False)
        undo_steps = document.availableUndoSteps()
        caret = editor.textCursor().position()
        layout = document.documentLayout()
        measured_before = set(layout.measured)
        observed = []
        build_menu = self.spelling.context_menu

        def make_menu(point, target=None):
            menu = build_menu(point, target)

            def scan():
                try:
                    # Real selection construction asks Qt to shape paragraphs
                    # above the viewport; no scroll request is injected here.
                    for _ in range(10000):
                        self.spelling.process_batch()
                        self.spelling.batch_timer.stop()
                        editor.viewport().repaint()
                        observed.append(editor.cursorRect(anchor).top())
                        if self.spelling._pending_start is None:
                            break
                finally:
                    menu.close()

            menu.aboutToShow.connect(lambda: QTimer.singleShot(0, scan))
            return menu

        event = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, before.center(),
                                  editor.viewport().mapToGlobal(before.center()))
        with patch.object(self.spelling, 'context_menu', side_effect=make_menu):
            editor.contextMenuEvent(event)
        self.app.processEvents()
        editor.viewport().repaint()
        self.assertIsNone(self.spelling._pending_start)
        self.assertTrue(set(layout.measured) - measured_before)
        self.assertTrue(observed)
        self.assertTrue(all(abs(top - before.top()) <= 1 for top in observed),
                        (before.top(), min(observed), max(observed)))
        self.assertEqual(editor.cursorRect(anchor), before)
        self.assertEqual(editor.textCursor().position(), caret)
        self.assertEqual(editor.toPlainText(), source)
        self.assertFalse(document.isModified())
        self.assertEqual(document.availableUndoSteps(), undo_steps)

    def test_spelling_popup_keeps_word_horizontal_position(self):
        self.window.show()
        editor = self.editor
        # Give Qt room to scroll horizontally, with the editing caret away
        # from the misspelled word being right-clicked.
        editor.setLineWrapMode(QTextEdit.LineWrapMode.FixedPixelWidth)
        editor.setLineWrapColumnOrWidth(3000)
        source = 'hello ' * 8 + 'speling ' + 'world ' * 100
        build_menu = self.spelling.context_menu
        for horizontal, correct in ((0, False), (100, True)):
            with self.subTest(horizontal=horizontal, correct=correct):
                editor.setPlainText(source)
                editor.moveCursor(QTextCursor.MoveOperation.End)
                self.app.processEvents()
                editor.horizontalScrollBar().setValue(horizontal)
                clicked = QTextCursor(editor.document())
                clicked.setPosition(source.index('speling') + 3)
                before = editor.cursorRect(clicked).left()
                caret = editor.textCursor().position()
                position = editor.cursorRect(clicked).center()
                self.assertTrue(editor.viewport().rect().contains(position))
                self.assertGreater(editor.horizontalScrollBar().maximum(), horizontal)
                observed = []

                def make_menu(point, target=None):
                    menu = build_menu(point, target)

                    def interact():
                        try:
                            # Exercise the visibility request made by native
                            # focus handling while a popup owns focus.
                            editor.ensureCursorVisible()
                            observed.append(editor.cursorRect(clicked).left())
                            observed.append(editor.textCursor().position())
                            if correct:
                                next(a for a in menu.actions()
                                     if a.text() == 'spelling').trigger()
                        finally:
                            menu.close()

                    menu.aboutToShow.connect(lambda: QTimer.singleShot(0, interact))
                    return menu

                QTest.mouseClick(editor.viewport(), Qt.MouseButton.RightButton, pos=position)
                self.assertEqual(editor.cursorRect(clicked).left(), before)
                event = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, position,
                                          editor.viewport().mapToGlobal(position))
                with patch.object(self.spelling, 'context_menu', side_effect=make_menu):
                    editor.contextMenuEvent(event)
                self.app.processEvents()
                self.assertEqual(observed, [before, caret])
                # Replacement moves live cursors to the end of inserted text.
                clicked.setPosition(source.index('speling') + 3)
                self.assertEqual(editor.cursorRect(clicked).left(), before)
                self.assertEqual(editor.horizontalScrollBar().value(), horizontal)
                self.assertEqual(editor.toPlainText(),
                                 source.replace('speling', 'spelling') if correct else source)
                if correct:
                    editor.undo()
                    self.assertEqual(editor.toPlainText(), source)
                # Closing the menu releases the guard for normal navigation.
                editor.moveCursor(QTextCursor.MoveOperation.End)
                editor.ensureCursorVisible()
                self.assertGreater(editor.horizontalScrollBar().value(), horizontal)


if __name__ == '__main__':
    unittest.main()
