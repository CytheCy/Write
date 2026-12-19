"""Folder add buttons create named Markdown notes without disturbing drafts."""
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from main import MainWindow


class ProjectFileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.folder = self.root / 'Nested folder'
        self.folder.mkdir()
        self.note = self.root / 'existing.md'
        self.note.write_text('Original')
        settings = QSettings(str(self.root / 'settings.ini'), QSettings.Format.IniFormat)
        settings.setValue('project_tree_path', str(self.root))
        with patch('main.QSettings', return_value=settings):
            self.window = MainWindow(self.note)
        self.window.show()
        self.window.toggle_project_tree()
        self.app.processEvents()

    def tearDown(self):
        self.window._updating = True
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()
        self.temp.cleanup()

    def folder_index(self):
        w = self.window
        # Let QFileSystemModel finish sorting before converting rows to points.
        QTest.qWait(50)
        for _ in range(100):
            index = w.project_model.index(str(self.folder))
            if index.isValid() and w.project_tree.visualRect(index).isValid():
                return index
            QTest.qWait(10)
        self.fail('Folder did not appear in the tree')

    def test_folder_plus_creates_and_opens_note_preserving_dirty_tab(self):
        w = self.window
        w.editor.insertPlainText('Pending ')
        draft = w.editor.toPlainText()
        index = self.folder_index()
        position = w.project_tree.new_file_rect(index).center()
        self.assertEqual(w.project_tree.indexAt(position), index)
        QTest.mouseMove(w.project_tree.viewport(), position)
        with patch('main.QInputDialog.getText', return_value=('My note', True)) as prompt:
            QTest.mouseClick(w.project_tree.viewport(), Qt.MouseButton.LeftButton, pos=position)
        prompt.assert_called_once()
        created = self.folder / 'My note.md'
        self.assertTrue(created.is_file())
        self.assertEqual(created.read_text(), '')
        self.assertEqual(w.current_file, created)
        self.assertEqual(w.editor.toPlainText(), '')
        self.assertFalse(w.has_unsaved_changes())
        w.open_file(self.note)
        self.assertEqual(w.editor.toPlainText(), draft)
        self.assertEqual(self.note.read_text(), 'Pending Original')

    def test_root_plus_preserves_md_extension(self):
        QTest.mouseMove(self.window.project_root_label, self.window.project_root_label.rect().center())
        self.app.processEvents()
        self.assertTrue(self.window.new_project_file_button.isVisible())
        with patch('main.QInputDialog.getText', return_value=('Root note.md', True)):
            self.window.new_project_file_button.click()
        self.assertEqual(self.window.current_file, self.root / 'Root note.md')
        self.assertTrue((self.root / 'Root note.md').is_file())
        self.assertFalse((self.root / 'Root note.md.md').exists())

    def test_cancel_creates_nothing(self):
        with patch('main.QInputDialog.getText', return_value=('Unused', False)):
            self.assertFalse(self.window.create_project_file(self.folder))
        self.assertEqual(list(self.folder.iterdir()), [])
        self.assertEqual(self.window.current_file, self.note)

    def test_duplicate_and_invalid_names_preserve_files(self):
        for name in ('existing', '', '  ', '.', '..', '../outside', '/tmp/outside', 'sub\\note'):
            with self.subTest(name=name), \
                    patch('main.QInputDialog.getText', return_value=(name, True)), \
                    patch('main.QMessageBox.warning') as warning:
                self.assertFalse(self.window.create_project_file(self.root))
                warning.assert_called_once()
            self.assertEqual(self.note.read_text(), 'Original')
            self.assertEqual(self.window.current_file, self.note)

    def test_creation_error_keeps_current_document(self):
        with patch('main.QInputDialog.getText', return_value=('Note', True)), \
                patch('main.QMessageBox.warning') as warning:
            self.assertFalse(self.window.create_project_file(self.root / 'missing'))
        warning.assert_called_once()
        self.assertEqual(self.window.current_file, self.note)

    def test_release_outside_plus_does_not_create_file(self):
        index = self.folder_index()
        tree = self.window.project_tree
        with patch('main.QInputDialog.getText') as prompt:
            QTest.mousePress(tree.viewport(), Qt.MouseButton.LeftButton,
                             pos=tree.new_file_rect(index).center())
            QTest.mouseRelease(tree.viewport(), Qt.MouseButton.LeftButton,
                               pos=tree.visualRect(index).center())
        prompt.assert_not_called()
        self.assertFalse(tree.new_file_rect(self.window.project_model.index(str(self.note))).isEmpty())

    def test_file_plus_creates_nested_sibling_with_hidden_metadata(self):
        w = self.window
        tree = w.project_tree
        parent = w.project_model.index(str(self.note))
        point = tree.new_file_rect(parent).center()
        with patch('main.QInputDialog.getText', return_value=('Child', True)) as prompt:
            QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=point)
        prompt.assert_called_once()
        child_path = self.root / 'Child.md'
        self.assertTrue(child_path.is_file())
        self.assertIn('write-project-parent: existing.md', child_path.read_text())
        child = w.project_model.index(str(child_path))
        self.assertEqual(child.parent(), parent)
        self.assertTrue(tree.isExpanded(parent))
        self.assertTrue(tree.visualRect(child).isValid())
        self.assertGreater(tree.visualRect(child).left(), tree.visualRect(parent).left())
        self.assertEqual(w.editor.toPlainText(), '')
        self.assertEqual(w.current_file, child_path)
        self.assertTrue(w.set_project_file_color(child_path, '#528fdf'))
        self.assertEqual(w.project_model.index(str(child_path)).parent(), parent)
        self.assertTrue(w.save_file())
        self.assertIn('write-project-parent: existing.md', child_path.read_text())
        w.update_project_root()
        self.assertEqual(w.project_model.index(str(child_path)).parent(),
                         w.project_model.index(str(self.note)))
        child = w.project_model.index(str(child_path))
        with patch('main.QInputDialog.getText', return_value=('Grandchild', True)):
            QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton,
                             pos=tree.new_file_rect(child).center())
        grandchild = self.root / 'Grandchild.md'
        self.assertEqual(w.project_model.index(str(grandchild)).parent(),
                         w.project_model.index(str(child_path)))

    def test_nested_note_saves_and_reopens_once_in_subfolder(self):
        w = self.window
        tree, model = w.project_tree, w.project_model
        parent = self.folder / 'Project notes.md'
        parent.write_text('Parent text')
        sibling = self.folder / 'Other.md'
        sibling.write_text('Other text')
        folder = self.folder_index()
        tree.expand(folder)
        self.app.processEvents()
        parent_index = model.index(str(parent))
        point = tree.new_file_rect(parent_index).center()
        self.assertEqual(tree.indexAt(point), parent_index)

        def name_child():
            dialog = self.app.activeModalWidget()
            dialog.setTextValue('Child')
            QTest.keyClick(dialog, Qt.Key.Key_Return)

        QTimer.singleShot(0, name_child)
        QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=point)
        self.assertTrue(QTest.qWaitForWindowActive(w, 1000))
        child = self.folder / 'Child.md'
        header = child.read_text()
        self.assertEqual(w.current_file, child)
        self.assertTrue(w.editor.hasFocus())
        QTest.keyClicks(w.editor, 'First line')
        QTest.keyClick(w.editor, Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(child.read_text(), header + 'First line')
        QTest.keyClick(w.editor, Qt.Key.Key_Return)
        QTest.keyClicks(w.editor, 'Second line')
        QTest.qWait(900)
        self.assertEqual(child.read_text(), header + 'First line\nSecond line')
        self.assertFalse(w.has_unsaved_changes())

        # Both creation and atomic saves can deliver extra directory notifications.
        for _ in range(2):
            model.refresh(self.folder)
        self.assertEqual([model.index(row, 0, folder).data()
                          for row in range(model.rowCount(folder))], [sibling.name, parent.name])
        self.assertEqual(model.rowCount(parent_index), 1)
        self.assertEqual(tree.currentIndex(), model.index(0, 0, parent_index))
        self.assertTrue(w.close_tab())
        child_index = model.index(str(child))
        self.assertEqual(child_index.parent(), parent_index)
        point = tree.visualRect(child_index).center()
        self.assertEqual(tree.indexAt(point), child_index)
        QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=point)
        self.assertEqual(w.current_file, child)
        self.assertEqual(w.editor.toPlainText(), 'First line\nSecond line')
        self.assertEqual(parent.read_text(), 'Parent text')
        self.assertEqual(sibling.read_text(), 'Other text')


if __name__ == '__main__':
    unittest.main()
