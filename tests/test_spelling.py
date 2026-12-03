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

                def make_menu(point):
                    menu = build_menu(point)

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
