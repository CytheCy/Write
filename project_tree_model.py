"""A project tree whose Markdown notes can be children of sibling notes."""

from functools import lru_cache
from pathlib import Path
from stat import S_ISREG
from urllib.parse import quote, unquote

from PySide6.QtCore import QAbstractItemModel, QFileInfo, QFileSystemWatcher, QModelIndex, Qt
from PySide6.QtWidgets import QFileIconProvider

from project_colors import COLOR_HEADER, PARENT_HEADER, _read_color


def parent_header(name):
    return f'<!-- write-project-parent: {quote(name, safe="")} -->\n'


def parent_name(header):
    # The color marker may precede the parent marker.
    match = PARENT_HEADER.match(COLOR_HEADER.sub('', header))
    return unquote(match[1]) if match else None


def read_parent(path):
    try:
        info = path.stat()
    except OSError:
        return None
    if not S_ISREG(info.st_mode):
        return None
    # A save should only reread the changed note, even in a large folder.
    return _read_parent(path, (info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size))


@lru_cache(maxsize=2048)
def _read_parent(path, signature):
    try:
        with open(path, 'rb') as stream:
            header = stream.read(1024).decode('utf-8-sig', errors='replace')
    except OSError:
        return None
    return parent_name(header)


class _Node:
    def __init__(self, path):
        self.path = Path(path)
        self.parent = None
        self.children = []
        self.scanned = False


class ProjectTreeModel(QAbstractItemModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._nodes = {}
        self._root = None
        self._watcher = QFileSystemWatcher(self)
        self._watcher.directoryChanged.connect(self.refresh)
        self._icons = QFileIconProvider()

    def setRootPath(self, path):
        path = Path(path).absolute()
        self.beginResetModel()
        if self._watcher.directories():
            self._watcher.removePaths(self._watcher.directories())
        self._nodes = {}
        self._root = self._node(path)
        self._root.scanned = False
        self.endResetModel()
        return self.index(str(path))

    def _node(self, path):
        path = Path(path).absolute()
        if path not in self._nodes:
            self._nodes[path] = _Node(path)
        return self._nodes[path]

    def _folder_rows(self, folder):
        """Build a fresh hierarchy without changing the rows Qt is displaying."""
        paths = sorted((path for path in folder.path.iterdir() if not path.name.startswith('.')),
                       key=lambda p: (not p.is_dir(), p.name.casefold(), p.name))
        children = [self._node(path) for path in paths]
        siblings = {node.path.name: node for node in children
                    if node.path.suffix.lower() == '.md' and not node.path.is_dir()}
        parents = {name: read_parent(node.path) for name, node in siblings.items()}
        rows = {node: [] for node in siblings.values()}
        rows[folder] = []
        for node in children:
            parent = siblings.get(parents.get(node.path.name), folder)
            # Ignore malformed cycles so every file remains reachable.
            seen = {node}
            cursor = parent
            while cursor is not folder and cursor not in seen:
                seen.add(cursor)
                cursor = siblings.get(parents[cursor.path.name], folder)
            rows[parent if cursor is folder else folder].append(node)
        return rows

    def _scan(self, folder):
        if folder.scanned or not folder.path.is_dir():
            return
        folder.scanned = True
        self._watcher.addPath(str(folder.path))
        try:
            rows = self._folder_rows(folder)
        except OSError:
            return
        for parent, children in rows.items():
            parent.children = children
            for child in children:
                child.parent = parent

    def refresh(self, folder):
        node = self._nodes.get(Path(folder).absolute())
        if node is None or not node.scanned:
            return
        try:
            rows = self._folder_rows(node)
        except OSError:
            return
        # Creation and QSaveFile can each trigger another directory notification.
        # Leave unchanged rows (including the active editor's selection) alone.
        if all(parent.children == children for parent, children in rows.items()):
            return
        # Detach children before removing their parents, including notes whose
        # parent disappeared. Subdirectories manage their own rows.
        previous = [node]
        for parent in previous:
            previous.extend(child for child in parent.children
                            if child.children and not child.scanned)
        for parent in reversed(previous):
            keep = set(rows.get(parent, ()))
            for i in reversed(range(len(parent.children))):
                if parent.children[i] not in keep:
                    self.beginRemoveRows(self._index_for(parent), i, i)
                    parent.children.pop(i).parent = None
                    self.endRemoveRows()
        # Both lists follow filename order. Attach new parents before their children.
        pending = [node]
        while pending:
            parent = pending.pop()
            for i, child in enumerate(rows[parent]):
                if rows.get(child):
                    pending.append(child)
                if i < len(parent.children) and parent.children[i] is child:
                    continue
                self.beginInsertRows(self._index_for(parent), i, i)
                child.parent = parent
                parent.children.insert(i, child)
                self.endInsertRows()

    def _index_for(self, node):
        if node is self._root:
            return self.createIndex(0, 0, node)
        if node is None or node.parent is None:
            return QModelIndex()
        return self.createIndex(node.parent.children.index(node), 0, node)

    def index(self, row, column=0, parent=QModelIndex()):
        if isinstance(row, (str, Path)):
            path = Path(row).absolute()
            if self._root is None:
                return QModelIndex()
            if path == self._root.path:
                return self._index_for(self._root)
            if (not path.is_relative_to(self._root.path)
                    or any(part.startswith('.') for part in path.relative_to(self._root.path).parts)
                    or not path.exists()):
                return QModelIndex()
            folder = self._node(path.parent)
            if folder is not self._root and folder.parent is None:
                self.index(str(folder.path))
            self._scan(folder)
            return self._index_for(self._nodes.get(path))
        if column != 0 or row < 0:
            return QModelIndex()
        node = parent.internalPointer() if parent.isValid() else None
        if node is None:
            return self.createIndex(0, 0, self._root) if row == 0 and self._root else QModelIndex()
        self._scan(node if node.path.is_dir() else self._node(node.path.parent))
        return self.createIndex(row, 0, node.children[row]) if row < len(node.children) else QModelIndex()

    def parent(self, index):
        if not index.isValid():
            return QModelIndex()
        return self._index_for(index.internalPointer().parent)

    def rowCount(self, parent=QModelIndex()):
        if not parent.isValid():
            return 1 if self._root else 0
        node = parent.internalPointer()
        if node.path.is_dir():
            self._scan(node)
        elif node.parent and node.parent.path.is_dir():
            self._scan(node.parent)
        return len(node.children)

    def columnCount(self, _parent=QModelIndex()):
        return 1

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        node = index.internalPointer()
        if role == Qt.ItemDataRole.DisplayRole:
            return node.path.name
        if role == Qt.ItemDataRole.ToolTipRole:
            return str(node.path)
        if role == Qt.ItemDataRole.DecorationRole:
            return self._icons.icon(QFileInfo(str(node.path)))
        return None

    def flags(self, index):
        return (Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable) if index.isValid() else Qt.ItemFlag.NoItemFlags

    def hasChildren(self, parent=QModelIndex()):
        return self.rowCount(parent) > 0

    def filePath(self, index):
        return str(index.internalPointer().path) if index.isValid() else ''

    def isDir(self, index):
        return index.isValid() and index.internalPointer().path.is_dir()

    def file_color(self, index):
        path = Path(self.filePath(index))
        if not index.isValid() or self.isDir(index) or path.suffix.lower() not in {'.md', '.markdown'}:
            return None
        try:
            stat = path.stat()
        except OSError:
            return None
        return _read_color(str(path), (stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size))

    def refresh_color(self, path):
        index = self.index(str(path))
        if index.isValid():
            self.dataChanged.emit(index, index)
