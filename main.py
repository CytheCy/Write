#!/usr/bin/env python3
"""Write: a small native editor for Markdown and plain text."""

from __future__ import annotations

import argparse
import atexit
from bisect import bisect_left, bisect_right
import codecs
from collections import OrderedDict, deque
from contextlib import contextmanager
from functools import lru_cache
import os
import re
import sys
import weakref
from time import perf_counter
from pathlib import Path
from shiboken6 import isValid

from PySide6.QtCore import (
    QAbstractAnimation, QByteArray, QCoreApplication, QEasingCurve, QEvent, QEventLoop,
    QFile, QMimeData, QModelIndex, QPersistentModelIndex, QObject, QPoint, QRect, QRectF, QSaveFile, QSettings, Qt, QTimer, QUrl, QVariantAnimation, Signal, Slot,
)
from PySide6.QtDBus import QDBusConnection, QDBusInterface, QDBusMessage
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QColor,
    QClipboard,
    QContextMenuEvent,
    QCursor,
    QDesktopServices,
    QDrag,
    QFont,
    QIcon,
    QKeySequence,
    QPalette,
    QPainter,
    QPainterPath,
    QPixmap,
    QTextBlockFormat,
    QTextBlockUserData,
    QTextCharFormat,
    QTextCursor,
    QTextDocument,
    QTextFormat,
    QSyntaxHighlighter,
)
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QRadioButton,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QFormLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMenuBar,
    QMessageBox,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QStyle,
    QStyleOptionTab,
    QStyleOptionViewItem,
    QStylePainter,
    QStyledItemDelegate,
    QTabBar,
    QTextEdit,
    QToolButton,
    QToolTip,
    QTreeView,
    QVBoxLayout,
    QWidget,
)
from PySide6.QtSvg import QSvgRenderer


from themes import (THEMES, apply_window_theme, resolve_theme, saved_theme_id)
from spelling import Spelling
from references import ReferenceTools
from updater import UpdatesDialog
from project_search import ProjectSearchPanel
from project_colors import (ProjectColorPopup,
                            split_project_color, color_header)
from project_tree_model import ProjectTreeModel, parent_header, parent_name
from markup import MarkupController
from viewport_layout import ViewportDocumentLayout
from settings_ui import SettingsDialog
from app_settings import ProjectSettings
from ai_requests import AIPanel, AlternativeSentencesDialog
from kokoro_tts.footer import KokoroFooter


def finish_deferred_deletes():
    """Finish scheduled Qt destruction before Python collects wrapper cycles.

    main() drains these after the event loop. Embedded/offscreen callers can
    schedule deleteLater() without ever running an application event loop.
    """
    app = QCoreApplication.instance()
    if app is not None and isValid(app):
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


atexit.register(finish_deferred_deletes)


APP_NAME = "Write"
FILE_FILTER = "Notes (*.md *.markdown *.txt);;Markdown (*.md *.markdown);;Text (*.txt);;All files (*)"
MAX_RECENT_FILES = 10
DEFAULT_FONT_SIZE = 12
MIN_FONT_SIZE = 6
MAX_FONT_SIZE = 72
AUTO_HIDE_DELAY_MS = 5000
PANEL_SLIDE_DURATION_MS = 750
RIBBON_REVEAL_DURATION_MS = 300


def split_scratchpad(source):
    """Extract a complete scratch block, leaving Markdown examples untouched."""
    pattern = re.compile(r"^---[ \t]*\nscratch:[ \t]?(.*?)\n---[ \t]*(?:\n|$)",
                         re.MULTILINE | re.DOTALL)
    fence = None
    offset = 0
    candidates = {match.start(): match for match in pattern.finditer(source)}
    if not candidates:
        return source, '', '', 0
    for line in source.splitlines(keepends=True):
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if fence:
            if (marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence)
                    and not line[marker.end():].strip()):
                fence = None
        elif marker:
            fence = marker[1]
        elif offset in candidates:
            match = candidates[offset]
            return (source[:offset] + source[match.end():], match[1],
                    match[0], offset)
        offset += len(line)
    return source, '', '', 0


class FileChooserResponse(QObject):
    def __init__(self, loop: QEventLoop):
        super().__init__()
        self.loop = loop
        self.code = None
        self.results = {}

    @Slot('uint', 'QVariantMap')
    def response(self, code, results):
        self.code = code
        self.results = results
        self.loop.quit()


def kde_open_file(start: Path) -> tuple[bool, str]:
    """Ask the desktop portal for KDE's system file picker.

    Return whether the portal was usable and the selected local filename.
    """
    bus = QDBusConnection.sessionBus()
    if not bus.isConnected():
        return False, ''
    chooser = QDBusInterface('org.freedesktop.portal.Desktop',
                             '/org/freedesktop/portal/desktop',
                             'org.freedesktop.portal.FileChooser', bus)
    if not chooser.isValid():
        return False, ''
    options = {'current_folder': QByteArray(os.fsencode(start) + b'\0')}
    reply = chooser.call('OpenFile', '', 'Open note', options)
    if reply.type() != QDBusMessage.MessageType.ReplyMessage or not reply.arguments():
        return False, ''
    request_path = reply.arguments()[0].path()
    loop = QEventLoop()
    receiver = FileChooserResponse(loop)
    connected = bus.connect('org.freedesktop.portal.Desktop', request_path,
                            'org.freedesktop.portal.Request', 'Response', receiver,
                            '1response(uint,QVariantMap)')
    if not connected:
        return False, ''
    try:
        loop.exec()
    finally:
        bus.disconnect('org.freedesktop.portal.Desktop', request_path,
                       'org.freedesktop.portal.Request', 'Response', receiver,
                       '1response(uint,QVariantMap)')
    if receiver.code != 0:
        return True, ''
    uris = receiver.results.get('uris', [])
    if hasattr(uris, 'variant'):
        uris = uris.variant()
    if not uris:
        return True, ''
    url = QUrl(uris[0])
    return True, url.toLocalFile() if url.isLocalFile() else ''


@lru_cache(maxsize=32)
def boxicon(name: str, color: str) -> QSvgRenderer:
    """Load a bundled Boxicons SVG with the current theme color."""
    source = (Path(__file__).resolve().parent / "boxicons" / f"bx-{name}.svg").read_text()
    source = source.replace('currentColor', color)
    if not re.search(r'\bfill\s*=', source.split('>', 1)[0]):
        source = source.replace("<svg ", f'<svg fill="{color}" ', 1)
    return QSvgRenderer(source.encode())


@lru_cache(maxsize=64)
def project_tree_icon(name: str, color: str, width: int, height: int, ratio: float) -> QIcon:
    pixmap = QPixmap(round(width * ratio), round(height * ratio))
    pixmap.setDevicePixelRatio(ratio)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    boxicon(name, color).render(painter, QRectF(0, 0, width, height))
    painter.end()
    return QIcon(pixmap)


class ProjectTreeView(QTreeView):
    newFileRequested = Signal(QModelIndex)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._new_file_pressed = QPersistentModelIndex()
        self._clicked_file = QPersistentModelIndex()
        self.setMouseTracking(True)

    def selectionChanged(self, selected, deselected):  # noqa: N802
        # Opening a tab also selects its file, without a click in the tree.
        self._clicked_file = QPersistentModelIndex()
        super().selectionChanged(selected, deselected)

    def show_file_button(self, index):
        if (self.selectionModel().isSelected(index) and not self.model().isDir(index)
                and Path(self.model().filePath(index)).suffix.lower() == '.md'):
            self._clicked_file = QPersistentModelIndex(index)
            self.viewport().update(self.visualRect(index))

    def new_file_rect(self, index):
        if not index.isValid() or (index != self._clicked_file and not self.model().isDir(index)):
            return QRect()
        row = self.visualRect(index)
        size = max(24, self.fontMetrics().height() + 8)
        return QRect(row.right() - size + 1, row.top(), size, row.height())

    def mousePressEvent(self, event):  # noqa: N802
        index = self.indexAt(event.position().toPoint())
        if (event.button() == Qt.MouseButton.LeftButton
                and self.new_file_rect(index).contains(event.position().toPoint())):
            self._new_file_pressed = QPersistentModelIndex(index)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self._new_file_pressed.isValid():
            index = QModelIndex(self._new_file_pressed)
            self._new_file_pressed = QPersistentModelIndex()
            if self.new_file_rect(index).contains(event.position().toPoint()):
                self.newFileRequested.emit(index)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):  # noqa: N802
        index = self.indexAt(event.position().toPoint())
        if (event.button() == Qt.MouseButton.LeftButton
                and self.new_file_rect(index).contains(event.position().toPoint())):
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


class ProjectTreeDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):  # noqa: N802
        size = super().sizeHint(option, index)
        if (index.model().isDir(index)
                or Path(index.model().filePath(index)).suffix.lower() == '.md'):
            size.setHeight(max(size.height(), option.fontMetrics.height() + 8, 24))
            size.setWidth(size.width() + max(24, option.fontMetrics.height() + 8))
        return size

    def paint(self, painter, option, index):
        button = self.parent().new_file_rect(index)
        if button.isEmpty():
            super().paint(painter, option, index)
            return
        # Keep long names clear of the add button.
        label = QStyleOptionViewItem(option)
        label.rect.setRight(button.left() - 1)
        super().paint(painter, label, index)
        painter.save()
        selected = option.state & QStyle.StateFlag.State_Selected
        role = QPalette.ColorRole.HighlightedText if selected else QPalette.ColorRole.Text
        if selected:
            painter.fillRect(button, option.palette.brush(QPalette.ColorRole.Highlight))
        if selected or option.state & QStyle.StateFlag.State_MouseOver:
            boxicon('plus', option.palette.color(role).name()).render(
                painter, QRectF(button.center().x() - 8, button.center().y() - 8, 16, 16))
        painter.restore()

    def helpEvent(self, event, view, option, index):  # noqa: N802
        if view.new_file_rect(index).contains(event.pos()):
            label = ('New nested Markdown file' if not index.model().isDir(index)
                     else 'New Markdown file in this folder')
            QToolTip.showText(event.globalPos(), label, view)
            return True
        return super().helpEvent(event, view, option, index)

    def initStyleOption(self, option, index):  # noqa: N802 (Qt API)
        super().initStyleOption(option, index)
        model = index.model()
        if model.isDir(index):
            name = "folder-open" if option.state & QStyle.StateFlag.State_Open else "folder"
        elif Path(model.filePath(index)).suffix.lower() in {".md", ".markdown"}:
            name = "file"
        else:
            return
        selected = option.state & QStyle.StateFlag.State_Selected
        role = QPalette.ColorRole.HighlightedText if selected else QPalette.ColorRole.Text
        color = model.file_color(index)
        if color:
            option.palette.setColor(QPalette.ColorRole.Text, QColor(color))
            option.palette.setColor(QPalette.ColorRole.HighlightedText, QColor(color))
        option.icon = project_tree_icon(
            name, color or option.palette.color(role).name(),
            option.decorationSize.width(), option.decorationSize.height(),
            self.parent().devicePixelRatioF())
        option.features |= QStyleOptionViewItem.ViewItemFeature.HasDecoration


def fmt(color: str | None = None, *, bold: bool = False, italic: bool = False,
        size: float | None = None, family: str | None = None) -> QTextCharFormat:
    # Callers may modify their format. Share only the immutable template.
    return QTextCharFormat(_format_template(color, bold, italic, size, family))


@lru_cache(maxsize=256)
def _format_template(color, bold, italic, size, family):
    result = QTextCharFormat()
    if color:
        result.setForeground(QColor(color))
    if bold:
        result.setFontWeight(QFont.Weight.Bold)
    if italic:
        result.setFontItalic(True)
    if size:
        result.setFontPointSize(size)
    if family:
        result.setFontFamilies([family])
    return result


def web_link_at(text: str, offset: int, markdown: bool = True) -> str | None:
    """Find a web link at a character offset in one source line."""
    if markdown:
        for code in re.finditer(r"(?<!`)(`+)([^`\n]+)\1(?!`)", text):
            if code.start() <= offset < code.end():
                return None
        for match in re.finditer(r"(?<!!)\[([^\]\n]+)\]\(", text):
            if not match.start(1) <= offset < match.end(1):
                continue
            start = match.end()
            depth = 1
            for end in range(start, len(text)):
                if text[end] == '(':
                    depth += 1
                elif text[end] == ')':
                    depth -= 1
                    if depth == 0:
                        url = text[start:end]
                        if re.fullmatch(r'(?:https?://|www\.)[^\s]+', url):
                            return url if url.startswith('http') else 'https://' + url
                        return None
    for match in re.finditer(r"(?:https?://|www\.)[^\s<>\[\]`]+", text):
        url = match.group().rstrip('.,;:!?]}')
        while url.endswith(')') and url.count(')') > url.count('('):
            url = url[:-1]
        end = match.start() + len(url)
        if match.start() <= offset < end:
            return url if url.startswith('http') else 'https://' + url
    return None


def table_cells(line: str):
    """Return cell and pipe spans, ignoring escaped and code-span pipes."""
    if '|' not in line:
        return None
    pipes = []
    code_run = 0
    index = 0
    while index < len(line):
        char = line[index]
        if char == '\\':
            start = index
            while index < len(line) and line[index] == '\\':
                index += 1
            if (index - start) % 2 and index < len(line):
                index += 1
            continue
        if char == '`':
            end = index
            while end < len(line) and line[end] == '`':
                end += 1
            run = end - index
            if code_run == run:
                code_run = 0
            elif not code_run and line.find('`' * run, end) != -1:
                code_run = run
            index = end
            continue
        if char == '|' and not code_run:
            pipes.append(index)
        index += 1
    if not pipes:
        return None
    starts = [0] + [pipe + 1 for pipe in pipes]
    ends = pipes + [len(line)]
    cells = list(zip(starts, ends))
    if not line[:pipes[0]].strip():
        cells.pop(0)
    if not line[pipes[-1] + 1:].strip():
        cells.pop()
    return (cells, pipes) if cells else None


def table_alignment(line: str):
    parsed = table_cells(line)
    if parsed is None:
        return None
    cells, _ = parsed
    if not cells:
        return None
    alignment = []
    for start, end in cells:
        marker = line[start:end].strip()
        if not re.fullmatch(r':?-+:?', marker):
            return None
        alignment.append('center' if marker.startswith(':') and marker.endswith(':')
                         else 'right' if marker.endswith(':') else 'left')
    return alignment


class HeadingBlockData(QTextBlockUserData):
    """Cached heading recognition and fence context for one source paragraph."""

    def __init__(self, in_code=None, out_code=None):
        super().__init__()
        self.in_code = in_code
        self.out_code = out_code
        self.panel = None
        self.spelling = None
        self.syntax_source = None
        self.syntax_heading = None
        self.syntax_in_code = None
        self.syntax_out_code = None
        self.spelling_fence = None
        self.presentation_generation = -1


class SourceStats:
    """Exact source and word totals, updated only for edited paragraphs.

    Qt's modified flag also follows presentation changes. Keep a separate saved
    source baseline so undo, formatting, and edits with equal lengths stay exact.
    """

    def __init__(self):
        self.blocks = ['']
        self.counts = [0]
        self.saved = ['']
        self.word_count = 0
        self.differences = 0

    def mismatch(self, index):
        return index >= len(self.saved) or self.blocks[index] != self.saved[index]

    @property
    def dirty(self):
        return len(self.blocks) != len(self.saved) or self.differences != 0

    def mark_saved(self):
        self.saved = self.blocks.copy()
        self.differences = 0

    def reset_from_text(self, document, text):
        blocks = [line.replace('\u00a0', ' ').replace('\u2028', '\n') for line in
                  text.replace('\r\n', '\n').replace('\r', '\n').replace('\u2029', '\n').split('\n')]
        if len(blocks) != document.blockCount():
            self.update(document, 0, document.characterCount() - 1)
            return
        self.blocks = blocks
        self.counts = [len(line.split()) for line in blocks]
        self.word_count = sum(self.counts)
        self.differences = sum(self.mismatch(i) for i in range(len(blocks)))

    def update(self, document, position, added):
        # A paste into an empty document can include Qt's final paragraph
        # separator. Its exclusive end is then past the last valid block.
        first_block = document.findBlock(position)
        last_block = document.findBlock(min(position + added, document.characterCount() - 1))
        first = first_block.blockNumber()
        last = last_block.blockNumber() + 1
        delta = document.blockCount() - len(self.blocks)
        old_end = last - delta
        texts = []
        block = first_block
        for _ in range(first, last):
            # Match QTextDocument.toPlainText's whitespace normalization.
            texts.append(block.text().replace('\u00a0', ' ').replace('\u2028', '\n'))
            block = block.next()
        counts = [len(text.split()) for text in texts]
        # A newline shifts saved paragraph indices. Ordinary character edits
        # only compare the touched range; structural edits also compare the tail.
        stop = len(self.blocks) if delta else old_end
        self.differences -= sum(self.mismatch(i) for i in range(first, stop))
        self.word_count += sum(counts) - sum(self.counts[first:old_end])
        self.blocks[first:old_end] = texts
        self.counts[first:old_end] = counts
        stop = len(self.blocks) if delta else last
        self.differences += sum(self.mismatch(i) for i in range(first, stop))
        return first_block, last_block


class PanelBlock:
    """Live paragraph and reusable presentation objects for code or a table row."""

    def __init__(self, block, text, state, kind):
        self.block = block
        self.text = text
        self.state = state
        self.kind = kind
        self.code_selections = None
        self.table_selection = None
        self.docs = None
        self.parity = None
        self.table_layout = None
        self.cells = table_cells(text) if kind == 'table' else None


class TableCells:
    """Materialize a loaded table row only when it is visible or idle work reaches it."""

    def __init__(self, editor, record):
        self.editor = weakref.proxy(editor)
        self.record = record
        self.documents = None
        self._estimates = None

    @property
    def estimates(self):
        if self._estimates is None:
            self._estimates = [max(64.0, self.editor.fontMetrics().horizontalAdvance(
                self.record.text[start:min(end, start + 256)].strip()) + 24)
                for start, end in self.record.cells[0]]
        return self._estimates

    def prepare(self):
        if self.documents is None:
            self.documents = self.editor.table_cell_documents(self.record)
            # Cache intrinsic measurements for later repaints. The column
            # sample stays fixed while additional rows are materialized.
            for document in self.documents:
                TableLayout.intrinsic_width(document)
        return self.documents

    def __len__(self):
        return len(self.record.cells[0])

    def __iter__(self):
        return iter(self.prepare())

    def __getitem__(self, index):
        return self.prepare()[index]


class TableLayout:
    """Intrinsic column widths and cell layouts shared across repaints."""

    def __init__(self, alignment, rows):
        self.alignment = alignment
        self.rows = rows
        self.natural = [max(64.0, max((
            docs.estimates[i] if isinstance(docs, TableCells) and docs.documents is None
            else self.intrinsic_width(docs[i]) + 24
            for _, docs in rows[:32] if i < len(docs)), default=64.0))
            for i in range(len(alignment))]
        self.available = None
        self.widths = []
        self.prepared = {}

    @staticmethod
    def intrinsic_width(doc):
        width = doc.property('intrinsic_width')
        if width is None:
            width = doc.idealWidth()
            doc.setProperty('intrinsic_width', width)
        return width

    def fit(self, available):
        if available == self.available:
            return self.widths
        total = sum(self.natural)
        count = len(self.alignment)
        self.widths = ([width + (available - total) / count for width in self.natural]
                       if total <= available else
                       [available * width / total for width in self.natural])
        self.available = available
        return self.widths

    def prepare_cell(self, doc, column):
        width = max(1, self.widths[column] - 16)
        alignment = self.alignment[column]
        if self.prepared.get(doc) != (width, alignment):
            doc.setTextWidth(width)
            cursor = QTextCursor(doc)
            cursor.select(QTextCursor.SelectionType.Document)
            paragraph = cursor.blockFormat()
            paragraph.setAlignment({'left': Qt.AlignmentFlag.AlignLeft,
                                    'center': Qt.AlignmentFlag.AlignHCenter,
                                    'right': Qt.AlignmentFlag.AlignRight}[alignment])
            cursor.mergeBlockFormat(paragraph)
            self.prepared[doc] = (width, alignment)
        return width


class MarkdownHighlighter(QSyntaxHighlighter):
    """Style source text in place, keeping every Markdown character editable."""

    def __init__(self, document, theme, editor=None):
        super().__init__(document)
        self.enabled = True
        self.editor = weakref.proxy(editor) if editor is not None else None
        self.active_block = editor.textCursor().block() if editor else None
        self.active_code_panel = None
        self.progressive = False
        self.generation = 0
        self.heading_index = None
        self._indexed_markdown = None
        self.markup_signature = None
        document._write_highlighter = self
        if editor:
            # Delete highlighters before their documents when an editor is
            # destroyed. Qt's text control must not own the same document.
            self.setParent(editor)
            document.setParent(None)
            document.setParent(editor)
            editor.highlighter = self
        self.update_colors(theme)

    def rehighlight(self):
        self.markup_signature = getattr(getattr(self.editor, 'markup_controller', None),
                                        '_rule_signature', None)
        if self.progressive:
            self.generation += 1
            if self.heading_index is None or self._indexed_markdown != self.enabled:
                self.prepare_structure()
            self.editor.highlight_visible_blocks()
            return
        document = self.document()
        layout_enabled = document is not None and document.isLayoutEnabled()
        if layout_enabled:
            document.setLayoutEnabled(False)
        try:
            super().rehighlight()
            # Refresh cached offscreen heights, then lay out the document once.
            # Laying it out after each colored paragraph makes a full pass costly.
            if document is not None:
                document.markContentsDirty(0, document.characterCount())
        finally:
            if layout_enabled:
                document.setLayoutEnabled(True)

    def prepare_structure(self):
        """Index block context without allocating character formats or layouts.

        Seed Qt's block states before highlighting an arbitrary viewport. This
        avoids both incorrect fence context and a state change propagating an
        initial highlight all the way to the end of the document.
        """
        previous = -1
        self._indexed_markdown = self.enabled
        self.heading_index = []
        texts = self.editor.source_stats.blocks
        for number, text in enumerate(texts):
            # Ordinary source needs neither a QTextBlock wrapper nor user data.
            # -1 is also Qt's initial block state, so viewport highlighting does
            # not propagate through the untouched tail.
            if previous not in (1, 2, 3, 4) and not any(mark in text for mark in ('`', '~', '|', '#')):
                previous = -1
                continue
            block = self.document().findBlockByNumber(number)
            text = block.text()
            state, heading = -1, None
            fence = re.match(r'^\s*(`{3,}|~{3,})', text) if '`' in text or '~' in text else None
            if self.enabled:
                if previous == 1:
                    state = 0 if fence else 1
                elif fence:
                    state = 1
                else:
                    parsed = table_cells(text) if '|' in text else None
                    if parsed is not None:
                        following = block.next()
                        alignment = table_alignment(following.text()) if following.isValid() else None
                        if alignment is not None and len(parsed[0]) == len(alignment):
                            state = 2
                        elif (previous == 2 and table_alignment(text) is not None
                              and len(parsed[0]) == len(table_cells(block.previous().text())[0])):
                            state = 3
                        elif previous in (3, 4):
                            state = 4
                    if state == -1 and text.startswith('#'):
                        match = re.match(r'^(#{1,6})\s+(.*)$', text)
                        if match:
                            heading = (len(match[1]), re.sub(r'\s+#+\s*$', '', match[2]).strip())
            block.setUserState(state)
            cache = self.editor.block_data(block)
            cache.syntax_source = text
            cache.syntax_in_code = previous == 1
            cache.syntax_out_code = state == 1
            cache.syntax_heading = heading
            cache.spelling_fence = re.match(r'^ {0,3}(`{3,}|~{3,})', text) if fence else None
            if heading is not None:
                self.heading_index.append((block, *heading))
            self.editor.record_panel_block(block, text)
            previous = state

    def update_active_block(self):
        if (self.document() is None or (self.editor and (
                self.editor._loading_document or self.editor.highlighter is not self))):
            return
        block = None if self.editor._cursor_dismissed else self.editor.textCursor().block()
        if block == self.active_block:
            return
        document = self.document()
        was_modified = document.isModified()
        previous = self.active_block
        self.active_block = block
        if (self.editor._table_edit_position is not None
                and (block is None or block.position() != self.editor._table_edit_position)):
            self.editor._table_edit_position = None
        if previous is not None and previous.isValid():
            self.rehighlightBlock(previous)
        if block is not None:
            self.rehighlightBlock(block)
        self.sync_active_code_panel()
        # Rehighlighting after block-format changes can mark Qt's document dirty.
        # Cursor movement only changes the display, never the note itself.
        if document.isModified() != was_modified:
            document.setModified(was_modified)
        self.editor.viewport().update()

    def sync_active_code_panel(self):
        if not self.editor:
            return
        position = self.editor.textCursor().block().position()
        active = None if self.editor._cursor_dismissed else next(
            ((start, end) for start, end in self.editor.code_panels
             if start <= position <= end), None)
        if active == self.active_code_panel:
            return
        previous = self.active_code_panel
        self.active_code_panel = active
        for panel in (previous, active):
            if panel:
                for fence_position in set(panel):
                    self.rehighlightBlock(self.document().findBlock(fence_position))

    def code_fence_is_active(self):
        panel = self.active_code_panel
        return panel is not None and self.currentBlock().position() in panel

    def update_colors(self, theme):
        self.theme = theme
        self.muted = theme['md_marker']
        self.accent = theme['md_link']
        self.code = theme['md_code']
        self.quote = theme['md_quote']
        self.rehighlight()
        if self.editor and not self.editor._loading_document:
            self.editor.update_code_panels()

    def code_format(self):
        style = fmt(self.code, family="monospace")
        style.setBackground(QColor(self.theme['md_code_background']))
        return style

    def code_block_format(self):
        return fmt(self.theme['text'], family="monospace")

    def collapsed_marker_format(self):
        marker = QTextCharFormat()
        marker.setForeground(QColor(Qt.GlobalColor.transparent))
        marker.setFontPointSize(0.01)
        marker.setFontLetterSpacingType(QFont.SpacingType.PercentageSpacing)
        marker.setFontLetterSpacing(1)
        return marker

    def source_format(self, start, length, style):
        # Python regex offsets count code points; Qt counts UTF-16 units.
        if self.block_is_bmp:
            offset, count = start, length
        else:
            offset = len(self.block_text[:start].encode('utf-16-le')) // 2
            count = len(self.block_text[start:start + length].encode('utf-16-le')) // 2
        self.setFormat(offset, count, style)

    def highlightBlock(self, text: str):  # noqa: N802 (Qt API)
        self.highlight_source_block(text)
        if self.editor is not None:
            markup = getattr(self.editor, 'markup_controller', None)
            if markup is not None:
                markup.highlight_block(self, text)
            cache = self.editor.block_data(self.currentBlock())
            # Heading navigation uses exactly the heading recognition performed
            # for display, including the incoming fenced-code context.
            cache.syntax_source = text
            cache.syntax_in_code = self.previousBlockState() == 1
            cache.syntax_out_code = self.currentBlockState() == 1
            cache.spelling_fence = (re.match(r'^ {0,3}(`{3,}|~{3,})', text)
                                    if '`' in text or '~' in text else None)
            cache.syntax_heading = self.block_heading
            cache.presentation_generation = self.generation
            self.editor.record_panel_block(self.currentBlock(), text)

    def highlight_source_block(self, text):
        self.block_text = text
        self.block_heading = None
        self.block_is_bmp = text.isascii() or not any(ord(char) > 0xffff for char in text)
        self.setCurrentBlockState(-1 if self.progressive else 0)
        if not self.enabled:
            return
        # Most prose contains no Markdown. Establish the state, then avoid all
        # table/emphasis/link parsing and Qt format allocation for those lines.
        if (self.previousBlockState() != 1 and
                not any(char in text for char in '`~|#>*_[-+\\') and
                not re.match(r'^\s*\d+[.)]\s', text)):
            return
        if self.previousBlockState() == 1:
            self.setCurrentBlockState(1)
            self.source_format(0, len(text), self.code_block_format())
            closing_fence = re.match(r"^\s*(`{3,}|~{3,})", text)
            if closing_fence:
                self.setCurrentBlockState(0)
                self.source_format(0, len(text), fmt(self.muted, family="monospace"))
                if (closing_fence.group(1).startswith('`')
                        and not self.code_fence_is_active()):
                    self.source_format(0, len(text), fmt(Qt.GlobalColor.transparent, family="monospace"))
            return

        fence = re.match(r"^\s*(`{3,}|~{3,})", text)
        if fence:
            self.setCurrentBlockState(1)
            self.source_format(0, len(text), fmt(self.muted, family="monospace"))
            if (fence.group(1).startswith('`')
                    and not self.code_fence_is_active()):
                self.source_format(0, len(text), fmt(Qt.GlobalColor.transparent, family="monospace"))
            return

        heading_match = re.match(r"^(#{1,6})(\s+)(.*)$", text) if text.startswith('#') else None
        if heading_match:
            self.block_heading = (len(heading_match[1]),
                                  re.sub(r'\s+#+\s*$', '', heading_match[3]).strip())
        table = None
        parsed = table_cells(text)
        previous = self.previousBlockState()
        if parsed is not None:
            cells, pipes = parsed
            next_block = self.currentBlock().next()
            next_alignment = (table_alignment(next_block.text())
                              if next_block.isValid() else None)
            if next_alignment is not None and len(cells) == len(next_alignment):
                table = 'header'
                self.setCurrentBlockState(2)
            elif (previous == 2 and table_alignment(text) is not None
                  and len(cells) == len(table_cells(self.currentBlock().previous().text())[0])):
                table = 'delimiter'
                self.setCurrentBlockState(3)
            elif previous in (3, 4):
                table = 'body'
                self.setCurrentBlockState(4)

        heading = heading_match if table is None else None
        if heading:
            level = len(heading.group(1))
            size = ([25, 21, 18, 16, 14, 13][level - 1]
                    * self.document().defaultFont().pointSizeF() / DEFAULT_FONT_SIZE)
            self.source_format(0, len(text), fmt(self.theme['md_heading'] if level <= 2 else self.theme['md_heading_secondary'], bold=True, size=size))
            marker = fmt(self.muted, size=size)
            if self.currentBlock() != self.active_block and heading.group(3).strip():
                # Collapse the prefix visually without changing the Markdown source.
                marker.setForeground(QColor(Qt.GlobalColor.transparent))
                marker.setFontPointSize(0.01)
                marker.setFontLetterSpacingType(QFont.SpacingType.PercentageSpacing)
                marker.setFontLetterSpacing(1)
            self.source_format(0, heading.end(2), marker)
        elif table:
            if table == 'header':
                self.source_format(0, len(text), fmt(self.theme['md_heading_secondary'], bold=True))
            elif table == 'delimiter':
                self.source_format(0, len(text), fmt(self.muted))
            for pipe in pipes:
                self.source_format(pipe, 1, fmt(self.muted))
        elif re.match(r"^ {0,3}(?:(?:\*\s*){3,}|(?:-\s*){3,}|(?:_\s*){3,})$", text):
            marker = (self.collapsed_marker_format() if self.currentBlock() != self.active_block
                      else fmt(self.theme['md_rule']))
            self.source_format(0, len(text), marker)
        else:
            lead = re.match(r"^(\s*(?:>\s*|[-*+]\s+|\d+[.)]\s+|\[[ xX]\]\s+)+)", text)
            if lead:
                self.source_format(0, lead.end(), fmt(self.theme['md_list']))
                list_marker = re.match(r"^(?:[-*+] |\d+[.)] )", text)
                if list_marker and self.currentBlock() != self.active_block:
                    marker = QTextCharFormat()
                    marker.setForeground(QColor(Qt.GlobalColor.transparent))
                    marker.setFontLetterSpacingType(QFont.SpacingType.AbsoluteSpacing)
                    marker.setFontLetterSpacing(5)
                    self.source_format(0, list_marker.end(), marker)
                checkbox = re.search(r'\[[ xX]\]', lead.group(1))
                if checkbox:
                    self.source_format(checkbox.start(), 3, fmt(self.theme['md_checkbox']))
                if ">" in lead.group(1):
                    self.source_format(lead.end(), len(text) - lead.end(), fmt(self.quote))

        # Format emphasis content while collapsing its source marks off the active line.
        code_matches = (list(re.finditer(r"(?<!`)(`+)([^`\n]+)\1(?!`)", text))
                        if '`' in text else [])
        code_spans = [(m.start(), m.end()) for m in code_matches]
        for pattern, styled in (
            (r"(?<!\*)\*\*([^*\n]+)\*\*(?!\*)|__([^_\n]+)__", fmt(self.theme['md_bold'], bold=True)),
            (r"(?<!\*)\*([^*\n]+)\*(?!\*)|(?<!_)_([^_\n]+)_(?!_)", fmt(self.theme['md_italic'], italic=True)),
        ):
            if '*' not in text and '_' not in text:
                continue
            for match in re.finditer(pattern, text):
                if any(match.start() < end and start < match.end()
                       for start, end in code_spans):
                    continue
                content = 1 if match.start(1) != -1 else 2
                self.source_format(match.start(content),
                                   match.end(content) - match.start(content), styled)
                marker = fmt(self.muted)
                if self.currentBlock() != self.active_block:
                    marker = self.collapsed_marker_format()
                self.source_format(match.start(), match.start(content) - match.start(), marker)
                self.source_format(match.end(content), match.end() - match.end(content), marker)

        for match in code_matches:
            self.source_format(match.start(), match.end() - match.start(), self.code_format())
            if self.currentBlock() != self.active_block:
                marker = self.collapsed_marker_format()
                self.source_format(match.start(), match.start(2) - match.start(), marker)
                self.source_format(match.end(2), match.end() - match.end(2), marker)
        for match in re.finditer(r"!?\[[^\]\n]+\]\([^\)\n]+\)", text):
            self.source_format(match.start(), match.end() - match.start(), fmt(self.accent))
        # Bracketed prose has its own color, including link labels. Leave code
        # spans and task checkboxes to their existing semantic formats.
        for match in re.finditer(r"(?<!\\)\[[^\[\]\n]+\]", text):
            if match.group() in ('[ ]', '[x]', '[X]'):
                continue
            if any(match.start() < end and start < match.end()
                   for start, end in code_spans):
                continue
            self.source_format(match.start(), match.end() - match.start(),
                               fmt(self.theme['md_bracketed']))
        if table and (self.editor is None or
                      self.editor._table_edit_position != self.currentBlock().position()):
            self.source_format(0, len(text), fmt(Qt.GlobalColor.transparent))


