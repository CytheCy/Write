"""Exercise real event-loop shutdown and interpreter cleanup in fresh processes."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest


class ShutdownTests(unittest.TestCase):
    def test_nested_note_autosaves_on_immediate_exit_and_restores_on_startup(self):
        script = textwrap.dedent('''\
            import os
            import sys
            from pathlib import Path
            from unittest.mock import patch
            from PySide6.QtCore import QSettings, Qt, QTimer
            from PySide6.QtTest import QTest
            from PySide6.QtWidgets import QApplication, QMessageBox
            from main import MainWindow

            app = QApplication([])
            root = Path(os.environ['WRITE_TEST_PROJECT_ROOT'])
            parent = root / 'Notes' / 'Parent.md'
            child = parent.with_name('Child.md')
            locator = QSettings('Write', 'Write')
            writing = sys.argv[1] == 'write'
            if writing:
                parent.parent.mkdir(parents=True)
                parent.write_text('Original parent')
                locator.setValue('project_tree_path', str(root))
                locator.sync()
            assert locator.value('project_tree_path') == str(root)
            window = MainWindow(parent if writing else None)
            window.show()
            assert QTest.qWaitForWindowActive(window, 1000)
            if writing:
                with patch('main.QInputDialog.getText', return_value=('Child', True)):
                    assert window.create_project_file(parent.parent, parent_file=parent)
                app.clipboard().setText('# Title\\nSaved paragraph 🌱')
                QTest.keyClick(window.editor, Qt.Key.Key_V, Qt.KeyboardModifier.ControlModifier)
                assert window.tab_bar.tabText(window.tab_bar.currentIndex()) == 'Child.md*'
            assert window.current_file == child
            assert window.editor.toPlainText() == '# Title\\nSaved paragraph 🌱'
            model = window.project_model
            assert model.index(str(child)).parent() == model.index(str(parent))
            QTimer.singleShot(0, window.close)
            with patch.object(QMessageBox, 'exec', return_value=QMessageBox.StandardButton.Discard) as prompt:
                assert app.exec() == 0
            prompt.assert_not_called()
        ''')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'project'
            env = os.environ | {
                'WRITE_TEST_PROJECT_ROOT': str(root),
                'QT_QPA_PLATFORM': 'offscreen',
                'XDG_CONFIG_HOME': directory,
                'XDG_DATA_HOME': directory,
                'XDG_STATE_HOME': directory,
                'XDG_CACHE_HOME': directory,
            }
            for mode in ('write', 'reopen'):
                result = subprocess.run(
                    [sys.executable, '-c', script, mode],
                    cwd=Path(__file__).resolve().parents[1], env=env,
                    capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual((root / 'Notes' / 'Child.md').read_text(),
                                 '<!-- write-project-parent: Parent.md -->\n# Title\nSaved paragraph 🌱')
                self.assertEqual((root / 'Notes' / 'Parent.md').read_text(), 'Original parent')

    def test_shutdown_releases_window_before_interpreter_finalization(self):
        script = textwrap.dedent('''\
            import gc
            import os
            import sys
            from unittest.mock import patch
            from PySide6.QtCore import QSettings, QTimer
            from PySide6.QtWidgets import QApplication, QMessageBox
            from shiboken6 import isValid
            import main

            QSettings('Write', 'Write').setValue(
                'project_tree_path', os.environ['WRITE_TEST_PROJECT_ROOT'])

            windows = []
            destroyed = []
            mode = sys.argv[1]
            source = ('# First\\nMissspelled prose\\n## Second\\n'
                      '```\\ncode\\n```\\n| A | B |\\n| - | - |\\n| C | D |')
            show = main.MainWindow.show

            def prepare(window):
                windows.append(window)
                window.destroyed.connect(lambda: destroyed.append(True))
                window.editor.setPlainText(source)
                window.editor.spelling.refresh()
                window.open_find()
                window.find_input.setText('code')
                window.set_theme('tokyo-night')
                show(window)
                QTimer.singleShot(50, finish)

            def finish():
                window = windows[0]
                if mode == 'quit':
                    with patch.object(QMessageBox, 'exec',
                                      return_value=QMessageBox.StandardButton.Discard):
                        QApplication.instance().quit()
                    return
                with patch.object(QMessageBox, 'exec',
                                  return_value=QMessageBox.StandardButton.Cancel):
                    assert not window.close()
                assert window.editor.toPlainText() == source
                assert isValid(window)
                with patch.object(QMessageBox, 'exec',
                                  return_value=QMessageBox.StandardButton.Discard):
                    assert window.close()

            with (patch.object(main.MainWindow, 'show', prepare),
                  patch.object(sys, 'argv', ['main.py'])):
                result = main.main()
            assert result == 0
            assert destroyed == [True], 'window survived the event loop'
            assert not isValid(windows[0])
            windows.clear()
            gc.collect()
            print('shutdown complete', flush=True)
        ''')
        for mode in ('close', 'quit'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as root:
                env = os.environ | {
                    'WRITE_TEST_PROJECT_ROOT': root,
                    'QT_QPA_PLATFORM': 'offscreen',
                    'XDG_CONFIG_HOME': root,
                    'XDG_DATA_HOME': root,
                    'XDG_STATE_HOME': root,
                    'PYTHONFAULTHANDLER': '1',
                }
                result = subprocess.run(
                    [sys.executable, '-c', script, mode],
                    cwd=Path(__file__).resolve().parents[1], env=env,
                    capture_output=True, text=True, timeout=20,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn('shutdown complete', result.stdout)
                self.assertNotIn('Traceback', result.stderr)
