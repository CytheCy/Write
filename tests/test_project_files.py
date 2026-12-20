"""Project Tree file operations preserve document drafts."""
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PySide6.QtCore import QMimeData, QSettings, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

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

    def test_project_tree_hides_dot_prefixed_files_and_folders(self):
        model = self.window.project_model
        hidden_file = self.root / '.draft.md'
        hidden_folder = self.root / '.private-dir'
        hidden_file.write_text('Hidden')
        hidden_folder.mkdir()
        (hidden_folder / 'settings.ini').write_text('Hidden')
        nested_hidden = self.folder / '.private.md'
        nested_hidden.write_text('Hidden')
        visible = self.folder / 'visible.md'
        visible.write_text('Visible')
        model.refresh(str(self.root))
        model.refresh(str(self.folder))

        root_index = model.index(str(self.root))
        root_names = [model.index(row, 0, root_index).data()
                      for row in range(model.rowCount(root_index))]
        folder_index = model.index(str(self.folder))
        folder_names = [model.index(row, 0, folder_index).data()
                        for row in range(model.rowCount(folder_index))]
        self.assertNotIn(hidden_file.name, root_names)
        self.assertNotIn(hidden_folder.name, root_names)
        self.assertNotIn(nested_hidden.name, folder_names)
        self.assertIn(visible.name, folder_names)
        for path in (hidden_file, hidden_folder, hidden_folder / 'settings.ini', nested_hidden):
            with self.subTest(path=path):
                self.assertFalse(model.index(str(path)).isValid())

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

    def test_rename_menu_updates_active_file_and_preserves_its_draft(self):
        w = self.window
        w.editor.insertPlainText('Draft ')
        index = w.project_model.index(str(self.note))
        w.show_project_context_menu(w.project_tree.visualRect(index).center())
        menu = w._project_context_menu
        rename = next(action for action in menu.actions() if action.text() == 'Rename')
        menu.close()
        renamed = self.note.with_name('Renamed & reviewed.md')

        with patch('main.QInputDialog.getText', return_value=(renamed.name, True)) as prompt:
            rename.trigger()

        self.assertEqual(prompt.call_args.args[-1], self.note.name)
        self.assertFalse(self.note.exists())
        self.assertEqual(renamed.read_text(), 'Original')
        self.assertEqual(w.current_file, renamed)
        self.assertEqual(w.project_tree.currentIndex().data(), renamed.name)
        self.assertEqual(w.tab_bar.tabToolTip(0), str(renamed))
        self.assertEqual(w.settings.value('last_open_file', type=str), str(renamed))
        self.assertEqual(w.settings.value('recent_files', type=list), [str(renamed)])
        self.assertTrue(w.has_unsaved_changes())
        w.editor.undo()
        self.assertFalse(w.has_unsaved_changes())
        w.editor.redo()
        self.assertTrue(w.save_file())
        self.assertEqual(renamed.read_text(), 'Draft Original')
        self.assertFalse(self.note.exists())

    def test_rename_updates_inactive_tab_and_navigation_history(self):
        w = self.window
        w.editor.insertPlainText('Draft ')
        w._autosave_timer.stop()
        other = self.root / 'other.txt'
        other.write_text('Other')
        self.assertTrue(w.open_file(other))
        w._tabs[1]['history'] = [self.note, other]
        w._tabs[1]['history_index'] = 1
        renamed = self.note.with_name('New name.md')
        with patch('main.QInputDialog.getText', return_value=(renamed.name, True)):
            self.assertTrue(w.rename_project_file(self.note))
        self.assertEqual(w.current_file, other)
        self.assertEqual(w._tabs[1]['history'], [renamed, other])
        self.assertEqual(w.tab_bar.tabText(0), 'New name.md*')
        w.activate_tab(0)
        self.assertEqual(w.current_file, renamed)
        self.assertEqual(w.editor.toPlainText(), 'Draft Original')
        self.assertEqual(renamed.read_text(), 'Original')

    def test_rename_rejects_invalid_names_and_existing_entries(self):
        occupied = self.root / 'occupied.txt'
        occupied.write_text('Keep this')
        dangling = self.root / 'dangling.txt'
        dangling.symlink_to('missing.txt')
        for name in ('', '..', '../outside.md', occupied.name, dangling.name, self.folder.name):
            with self.subTest(name=name), \
                    patch('main.QInputDialog.getText', return_value=(name, True)), \
                    patch('main.QMessageBox.warning') as warning:
                self.assertFalse(self.window.rename_project_file(self.note))
                warning.assert_called_once()
        with patch('main.QInputDialog.getText', return_value=('Cancelled.md', False)):
            self.assertFalse(self.window.rename_project_file(self.note))
        self.assertEqual(self.note.read_text(), 'Original')
        self.assertEqual(occupied.read_text(), 'Keep this')
        self.assertTrue(dangling.is_symlink())
        self.assertTrue(self.folder.is_dir())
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

    def test_file_plus_requires_a_tree_click_even_for_the_active_note(self):
        w = self.window
        tree = w.project_tree
        note = w.project_model.index(str(self.note))
        self.assertEqual(tree.currentIndex(), note)
        row = tree.visualRect(note)
        point = row.center()
        point.setX(row.right() - 10)
        QTest.mouseMove(tree.viewport(), point)
        self.assertTrue(tree.new_file_rect(note).isEmpty())
        with patch('main.QInputDialog.getText', return_value=('', False)) as prompt:
            QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=point)
            prompt.assert_not_called()
        folder_point = tree.visualRect(self.folder_index()).center()
        QTest.mouseMove(tree.viewport(), folder_point)
        self.assertTrue(tree.new_file_rect(note).contains(point))
        QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=folder_point)
        self.assertTrue(tree.new_file_rect(note).isEmpty())

    def test_file_plus_creates_nested_sibling_with_hidden_metadata(self):
        w = self.window
        tree = w.project_tree
        parent = w.project_model.index(str(self.note))
        QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=tree.visualRect(parent).center())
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
        self.assertTrue(tree.new_file_rect(child).isEmpty())
        QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=tree.visualRect(child).center())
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
        QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton,
                         pos=tree.visualRect(parent_index).center())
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

    def test_first_paste_marks_nested_tab_until_autosaved(self):
        w = self.window
        with patch('main.QInputDialog.getText', return_value=('Child', True)):
            self.assertTrue(w.create_project_file(self.root, parent_file=self.note))
        child = w.current_file
        header = child.read_text()
        content = QMimeData()
        content.setText('First paste 🌱')
        w.editor.insertFromMimeData(content)
        self.assertEqual(w.editor.toPlainText(), content.text())
        self.assertEqual(w.tab_bar.tabText(w.tab_bar.currentIndex()), 'Child.md*')
        self.assertEqual(w.count_label.text(), '3 words')
        self.assertEqual(child.read_text(), header)
        QTest.qWait(900)
        self.assertEqual(child.read_text(), header + content.text())
        self.assertEqual(w.tab_bar.tabText(w.tab_bar.currentIndex()), 'Child.md')
        self.assertEqual(self.note.read_text(), 'Original')

    def test_blank_nested_draft_does_not_erase_saved_text(self):
        w = self.window
        with patch('main.QInputDialog.getText', return_value=('Child', True)):
            self.assertTrue(w.create_project_file(self.root, parent_file=self.note))
        child = self.root / 'Child.md'
        w.editor.insertPlainText('Keep this paragraph')
        self.assertTrue(w.save_file())
        saved = child.read_bytes()
        self.assertIn(b'Keep this paragraph', saved)
        w.editor.selectAll()
        w.editor.textCursor().removeSelectedText()
        QTest.qWait(900)
        self.assertEqual(child.read_bytes(), saved)
        self.assertTrue(w.has_unsaved_changes())
        w.activate_tab(0)
        self.assertEqual(child.read_bytes(), saved)
        w.activate_tab(1)
        self.assertEqual(w.editor.toPlainText(), '')
        self.assertTrue(w.has_unsaved_changes())
        # Explicit Save still allows intentionally emptying the note.
        self.assertTrue(w.save_file())
        self.assertEqual(child.read_text(), '<!-- write-project-parent: existing.md -->\n')

    def test_nested_note_autosaves_during_typing_and_before_tree_navigation(self):
        w = self.window
        with patch('main.QInputDialog.getText', return_value=('Child', True)):
            self.assertTrue(w.create_project_file(self.root, parent_file=self.note))
        child = w.current_file
        self.assertTrue(w.set_project_file_color(child, '#528fdf'))
        header = child.read_text()
        for part in ('First', ' line', ' of text'):
            QTest.keyClicks(w.editor, part)
            QTest.qWait(300)
        self.assertIn('First', child.read_text())
        QTest.keyClicks(w.editor, ' and the last edit')
        parent = w.project_model.index(str(self.note))
        with patch.object(QMessageBox, 'exec', return_value=QMessageBox.StandardButton.Cancel) as prompt:
            QTest.mouseClick(w.project_tree.viewport(), Qt.MouseButton.LeftButton,
                             pos=w.project_tree.visualRect(parent).center())
        prompt.assert_not_called()
        self.assertEqual(w.current_file, self.note)
        self.assertEqual(child.read_text(), header + 'First line of text and the last edit')
        self.assertEqual(self.note.read_text(), 'Original')

    def test_discard_on_exit_preserves_the_last_explicit_save(self):
        w = self.window
        with patch('main.QInputDialog.getText', return_value=('Child', True)):
            self.assertTrue(w.create_project_file(self.root, parent_file=self.note))
        w.editor.insertPlainText('Saved text')
        self.assertTrue(w.save_file())
        child = w.current_file
        saved = child.read_bytes()
        # Clearing all prose still requires a decision, even when leaving a nested note.
        w.editor.selectAll()
        w.editor.textCursor().removeSelectedText()
        w.activate_tab(0)
        w.editor.insertPlainText('Discarded edit')

        def discard():
            # The modal dialog runs its own event loop. Give autosave time to fire.
            QTest.qWait(900)
            return QMessageBox.StandardButton.Discard

        with patch.object(QMessageBox, 'exec', side_effect=discard) as prompt:
            self.assertTrue(w.close())
        self.assertEqual(prompt.call_count, 2)
        self.assertEqual(child.read_bytes(), saved)
        self.assertEqual(self.note.read_text(), 'Original')

    def test_older_window_cannot_silently_overwrite_saved_nested_note(self):
        w = self.window
        with patch('main.QInputDialog.getText', return_value=('Child', True)):
            self.assertTrue(w.create_project_file(self.root, parent_file=self.note))
        child = w.current_file
        settings = QSettings(str(self.root / 'second.ini'), QSettings.Format.IniFormat)
        settings.setValue('project_tree_path', str(self.root))
        with patch('main.QSettings', return_value=settings):
            older = MainWindow(child)
        try:
            w.editor.insertPlainText('Saved in the first window')
            self.assertTrue(w.save_file())
            saved = child.read_bytes()
            older.scratchpad_editor.insertPlainText('Separate draft')
            with patch.object(QMessageBox, 'warning',
                              return_value=QMessageBox.StandardButton.Cancel) as warning:
                older.autosave_document()
                warning.assert_not_called()
                self.assertEqual(child.read_bytes(), saved)
                self.assertFalse(older.save_file())
                warning.assert_called_once()
            self.assertTrue(older.has_unsaved_changes())
            self.assertEqual(child.read_bytes(), saved)
            self.assertEqual(older.scratchpad_editor.toPlainText(), 'Separate draft')
        finally:
            older._updating = True
            older.close()
            older.deleteLater()


if __name__ == '__main__':
    unittest.main()