def release_editor_documents(documents):
    """Detach highlighters while documents are alive, before Qt deletes children."""
    for document in list(documents):
        if not isValid(document):
            continue
        highlighter = getattr(document, '_write_highlighter', None)
        if highlighter is not None and isValid(highlighter) and highlighter.document() is document:
            highlighter.active_block = None
            highlighter.active_code_panel = None
            highlighter.setDocument(None)
        # Cursors stored in presentation selections must release the document's
        # private text data before QTextDocument's destructor runs.
        if hasattr(document, '_write_presentation'):
            del document._write_presentation


def dispose_editor_document(document):
    highlighter = getattr(document, '_write_highlighter', None)
    owns_highlighter = (highlighter is not None and isValid(highlighter)
                        and highlighter.document() is document)
    release_editor_documents([document])
    if owns_highlighter:
        highlighter.deleteLater()
    document.deleteLater()


class NoteEditor(QTextEdit):
    alternativeSentencesRequested = Signal(object)
    files_dropped = Signal(list)
    sourceChanged = Signal()
    modificationChanged = Signal(bool)
    sourceEdited = Signal(int, int, int)
    documentAboutToChange = Signal()
    firstLoadPainted = Signal()
    viewportChanged = Signal()

    def __init__(self):
        super().__init__()
        self._active_document = self.document()
        self._document_refs = weakref.WeakSet([self._active_document])
        documents = self._document_refs
        self.destroyed.connect(lambda: release_editor_documents(documents))
        self.document()._write_spacing = 0
        self.document()._write_layout = ViewportDocumentLayout(self.document())
        self.document().setDocumentLayout(self.document()._write_layout)
        self.source_stats = SourceStats()
        self._formatting_document = False
        self._loading_document = False
        self._cursor_view_top = None
        self._edit_view_top = None
        self._edit_view_cursor = None
        self._restoring_edit_view = False
        self._layout_scroll_delta = 0.0
        self._restoring_layout_scroll = False
        self._layout_scroll_timer = QTimer(self)
        self._layout_scroll_timer.setSingleShot(True)
        self._layout_scroll_timer.timeout.connect(self.restore_layout_scroll)
        self._edit_view_timer = QTimer(self)
        self._edit_view_timer.setSingleShot(True)
        self._edit_view_timer.timeout.connect(self.restore_edit_view)
        self._highlighting_visible = False
        self._defer_tables = False
        self._awaiting_first_paint = False
        self._table_pending = deque()
        self.paragraph_spacing = 0
        self._cursor_dismissed = False
        self._highlight_neighbors = []
        self._panel_blocks = {}
        self._panels_dirty = False
        self._panel_full_update = True
        self._panel_viewport = None
        self.document().contentsChange.connect(self.on_contents_change)
        self.document().modificationChanged.connect(self.modificationChanged)
        self.max_page_width = 0
        self._spelling_selections = []
        self._code_selections = []
        self._table_selections = []
        self._find_selections = []
        self.code_panels = []
        self.table_regions = []
        self._table_layouts = {}
        self._table_edit_position = None
        self._context_press = None
        self._copy_pressed_panel = None
        self._hovered_code_panel = None
        self._hovered_link = False
        self._pressed_link = None
        self._code_update_timer = QTimer(self)
        self._code_update_timer.setSingleShot(True)
        self._code_update_timer.timeout.connect(self.flush_panel_update)
        self.sourceChanged.connect(self.schedule_code_panel_update)
        self.cursorPositionChanged.connect(self.update_active_highlighter)
        self.cursorPositionChanged.connect(self.remember_cursor_view)
        self._table_prepare_timer = QTimer(self)
        self._table_prepare_timer.setSingleShot(True)
        self._table_prepare_timer.timeout.connect(self.prepare_table_batch)
        self.setAcceptDrops(True)
        self.setAcceptRichText(False)
        self.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        self.setPlaceholderText("Start writing…")
        self.setTabStopDistance(self.fontMetrics().horizontalAdvance(" ") * 4)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.viewport().setMouseTracking(True)
        self.viewport().installEventFilter(self)
        # Leave room for code panels while keeping prose in its original position.
        self.document().setDocumentMargin(24)
        self.setViewportMargins(26, 10, 26, 10)
        self._updating_scroll_range = False
        self._layout_batch_depth = 0
        self._batched_documents = []
        self.verticalScrollBar().rangeChanged.connect(self.update_scroll_range)
        self.verticalScrollBar().valueChanged.connect(self.visible_region_changed)
        self.verticalScrollBar().sliderPressed.connect(
            lambda: self.restore_edit_view(finish=True))
        self.connect_document_layout(self.document().documentLayout())
        self.update_scroll_range()

    def connect_document_layout(self, layout, *, disconnect=False):
        operation = 'disconnect' if disconnect else 'connect'
        getattr(layout.documentSizeChanged, operation)(self.update_scroll_range)
        if isinstance(layout, ViewportDocumentLayout):
            getattr(layout.blockHeightChanged, operation)(self.preserve_layout_scroll)

    def preserve_layout_scroll(self, old_bottom, delta):
        if self._loading_document or self._edit_view_top is not None:
            return
        # Background cursors (spelling, find, menus) can ask Qt to shape an
        # offscreen paragraph. Its estimated height must not move the page.
        if old_bottom <= self.verticalScrollBar().value() + self._layout_scroll_delta:
            self._layout_scroll_delta += delta
            self._layout_scroll_timer.start(0)

    def restore_layout_scroll(self):
        if self._restoring_layout_scroll or not self._layout_scroll_delta:
            return
        self._restoring_layout_scroll = True
        try:
            # Apply outside _measure: scrolling can trigger more geometry
            # queries, and must not reenter Qt while it is resolving a cursor.
            for _ in range(8):
                delta = round(self._layout_scroll_delta)
                self._layout_scroll_delta -= delta
                if not delta:
                    break
                self.update_scroll_range(self.document().documentLayout().documentSize())
                bar = self.verticalScrollBar()
                bar.setValue(bar.value() + delta)
        finally:
            self._restoring_layout_scroll = False

    def update_scroll_range(self, *_):
        """Leave half a viewport of scroll space after the actual document."""
        if _ and hasattr(_[0], 'height'):
            self.document()._write_height = _[0].height()
        if self._updating_scroll_range or self._loading_document or self._layout_batch_depth:
            return
        self._updating_scroll_range = True
        try:
            height = self.viewport().height()
            # documentSize() forces QTextDocumentLayout to finish its lazy
            # layout. Use the size Qt reports as layout progresses instead.
            document_height = getattr(self.document(), '_write_height', 0)
            maximum = max(0, round(document_height) - height + height // 2)
            self.verticalScrollBar().setRange(0, maximum)
        finally:
            self._updating_scroll_range = False

    def update_active_highlighter(self):
        highlighter = getattr(self, 'highlighter', None)
        if highlighter:
            highlighter.update_active_block()

    def remember_cursor_view(self):
        # Keep the last settled geometry: contentsChange arrives after the text
        # model changed, when asking the layout for the old position is too late.
        if self._edit_view_top is None and not self._loading_document:
            rect = self.cursorRect()
            self._cursor_view_top = (rect.top() if
                                     self.viewport().rect().intersects(rect) else None)

    def preserve_view_at(self, cursor):
        """Keep a source position at its current height through a layout change."""
        self.restore_layout_scroll()
        self.restore_edit_view(finish=True)
        self._edit_view_top = self.cursorRect(cursor).top()
        self._edit_view_cursor = QTextCursor(cursor)
        self._edit_view_timer.start(0)

    def restore_edit_view(self, *, finish=False):
        if self._edit_view_top is None or self._restoring_edit_view:
            return
        self._restoring_edit_view = True
        moved = False
        try:
            # A lookup can anchor a different paragraph from the editing caret.
            # Measure both before restoring: later caret bookkeeping must not
            # change a height estimate above the hovered word after release.
            if self._edit_view_cursor is not None:
                self.cursorRect()
            self.update_scroll_range(self.document().documentLayout().documentSize())
            bar = self.verticalScrollBar()
            # Scrolling may materialize another group of estimated paragraphs.
            # Recheck after that synchronous layout work before releasing the
            # anchor, stopping at the document's scroll limits.
            for _ in range(8):
                rect = (self.cursorRect(self._edit_view_cursor)
                        if self._edit_view_cursor is not None else self.cursorRect())
                delta = rect.top() - self._edit_view_top
                value = bar.value()
                target = max(bar.minimum(), min(bar.maximum(), value + delta))
                if target == value:
                    break
                bar.setValue(target)
                moved = True
        finally:
            self._restoring_edit_view = False
        if finish:
            if self._edit_view_cursor is not None and moved:
                # The new visible rows may still replace estimated heights.
                # Release a lookup anchor after a frame needs no correction.
                self.viewport().update()
                return
            self._edit_view_timer.stop()
            self._edit_view_top = None
            self._edit_view_cursor = None
            self.remember_cursor_view()

    def visible_region_changed(self, *_):
        if not self._restoring_layout_scroll:
            # User scrolling or caret navigation establishes a new viewport.
            self._layout_scroll_delta = 0.0
            self._layout_scroll_timer.stop()
        if self._loading_document or self._layout_batch_depth or self._highlighting_visible:
            return
        self.highlight_visible_blocks()
        self.schedule_code_panel_update()
        self.viewportChanged.emit()
        self.remember_cursor_view()

    def highlight_visible_blocks(self, *, initial=False):
        highlighter = getattr(self, 'highlighter', None)
        if (highlighter is None or not highlighter.progressive or self._highlighting_visible
                or highlighter.document() is not self.document()):
            return
        self._highlighting_visible = True
        document = self.document()
        enabled = document.isLayoutEnabled()
        modified = document.isModified()
        changed = False
        try:
            anchor = self.cursorForPosition(QPoint(0, 0)) if not initial else None
            anchor_top = self.cursorRect(anchor).top() if anchor is not None else 0
            block = (document.firstBlock() if initial else
                     self.cursorForPosition(QPoint(0, -self.viewport().height())).block())
            end = (min(document.blockCount(), 96) if initial else
                   self.cursorForPosition(QPoint(self.viewport().width(),
                                                 self.viewport().height() * 2)).blockNumber() + 2)
            pending = []
            while block.isValid() and block.blockNumber() < end:
                cache = self.block_data(block)
                if (cache.presentation_generation != highlighter.generation
                        or cache.syntax_source != block.text()):
                    pending.append(block)
                block = block.next()
            if not pending:
                return
            document.setLayoutEnabled(False)
            for block in pending:
                highlighter.rehighlightBlock(block)
            changed = True
            document.setLayoutEnabled(enabled)
            if enabled and changed:
                # QTextEdit's hit testing needs consistent paragraph geometry
                # after font/marker changes. Complete base layout once per newly
                # formatted viewport, never once per paragraph or scrollbar tick.
                self.update_scroll_range(document.documentLayout().documentSize())
            if anchor is not None and anchor.block().isValid():
                shift = self.cursorRect(anchor).top() - anchor_top
                if shift:
                    bar = self.verticalScrollBar()
                    bar.setValue(bar.value() + shift)
        finally:
            document.setLayoutEnabled(enabled)
            document.setModified(modified)
            self._highlighting_visible = False

    _presentation_fields = ('_panel_blocks', '_panels_dirty', '_panel_full_update',
                            'code_panels', 'table_regions', '_table_layouts',
                            '_code_selections', '_table_selections', '_table_edit_position')

    def retain_presentation(self):
        self.document()._write_presentation = {
            name: getattr(self, name) for name in self._presentation_fields}

    def setExtraSelections(self, selections):  # noqa: N802 (Qt API)
        self._spelling_selections = list(selections)
        self.refresh_extra_selections()

    @contextmanager
    def batch_document_layout(self):
        """Lay out replacement documents once sidebar and page widths are final."""
        self._layout_batch_depth += 1
        try:
            yield
        finally:
            try:
                if self._layout_batch_depth == 1:
                    for document in self._batched_documents:
                        document.setLayoutEnabled(True)
                        document._write_height = document.documentLayout().documentSize().height()
                    self._batched_documents.clear()
            finally:
                self._layout_batch_depth -= 1
            if not self._layout_batch_depth:
                self.update_scroll_range()

    def block_data(self, block):
        cache = block.userData()
        if not isinstance(cache, HeadingBlockData):
            cache = HeadingBlockData()
            block.setUserData(cache)
        return cache

    def on_contents_change(self, position, removed, added):
        # Syntax highlighting emits textChanged even when no source changed.
        # contentsChange reports character edits separately from that display work.
        if not self._formatting_document and not self._loading_document and (removed or added):
            if self._edit_view_top is None:
                self._edit_view_top = self._cursor_view_top
            if self._edit_view_top is not None:
                self._edit_view_timer.start(0)
            document = self.document()
            document._write_source_revision = getattr(document, '_write_source_revision', 0) + 1
            highlighter = getattr(self, 'highlighter', None)
            if highlighter:
                highlighter.heading_index = None
            first, last = self.source_stats.update(document, position, added)
            # Qt highlights the edited range and propagates changed block states.
            # Table recognition also looks ahead one line, so refresh the range's
            # neighbors after Qt finishes processing the edit. QTextBlocks follow
            # intervening edits while the zero-delay panel update is queued.
            self._highlight_neighbors.extend((first.previous(), last.next()))
            self.sourceEdited.emit(position, removed, added)
            self.sourceChanged.emit()

    def setPlainText(self, text, *, defer_presentation=False, markdown=None):  # noqa: N802 (Qt API)
        old_document = self.document()
        removed = old_document.characterCount() - 1
        self.documentAboutToChange.emit()
        old_document.contentsChange.disconnect(self.on_contents_change)
        self.connect_document_layout(old_document.documentLayout(), disconnect=True)
        self.reset_document_state()
        self._loading_document = True
        self._defer_tables = defer_presentation
        self._awaiting_first_paint = defer_presentation
        highlighter = getattr(self, 'highlighter', None)
        document = QTextDocument()
        self._document_refs.add(document)
        document._write_source_lines = text.replace('\r\n', '\n').replace('\r', '\n').replace('\u2029', '\n').split('\n')
        document._write_spacing = self.paragraph_spacing
        if len(document._write_source_lines) <= 128 and len(text) <= 32768:
            # For a short note Qt's native C++ layout is cheaper than crossing
            # into Python for each geometry query. Keep viewport layout for
            # documents where avoiding offscreen shaping repays that overhead.
            document._write_layout = document.documentLayout()
        else:
            document._write_layout = ViewportDocumentLayout(document)
            document.setDocumentLayout(document._write_layout)
        document.setLayoutEnabled(False)
        if self._layout_batch_depth:
            self._batched_documents.append(document)
        document.setDefaultFont(old_document.defaultFont())
        document.setDocumentMargin(old_document.documentMargin())
        if highlighter is not None:
            # Attach to an empty document so Qt doesn't queue a whole-document
            # initial pass. Retained documents keep their own highlighter.
            previous = highlighter
            enabled = previous.enabled if markdown is None else markdown
            if old_document.property('tabRetained'):
                highlighter = MarkdownHighlighter(document, previous.theme, self)
            else:
                highlighter.setParent(self)
                highlighter.setDocument(document)
                document._write_highlighter = highlighter
                highlighter.heading_index = None
                highlighter.active_code_panel = None
            highlighter.enabled = enabled
            highlighter.progressive = defer_presentation
            highlighter.markup_signature = getattr(getattr(self, 'markup_controller', None),
                                                  '_rule_signature', None)
        document.setParent(self)
        # Populate and format the detached document without notifying source
        # consumers or highlighting during its first layout in QTextEdit.
        document.blockSignals(True)
        document.setUndoRedoEnabled(False)
        document.setPlainText(text)
        formatting_cursor = QTextCursor(document)
        formatting_cursor.select(QTextCursor.SelectionType.Document)
        block_format = QTextBlockFormat()
        block_format.setBottomMargin(self.paragraph_spacing)
        formatting_cursor.mergeBlockFormat(block_format)
        document.setUndoRedoEnabled(True)
        if old_document.property("tabRetained"):
            self.source_stats = SourceStats()
        self.source_stats.reset_from_text(document, text)
        document._write_source_lines = self.source_stats.blocks
        old_document.modificationChanged.disconnect(self.modificationChanged)
        # Swap complete documents rather than deleting live paragraphs inside
        # QTextEdit's current document while its layout and cursors are active.
        old_document.setParent(None)
        self.setDocument(document)
        self._active_document = document
        self.connect_document_layout(document.documentLayout())
        old_document.setParent(self)
        document.contentsChange.connect(self.on_contents_change)
        document.modificationChanged.connect(self.modificationChanged)
        # QTextEdit adjusts the document when attaching it. Keep those changes
        # from triggering QSyntaxHighlighter's automatic whole-document pass.
        document.blockSignals(False)
        try:
            if highlighter is not None:
                highlighter.active_block = (None if self._cursor_dismissed
                                            else document.firstBlock())
                if defer_presentation:
                    highlighter.prepare_structure()
                    self.highlight_visible_blocks(initial=True)
                    # Qt needs the unformatted tail invalidated as well when
                    # an entire document was populated with layout disabled.
                    document.markContentsDirty(0, document.characterCount())
                else:
                    highlighter.rehighlight()
        finally:
            if not self._layout_batch_depth:
                document.setLayoutEnabled(True)
            self._loading_document = False
        # The initial highlighter pass already recorded all panel paragraphs.
        self._panel_full_update = False
        self.sourceEdited.emit(0, removed, document.characterCount() - 1)
        self.sourceChanged.emit()
        # Let source consumers release old block/cursor references first.
        if not old_document.property("tabRetained"):
            dispose_editor_document(old_document)
        self.update_scroll_range(document.documentLayout().documentSize())

    def restore_tab_document(self, document, stats, *, defer_layout=False):
        """Attach a retained document with its undo stack and source statistics."""
        old = self.document()
        self.documentAboutToChange.emit()
        old.contentsChange.disconnect(self.on_contents_change)
        old.modificationChanged.disconnect(self.modificationChanged)
        self.connect_document_layout(old.documentLayout(), disconnect=True)
        self.reset_document_state()
        self._loading_document = True
        old.setParent(None)
        blocked = document.blockSignals(True)
        document._write_layout.attaching = True
        try:
            self.setDocument(document)
        finally:
            document._write_layout.attaching = defer_layout
            document.blockSignals(blocked)
        self._active_document = document
        old.setParent(self)
        if not old.property("tabRetained"):
            dispose_editor_document(old)
        self.source_stats = stats
        self.highlighter = document._write_highlighter
        document.contentsChange.connect(self.on_contents_change)
        document.modificationChanged.connect(self.modificationChanged)
        self.connect_document_layout(document.documentLayout())
        for name, value in getattr(document, '_write_presentation', {}).items():
            setattr(self, name, value)
        # Widths are view-dependent; cell documents and source formats survive.
        self._defer_tables = True
        self._loading_document = False
        self.sourceChanged.emit()
        self.update_scroll_range(document.documentLayout().documentSize())

    def clear(self):
        self.setPlainText('')

    def reset_document_state(self):
        """Release presentation state before Qt removes the old paragraphs."""
        self._layout_scroll_timer.stop()
        self._layout_scroll_delta = 0.0
        self._edit_view_timer.stop()
        self._edit_view_top = None
        self._edit_view_cursor = None
        self._cursor_view_top = None
        self._code_update_timer.stop()
        self._table_prepare_timer.stop()
        self._table_pending.clear()
        self._awaiting_first_paint = False
        self._highlight_neighbors.clear()
        self._panel_blocks = {}
        self._panels_dirty = True
        self._table_edit_position = None
        self._panel_full_update = True
        self._panel_viewport = None
        self.code_panels = []
        self.table_regions = []
        self._table_layouts = {}
        self._context_press = None
        self._copy_pressed_panel = None
        self._hovered_code_panel = None
        self._hovered_link = False
        self._pressed_link = None
        self.viewport().unsetCursor()
        highlighter = getattr(self, 'highlighter', None)
        self._code_selections = []
        self._table_selections = []
        self._find_selections = []
        self._spelling_selections = []
        self.refresh_extra_selections()

    def refresh_extra_selections(self):
        super().setExtraSelections(
            self._code_selections + self._table_selections
            + self._find_selections + self._spelling_selections)

    def extraSelections(self):  # noqa: N802 (Qt API)
        return self._spelling_selections

    def schedule_code_panel_update(self, full=False):
        self._panel_full_update |= full
        self._code_update_timer.start(0)

    def flush_panel_update(self):
        self.update_code_panels(full=self._panel_full_update)

    def record_panel_block(self, block, text):
        """QSyntaxHighlighter already visits changed paragraphs and state propagation."""
        state = block.userState()
        kind = ('table' if state in (2, 3, 4) else
                'code' if state == 1 or block.previous().userState() == 1 else None)
        cache = block.userData()
        old = cache.panel if isinstance(cache, HeadingBlockData) else None
        if kind is None:
            if old is not None:
                self._panel_blocks.pop(id(old), None)
                cache.panel = None
                self._panels_dirty = True
            return
        if old is not None and (old.text, old.state, old.kind) == (text, state, kind):
            self._panel_blocks[id(old)] = old
            return
        if not isinstance(cache, HeadingBlockData):
            cache = HeadingBlockData()
            block.setUserData(cache)
        if old is not None:
            self._panel_blocks.pop(id(old), None)
        record = PanelBlock(block, text, state, kind)
        cache.panel = record
        self._panel_blocks[id(record)] = record
        self._panels_dirty = True

    def update_code_panels(self, full=True):
        # An explicit rebuild also consumes any previously queued request.
        self._code_update_timer.stop()
        self._panel_full_update = False
        if full:
            self._table_layouts.clear()
        highlighter = getattr(self, 'highlighter', None)
        neighbors, self._highlight_neighbors = self._highlight_neighbors, []
        if highlighter is not None and highlighter.enabled:
            was_modified = self.document().isModified()
            blocks = {block.position(): block for block in neighbors if block.isValid()}
            for position in sorted(blocks):
                block = blocks[position]
                if block.userState() in (2, 3, 4) or table_cells(block.text()) is not None:
                    highlighter.rehighlightBlock(block)
            self.document().setModified(was_modified)
        # Global appearance/layout changes explicitly rebuild presentation. Edits
        # use records maintained by the highlighter, without walking prose blocks.
        if highlighter is not None and highlighter.enabled and full:
            block = self.document().firstBlock()
            while block.isValid():
                self.record_panel_block(block, block.text())
                block = block.next()
        for key, record in list(self._panel_blocks.items()):
            cache = record.block.userData() if record.block.isValid() else None
            owns_record = isinstance(cache, HeadingBlockData) and cache.panel is record
            if not owns_record or highlighter is None or not highlighter.enabled:
                if owns_record:
                    cache.panel = None
                del self._panel_blocks[key]
                self._panels_dirty = True
        records = sorted(self._panel_blocks.values(), key=lambda record: record.block.position())
        visible = (self.cursorForPosition(QPoint(0, -self.viewport().height())).blockNumber(),
                   self.cursorForPosition(QPoint(0, self.viewport().height() * 2)).blockNumber())
        selections_changed = full or self._panels_dirty or visible != self._panel_viewport
        self._panel_viewport = visible
        self._panels_dirty = False
        self.code_panels = []
        self._code_selections = []
        self._table_selections = []
        if highlighter is not None and highlighter.enabled:
            opening = None
            for record in records:
                block = record.block
                in_view = not highlighter.progressive or visible[0] <= block.blockNumber() <= visible[1]
                if full:
                    record.code_selections = record.table_selection = record.docs = None
                    record.table_layout = None
                if record.kind == 'table':
                    # Alternating row shading follows paragraph numbering.
                    parity = block.blockNumber() % 2 if record.state == 4 else 0
                    if record.table_selection is None or record.parity != parity:
                        selection = QTextEdit.ExtraSelection()
                        selection.cursor = QTextCursor(block)
                        shade = QColor(highlighter.theme['elevated'])
                        if parity:
                            shade.setAlpha(110)
                        # Assign a format value so no wrapper around the
                        # embedded ExtraSelection member survives until exit.
                        style = QTextCharFormat()
                        style.setBackground(shade)
                        style.setProperty(QTextFormat.Property.FullWidthSelection, True)
                        selection.format = style
                        record.table_selection = selection
                        record.parity = parity
                        selections_changed = True
                    if in_view:
                        self._table_selections.append(record.table_selection)
                    continue
                if in_view and record.code_selections is None:
                    record.code_selections = self.code_block_selections(block)
                    selections_changed = True
                if in_view:
                    self._code_selections.extend(record.code_selections)
                if opening is None and record.state == 1 and re.match(
                        r"^\s*(?:`{3,}|~{3,})", record.text):
                    opening = block
                if opening is not None and (record.state == 0 or not block.next().isValid()):
                    self.code_panels.append((opening.position(), block.position()))
                    opening = None
            self.update_table_regions(records)
        else:
            self.table_regions = []
            self._table_layouts.clear()
            self._table_pending.clear()
            self._table_prepare_timer.stop()
        if selections_changed:
            self.refresh_extra_selections()
        if self._hovered_code_panel not in self.code_panels:
            self._hovered_code_panel = None
            self.viewport().unsetCursor()
        if highlighter is not None:
            was_modified = self.document().isModified()
            highlighter.sync_active_code_panel()
            self.document().setModified(was_modified)
        if selections_changed:
            self.viewport().update()

    def code_block_selections(self, block):
        selections = []
        self.document().documentLayout().blockBoundingRect(block)
        layout = block.layout()
        for index in range(max(1, layout.lineCount())):
            line = layout.lineAt(index) if layout.lineCount() else None
            offset = line.textStart() + (1 if line.textLength() > 1 else 0) if line else 0
            selection = QTextEdit.ExtraSelection()
            selection.cursor = QTextCursor(block)
            selection.cursor.setPosition(block.position() + offset)
            style = QTextCharFormat()
            style.setBackground(QColor(self.highlighter.theme['md_code_background']))
            style.setProperty(QTextFormat.Property.FullWidthSelection, True)
            selection.format = style
            selections.append(selection)
        return selections

    def table_cell_documents(self, record):
        docs = []
        for start, end in record.cells[0]:
            cell = record.text[start:end].strip()
            doc = QTextDocument()
            doc.setDocumentMargin(0)
            doc.setDefaultFont(self.font())
            doc.setMarkdown(cell, QTextDocument.MarkdownFeature.MarkdownDialectGitHub)
            content = QTextCursor(doc)
            content.select(QTextCursor.SelectionType.Document)
            style = fmt(self.highlighter.theme['md_heading_secondary']
                        if record.state == 2 else self.highlighter.theme['text'],
                        bold=record.state == 2)
            content.mergeCharFormat(style)
            docs.append(doc)
        return docs

    def update_table_regions(self, records):
        self._table_prepare_timer.stop()
        self.table_regions = []
        layouts = {}
        index = 0
        while index < len(records):
            record = records[index]
            if record.state != 2 or index + 1 >= len(records):
                index += 1
                continue
            delimiter = records[index + 1]
            if delimiter.state != 3 or record.block.next() != delimiter.block:
                index += 1
                continue
            alignment = table_alignment(delimiter.text)
            rows = []
            while index < len(records) and records[index].kind == 'table':
                current = records[index]
                if current.state != 3:
                    if current.docs is None:
                        current.docs = (TableCells(self, current) if self._defer_tables
                                        else self.table_cell_documents(current))
                    rows.append((current.block.position(), current.docs))
                index += 1
                if index < len(records) and current.block.next() != records[index].block:
                    break
            self.table_regions.append((delimiter.block.position(), alignment, rows))
            # Lists compare document identity and positions, detecting edits,
            # row shifts, and full appearance rebuilds without touching cells.
            layout = delimiter.table_layout
            if layout is None or layout.alignment != alignment or layout.rows != rows:
                layout = TableLayout(alignment, rows)
                delimiter.table_layout = layout
            layouts[delimiter.block.position()] = layout
        self._table_layouts = layouts
        self._table_pending = deque(docs for _, _, rows in self.table_regions
                                    for _, docs in rows if isinstance(docs, TableCells)
                                    and docs.documents is None)
        # Offscreen rows stay as source and estimates. Scrolling materializes
        # only the rows that actually enter the viewport.

    def prepare_table_batch(self):
        """Prepare offscreen cells in short turns; visible cells prepare in paint."""
        deadline = perf_counter() + 0.004
        while self._table_pending:
            cells = self._table_pending.popleft()
            block = cells.record.block
            cache = block.userData() if block.isValid() else None
            if (isinstance(cache, HeadingBlockData) and cache.panel is cells.record
                    and cells.record.docs is cells):
                cells.prepare()
            if perf_counter() >= deadline:
                break
        if self._table_pending:
            self._table_prepare_timer.start(1)
        else:
            self.viewport().update()

    def keyPressEvent(self, event):  # noqa: N802 (Qt API)
        if (event.key() not in (Qt.Key.Key_Control, Qt.Key.Key_Shift,
                                Qt.Key.Key_Alt, Qt.Key.Key_Meta)
                and not event.modifiers() & (Qt.KeyboardModifier.ControlModifier
                                             | Qt.KeyboardModifier.AltModifier
                                             | Qt.KeyboardModifier.MetaModifier)):
            self.resume_cursor()
        self.restore_layout_scroll()
        self.restore_edit_view(finish=True)
        self.remember_cursor_view()
        if (getattr(self, 'highlighter', None) is not None
                and self.highlighter.enabled and not self.textCursor().hasSelection()
                and self.textCursor().block().userState() in (2, 4)):
            self._table_edit_position = self.textCursor().block().position()
            self.highlighter.rehighlightBlock(self.textCursor().block())
            if event.key() == Qt.Key.Key_Tab and event.modifiers() in (
                    Qt.KeyboardModifier.NoModifier, Qt.KeyboardModifier.ShiftModifier):
                if self.move_table_cell(event.modifiers() == Qt.KeyboardModifier.ShiftModifier):
                    event.accept()
                    return
            if (event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
                    and event.modifiers() == Qt.KeyboardModifier.NoModifier
                    and self.textCursor().block().userState() == 4
                    and self.textCursor().atBlockEnd()):
                self.insert_table_row(self.textCursor().block())
                event.accept()
                return
        if (event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
                and event.modifiers() == Qt.KeyboardModifier.NoModifier):
            cursor = self.textCursor()
            if not cursor.hasSelection():
                line = cursor.block().text()
                bullet = re.match(r"^([-*+]) ", line)
                numbered = re.match(r"^(\d+)([.)]) ", line)
                marker = bullet or numbered
                if marker and cursor.positionInBlock() >= marker.end():
                    if line == marker.group(0):
                        cursor.movePosition(QTextCursor.MoveOperation.StartOfBlock,
                                            QTextCursor.MoveMode.KeepAnchor)
                        cursor.removeSelectedText()
                    else:
                        if numbered:
                            number = str(int(numbered.group(1)) + 1).zfill(len(numbered.group(1)))
                            next_marker = number + numbered.group(2) + ' '
                        else:
                            next_marker = bullet.group(0)
                        cursor.insertText("\n" + next_marker)
                    self.setTextCursor(cursor)
                    event.accept()
                    return
        super().keyPressEvent(event)

    def set_table_cell_cursor(self, block, cell):
        start, end = cell
        text = block.text()
        start += len(text[start:end]) - len(text[start:end].lstrip())
        offset = len(text[:start].encode('utf-16-le')) // 2
        cursor = QTextCursor(block)
        cursor.setPosition(block.position() + offset)
        self._table_edit_position = block.position()
        self.setTextCursor(cursor)
        self.highlighter.rehighlightBlock(block)

    def insert_table_row(self, after_block):
        parsed = table_cells(after_block.text())
        count = len(parsed[0])
        row = '| ' + ' | '.join([''] * count) + ' |'
        cursor = QTextCursor(after_block)
        cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock)
        cursor.insertText('\n' + row)
        self.set_table_cell_cursor(cursor.block(), table_cells(row)[0][0])

    def move_table_cell(self, backwards):
        block = self.textCursor().block()
        parsed = table_cells(block.text())
        if parsed is None:
            return False
        cells, _ = parsed
        offset = self.textCursor().positionInBlock()
        index = next((i for i, (_, end) in enumerate(cells) if offset <= end),
                     len(cells) - 1)
        target = index + (-1 if backwards else 1)
        if 0 <= target < len(cells):
            self.set_table_cell_cursor(block, cells[target])
            return True
        if backwards:
            other = block.previous()
            if other.userState() == 3:
                other = other.previous()
            if other.userState() not in (2, 4):
                return False
            self.set_table_cell_cursor(other, table_cells(other.text())[0][-1])
        else:
            other = block.next()
            if other.userState() == 3:
                other = other.next()
            if other.userState() == 4:
                self.set_table_cell_cursor(other, table_cells(other.text())[0][0])
            else:
                after = block.next() if block.userState() == 2 else block
                self.insert_table_row(after)
        return True

    def paintEvent(self, event):  # noqa: N802 (Qt API)
        self.restore_layout_scroll()
        self.highlight_visible_blocks()
        if self._code_update_timer.isActive():
            self.flush_panel_update()
        self.restore_edit_view()
        self.restore_layout_scroll()
        super().paintEvent(event)
        highlighter = getattr(self, 'highlighter', None)
        if highlighter is None or not highlighter.enabled:
            self.finish_initial_paint()
            return
        painter = QPainter(self.viewport())
        self.paint_code_panels(painter, event.rect())
        self.paint_tables(painter, event.rect())
        painter.setPen(QColor(highlighter.theme['md_rule']))
        inset = self.document().documentMargin()
        rule_right = self.viewport().width() - inset
        active_block = highlighter.active_block
        block = self.cursorForPosition(event.rect().topLeft()).block()
        while block.isValid():
            cursor = QTextCursor(block)
            rect = self.cursorRect(cursor)
            if rect.top() > event.rect().bottom():
                break
            if (block != active_block and block.userState() != 1
                    and re.fullmatch(r" {0,3}(?:(?:\*\s*){3,}|(?:-\s*){3,}|(?:_\s*){3,})", block.text())):
                y = rect.center().y()
                painter.drawLine(int(rect.left()), y, int(rule_right), y)
            block = block.next()
        painter.setPen(Qt.PenStyle.NoPen)
        list_color = QColor(highlighter.theme['md_list'])
        painter.setBrush(list_color)
        block = self.cursorForPosition(event.rect().topLeft()).block()
        while block.isValid():
            cursor = QTextCursor(block)
            start = self.cursorRect(cursor)
            if start.top() > event.rect().bottom():
                break
            line = block.text()
            bullet = re.match(r"^[-*+] ", line)
            numbered = re.match(r"^(\d+)[.)] ", line)
            if (block != active_block and block.userState() != 1
                    and (numbered or (bullet and not re.match(
                        r"^\s*(?:[-*_]\s*){3,}$", line)))):
                marker = numbered or bullet
                cursor.setPosition(block.position() + marker.end())
                end = self.cursorRect(cursor)
                marker_area = QRectF(start.left(), start.top(),
                                     end.left() - start.left(), start.height())
                if numbered:
                    painter.setPen(list_color)
                    marker_area.setRight(marker_area.right() - 4)
                    painter.drawText(marker_area, Qt.AlignmentFlag.AlignRight |
                                     Qt.AlignmentFlag.AlignVCenter, numbered.group(1) + '.')
                else:
                    painter.setPen(Qt.PenStyle.NoPen)
                    radius = max(3.0, self.fontMetrics().height() * 0.19)
                    painter.drawEllipse(marker_area.center(), radius, radius)
            block = block.next()
        painter.end()
        self.finish_initial_paint()

    def finish_initial_paint(self):
        # Drawing can replace the last visible height estimates as well. Keep
        # the edit anchor until this first complete frame has been laid out.
        self.restore_edit_view(finish=True)
        self.remember_cursor_view()
        if self._awaiting_first_paint:
            self._awaiting_first_paint = False
            # Progressive preparation is a load policy. Later edits keep the
            # existing behavior of rebuilding just their changed row eagerly.
            self._defer_tables = True
            self.firstLoadPainted.emit()

    def paint_tables(self, painter, dirty):
        theme = self.highlighter.theme
        document = self.document()
        editing = self._table_edit_position
        left_margin = document.documentMargin()
        first_visible = self.cursorForPosition(dirty.topLeft()).block().position()
        last_visible = self.cursorForPosition(dirty.bottomRight()).block().position()
        for delimiter_position, alignment, rows in self.table_regions:
            if not rows or rows[-1][0] < first_visible or rows[0][0] > last_visible:
                continue
            delimiter = document.findBlock(delimiter_position)
            if editing == delimiter_position or not rows:
                continue
            first = document.findBlock(rows[0][0])
            left = self.cursorRect(QTextCursor(first)).left()
            available = max(1, self.viewport().width() - left - left_margin)
            count = len(alignment)
            layout = self._table_layouts[delimiter_position]
            widths = layout.fit(available)
            boundaries = [left]
            for width in widths:
                boundaries.append(boundaries[-1] + width)
            positions = [row[0] for row in rows]
            begin = max(0, bisect_right(positions, first_visible) - 1)
            stop = min(len(rows), bisect_right(positions, last_visible) + 1)
            for row_index in range(begin, stop):
                position, docs = rows[row_index]
                block = document.findBlock(position)
                top = self.cursorRect(QTextCursor(block)).top()
                if row_index + 1 < len(rows):
                    bottom = self.cursorRect(QTextCursor(
                        document.findBlock(rows[row_index + 1][0]))).top()
                else:
                    last = QTextCursor(block)
                    last.movePosition(QTextCursor.MoveOperation.EndOfBlock)
                    bottom = self.cursorRect(last).bottom() + 7
                row_rect = QRectF(left, top, available, bottom - top)
                if not row_rect.intersects(QRectF(dirty)):
                    continue
                if position != editing:
                    shade = theme['elevated'] if row_index == 0 or row_index % 2 == 0 else theme['editor']
                    painter.fillRect(row_rect, QColor(shade))
                painter.setPen(QColor(theme['border']))
                painter.drawRect(row_rect)
                for column in range(1, count):
                    painter.drawLine(int(boundaries[column]), int(top),
                                     int(boundaries[column]), int(bottom))
                if position == editing:
                    continue
                for column, doc in enumerate(docs[:count]):
                    width = layout.prepare_cell(doc, column)
                    painter.save()
                    cell = QRectF(boundaries[column] + 8, top, width, bottom - top)
                    painter.setClipRect(cell)
                    scale = min(1.0, max(0.1, (cell.height() - 2) / doc.size().height()))
                    offset = (cell.width() * (1 - scale) *
                              (1 if alignment[column] == 'right' else
                               0.5 if alignment[column] == 'center' else 0))
                    painter.translate(cell.left() + offset,
                                      cell.top() + (cell.height() - doc.size().height() * scale) / 2)
                    painter.scale(scale, scale)
                    doc.drawContents(painter, QRectF(0, 0, width, doc.size().height()))
                    painter.restore()

    def code_panel_rect(self, start_position, end_position):
        document = self.document()
        first = QTextCursor(document.findBlock(start_position))
        last = QTextCursor(document.findBlock(end_position))
        last.movePosition(QTextCursor.MoveOperation.EndOfBlock)
        top = self.cursorRect(first).top()
        bottom = self.cursorRect(last).bottom() + 1
        return QRectF(0, top, self.viewport().width(), bottom - top)

    def code_copy_rect(self, panel):
        return QRectF(panel.right() - 42, panel.top() + 10, 30, 30)

    def code_panel_at(self, position):
        if getattr(self, 'highlighter', None) is None or not self.highlighter.enabled:
            return None
        return next(((start, end) for start, end in self.code_panels
                     if self.code_panel_rect(start, end).contains(position)), None)

    def event(self, event):
        # Page margins belong to the scroll area's frame, so Qt doesn't route
        # their wheel events through the viewport's wheelEvent handler.
        if event.type() == QEvent.Type.Wheel:
            self.wheelEvent(event)
            return True
        return super().event(event)

    def wheelEvent(self, event):  # noqa: N802 (Qt API)
        self.restore_layout_scroll()
        self.restore_edit_view(finish=True)
        # Some trackpads deliver pixel movement without an angle delta, which
        # QTextEdit ignores. Scroll the viewport directly for those events.
        pixels = event.pixelDelta()
        if not pixels.isNull():
            if pixels.y():
                bar = self.verticalScrollBar()
                bar.setValue(bar.value() - pixels.y())
            if pixels.x():
                bar = self.horizontalScrollBar()
                bar.setValue(bar.value() - pixels.x())
            event.accept()
            return
        super().wheelEvent(event)

    def mouseMoveEvent(self, event):  # noqa: N802 (Qt API)
        super().mouseMoveEvent(event)
        hovered = self.code_panel_at(event.position())
        if hovered != self._hovered_code_panel:
            self._hovered_code_panel = hovered
            self.viewport().update()
        over_copy = (hovered is not None and self.code_copy_rect(
            self.code_panel_rect(*hovered)).contains(event.position()))
        over_link = not over_copy and self.web_link_at_position(event.position()) is not None
        if over_link != self._hovered_link:
            if over_link:
                QApplication.setOverrideCursor(Qt.CursorShape.PointingHandCursor)
            else:
                QApplication.restoreOverrideCursor()
            self._hovered_link = over_link
        if over_copy:
            self.viewport().setCursor(Qt.CursorShape.PointingHandCursor)
            self.viewport().setToolTip("Copy code")
        elif over_link:
            self.viewport().setToolTip("Open link")
        else:
            self.viewport().unsetCursor()
            self.viewport().setToolTip("")

    def web_link_at_position(self, position):
        cursor = self.cursorForPosition(position.toPoint())
        block = cursor.block()
        if not block.isValid():
            return None
        highlighter = getattr(self, 'highlighter', None)
        markdown = highlighter is not None and highlighter.enabled
        if markdown and block.userState() == 1:
            return None
        offset = cursor.positionInBlock()
        if offset and self.cursorRect(cursor).left() > position.x():
            offset -= 1
        # QTextCursor offsets use UTF-16 units; Python strings use code points.
        text = block.text()
        offset = len(text.encode('utf-16-le')[:offset * 2].decode('utf-16-le', errors='ignore'))
        return web_link_at(text, offset, markdown)

    def eventFilter(self, watched, event):  # noqa: N802 (Qt API)
        if (watched is self.viewport()
                and event.type() in (QEvent.Type.Leave, QEvent.Type.Hide)):
            if self._hovered_link:
                QApplication.restoreOverrideCursor()
                self._hovered_link = False
            if self._hovered_code_panel is not None:
                self._hovered_code_panel = None
                self.viewport().update()
            self.viewport().unsetCursor()
            self.viewport().setToolTip("")
        return super().eventFilter(watched, event)

    def dismiss_cursor(self):
        """Leave the Markdown source line as well as dismissing the caret."""
        self._cursor_dismissed = True
        cursor = self.textCursor()
        if cursor.hasSelection():
            cursor.clearSelection()
            self.setTextCursor(cursor)
        highlighter = getattr(self, 'highlighter', None)
        if highlighter is not None:
            highlighter.update_active_block()
        self.clearFocus()
        self.viewport().update()

    def focusInEvent(self, event):  # noqa: N802 (Qt API)
        super().focusInEvent(event)
        # Inspecting a word must not reveal Markdown source at an old caret.
        # That can rewrap a paragraph anywhere above the word being inspected.
        if (event.reason() != Qt.FocusReason.PopupFocusReason
                and not QApplication.mouseButtons() & Qt.MouseButton.RightButton):
            self.resume_cursor()

    def resume_cursor(self):
        if self._cursor_dismissed:
            self._cursor_dismissed = False
            highlighter = getattr(self, 'highlighter', None)
            if highlighter is not None:
                highlighter.update_active_block()

    def mousePressEvent(self, event):  # noqa: N802 (Qt API)
        self.restore_layout_scroll()
        # Restoring the edit view can move a different line under the pointer
        # before Qt delivers the context menu event.
        self._context_press = None
        if event.button() == Qt.MouseButton.RightButton:
            point = event.position().toPoint()
            self._context_press = (point, self.cursorForPosition(point))
        self.restore_edit_view(finish=True)
        horizontal = self.horizontalScrollBar().value()
        self._copy_pressed_panel = None
        self._pressed_link = None
        if (event.button() == Qt.MouseButton.LeftButton
                and getattr(self, 'highlighter', None) is not None
                and self.highlighter.enabled):
            panel = self.code_panel_at(event.position())
            if panel and self.code_copy_rect(self.code_panel_rect(*panel)).contains(event.position()):
                self._hovered_code_panel = panel
                self._copy_pressed_panel = panel
                self.viewport().update()
                event.accept()
                return
        if (event.button() == Qt.MouseButton.LeftButton
                and event.modifiers() == Qt.KeyboardModifier.NoModifier):
            url = self.web_link_at_position(event.position())
            if url:
                self._pressed_link = (url, event.position())
        if event.button() == Qt.MouseButton.LeftButton:
            # Let cursorPositionChanged reveal the clicked block, rather than
            # revealing the old caret's block before Qt performs hit testing.
            self._cursor_dismissed = False
        super().mousePressEvent(event)
        if event.button() == Qt.MouseButton.LeftButton:
            self.update_active_highlighter()
        if event.button() == Qt.MouseButton.RightButton:
            self.horizontalScrollBar().setValue(horizontal)
        block = self.textCursor().block()
        if block.userState() in (2, 3, 4):
            self._table_edit_position = block.position()
            self.highlighter.rehighlightBlock(block)
            self.viewport().update()

    def mouseReleaseEvent(self, event):  # noqa: N802 (Qt API)
        panel = self._copy_pressed_panel
        self._copy_pressed_panel = None
        pressed_link = self._pressed_link
        self._pressed_link = None
        if panel is not None and event.button() == Qt.MouseButton.LeftButton:
            start, end = panel
            if self.code_copy_rect(self.code_panel_rect(start, end)).contains(event.position()):
                block = self.document().findBlock(start).next()
                lines = []
                while block.isValid() and block.position() <= end:
                    if block.position() == end and re.match(
                            r"^\s*(?:`{3,}|~{3,})", block.text()):
                        break
                    lines.append(block.text())
                    block = block.next()
                clipboard = QApplication.clipboard()
                copied = '\n'.join(lines)
                clipboard.setText(copied, QClipboard.Mode.Clipboard)
                if clipboard.supportsSelection():
                    clipboard.setText(copied, QClipboard.Mode.Selection)
                self.viewport().setToolTip("")
                QToolTip.showText(event.globalPosition().toPoint(), "Copied",
                                  self.viewport(), self.code_copy_rect(
                                      self.code_panel_rect(start, end)).toRect(), 1500)
            event.accept()
            return
        if (pressed_link is not None and event.button() == Qt.MouseButton.LeftButton
                and (event.position() - pressed_link[1]).manhattanLength()
                < QApplication.startDragDistance() and not self.textCursor().hasSelection()):
            QDesktopServices.openUrl(QUrl(pressed_link[0]))
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paint_code_panels(self, painter, dirty):
        highlighter = self.highlighter
        panel_color = QColor(highlighter.theme['md_code_background'])
        base_color = self.palette().color(QPalette.ColorRole.Base)
        icon_color = highlighter.theme['secondary']
        first = self.cursorForPosition(dirty.topLeft()).block().position()
        last = self.cursorForPosition(dirty.bottomRight()).block()
        limit = last.position() + last.length()
        for start, end in self.code_panels:
            if end < first or start > limit:
                continue
            panel = self.code_panel_rect(start, end)
            if not panel.intersects(QRectF(dirty)):
                continue
            inset = self.document().documentMargin()
            painter.fillRect(QRectF(panel.left(), panel.top(), inset, panel.height()), panel_color)
            painter.fillRect(QRectF(panel.right() - inset, panel.top(),
                                    inset, panel.height()), panel_color)
            block = self.document().findBlock(start)
            if panel.top() < dirty.top():
                visible = self.cursorForPosition(dirty.topLeft()).block()
                if visible.position() > block.position():
                    block = visible.previous()
            while block.isValid() and block.position() < end:
                next_block = block.next()
                cursor = QTextCursor(block)
                cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock)
                gap_top = self.cursorRect(cursor).bottom() + 1
                gap_bottom = self.cursorRect(QTextCursor(next_block)).top()
                if gap_top > dirty.bottom():
                    break
                if gap_bottom > gap_top:
                    painter.fillRect(QRectF(panel.left(), gap_top,
                                            panel.width(), gap_bottom - gap_top), panel_color)
                block = next_block
            corners = QPainterPath()
            corners.setFillRule(Qt.FillRule.OddEvenFill)
            corners.addRect(panel)
            corners.addRoundedRect(panel, 8, 8)
            painter.fillPath(corners, base_color)
            if (start, end) == self._hovered_code_panel:
                icon = self.code_copy_rect(panel)
                boxicon("copy", icon_color).render(
                    painter, QRectF(icon.left() + 3, icon.top() + 2, 24, 24))

    def set_max_page_width(self, pixels: int):
        self.max_page_width = pixels
        self.update_page_margins()

    def contextMenuEvent(self, event):  # noqa: N802
        self.restore_layout_scroll()
        press, self._context_press = self._context_press, None
        clicked = None
        if (event.reason() == QContextMenuEvent.Reason.Mouse and press is not None
                and (event.pos() - press[0]).manhattanLength() < QApplication.startDragDistance()):
            clicked = press[1]
        selection = QTextCursor(self.textCursor())
        alternative_action = None
        chosen = None
        # Popup focus/caret visibility handling can scroll to the editing caret,
        # which may be far from the word under the mouse. Keep the horizontal
        # viewport fixed for the whole popup, including its nested event loop.
        bar = self.horizontalScrollBar()
        horizontal = bar.value()

        def restore_horizontal(_):
            if bar.value() != horizontal:
                bar.setValue(horizontal)

        bar.valueChanged.connect(restore_horizontal)
        try:
            menu = (self.spelling.context_menu(event.pos(), clicked) if hasattr(self, 'spelling')
                    else self.createStandardContextMenu(event.pos()))
            if selection.selectedText().strip() and not self.isReadOnly():
                menu.addSeparator()
                alternative_action = menu.addAction('Alternative Sentences')
            try:
                chosen = menu.exec(event.globalPos())
            finally:
                menu.deleteLater()
        finally:
            bar.valueChanged.disconnect(restore_horizontal)
            bar.setValue(horizontal)
        if alternative_action is not None and chosen == alternative_action:
            self.alternativeSentencesRequested.emit(selection)

    def resizeEvent(self, event):  # noqa: N802
        # The ribbon and splitters can change width over multiple frames.
        # Capture the caret before QTextEdit rewraps the document each time.
        if (event.oldSize().isValid() and event.oldSize().width() != event.size().width()
                and not self._loading_document and not self._layout_batch_depth
                and self._edit_view_top is None
                and self.viewport().rect().intersects(self.cursorRect())):
            self.preserve_view_at(self.textCursor())
        super().resizeEvent(event)
        self.update_page_margins()
        self.update_scroll_range()
        self.schedule_code_panel_update()

    def update_page_margins(self):
        margins = self.viewportMargins()
        available = self.viewport().width() + margins.left() + margins.right()
        extra = max(0, available - 52 - self.max_page_width) if self.max_page_width else 0
        left, right = 26 + extra // 2, 26 + (extra + 1) // 2
        if margins.left() != left or margins.right() != right:
            self.setViewportMargins(left, 10, right, 10)

    def set_paragraph_spacing(self, pixels: int):
        self.paragraph_spacing = pixels
        self.document()._write_spacing = pixels
        cursor = self.textCursor()
        formatting_cursor = QTextCursor(self.document())
        formatting_cursor.select(QTextCursor.SelectionType.Document)
        block_format = QTextBlockFormat()
        block_format.setBottomMargin(pixels)
        was_modified = self.document().isModified()
        # Block formatting reports a contentsChange range too, but changes only
        # presentation. Keep source consumers (headings, spelling, find) idle.
        self._formatting_document = True
        try:
            formatting_cursor.mergeBlockFormat(block_format)
        finally:
            self._formatting_document = False
        self.document().setModified(was_modified)
        self.setTextCursor(cursor)
        self.schedule_code_panel_update(full=True)

    def canInsertFromMimeData(self, source):  # noqa: N802
        return source.hasUrls() or super().canInsertFromMimeData(source)

    def insertFromMimeData(self, source):  # noqa: N802
        if source.hasUrls():
            paths = [url.toLocalFile() for url in source.urls() if url.isLocalFile()]
            if paths:
                self.files_dropped.emit(paths)
                return
        super().insertFromMimeData(source)
        # Qt can give pasted blocks a fresh format instead of inheriting the
        # document's paragraph margin, especially at the end of the note.
        self.set_paragraph_spacing(self.paragraph_spacing)


