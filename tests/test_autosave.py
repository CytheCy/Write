"""Changes to saved documents are persisted without an explicit Save action."""
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PySide6.QtCore import QSettings
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from main import MainWindow


class AutosaveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.first = root / 'first.md'
        self.second = root / 'second.md'
        self.first.write_text('First')
        self.second.write_text('Second')
        settings = QSettings(str(root / 'settings.ini'), QSettings.Format.IniFormat)
        with patch('main.QSettings', return_value=settings):
            self.window = MainWindow(self.first)

    def tearDown(self):
        self.window._updating = True
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()
        self.temp.cleanup()

    def test_editor_and_scratchpad_save_after_idle(self):
        self.window.editor.insertPlainText(' edit')
        self.window.scratchpad_editor.insertPlainText('note')
        QTest.qWait(900)
        source = self.first.read_text()
        self.assertIn(' edit', source)
        self.assertIn('scratch:note', source)
        self.assertFalse(self.window.has_unsaved_changes())

    def test_switching_tabs_saves_pending_edit(self):
        self.window.editor.insertPlainText(' edit')
        self.window.open_file(self.second)
        self.assertIn(' edit', self.first.read_text())


if __name__ == '__main__':
    unittest.main()
