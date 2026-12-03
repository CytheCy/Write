"""A source-editor layout that measures paragraphs as they enter the viewport.

QTextDocument remains the authoritative text/undo model. QTextLayout performs
shaping, wrapping, bidi, selection and caret drawing. Offscreen paragraph
heights are estimates, indexed by a Fenwick tree for logarithmic position lookup.
The main editor contains source paragraphs, not rich-text frames or tables;
Write draws its table presentation separately.
"""
from math import ceil

from PySide6.QtCore import QPointF, QRectF, QSizeF, Qt, QTimer, Signal
from PySide6.QtGui import (QAbstractTextDocumentLayout, QFontMetricsF, QPalette,
                          QTextFormat, QTextLayout)


class Heights:
    def __init__(self, values):
        self.values = list(values)
        self.tree = [0.0] + self.values.copy()
        for index in range(1, len(self.tree)):
            parent = index + (index & -index)
            if parent < len(self.tree):
                self.tree[parent] += self.tree[index]

    def prefix(self, count):
        total = 0.0
        while count:
            total += self.tree[count]
            count -= count & -count
        return total

    def set(self, index, value):
        delta = value - self.values[index]
        self.values[index] = value
        index += 1
        while index < len(self.tree):
            self.tree[index] += delta
            index += index & -index
        return abs(delta) > 0.01

    def at(self, height):
        index, total = 0, 0.0
        step = 1 << (len(self.values).bit_length() - 1)
        while step:
            candidate = index + step
            if candidate < len(self.tree) and total + self.tree[candidate] <= height:
                total += self.tree[candidate]
                index = candidate
            step >>= 1
        return min(index, len(self.values) - 1)