class BoxIconButton(QToolButton):
    """Paint a bundled Boxicons SVG in the active theme color."""

    def __init__(self, icon_name, parent=None):
        super().__init__(parent)
        self.icon_name = icon_name

    def paintEvent(self, event):  # noqa: N802
        super().paintEvent(event)
        painter = QPainter(self)
        theme = self.window().theme
        color = (theme['disabled'] if not self.isEnabled() else
                 theme['window'] if self.objectName() == "closeControl" and self.underMouse() else
                 theme['text'])
        if self.icon_name in ("sidebar", "left-arrow-alt"):
            painter.translate(self.width(), 0)
            painter.scale(-1, 1)
        icon_name = "right-arrow-alt" if self.icon_name == "left-arrow-alt" else self.icon_name
        boxicon(icon_name, color).render(
            painter, QRectF((self.width() - 18) / 2, (self.height() - 18) / 2, 18, 18))


class DocumentTabBar(QTabBar):
    """Draw document tabs that flow into the surface below the title row."""

    def __init__(self, parent=None):
        super().__init__(parent)
        # Keep navigation below the title bar without increasing its height.
        navigation_parent = self.window().centralWidget()
        self.back_button = BoxIconButton("left-arrow-alt", navigation_parent)
        self.forward_button = BoxIconButton("right-arrow-alt", navigation_parent)
        for button, label, step in (
                (self.back_button, "Previous file in this tab", -1),
                (self.forward_button, "Next file in this tab", 1)):
            button.setObjectName("tabCloseButton")
            button.setFixedSize(26, 20)
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setAccessibleName(label)
            button.setToolTip(label)
            button.clicked.connect(lambda checked=False, delta=step: self.window().navigate_tab_history(delta))
            button.hide()

    def position_navigation(self):
        index = self.currentIndex()
        if index < 0:
            return
        rect = self.tabRect(index)
        parent = self.back_button.parentWidget()
        x = parent.mapFromGlobal(self.mapToGlobal(QPoint(rect.left() + 18, 0))).x()
        for button in (self.back_button, self.forward_button):
            button.move(x, 2)
            x += button.width()
            button.raise_()

    def tabInserted(self, index):  # noqa: N802
        super().tabInserted(index)
        button = BoxIconButton("x", self)
        button.setObjectName("tabCloseButton")
        button.setFixedSize(48, 22)
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        button.setAccessibleName("Close document")
        button.setToolTip("Close document")
        button.clicked.connect(lambda: self.close_button_clicked(button))
        self.setTabButton(index, QTabBar.ButtonPosition.RightSide, button)

    def close_button_clicked(self, button):
        for index in range(self.count()):
            if self.tabButton(index, QTabBar.ButtonPosition.RightSide) is button:
                self.tabCloseRequested.emit(index)
                return

    def paintEvent(self, event):  # noqa: N802
        self.position_navigation()
        theme = self.window().theme
        painter = QStylePainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), QColor(theme['toolbar']))
        baseline = self.height() - 0.5
        painter.setPen(QColor(theme['border']))
        painter.drawLine(QPoint(0, self.height() - 1),
                         QPoint(self.width(), self.height() - 1))

        # Quiet separators distinguish the inactive documents without boxes.
        selected = self.currentIndex()
        for index in range(self.count()):
            rect = self.tabRect(index)
            if index != selected and index + 1 != selected:
                painter.drawLine(QPoint(rect.right(), 10),
                                 QPoint(rect.right(), self.height() - 10))

        if selected >= 0:
            rect = self.tabRect(selected)
            radius = min(10.0, self.height() / 3)
            left, right = rect.left() + radius, rect.right() - radius
            top = 3.5
            # The lower corners turn outward, merging the tab into the page.
            outline = QPainterPath()
            outline.moveTo(left - radius, baseline)
            outline.quadTo(left, baseline, left, baseline - radius)
            outline.lineTo(left, top + radius)
            outline.quadTo(left, top, left + radius, top)
            outline.lineTo(right - radius, top)
            outline.quadTo(right, top, right, top + radius)
            outline.lineTo(right, baseline - radius)
            outline.quadTo(right, baseline, right + radius, baseline)
            surface = QPainterPath(outline)
            surface.lineTo(right + radius, self.height())
            surface.lineTo(left - radius, self.height())
            surface.closeSubpath()
            painter.fillPath(surface, QColor(theme['active_tab']))
            painter.drawPath(outline)

        # Keep Qt's text elision, close buttons, scrolling and hit testing.
        for index in range(self.count()):
            option = QStyleOptionTab()
            self.initStyleOption(option, index)
            option.palette.setColor(QPalette.ColorRole.WindowText,
                                    QColor(theme['text' if index == selected else 'secondary']))
            painter.drawControl(QStyle.ControlElement.CE_TabBarTabLabel, option)


