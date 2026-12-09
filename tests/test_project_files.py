"""Folder add buttons create named Markdown notes without disturbing drafts."""
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PySide6.QtCore import QSettings, Qt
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
        self.assertEqual(self.note.read_text(), 'Original')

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
        self.assertTrue(tree.new_file_rect(self.window.project_model.index(str(self.note))).isEmpty())


if __name__ == '__main__':
    unittest.main()