class ViewportDocumentLayout(QAbstractTextDocumentLayout):
    # The old bottom and height delta let the view compensate for newly
    # measured paragraphs above it without shaping the rest of the document.
    blockHeightChanged = Signal(float, float)

    def __init__(self, document):
        super().__init__(document)
        self.heights = Heights([24.0])
        self.measured = {}
        self._measured_blocks = {}
        self._measured_sources = {}
        self.signature = None
        self._notifying = False
        self.attaching = False
        self._size_timer = QTimer(self)
        self._size_timer.setSingleShot(True)
        self._size_timer.timeout.connect(self._emit_size)

    def _width(self):
        return max(1.0, self.document().textWidth() - self.document().documentMargin() * 2)

    def _sync(self):
        if self.attaching and self.signature is not None:
            return
        document = self.document()
        signature = (document.defaultFont().toString(), self._width(),
                     document.documentMargin(), getattr(document, '_write_spacing', 0))
        if signature != self.signature or len(self.heights.values) != document.blockCount():
            retained = ([(block, self.measured[number])
                         for number, block in self._measured_blocks.items()
                         if (number in self.measured and block.isValid()
                             and self._measured_sources.get(number) ==
                             (block.revision(), block.text()))]
                        if signature == self.signature else [])
            self.signature = signature
            metrics = QFontMetricsF(document.defaultFont())
            line_height = float(ceil(metrics.height()))
            columns = max(1, int(self._width() / max(1.0, metrics.averageCharWidth())))
            spacing = getattr(document, '_write_spacing', 0)
            texts = getattr(document, '_write_source_lines', ())
            if len(texts) == document.blockCount():
                values = [line_height * max(1, ceil(len(text) / columns)) + spacing for text in texts]
            else:
                values = []
                block = document.firstBlock()
                while block.isValid():
                    values.append(line_height * max(1, ceil((block.length() - 1) / columns)) + spacing)
                    block = block.next()
            self.heights = Heights(values or [line_height])
            self.measured.clear()
            self._measured_blocks.clear()
            self._measured_sources.clear()
            # QTextBlocks follow insertions and deletions. Keep the measured
            # geometry of surviving paragraphs instead of replacing the entire
            # visible region with estimates whenever Enter changes blockCount.
            for block, height in retained:
                number = block.blockNumber()
                self.measured[number] = height
                self._measured_blocks[number] = block
                self._measured_sources[number] = (block.revision(), block.text())
                self.heights.set(number, height + spacing)

    def _measure(self, block):
        self._sync()
        number = block.blockNumber()
        layout = block.layout()
        # Positions and retained block handles can be reassigned during edits.
        # Reuse a height only for the source that was actually shaped for it.
        source = (block.revision(), block.text())
        if (number not in self.measured
                or self._measured_sources.get(number) != source):
            layout.setFont(self.document().defaultFont())
            layout.setTextOption(self.document().defaultTextOption())
            layout.beginLayout()
            y = 0.0
            while True:
                line = layout.createLine()
                if not line.isValid():
                    break
                line.setLineWidth(self._width())
                line.setPosition(QPointF(0, y))
                y += line.height()
            layout.endLayout()
            height = y if layout.lineCount() else QFontMetricsF(self.document().defaultFont()).height()
            spacing = getattr(self.document(), '_write_spacing', block.blockFormat().bottomMargin())
            old_height = self.heights.values[number]
            old_bottom = self.document().documentMargin() + self.heights.prefix(number + 1)
            changed = self.heights.set(number, height + spacing)
            self.measured[number] = height
            self._measured_blocks[number] = block
            self._measured_sources[number] = source
            if changed:
                self.blockHeightChanged.emit(old_bottom, height + spacing - old_height)
                self._notify_size()
        margin = self.document().documentMargin()
        layout.setPosition(QPointF(margin, margin + self.heights.prefix(number)))
        return layout

    def _notify_size(self):
        if not self._size_timer.isActive():
            self._size_timer.start(0)

    def _emit_size(self):
        if not self._notifying:
            self._notifying = True
            try:
                self.documentSizeChanged.emit(self.documentSize())
            finally:
                self._notifying = False

    def documentChanged(self, position, removed, added):
        if self.attaching:
            if removed == 0 and added == 0:
                block = self.document().findBlock(position)
                self.measured.pop(block.blockNumber(), None)
                self._measured_blocks.pop(block.blockNumber(), None)
                self._measured_sources.pop(block.blockNumber(), None)
            return
        self._sync()
        document = self.document()
        first = document.findBlock(position).blockNumber()
        last = document.findBlock(min(position + added, document.characterCount() - 1)).blockNumber()
        for number in range(max(0, first), last + 1):
            self.measured.pop(number, None)
            self._measured_blocks.pop(number, None)
            self._measured_sources.pop(number, None)
        self._notify_size()
        self.update.emit()

    def documentSize(self):
        self._sync()
        margin = self.document().documentMargin()
        return QSizeF(max(1.0, self.document().textWidth()),
                      self.heights.prefix(len(self.heights.values)) + margin * 2)

    def pageCount(self):
        return 1

    def frameBoundingRect(self, frame):
        return QRectF(QPointF(), self.documentSize())

    def blockBoundingRect(self, block):
        if not block.isValid():
            return QRectF()
        layout = self._measure(block)
        return QRectF(layout.position().x(), layout.position().y(), self._width(),
                      self.measured[block.blockNumber()])

    def hitTest(self, point, accuracy):
        self._sync()
        margin = self.document().documentMargin()
        if point.y() >= self.documentSize().height() - margin:
            return self.document().characterCount() - 1
        number = self.heights.at(max(0.0, point.y() - margin))
        block = self.document().findBlockByNumber(number)
        layout = self._measure(block)
        local = point - layout.position()
        for index in range(layout.lineCount()):
            line = layout.lineAt(index)
            if local.y() < line.y() + line.height() or index == layout.lineCount() - 1:
                if accuracy == Qt.HitTestAccuracy.ExactHit and not line.naturalTextRect().contains(local):
                    return -1
                return block.position() + line.xToCursor(local.x())
        return block.position()

    def draw(self, painter, context):
        self._sync()
        clip = context.clip if context.clip.isValid() else painter.clipBoundingRect()
        margin = self.document().documentMargin()
        first = self.heights.at(max(0.0, clip.top() - margin))
        block = self.document().findBlockByNumber(first)
        painter.save()
        painter.setPen(context.palette.color(QPalette.ColorRole.Text))
        while block.isValid():
            layout = self._measure(block)
            if layout.position().y() > clip.bottom():
                break
            selections = []
            for selection in context.selections:
                cursor = selection.cursor
                start = max(block.position(), cursor.selectionStart())
                end = min(block.position() + block.length(), cursor.selectionEnd())
                full = selection.format.boolProperty(QTextFormat.Property.FullWidthSelection)
                if end > start or (full and cursor.block() == block):
                    item = QTextLayout.FormatRange()
                    item.start = max(0, start - block.position())
                    item.length = max(1, end - start)
                    item.format = selection.format
                    if full:
                        for index in range(layout.lineCount()):
                            line = layout.lineAt(index)
                            if (item.start < line.textStart() + max(1, line.textLength())
                                    and item.start + item.length > line.textStart()):
                                painter.fillRect(QRectF(layout.position().x(),
                                                        layout.position().y() + line.y(),
                                                        self._width(), line.height()),
                                                 item.format.background())
                    selections.append(item)
            # QTextLayout already applies its own position. The supplied point
            # is an additional frame offset, not the block's absolute origin.
            layout.draw(painter, QPointF(), selections, clip)
            position = context.cursorPosition - block.position()
            if 0 <= position < block.length():
                layout.drawCursor(painter, QPointF(), position,
                                  self.property('cursorWidth') or 1)
            block = block.next()
        painter.restore()