class WindowMenuBar(QMenuBar):
    """Allow the empty part of the menu row to move or maximize the window."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._popup_close_hover = False
        QApplication.instance().installEventFilter(self)

    def update_close_hover(self, position=None):
        button = getattr(self.window(), "close_button", None)
        if button is None:
            return
        position = QCursor.pos() if position is None else position
        hovered = (button.isVisible() and button.isEnabled()
                   and button.rect().contains(button.mapFromGlobal(position)))
        self._popup_close_hover = hovered
        if button.underMouse() != hovered:
            # Use Qt's normal hover state so both the stylesheet background
            # and the SVG icon match the appearance without a popup grab.
            button.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, hovered)
            button.update()

    def eventFilter(self, watched, event):  # noqa: N802
        if (watched is getattr(self.window(), "left_panels", None)
                and event.type() in (QEvent.Type.Move, QEvent.Type.Resize,
                                     QEvent.Type.Show, QEvent.Type.Hide)):
            self.position_title()
        if event.type() == QEvent.Type.MouseMove:
            popup = QApplication.activePopupWidget()
            # Keep tracking until the pointer leaves, even if the menu has
            # closed: Qt may not send Leave for a hover we forwarded.
            if (self._popup_close_hover
                    or isinstance(popup, QMenu) and popup in self.findChildren(QMenu)):
                self.update_close_hover(event.globalPosition().toPoint())
        elif (event.type() in (QEvent.Type.Show, QEvent.Type.Hide)
              and isinstance(watched, QMenu) and watched in self.findChildren(QMenu)):
            QTimer.singleShot(0, self.update_close_hover)
        if (event.type() == QEvent.Type.MouseButtonPress
                and event.button() == Qt.MouseButton.LeftButton):
            popup = QApplication.activePopupWidget()
            close_button = getattr(self.window(), "close_button", None)
            if (isinstance(popup, QMenu) and popup in self.findChildren(QMenu)
                    and close_button is not None and close_button.isVisible()
                    and close_button.isEnabled()
                    and close_button.rect().contains(close_button.mapFromGlobal(
                        event.globalPosition().toPoint()))):
                # A popup grabs clicks outside its bounds, including the
                # frameless window's close control. Dismiss the entire menu
                # chain before invoking the usual close/unsaved-changes flow.
                while isinstance(popup, QMenu):
                    parent = popup.parentWidget()
                    popup.close()
                    popup = parent
                QTimer.singleShot(0, close_button.click)
                return True
        return super().eventFilter(watched, event)

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        self.position_title()

    def position_title(self):
        if not hasattr(self, "title_label"):
            return
        menus_end = self.actionGeometry(self.actions()[-1]).right() + 10
        tabs_start = menus_end
        left_panel = getattr(self.window(), "left_panels", None)
        if left_panel is not None and left_panel.isVisible():
            panel_end = self.mapFromGlobal(left_panel.mapToGlobal(QPoint(left_panel.width(), 0))).x()
            tabs_start = max(menus_end, panel_end)
        controls = self.cornerWidget(Qt.Corner.TopRightCorner)
        controls_start = self.width() - controls.width() - 12 if controls else self.width() - 12
        # Leave an empty grip beside the tabs for moving the frameless window.
        self.title_label.setGeometry(tabs_start, 3, max(0, controls_start - tabs_start - 40),
                                     self.height() - 3)

    def mousePressEvent(self, event):  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self.actionAt(event.pos()) is None:
            if self.window().windowHandle().startSystemMove():
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self.actionAt(event.pos()) is None:
            self.window().toggle_maximize()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


class DocumentPathPopup(QFrame):
    """An interactive hover card that leaves the editor's focus alone."""

    def __init__(self, owner, title_label):
        super().__init__(owner, Qt.WindowType.ToolTip)
        self.owner = owner
        self.title_label = title_label
        self.hovered_tab = None
        self.path = None
        self.setObjectName("documentPathPopup")
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(6)
        self.path_label = QLabel(self)
        self.path_label.setTextFormat(Qt.TextFormat.PlainText)
        self.path_label.setWordWrap(True)
        layout.addWidget(self.path_label, 1)
        self.copy_button = BoxIconButton("copy", self)
        self.folder_button = BoxIconButton("folder-open", self)
        for button, label in ((self.copy_button, "Copy file path"),
                              (self.folder_button, "Open containing folder")):
            button.setFixedSize(30, 30)
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setToolTip(label)
            button.setAccessibleName(label)
            layout.addWidget(button)
        self.copy_button.clicked.connect(self.copy_path)
        self.folder_button.clicked.connect(self.open_folder)
        self.show_timer = QTimer(self)
        self.show_timer.setSingleShot(True)
        self.show_timer.setInterval(350)
        self.show_timer.timeout.connect(self.show_for_title)
        self.hide_timer = QTimer(self)
        self.hide_timer.setSingleShot(True)
        self.hide_timer.setInterval(250)
        self.hide_timer.timeout.connect(self.hide_if_outside)
        title_label.setMouseTracking(True)
        title_label.installEventFilter(self)

    @property
    def theme(self):
        return self.owner.theme

    def set_path(self, path):
        self.path = path
        self.path_label.setText(str(path) if path else "Not saved yet")
        self.copy_button.setEnabled(path is not None)
        self.folder_button.setEnabled(path is not None)
        if self.isVisible():
            self.show_for_title()

    def refresh_path(self):
        index = self.hovered_tab
        if index is None:
            index = self.owner._active_tab
        path = (self.owner._tabs[index].get('path')
                if 0 <= index < len(self.owner._tabs) else None)
        self.set_path(path)

    def hover_tab(self, position):
        index = self.title_label.tabAt(position)
        if index < 0:
            self.show_timer.stop()
            self.hide_timer.start()
            return
        self.hide_timer.stop()
        if index != self.hovered_tab:
            self.hovered_tab = index
            self.refresh_path()
            if not self.isVisible():
                self.show_timer.start()
        elif not self.isVisible() and not self.show_timer.isActive():
            self.show_timer.start()

    def copy_path(self):
        if self.path is not None:
            QApplication.clipboard().setText(str(self.path))

    def open_folder(self):
        if self.path is not None:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.path.parent)))
            self.dismiss()

    def show_for_title(self):
        if not self.title_label.isVisible() or not self.owner.isActiveWindow():
            return
        index = self.hovered_tab
        if index is None:
            index = self.owner._active_tab
        if not 0 <= index < self.title_label.count():
            return
        tab_rect = self.title_label.tabRect(index)
        area = self.title_label.screen().availableGeometry()
        text_width = self.path_label.fontMetrics().horizontalAdvance(self.path_label.text())
        self.setFixedWidth(min(560, max(260, text_width + 104), area.width()))
        self.adjustSize()
        anchor = self.title_label.mapToGlobal(tab_rect.bottomLeft())
        x = max(area.left(), min(anchor.x(),
                                 area.right() - self.width() + 1))
        y = min(anchor.y() + 1, area.bottom() - self.height() + 1)
        self.move(x, max(area.top(), y))
        self.show()

    def dismiss(self):
        self.show_timer.stop()
        self.hide_timer.stop()
        self.hide()
        self.hovered_tab = None

    def hide_if_outside(self):
        cursor = QCursor.pos()
        over_tab = (self.hovered_tab is not None
                    and self.title_label.tabAt(self.title_label.mapFromGlobal(cursor))
                    == self.hovered_tab)
        if not self.rect().contains(self.mapFromGlobal(cursor)) and not over_tab:
            self.dismiss()

    def enterEvent(self, event):  # noqa: N802
        self.hide_timer.stop()
        super().enterEvent(event)

    def leaveEvent(self, event):  # noqa: N802
        self.hide_timer.start()
        super().leaveEvent(event)

    def eventFilter(self, watched, event):  # noqa: N802
        if event.type() in (QEvent.Type.Enter, QEvent.Type.MouseMove):
            position = (event.position().toPoint() if event.type() == QEvent.Type.MouseMove
                        else self.title_label.mapFromGlobal(QCursor.pos()))
            self.hover_tab(position)
        elif event.type() == QEvent.Type.Leave:
            self.show_timer.stop()
            self.hide_timer.start()
        elif event.type() == QEvent.Type.ToolTip:
            return True
        elif event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.Hide):
            self.dismiss()
        return super().eventFilter(watched, event)


