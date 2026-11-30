"""Editing keeps the caret at its previous height within the viewport."""
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import random
import unittest

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont, QInputMethodEvent, QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from main import MarkdownHighlighter, NoteEditor
from themes import THEMES


class EditViewportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.editor = NoteEditor()
        self.editor.resize(620, 480)
        self.highlighter = MarkdownHighlighter(
            self.editor.document(), THEMES['catppuccin-mocha'], self.editor)
        self.editor.show()
        self.editor.setFocus()

    def tearDown(self):
        self.editor.close()
        self.editor.deleteLater()
        self.app.processEvents()

    def prepare(self, count=240, line='Words across the page. ' * 7, fraction=0.5):
        editor = self.editor
        editor.setPlainText('\n'.join([line] * count), defer_presentation=count > 128)
        cursor = QTextCursor(editor.document().findBlockByNumber(count // 2))
        cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock)
        editor.setTextCursor(cursor)
        QTest.qWait(30)
        bar = editor.verticalScrollBar()
        bar.setValue(bar.value() + editor.cursorRect().top()
                     - round(editor.viewport().height() * fraction))
        QTest.qWait(30)

    def check_edit(self, action):
        before = self.editor.cursorRect().top()
        action()
        QTest.qWait(60)
        self.assertLessEqual(abs(self.editor.cursorRect().top() - before), 1)

    def test_enter_backspace_undo_redo_and_typing(self):
        for count in (80, 240):
            for fraction in (0.2, 0.5, 0.8):
                with self.subTest(count=count, fraction=fraction):
                    self.prepare(count, fraction=fraction)
                    self.check_edit(lambda: QTest.keyClick(self.editor, Qt.Key.Key_Return))
                    self.check_edit(lambda: QTest.keyClick(self.editor, Qt.Key.Key_Backspace))
                    self.check_edit(self.editor.undo)
                    self.check_edit(self.editor.redo)
                    self.check_edit(lambda: QTest.keyClicks(self.editor, ' more words' * 12))

    def test_cut_and_paste_multiline_selection_in_both_directions(self):
        for count in (80, 240):
            for backwards in (False, True):
                with self.subTest(count=count, backwards=backwards):
                    self.prepare(count)
                    cursor = self.editor.textCursor()
                    end = cursor.position()
                    cursor.movePosition(QTextCursor.MoveOperation.PreviousBlock, n=3)
                    start = cursor.position()
                    cursor.setPosition(end if backwards else start)
                    cursor.setPosition(start if backwards else end, QTextCursor.MoveMode.KeepAnchor)
                    self.editor.setTextCursor(cursor)
                    QTest.qWait(30)
                    self.check_edit(self.editor.cut)
                    self.check_edit(self.editor.paste)
                    QApplication.clipboard().setText('\n'.join(['Pasted paragraph'] * 30))
                    self.check_edit(self.editor.paste)

    def test_programmatic_cursor_edits(self):
        self.prepare()
        self.check_edit(lambda: self.editor.textCursor().insertText('\nNew paragraph\n'))

    def test_input_method_and_paste_replacing_selection(self):
        self.prepare()
        event = QInputMethodEvent()
        event.setCommitString(' committed text\nnew line')
        self.check_edit(lambda: QApplication.sendEvent(self.editor, event))
        cursor = self.editor.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.PreviousBlock,
                            QTextCursor.MoveMode.KeepAnchor, 2)
        self.editor.setTextCursor(cursor)
        QTest.qWait(30)
        QApplication.clipboard().setText('Replacement\n' * 20)
        self.check_edit(lambda: QTest.keyClick(
            self.editor, Qt.Key.Key_V, Qt.KeyboardModifier.ControlModifier))

    def test_enter_continues_markdown_lists_without_moving_caret_height(self):
        for line, marker in (('- Item', '- '), ('1. Item', '2. ')):
            with self.subTest(line=line):
                self.prepare(line=line)
                self.check_edit(lambda: QTest.keyClick(self.editor, Qt.Key.Key_Return))
                self.assertEqual(self.editor.textCursor().block().text(), marker)

    def test_scroll_limits_and_document_replacement(self):
        self.editor.setPlainText('Short note')
        self.editor.moveCursor(QTextCursor.MoveOperation.End)
        QTest.qWait(30)
        QTest.keyClick(self.editor, Qt.Key.Key_Return)
        QTest.qWait(30)
        self.assertEqual(self.editor.verticalScrollBar().value(), 0)
        self.assertTrue(self.editor.viewport().rect().intersects(self.editor.cursorRect()))
        self.prepare()
        QTest.keyClick(self.editor, Qt.Key.Key_Return)
        self.editor.setPlainText('Replacement document')
        QTest.qWait(30)
        self.assertEqual(self.editor.verticalScrollBar().value(), 0)
        self.assertIsNone(self.editor._edit_view_top)

    def test_navigation_and_scrolling_still_move_view(self):
        self.prepare()
        top = self.editor.cursorRect().top()
        QTest.keyClick(self.editor, Qt.Key.Key_Up)
        QTest.qWait(30)
        self.assertLess(self.editor.cursorRect().top(), top)
        bar = self.editor.verticalScrollBar()
        value = bar.value()
        bar.setValue(value + 80)
        QTest.qWait(30)
        self.assertEqual(bar.value(), value + 80)

    def test_mixed_edits_keep_wrapped_paragraphs_from_overlapping(self):
        editor = self.editor
        editor.resize(1040, 700)
        editor.setFont(QFont('Noto Sans', 16))
        editor.set_paragraph_spacing(14)
        editor.setPlainText('\n\n'.join(
            'A paragraph with words around the wide tree. ' * (1 + i % 9)
            for i in range(180)), defer_presentation=True)
        QTest.qWait(40)
        cursor = QTextCursor(editor.document().findBlockByNumber(150))
        cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock)
        editor.setTextCursor(cursor)
        QTest.qWait(40)
        rng = random.Random(12)
        for step in range(200):
            cursor = editor.textCursor()
            cursor.setPosition(max(0, min(editor.document().characterCount() - 1,
                                          cursor.position() + rng.randint(-300, 300))))
            editor.setTextCursor(cursor)
            action = rng.randrange(5)
            if action == 0:
                QTest.keyClick(editor, Qt.Key.Key_Return)
            elif action == 1:
                QTest.keyClick(editor, Qt.Key.Key_Backspace)
            elif action == 2:
                cursor = editor.textCursor()
                cursor.movePosition(QTextCursor.MoveOperation.NextCharacter,
                                    QTextCursor.MoveMode.KeepAnchor, rng.randint(1, 100))
                cursor.removeSelectedText()
            elif action == 3:
                QTest.keyClicks(editor, 'more words ' * 20)
            else:
                QApplication.clipboard().setText('pasted text ' * 20 + '\n' +
                                                'second line ' * 20)
                editor.paste()
            QTest.qWait(10)
            layout = editor.document().documentLayout()
            for number in list(layout.measured):
                block = editor.document().findBlockByNumber(number)
                rect = layout.blockBoundingRect(block)
                lines = block.layout()
                height = sum(lines.lineAt(i).height() for i in range(lines.lineCount()))
                with self.subTest(step=step, block=number):
                    self.assertAlmostEqual(rect.height(), height)
                    self.assertAlmostEqual(layout.heights.values[number], height + 14)


if __name__ == '__main__':
    unittest.main()