class HeadingList(QListWidget):
    sectionDropped = Signal(int, int)

    def __init__(self):
        super().__init__()
        self._dragged_heading = QPersistentModelIndex()
        self.setDragDropMode(self.DragDropMode.InternalMove)
        self.setDragDropOverwriteMode(False)
        self.setDropIndicatorShown(True)

    def mimeTypes(self):  # noqa: N802 (Qt API)
        return ["application/x-write-heading"]

    def startDrag(self, _supported_actions):  # noqa: N802 (Qt API)
        index = self.currentIndex()
        if not index.isValid():
            return
        # Keep the list derived from the document. Qt's default drag can
        # remove the source row after the drop handler has updated the list.
        self._dragged_heading = QPersistentModelIndex(index)
        mime = QMimeData()
        mime.setData(self.mimeTypes()[0], QByteArray())
        drag = QDrag(self)
        drag.setMimeData(mime)
        preview = self.viewport().grab(self.visualRect(index))
        drag.setPixmap(preview)
        drag.setHotSpot(QPoint(preview.width() // 2, preview.height() // 2))
        try:
            drag.exec(Qt.DropAction.MoveAction)
        finally:
            self._dragged_heading = QPersistentModelIndex()

    def dropEvent(self, event):  # noqa: N802 (Qt API)
        if event.source() is not self or not self._dragged_heading.isValid():
            event.ignore()
            return
        target = self.indexAt(event.position().toPoint())
        destination = self.count()
        if target.isValid():
            destination = target.row()
            if self.dropIndicatorPosition() == self.DropIndicatorPosition.BelowItem:
                destination += 1
        event.acceptProposedAction()
        self.sectionDropped.emit(self._dragged_heading.row(), destination)


class MainWindow(QMainWindow):
    @property
    def highlighter(self):
        return self.editor.highlighter

    @highlighter.setter
    def highlighter(self, value):
        self.editor.highlighter = value

    @property
    def scratchpad_highlighter(self):
        return self.scratchpad_editor.highlighter

    @scratchpad_highlighter.setter
    def scratchpad_highlighter(self, value):
        self.scratchpad_editor.highlighter = value

    def __init__(self, initial_file: Path | None = None):
        super().__init__()
        self.setWindowFlags(Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint)
        menu_bar = WindowMenuBar(self)
        menu_bar.setNativeMenuBar(False)
        self.setMenuBar(menu_bar)
        self.settings = ProjectSettings(QSettings("Write", "Write"), initial_file)
        app = QApplication.instance()
        if not hasattr(app, 'write_system_palette'):
            app.write_system_palette = QPalette(app.palette())
            app.setStyle('Fusion')
        self.theme_id = saved_theme_id(self.settings)
        self.theme = resolve_theme(self.theme_id, app.write_system_palette)
        self.font_size = max(MIN_FONT_SIZE, min(MAX_FONT_SIZE,
            self.settings.value("font_size", DEFAULT_FONT_SIZE, type=int)))
        self.project_tree_font_size = max(MIN_FONT_SIZE, min(MAX_FONT_SIZE,
            self.settings.value("project_tree_font_size", self.font().pointSize(), type=int)))
        self.paragraph_spacing = max(0, min(48, self.settings.value("paragraph_spacing", 14, type=int)))
        self.max_page_width = max(0, min(10000, self.settings.value("max_page_width", 950, type=int)))
        self.ribbon_auto_hide = self.settings.value("ribbon_auto_hide", False, type=bool)
        self._tabs = []
        self._recent_sessions = OrderedDict()
        self._active_tab = -1
        self.current_file: Path | None = None
        self.newline = "\n"
        self.has_bom = False
        self.loading = False
        self._autosave_timer = QTimer(self)
        self._autosave_timer.setSingleShot(True)
        self._autosave_timer.timeout.connect(self.autosave_document)
        self._load_details_pending = False
        self._heading_rows = None
        self._load_details_timer = QTimer(self)
        self._load_details_timer.setSingleShot(True)
        self._load_details_timer.timeout.connect(self.finish_load_details)
        self._find_scan_timer = QTimer(self)
        self._find_scan_timer.setSingleShot(True)
        self._find_scan_timer.timeout.connect(self.continue_find_scan)
        self._find_scan = None
        self._find_document = None
        self._visible_find_document = QTextDocument(self)
        self.setWindowTitle(APP_NAME)
        self.resize(1120, 760)
        self.setMinimumSize(640, 440)

        root = QWidget()
        root_layout = QVBoxLayout(root)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)
        self.setCentralWidget(root)

        self.editor = NoteEditor()
        self.editor.firstLoadPainted.connect(self.schedule_load_details)
        self.editor.viewportChanged.connect(self.refresh_visible_find)
        self._scratch_raw = ''
        self._project_color_raw = ''
        self._scratch_original = ''
        self._scratch_anchor = None
        self._saved_text = self.editor.toPlainText()
        self.editor.setObjectName("editor")
        self.editor.setFont(QFont("Noto Sans", self.font_size))
        self.editor.setTabStopDistance(self.editor.fontMetrics().horizontalAdvance(" ") * 4)
        self.editor.set_paragraph_spacing(self.paragraph_spacing)
        self.editor.set_max_page_width(self.max_page_width)
        self.content_splitter = QSplitter(Qt.Orientation.Horizontal)
        self.content_splitter.setObjectName("contentSplitter")
        self.content_splitter.setHandleWidth(6)
        self.content_splitter.setChildrenCollapsible(False)
        self.editor.setMinimumWidth(280)
        self.document_area = QWidget()
        document_layout = QVBoxLayout(self.document_area)
        document_layout.setContentsMargins(0, 0, 0, 0)
        document_layout.setSpacing(0)
        document_layout.addWidget(self.editor, 1)
        self.content_splitter.addWidget(self.document_area)
        self.heading_panel = QWidget()
        self.heading_panel.setObjectName("headingPanel")
        self.heading_panel.setMinimumWidth(1)
        panel_layout = QVBoxLayout(self.heading_panel)
        panel_layout.setContentsMargins(12, 16, 12, 12)
        self.heading_list = HeadingList()
        self.heading_list.setObjectName("headingList")
        self.heading_list.setAccessibleName("Document headings")
        self.heading_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.heading_list.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.heading_list.itemClicked.connect(self.go_to_heading)
        self.heading_list.itemActivated.connect(self.go_to_heading)
        self.heading_list.sectionDropped.connect(self.move_heading_section)
        panel_layout.addWidget(self.heading_list)
        self.content_splitter.addWidget(self.heading_panel)
        self.content_splitter.setStretchFactor(0, 1)
        self.content_splitter.setStretchFactor(1, 0)
        self.content_splitter.resize(self.width(), self.height())
        self.heading_panel_expanded_width = max(140, self.settings.value("heading_panel_width", 240, type=int))
        self.heading_panel_state = self.settings.value("heading_panel_state", "narrow")
        if self.heading_panel_state not in ("narrow", "full", "closed"):
            self.heading_panel_state = "narrow"
        self.heading_panel_auto_hide = self.settings.value("heading_panel_auto_hide", False, type=bool)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, self.heading_panel_auto_hide or self.ribbon_auto_hide)
        self._resizing_heading_panel = False
        self._heading_panel_target_visible = False
        self.heading_panel_animation = QVariantAnimation(self)
        self.heading_panel_animation.setDuration(PANEL_SLIDE_DURATION_MS)
        self.heading_panel_animation.setEasingCurve(QEasingCurve.Type.InOutCubic)
        self.heading_panel_animation.valueChanged.connect(self.animate_heading_panel_width)
        self.heading_panel_animation.finished.connect(self.finish_heading_panel_transition)
        self.heading_panel_hide_timer = QTimer(self)
        self.heading_panel_hide_timer.setSingleShot(True)
        self.heading_panel_hide_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.heading_panel_hide_timer.setInterval(AUTO_HIDE_DELAY_MS)
        self.heading_panel_hide_timer.timeout.connect(self.hide_heading_panel_after_delay)
        self.content_splitter.setSizes([self.width() - self.heading_panel_expanded_width - 6,
                                        self.heading_panel_expanded_width])
        self.content_splitter.handle(1).setToolTip("Drag to resize the headings panel")
        self.content_splitter.handle(1).setEnabled(self.heading_panel_state == "full")
        self.content_row = QWidget()
        self.content_layout = QHBoxLayout(self.content_row)
        self.content_layout.setContentsMargins(0, 0, 0, 0)
        self.content_layout.setSpacing(0)
        self.scratchpad_panel = QWidget()
        self.scratchpad_panel.setObjectName("scratchpadPanel")
        self.scratchpad_panel.setMinimumWidth(180)
        scratch_layout = QVBoxLayout(self.scratchpad_panel)
        scratch_layout.setContentsMargins(10, 12, 10, 10)
        scratch_layout.addWidget(QLabel("Scatchpad"))
        self.scratchpad_editor = NoteEditor()
        self.scratchpad_editor.setObjectName("scratchpadEditor")
        self.scratchpad_editor.setAccessibleName("Scatchpad")
        self.scratchpad_editor.setPlaceholderText("Write scratch notes…")
        self.scratchpad_editor.setFont(QFont("Noto Sans", self.font_size))
        self.scratchpad_editor.setViewportMargins(0, 0, 0, 0)
        self.scratchpad_editor.document().setDocumentMargin(8)
        self.scratchpad_highlighter = MarkdownHighlighter(
            self.scratchpad_editor.document(), self.theme, self.scratchpad_editor)
        self.scratchpad_editor.sourceChanged.connect(self.on_scratchpad_changed)
        scratch_layout.addWidget(self.scratchpad_editor)
        self.left_panels = QStackedWidget()
        self.left_panels.setObjectName("leftPanels")
        self.left_panels.setMinimumWidth(180)
        self.left_panels.addWidget(self.scratchpad_panel)
        self.project_tree_path = Path(self.settings.value("project_tree_path", type=str))
        self.setup_project_tree()
        self.left_panels.addWidget(self.project_panel)
        self.project_search = ProjectSearchPanel(
            self.project_tree_path, self.project_search_snapshots)
        self.project_search.match_requested.connect(self.open_project_match)
        self.left_panels.addWidget(self.project_search)
        self.reference_tools = ReferenceTools(self.settings, self)
        self.reference_panels = self.reference_tools.panels
        for name, panel in self.reference_panels.items():
            self.setup_reference_header(name, panel)
            self.left_panels.addWidget(panel)
        self.ai_panel = AIPanel(self, BoxIconButton)
        self.editor.alternativeSentencesRequested.connect(self.show_alternative_sentences)
        self.left_panels.addWidget(self.ai_panel)
        self.workspace_splitter = QSplitter(Qt.Orientation.Horizontal)
        self.workspace_splitter.setChildrenCollapsible(False)
        self.workspace_splitter.addWidget(self.left_panels)
        self.workspace_splitter.addWidget(self.content_splitter)
        self.workspace_splitter.setStretchFactor(0, 0)
        self.workspace_splitter.setStretchFactor(1, 1)
        self.workspace_splitter.setSizes([280, 840])
        self.left_panels.hide()
        self.content_layout.addWidget(self.workspace_splitter, 1)
        root_layout.addWidget(self.content_row, 1)
        self.heading_panel.hide()
        self.content_splitter.splitterMoved.connect(self.remember_heading_panel_width)
        self.headings = []
        self._heading_blocks = []
        self._heading_edit = None
        self._heading_cache_valid = False
        self._heading_mode = None

        self.find_footer = QWidget()
        self.find_footer.setObjectName("findFooter")
        find_layout = QHBoxLayout(self.find_footer)
        find_layout.setContentsMargins(18, 7, 18, 7)
        find_layout.setSpacing(8)
        self.find_input = QLineEdit()
        self.find_input.setPlaceholderText("Search text")
        self.find_input.setAccessibleName("Find text")
        self.find_input.setClearButtonEnabled(True)
        self.find_input.setMaximumWidth(360)
        self.find_input.textChanged.connect(self.update_find_matches)
        self.find_input.returnPressed.connect(lambda: self.move_find_match(1))
        self.find_input.installEventFilter(self)
        find_layout.addWidget(self.find_input, 1)
        self.find_match_case = QToolButton()
        self.find_match_case.setText("Aa")
        self.find_match_case.setCheckable(True)
        self.find_match_case.setToolTip("Match case")
        self.find_match_case.setAccessibleName("Match case")
        self.find_match_case.toggled.connect(self.update_find_matches)
        find_layout.addWidget(self.find_match_case)
        self.find_whole_word = QToolButton()
        self.find_whole_word.setText("|ab|")
        self.find_whole_word.setCheckable(True)
        self.find_whole_word.setToolTip("Match whole word")
        self.find_whole_word.setAccessibleName("Match whole word")
        self.find_whole_word.toggled.connect(self.update_find_matches)
        find_layout.addWidget(self.find_whole_word)
        self.find_count = QLabel("0 matches")
        self.find_count.setObjectName("findCount")
        find_layout.addWidget(self.find_count)
        self.find_previous = BoxIconButton("up-arrow-alt")
        self.find_previous.setToolTip("Previous match")
        self.find_previous.setAccessibleName("Previous match")
        self.find_previous.clicked.connect(lambda: self.move_find_match(-1))
        find_layout.addWidget(self.find_previous)
        self.find_next = BoxIconButton("down-arrow-alt")
        self.find_next.setToolTip("Next match")
        self.find_next.setAccessibleName("Next match")
        self.find_next.clicked.connect(lambda: self.move_find_match(1))
        find_layout.addWidget(self.find_next)
        close_find = BoxIconButton("x")
        close_find.setToolTip("Close Find")
        close_find.setAccessibleName("Close Find")
        close_find.clicked.connect(self.close_find)
        find_layout.addWidget(close_find)
        document_layout.addWidget(self.find_footer)
        self.find_footer.hide()

        self.replace_footer = QWidget()
        self.replace_footer.setObjectName("replaceFooter")
        replace_layout = QHBoxLayout(self.replace_footer)
        replace_layout.setContentsMargins(10, 7, 10, 7)
        replace_layout.setSpacing(4)
        self.replace_search_input = QLineEdit()
        self.replace_search_input.setPlaceholderText("Search text")
        self.replace_search_input.setAccessibleName("Replace search text")
        self.replace_search_input.setClearButtonEnabled(True)
        self.replace_search_input.setMaximumWidth(360)
        self.replace_search_input.setMinimumWidth(80)
        self.replace_search_input.textChanged.connect(self.update_find_matches)
        self.replace_search_input.returnPressed.connect(lambda: self.move_find_match(1))
        self.replace_search_input.installEventFilter(self)
        replace_layout.addWidget(self.replace_search_input, 1)
        self.replace_match_case = QToolButton()
        self.replace_match_case.setText("Aa")
        self.replace_match_case.setCheckable(True)
        self.replace_match_case.setToolTip("Match case")
        self.replace_match_case.setAccessibleName("Replace match case")
        self.replace_match_case.toggled.connect(self.update_find_matches)
        replace_layout.addWidget(self.replace_match_case)
        self.replace_whole_word = QToolButton()
        self.replace_whole_word.setText("|ab|")
        self.replace_whole_word.setCheckable(True)
        self.replace_whole_word.setToolTip("Match whole word")
        self.replace_whole_word.setAccessibleName("Replace match whole word")
        self.replace_whole_word.toggled.connect(self.update_find_matches)
        replace_layout.addWidget(self.replace_whole_word)
        self.replace_count = QLabel("0 matches")
        self.replace_count.setObjectName("replaceCount")
        replace_layout.addWidget(self.replace_count)
        self.replace_previous = BoxIconButton("up-arrow-alt")
        self.replace_previous.setToolTip("Previous match")
        self.replace_previous.setAccessibleName("Previous match")
        self.replace_previous.clicked.connect(lambda: self.move_find_match(-1))
        replace_layout.addWidget(self.replace_previous)
        self.replace_next = BoxIconButton("down-arrow-alt")
        self.replace_next.setToolTip("Next match")
        self.replace_next.setAccessibleName("Next match")
        self.replace_next.clicked.connect(lambda: self.move_find_match(1))
        replace_layout.addWidget(self.replace_next)
        self.replace_input = QLineEdit()
        self.replace_input.setPlaceholderText("Replacement text")
        self.replace_input.setAccessibleName("Replacement text")
        self.replace_input.setClearButtonEnabled(True)
        self.replace_input.setMaximumWidth(360)
        self.replace_input.setMinimumWidth(80)
        self.replace_input.installEventFilter(self)
        replace_layout.addWidget(self.replace_input, 1)
        self.replace_next_button = BoxIconButton("right-arrow-alt")
        self.replace_next_button.setToolTip("Replace current match")
        self.replace_next_button.setAccessibleName("Replace current match")
        self.replace_next_button.clicked.connect(self.replace_current_match)
        replace_layout.addWidget(self.replace_next_button)
        self.replace_all_button = BoxIconButton("chevrons-right")
        self.replace_all_button.setToolTip("Replace all matches")
        self.replace_all_button.setAccessibleName("Replace all matches")
        self.replace_all_button.clicked.connect(self.replace_all_matches)
        replace_layout.addWidget(self.replace_all_button)
        close_replace = BoxIconButton("x")
        close_replace.setToolTip("Close Replace")
        close_replace.setAccessibleName("Close Replace")
        close_replace.clicked.connect(self.close_replace)
        replace_layout.addWidget(close_replace)
        document_layout.addWidget(self.replace_footer)
        self.replace_footer.hide()
        self.find_matches = []
        self.find_index = -1

        self.kokoro_footer = KokoroFooter(self)
        document_layout.addWidget(self.kokoro_footer)

        status = QWidget()
        status.setObjectName("status")
        status_layout = QHBoxLayout(status)
        status_layout.setContentsMargins(18, 6, 18, 6)
        self.tts_minutes_label = QLabel("TTS Minutes: 0.0")
        self.tts_minutes_label.setToolTip(
            "Estimated audio duration at 150 words per minute (ElevenLabs average).")
        self.count_label = QLabel("0 words")
        status_layout.addStretch(1)
        status_layout.addWidget(self.tts_minutes_label)
        status_layout.addSpacing(16)
        status_layout.addWidget(self.count_label)
        root_layout.addWidget(status)

        self.highlighter = MarkdownHighlighter(self.editor.document(), self.theme, self.editor)
        self.editor.spelling = Spelling(self.editor, self.settings, self.highlighter)
        self.apply_theme()
        self.setup_actions()
        self.setup_ribbon()
        QApplication.instance().installEventFilter(self)
        self.editor.sourceEdited.connect(self.note_heading_edit)
        self.editor.documentAboutToChange.connect(self.reset_heading_cache)
        self.editor.sourceChanged.connect(self.on_text_changed)
        self.editor.cursorPositionChanged.connect(self.update_find_position)
        self.editor.modificationChanged.connect(self.update_title)
        self.editor.files_dropped.connect(self.open_dropped)
        self.editor.document().setModified(False)
        self.editor.document().clearUndoRedoStacks()
        self._saved_text = self.editor.toPlainText()
        self.add_document_tab()
        if initial_file is not None:
            self.open_file(initial_file)
        else:
            last_file = self.settings.value("last_open_file", "", type=str)
            if last_file and Path(last_file).is_file():
                self.open_file(Path(last_file))
        self.editor.setFocus()
        normal = self.settings.value("window_normal_geometry", QRect(), type=QRect)
        # Qt's restoreGeometry reserves title-bar space even for our frameless
        # window. Keep the exact rectangle when it fits an available screen.
        if normal.isValid() and any(screen.availableGeometry().contains(normal)
                                    for screen in app.screens()):
            self.setGeometry(normal)
            if self.settings.value("window_maximized", False, type=bool):
                self.setWindowState(Qt.WindowState.WindowMaximized)
        else:
            # Retain Qt's screen-change handling and support older settings.
            geometry = self.settings.value("window_geometry", QByteArray(), type=QByteArray)
            if not geometry.isEmpty():
                self.restoreGeometry(geometry)

    def showEvent(self, event):  # noqa: N802 (Qt API)
        super().showEvent(event)
        if self.heading_panel.isVisible():
            self.update_heading_panel_display()

    def apply_theme(self):
        app = QApplication.instance()
        self.theme = resolve_theme(self.theme_id, app.write_system_palette)
        # Rehighlighting changes layout formats only, preserving undo and source.
        vertical = self.editor.verticalScrollBar().value()
        horizontal = self.editor.horizontalScrollBar().value()
        modified = self.editor.document().isModified()
        was_loading = self.loading
        self.loading = True
        try:
            apply_window_theme(self, app, self.theme)
            if hasattr(self, "file_menu"):
                self.update_file_menu_icon()
            # Qt can reset the editor's widget font when the stylesheet changes.
            font = self.editor.font()
            font.setPointSize(self.font_size)
            self.editor.setFont(font)
            self.editor.setTabStopDistance(self.editor.fontMetrics().horizontalAdvance(" ") * 4)
            self.highlighter.update_colors(self.theme)
            self.scratchpad_editor.setFont(font)
            self.apply_project_tree_font_size()
            self.scratchpad_highlighter.update_colors(self.theme)
            self.editor.spelling.color = QColor(self.theme['error'])
            self.editor.spelling.refresh()
            self.refresh_find_selections()
            self.editor.document().setModified(modified)
        finally:
            self.loading = was_loading
        self.editor.verticalScrollBar().setValue(vertical)
        self.editor.horizontalScrollBar().setValue(horizontal)

    def set_theme(self, identifier):
        if identifier not in THEMES and identifier != 'system':
            return
        self.theme_id = identifier
        self.apply_theme()
        self.settings.setValue('theme', identifier)
        self.settings.sync()

    def create_theme_panel(self):
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(12)
        label = QLabel('Theme')
        font = label.font()
        font.setBold(True)
        label.setFont(font)
        layout.addWidget(label)
        group = QButtonGroup(panel)
        for theme in (*THEMES.values(), resolve_theme('system', QApplication.instance().write_system_palette)):
            choice = QRadioButton(theme.name)
            choice.setObjectName(theme.id)
            choice.setAccessibleDescription(theme.description)
            choice.setChecked(self.theme_id == theme.id)
            group.addButton(choice)
            choice.toggled.connect(lambda checked, identifier=theme.id: self.set_theme(identifier) if checked else None)
            layout.addWidget(choice)
            preview = QLabel("<b># A quiet place to write</b><br>The next chapter begins here…")
            preview.setAccessibleName(theme.name + ' color preview')
            preview.setStyleSheet(f"background: {theme['editor']}; color: {theme['text']}; "
                                 f"border-left: 3px solid {theme['accent']}; padding: 10px;")
            layout.addWidget(preview)
            description = QLabel(theme.description)
            layout.addWidget(description)
        hint = QLabel('Changes apply immediately and are saved automatically.')
        hint.setWordWrap(True)
        layout.addWidget(hint)
        layout.addStretch(1)
        return panel

    def create_appearance_dialog(self):
        dialog = QDialog(self)
        dialog.setWindowTitle('Themes')
        dialog.setMinimumWidth(440)
        layout = QVBoxLayout(dialog)
        layout.addWidget(self.create_theme_panel())
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, parent=dialog)
        buttons.rejected.connect(dialog.close)
        layout.addWidget(buttons)
        return dialog

    def show_appearance(self):
        dialog = self.create_appearance_dialog()
        dialog.exec()
        dialog.deleteLater()

    def update_file_menu_icon(self):
        ratio = self.devicePixelRatioF()
        pixmap = QPixmap(round(18 * ratio), round(18 * ratio))
        pixmap.setDevicePixelRatio(ratio)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        boxicon("menu", self.theme['text']).render(painter, QRectF(0, 0, 18, 18))
        painter.end()
        self.file_menu.setIcon(QIcon(pixmap))

    def setup_actions(self):
        self.file_menu = QMenu("File", self.menuBar())
        self.file_menu.setAccessibleName("Menu")
        self.file_menu.menuAction().setToolTip("Menu")
        self.update_file_menu_icon()
        self.menuBar().addMenu(self.file_menu)
        menu = self.file_menu
        actions = [
            ("New", QKeySequence.StandardKey.New, self.new_file),
            ("Open…", QKeySequence.StandardKey.Open, self.choose_file),
            ("Save", QKeySequence.StandardKey.Save, self.save_file),
            ("Save as…", QKeySequence.StandardKey.SaveAs, self.save_as),
            ("Close Tab", QKeySequence.StandardKey.Close, self.close_tab),
        ]
        for label, shortcut, callback in actions:
            action = QAction(label, self)
            if shortcut is not None:
                action.setShortcut(shortcut)
            action.triggered.connect(callback)
            menu.addAction(action)
            self.addAction(action)
            if shortcut == QKeySequence.StandardKey.Open:
                self.recent_menu = QMenu("Open Recent", menu)
                menu.addMenu(self.recent_menu)
                self.recent_menu.aboutToShow.connect(self.update_recent_menu)
                self.update_recent_menu()
        for shortcut, step in (("Ctrl+Tab", 1), ("Ctrl+Shift+Tab", -1)):
            action = QAction(self)
            action.setShortcut(QKeySequence(shortcut))
            action.triggered.connect(lambda checked=False, step=step:
                                    self.activate_tab((self._active_tab + step) % len(self._tabs)))
            self.addAction(action)
        self.tools_menu = QMenu("Tools", self)
        find_action = QAction("Find", self)
        find_action.setShortcut(QKeySequence.StandardKey.Find)
        find_action.triggered.connect(self.open_find)
        self.tools_menu.addAction(find_action)
        self.addAction(find_action)
        replace_action = QAction("Replace", self)
        replace_action.setShortcut(QKeySequence("Ctrl+R"))
        replace_action.triggered.connect(self.open_replace)
        self.tools_menu.addAction(replace_action)
        self.addAction(replace_action)
        template_action = QAction("Insert Template", self)
        template_action.triggered.connect(self.insert_template)
        self.tools_menu.addAction(template_action)
        self.addAction(template_action)
        dictionary_action = QAction("Look Up Hovered Word", self)
        dictionary_action.setShortcut(QKeySequence("Ctrl+L"))
        dictionary_action.triggered.connect(self.lookup_hovered_word)
        self.addAction(dictionary_action)
        self.tools_menu.addSeparator()
        cleanup_action = QAction("Remove Extra Spaces and ↵", self)
        cleanup_action.setShortcut(QKeySequence("Ctrl+\\"))
        cleanup_action.triggered.connect(self.remove_extra_spaces_and_newlines)
        self.tools_menu.addAction(cleanup_action)
        self.addAction(cleanup_action)
        remove_lists_action = QAction("Remove Bullets and Numbering", self)
        remove_lists_action.setShortcut(QKeySequence("Ctrl+/"))
        remove_lists_action.triggered.connect(self.remove_bullets_and_numbering)
        self.tools_menu.addAction(remove_lists_action)
        self.addAction(remove_lists_action)
        self.tools_menu.addSeparator()
        self.reload_action = QAction("Reload Document", self)
        self.reload_action.triggered.connect(self.reload_document)
        self.reload_action.setEnabled(self.current_file is not None)
        self.tools_menu.addAction(self.reload_action)
        self.addAction(self.reload_action)
        menu.addSeparator()
        quit_action = QAction("Quit", self)
        quit_action.setShortcut(QKeySequence.StandardKey.Quit)
        quit_action.triggered.connect(self.close)
        menu.addAction(quit_action)
        self.addAction(quit_action)
        self.settings_menu = QMenu("Settings", self.menuBar())
        settings_menu = self.settings_menu
        settings_menu.addAction("Themes…", self.show_appearance)
        settings_menu.addAction("Updates…", self.show_updates)
        settings_menu.addAction("Reference API key files…", self.reference_tools.show_settings)
        self.spell_check_action = QAction("Spell check (English)", self)
        self.spell_check_action.setCheckable(True)
        self.spell_check_action.setChecked(self.editor.spelling.enabled)
        self.spell_check_action.toggled.connect(self.editor.spelling.set_enabled)
        settings_menu.addAction(self.spell_check_action)
        settings_menu.addSeparator()
        font_action = QAction("Font size…", self)
        font_action.triggered.connect(self.show_font_size)
        settings_menu.addAction(font_action)
        for label, shortcuts, delta in (
            ("Increase font size", ["Ctrl++", "Ctrl+=", "Ctrl+Shift++"], 1),
            ("Decrease font size", ["Ctrl+-"], -1),
        ):
            action = QAction(label, self)
            action.setShortcuts([QKeySequence(shortcut) for shortcut in shortcuts])
            action.triggered.connect(
                lambda checked=False, step=delta: self.set_font_size(self.font_size + step)
            )
            settings_menu.addAction(action)
            self.addAction(action)
        settings_menu.addSeparator()
        spacing_action = QAction("Paragraph spacing…", self)
        spacing_action.triggered.connect(self.show_paragraph_spacing)
        settings_menu.addAction(spacing_action)
        width_action = QAction("Max Page Width…", self)
        width_action.triggered.connect(self.show_max_page_width)
        settings_menu.addAction(width_action)
        self.ribbon_auto_hide_action = settings_menu.addAction("Auto-hide toolbar ribbon")
        self.ribbon_auto_hide_action.setCheckable(True)
        self.ribbon_auto_hide_action.setChecked(self.ribbon_auto_hide)
        self.ribbon_auto_hide_action.toggled.connect(self.set_ribbon_auto_hide)
        self.heading_panel_menu = QMenu("Heading panel", settings_menu)
        settings_menu.addMenu(self.heading_panel_menu)
        panel_menu = self.heading_panel_menu
        self.heading_controls_menu = QMenu(self.menuBar())
        self.heading_controls_hide_timer = QTimer(self)
        self.heading_controls_hide_timer.setSingleShot(True)
        self.heading_controls_hide_timer.setInterval(150)
        self.heading_controls_hide_timer.timeout.connect(self.dismiss_heading_controls_if_outside)
        self.heading_controls_menu.aboutToHide.connect(self.heading_controls_hide_timer.stop)
        self.heading_auto_hide_action = panel_menu.addAction("Auto Hide")
        self.heading_auto_hide_action.setCheckable(True)
        self.heading_auto_hide_action.setChecked(self.heading_panel_auto_hide)
        self.heading_auto_hide_action.toggled.connect(self.set_heading_panel_auto_hide)
        self.heading_controls_menu.addAction(self.heading_auto_hide_action)
        panel_menu.addSeparator()
        self.heading_controls_menu.addSeparator()
        self.heading_state_actions = {}
        heading_state_group = QActionGroup(self)
        for state, label in (("closed", "Hide"), ("narrow", "Narrow"), ("full", "Full")):
            action = panel_menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(state == self.heading_panel_state)
            action.triggered.connect(lambda checked=False, selected=state: self.set_heading_panel_state(selected))
            heading_state_group.addAction(action)
            self.heading_state_actions[state] = action
            self.heading_controls_menu.addAction(action)
        controls = QWidget(self.menuBar())
        controls_layout = QHBoxLayout(controls)
        controls_layout.setContentsMargins(0, 0, 0, 0)
        controls_layout.setSpacing(0)
        self.heading_button = BoxIconButton("sidebar", controls)
        self.minimize_button = BoxIconButton("minus", controls)
        self.maximize_button = BoxIconButton("square", controls)
        self.close_button = BoxIconButton("x", controls)
        for button in (self.heading_button, self.minimize_button, self.maximize_button, self.close_button):
            button.setObjectName("closeControl" if button is self.close_button else "windowControl")
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setAutoRaise(True)
            controls_layout.addWidget(button)
        self.heading_button.setAccessibleName("Heading panel options")
        self.heading_button.clicked.connect(self.show_heading_controls)
        self.heading_button.hide()
        self.minimize_button.setToolTip("Minimize")
        self.maximize_button.setToolTip("Maximize")
        self.close_button.setToolTip("Close")
        self.update_maximize_button()
        self.minimize_button.clicked.connect(self.showMinimized)
        self.maximize_button.clicked.connect(self.toggle_maximize)
        self.close_button.clicked.connect(self.close)
        self.menuBar().setCornerWidget(controls, Qt.Corner.TopRightCorner)
        self.tab_bar = DocumentTabBar(self.menuBar())
        self.tab_bar.setObjectName("documentTabs")
        self.tab_bar.setAccessibleName("Open documents")
        self.tab_bar.setExpanding(False)
        self.tab_bar.setElideMode(Qt.TextElideMode.ElideMiddle)
        self.tab_bar.setUsesScrollButtons(True)
        self.tab_bar.setTabsClosable(True)
        self.tab_bar.setDrawBase(False)
        self.tab_bar.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.tab_bar.currentChanged.connect(self.activate_tab)
        self.tab_bar.tabBarClicked.connect(self.activate_tab)
        self.tab_bar.tabCloseRequested.connect(self.close_tab)
        self.title_label = self.tab_bar
        self.document_path_popup = DocumentPathPopup(self, self.title_label)
        self.document_path_popup.set_path(self.current_file)
        self.menuBar().title_label = self.title_label
        self.menuBar().position_title()

    def toggle_kokoro(self, checked):
        if checked:
            self.kokoro_footer.show()
        else:
            self.kokoro_footer.close_tool()

    def setup_ribbon(self):
        self.ribbon = QWidget()
        self.ribbon.setObjectName("toolbarRibbon")
        self.ribbon.setAccessibleName("Toolbar ribbon")
        self.ribbon_expanded_width = 48
        self.ribbon.setFixedWidth(self.ribbon_expanded_width)
        layout = QVBoxLayout(self.ribbon)
        layout.setContentsMargins(6, 10, 6, 10)
        layout.setSpacing(6)
        self.ribbon_buttons = {}

        folder_button = BoxIconButton("folder-tree", self.ribbon)
        folder_button.setFixedSize(36, 36)
        folder_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        folder_button.setAccessibleName("Project Tree")
        folder_button.setToolTip("Project Tree")
        folder_button.setCheckable(True)
        folder_button.clicked.connect(self.toggle_project_tree)
        layout.addWidget(folder_button)
        self.ribbon_buttons["Project tree"] = folder_button

        search_button = BoxIconButton("search", self.ribbon)
        search_button.setFixedSize(36, 36)
        search_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        search_button.setAccessibleName("Search project")
        search_button.setToolTip("Search project")
        search_button.setCheckable(True)
        search_button.clicked.connect(self.toggle_project_search)
        layout.addWidget(search_button)
        self.ribbon_buttons["Search project"] = search_button

        notepad_button = BoxIconButton("notepad", self.ribbon)
        notepad_button.setFixedSize(36, 36)
        notepad_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        notepad_button.setAccessibleName("Scatchpad")
        notepad_button.setToolTip("Scatchpad")
        notepad_button.setCheckable(True)
        notepad_button.toggled.connect(self.toggle_scratchpad)
        layout.addWidget(notepad_button)
        self.ribbon_buttons["Scatchpad"] = notepad_button

        for name, icon in (("Dictionary", "book-mw"),
                           ("Thesaurus", "thesaurus"),
                           ("Moby Thesaurus", "whale")):
            button = BoxIconButton(icon, self.ribbon)
            button.setFixedSize(36, 36)
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.setAccessibleName(name)
            button.setToolTip(name)
            button.setCheckable(True)
            button.clicked.connect(
                lambda checked=False, selected=name: self.toggle_reference_panel(selected))
            layout.addWidget(button)
            self.ribbon_buttons[name] = button
        tts_button = BoxIconButton("volume-full", self.ribbon)
        tts_button.setFixedSize(36, 36)
        tts_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        tts_button.setAccessibleName("Kokoro TTS")
        tts_button.setToolTip("Kokoro TTS")
        tts_button.setCheckable(True)
        tts_button.clicked.connect(self.toggle_kokoro)
        self.kokoro_footer.closed.connect(lambda: tts_button.setChecked(False))
        layout.addWidget(tts_button)
        self.ribbon_buttons["Kokoro TTS"] = tts_button
        markup_button = BoxIconButton("highlight", self.ribbon)
        markup_button.setFixedSize(36, 36)
        markup_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        markup_button.setAccessibleName("Markup")
        markup_button.setToolTip("Markup")
        layout.addWidget(markup_button)
        self.ribbon_buttons["Markup"] = markup_button
        self.markup = MarkupController(self, markup_button)
        ai_button = BoxIconButton("ai", self.ribbon)
        ai_button.setFixedSize(36, 36)
        ai_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        ai_button.setAccessibleName("AI")
        ai_button.setToolTip("AI requests")
        ai_button.setCheckable(True)
        ai_button.clicked.connect(self.toggle_ai_panel)
        layout.addWidget(ai_button)
        self.ribbon_buttons["AI"] = ai_button
        layout.addStretch(1)

        tools_button = BoxIconButton("toolbox", self.ribbon)
        tools_button.setFixedSize(36, 36)
        tools_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        tools_button.setAccessibleName("Tools")
        tools_button.setToolTip("Tools")
        tools_button.setMenu(self.tools_menu)
        tools_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        layout.addWidget(tools_button)
        self.ribbon_buttons["Tools"] = tools_button

        settings_button = BoxIconButton("cog", self.ribbon)
        settings_button.setFixedSize(36, 36)
        settings_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        settings_button.setAccessibleName("Settings")
        settings_button.setToolTip("Settings")
        settings_button.clicked.connect(self.show_settings)
        layout.addWidget(settings_button)
        self.ribbon_buttons["Settings"] = settings_button

        self.ribbon_reveal = QWidget()
        self.ribbon_reveal.setObjectName("ribbonReveal")
        self.ribbon_reveal.setFixedWidth(6)
        self.ribbon_reveal.setToolTip("Move here to reveal the toolbar ribbon")
        self.content_layout.insertWidget(0, self.ribbon_reveal)
        self.content_layout.insertWidget(1, self.ribbon)
        self._ribbon_target_visible = True
        self.ribbon_animation = QVariantAnimation(self)
        self.ribbon_animation.setDuration(PANEL_SLIDE_DURATION_MS)
        self.ribbon_animation.setEasingCurve(QEasingCurve.Type.InOutCubic)
        self.ribbon_animation.valueChanged.connect(self.animate_ribbon_width)
        self.ribbon_animation.finished.connect(self.finish_ribbon_transition)
        self.ribbon_hide_timer = QTimer(self)
        self.ribbon_hide_timer.setSingleShot(True)
        self.ribbon_hide_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.ribbon_hide_timer.setInterval(AUTO_HIDE_DELAY_MS)
        self.ribbon_hide_timer.timeout.connect(self.hide_ribbon_after_delay)
        self.set_ribbon_auto_hide(self.ribbon_auto_hide)

    def show_settings(self):
        if getattr(self, 'settings_dialog', None) is None:
            self.settings_dialog = SettingsDialog(self, (MIN_FONT_SIZE, MAX_FONT_SIZE))
            self.settings_dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
            self.settings_dialog.finished.connect(
                lambda _result: setattr(self, 'settings_dialog', None))
        self.settings_dialog.show()
        self.settings_dialog.raise_()
        self.settings_dialog.activateWindow()

    def setup_project_tree(self):
        self.project_panel = QWidget()
        self.project_panel.setObjectName("projectPanel")
        layout = QVBoxLayout(self.project_panel)
        layout.setContentsMargins(10, 12, 10, 10)
        self.project_header = QWidget()
        self._project_root_selected = False
        header = QHBoxLayout(self.project_header)
        header.setContentsMargins(0, 0, 0, 0)
        self.project_root_label = QLabel()
        self.project_root_label.setWordWrap(True)
        font = self.project_root_label.font()
        font.setPointSizeF(font.pointSizeF() + 2)
        self.project_root_label.setFont(font)
        header.addWidget(self.project_root_label, 1)
        self.new_project_file_button = BoxIconButton("plus", self.project_panel)
        self.new_project_file_button.setFixedSize(30, 30)
        self.new_project_file_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.new_project_file_button.setToolTip("New Markdown file in project folder")
        self.new_project_file_button.setAccessibleName("New Markdown file in project folder")
        policy = self.new_project_file_button.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.new_project_file_button.setSizePolicy(policy)
        self.new_project_file_button.hide()
        self.new_project_file_button.clicked.connect(
            lambda: self.create_project_file(self.project_tree_path))
        header.addWidget(self.new_project_file_button)
        self.collapse_project_tree_button = BoxIconButton("list-collapse", self.project_panel)
        self.collapse_project_tree_button.setFixedSize(30, 30)
        self.collapse_project_tree_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.collapse_project_tree_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.collapse_project_tree_button.setToolTip("Collapse all folders")
        self.collapse_project_tree_button.setAccessibleName("Collapse all folders")
        header.addWidget(self.collapse_project_tree_button)
        layout.addWidget(self.project_header)
        self.project_model = ProjectTreeModel(self)
        self.project_tree = ProjectTreeView()
        self.project_tree.setObjectName("projectTree")
        self.project_tree.setAccessibleName("Project files")
        self.project_tree.setModel(self.project_model)
        self.project_tree.setItemDelegate(ProjectTreeDelegate(self.project_tree))
        self.project_tree.setHeaderHidden(True)
        self.project_tree.selectionModel().selectionChanged.connect(
            lambda selected, _deselected: self.deselect_project_root() if not selected.isEmpty() else None)
        self.project_tree.newFileRequested.connect(
            lambda index: self.create_project_file(
                Path(self.project_model.filePath(index)) if self.project_model.isDir(index)
                else Path(self.project_model.filePath(index)).parent,
                parent_file=None if self.project_model.isDir(index)
                else Path(self.project_model.filePath(index))))
        self.collapse_project_tree_button.clicked.connect(self.project_tree.collapseAll)
        for column in range(1, self.project_model.columnCount()):
            self.project_tree.hideColumn(column)
        self.project_tree.clicked.connect(self.open_project_item)
        self.project_tree.clicked.connect(self.project_tree.show_file_button)
        self.project_tree.activated.connect(self.open_project_item)
        self.project_tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.project_tree.customContextMenuRequested.connect(self.show_project_context_menu)
        layout.addWidget(self.project_tree, 1)
        self.apply_project_tree_font_size()
        self.update_project_root()

    def deselect_project_root(self):
        self._project_root_selected = False
        self.new_project_file_button.setVisible(self.project_header.underMouse())

    def create_project_file(self, folder, *, parent_file=None):
        folder = Path(folder)
        name, accepted = QInputDialog.getText(
            self, 'New Markdown file', f'Filename in {folder.name or folder}:',
            QLineEdit.EchoMode.Normal, 'Untitled.md')
        if not accepted:
            return False
        name = name.strip()
        if not name or name in {'.', '..'} or any(char in name for char in '/\\\0'):
            QMessageBox.warning(self, 'Invalid filename', 'Enter a filename without a folder path.')
            return False
        if not name.lower().endswith('.md'):
            name += '.md'
        path = folder / name
        try:
            # Exclusive creation also protects files added while the dialog is open.
            with path.open('x', encoding='utf-8') as stream:
                if parent_file is not None:
                    stream.write(parent_header(Path(parent_file).name))
        except OSError as error:
            QMessageBox.warning(self, 'Could not create file', f'{path}\n\n{error}')
            return False
        self.project_model.refresh(str(folder))
        self.project_tree.expand(self.project_model.index(str(parent_file or folder)))
        self.project_search.schedule_search()
        # Closing the name dialog can leave no active window to receive typing
        # or the Save shortcut, even after open_file sets the editor's focus.
        self.activateWindow()
        return self.open_file(path)

    def show_project_context_menu(self, position):
        index = self.project_tree.indexAt(position)
        if not index.isValid() or self.project_model.isDir(index):
            return
        path = Path(self.project_model.filePath(index))
        previous = getattr(self, '_project_context_menu', None)
        if previous is not None:
            previous.close()
            previous.deleteLater()
        menu = QMenu(self)
        color = menu.addAction('Choose Color')
        color.setEnabled(path.suffix.lower() in {'.md', '.markdown'})
        color.triggered.connect(lambda: self.show_project_color_popup(position, path=path))
        menu.addAction('Rename', lambda: self.rename_project_file(path))
        menu.addAction('Delete', lambda: self.delete_project_file(path))
        self._project_context_menu = menu
        menu.popup(self.project_tree.viewport().mapToGlobal(position))

    def rename_project_file(self, path):
        path = Path(path).absolute()
        if path.is_dir():
            return False
        name, accepted = QInputDialog.getText(
            self, 'Rename file', 'New filename:', QLineEdit.EchoMode.Normal, path.name)
        if not accepted or name == path.name:
            return False
        if not name.strip() or name in {'.', '..'} or any(char in name for char in '/\\\0'):
            QMessageBox.warning(self, 'Invalid filename', 'Enter a filename without a folder path.')
            return False
        destination = path.with_name(name)
        if os.path.lexists(destination):
            QMessageBox.warning(self, 'Could not rename file', f'{name} already exists in this folder.')
            return False
        # Resolve the directory as open_file does, while keeping a file symlink
        # distinct from its target. The rename moves only the selected entry.
        old_path = path.parent.resolve() / path.name
        new_path = old_path.with_name(name)
        file = QFile(str(path))
        if path.is_dir():
            return False
        if not file.rename(str(destination)):
            QMessageBox.warning(self, 'Could not rename file', f'{path}\n\n{file.errorString()}')
            return False

        for index, tab in enumerate(self._tabs):
            if 'history' in tab:
                tab['history'] = [new_path if entry == old_path else entry for entry in tab['history']]
            if tab.get('path') != old_path:
                continue
            tab['path'] = new_path
            if 'fields' in tab:
                tab['fields']['current_file'] = new_path
            title = name.replace('&', '&&')
            if self.tab_bar.tabText(index) == old_path.name.replace('&', '&&') + '*':
                title += '*'
            self.tab_bar.setTabText(index, title)
            self.tab_bar.setTabToolTip(index, str(new_path))
        cached = self._recent_sessions.pop(old_path, None)
        if cached:
            self.release_session(cached)
        recent = self.settings.value('recent_files', [], type=list)
        if str(old_path) in recent:
            updated = dict.fromkeys(str(new_path) if entry == str(old_path) else entry for entry in recent)
            self.settings.setValue('recent_files', list(updated))
        if self.settings.value('last_open_file', type=str) == str(old_path):
            self.settings.setValue('last_open_file', str(new_path))
        active_renamed = self.current_file == old_path
        if active_renamed:
            self.current_file = new_path
        self.project_model.refresh(path.parent)
        self.update_title()
        if active_renamed:
            self.sync_project_tree_document()
        self.project_search.schedule_search()
        return True

    def delete_project_file(self, path):
        path = Path(path).absolute()
        if path.is_dir():
            return False
        choice = QMessageBox.question(
            self, 'Delete file',
            f'Move {path.name} to Trash?\n\n'
            'If this file is open, its tab will close and unsaved changes will be discarded.',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel)
        if choice != QMessageBox.StandardButton.Yes:
            return False
        file = QFile(str(path))
        if not file.moveToTrash():
            QMessageBox.warning(self, 'Could not delete file', f'{path}\n\n{file.errorString()}')
            return False
        original_tab = self._tabs[self._active_tab]
        for index in range(len(self._tabs) - 1, -1, -1):
            if self._tabs[index].get('path') == path:
                self.close_tab(index, focus_editor=False, confirm=False)
        for index, tab in enumerate(self._tabs):
            history = tab.get('history', [])
            current = tab.get('history_index', 0)
            tab['history_index'] = max(0, current - sum(p == path for p in history[:current]))
            tab['history'] = [p for p in history if p != path]
            if tab is original_tab:
                self.activate_tab(index, focus_editor=False)
        recent = self.settings.value('recent_files', [], type=list)
        self.settings.setValue('recent_files', [p for p in recent if p != str(path)])
        if self.settings.value('last_open_file', type=str) == str(path):
            self.settings.remove('last_open_file')
        self.update_title()
        self.project_search.schedule_search()
        return True

    def show_project_color_popup(self, position, *, path=None):
        if path is None:
            index = self.project_tree.indexAt(position)
        else:
            index = self.project_model.index(str(path))
        if not index.isValid() or self.project_model.isDir(index):
            return
        path = Path(self.project_model.filePath(index))
        if path.suffix.lower() not in {'.md', '.markdown'}:
            return
        previous = getattr(self, '_project_color_popup', None)
        if previous is not None:
            previous.close()
            previous.deleteLater()
        popup = ProjectColorPopup(path.name, self.project_model.file_color(index), self)
        popup.colorSelected.connect(lambda color: self.set_project_file_color(path, color))
        self._project_color_popup = popup
        popup.adjustSize()
        point = self.project_tree.viewport().mapToGlobal(position)
        screen = QApplication.screenAt(point)
        if screen:
            area = screen.availableGeometry()
            point.setX(max(area.left(), min(point.x(), area.right() - popup.width() + 1)))
            point.setY(max(area.top(), min(point.y(), area.bottom() - popup.height() + 1)))
        popup.move(point)
        popup.show()
        popup.swatches[0].setFocus()

    def set_project_file_color(self, path, color):
        """Persist only metadata; leave unsaved prose and undo histories intact."""
        path = Path(path).resolve()
        if path.suffix.lower() not in {'.md', '.markdown'}:
            return False
        header = color_header(color)
        try:
            original = path.read_bytes()
            source = original.decode('utf-8-sig')
            body, old = split_project_color(source)
            parent_metadata = ''.join(line.rstrip('\r\n') + '\n'
                                      for line in old.splitlines(keepends=True)
                                      if line.startswith('<!-- write-project-parent: '))
            header += parent_metadata
            newline = '\r\n' if '\r\n' in source else ('\r' if '\r' in source else '\n')
            content = (header.replace('\n', newline) + body).encode('utf-8')
            if original.startswith(codecs.BOM_UTF8):
                content = codecs.BOM_UTF8 + content
            output = QSaveFile(str(path))
            if not output.open(QSaveFile.OpenModeFlag.WriteOnly):
                raise OSError(output.errorString())
            if output.write(content) != len(content) or not output.commit():
                error = output.errorString()
                output.cancelWriting()
                raise OSError(error)
        except (OSError, UnicodeError) as error:
            QMessageBox.warning(self, 'Could not save file color', f'{path}\n\n{error}')
            return False
        # Update the saved baseline as well, so resetting/undoing prose still
        # returns the tab to its original clean state.
        for index, tab in enumerate(self._tabs):
            if tab.get('path') != path:
                continue
            if index == self._active_tab:
                self._project_color_raw = header
                self._saved_source = header + split_project_color(self._saved_source)[0]
            elif tab.get('fields'):
                fields = tab['fields']
                fields['_project_color_raw'] = header
                fields['_saved_source'] = header + split_project_color(fields['_saved_source'])[0]
        self.project_model.refresh_color(path)
        self.project_tree.viewport().update()
        self.update_title()
        return True

    def apply_project_tree_font_size(self):
        font = self.project_panel.font()
        font.setPointSize(self.project_tree_font_size)
        self.project_panel.setFont(font)
        self.project_tree.setFont(font)
        font.setPointSize(self.project_tree_font_size + 2)
        self.project_root_label.setFont(font)

    def set_project_tree_font_size(self, points: int):
        self.project_tree_font_size = max(MIN_FONT_SIZE, min(MAX_FONT_SIZE, points))
        self.apply_project_tree_font_size()
        self.settings.setValue("project_tree_font_size", self.project_tree_font_size)

    def update_project_root(self):
        path = str(self.project_tree_path)
        self.project_root_label.setText(self.project_tree_path.name or path)
        self.project_root_label.setToolTip(path)
        self.project_tree.setRootIndex(self.project_model.setRootPath(path))
        self.sync_project_tree_document()

    def sync_project_tree_document(self):
        """Select and reveal the active file without moving keyboard focus."""
        path = self.current_file
        root = self.project_tree_path.resolve()
        if path is None or not path.is_relative_to(root):
            self.project_tree.clearSelection()
            self.project_tree.setCurrentIndex(QModelIndex())
            return
        index = self.project_model.index(str(self.project_tree_path / path.relative_to(root)))
        if not index.isValid():
            self.project_tree.clearSelection()
            self.project_tree.setCurrentIndex(QModelIndex())
            return
        parent = index.parent()
        root_index = self.project_tree.rootIndex()
        while parent.isValid() and parent != root_index:
            self.project_tree.expand(parent)
            parent = parent.parent()
        self.project_tree.setCurrentIndex(index)
        self.project_tree.scrollTo(index)

    def set_project_tree_path(self, path):
        path = Path(path).expanduser().absolute()
        if not path.is_dir():
            return False
        try:
            self.settings.relocate(path)
        except OSError as error:
            QMessageBox.warning(self, "Settings could not be saved", str(error))
            return False
        self.project_tree_path = path
        self.update_project_root()
        self.project_search.set_root(path)
        self.markup.set_root(path)
        return True

    def toggle_project_tree(self):
        if self.left_panels.isVisible() and self.left_panels.currentWidget() is self.project_panel:
            self.close_left_panel()
        else:
            self.open_left_panel(self.project_panel)
            self.sync_project_tree_document()
            self.project_tree.setFocus()

    def toggle_project_search(self):
        if self.left_panels.isVisible() and self.left_panels.currentWidget() is self.project_search:
            self.close_left_panel()
            return
        self.open_left_panel(self.project_search)
        self.project_search.input.setFocus()
        self.project_search.input.selectAll()
        self.project_search.schedule_search()

    def project_search_snapshots(self):
        sources = {}
        for index, tab in enumerate(self._tabs):
            path = tab.get('path')
            if path is None:
                continue
            if index == self._active_tab:
                sources[path] = self.document_source()
            elif tab.get('editors'):
                body, scratch = [entry[0].toPlainText() for entry in tab['editors']]
                fields = tab['fields']
                raw = fields['_scratch_raw']
                if raw or scratch:
                    if not raw or scratch != fields['_scratch_original']:
                        raw = '---\nscratch:' + scratch + '\n---\n'
                    anchor = fields['_scratch_anchor']
                    position = anchor.position() if anchor else 0
                    offset = len(body.encode('utf-16-le')[:position * 2].decode('utf-16-le'))
                    prefix, suffix = body[:offset], body[offset:]
                    if prefix and not prefix.endswith('\n'):
                        prefix += '\n'
                    if suffix and not raw.endswith('\n'):
                        raw += '\n'
                    body = prefix + raw + suffix
                header = fields.get('_project_color_raw', '')
                if header and body and not header.endswith('\n'):
                    header += '\n'
                sources[path] = header + body
        return sources

    def open_project_match(self, match):
        if not self.open_file(match.path):
            return
        source = self.document_source()
        query = self.project_search.input.text()
        # Re-locate the nearest occurrence if an open document changed since search.
        occurrences = list(re.finditer(re.escape(query), source, re.IGNORECASE)) if query else []
        if not occurrences:
            self.project_search.schedule_search()
            return
        occurrence = min(occurrences, key=lambda m: abs(m.start() - match.start))
        start, end = occurrence.span()
        if match.path.suffix.lower() != '.txt':
            source, color_raw = split_project_color(source)
            if start < len(color_raw):
                return
            start, end = start - len(color_raw), end - len(color_raw)
        body, scratch, raw, offset = (split_scratchpad(source)
                                      if match.path.suffix.lower() != '.txt'
                                      else (source, '', '', 0))
        target = self.editor
        text = body
        if raw and offset <= start < offset + len(raw):
            scratch_start = offset + re.search(r'^scratch:[ \t]?', raw, re.MULTILINE).end()
            if start < scratch_start or end > scratch_start + len(scratch):
                return
            start, end = start - scratch_start, end - scratch_start
            target, text = self.scratchpad_editor, scratch
            self.ribbon_buttons["Scatchpad"].setChecked(True)
        elif raw and start >= offset + len(raw):
            start, end = start - len(raw), end - len(raw)
        cursor = QTextCursor(target.document())
        cursor.setPosition(len(text[:start].encode('utf-16-le')) // 2)
        cursor.setPosition(len(text[:end].encode('utf-16-le')) // 2,
                           QTextCursor.MoveMode.KeepAnchor)
        target.setTextCursor(cursor)
        target.ensureCursorVisible()
        target.setFocus()

    def open_project_item(self, index):
        if index.isValid() and not self.project_model.isDir(index):
            new_tab = bool(QApplication.keyboardModifiers() & Qt.KeyboardModifier.ControlModifier)
            if not self.open_file(Path(self.project_model.filePath(index)), focus_editor=False,
                                  replace_current=not new_tab):
                self.sync_project_tree_document()

    def set_ribbon_auto_hide(self, enabled):
        self.ribbon_auto_hide = enabled
        self.settings.setValue("ribbon_auto_hide", enabled)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, enabled or self.heading_panel_auto_hide)
        self.ribbon_hide_timer.stop()
        self.ribbon_reveal.setVisible(enabled)
        self.update_ribbon_visibility(animate=True)

    def update_ribbon_visibility(self, *, reveal=False, animate=False):
        visible = not self.ribbon_auto_hide or reveal
        animation = self.ribbon_animation
        running = animation.state() == QAbstractAnimation.State.Running
        if visible == self._ribbon_target_visible and (animate or not running):
            return
        self._ribbon_target_visible = visible
        self.ribbon_hide_timer.stop()
        animation.stop()
        animation.setDuration(RIBBON_REVEAL_DURATION_MS if visible else PANEL_SLIDE_DURATION_MS)
        end_width = self.ribbon_expanded_width if visible else 0
        if not animate or not self.isVisible() or self.ribbon.width() == end_width:
            self.finish_ribbon_transition()
            return
        start_width = self.ribbon.width()
        self.ribbon.show()
        animation.setStartValue(start_width)
        animation.setEndValue(end_width)
        animation.start()

    def animate_ribbon_width(self, width):
        if self.ribbon_animation.state() == QAbstractAnimation.State.Running:
            self.ribbon.setFixedWidth(width)

    def finish_ribbon_transition(self):
        self.ribbon.setFixedWidth(self.ribbon_expanded_width if self._ribbon_target_visible else 0)
        self.ribbon.setVisible(self._ribbon_target_visible)

    def ribbon_contains(self, point):
        return any(widget.isVisible() and widget.rect().contains(widget.mapFrom(self, point))
                   for widget in (self.ribbon, self.ribbon_reveal))

    def hide_ribbon_after_delay(self):
        if not self.ribbon_auto_hide:
            return
        if QApplication.activePopupWidget() or QApplication.activeModalWidget():
            self.ribbon_hide_timer.start()
        elif not self.ribbon_contains(self.mapFromGlobal(QCursor.pos())):
            self.update_ribbon_visibility(animate=True)

    def handle_ribbon_event(self, watched, event):
        if watched is not self or not self.ribbon_auto_hide:
            return
        if event.type() == QEvent.Type.HoverMove and not QApplication.mouseButtons():
            if self.ribbon_contains(event.position().toPoint()):
                self.ribbon_hide_timer.stop()
                if not QApplication.activePopupWidget():
                    self.update_ribbon_visibility(reveal=True, animate=True)
            elif self._ribbon_target_visible and not self.ribbon_hide_timer.isActive():
                self.ribbon_hide_timer.start()
        elif event.type() in (QEvent.Type.Leave, QEvent.Type.WindowDeactivate):
            if self._ribbon_target_visible and not self.ribbon_hide_timer.isActive():
                self.ribbon_hide_timer.start()
        elif event.type() == QEvent.Type.Hide:
            self.ribbon_hide_timer.stop()
            self.update_ribbon_visibility()

    def show_heading_controls(self):
        if not self.heading_button.isVisible() or QApplication.activePopupWidget():
            return
        menu = self.heading_controls_menu
        anchor = self.heading_button.mapToGlobal(self.heading_button.rect().bottomRight())
        anchor.setX(anchor.x() - menu.sizeHint().width() + 1)
        anchor.setY(anchor.y() + 1)
        menu.popup(anchor)

    def dismiss_heading_controls_if_outside(self):
        cursor = QCursor.pos()
        if not any(widget.rect().contains(widget.mapFromGlobal(cursor))
                   for widget in (self.heading_controls_menu, self.heading_button)):
            self.heading_controls_menu.close()

    def set_heading_panel_state(self, state):
        if state not in ("narrow", "full", "closed"):
            raise ValueError(f"Unknown heading panel state: {state}")
        self.heading_panel_state = state
        self.settings.setValue("heading_panel_state", state)
        self.heading_state_actions[state].setChecked(True)
        self.heading_panel_hide_timer.stop()
        self.update_heading_panel_visibility(animate=True)
        self.content_splitter.handle(1).setEnabled(state == "full" and not self.heading_panel_is_animating())
        self.update_heading_panel_display()

    def set_heading_panel_auto_hide(self, enabled):
        self.heading_panel_auto_hide = enabled
        self.settings.setValue("heading_panel_auto_hide", enabled)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, enabled or self.ribbon_auto_hide)
        self.heading_panel_hide_timer.stop()
        self.update_heading_panel_visibility(animate=True)

    def heading_panel_is_animating(self):
        return self.heading_panel_animation.state() == QAbstractAnimation.State.Running

    def update_heading_panel_visibility(self, *, reveal=False, animate=False):
        visible = (len(self.headings) > 1 and self.heading_panel_state != "closed"
                   and (not self.heading_panel_auto_hide or reveal))
        same_target = visible == self._heading_panel_target_visible
        if same_target and not self.heading_panel_is_animating():
            return
        animation = self.heading_panel_animation
        end_width = self.heading_panel_target_width() if visible else 1
        if same_target and animate and animation.endValue() == end_width:
            return
        self._heading_panel_target_visible = visible
        self.heading_panel_hide_timer.stop()
        animation.stop()
        if not animate or not self.isVisible():
            self.finish_heading_panel_transition()
            return

        start_width = max(1, self.content_splitter.sizes()[1])
        if start_width == end_width:
            self.finish_heading_panel_transition()
            return
        self.content_splitter.handle(1).setEnabled(False)
        self.heading_panel.show()
        self.resize_heading_panel(start_width)
        animation.setStartValue(start_width)
        animation.setEndValue(end_width)
        animation.start()

    def animate_heading_panel_width(self, width):
        # Changing the endpoints also emits valueChanged while the animation is stopped.
        if self.heading_panel_is_animating():
            self.resize_heading_panel(width)

    def finish_heading_panel_transition(self):
        self.heading_panel.setVisible(self._heading_panel_target_visible)
        self.content_splitter.handle(1).setEnabled(self.heading_panel_state == "full")
        if self.heading_panel.isVisible():
            self.fit_heading_panel()

    def schedule_heading_panel_hide(self):
        if self._heading_panel_target_visible and not self.heading_panel_hide_timer.isActive():
            self.heading_panel_hide_timer.start()

    def at_heading_panel_edge(self, point):
        return self.rect().contains(point) and point.x() >= self.width() - 6

    def heading_panel_contains(self, point):
        splitter_point = self.content_splitter.mapFrom(self, point)
        return (self.at_heading_panel_edge(point)
                or self.content_splitter.handle(1).geometry().contains(splitter_point)
                or self.heading_panel.geometry().contains(splitter_point))

    def hide_heading_panel_after_delay(self):
        # The panel can slide under a stationary pointer during its reveal.
        if self.underMouse() and self.heading_panel_contains(self.mapFromGlobal(QCursor.pos())):
            return
        self.update_heading_panel_visibility(animate=True)

    def update_heading_panel_hover(self, point):
        if not self._heading_panel_target_visible:
            if self.at_heading_panel_edge(point) and not QApplication.activePopupWidget():
                self.update_heading_panel_visibility(reveal=True, animate=True)
        elif self.heading_panel_contains(point):
            self.heading_panel_hide_timer.stop()
        else:
            self.schedule_heading_panel_hide()

    def remember_heading_panel_width(self, _position, _index):
        if self.heading_panel_state == "full" and self.heading_panel.isVisible() and not self._resizing_heading_panel:
            self.heading_panel_expanded_width = self.content_splitter.sizes()[1]
            self.settings.setValue("heading_panel_width", self.heading_panel_expanded_width)

    def heading_panel_compact_width(self):
        labels = [title[:3] or " " for _, _, title in self.headings[:128]]
        text_width = max((self.heading_list.fontMetrics().horizontalAdvance(label)
                          for label in labels), default=0)
        margins = self.heading_panel.layout().contentsMargins()
        return (text_width + margins.left() + margins.right() + 8
                + self.heading_list.verticalScrollBar().sizeHint().width())

    def update_heading_panel_display(self):
        expanded = self.heading_panel_state == "full"
        for item, (_, level, title) in zip(
                (self.heading_list.item(i) for i in range(self.heading_list.count())), self.headings):
            item.setText("  " * (level - 1) + (title or " ") if expanded else title[:3] or " ")
        if self.heading_panel.isVisible():
            self.fit_heading_panel()

    def heading_panel_target_width(self):
        width = (self.heading_panel_expanded_width if self.heading_panel_state == "full"
                 else self.heading_panel_compact_width())
        return min(width, self.heading_panel_max_width())

    def heading_panel_max_width(self):
        available = self.content_splitter.width() - self.content_splitter.handleWidth()
        return max(1, available - self.editor.minimumWidth())

    def fit_heading_panel(self):
        if not self.heading_panel_is_animating():
            self.resize_heading_panel(self.heading_panel_target_width())

    def resize_heading_panel(self, width):
        self._resizing_heading_panel = True
        try:
            available = self.content_splitter.width() - self.content_splitter.handleWidth()
            width = min(width, self.heading_panel_max_width())
            self.content_splitter.setSizes([available - width, width])
        finally:
            self._resizing_heading_panel = False

    def reset_heading_cache(self):
        self.cancel_find_scan()
        self.find_matches = []
        self.find_index = -1
        self._load_details_timer.stop()
        self._load_details_pending = False
        self._heading_rows = None
        self._heading_cache_valid = False
        self._heading_blocks = []
        self._heading_edit = None

    def note_heading_edit(self, position, _removed, added):
        if self._heading_rows is not None:
            self._load_details_timer.stop()
            self._load_details_pending = False
            self._heading_rows = None
        if self.loading or self._heading_edit is not None:
            # Loading and batched edits can replace more than the last range.
            self._heading_cache_valid = False
        self._heading_edit = (position, added)

    def parse_heading_block(self, block, in_code):
        text = block.text()
        cache = block.userData()
        if (isinstance(cache, HeadingBlockData) and cache.syntax_source == text
                and cache.syntax_in_code == in_code):
            cache.in_code, cache.out_code = in_code, cache.syntax_out_code
            return cache.out_code, cache.syntax_heading
        heading = None
        out_code = in_code
        if re.match(r"^\s*(`{3,}|~{3,})", text):
            out_code = not in_code
        elif not in_code:
            match = re.match(r"^(#{1,6})\s+(.*)$", text)
            if match:
                title = re.sub(r"\s+#+\s*$", "", match.group(2)).strip()
                heading = (len(match.group(1)), title)
        # Qt owns this cache and discards it when its paragraph is deleted.
        cache = block.userData()
        if not isinstance(cache, HeadingBlockData):
            cache = HeadingBlockData()
            block.setUserData(cache)
        cache.in_code, cache.out_code = in_code, out_code
        return out_code, heading

    def discover_headings(self, edit, full=False):
        if not self.highlighter.enabled:
            return [], []
        if full and self.highlighter.heading_index is not None:
            entries = self.highlighter.heading_index
            return ([(block.position(), level, title) for block, level, title in entries],
                    [block for block, _, _ in entries])
        document = self.editor.document()
        start, added = edit if edit is not None else (0, document.characterCount())
        block = document.firstBlock() if full else document.findBlock(start)
        previous = block.previous().userData()
        if (not full and block.previous().isValid()
                and (not isinstance(previous, HeadingBlockData) or previous.out_code is None)):
            # An unindexed predecessor cannot supply a reliable fence context.
            full = True
            block = document.firstBlock()
        in_code = previous.out_code if not full and isinstance(previous, HeadingBlockData) else False
        first_position = block.position()
        last_position = first_position - 1
        end = start + added
        entries = []
        while block.isValid():
            cached = block.userData()
            if (not full and block.position() > end
                    and isinstance(cached, HeadingBlockData) and cached.in_code == in_code):
                # Beyond the edit, unchanged incoming context makes all later
                # cached headings valid. Fence edits propagate only as far as needed.
                break
            in_code, heading = self.parse_heading_block(block, in_code)
            last_position = block.position()
            if heading is not None:
                entries.append((block, *heading))
            block = block.next()
        if not full:
            entries.extend((old, level, title)
                           for old, (_, level, title) in zip(self._heading_blocks, self.headings)
                           if old.isValid() and not first_position <= old.position() <= last_position)
            entries.sort(key=lambda entry: entry[0].position())
        return ([(block.position(), level, title) for block, level, title in entries],
                [block for block, _, _ in entries])

    def update_headings(self, reset=False):
        if self._load_details_pending:
            return
        edit, self._heading_edit = self._heading_edit, None
        full = reset or not self._heading_cache_valid or self._heading_mode != self.highlighter.enabled
        if edit is None and not full:
            return
        headings, blocks = self.discover_headings(edit, full=full)
        self._heading_cache_valid = True
        self._heading_mode = self.highlighter.enabled
        was_available = len(self.headings) > 1
        available = len(headings) > 1
        # QTextBlocks follow edits in the document. Position shifts alone must
        # not rebuild rows or resize the sidebar (and reflow the editor).
        unchanged = (blocks == self._heading_blocks and
                     [(level, title) for _, level, title in headings] ==
                     [(level, title) for _, level, title in self.headings])
        self.headings = headings
        self._heading_blocks = blocks
        if unchanged and not reset:
            return

        if len(headings) > 128 and (reset or full):
            self.heading_list.clear()
            self._heading_rows = deque(zip(blocks, headings))
            self._load_details_pending = True
            self.heading_button.setVisible(available)
            self.update_heading_panel_visibility()
            self.update_heading_panel_display()
            self.menuBar().position_title()
            if not self.editor._awaiting_first_paint:
                self._load_details_timer.start(1)
            return

        scroll = self.heading_list.verticalScrollBar().value()
        if reset:
            self.heading_list.clear()
        # Reuse rows by their live block, including when a heading is renamed.
        existing = {}
        for index in range(self.heading_list.count()):
            item = self.heading_list.item(index)
            block = item.data(Qt.ItemDataRole.UserRole)
            if block.isValid():
                existing[block.position()] = item
        desired = []
        labels_changed = reset
        for block, (_, level, title) in zip(blocks, headings):
            item = existing.pop(block.position(), None)
            if item is None:
                item = QListWidgetItem()
                item.setData(Qt.ItemDataRole.UserRole, block)
                labels_changed = True
            label = ("  " * (level - 1) + (title or " ")
                     if self.heading_panel_state == "full" else title[:3] or " ")
            if item.text() != label:
                item.setText(label)
                labels_changed = True
            if item.toolTip() != title:
                item.setToolTip(title)
            desired.append(item)
        # Invalid blocks belong to deleted headings and are removed too.
        desired_ids = {id(item) for item in desired}
        for index in reversed(range(self.heading_list.count())):
            if id(self.heading_list.item(index)) not in desired_ids:
                self.heading_list.takeItem(index)
                labels_changed = True
        for index, item in enumerate(desired):
            if self.heading_list.item(index) is not item:
                # Qt ignores insertItem for an item already in the list.
                previous_row = self.heading_list.row(item)
                if previous_row >= 0:
                    self.heading_list.takeItem(previous_row)
                self.heading_list.insertItem(index, item)
        self.heading_list.verticalScrollBar().setValue(0 if reset else scroll)
        self.heading_button.setVisible(available)
        if reset or available != was_available:
            self.update_heading_panel_visibility()
        if available and (reset or not was_available):
            self.update_heading_panel_display()
        elif (labels_changed and self.heading_panel.isVisible() and self.heading_panel_state == "narrow"
              and not self.heading_panel_is_animating()):
            width = self.heading_panel_target_width()
            if self.content_splitter.sizes()[1] != width:
                self.resize_heading_panel(width)
        self.menuBar().position_title()

    def move_heading_section(self, source_row, destination_row):
        if destination_row in (source_row, source_row + 1) or self.editor.isReadOnly():
            return
        document = self.editor.document()
        end = document.characterCount() - 1
        # Keep the document's final newline outside the section ranges.
        if document.lastBlock().length() == 1:
            end -= 1
        starts = [position for position, _, _ in self.headings]
        source_start = starts[source_row]
        source_is_last = source_row == len(starts) - 1
        section_end = end if source_is_last else starts[source_row + 1] - 1
        append = destination_row == len(starts)
        destination = end if append else starts[destination_row]

        cursor = QTextCursor(document)
        cursor.setPosition(source_start)
        cursor.setPosition(section_end, QTextCursor.MoveMode.KeepAnchor)
        section = cursor.selectedText()
        # Remove the separator before the last section or after any other
        # section, then restore a separator on the appropriate side at drop.
        remove_start = source_start - 1 if source_is_last else source_start
        remove_end = section_end if source_is_last else section_end + 1
        cursor.setPosition(remove_start)
        cursor.setPosition(remove_end, QTextCursor.MoveMode.KeepAnchor)
        if destination > source_start:
            destination -= remove_end - remove_start

        cursor.beginEditBlock()
        cursor.removeSelectedText()
        cursor.setPosition(destination)
        cursor.insertText("\n" + section if append else section + "\n")
        cursor.endEditBlock()
        cursor.setPosition(destination + int(append))
        self.editor.setTextCursor(cursor)
        self.heading_list.setCurrentRow(destination_row - int(source_row < destination_row))
        self.center_editor_cursor()
        self.editor.setFocus()

    def go_to_heading(self, item):
        cursor = QTextCursor(self.editor.document())
        block = item.data(Qt.ItemDataRole.UserRole)
        if not block.isValid():
            return
        cursor.setPosition(block.position())
        self.editor.setTextCursor(cursor)
        self.center_editor_cursor()
        self.editor.setFocus()

    def center_editor_cursor(self):
        for _ in range(2):
            self.editor.ensureCursorVisible()
            self.editor.highlight_visible_blocks()
            offset = self.editor.cursorRect().center().y() - self.editor.viewport().rect().center().y()
            scroll = self.editor.verticalScrollBar()
            scroll.setValue(scroll.value() + offset)

    def insert_template(self):
        directory = self.project_tree_path / '.app' / 'templates'
        try:
            files = sorted((path for path in directory.iterdir() if path.is_file()),
                           key=lambda path: (path.name.casefold(), path.name)) if directory.exists() else []
        except OSError as error:
            QMessageBox.warning(self, "Insert Template", f"Could not list templates:\n{error}")
            return

        dialog = QDialog(self)
        dialog.setWindowTitle("Insert Template")
        dialog.resize(420, 360)
        layout = QVBoxLayout(dialog)
        label = QLabel("Choose a template:" if files else
                       "No templates found. Add text files to this folder:")
        layout.addWidget(label)
        location = QLabel(str(directory))
        location.setWordWrap(True)
        layout.addWidget(location)
        templates = QListWidget()
        templates.setAccessibleName("Templates")
        templates.addItems([path.name for path in files])
        layout.addWidget(templates)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok |
                                  QDialogButtonBox.StandardButton.Cancel)
        insert = buttons.button(QDialogButtonBox.StandardButton.Ok)
        insert.setText("Insert")
        insert.setEnabled(bool(files))
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        templates.itemActivated.connect(lambda _item: dialog.accept())
        layout.addWidget(buttons)
        if files:
            templates.setCurrentRow(0)
        templates.setFocus()
        if dialog.exec() != QDialog.DialogCode.Accepted or templates.currentRow() < 0:
            return
        path = files[templates.currentRow()]
        try:
            source = path.read_text(encoding='utf-8')
        except (OSError, UnicodeError) as error:
            QMessageBox.warning(self, "Insert Template", f"Could not read {path.name}:\n{error}")
            return
        cursor = self.editor.textCursor()
        cursor.beginEditBlock()
        cursor.insertText(source)
        self.editor.setTextCursor(cursor)
        self.editor.set_paragraph_spacing(self.editor.paragraph_spacing)
        cursor.endEditBlock()
        self.editor.ensureCursorVisible()
        self.editor.setFocus()

    def remove_extra_newlines(self):
        document = self.editor.document()
        positions = []
        block = document.firstBlock().next()
        while block.isValid() and block.next().isValid():
            if not block.text():
                positions.append(block.position())
            block = block.next()
        if not positions:
            return

        cursor = QTextCursor(document)
        cursor.beginEditBlock()
        for position in reversed(positions):
            cursor.setPosition(position - 1)
            cursor.setPosition(position, QTextCursor.MoveMode.KeepAnchor)
            cursor.removeSelectedText()
        cursor.endEditBlock()

    def remove_extra_spaces_and_newlines(self):
        cursor = QTextCursor(self.editor.document())
        cursor.beginEditBlock()
        self.remove_extra_newlines()
        self.remove_extra_spaces()
        cursor.endEditBlock()

    def remove_bullets_and_numbering(self):
        document = self.editor.document()
        ranges = []
        block = document.firstBlock()
        while block.isValid():
            text = block.text()
            marker = re.match(r"^(?:[-*+] |\d+[.)] )", text)
            rule = re.fullmatch(r" {0,3}(?:(?:\*\s*){3,}|(?:-\s*){3,}|(?:_\s*){3,})", text)
            if marker and not rule and block.userState() != 1:
                ranges.append((block.position(), marker.end()))
            block = block.next()
        if not ranges:
            return

        cursor = QTextCursor(document)
        cursor.beginEditBlock()
        for position, length in reversed(ranges):
            cursor.setPosition(position)
            cursor.setPosition(position + length, QTextCursor.MoveMode.KeepAnchor)
            cursor.removeSelectedText()
        cursor.endEditBlock()

    def remove_extra_spaces(self):
        document = self.editor.document()
        ranges = []
        block = document.firstBlock()
        while block.isValid():
            text = block.text()
            empty_heading = re.fullmatch(r"#{1,6} +", text) is not None
            for match in re.finditer(r" +", text):
                beside_newline = (
                    (match.start() == 0 and block.previous().isValid())
                    or (match.end() == len(text) and block.next().isValid())
                )
                start = match.start() + (0 if beside_newline and not empty_heading else 1)
                if start < match.end():
                    # Qt cursor positions count UTF-16 units, including for emoji.
                    position = block.position() + len(text[:start].encode("utf-16-le")) // 2
                    ranges.append((position, match.end() - start))
            block = block.next()
        if not ranges:
            return

        cursor = QTextCursor(document)
        cursor.beginEditBlock()
        for position, length in reversed(ranges):
            cursor.setPosition(position)
            cursor.setPosition(position + length, QTextCursor.MoveMode.KeepAnchor)
            cursor.removeSelectedText()
        cursor.endEditBlock()

    def show_font_size(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("Font size")
        layout = QVBoxLayout(dialog)
        form = QFormLayout()
        size = QSpinBox(dialog)
        size.setRange(MIN_FONT_SIZE, MAX_FONT_SIZE)
        size.setSuffix(" pt")
        size.setValue(self.font_size)
        size.valueChanged.connect(self.set_font_size)
        form.addRow("Font size:", size)
        layout.addLayout(form)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, parent=dialog)
        buttons.rejected.connect(dialog.close)
        layout.addWidget(buttons)
        dialog.exec()

    def set_font_size(self, points: int):
        document = self.editor.document()
        was_modified = document.isModified()
        self.font_size = max(MIN_FONT_SIZE, min(MAX_FONT_SIZE, points))
        font = self.editor.font()
        font.setPointSize(self.font_size)
        self.editor.setFont(font)
        self.scratchpad_editor.setFont(font)
        self.editor.setTabStopDistance(self.editor.fontMetrics().horizontalAdvance(" ") * 4)
        self.highlighter.rehighlight()
        self.scratchpad_highlighter.rehighlight()
        self.center_editor_cursor()
        document.setModified(was_modified)
        self.settings.setValue("font_size", self.font_size)
        self.editor.schedule_code_panel_update(full=True)

    def show_paragraph_spacing(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("Paragraph spacing")
        layout = QVBoxLayout(dialog)
        form = QFormLayout()
        spacing = QSpinBox(dialog)
        spacing.setRange(0, 48)
        spacing.setSuffix(" px")
        spacing.setValue(self.paragraph_spacing)
        spacing.valueChanged.connect(self.set_paragraph_spacing)
        form.addRow("Space after each paragraph:", spacing)
        layout.addLayout(form)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, parent=dialog)
        buttons.rejected.connect(dialog.close)
        layout.addWidget(buttons)
        dialog.exec()

    def show_max_page_width(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("Max Page Width")
        layout = QVBoxLayout(dialog)
        form = QFormLayout()
        width = QSpinBox(dialog)
        width.setRange(0, 10000)
        width.setSingleStep(50)
        width.setSuffix(" px")
        width.setSpecialValueText("Unlimited")
        width.setValue(self.max_page_width)
        width.valueChanged.connect(self.set_max_page_width)
        form.addRow("Max Page Width:", width)
        layout.addLayout(form)
        hint = QLabel("Centers the text page in wider windows. Set to 0 for unlimited width.")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, parent=dialog)
        buttons.rejected.connect(dialog.close)
        layout.addWidget(buttons)
        dialog.exec()

    def set_max_page_width(self, pixels: int):
        self.max_page_width = pixels
        self.settings.setValue("max_page_width", pixels)
        self.editor.set_max_page_width(pixels)

    def set_paragraph_spacing(self, pixels: int):
        self.paragraph_spacing = pixels
        self.settings.setValue("paragraph_spacing", pixels)
        self.editor.set_paragraph_spacing(pixels)
        self.update_title()
        self.update_status()

    def update_maximize_button(self):
        maximized = self.isMaximized()
        self.maximize_button.icon_name = "windows" if maximized else "square"
        self.maximize_button.update()
        self.maximize_button.setToolTip("Restore" if maximized else "Maximize")

    def toggle_maximize(self):
        self.showNormal() if self.isMaximized() else self.showMaximized()

    def changeEvent(self, event):  # noqa: N802
        if event.type() == QEvent.Type.WindowStateChange and hasattr(self, "maximize_button"):
            self.update_maximize_button()
        super().changeEvent(event)

    def handle_heading_panel_event(self, watched, event):
        event_type = event.type()
        if watched is self.heading_button:
            if event_type == QEvent.Type.Enter and self.isActiveWindow():
                self.show_heading_controls()
            elif event_type == QEvent.Type.Hide:
                self.heading_controls_menu.close()
        if self.heading_controls_menu.isVisible() and not self.heading_controls_hide_timer.isActive():
            # Qt sends moves outside a popup back to the menu while it has the mouse grab.
            if ((watched in (self.heading_button, self.heading_controls_menu)
                 and event_type == QEvent.Type.Leave)
                    or (watched is self.heading_controls_menu and event_type == QEvent.Type.MouseMove
                        and not self.heading_controls_menu.rect().contains(event.position().toPoint()))):
                self.heading_controls_hide_timer.start()
        if watched is self:
            if event_type == QEvent.Type.Hide:
                self.update_heading_panel_visibility()
            elif not self.heading_panel_auto_hide:
                return
            elif event_type in (QEvent.Type.Leave, QEvent.Type.WindowDeactivate):
                self.schedule_heading_panel_hide()
            elif (event_type == QEvent.Type.HoverMove and not QApplication.mouseButtons()
                  and self.heading_panel_state != "closed" and len(self.headings) > 1):
                self.update_heading_panel_hover(event.position().toPoint())

    def eventFilter(self, watched, event):  # noqa: N802
        header = getattr(self, 'project_header', None)
        button = getattr(self, 'new_project_file_button', None)
        if header is not None and button is not None:
            if watched is header and event.type() in (QEvent.Type.Enter, QEvent.Type.Leave):
                button.setVisible(event.type() == QEvent.Type.Enter or self._project_root_selected)
            elif event.type() == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                if watched is header or watched is self.project_root_label:
                    self._project_root_selected = True
                    self.project_tree.clearSelection()
                    button.show()
                elif watched is self.project_tree.viewport():
                    self.deselect_project_root()
        if hasattr(self, "ribbon_hide_timer"):
            self.handle_ribbon_event(watched, event)
        if hasattr(self, "heading_button"):
            self.handle_heading_panel_event(watched, event)
        popup = getattr(self, "document_path_popup", None)
        if popup is not None:
            if watched is self and event.type() in (
                    QEvent.Type.Move, QEvent.Type.Resize, QEvent.Type.Hide,
                    QEvent.Type.WindowDeactivate):
                popup.dismiss()
            elif event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
                if popup.isVisible():
                    popup.dismiss()
                    return True
            elif event.type() == QEvent.Type.MouseButtonPress:
                if watched is not popup and not (isinstance(watched, QWidget) and popup.isAncestorOf(watched)):
                    popup.dismiss()
        if watched in (self.find_input, getattr(self, 'replace_search_input', None),
                       getattr(self, 'replace_input', None)) \
                and event.type() == QEvent.Type.KeyPress:
            if event.key() == Qt.Key.Key_Escape:
                self.close_replace() if self.replace_footer.isVisible() else self.close_find()
                return True
            if (watched is not self.replace_input
                    and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
                    and event.modifiers() & Qt.KeyboardModifier.ShiftModifier):
                self.move_find_match(-1)
                return True
        if (event.type() == QEvent.Type.MouseButtonDblClick
                and event.button() == Qt.MouseButton.LeftButton
                and watched is self.title_label
                and self.tab_bar.tabAt(event.position().toPoint()) < 0):
            self.toggle_maximize()
            return True
        if (event.type() == QEvent.Type.MouseButtonPress
                and event.button() == Qt.MouseButton.LeftButton
                and isinstance(watched, QWidget)
                and watched.window() is self):
            # Blank margins and other non-focusable widgets otherwise leave
            # QTextEdit focused, with its caret still blinking in the note.
            # Reference and AI controls need the document selection.
            ai_panel = getattr(self, "ai_panel", None)
            if (watched is not self.editor.viewport()
                    and not self.editor.viewport().isAncestorOf(watched)
                    and watched is not self.ribbon_buttons.get("AI")
                    and not (ai_panel is not None
                             and (watched is ai_panel or ai_panel.isAncestorOf(watched)))
                    and not any(watched is panel or panel.isAncestorOf(watched)
                                for panel in self.reference_panels.values())
                    and watched not in (self.ribbon_buttons[name]
                                        for name in self.reference_panels)):
                self.editor.dismiss_cursor()
            if not self.isMaximized():
                point = self.mapFromGlobal(event.globalPosition().toPoint())
                edge = Qt.Edge(0)
                if point.x() < 6:
                    edge |= Qt.Edge.LeftEdge
                elif point.x() >= self.width() - 6:
                    edge |= Qt.Edge.RightEdge
                if point.y() < 6:
                    edge |= Qt.Edge.TopEdge
                elif point.y() >= self.height() - 6:
                    edge |= Qt.Edge.BottomEdge
                if edge and self.windowHandle() and self.windowHandle().startSystemResize(edge):
                    return True
            if (watched is self.title_label
                    and self.tab_bar.tabAt(event.position().toPoint()) < 0):
                if self.windowHandle() and self.windowHandle().startSystemMove():
                    return True
        return super().eventFilter(watched, event)

    def update_recent_menu(self):
        self.recent_menu.clear()
        paths = self.settings.value("recent_files", [], type=list)
        if not paths:
            self.recent_menu.addAction("No recent files").setEnabled(False)
            return
        for filename in paths[:MAX_RECENT_FILES]:
            action = self.recent_menu.addAction(filename.replace("&", "&&"))
            action.setToolTip(filename)
            action.triggered.connect(
                lambda checked=False, path=filename: self.open_file(Path(path))
            )
        self.recent_menu.addSeparator()
        self.recent_menu.addAction("Clear Recent", self.clear_recent_files)

    def remember_recent_file(self, path: Path):
        filename = str(path.resolve())
        paths = self.settings.value("recent_files", [], type=list)
        paths = [filename] + [entry for entry in paths if entry != filename]
        self.settings.setValue("recent_files", paths[:MAX_RECENT_FILES])
        self.settings.setValue("last_open_file", filename)

    def clear_recent_files(self):
        self.settings.remove("recent_files")

    def open_dropped(self, paths: list[str]):
        for filename in paths:
            path = Path(filename)
            if path.is_file():
                self.open_file(path)

    def choose_file(self):
        start = self.current_file.parent if self.current_file else Path.home()
        if "KDE" in os.environ.get("XDG_CURRENT_DESKTOP", "").upper().split(":"):
            available, selected = kde_open_file(start)
            if available:
                if selected:
                    self.open_file(Path(selected))
                return
        selected, _ = QFileDialog.getOpenFileName(self, "Open note", str(start), FILE_FILTER)
        if selected:
            self.open_file(Path(selected))

    def reload_document(self) -> bool:
        if self.current_file is None:
            return False
        return self.open_file(self.current_file, reload=True)

    def toggle_ai_panel(self):
        if self.left_panels.isVisible() and self.left_panels.currentWidget() is self.ai_panel:
            self.close_left_panel()
            return
        self.ai_panel.capture_selection()
        self.open_left_panel(self.ai_panel)
        self.ai_panel.requests.setFocus()

    def toggle_scratchpad(self, visible):
        if visible:
            self.open_left_panel(self.scratchpad_panel)
            self.scratchpad_editor.setFocus()
        else:
            self.close_left_panel()

    def lookup_hovered_word(self):
        viewport = self.editor.viewport()
        position = viewport.mapFromGlobal(QCursor.pos())
        if not viewport.rect().contains(position):
            return
        cursor = self.editor.cursorForPosition(position)
        rect = self.editor.cursorRect(cursor)
        if not rect.top() <= position.y() <= rect.bottom():
            return
        # cursorForPosition returns the nearest insertion point. Resolve the
        # character on its left when hovering over the right half of a glyph.
        if position.x() < rect.left():
            cursor.movePosition(QTextCursor.MoveOperation.PreviousCharacter)
        start = self.editor.cursorRect(cursor)
        character = QTextCursor(cursor)
        character.movePosition(QTextCursor.MoveOperation.NextCharacter,
                               QTextCursor.MoveMode.KeepAnchor)
        end = self.editor.cursorRect(character)
        right = (end.left() if end.top() == start.top() else
                 start.left() + self.editor.fontMetrics().horizontalAdvance(character.selectedText()))
        if not start.left() <= position.x() < right:
            return
        if not any(char.isalnum() for char in character.selectedText()):
            return
        hovered = QTextCursor(cursor)
        cursor.select(QTextCursor.SelectionType.WordUnderCursor)
        word = cursor.selectedText().strip()
        if word:
            self.editor.preserve_view_at(hovered)
            self.editor.setTextCursor(cursor)
            self.open_reference_panel('Dictionary', word=word)

    def setup_reference_header(self, name, panel):
        header = QHBoxLayout()
        header.addWidget(QLabel(name), 1)
        button = BoxIconButton('right-arrow-alt', panel)
        button.setFixedSize(30, 30)
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        source = 'Moby Thesaurus' if name == 'Moby Thesaurus' else name.lower()
        label = f'Replace selected text with {source} word'
        button.setToolTip(label)
        button.setAccessibleName(label)
        button.clicked.connect(lambda: self.replace_with_reference_word(panel))
        panel.replace_button = button
        header.addWidget(button)
        panel.layout().insertLayout(0, header)

        def update_button():
            button.setEnabled(self.editor.textCursor().hasSelection()
                              and bool(panel.search_input.text().strip()))

        self.editor.selectionChanged.connect(update_button)
        panel.search_input.textChanged.connect(update_button)
        update_button()

    def replace_with_reference_word(self, panel):
        word = panel.search_input.text().strip()
        cursor = self.editor.textCursor()
        if not word or not cursor.hasSelection():
            return
        start = cursor.selectionStart()
        anchor = QTextCursor(cursor)
        anchor.setPosition(start)
        self.editor.preserve_view_at(anchor)
        cursor.beginEditBlock()
        cursor.insertText(word)
        cursor.endEditBlock()
        cursor.setPosition(start, QTextCursor.MoveMode.KeepAnchor)
        self.editor.setTextCursor(cursor)
        self.editor.setFocus()

    def toggle_reference_panel(self, name):
        panel = self.reference_panels[name]
        if self.left_panels.isVisible() and self.left_panels.currentWidget() is panel:
            self.close_left_panel()
        else:
            self.open_reference_panel(name)

    def open_reference_panel(self, name, *, word=None):
        if word is None:
            word = self.editor.textCursor().selectedText().replace('\u2029', ' ').strip()
        panel = self.reference_panels[name]
        self.open_left_panel(panel)
        if word:
            self.reference_tools.search(word)
        panel.search_input.setFocus()
        panel.search_input.selectAll()

    def update_left_panel_buttons(self, active_panel=None):
        panels = {
            "Project tree": self.project_panel,
            "Search project": self.project_search,
            "Scatchpad": self.scratchpad_panel,
            **self.reference_panels,
            "AI": self.ai_panel,
        }
        for name, panel in panels.items():
            button = self.ribbon_buttons[name]
            # Scratchpad's toggled signal opens/closes its panel. Updating the
            # highlight while switching panels must not trigger that behavior.
            blocked = button.blockSignals(True)
            button.setChecked(panel is active_panel)
            button.blockSignals(blocked)

    def open_left_panel(self, panel):
        self.left_panels.setCurrentWidget(panel)
        self.left_panels.show()
        self.update_left_panel_buttons(panel)

    def close_left_panel(self):
        if (self.left_panels.isVisible()
                and self.left_panels.currentWidget() in self.reference_panels.values()):
            anchor = self.editor.textCursor()
            anchor.setPosition(anchor.selectionStart())
            if self.editor.viewport().rect().intersects(self.editor.cursorRect(anchor)):
                self.editor.preserve_view_at(anchor)
        self.update_left_panel_buttons()
        self.left_panels.hide()
        self.editor.setFocus()

    def on_scratchpad_changed(self):
        if not self.loading:
            self.update_title()

    def load_document_source(self, source, *, markdown=True, defer_presentation=False):
        self._load_details_timer.stop()
        self._load_details_pending = False
        self.find_matches = []
        self.find_index = -1
        source, self._project_color_raw = (split_project_color(source) if markdown
                                          else (source, ''))
        body, scratch, raw, offset = (split_scratchpad(source) if markdown
                                      else (source, '', '', 0))
        self._scratch_anchor = None
        self._scratch_raw = raw
        self._scratch_original = scratch
        if (scratch or self.scratchpad_editor.document().characterCount() > 1
                or self.scratchpad_editor.document().property("tabRetained")):
            self.scratchpad_editor.setPlainText(scratch, defer_presentation=defer_presentation)
        self.scratchpad_editor.document().setModified(False)
        self.scratchpad_editor.document().clearUndoRedoStacks()
        self.editor.setPlainText(body, defer_presentation=defer_presentation, markdown=markdown)
        self._scratch_anchor = QTextCursor(self.editor.document())
        self._scratch_anchor.setPosition(len(body[:offset].encode('utf-16-le')) // 2)
        self._scratch_anchor.setKeepPositionOnInsert(True)

    def document_source(self):
        body = self.document_body_source()
        header = self._project_color_raw
        if header and body and not header.endswith('\n'):
            header += '\n'
        return header + body

    def document_body_source(self):
        """Reassemble the file without exposing scratch metadata to prose tools."""
        body = self.editor.toPlainText()
        scratch = self.scratchpad_editor.toPlainText()
        if not self._scratch_raw and not scratch:
            return body
        raw = (self._scratch_raw if self._scratch_raw and scratch == self._scratch_original
               else '---\nscratch:' + scratch + '\n---\n')
        position = self._scratch_anchor.position() if self._scratch_anchor else 0
        # QTextCursor counts UTF-16 units, whereas Python slices count code points.
        offset = len(body.encode('utf-16-le')[:position * 2].decode('utf-16-le'))
        prefix, suffix = body[:offset], body[offset:]
        if prefix and not prefix.endswith('\n'):
            prefix += '\n'
        if suffix and not raw.endswith('\n'):
            raw += '\n'
        return prefix + raw + suffix

    _tab_fields = ('current_file', 'newline', 'has_bom', '_scratch_raw',
                   '_project_color_raw',
                   '_scratch_original', '_scratch_anchor', '_saved_source',
                   '_saved_components_valid', '_saved_anchor')

    def add_document_tab(self):
        self._tabs.append({})
        self._active_tab = len(self._tabs) - 1
        self.tab_bar.blockSignals(True)
        self.tab_bar.addTab("Untitled")
        self.tab_bar.setCurrentIndex(self._active_tab)
        self.tab_bar.blockSignals(False)

    def stash_tab(self):
        if self._active_tab < 0:
            return
        # Flush only a pending edit. Closing a tab after Discard must never
        # initiate another save as a side effect of switching documents.
        if self._autosave_timer.isActive():
            self.autosave_document()
        tab = self._tabs[self._active_tab]
        tab['path'] = self.current_file
        tab['fields'] = {name: getattr(self, name, None) for name in self._tab_fields}
        tab['editors'] = []
        for editor in (self.editor, self.scratchpad_editor):
            document = editor.document()
            editor.retain_presentation()
            document.setProperty("tabRetained", True)
            anchor = editor.cursorForPosition(QPoint(0, 0))
            offset = editor.cursorRect(anchor).top()
            tab['editors'].append((document, editor.source_stats, QTextCursor(editor.textCursor()),
                                   editor.verticalScrollBar().value(), editor.horizontalScrollBar().value(),
                                   (anchor, offset)))

    @staticmethod
    def file_stamp(path):
        stat = path.stat()
        return stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino

    def cache_current_session(self):
        """Keep a bounded set of clean replacements; drafts stay in open tabs."""
        if self.current_file is None or self.has_unsaved_changes():
            return False
        try:
            stamp = self.file_stamp(self.current_file)
        except OSError:
            return False
        # Only cache the disk version this session actually loaded or saved.
        if stamp != self._tabs[self._active_tab].get('stamp'):
            return False
        self.stash_tab()
        tab = self._tabs[self._active_tab]
        session = {key: tab[key] for key in ('fields', 'editors', 'stamp')}
        old = self._recent_sessions.pop(self.current_file, None)
        if old:
            self.release_session(old)
        self._recent_sessions[self.current_file] = session
        # Bound both entries and estimated source/presentation storage. Source
        # length is a conservative weighting, not a claim about exact RSS.
        def weight():
            return sum(doc.characterCount() * 32 for item in self._recent_sessions.values()
                       for doc, *_ in item['editors'])
        while len(self._recent_sessions) > 8 or weight() > 32 * 1024 * 1024:
            _, expired = self._recent_sessions.popitem(last=False)
            self.release_session(expired)
        return self.current_file in self._recent_sessions

    def release_session(self, session):
        for document, *_ in session['editors']:
            if document in (self.editor.document(), self.scratchpad_editor.document()):
                document.setProperty('tabRetained', False)
            else:
                dispose_editor_document(document)

    def activate_tab(self, index, *, focus_editor=True, _restore=False):
        if index < 0 or index >= len(self._tabs):
            return
        if index == self._active_tab and not _restore:
            self.sync_project_tree_document()
            return
        if not _restore:
            self.stash_tab()
        tab = self._tabs[index]
        self.document_path_popup.dismiss()
        updates_enabled = self.updatesEnabled()
        self.setUpdatesEnabled(False)
        self.loading = True
        try:
            self._load_details_timer.stop()
            self._load_details_pending = False
            self._active_tab = index
            for name, value in tab['fields'].items():
                setattr(self, name, value)
            for editor, state in zip((self.editor, self.scratchpad_editor), tab['editors']):
                document, stats, cursor, vertical, horizontal, *_ = state
                editor.restore_tab_document(document, stats, defer_layout=True)
                editor.setTextCursor(cursor)
                font_changed = document.defaultFont() != editor.font()
                document.setDefaultFont(editor.font())
                if getattr(document, '_write_spacing', None) != editor.paragraph_spacing:
                    document._write_spacing = editor.paragraph_spacing
                    document.markContentsDirty(0, document.characterCount())
                if editor.highlighter.theme != self.theme:
                    editor.highlighter.update_colors(self.theme)
                elif (font_changed or editor.highlighter.markup_signature !=
                      getattr(getattr(editor, 'markup_controller', None), '_rule_signature', None)):
                    editor.highlighter.rehighlight()
                editor.update_code_panels(full=False)
                editor.verticalScrollBar().setValue(vertical)
                editor.horizontalScrollBar().setValue(horizontal)
            self.tab_bar.blockSignals(True)
            self.tab_bar.setCurrentIndex(index)
            self.tab_bar.blockSignals(False)
            # Restore outline geometry before allowing the retained layout to
            # react to widths. A transient width from the previous note must
            # not discard the destination's measured paragraph heights.
            self.loading = False
            self.update_title()
            self.update_status()
            self.centralWidget().layout().activate()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.LayoutRequest)
        finally:
            for editor in (self.editor, self.scratchpad_editor):
                editor.document()._write_layout.attaching = False
            self.loading = False
            self.setUpdatesEnabled(updates_enabled)
        self.update_title()
        self.update_status()
        self.sync_project_tree_document()
        if self.search_controls():
            self.update_find_matches()
        self.editor.spelling.refresh()
        if self.current_file:
            self.remember_recent_file(self.current_file)
        if focus_editor:
            self.editor.setFocus()
        else:
            self.editor.dismiss_cursor()
        for editor, state in zip((self.editor, self.scratchpad_editor), tab['editors']):
            if len(state) > 5:
                anchor, offset = state[5]
                for _ in range(2):
                    editor.update_scroll_range(editor.document().documentLayout().documentSize())
                    bar = editor.verticalScrollBar()
                    bar.setValue(bar.value() + editor.cursorRect(anchor).top() - offset)
                    editor.highlight_visible_blocks()

    def close_tab(self, index=None, *, focus_editor=True, confirm=True):
        # QAction.triggered supplies a bool, while QTabBar supplies an index.
        if index is None or isinstance(index, bool):
            index = self._active_tab
        self.activate_tab(index, focus_editor=focus_editor)
        if confirm and not self.confirm_discard():
            return False
        self._autosave_timer.stop()
        removed = self._tabs[index]
        if len(self._tabs) == 1:
            self.new_file()
        else:
            self.activate_tab(index - 1 if index else 1, focus_editor=focus_editor)
        self._tabs.pop(index)
        self._active_tab -= int(self._active_tab > index)
        self.tab_bar.blockSignals(True)
        self.tab_bar.removeTab(index)
        self.tab_bar.setCurrentIndex(self._active_tab)
        self.tab_bar.blockSignals(False)
        for document, *_ in removed['editors']:
            dispose_editor_document(document)
        self.update_title()
        return True

    def confirm_close_tabs(self):
        original = self._active_tab
        for index in [original] + [i for i in range(len(self._tabs)) if i != original]:
            self.activate_tab(index)
            if not self.confirm_discard():
                return False
        self.activate_tab(original)
        return True

    def navigate_tab_history(self, step):
        tab = self._tabs[self._active_tab]
        history = tab.get('history', [])
        index = tab.get('history_index', 0) + step
        if not 0 <= index < len(history):
            return False
        return self.open_file(history[index], replace_current=True, _history_index=index)

    def update_tab_navigation(self):
        tab = self._tabs[self._active_tab]
        history = tab.get('history', [])
        index = tab.get('history_index', 0)
        self.tab_bar.back_button.setVisible(index > 0)
        self.tab_bar.forward_button.setVisible(index + 1 < len(history))
        self.tab_bar.position_navigation()

    def open_file(self, path: Path, *, focus_editor=True, reload=False, replace_current=False,
                  _history_index=None):
        path = path.resolve()
        if not reload and _history_index is None:
            for index, tab in enumerate(self._tabs):
                if tab.get('path') == path:
                    if replace_current and index != self._active_tab:
                        if not self.close_tab(focus_editor=focus_editor):
                            return False
                        index = next(i for i, tab in enumerate(self._tabs)
                                     if tab.get('path') == path)
                    self.activate_tab(index, focus_editor=focus_editor)
                    return True
        elif reload and not self.confirm_discard(reload=True):
            return False
        cached = self._recent_sessions.pop(path, None)
        if cached:
            try:
                valid = not reload and cached['stamp'] == self.file_stamp(path)
            except OSError:
                valid = False
            if not valid:
                self.release_session(cached)
                cached = None
        try:
            read_stamp = cached['stamp'] if cached else self.file_stamp(path)
            raw = b'' if cached else path.read_bytes()
            content = '' if cached else raw.decode("utf-8-sig")
            if not cached and read_stamp != self.file_stamp(path):
                read_stamp = None
        except (OSError, UnicodeError) as exc:
            if cached:
                self._recent_sessions[path] = cached
            QMessageBox.critical(self, "Could not open file", f"{path}\n\n{exc}")
            return False
        if not reload:
            if replace_current:
                if not self.confirm_discard():
                    if cached:
                        self._recent_sessions[path] = cached
                    return False
            elif self.current_file is not None or self.has_unsaved_changes():
                self.stash_tab()
                self.add_document_tab()
        retained = self.cache_current_session() if replace_current and not reload else False
        if reload or replace_current or self._tabs[self._active_tab].get("editors"):
            # Reloading or replacing a tab releases its old documents.
            for editor in (self.editor, self.scratchpad_editor):
                editor.document().setProperty("tabRetained", retained)
            self._tabs[self._active_tab].pop("editors", None)
            self._tabs[self._active_tab].pop("fields", None)
        if cached:
            tab = self._tabs[self._active_tab]
            tab.update(cached)
            if _history_index is not None:
                tab['history_index'] = _history_index
            else:
                history = tab.get('history', [])
                index = tab.get('history_index', len(history) - 1)
                tab['history'] = history[:index + 1] + [path]
                tab['history_index'] = len(tab['history']) - 1
            self.activate_tab(self._active_tab, focus_editor=focus_editor, _restore=True)
            return True
        # Keep the previous frame visible until text, navigation, and layout
        # are ready together. Sidebar changes can otherwise repaint/reflow the
        # editor while the new document is still being prepared.
        updates_enabled = self.updatesEnabled()
        self.setUpdatesEnabled(False)
        try:
            with self.editor.batch_document_layout(), self.scratchpad_editor.batch_document_layout():
                self.has_bom = raw.startswith(codecs.BOM_UTF8)
                self.newline = "\r\n" if "\r\n" in content else ("\r" if "\r" in content else "\n")
                content = content.replace("\r\n", "\n").replace("\r", "\n")
                # Tree navigation previews the note without activating its first
                # source line. Clicking the document restores the editing cursor.
                if not focus_editor:
                    self.editor.dismiss_cursor()
                self.loading = True
                try:
                    self.load_document_source(content, markdown=path.suffix.lower() != '.txt',
                                              defer_presentation=True)
                finally:
                    self.loading = False
                self.current_file = path.resolve()
                tab = self._tabs[self._active_tab]
                tab["path"] = self.current_file
                # Cache only the version read above, not a later disk version
                # that another process may have written during presentation.
                tab['stamp'] = read_stamp
                if _history_index is not None:
                    tab['history_index'] = _history_index
                elif not reload:
                    history = tab.setdefault('history', [])
                    index = tab.get('history_index', len(history) - 1)
                    tab['history'] = history[:index + 1] + [self.current_file]
                    tab['history_index'] = len(tab['history']) - 1
                self.mark_loaded_source_saved()
                self.editor.moveCursor(self.editor.textCursor().MoveOperation.Start)
                self.update_headings(reset=True)
                self.update_title()
                self.update_status()
                if focus_editor:
                    self.editor.setFocus()
                self.remember_recent_file(self.current_file)
                # Settle sidebar/page widths without processing input, timers,
                # or paint events. The batch then lays out at this final width.
                self.centralWidget().layout().activate()
                QCoreApplication.sendPostedEvents(None, QEvent.Type.LayoutRequest)
                self.editor.update_page_margins()
            self.editor.update_code_panels(full=False)
            if self.search_controls():
                self.update_find_matches()
            self.editor.document().setModified(False)
            self.editor.document().clearUndoRedoStacks()
        finally:
            self.setUpdatesEnabled(updates_enabled)
        self.sync_project_tree_document()
        return True

    def mark_loaded_source_saved(self):
        """The load transaction knows its components match; do not reserialize twice."""
        self._saved_source = self.document_source()
        self._saved_components_valid = True
        self.editor.source_stats.mark_saved()
        self.scratchpad_editor.source_stats.mark_saved()
        self._saved_anchor = self._scratch_anchor.position() if self._scratch_anchor else None

    def schedule_load_details(self):
        if self._load_details_pending:
            self._load_details_timer.start(1)
        if self._find_scan is not None:
            self._find_scan_timer.start(1)

    def finish_load_details(self):
        if self._heading_rows is not None:
            deadline = perf_counter() + 0.003
            while self._heading_rows and perf_counter() < deadline:
                block, (_, level, title) = self._heading_rows.popleft()
                item = QListWidgetItem()
                item.setData(Qt.ItemDataRole.UserRole, block)
                item.setText(('  ' * (level - 1) + (title or ' '))
                             if self.heading_panel_state == 'full' else title[:3] or ' ')
                item.setToolTip(title)
                self.heading_list.addItem(item)
            if self._heading_rows:
                self._load_details_timer.start(1)
                return
            self._heading_rows = None
            self._load_details_pending = False
            return
        self._load_details_pending = False
        self.update_headings(reset=True)
        if self.search_controls():
            self.update_find_matches()

    def new_file(self):
        self.stash_tab()
        self.add_document_tab()
        self.loading = True
        self.load_document_source('')
        self.loading = False
        self.current_file = None
        self.sync_project_tree_document()
        self.newline = "\n"
        self.has_bom = False
        self.editor.update_code_panels(full=False)
        self.editor.document().setModified(False)
        self.editor.document().clearUndoRedoStacks()
        self.mark_loaded_source_saved()
        self.update_title()
        self.update_status()
        self.editor.setFocus()

    def confirm_discard(self, *, reload=False) -> bool:
        # Tree navigation and closing can replace the editor before the timer
        # fires. Explicit reload still offers to discard the current edits.
        if not reload and self._autosave_timer.isActive() and parent_name(self._project_color_raw):
            self.autosave_document()
        if not self.has_unsaved_changes():
            return True
        # A modal dialog processes timers while the user is deciding.
        self._autosave_timer.stop()
        name = self.current_file.name if self.current_file else "Untitled"
        dialog = QMessageBox(self)
        dialog.setIcon(QMessageBox.Icon.NoIcon)
        dialog.setWindowTitle("Unsaved changes")
        dialog.setText(f"Save changes to {name}?")
        dialog.setStandardButtons(QMessageBox.StandardButton.Save |
                                  QMessageBox.StandardButton.Discard |
                                  QMessageBox.StandardButton.Cancel)
        dialog.setDefaultButton(QMessageBox.StandardButton.Save)
        choice = dialog.exec()
        if choice == QMessageBox.StandardButton.Save:
            return self.save_file()
        if choice == QMessageBox.StandardButton.Discard:
            return True
        self.update_title()  # Resume normal autosave if the user keeps editing.
        return False

    def file_changed_on_disk(self):
        tab = self._tabs[self._active_tab]
        if tab.get('path') != self.current_file:
            # Save As has already checked the new destination.
            return False
        try:
            if self.file_stamp(self.current_file) == tab.get('stamp'):
                return False
            # Changing a tree color also replaces the file, but updates the
            # saved source in all open tabs without saving their draft prose.
            return self.current_file.read_text(encoding='utf-8-sig') != self._saved_source
        except (OSError, UnicodeError):
            return True

    def save_file(self, *, autosave=False) -> bool:
        self._autosave_timer.stop()
        if self.current_file is None:
            return False if autosave else self.save_as()
        # A nested note can contain metadata even after all its prose is gone.
        # Leave that deletion pending until the user explicitly saves it.
        stats = self.editor.source_stats
        if autosave and not stats.word_count and any(line.strip() for line in stats.saved):
            return False
        if self.file_changed_on_disk():
            if autosave:
                return False
            choice = QMessageBox.warning(
                self, "File changed on disk",
                f"{self.current_file.name} has changed or been removed since you opened it.\n\n"
                "Save the contents of this tab over the file? "
                "To keep both versions, cancel and choose Save As.",
                QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel)
            if choice != QMessageBox.StandardButton.Save:
                return False
        output = QSaveFile(str(self.current_file))
        if not output.open(QSaveFile.OpenModeFlag.WriteOnly):
            QMessageBox.critical(self, "Could not save file", f"{self.current_file}\n\n{output.errorString()}")
            return False
        source = self.document_source()
        content = source.replace("\n", self.newline).encode("utf-8")
        if self.has_bom:
            content = codecs.BOM_UTF8 + content
        if output.write(content) != len(content) or not output.commit():
            error = output.errorString()
            output.cancelWriting()
            QMessageBox.critical(self, "Could not save file", f"{self.current_file}\n\n{error}")
            return False
        self.editor.document().setModified(False)
        self._saved_text = source
        self._tabs[self._active_tab]['stamp'] = self.file_stamp(self.current_file)
        if not autosave:
            self.highlighter.enabled = self.current_file.suffix.lower() != ".txt"
            self.highlighter.rehighlight()
            self.editor.update_code_panels()
        self.update_title()
        self.update_status()
        self.remember_recent_file(self.current_file)
        if not autosave:
            self.editor.spelling.refresh()
        return True

    def autosave_document(self):
        self._autosave_timer.stop()
        if not self.loading and self.current_file is not None and self.has_unsaved_changes():
            self.save_file(autosave=True)

    def save_as(self) -> bool:
        start = str(self.current_file or Path.home() / "Untitled.md")
        selected, chosen_filter = QFileDialog.getSaveFileName(self, "Save note", start, FILE_FILTER,
            options=QFileDialog.Option.DontUseNativeDialog)
        if not selected:
            return False
        path = Path(selected)
        if not path.suffix and chosen_filter != "All files (*)":
            path = path.with_suffix(".txt" if chosen_filter == "Text (*.txt)" else ".md")
        previous = self.current_file
        self.current_file = path.resolve()
        if not self.save_file():
            self.current_file = previous
            return False
        self.sync_project_tree_document()
        return True

    def on_text_changed(self):
        if self.loading:
            return
        if self.find_footer.isVisible() or self.replace_footer.isVisible():
            self.update_find_matches()
        self.update_title()
        self.update_status()

    def open_find(self):
        if self.find_footer.isVisible():
            self.close_find()
            return
        self.replace_footer.hide()
        self.find_footer.show()
        self.update_find_matches()
        self.find_input.setFocus()
        self.find_input.selectAll()

    def open_replace(self):
        if self.replace_footer.isVisible():
            self.close_replace()
            return
        self.find_footer.hide()
        self.replace_footer.show()
        self.update_find_matches()
        self.replace_search_input.setFocus()
        self.replace_search_input.selectAll()

    def close_find(self):
        self.find_footer.hide()
        self.clear_search_highlights()

    def close_replace(self):
        self.replace_footer.hide()
        self.clear_search_highlights()

    def clear_search_highlights(self):
        self.cancel_find_scan()
        self.find_matches = []
        self.find_index = -1
        self.editor._find_selections = []
        self.editor.refresh_extra_selections()
        self.editor.setFocus()

    def search_controls(self):
        if self.replace_footer.isVisible():
            return (self.replace_search_input, self.replace_match_case,
                    self.replace_whole_word, self.replace_count,
                    self.replace_previous, self.replace_next)
        if self.find_footer.isVisible():
            return (self.find_input, self.find_match_case, self.find_whole_word,
                    self.find_count, self.find_previous, self.find_next)
        return None

    def update_find_matches(self):
        self.cancel_find_scan()
        self.find_matches = []
        controls = self.search_controls()
        query = controls[0].text() if controls else ""
        if query:
            document = self.editor.document()
            flags = QTextDocument.FindFlag(0)
            if controls[1].isChecked():
                flags |= QTextDocument.FindFlag.FindCaseSensitively
            if controls[2].isChecked():
                flags |= QTextDocument.FindFlag.FindWholeWords
            key = (getattr(document, '_write_source_revision', 0), query, flags)
            cached = getattr(document, '_write_find_cache', None)
            if cached is not None and cached[0] == key:
                self.find_matches = list(cached[1])
                position = self.editor.textCursor().position()
                self.find_index = max((i for i, (start, _) in enumerate(self.find_matches)
                                       if start <= position), default=0) if self.find_matches else -1
                self.refresh_find_selections()
                return
            if document.blockCount() > 300 or document.characterCount() > 32768:
                self.find_index = -1
                self._find_scan = (document, key[0], query, flags, QTextCursor())
                # First visible highlights don't depend on the total count.
                self.refresh_find_selections()
                if not self.editor._awaiting_first_paint:
                    self._find_scan_timer.start(1)
                return
            cursor = document.find(query, 0, flags)
            while not cursor.isNull():
                self.find_matches.append((cursor.selectionStart(), cursor.selectionEnd()))
                cursor = document.find(query, cursor, flags)
        position = self.editor.textCursor().position()
        self.find_index = max((i for i, (start, _) in enumerate(self.find_matches)
                               if start <= position), default=0) if self.find_matches else -1
        self.refresh_find_selections()

    def cancel_find_scan(self):
        self._find_scan_timer.stop()
        self._find_scan = None
        if self._find_document is not None:
            self._find_document.deleteLater()
            self._find_document = None

    def ensure_find_document(self, document):
        if self._find_document is None:
            self._find_document = QTextDocument(self)
            # QTextCursor searching asks a document's layout for geometry.
            # Search an unstyled snapshot so counting offscreen matches cannot
            # shape every paragraph in the live viewport layout. Raw text keeps
            # NBSP, soft breaks and UTF-16 positions identical to the source.
            self._find_document.setPlainText(document.toRawText())
        return self._find_document

    def continue_find_scan(self):
        job = self._find_scan
        if job is None:
            return
        document, revision, query, flags, cursor = job
        if (document is not self.editor.document() or
                getattr(document, '_write_source_revision', 0) != revision):
            self.cancel_find_scan()
            return
        search_document = self.ensure_find_document(document)
        if cursor.isNull():
            cursor = QTextCursor(search_document)
        deadline = perf_counter() + 0.003
        while perf_counter() < deadline:
            cursor = search_document.find(query, cursor, flags)
            if cursor.isNull():
                self.cancel_find_scan()
                document._write_find_cache = ((revision, query, flags), tuple(self.find_matches))
                position = self.editor.textCursor().position()
                self.find_index = max((i for i, (start, _) in enumerate(self.find_matches)
                                       if start <= position), default=0) if self.find_matches else -1
                break
            self.find_matches.append((cursor.selectionStart(), cursor.selectionEnd()))
        else:
            self._find_scan = (document, revision, query, flags, cursor)
            self._find_scan_timer.start(1)
        # The visible query is already highlighted. Publishing identical Qt
        # selections every slice would repaint the page throughout the scan.
        if self._find_scan is None:
            self.refresh_find_selections()

    def refresh_visible_find(self):
        if self.search_controls():
            self.refresh_find_selections()

    def update_find_position(self):
        if (self.loading or self._load_details_pending or not self.search_controls()
                or not self.find_matches):
            return
        position = self.editor.textCursor().position()
        index = max((i for i, (start, _) in enumerate(self.find_matches)
                     if start <= position), default=0)
        if index != self.find_index:
            self.find_index = index
            self.refresh_find_selections()

    def refresh_find_selections(self):
        selections = []
        document = self.editor.document()
        first = self.editor.cursorForPosition(QPoint(0, 0)).block().position()
        last = self.editor.cursorForPosition(self.editor.viewport().rect().bottomRight()).block()
        end_visible = last.position() + last.length()
        begin = max(0, bisect_left(self.find_matches, (first,)) - 1)
        stop = bisect_right(self.find_matches, (end_visible, document.characterCount()))
        matches = [(index, *self.find_matches[index]) for index in range(begin, stop)]
        if self._find_scan is not None:
            _, _, query, flags, _ = self._find_scan
            snippet = QTextCursor(document)
            snippet.setPosition(first)
            snippet.setPosition(min(end_visible, document.characterCount() - 1),
                                QTextCursor.MoveMode.KeepAnchor)
            self._visible_find_document.setPlainText(snippet.selectedText())
            cursor = self._visible_find_document.find(query, 0, flags)
            matches = []
            while not cursor.isNull():
                matches.append((-1, first + cursor.selectionStart(), first + cursor.selectionEnd()))
                cursor = self._visible_find_document.find(query, cursor, flags)
        for index, start, end in matches:
            current = (index == self.find_index if self._find_scan is None else
                       start == self.editor.textCursor().position())
            selection = QTextEdit.ExtraSelection()
            selection.cursor = QTextCursor(self.editor.document())
            selection.cursor.setPosition(start)
            selection.cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
            color = QColor(self.theme['search_current'])
            if not current:
                color.setAlpha(100)
            style = QTextCharFormat()
            style.setBackground(color)
            if current:
                style.setForeground(QColor(self.theme['search_text']))
            selection.format = style
            selections.append(selection)
        self.editor._find_selections = selections
        self.editor.refresh_extra_selections()
        total = len(self.find_matches)
        controls = self.search_controls()
        if controls:
            controls[3].setText('Searching…' if self._find_scan is not None else
                                f"{self.find_index + 1} of {total}" if total else "0 matches")
            controls[4].setEnabled(bool(total) or self._find_scan is not None)
            controls[5].setEnabled(bool(total) or self._find_scan is not None)
        self.replace_next_button.setEnabled(bool(total) and self._find_scan is None)
        self.replace_all_button.setEnabled(bool(total) and self._find_scan is None)

    def move_find_match(self, direction):
        if self._find_scan is not None:
            document, _, query, flags, _ = self._find_scan
            position = self.editor.textCursor().position()
            if direction < 0:
                flags |= QTextDocument.FindFlag.FindBackward
            search_document = self.ensure_find_document(document)
            cursor = search_document.find(query, max(0, position + (1 if direction > 0 else 0)), flags)
            if cursor.isNull():
                cursor = search_document.find(query, document.characterCount() - 1 if direction < 0 else 0, flags)
            if not cursor.isNull():
                target = QTextCursor(document)
                target.setPosition(cursor.selectionStart())
                self.editor.setTextCursor(target)
                self.editor.ensureCursorVisible()
                self.refresh_find_selections()
            return
        if not self.find_matches:
            return
        self.find_index = (self.find_index + direction) % len(self.find_matches)
        start, _ = self.find_matches[self.find_index]
        cursor = self.editor.textCursor()
        cursor.setPosition(start)
        self.editor.setTextCursor(cursor)
        self.editor.ensureCursorVisible()
        self.refresh_find_selections()

    def replace_current_match(self):
        if self._find_scan is not None or not self.replace_footer.isVisible() or not self.find_matches:
            return
        start, end = self.find_matches[self.find_index]
        replacement = self.replace_input.text()
        cursor = QTextCursor(self.editor.document())
        cursor.setPosition(start)
        cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        cursor.insertText(replacement)
        self.editor.setTextCursor(cursor)
        self.update_find_matches()
        if self.find_matches:
            next_position = cursor.position()
            self.find_index = next((i for i, (match_start, _) in enumerate(self.find_matches)
                                    if match_start >= next_position), 0)
            target = QTextCursor(self.editor.document())
            target.setPosition(self.find_matches[self.find_index][0])
            self.editor.setTextCursor(target)
            self.editor.ensureCursorVisible()
            self.refresh_find_selections()

    def replace_all_matches(self):
        if self._find_scan is not None or not self.replace_footer.isVisible() or not self.find_matches:
            return
        replacement = self.replace_input.text()
        cursor = QTextCursor(self.editor.document())
        cursor.beginEditBlock()
        for start, end in reversed(self.find_matches):
            cursor.setPosition(start)
            cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
            cursor.insertText(replacement)
        cursor.endEditBlock()
        self.update_find_matches()

    def has_unsaved_changes(self):
        if not self._saved_components_valid:
            return self.document_source() != self._saved_text
        if self.editor.source_stats.dirty or self.scratchpad_editor.source_stats.dirty:
            return True
        anchor = self._scratch_anchor.position() if self._scratch_anchor else None
        if self._scratch_raw and anchor != self._saved_anchor:
            # Undo can restore the text while leaving a metadata insertion
            # cursor at a different boundary. Compare serialization in that case.
            return self.document_source() != self._saved_text
        return False

    @property
    def _saved_text(self):
        return self._saved_source

    @_saved_text.setter
    def _saved_text(self, text):
        self._saved_source = text
        self._saved_components_valid = (hasattr(self, 'scratchpad_editor')
                                        and self.document_source() == text)
        if self._saved_components_valid:
            self.editor.source_stats.mark_saved()
            self.scratchpad_editor.source_stats.mark_saved()
            self._saved_anchor = self._scratch_anchor.position() if self._scratch_anchor else None

    def update_title(self):
        if self.loading or self.editor._loading_document:
            return
        self.reload_action.setEnabled(self.current_file is not None)
        name = self.current_file.name if self.current_file else "Untitled"
        dirty = self.has_unsaved_changes()
        if dirty and self.current_file is not None:
            # Keep the first pending save deadline while typing in a nested note.
            if not self._autosave_timer.isActive() or not parent_name(self._project_color_raw):
                self._autosave_timer.start(750)
        else:
            self._autosave_timer.stop()
        title = name + ("*" if dirty else "")
        if self._active_tab >= 0:
            self._tabs[self._active_tab]['path'] = self.current_file
            tab = self._tabs[self._active_tab]
            if tab.get('history'):
                tab['history'][tab['history_index']] = self.current_file
            elif self.current_file is not None:
                tab['history'] = [self.current_file]
                tab['history_index'] = 0
            self.tab_bar.setTabText(self._active_tab, title.replace('&', '&&'))
            self.tab_bar.setTabToolTip(self._active_tab, str(self.current_file) if self.current_file else "Not saved yet")
            self.update_tab_navigation()
        self.document_path_popup.refresh_path()
        self.menuBar().position_title()
        self.setWindowTitle(("*" if dirty else "") + name + " — " + APP_NAME)

    def update_status(self):
        self.update_headings()
        count = self.editor.source_stats.word_count
        self.tts_minutes_label.setText(f"TTS Minutes: {count / 150:.1f}")
        self.count_label.setText(f"{count} word{'s' if count != 1 else ''}")

    def show_alternative_sentences(self, cursor):
        dialog = AlternativeSentencesDialog(self, cursor)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def closeEvent(self, event):  # noqa: N802
        if getattr(self, "_updating", False) or self.confirm_close_tabs():
            self._autosave_timer.stop()
            self.kokoro_footer.shutdown()
            self.ai_panel.cancel_request()
            self.reference_tools.cancel()
            self.project_search.cancel()
            self.settings.setValue("window_geometry", self.saveGeometry())
            self.settings.setValue("window_normal_geometry", self.normalGeometry())
            self.settings.setValue("window_maximized", self.isMaximized())
            self.settings.sync()
            event.accept()
        else:
            event.ignore()

    def show_updates(self):
        dialog = UpdatesDialog(self)
        dialog.exec()
        dialog.deleteLater()


def configure_window_platform():
    # Native Wayland cannot report or restore top-level window positions. Use
    # XWayland when available, while respecting an explicit platform choice.
    if (sys.platform.startswith('linux') and os.environ.get('WAYLAND_DISPLAY')
            and os.environ.get('DISPLAY')):
        os.environ.setdefault('QT_QPA_PLATFORM', 'xcb;wayland')


def main() -> int:
    parser = argparse.ArgumentParser(prog="write-app", description="Write: a native Markdown and text editor")
    parser.add_argument("--version", action="version",
                        version=f"{APP_NAME} {Path(__file__).with_name('VERSION').read_text().strip()}")
    parser.add_argument("file", nargs="?", type=Path, help="note to open")
    args = parser.parse_args()
    configure_window_platform()
    app = QApplication(sys.argv[:1])
    app.setApplicationName(APP_NAME)
    app.setApplicationDisplayName(APP_NAME)
    app.setOrganizationName(APP_NAME)
    app.setDesktopFileName("write.desktop")
    app.setWindowIcon(QIcon(str(Path(__file__).resolve().with_name("write.svg"))))
    app.write_system_palette = QPalette(app.palette())
    app.setStyle('Fusion')
    window = MainWindow(args.file)
    window.show()
    try:
        return app.exec()
    finally:
        # Destroy the widget tree while QApplication and Python are still
        # alive, before interpreter finalization collects wrapper cycles.
        window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


if __name__ == "__main__":
    raise SystemExit(main())
