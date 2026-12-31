#!/usr/bin/env python3
#
# SPDX-License-Identifier: GPL-3.0-or-later
# Concept by Lluc Sumoy. Written with AI assistance.
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of #!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# This software is free open source, with the licensing limitations of its components.
# Concept by Lluc Sumoy (pxmind@gmail.com). Written with AI assistance. 

"""emlview: a viewer for folders of .eml files (and Maildir cur/new).
Typing filters the list; Enter searches the whole notmuch index.

Usage: emlview.py [--edit] [folder-or-message]

Ctrl+E (or right-click) exports copies of the selected messages; Ctrl+Shift+C
copies their file paths. Both work without --edit.

Read-only unless started with --edit. Editing works only inside the starting
folder: Del moves the selected messages to "<folder>-trash" next to it,
Ctrl+M moves them to another folder, Ctrl+Z undoes. In the folder tree,
Ctrl+N creates a folder and F2 renames one.

Vim keys: j k move, h l change pane, gg G first/last, J K extend the selection,
/ filters, and with --edit dd deletes and u undoes. Nothing is ever erased.
Debian: apt install python3-pyqt6 python3-pyqt6.qtwebengine notmuch
"""
import base64
import binascii
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import tempfile
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from pathlib import Path

from PyQt6.QtCore import QEvent, QObject, Qt, QUrl
from PyQt6.QtGui import (QAction, QDesktopServices, QIcon, QKeyEvent, QKeySequence,
                         QShortcut)
from PyQt6.QtWebEngineCore import (QWebEnginePage, QWebEngineProfile,
                                   QWebEngineSettings, QWebEngineUrlRequestInterceptor)
from PyQt6.QtWebEngineWidgets import QWebEngineView
from PyQt6.QtWidgets import (QAbstractItemView, QApplication, QDialog, QDialogButtonBox,
                             QFileDialog, QHBoxLayout, QInputDialog, QLineEdit,
                             QMainWindow, QMessageBox, QPushButton, QSplitter,
                             QTreeWidget, QTreeWidgetItem, QVBoxLayout,
                             QWidget)

# Attachments of these types are never launched, only saved.
NEVER_OPEN = {".desktop", ".sh", ".py", ".pl", ".exe", ".bat", ".cmd", ".com",
              ".msi", ".scr", ".js", ".vbs", ".jar", ".appimage", ".run",
              ".html", ".htm", ".svg", ".xhtml"}


def read_message(path):
    with open(path, "rb") as fh:  # mail files are only ever opened for reading
        return BytesParser(policy=policy.default).parse(fh)


def read_headers(path):
    lines = []
    with open(path, "rb") as fh:
        for line in fh:
            if line in (b"\n", b"\r\n"):
                break
            lines.append(line)
    return BytesParser(policy=policy.default).parsebytes(b"".join(lines), headersonly=True)


def header(msg, name):
    try:
        return str(msg.get(name, "") or "")
    except Exception:  # malformed headers are common in old mail
        return "(unreadable header)"


def sort_date(msg):
    try:
        return parsedate_to_datetime(header(msg, "date")).astimezone().strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ""


def notmuch_search(query, limit=500):
    """One file per matching message, newest first. Only reads the index."""
    out = subprocess.run(
        ["notmuch", "search", "--format=json", "--output=files", "--duplicate=1",
         "--sort=newest-first", f"--limit={limit}", "--", query],
        capture_output=True, check=True, timeout=60)
    return [Path(name) for name in json.loads(out.stdout)]


def move_file(source, folder):
    """Move one message into folder without ever overwriting. Returns the new path."""
    if (folder / "cur").is_dir():  # a Maildir folder: messages live in cur/
        folder = folder / "cur"
    name = source.name
    if folder.name == "cur" and source.parent.name == "new" and ":" not in name:
        name += ":2,"
    target = folder / name
    if target == source:
        return source
    if target.exists():
        raise FileExistsError(f"{target} already exists")
    os.rename(source, target)
    return target


def export_messages(paths, folder):
    """Copy messages byte for byte as .eml files, plus a list with SHA-256 sums.

    Returns the list file. Existing files are never overwritten."""
    rows = []
    for source in paths:
        data = source.read_bytes()
        msg = read_headers(source)
        stamp = sort_date(msg)[:10] or "undated"
        subject = re.sub(r"[^\w .-]+", " ", header(msg, "subject"))
        stem = f"{stamp} {' '.join(subject.split())[:60] or 'no subject'}"
        number = 1
        while True:
            target = folder / (f"{stem}.eml" if number == 1 else f"{stem} ({number}).eml")
            try:
                with open(target, "xb") as out:  # fails if the name is taken
                    out.write(data)
                break
            except FileExistsError:
                number += 1
        os.utime(target, ns=(source.stat().st_atime_ns, source.stat().st_mtime_ns))
        rows.append(f"{hashlib.sha256(data).hexdigest()}  {target.name}\n# original: {source}\n"
                    f"# Message-ID: {' '.join(header(msg, 'message-id').split()) or '(none)'}\n")
    number = 1
    while True:
        listing = folder / ("SHA256SUMS.txt" if number == 1 else f"SHA256SUMS ({number}).txt")
        try:
            with open(listing, "x", encoding="utf-8", errors="surrogateescape") as out:
                out.writelines(rows)
            return listing
        except FileExistsError:
            number += 1


def is_message(path):
    if not path.is_file():
        return False
    return path.suffix.lower() == ".eml" or path.parent.name in ("cur", "new")


def decode_text(part):
    try:
        return part.get_content()
    except Exception:  # unknown or wrong charset
        return (part.get_payload(decode=True) or b"").decode("utf-8", "replace")


def attachments(msg):
    """Every file in the message, however deeply nested."""
    if msg.get_content_maintype() == "multipart":
        return [found for part in msg.iter_parts() for found in attachments(part)]
    is_body = (msg.get_content_type() in ("text/plain", "text/html")
               and msg.get_content_disposition() != "attachment"
               and not msg.get_filename())
    return [] if is_body else [msg]


def render(msg):
    """Return a self-contained HTML page for one message."""
    body = msg.get_body(preferencelist=("html", "plain"))
    if body is None:
        content = "<p><i>No text body.</i></p>"
    elif body.get_content_type() == "text/html":
        content = decode_text(body)
        for part in msg.walk():
            cid = header(part, "content-id").strip("<> ")
            data = part.get_payload(decode=True) if cid else None
            if data and part.get_content_maintype() == "image":
                uri = f"data:{part.get_content_type()};base64,{base64.b64encode(data).decode()}"
                content = content.replace(f"cid:{cid}", uri)
    else:
        content = f"<pre style='white-space:pre-wrap'>{html.escape(decode_text(body))}</pre>"

    rows = "".join(
        f"<div><b>{name}:</b> {html.escape(header(msg, name))}</div>"
        for name in ("From", "To", "Cc", "Date", "Subject", "Message-ID") if header(msg, name))
    csp = ("default-src 'none'; img-src data:; style-src 'unsafe-inline'; "
           "form-action 'none'")
    content = re.sub(r"<meta[^>]+http-equiv\s*=\s*['\"]?refresh[^>]*>", "", content, flags=re.I)
    return (f"<!doctype html><meta charset='utf-8'>"
            f"<meta http-equiv='Content-Security-Policy' content=\"{csp}\">"
            f"<div style='font:13px sans-serif;background:#eee;color:#000;padding:8px;"
            f"margin-bottom:12px'>{rows}</div>{content}")


class Offline(QWebEngineUrlRequestInterceptor):
    """Block every request except our own rendered page and inline data."""
    def __init__(self, page_dir):
        super().__init__()
        self.page_dir = str(Path(page_dir).resolve())

    def interceptRequest(self, info):
        url = info.requestUrl()
        ours = url.isLocalFile() and str(Path(url.toLocalFile()).resolve().parent) == self.page_dir
        if not (ours or url.scheme() == "data"):
            info.block(True)


class MailPage(QWebEnginePage):
    def acceptNavigationRequest(self, url, kind, is_main_frame):
        if kind == QWebEnginePage.NavigationType.NavigationTypeLinkClicked:
            if url.scheme() in ("http", "https", "mailto"):
                answer = QMessageBox.question(None, "Open link?", url.toString()[:500])
                if answer == QMessageBox.StandardButton.Yes:
                    QDesktopServices.openUrl(url)
            return False
        return url.isLocalFile()


def is_maildir_part(path):
    """True for the cur, new and tmp directories inside a Maildir folder."""
    return path.name in ("cur", "new", "tmp") and (path.parent / "cur").is_dir()


def folder_name(name):
    """Decode IMAP's modified UTF-7 (how Dovecot stores accented folder names)."""
    def decode(match):
        if not match[1]:
            return "&"
        try:
            data = match[1].replace(",", "/")
            return base64.b64decode(data + "=" * (-len(data) % 4)).decode("utf-16-be")
        except (binascii.Error, UnicodeDecodeError):
            return match[0]
    return re.sub(r"&([A-Za-z0-9+,]*)-", decode, name)


def subfolders(path):
    """Directories directly inside path, without cur/new/tmp."""
    try:
        with os.scandir(path) as entries:
            found = [Path(e.path) for e in entries if e.is_dir(follow_symlinks=False)]
    except OSError:
        return []
    return [p for p in found if not is_maildir_part(p)]


def maildir_parts(path):
    """['A', 'B'] for a Maildir++ folder named .A.B, otherwise an empty list."""
    if path.name.startswith(".") and (path / "cur").is_dir():
        return [p for p in path.name.split(".") if p]
    return []


def check_name(name, dotted):
    if not name or "/" in name or "\0" in name or name in ("cur", "new", "tmp"):
        raise ValueError("That name is empty or not allowed.")
    if name.startswith(".") or (dotted and "." in name):
        raise ValueError("Folder names cannot use dots here (Maildir++ uses them for levels).")


def create_folder(parent, name, level=None):
    """Create a folder. level is (directory, parts) for a Maildir++ parent."""
    if level is None and ((parent / "cur").is_dir()
                          or any(maildir_parts(p) for p in subfolders(parent))):
        level = (parent, [])
    check_name(name, level is not None)
    if level is None:
        target = parent / name
        target.mkdir()
        return target
    directory, parts = Path(level[0]), list(level[1])
    wanted = parts + [name]
    if any(maildir_parts(p)[:len(wanted)] == wanted for p in subfolders(directory)):
        raise FileExistsError(f"{name} already exists")
    target = directory / ("." + ".".join(wanted))
    target.mkdir()
    for part in ("cur", "new", "tmp"):
        (target / part).mkdir()
    return target


def rename_folder(path, name, level=None):
    """Rename without merging or overwriting. Returns [(new, old), ...] for undo.

    For Maildir++ every subfolder (.A.B under .A) is renamed with its parent."""
    check_name(name, level is not None)
    if level is None:
        pairs = [(path.parent / name, path)]
    else:
        directory, parts = Path(level[0]), list(level[1])
        wanted = parts[:-1] + [name]
        found = {p: maildir_parts(p) for p in subfolders(directory)}
        if wanted != parts and any(f[:len(wanted)] == wanted for f in found.values()):
            raise FileExistsError(f"{name} already exists")
        pairs = [(directory / ("." + ".".join(wanted + f[len(parts):])), old)
                 for old, f in found.items() if f[:len(parts)] == parts]
    pairs = [(new, old) for new, old in pairs if new != old]
    for new, _ in pairs:
        if new.exists():
            raise FileExistsError(f"{new} already exists")
    done = []
    try:
        for new, old in pairs:
            os.rename(old, new)
            done.append((new, old))
    except OSError:
        for new, old in reversed(done):  # all or nothing
            os.rename(new, old)
        raise
    return done


class FolderTree(QTreeWidget):
    """Folders under root. Maildir++ names such as .A.B are shown nested (A > B)."""
    PATH = Qt.ItemDataRole.UserRole
    LOADED = Qt.ItemDataRole.UserRole + 1
    LEVEL = Qt.ItemDataRole.UserRole + 2  # (directory, parts) of a Maildir++ folder

    def __init__(self, root):
        super().__init__()
        self.root = root
        self.setHeaderHidden(True)
        self.itemExpanded.connect(self.populate)
        self.reload()

    def reload(self):
        """Read the folders again, keeping what was open and selected."""
        def walk(item, key):
            yield key, item
            for i in range(item.childCount()):
                yield from walk(item.child(i), key + (item.child(i).text(0),))

        opened, current = set(), None
        if self.topLevelItemCount():
            for key, item in walk(self.topLevelItem(0), ()):
                if item.isExpanded():
                    opened.add(key)
                if item is self.currentItem():
                    current = key
        self.blockSignals(True)
        self.clear()
        top = self.make_item(self.root.name or str(self.root), self.root)
        self.addTopLevelItem(top)
        self.populate(top)
        top.setExpanded(True)
        pending = [(top, ())]
        while pending:
            item, key = pending.pop()
            if key in opened:
                self.populate(item)
                item.setExpanded(True)
            if key == current:
                self.setCurrentItem(item)
            pending += [(item.child(i), key + (item.child(i).text(0),))
                        for i in range(item.childCount())]
        self.blockSignals(False)

    def select_path(self, path):
        """Open the tree down to a folder and select it."""
        pending = [self.topLevelItem(0)]
        while pending:
            item = pending.pop()
            real = item.data(0, self.PATH)
            if real and Path(real) == path:
                self.setCurrentItem(item)
                self.scrollToItem(item)
                return
            level = item.data(0, self.LEVEL)
            nested = level and maildir_parts(path)[:len(level[1])] == list(level[1])
            if real and path.is_relative_to(real) or nested:
                self.populate(item)
            pending += [item.child(i) for i in range(item.childCount())]

    def make_item(self, label, path):
        item = QTreeWidgetItem([label])
        item.setData(0, self.PATH, str(path) if path else None)
        if path and subfolders(path):
            item.setChildIndicatorPolicy(QTreeWidgetItem.ChildIndicatorPolicy.ShowIndicator)
        return item

    def populate(self, item):
        """Read one directory, the first time its item is opened."""
        path = item.data(0, self.PATH)
        if not path or item.data(0, self.LOADED):
            return
        item.setData(0, self.LOADED, True)
        nodes = {(): item}
        entries = []
        for child in subfolders(path):
            parts = maildir_parts(child)
            if parts:
                entries.append((tuple(parts), child, True))
            else:
                entries.append(((child.name,), child, False))
        for parts, child, dotted in sorted(entries, key=lambda e: [p.casefold() for p in e[0]]):
            for depth in range(1, len(parts) + 1):
                key = (dotted, *parts[:depth])
                above = (dotted, *parts[:depth - 1]) if depth > 1 else ()
                if key not in nodes:
                    label = folder_name(parts[depth - 1]) if dotted else parts[depth - 1]
                    nodes[key] = self.make_item(label, child if depth == len(parts) else None)
                    if dotted:
                        nodes[key].setData(0, self.LEVEL, [path, list(parts[:depth])])
                    nodes[above].addChild(nodes[key])
            node = nodes[(dotted, *parts)]
            if not node.data(0, self.PATH):  # was only a level in a longer name
                node.setData(0, self.PATH, str(child))

    def current_path(self):
        item = self.currentItem()
        path = item.data(0, self.PATH) if item else None
        return Path(path) if path else None


class VimKeys(QObject):
    """h j k l, gg, G, J, K, dd, u and / in the tree, list and message panes."""
    def __init__(self, viewer, edit):
        super().__init__(viewer)
        self.viewer, self.edit, self.pending = viewer, edit, ""

    @staticmethod
    def send(widget, key, shift=False):
        mods = (Qt.KeyboardModifier.ShiftModifier if shift
                else Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(widget, QKeyEvent(QEvent.Type.KeyPress, key, mods))

    def eventFilter(self, widget, event):
        if event.type() != QEvent.Type.KeyPress:
            return False
        view = self.viewer
        if widget is view.filter:
            if event.key() == Qt.Key.Key_Escape:
                view.messages.setFocus()
                return True
            return False
        if isinstance(widget, FolderTree):
            pane = "tree"
        elif widget is view.messages:
            pane = "list"
        elif widget is view.web.focusProxy():
            pane = "message"
        else:
            return False
        if event.modifiers() & ~Qt.KeyboardModifier.ShiftModifier:
            return False  # leave Ctrl and Alt shortcuts alone
        char = event.text()
        if not char:
            return False
        pending, self.pending = self.pending, ""
        arrows = {"j": Qt.Key.Key_Down, "k": Qt.Key.Key_Up}
        if char in arrows:
            self.send(widget, arrows[char])
        elif char in "JK" and pane == "list":
            self.send(widget, arrows[char.lower()], shift=True)
        elif char == "G":
            self.send(widget, Qt.Key.Key_End)
        elif char in "gd":
            if pending != char:
                self.pending = char
            elif char == "g":
                self.send(widget, Qt.Key.Key_Home)
            elif pane == "list" and self.edit:
                view.delete_selected()
        elif char == "u" and self.edit:
            view.undo()
        elif char == "/":
            view.filter.setFocus()
        elif char == "h":
            if pane == "tree":
                self.send(widget, Qt.Key.Key_Left)
            elif pane == "list":
                view.folders.setFocus()
            else:
                view.messages.setFocus()
        elif char == "l":
            if pane == "list":
                view.web.setFocus()
            elif pane == "tree":
                item = widget.currentItem()
                closed = item and not item.isExpanded() and (
                    item.childCount() or item.childIndicatorPolicy()
                    == QTreeWidgetItem.ChildIndicatorPolicy.ShowIndicator)
                if closed:
                    item.setExpanded(True)
                elif widget is view.folders:
                    view.messages.setFocus()
                    if not view.messages.currentItem() and view.messages.topLevelItem(0):
                        view.messages.setCurrentItem(view.messages.topLevelItem(0))
        else:
            return pane != "message"  # no type-ahead jumping in tree and list
        return True


class Viewer(QMainWindow):
    def __init__(self, start, edit=False):
        super().__init__()
        self.root = start.resolve()
        self.trash = self.root.parent / (self.root.name + "-trash")
        self.undo_stack = []
        self.setWindowTitle(f"emlview (EDITING {self.root})" if edit else "emlview (read-only)")
        self.resize(1200, 800)
        self.tmp = tempfile.TemporaryDirectory(prefix="emlview-")
        self.page_file = Path(self.tmp.name, "message.html")
        self.attachments = []

        self.folders = FolderTree(self.root)
        self.folders.currentItemChanged.connect(lambda *_: self.open_current_folder())
        QShortcut(QKeySequence("F5"), self, self.folders.reload)
        if edit:
            for label, keys, function in (("New folder...", "Ctrl+N", self.new_folder),
                                          ("Rename folder...", "F2", self.rename_current)):
                action = QAction(label, self.folders)
                action.setShortcut(QKeySequence(keys))
                action.setShortcutContext(Qt.ShortcutContext.WidgetShortcut)
                action.triggered.connect(lambda _, f=function: f())
                self.folders.addAction(action)
            self.folders.setContextMenuPolicy(Qt.ContextMenuPolicy.ActionsContextMenu)

        self.filter = QLineEdit(placeholderText="Type to filter, press Enter to search with notmuch")
        self.filter.textChanged.connect(self.apply_filter)
        self.filter.returnPressed.connect(self.search)
        self.messages = QTreeWidget()
        self.messages.setHeaderLabels(["Date", "From", "Subject"])
        self.messages.setRootIsDecorated(False)
        self.messages.setSortingEnabled(True)
        self.messages.currentItemChanged.connect(self.show_item)
        self.messages.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        menu = [("Export copies...", "Ctrl+E", self.export_selected),
                ("Copy file path", "Ctrl+Shift+C", self.copy_paths)]
        if edit:
            menu += [("Move to folder...", "Ctrl+M", self.move_selected),
                     ("Move to trash", "Del", self.delete_selected)]
            QShortcut(QKeySequence("Ctrl+Z"), self, self.undo)
        for label, keys, function in menu:
            action = QAction(label, self.messages)
            action.setShortcut(QKeySequence(keys))
            action.setShortcutContext(Qt.ShortcutContext.WidgetShortcut)
            action.triggered.connect(lambda _, f=function: f())
            self.messages.addAction(action)
        self.messages.setContextMenuPolicy(Qt.ContextMenuPolicy.ActionsContextMenu)

        self.profile = QWebEngineProfile(self)  # off the record
        self.guard = Offline(self.tmp.name)
        self.profile.setUrlRequestInterceptor(self.guard)
        self.web = QWebEngineView()
        self.web.setPage(MailPage(self.profile, self.web))
        self.web.settings().setAttribute(QWebEngineSettings.WebAttribute.JavascriptEnabled, False)

        self.attach_bar = QHBoxLayout()
        top = QWidget()
        layout = QVBoxLayout(top)
        layout.addWidget(self.filter)
        layout.addWidget(self.messages)
        bottom = QWidget()
        layout = QVBoxLayout(bottom)
        layout.addWidget(self.web, 1)
        layout.addLayout(self.attach_bar)

        right = QSplitter(Qt.Orientation.Vertical)
        right.addWidget(top)
        right.addWidget(bottom)
        right.setSizes([300, 500])
        main = QSplitter()
        main.addWidget(self.folders)
        main.addWidget(right)
        main.setSizes([250, 950])
        self.setCentralWidget(main)
        self.keys = VimKeys(self, edit)
        QApplication.instance().installEventFilter(self.keys)
        self.load_folder(start)
        self.messages.setFocus()

    def open_current_folder(self):
        path = self.folders.current_path()
        if path:
            self.load_folder(path)

    def new_folder(self):
        item = self.folders.currentItem()
        if not item:
            return
        name, ok = QInputDialog.getText(self, "New folder", f"Name (inside {item.text(0)}):")
        if not ok:
            return
        path = item.data(0, FolderTree.PATH)
        level = item.data(0, FolderTree.LEVEL)
        try:
            target = create_folder(Path(path) if path else None, name.strip(), level)
        except (OSError, ValueError) as err:
            QMessageBox.warning(self, "Not created", str(err))
            return
        self.folders.reload()
        self.folders.select_path(target)

    def rename_current(self):
        item = self.folders.currentItem()
        if not item or item is self.folders.topLevelItem(0):
            return
        name, ok = QInputDialog.getText(self, "Rename folder", "New name:",
                                        text=item.text(0))
        if not ok or name.strip() == item.text(0):
            return
        path = item.data(0, FolderTree.PATH)
        try:
            done = rename_folder(Path(path) if path else None, name.strip(),
                                 item.data(0, FolderTree.LEVEL))
        except (OSError, ValueError) as err:
            QMessageBox.warning(self, "Not renamed", str(err))
            return
        if not done:
            return
        self.undo_stack.append(done)
        self.messages.clear()  # the listed paths are out of date
        self.folders.reload()
        renamed = {old: new for new, old in done}
        if path:
            self.folders.select_path(renamed.get(Path(path), Path(path)))
        self.statusBar().showMessage(f"Renamed to {name.strip()}. Ctrl+Z undoes.")

    def load_folder(self, folder):
        self.filter.clear()
        try:
            places = [folder] + [folder / d for d in ("cur", "new") if (folder / d).is_dir()]
            paths = [p for place in places for p in place.iterdir() if is_message(p)]
        except OSError as err:
            self.statusBar().showMessage(str(err))
            return
        self.list_messages(paths)
        self.statusBar().showMessage(f"{len(paths)} messages in {folder}")

    def search(self):
        query = self.filter.text().strip()
        if not query:
            return
        try:
            paths = notmuch_search(query)
        except subprocess.CalledProcessError as err:
            self.statusBar().showMessage(err.stderr.decode(errors="replace").strip())
            return
        except (OSError, subprocess.TimeoutExpired, ValueError) as err:
            self.statusBar().showMessage(f"notmuch search failed: {err}")
            return
        self.filter.clear()  # the query is not a text filter for the results
        self.list_messages(paths)
        self.statusBar().showMessage(f"{len(paths)} results (max 500) for: {query}")

    def list_messages(self, paths):
        self.messages.clear()
        self.messages.setSortingEnabled(False)
        for path in paths:
            try:
                msg = read_headers(path)
            except Exception:
                continue
            item = QTreeWidgetItem([sort_date(msg), header(msg, "from"),
                                    header(msg, "subject") or path.name])
            item.setData(0, Qt.ItemDataRole.UserRole, str(path))
            self.messages.addTopLevelItem(item)
        self.messages.setSortingEnabled(True)
        self.messages.sortByColumn(0, Qt.SortOrder.DescendingOrder)
        self.messages.setColumnWidth(0, 130)
        self.messages.setColumnWidth(1, 250)

    def selected(self):
        """Selected rows that are visible (never touch filtered-out messages)."""
        return [i for i in self.messages.selectedItems() if not i.isHidden()]

    def selected_paths(self):
        return [Path(i.data(0, Qt.ItemDataRole.UserRole)) for i in self.selected()]

    def copy_paths(self):
        paths = self.selected_paths()
        if paths:
            QApplication.clipboard().setText("\n".join(map(str, paths)))
            self.statusBar().showMessage(f"Copied {len(paths)} path(s): {paths[0]}")

    def export_selected(self):
        paths = self.selected_paths()
        if not paths:
            return
        chosen = QFileDialog.getExistingDirectory(self, "Export to folder", str(Path.home()),
                                                  QFileDialog.Option.DontUseNativeDialog)
        if not chosen:
            return
        chosen = Path(chosen).resolve()
        if chosen.is_relative_to(self.root):
            QMessageBox.warning(self, "Not exported", f"Pick a folder outside {self.root}")
            return
        try:
            listing = export_messages(paths, chosen)
        except OSError as err:
            QMessageBox.warning(self, "Export incomplete", str(err))
            return
        self.statusBar().showMessage(f"{len(paths)} exported to {chosen}, sums in {listing.name}")

    def move_items(self, items, destination):
        """destination is a folder, or None for the trash."""
        done, problems = [], []
        for item in items:
            source = Path(item.data(0, Qt.ItemDataRole.UserRole))
            try:
                real = source.resolve()
                if not real.is_relative_to(self.root):
                    raise PermissionError(f"outside {self.root}, not touched")
                folder = destination
                if folder is None:
                    folder = self.trash / real.parent.relative_to(self.root)
                    folder.mkdir(parents=True, exist_ok=True)
                target = move_file(source, folder)
            except OSError as err:
                problems.append(f"{source.name}: {err}")
                continue
            if target != source:
                done.append((target, source))
                self.messages.takeTopLevelItem(self.messages.indexOfTopLevelItem(item))
        if done:
            self.undo_stack.append(done)
        where = "trash" if destination is None else str(destination)
        self.statusBar().showMessage(f"{len(done)} moved to {where}. Ctrl+Z undoes.")
        if problems:
            QMessageBox.warning(self, "Not moved", "\n".join(problems[:15]))

    def delete_selected(self):
        self.move_items(self.selected(), None)

    def ask_folder(self):
        """Pick a destination from the same tree as the main window."""
        dialog = QDialog(self)
        dialog.setWindowTitle("Move to folder")
        dialog.resize(350, 500)
        tree = FolderTree(self.root)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                   | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout = QVBoxLayout(dialog)
        layout.addWidget(tree)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        return tree.current_path()

    def move_selected(self):
        items = self.selected()
        if not items:
            return
        chosen = self.ask_folder()
        if not chosen:
            return
        self.move_items(items, chosen)

    def undo(self):
        if not self.undo_stack:
            return
        restored, problems = 0, []
        for now, before in self.undo_stack.pop():
            try:
                if before.exists():
                    raise FileExistsError(f"{before} already exists")
                os.rename(now, before)
                restored += 1
            except OSError as err:
                problems.append(str(err))
        self.folders.reload()
        self.load_folder(self.folders.current_path() or self.root)
        self.statusBar().showMessage(f"{restored} restored")
        if problems:
            QMessageBox.warning(self, "Not restored", "\n".join(problems[:15]))

    def apply_filter(self, text):
        needle = text.casefold()
        for i in range(self.messages.topLevelItemCount()):
            item = self.messages.topLevelItem(i)
            line = " ".join(item.text(c) for c in range(3)).casefold()
            item.setHidden(needle not in line)

    def show_item(self, item, _previous=None):
        if item:
            self.statusBar().showMessage(item.data(0, Qt.ItemDataRole.UserRole))
            self.show_message(Path(item.data(0, Qt.ItemDataRole.UserRole)))

    def show_message(self, path):
        while self.attach_bar.count():
            widget = self.attach_bar.takeAt(0).widget()
            if widget:
                widget.deleteLater()
        try:
            msg = read_message(path)
            page = render(msg)
            self.attachments = attachments(msg)
        except Exception as err:
            page = f"<p>Could not read this message: {html.escape(str(err))}</p>"
            self.attachments = []
        self.page_file.write_text(page, encoding="utf-8", errors="replace")
        self.web.load(QUrl.fromLocalFile(str(self.page_file)))
        for number, part in enumerate(self.attachments):
            name = self.safe_name(part, number)
            button = QPushButton(name[:40])
            button.clicked.connect(lambda _, p=part, n=name: self.attachment(p, n))
            self.attach_bar.addWidget(button)
        self.attach_bar.addStretch()

    @staticmethod
    def safe_name(part, number):
        try:
            name = part.get_filename() or ""
        except Exception:
            name = ""
        name = os.path.basename(name.replace("\\", "/")).replace("\0", "").lstrip(".")
        fallback = ".eml" if part.get_content_type() == "message/rfc822" else ".bin"
        return name[-150:] or f"attachment-{number + 1}{fallback}"

    @staticmethod
    def payload(part):
        if part.get_content_type() == "message/rfc822":
            return part.get_payload(0).as_bytes()
        return part.get_payload(decode=True) or b""

    def attachment(self, part, name):
        box = QMessageBox(self)
        box.setText(name)
        safe = Path(name).suffix.lower() not in NEVER_OPEN
        opener = box.addButton("Open a copy", QMessageBox.ButtonRole.AcceptRole) if safe else None
        saver = box.addButton("Save as...", QMessageBox.ButtonRole.ActionRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.exec()
        if opener and box.clickedButton() == opener:
            target = Path(tempfile.mkdtemp(dir=self.tmp.name), name)
            target.write_bytes(self.payload(part))
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))
        elif box.clickedButton() == saver:
            target, _ = QFileDialog.getSaveFileName(self, "Save attachment",
                                                    str(Path.home() / name))
            if target:
                Path(target).write_bytes(self.payload(part))


def main():
    app = QApplication(sys.argv)
    app.setWindowIcon(QIcon(str(Path(__file__).resolve().with_name("emlview.svg"))))
    app.setDesktopFileName("emlview")
    args = app.arguments()[1:]
    edit = "--edit" in args
    args = [a for a in args if a != "--edit"]
    start = Path(args[0] if args else ".").expanduser().resolve()
    viewer = Viewer(start if start.is_dir() else start.parent, edit)
    viewer.show()
    if start.is_file():
        viewer.show_message(start)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
 GNU General Public License, version 3 or later
# (see LICENSE.md). It comes with NO WARRANTY.

"""emlview: a viewer for folders of .eml files (and Maildir cur/new).
Typing filters the list; Enter searches the whole notmuch #!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# This software is free open source, with the licensing limitations of its components.
# Concept by Lluc Sumoy (pxmind@gmail.com). Written with AI assistance. 

"""emlview: a viewer for folders of .eml files (and Maildir cur/new).
Typing filters the list; Enter searches the whole notmuch index.

Usage: emlview.py [--edit] [folder-or-message]

Ctrl+E (or right-click) exports copies of the selected messages; Ctrl+Shift+C
copies their file paths. Both work without --edit.

Read-only unless started with --edit. Editing works only inside the starting
folder: Del moves the selected messages to "<folder>-trash" next to it,
Ctrl+M moves them to another folder, Ctrl+Z undoes. In the folder tree,
Ctrl+N creates a folder and F2 renames one.

Vim keys: j k move, h l change pane, gg G first/last, J K extend the selection,
/ filters, and with --edit dd deletes and u undoes. Nothing is ever erased.
Debian: apt install python3-pyqt6 python3-pyqt6.qtwebengine notmuch
"""
import base64
import binascii
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import tempfile
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from pathlib import Path

from PyQt6.QtCore import QEvent, QObject, Qt, QUrl
from PyQt6.QtGui import (QAction, QDesktopServices, QIcon, QKeyEvent, QKeySequence,
                         QShortcut)
from PyQt6.QtWebEngineCore import (QWebEnginePage, QWebEngineProfile,
                                   QWebEngineSettings, QWebEngineUrlRequestInterceptor)
from PyQt6.QtWebEngineWidgets import QWebEngineView
from PyQt6.QtWidgets import (QAbstractItemView, QApplication, QDialog, QDialogButtonBox,
                             QFileDialog, QHBoxLayout, QInputDialog, QLineEdit,
                             QMainWindow, QMessageBox, QPushButton, QSplitter,
                             QTreeWidget, QTreeWidgetItem, QVBoxLayout,
                             QWidget)

# Attachments of these types are never launched, only saved.
NEVER_OPEN = {".desktop", ".sh", ".py", ".pl", ".exe", ".bat", ".cmd", ".com",
              ".msi", ".scr", ".js", ".vbs", ".jar", ".appimage", ".run",
              ".html", ".htm", ".svg", ".xhtml"}


def read_message(path):
    with open(path, "rb") as fh:  # mail files are only ever opened for reading
        return BytesParser(policy=policy.default).parse(fh)


def read_headers(path):
    lines = []
    with open(path, "rb") as fh:
        for line in fh:
            if line in (b"\n", b"\r\n"):
                break
            lines.append(line)
    return BytesParser(policy=policy.default).parsebytes(b"".join(lines), headersonly=True)


def header(msg, name):
    try:
        return str(msg.get(name, "") or "")
    except Exception:  # malformed headers are common in old mail
        return "(unreadable header)"


def sort_date(msg):
    try:
        return parsedate_to_datetime(header(msg, "date")).astimezone().strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ""


def notmuch_search(query, limit=500):
    """One file per matching message, newest first. Only reads the index."""
    out = subprocess.run(
        ["notmuch", "search", "--format=json", "--output=files", "--duplicate=1",
         "--sort=newest-first", f"--limit={limit}", "--", query],
        capture_output=True, check=True, timeout=60)
    return [Path(name) for name in json.loads(out.stdout)]


def move_file(source, folder):
    """Move one message into folder without ever overwriting. Returns the new path."""
    if (folder / "cur").is_dir():  # a Maildir folder: messages live in cur/
        folder = folder / "cur"
    name = source.name
    if folder.name == "cur" and source.parent.name == "new" and ":" not in name:
        name += ":2,"
    target = folder / name
    if target == source:
        return source
    if target.exists():
        raise FileExistsError(f"{target} already exists")
    os.rename(source, target)
    return target


def export_messages(paths, folder):
    """Copy messages byte for byte as .eml files, plus a list with SHA-256 sums.

    Returns the list file. Existing files are never overwritten."""
    rows = []
    for source in paths:
        data = source.read_bytes()
        msg = read_headers(source)
        stamp = sort_date(msg)[:10] or "undated"
        subject = re.sub(r"[^\w .-]+", " ", header(msg, "subject"))
        stem = f"{stamp} {' '.join(subject.split())[:60] or 'no subject'}"
        number = 1
        while True:
            target = folder / (f"{stem}.eml" if number == 1 else f"{stem} ({number}).eml")
            try:
                with open(target, "xb") as out:  # fails if the name is taken
                    out.write(data)
                break
            except FileExistsError:
                number += 1
        os.utime(target, ns=(source.stat().st_atime_ns, source.stat().st_mtime_ns))
        rows.append(f"{hashlib.sha256(data).hexdigest()}  {target.name}\n# original: {source}\n"
                    f"# Message-ID: {' '.join(header(msg, 'message-id').split()) or '(none)'}\n")
    number = 1
    while True:
        listing = folder / ("SHA256SUMS.txt" if number == 1 else f"SHA256SUMS ({number}).txt")
        try:
            with open(listing, "x", encoding="utf-8", errors="surrogateescape") as out:
                out.writelines(rows)
            return listing
        except FileExistsError:
            number += 1


def is_message(path):
    if not path.is_file():
        return False
    return path.suffix.lower() == ".eml" or path.parent.name in ("cur", "new")


def decode_text(part):
    try:
        return part.get_content()
    except Exception:  # unknown or wrong charset
        return (part.get_payload(decode=True) or b"").decode("utf-8", "replace")


def render(msg):
    """Return a self-contained HTML page for one message."""
    body = msg.get_body(preferencelist=("html", "plain"))
    if body is None:
        content = "<p><i>No text body.</i></p>"
    elif body.get_content_type() == "text/html":
        content = decode_text(body)
        for part in msg.walk():
            cid = header(part, "content-id").strip("<> ")
            data = part.get_payload(decode=True) if cid else None
            if data and part.get_content_maintype() == "image":
                uri = f"data:{part.get_content_type()};base64,{base64.b64encode(data).decode()}"
                content = content.replace(f"cid:{cid}", uri)
    else:
        content = f"<pre style='white-space:pre-wrap'>{html.escape(decode_text(body))}</pre>"

    rows = "".join(
        f"<div><b>{name}:</b> {html.escape(header(msg, name))}</div>"
        for name in ("From", "To", "Cc", "Date", "Subject", "Message-ID") if header(msg, name))
    csp = ("default-src 'none'; img-src data:; style-src 'unsafe-inline'; "
           "form-action 'none'")
    content = re.sub(r"<meta[^>]+http-equiv\s*=\s*['\"]?refresh[^>]*>", "", content, flags=re.I)
    return (f"<!doctype html><meta charset='utf-8'>"
            f"<meta http-equiv='Content-Security-Policy' content=\"{csp}\">"
            f"<div style='font:13px sans-serif;background:#eee;color:#000;padding:8px;"
            f"margin-bottom:12px'>{rows}</div>{content}")


class Offline(QWebEngineUrlRequestInterceptor):
    """Block every request except our own rendered page and inline data."""
    def __init__(self, page_dir):
        super().__init__()
        self.page_dir = str(Path(page_dir).resolve())

    def interceptRequest(self, info):
        url = info.requestUrl()
        ours = url.isLocalFile() and str(Path(url.toLocalFile()).resolve().parent) == self.page_dir
        if not (ours or url.scheme() == "data"):
            info.block(True)


class MailPage(QWebEnginePage):
    def acceptNavigationRequest(self, url, kind, is_main_frame):
        if kind == QWebEnginePage.NavigationType.NavigationTypeLinkClicked:
            if url.scheme() in ("http", "https", "mailto"):
                answer = QMessageBox.question(None, "Open link?", url.toString()[:500])
                if answer == QMessageBox.StandardButton.Yes:
                    QDesktopServices.openUrl(url)
            return False
        return url.isLocalFile()


def is_maildir_part(path):
    """True for the cur, new and tmp directories inside a Maildir folder."""
    return path.name in ("cur", "new", "tmp") and (path.parent / "cur").is_dir()


def folder_name(name):
    """Decode IMAP's modified UTF-7 (how Dovecot stores accented folder names)."""
    def decode(match):
        if not match[1]:
            return "&"
        try:
            data = match[1].replace(",", "/")
            return base64.b64decode(data + "=" * (-len(data) % 4)).decode("utf-16-be")
        except (binascii.Error, UnicodeDecodeError):
            return match[0]
    return re.sub(r"&([A-Za-z0-9+,]*)-", decode, name)


def subfolders(path):
    """Directories directly inside path, without cur/new/tmp."""
    try:
        with os.scandir(path) as entries:
            found = [Path(e.path) for e in entries if e.is_dir(follow_symlinks=False)]
    except OSError:
        return []
    return [p for p in found if not is_maildir_part(p)]


def maildir_parts(path):
    """['A', 'B'] for a Maildir++ folder named .A.B, otherwise an empty list."""
    if path.name.startswith(".") and (path / "cur").is_dir():
        return [p for p in path.name.split(".") if p]
    return []


def check_name(name, dotted):
    if not name or "/" in name or "\0" in name or name in ("cur", "new", "tmp"):
        raise ValueError("That name is empty or not allowed.")
    if name.startswith(".") or (dotted and "." in name):
        raise ValueError("Folder names cannot use dots here (Maildir++ uses them for levels).")


def create_folder(parent, name, level=None):
    """Create a folder. level is (directory, parts) for a Maildir++ parent."""
    if level is None and ((parent / "cur").is_dir()
                          or any(maildir_parts(p) for p in subfolders(parent))):
        level = (parent, [])
    check_name(name, level is not None)
    if level is None:
        target = parent / name
        target.mkdir()
        return target
    directory, parts = Path(level[0]), list(level[1])
    wanted = parts + [name]
    if any(maildir_parts(p)[:len(wanted)] == wanted for p in subfolders(directory)):
        raise FileExistsError(f"{name} already exists")
    target = directory / ("." + ".".join(wanted))
    target.mkdir()
    for part in ("cur", "new", "tmp"):
        (target / part).mkdir()
    return target


def rename_folder(path, name, level=None):
    """Rename without merging or overwriting. Returns [(new, old), ...] for undo.

    For Maildir++ every subfolder (.A.B under .A) is renamed with its parent."""
    check_name(name, level is not None)
    if level is None:
        pairs = [(path.parent / name, path)]
    else:
        directory, parts = Path(level[0]), list(level[1])
        wanted = parts[:-1] + [name]
        found = {p: maildir_parts(p) for p in subfolders(directory)}
        if wanted != parts and any(f[:len(wanted)] == wanted for f in found.values()):
            raise FileExistsError(f"{name} already exists")
        pairs = [(directory / ("." + ".".join(wanted + f[len(parts):])), old)
                 for old, f in found.items() if f[:len(parts)] == parts]
    pairs = [(new, old) for new, old in pairs if new != old]
    for new, _ in pairs:
        if new.exists():
            raise FileExistsError(f"{new} already exists")
    done = []
    try:
        for new, old in pairs:
            os.rename(old, new)
            done.append((new, old))
    except OSError:
        for new, old in reversed(done):  # all or nothing
            os.rename(new, old)
        raise
    return done


class FolderTree(QTreeWidget):
    """Folders under root. Maildir++ names such as .A.B are shown nested (A > B)."""
    PATH = Qt.ItemDataRole.UserRole
    LOADED = Qt.ItemDataRole.UserRole + 1
    LEVEL = Qt.ItemDataRole.UserRole + 2  # (directory, parts) of a Maildir++ folder

    def __init__(self, root):
        super().__init__()
        self.root = root
        self.setHeaderHidden(True)
        self.itemExpanded.connect(self.populate)
        self.reload()

    def reload(self):
        """Read the folders again, keeping what was open and selected."""
        def walk(item, key):
            yield key, item
            for i in range(item.childCount()):
                yield from walk(item.child(i), key + (item.child(i).text(0),))

        opened, current = set(), None
        if self.topLevelItemCount():
            for key, item in walk(self.topLevelItem(0), ()):
                if item.isExpanded():
                    opened.add(key)
                if item is self.currentItem():
                    current = key
        self.blockSignals(True)
        self.clear()
        top = self.make_item(self.root.name or str(self.root), self.root)
        self.addTopLevelItem(top)
        self.populate(top)
        top.setExpanded(True)
        pending = [(top, ())]
        while pending:
            item, key = pending.pop()
            if key in opened:
                self.populate(item)
                item.setExpanded(True)
            if key == current:
                self.setCurrentItem(item)
            pending += [(item.child(i), key + (item.child(i).text(0),))
                        for i in range(item.childCount())]
        self.blockSignals(False)

    def select_path(self, path):
        """Open the tree down to a folder and select it."""
        pending = [self.topLevelItem(0)]
        while pending:
            item = pending.pop()
            real = item.data(0, self.PATH)
            if real and Path(real) == path:
                self.setCurrentItem(item)
                self.scrollToItem(item)
                return
            level = item.data(0, self.LEVEL)
            nested = level and maildir_parts(path)[:len(level[1])] == list(level[1])
            if real and path.is_relative_to(real) or nested:
                self.populate(item)
            pending += [item.child(i) for i in range(item.childCount())]

    def make_item(self, label, path):
        item = QTreeWidgetItem([label])
        item.setData(0, self.PATH, str(path) if path else None)
        if path and subfolders(path):
            item.setChildIndicatorPolicy(QTreeWidgetItem.ChildIndicatorPolicy.ShowIndicator)
        return item

    def populate(self, item):
        """Read one directory, the first time its item is opened."""
        path = item.data(0, self.PATH)
        if not path or item.data(0, self.LOADED):
            return
        item.setData(0, self.LOADED, True)
        nodes = {(): item}
        entries = []
        for child in subfolders(path):
            parts = maildir_parts(child)
            if parts:
                entries.append((tuple(parts), child, True))
            else:
                entries.append(((child.name,), child, False))
        for parts, child, dotted in sorted(entries, key=lambda e: [p.casefold() for p in e[0]]):
            for depth in range(1, len(parts) + 1):
                key = (dotted, *parts[:depth])
                above = (dotted, *parts[:depth - 1]) if depth > 1 else ()
                if key not in nodes:
                    label = folder_name(parts[depth - 1]) if dotted else parts[depth - 1]
                    nodes[key] = self.make_item(label, child if depth == len(parts) else None)
                    if dotted:
                        nodes[key].setData(0, self.LEVEL, [path, list(parts[:depth])])
                    nodes[above].addChild(nodes[key])
            node = nodes[(dotted, *parts)]
            if not node.data(0, self.PATH):  # was only a level in a longer name
                node.setData(0, self.PATH, str(child))

    def current_path(self):
        item = self.currentItem()
        path = item.data(0, self.PATH) if item else None
        return Path(path) if path else None


class VimKeys(QObject):
    """h j k l, gg, G, J, K, dd, u and / in the tree, list and message panes."""
    def __init__(self, viewer, edit):
        super().__init__(viewer)
        self.viewer, self.edit, self.pending = viewer, edit, ""

    @staticmethod
    def send(widget, key, shift=False):
        mods = (Qt.KeyboardModifier.ShiftModifier if shift
                else Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(widget, QKeyEvent(QEvent.Type.KeyPress, key, mods))

    def eventFilter(self, widget, event):
        if event.type() != QEvent.Type.KeyPress:
            return False
        view = self.viewer
        if widget is view.filter:
            if event.key() == Qt.Key.Key_Escape:
                view.messages.setFocus()
                return True
            return False
        if isinstance(widget, FolderTree):
            pane = "tree"
        elif widget is view.messages:
            pane = "list"
        elif widget is view.web.focusProxy():
            pane = "message"
        else:
            return False
        if event.modifiers() & ~Qt.KeyboardModifier.ShiftModifier:
            return False  # leave Ctrl and Alt shortcuts alone
        char = event.text()
        if not char:
            return False
        pending, self.pending = self.pending, ""
        arrows = {"j": Qt.Key.Key_Down, "k": Qt.Key.Key_Up}
        if char in arrows:
            self.send(widget, arrows[char])
        elif char in "JK" and pane == "list":
            self.send(widget, arrows[char.lower()], shift=True)
        elif char == "G":
            self.send(widget, Qt.Key.Key_End)
        elif char in "gd":
            if pending != char:
                self.pending = char
            elif char == "g":
                self.send(widget, Qt.Key.Key_Home)
            elif pane == "list" and self.edit:
                view.delete_selected()
        elif char == "u" and self.edit:
            view.undo()
        elif char == "/":
            view.filter.setFocus()
        elif char == "h":
            if pane == "tree":
                self.send(widget, Qt.Key.Key_Left)
            elif pane == "list":
                view.folders.setFocus()
            else:
                view.messages.setFocus()
        elif char == "l":
            if pane == "list":
                view.web.setFocus()
            elif pane == "tree":
                item = widget.currentItem()
                closed = item and not item.isExpanded() and (
                    item.childCount() or item.childIndicatorPolicy()
                    == QTreeWidgetItem.ChildIndicatorPolicy.ShowIndicator)
                if closed:
                    item.setExpanded(True)
                elif widget is view.folders:
                    view.messages.setFocus()
                    if not view.messages.currentItem() and view.messages.topLevelItem(0):
                        view.messages.setCurrentItem(view.messages.topLevelItem(0))
        else:
            return pane != "message"  # no type-ahead jumping in tree and list
        return True


class Viewer(QMainWindow):
    def __init__(self, start, edit=False):
        super().__init__()
        self.root = start.resolve()
        self.trash = self.root.parent / (self.root.name + "-trash")
        self.undo_stack = []
        self.setWindowTitle(f"emlview (EDITING {self.root})" if edit else "emlview (read-only)")
        self.resize(1200, 800)
        self.tmp = tempfile.TemporaryDirectory(prefix="emlview-")
        self.page_file = Path(self.tmp.name, "message.html")
        self.attachments = []

        self.folders = FolderTree(self.root)
        self.folders.currentItemChanged.connect(lambda *_: self.open_current_folder())
        QShortcut(QKeySequence("F5"), self, self.folders.reload)
        if edit:
            for label, keys, function in (("New folder...", "Ctrl+N", self.new_folder),
                                          ("Rename folder...", "F2", self.rename_current)):
                action = QAction(label, self.folders)
                action.setShortcut(QKeySequence(keys))
                action.setShortcutContext(Qt.ShortcutContext.WidgetShortcut)
                action.triggered.connect(lambda _, f=function: f())
                self.folders.addAction(action)
            self.folders.setContextMenuPolicy(Qt.ContextMenuPolicy.ActionsContextMenu)

        self.filter = QLineEdit(placeholderText="Type to filter, press Enter to search with notmuch")
        self.filter.textChanged.connect(self.apply_filter)
        self.filter.returnPressed.connect(self.search)
        self.messages = QTreeWidget()
        self.messages.setHeaderLabels(["Date", "From", "Subject"])
        self.messages.setRootIsDecorated(False)
        self.messages.setSortingEnabled(True)
        self.messages.currentItemChanged.connect(self.show_item)
        self.messages.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        menu = [("Export copies...", "Ctrl+E", self.export_selected),
                ("Copy file path", "Ctrl+Shift+C", self.copy_paths)]
        if edit:
            menu += [("Move to folder...", "Ctrl+M", self.move_selected),
                     ("Move to trash", "Del", self.delete_selected)]
            QShortcut(QKeySequence("Ctrl+Z"), self, self.undo)
        for label, keys, function in menu:
            action = QAction(label, self.messages)
            action.setShortcut(QKeySequence(keys))
            action.setShortcutContext(Qt.ShortcutContext.WidgetShortcut)
            action.triggered.connect(lambda _, f=function: f())
            self.messages.addAction(action)
        self.messages.setContextMenuPolicy(Qt.ContextMenuPolicy.ActionsContextMenu)

        self.profile = QWebEngineProfile(self)  # off the record
        self.guard = Offline(self.tmp.name)
        self.profile.setUrlRequestInterceptor(self.guard)
        self.web = QWebEngineView()
        self.web.setPage(MailPage(self.profile, self.web))
        self.web.settings().setAttribute(QWebEngineSettings.WebAttribute.JavascriptEnabled, False)

        self.attach_bar = QHBoxLayout()
        top = QWidget()
        layout = QVBoxLayout(top)
        layout.addWidget(self.filter)
        layout.addWidget(self.messages)
        bottom = QWidget()
        layout = QVBoxLayout(bottom)
        layout.addWidget(self.web, 1)
        layout.addLayout(self.attach_bar)

        right = QSplitter(Qt.Orientation.Vertical)
        right.addWidget(top)
        right.addWidget(bottom)
        right.setSizes([300, 500])
        main = QSplitter()
        main.addWidget(self.folders)
        main.addWidget(right)
        main.setSizes([250, 950])
        self.setCentralWidget(main)
        self.keys = VimKeys(self, edit)
        QApplication.instance().installEventFilter(self.keys)
        self.load_folder(start)
        self.messages.setFocus()

    def open_current_folder(self):
        path = self.folders.current_path()
        if path:
            self.load_folder(path)

    def new_folder(self):
        item = self.folders.currentItem()
        if not item:
            return
        name, ok = QInputDialog.getText(self, "New folder", f"Name (inside {item.text(0)}):")
        if not ok:
            return
        path = item.data(0, FolderTree.PATH)
        level = item.data(0, FolderTree.LEVEL)
        try:
            target = create_folder(Path(path) if path else None, name.strip(), level)
        except (OSError, ValueError) as err:
            QMessageBox.warning(self, "Not created", str(err))
            return
        self.folders.reload()
        self.folders.select_path(target)

    def rename_current(self):
        item = self.folders.currentItem()
        if not item or item is self.folders.topLevelItem(0):
            return
        name, ok = QInputDialog.getText(self, "Rename folder", "New name:",
                                        text=item.text(0))
        if not ok or name.strip() == item.text(0):
            return
        path = item.data(0, FolderTree.PATH)
        try:
            done = rename_folder(Path(path) if path else None, name.strip(),
                                 item.data(0, FolderTree.LEVEL))
        except (OSError, ValueError) as err:
            QMessageBox.warning(self, "Not renamed", str(err))
            return
        if not done:
            return
        self.undo_stack.append(done)
        self.messages.clear()  # the listed paths are out of date
        self.folders.reload()
        renamed = {old: new for new, old in done}
        if path:
            self.folders.select_path(renamed.get(Path(path), Path(path)))
        self.statusBar().showMessage(f"Renamed to {name.strip()}. Ctrl+Z undoes.")

    def load_folder(self, folder):
        self.filter.clear()
        try:
            places = [folder] + [folder / d for d in ("cur", "new") if (folder / d).is_dir()]
            paths = [p for place in places for p in place.iterdir() if is_message(p)]
        except OSError as err:
            self.statusBar().showMessage(str(err))
            return
        self.list_messages(paths)
        self.statusBar().showMessage(f"{len(paths)} messages in {folder}")

    def search(self):
        query = self.filter.text().strip()
        if not query:
            return
        try:
            paths = notmuch_search(query)
        except subprocess.CalledProcessError as err:
            self.statusBar().showMessage(err.stderr.decode(errors="replace").strip())
            return
        except (OSError, subprocess.TimeoutExpired, ValueError) as err:
            self.statusBar().showMessage(f"notmuch search failed: {err}")
            return
        self.filter.clear()  # the query is not a text filter for the results
        self.list_messages(paths)
        self.statusBar().showMessage(f"{len(paths)} results (max 500) for: {query}")

    def list_messages(self, paths):
        self.messages.clear()
        self.messages.setSortingEnabled(False)
        for path in paths:
            try:
                msg = read_headers(path)
            except Exception:
                continue
            item = QTreeWidgetItem([sort_date(msg), header(msg, "from"),
                                    header(msg, "subject") or path.name])
            item.setData(0, Qt.ItemDataRole.UserRole, str(path))
            self.messages.addTopLevelItem(item)
        self.messages.setSortingEnabled(True)
        self.messages.sortByColumn(0, Qt.SortOrder.DescendingOrder)
        self.messages.setColumnWidth(0, 130)
        self.messages.setColumnWidth(1, 250)

    def selected(self):
        """Selected rows that are visible (never touch filtered-out messages)."""
        return [i for i in self.messages.selectedItems() if not i.isHidden()]

    def selected_paths(self):
        return [Path(i.data(0, Qt.ItemDataRole.UserRole)) for i in self.selected()]

    def copy_paths(self):
        paths = self.selected_paths()
        if paths:
            QApplication.clipboard().setText("\n".join(map(str, paths)))
            self.statusBar().showMessage(f"Copied {len(paths)} path(s): {paths[0]}")

    def export_selected(self):
        paths = self.selected_paths()
        if not paths:
            return
        chosen = QFileDialog.getExistingDirectory(self, "Export to folder", str(Path.home()),
                                                  QFileDialog.Option.DontUseNativeDialog)
        if not chosen:
            return
        chosen = Path(chosen).resolve()
        if chosen.is_relative_to(self.root):
            QMessageBox.warning(self, "Not exported", f"Pick a folder outside {self.root}")
            return
        try:
            listing = export_messages(paths, chosen)
        except OSError as err:
            QMessageBox.warning(self, "Export incomplete", str(err))
            return
        self.statusBar().showMessage(f"{len(paths)} exported to {chosen}, sums in {listing.name}")

    def move_items(self, items, destination):
        """destination is a folder, or None for the trash."""
        done, problems = [], []
        for item in items:
            source = Path(item.data(0, Qt.ItemDataRole.UserRole))
            try:
                real = source.resolve()
                if not real.is_relative_to(self.root):
                    raise PermissionError(f"outside {self.root}, not touched")
                folder = destination
                if folder is None:
                    folder = self.trash / real.parent.relative_to(self.root)
                    folder.mkdir(parents=True, exist_ok=True)
                target = move_file(source, folder)
            except OSError as err:
                problems.append(f"{source.name}: {err}")
                continue
            if target != source:
                done.append((target, source))
                self.messages.takeTopLevelItem(self.messages.indexOfTopLevelItem(item))
        if done:
            self.undo_stack.append(done)
        where = "trash" if destination is None else str(destination)
        self.statusBar().showMessage(f"{len(done)} moved to {where}. Ctrl+Z undoes.")
        if problems:
            QMessageBox.warning(self, "Not moved", "\n".join(problems[:15]))

    def delete_selected(self):
        self.move_items(self.selected(), None)

    def ask_folder(self):
        """Pick a destination from the same tree as the main window."""
        dialog = QDialog(self)
        dialog.setWindowTitle("Move to folder")
        dialog.resize(350, 500)
        tree = FolderTree(self.root)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                   | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout = QVBoxLayout(dialog)
        layout.addWidget(tree)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        return tree.current_path()

    def move_selected(self):
        items = self.selected()
        if not items:
            return
        chosen = self.ask_folder()
        if not chosen:
            return
        self.move_items(items, chosen)

    def undo(self):
        if not self.undo_stack:
            return
        restored, problems = 0, []
        for now, before in self.undo_stack.pop():
            try:
                if before.exists():
                    raise FileExistsError(f"{before} already exists")
                os.rename(now, before)
                restored += 1
            except OSError as err:
                problems.append(str(err))
        self.folders.reload()
        self.load_folder(self.folders.current_path() or self.root)
        self.statusBar().showMessage(f"{restored} restored")
        if problems:
            QMessageBox.warning(self, "Not restored", "\n".join(problems[:15]))

    def apply_filter(self, text):
        needle = text.casefold()
        for i in range(self.messages.topLevelItemCount()):
            item = self.messages.topLevelItem(i)
            line = " ".join(item.text(c) for c in range(3)).casefold()
            item.setHidden(needle not in line)

    def show_item(self, item, _previous=None):
        if item:
            self.statusBar().showMessage(item.data(0, Qt.ItemDataRole.UserRole))
            self.show_message(Path(item.data(0, Qt.ItemDataRole.UserRole)))

    def show_message(self, path):
        while self.attach_bar.count():
            widget = self.attach_bar.takeAt(0).widget()
            if widget:
                widget.deleteLater()
        try:
            msg = read_message(path)
            page = render(msg)
            self.attachments = list(msg.iter_attachments()) if msg.is_multipart() else []
        except Exception as err:
            page = f"<p>Could not read this message: {html.escape(str(err))}</p>"
            self.attachments = []
        self.page_file.write_text(page, encoding="utf-8", errors="replace")
        self.web.load(QUrl.fromLocalFile(str(self.page_file)))
        for number, part in enumerate(self.attachments):
            name = self.safe_name(part, number)
            button = QPushButton(name[:40])
            button.clicked.connect(lambda _, p=part, n=name: self.attachment(p, n))
            self.attach_bar.addWidget(button)
        self.attach_bar.addStretch()

    @staticmethod
    def safe_name(part, number):
        try:
            name = part.get_filename() or ""
        except Exception:
            name = ""
        name = os.path.basename(name.replace("\\", "/")).replace("\0", "").lstrip(".")
        fallback = ".eml" if part.get_content_type() == "message/rfc822" else ".bin"
        return name[-150:] or f"attachment-{number + 1}{fallback}"

    @staticmethod
    def payload(part):
        if part.get_content_type() == "message/rfc822":
            return part.get_payload(0).as_bytes()
        return part.get_payload(decode=True) or b""

    def attachment(self, part, name):
        box = QMessageBox(self)
        box.setText(name)
        safe = Path(name).suffix.lower() not in NEVER_OPEN
        opener = box.addButton("Open a copy", QMessageBox.ButtonRole.AcceptRole) if safe else None
        saver = box.addButton("Save as...", QMessageBox.ButtonRole.ActionRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.exec()
        if opener and box.clickedButton() == opener:
            target = Path(tempfile.mkdtemp(dir=self.tmp.name), name)
            target.write_bytes(self.payload(part))
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))
        elif box.clickedButton() == saver:
            target, _ = QFileDialog.getSaveFileName(self, "Save attachment",
                                                    str(Path.home() / name))
            if target:
                Path(target).write_bytes(self.payload(part))


def main():
    app = QApplication(sys.argv)
    app.setWindowIcon(QIcon(str(Path(__file__).resolve().with_name("emlview.svg"))))
    app.setDesktopFileName("emlview")
    args = app.arguments()[1:]
    edit = "--edit" in args
    args = [a for a in args if a != "--edit"]
    start = Path(args[0] if args else ".").expanduser().resolve()
    viewer = Viewer(start if start.is_dir() else start.parent, edit)
    viewer.show()
    if start.is_file():
        viewer.show_message(start)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
.

Usage: emlview.py [--edit] [folder-or-message]

Ctrl+E (or right-click) exports copies of the selected messages; Ctrl+Shift+C
copies their file paths. Both work without --edit.

Read-only unless started with --edit. Editing works only inside the starting
folder: Del moves the selected messages to "<folder>-trash" next to it,
Ctrl+M moves them to another folder, Ctrl+Z undoes. In the folder tree,
Ctrl+N creates a folder and F2 renames one. Nothing is ever erased.
Debian: apt install python3-pyqt6 python3-pyqt6.qtwebengine notmuch
"""
import base64
import binascii
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import tempfile
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from pathlib import Path

from PyQt6.QtCore import Qt, QUrl
from PyQt6.QtGui import (QAction, QDesktopServices, QIcon, QKeySequence,
                         QShortcut)
from PyQt6.QtWebEngineCore import (QWebEnginePage, QWebEngineProfile,
                                   QWebEngineSettings, QWebEngineUrlRequestInterceptor)
from PyQt6.QtWebEngineWidgets import QWebEngineView
from PyQt6.QtWidgets import (QAbstractItemView, QApplication, QDialog, QDialogButtonBox,
                             QFileDialog, QHBoxLayout, QInputDialog, QLineEdit,
                             QMainWindow, QMessageBox, QPushButton, QSplitter,
                             QTreeWidget, QTreeWidgetItem, QVBoxLayout,
                             QWidget)

# Attachments of these types are never launched, only saved.
NEVER_OPEN = {".desktop", ".sh", ".py", ".pl", ".exe", ".bat", ".cmd", ".com",
              ".msi", ".scr", ".js", ".vbs", ".jar", ".appimage", ".run",
              ".html", ".htm", ".svg", ".xhtml"}


def read_message(path):
    with open(path, "rb") as fh:  # mail files are only ever opened for reading
        return BytesParser(policy=policy.default).parse(fh)


def read_headers(path):
    lines = []
    with open(path, "rb") as fh:
        for line in fh:
            if line in (b"\n", b"\r\n"):
                break
            lines.append(line)
    return BytesParser(policy=policy.default).parsebytes(b"".join(lines), headersonly=True)


def header(msg, name):
    try:
        return str(msg.get(name, "") or "")
    except Exception:  # malformed headers are common in old mail
        return "(unreadable header)"


def sort_date(msg):
    try:
        return parsedate_to_datetime(header(msg, "date")).astimezone().strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ""


def notmuch_search(query, limit=500):
    """One file per matching message, newest first. Only reads the index."""
    out = subprocess.run(
        ["notmuch", "search", "--format=json", "--output=files", "--duplicate=1",
         "--sort=newest-first", f"--limit={limit}", "--", query],
        capture_output=True, check=True, timeout=60)
    return [Path(name) for name in json.loads(out.stdout)]


def move_file(source, folder):
    """Move one message into folder without ever overwriting. Returns the new path."""
    if (folder / "cur").is_dir():  # a Maildir folder: messages live in cur/
        folder = folder / "cur"
    name = source.name
    if folder.name == "cur" and source.parent.name == "new" and ":" not in name:
        name += ":2,"
    target = folder / name
    if target == source:
        return source
    if target.exists():
        raise FileExistsError(f"{target} already exists")
    os.rename(source, target)
    return target


def export_messages(paths, folder):
    """Copy messages byte for byte as .eml files, plus a list with SHA-256 sums.

    Returns the list file. Existing files are never overwritten."""
    rows = []
    for source in paths:
        data = source.read_bytes()
        msg = read_headers(source)
        stamp = sort_date(msg)[:10] or "undated"
        subject = re.sub(r"[^\w .-]+", " ", header(msg, "subject"))
        stem = f"{stamp} {' '.join(subject.split())[:60] or 'no subject'}"
        number = 1
        while True:
            target = folder / (f"{stem}.eml" if number == 1 else f"{stem} ({number}).eml")
            try:
                with open(target, "xb") as out:  # fails if the name is taken
                    out.write(data)
                break
            except FileExistsError:
                number += 1
        os.utime(target, ns=(source.stat().st_atime_ns, source.stat().st_mtime_ns))
        rows.append(f"{hashlib.sha256(data).hexdigest()}  {target.name}\n# original: {source}\n"
                    f"# Message-ID: {' '.join(header(msg, 'message-id').split()) or '(none)'}\n")
    number = 1
    while True:
        listing = folder / ("SHA256SUMS.txt" if number == 1 else f"SHA256SUMS ({number}).txt")
        try:
            with open(listing, "x", encoding="utf-8", errors="surrogateescape") as out:
                out.writelines(rows)
            return listing
        except FileExistsError:
            number += 1


def is_message(path):
    if not path.is_file():
        return False
    return path.suffix.lower() == ".eml" or path.parent.name in ("cur", "new")


def decode_text(part):
    try:
        return part.get_content()
    except Exception:  # unknown or wrong charset
        return (part.get_payload(decode=True) or b"").decode("utf-8", "replace")


def render(msg):
    """Return a self-contained HTML page for one message."""
    body = msg.get_body(preferencelist=("html", "plain"))
    if body is None:
        content = "<p><i>No text body.</i></p>"
    elif body.get_content_type() == "text/html":
        content = decode_text(body)
        for part in msg.walk():
            cid = header(part, "content-id").strip("<> ")
            data = part.get_payload(decode=True) if cid else None
            if data and part.get_content_maintype() == "image":
                uri = f"data:{part.get_content_type()};base64,{base64.b64encode(data).decode()}"
                content = content.replace(f"cid:{cid}", uri)
    else:
        content = f"<pre style='white-space:pre-wrap'>{html.escape(decode_text(body))}</pre>"

    rows = "".join(
        f"<div><b>{name}:</b> {html.escape(header(msg, name))}</div>"
        for name in ("From", "To", "Cc", "Date", "Subject", "Message-ID") if header(msg, name))
    csp = ("default-src 'none'; img-src data:; style-src 'unsafe-inline'; "
           "form-action 'none'")
    content = re.sub(r"<meta[^>]+http-equiv\s*=\s*['\"]?refresh[^>]*>", "", content, flags=re.I)
    return (f"<!doctype html><meta charset='utf-8'>"
            f"<meta http-equiv='Content-Security-Policy' content=\"{csp}\">"
            f"<div style='font:13px sans-serif;background:#eee;color:#000;padding:8px;"
            f"margin-bottom:12px'>{rows}</div>{content}")


class Offline(QWebEngineUrlRequestInterceptor):
    """Block every request except our own rendered page and inline data."""
    def __init__(self, page_dir):
        super().__init__()
        self.page_dir = str(Path(page_dir).resolve())

    def interceptRequest(self, info):
        url = info.requestUrl()
        ours = url.isLocalFile() and str(Path(url.toLocalFile()).resolve().parent) == self.page_dir
        if not (ours or url.scheme() == "data"):
            info.block(True)


class MailPage(QWebEnginePage):
    def acceptNavigationRequest(self, url, kind, is_main_frame):
        if kind == QWebEnginePage.NavigationType.NavigationTypeLinkClicked:
            if url.scheme() in ("http", "https", "mailto"):
                answer = QMessageBox.question(None, "Open link?", url.toString()[:500])
                if answer == QMessageBox.StandardButton.Yes:
                    QDesktopServices.openUrl(url)
            return False
        return url.isLocalFile()


def is_maildir_part(path):
    """True for the cur, new and tmp directories inside a Maildir folder."""
    return path.name in ("cur", "new", "tmp") and (path.parent / "cur").is_dir()


def folder_name(name):
    """Decode IMAP's modified UTF-7 (how Dovecot stores accented folder names)."""
    def decode(match):
        if not match[1]:
            return "&"
        try:
            data = match[1].replace(",", "/")
            return base64.b64decode(data + "=" * (-len(data) % 4)).decode("utf-16-be")
        except (binascii.Error, UnicodeDecodeError):
            return match[0]
    return re.sub(r"&([A-Za-z0-9+,]*)-", decode, name)


def subfolders(path):
    """Directories directly inside path, without cur/new/tmp."""
    try:
        with os.scandir(path) as entries:
            found = [Path(e.path) for e in entries if e.is_dir(follow_symlinks=False)]
    except OSError:
        return []
    return [p for p in found if not is_maildir_part(p)]


def maildir_parts(path):
    """['A', 'B'] for a Maildir++ folder named .A.B, otherwise an empty list."""
    if path.name.startswith(".") and (path / "cur").is_dir():
        return [p for p in path.name.split(".") if p]
    return []


def check_name(name, dotted):
    if not name or "/" in name or "\0" in name or name in ("cur", "new", "tmp"):
        raise ValueError("That name is empty or not allowed.")
    if name.startswith(".") or (dotted and "." in name):
        raise ValueError("Folder names cannot use dots here (Maildir++ uses them for levels).")


def create_folder(parent, name, level=None):
    """Create a folder. level is (directory, parts) for a Maildir++ parent."""
    if level is None and ((parent / "cur").is_dir()
                          or any(maildir_parts(p) for p in subfolders(parent))):
        level = (parent, [])
    check_name(name, level is not None)
    if level is None:
        target = parent / name
        target.mkdir()
        return target
    directory, parts = Path(level[0]), list(level[1])
    wanted = parts + [name]
    if any(maildir_parts(p)[:len(wanted)] == wanted for p in subfolders(directory)):
        raise FileExistsError(f"{name} already exists")
    target = directory / ("." + ".".join(wanted))
    target.mkdir()
    for part in ("cur", "new", "tmp"):
        (target / part).mkdir()
    return target


def rename_folder(path, name, level=None):
    """Rename without merging or overwriting. Returns [(new, old), ...] for undo.

    For Maildir++ every subfolder (.A.B under .A) is renamed with its parent."""
    check_name(name, level is not None)
    if level is None:
        pairs = [(path.parent / name, path)]
    else:
        directory, parts = Path(level[0]), list(level[1])
        wanted = parts[:-1] + [name]
        found = {p: maildir_parts(p) for p in subfolders(directory)}
        if wanted != parts and any(f[:len(wanted)] == wanted for f in found.values()):
            raise FileExistsError(f"{name} already exists")
        pairs = [(directory / ("." + ".".join(wanted + f[len(parts):])), old)
                 for old, f in found.items() if f[:len(parts)] == parts]
    pairs = [(new, old) for new, old in pairs if new != old]
    for new, _ in pairs:
        if new.exists():
            raise FileExistsError(f"{new} already exists")
    done = []
    try:
        for new, old in pairs:
            os.rename(old, new)
            done.append((new, old))
    except OSError:
        for new, old in reversed(done):  # all or nothing
            os.rename(new, old)
        raise
    return done


class FolderTree(QTreeWidget):
    """Folders under root. Maildir++ names such as .A.B are shown nested (A > B)."""
    PATH = Qt.ItemDataRole.UserRole
    LOADED = Qt.ItemDataRole.UserRole + 1
    LEVEL = Qt.ItemDataRole.UserRole + 2  # (directory, parts) of a Maildir++ folder

    def __init__(self, root):
        super().__init__()
        self.root = root
        self.setHeaderHidden(True)
        self.itemExpanded.connect(self.populate)
        self.reload()

    def reload(self):
        """Read the folders again, keeping what was open and selected."""
        def walk(item, key):
            yield key, item
            for i in range(item.childCount()):
                yield from walk(item.child(i), key + (item.child(i).text(0),))

        opened, current = set(), None
        if self.topLevelItemCount():
            for key, item in walk(self.topLevelItem(0), ()):
                if item.isExpanded():
                    opened.add(key)
                if item is self.currentItem():
                    current = key
        self.blockSignals(True)
        self.clear()
        top = self.make_item(self.root.name or str(self.root), self.root)
        self.addTopLevelItem(top)
        self.populate(top)
        top.setExpanded(True)
        pending = [(top, ())]
        while pending:
            item, key = pending.pop()
            if key in opened:
                self.populate(item)
                item.setExpanded(True)
            if key == current:
                self.setCurrentItem(item)
            pending += [(item.child(i), key + (item.child(i).text(0),))
                        for i in range(item.childCount())]
        self.blockSignals(False)

    def select_path(self, path):
        """Open the tree down to a folder and select it."""
        pending = [self.topLevelItem(0)]
        while pending:
            item = pending.pop()
            real = item.data(0, self.PATH)
            if real and Path(real) == path:
                self.setCurrentItem(item)
                self.scrollToItem(item)
                return
            level = item.data(0, self.LEVEL)
            nested = level and maildir_parts(path)[:len(level[1])] == list(level[1])
            if real and path.is_relative_to(real) or nested:
                self.populate(item)
            pending += [item.child(i) for i in range(item.childCount())]

    def make_item(self, label, path):
        item = QTreeWidgetItem([label])
        item.setData(0, self.PATH, str(path) if path else None)
        if path and subfolders(path):
            item.setChildIndicatorPolicy(QTreeWidgetItem.ChildIndicatorPolicy.ShowIndicator)
        return item

    def populate(self, item):
        """Read one directory, the first time its item is opened."""
        path = item.data(0, self.PATH)
        if not path or item.data(0, self.LOADED):
            return
        item.setData(0, self.LOADED, True)
        nodes = {(): item}
        entries = []
        for child in subfolders(path):
            parts = maildir_parts(child)
            if parts:
                entries.append((tuple(parts), child, True))
            else:
                entries.append(((child.name,), child, False))
        for parts, child, dotted in sorted(entries, key=lambda e: [p.casefold() for p in e[0]]):
            for depth in range(1, len(parts) + 1):
                key = (dotted, *parts[:depth])
                above = (dotted, *parts[:depth - 1]) if depth > 1 else ()
                if key not in nodes:
                    label = folder_name(parts[depth - 1]) if dotted else parts[depth - 1]
                    nodes[key] = self.make_item(label, child if depth == len(parts) else None)
                    if dotted:
                        nodes[key].setData(0, self.LEVEL, [path, list(parts[:depth])])
                    nodes[above].addChild(nodes[key])
            node = nodes[(dotted, *parts)]
            if not node.data(0, self.PATH):  # was only a level in a longer name
                node.setData(0, self.PATH, str(child))

    def current_path(self):
        item = self.currentItem()
        path = item.data(0, self.PATH) if item else None
        return Path(path) if path else None


class Viewer(QMainWindow):
    def __init__(self, start, edit=False):
        super().__init__()
        self.root = start.resolve()
        self.trash = self.root.parent / (self.root.name + "-trash")
        self.undo_stack = []
        self.setWindowTitle(f"emlview (EDITING {self.root})" if edit else "emlview (read-only)")
        self.resize(1200, 800)
        self.tmp = tempfile.TemporaryDirectory(prefix="emlview-")
        self.page_file = Path(self.tmp.name, "message.html")
        self.attachments = []

        self.folders = FolderTree(self.root)
        self.folders.currentItemChanged.connect(lambda *_: self.open_current_folder())
        QShortcut(QKeySequence("F5"), self, self.folders.reload)
        if edit:
            for label, keys, function in (("New folder...", "Ctrl+N", self.new_folder),
                                          ("Rename folder...", "F2", self.rename_current)):
                action = QAction(label, self.folders)
                action.setShortcut(QKeySequence(keys))
                action.setShortcutContext(Qt.ShortcutContext.WidgetShortcut)
                action.triggered.connect(lambda _, f=function: f())
                self.folders.addAction(action)
            self.folders.setContextMenuPolicy(Qt.ContextMenuPolicy.ActionsContextMenu)

        self.filter = QLineEdit(placeholderText="Type to filter, press Enter to search with notmuch")
        self.filter.textChanged.connect(self.apply_filter)
        self.filter.returnPressed.connect(self.search)
        self.messages = QTreeWidget()
        self.messages.setHeaderLabels(["Date", "From", "Subject"])
        self.messages.setRootIsDecorated(False)
        self.messages.setSortingEnabled(True)
        self.messages.currentItemChanged.connect(self.show_item)
        self.messages.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        menu = [("Export copies...", "Ctrl+E", self.export_selected),
                ("Copy file path", "Ctrl+Shift+C", self.copy_paths)]
        if edit:
            menu += [("Move to folder...", "Ctrl+M", self.move_selected),
                     ("Move to trash", "Del", self.delete_selected)]
            QShortcut(QKeySequence("Ctrl+Z"), self, self.undo)
        for label, keys, function in menu:
            action = QAction(label, self.messages)
            action.setShortcut(QKeySequence(keys))
            action.setShortcutContext(Qt.ShortcutContext.WidgetShortcut)
            action.triggered.connect(lambda _, f=function: f())
            self.messages.addAction(action)
        self.messages.setContextMenuPolicy(Qt.ContextMenuPolicy.ActionsContextMenu)

        self.profile = QWebEngineProfile(self)  # off the record
        self.guard = Offline(self.tmp.name)
        self.profile.setUrlRequestInterceptor(self.guard)
        self.web = QWebEngineView()
        self.web.setPage(MailPage(self.profile, self.web))
        self.web.settings().setAttribute(QWebEngineSettings.WebAttribute.JavascriptEnabled, False)

        self.attach_bar = QHBoxLayout()
        top = QWidget()
        layout = QVBoxLayout(top)
        layout.addWidget(self.filter)
        layout.addWidget(self.messages)
        bottom = QWidget()
        layout = QVBoxLayout(bottom)
        layout.addWidget(self.web, 1)
        layout.addLayout(self.attach_bar)

        right = QSplitter(Qt.Orientation.Vertical)
        right.addWidget(top)
        right.addWidget(bottom)
        right.setSizes([300, 500])
        main = QSplitter()
        main.addWidget(self.folders)
        main.addWidget(right)
        main.setSizes([250, 950])
        self.setCentralWidget(main)
        self.load_folder(start)

    def open_current_folder(self):
        path = self.folders.current_path()
        if path:
            self.load_folder(path)

    def new_folder(self):
        item = self.folders.currentItem()
        if not item:
            return
        name, ok = QInputDialog.getText(self, "New folder", f"Name (inside {item.text(0)}):")
        if not ok:
            return
        path = item.data(0, FolderTree.PATH)
        level = item.data(0, FolderTree.LEVEL)
        try:
            target = create_folder(Path(path) if path else None, name.strip(), level)
        except (OSError, ValueError) as err:
            QMessageBox.warning(self, "Not created", str(err))
            return
        self.folders.reload()
        self.folders.select_path(target)

    def rename_current(self):
        item = self.folders.currentItem()
        if not item or item is self.folders.topLevelItem(0):
            return
        name, ok = QInputDialog.getText(self, "Rename folder", "New name:",
                                        text=item.text(0))
        if not ok or name.strip() == item.text(0):
            return
        path = item.data(0, FolderTree.PATH)
        try:
            done = rename_folder(Path(path) if path else None, name.strip(),
                                 item.data(0, FolderTree.LEVEL))
        except (OSError, ValueError) as err:
            QMessageBox.warning(self, "Not renamed", str(err))
            return
        if not done:
            return
        self.undo_stack.append(done)
        self.messages.clear()  # the listed paths are out of date
        self.folders.reload()
        renamed = {old: new for new, old in done}
        if path:
            self.folders.select_path(renamed.get(Path(path), Path(path)))
        self.statusBar().showMessage(f"Renamed to {name.strip()}. Ctrl+Z undoes.")

    def load_folder(self, folder):
        self.filter.clear()
        try:
            places = [folder] + [folder / d for d in ("cur", "new") if (folder / d).is_dir()]
            paths = [p for place in places for p in place.iterdir() if is_message(p)]
        except OSError as err:
            self.statusBar().showMessage(str(err))
            return
        self.list_messages(paths)
        self.statusBar().showMessage(f"{len(paths)} messages in {folder}")

    def search(self):
        query = self.filter.text().strip()
        if not query:
            return
        try:
            paths = notmuch_search(query)
        except subprocess.CalledProcessError as err:
            self.statusBar().showMessage(err.stderr.decode(errors="replace").strip())
            return
        except (OSError, subprocess.TimeoutExpired, ValueError) as err:
            self.statusBar().showMessage(f"notmuch search failed: {err}")
            return
        self.filter.clear()  # the query is not a text filter for the results
        self.list_messages(paths)
        self.statusBar().showMessage(f"{len(paths)} results (max 500) for: {query}")

    def list_messages(self, paths):
        self.messages.clear()
        self.messages.setSortingEnabled(False)
        for path in paths:
            try:
                msg = read_headers(path)
            except Exception:
                continue
            item = QTreeWidgetItem([sort_date(msg), header(msg, "from"),
                                    header(msg, "subject") or path.name])
            item.setData(0, Qt.ItemDataRole.UserRole, str(path))
            self.messages.addTopLevelItem(item)
        self.messages.setSortingEnabled(True)
        self.messages.sortByColumn(0, Qt.SortOrder.DescendingOrder)
        self.messages.setColumnWidth(0, 130)
        self.messages.setColumnWidth(1, 250)

    def selected(self):
        """Selected rows that are visible (never touch filtered-out messages)."""
        return [i for i in self.messages.selectedItems() if not i.isHidden()]

    def selected_paths(self):
        return [Path(i.data(0, Qt.ItemDataRole.UserRole)) for i in self.selected()]

    def copy_paths(self):
        paths = self.selected_paths()
        if paths:
            QApplication.clipboard().setText("\n".join(map(str, paths)))
            self.statusBar().showMessage(f"Copied {len(paths)} path(s): {paths[0]}")

    def export_selected(self):
        paths = self.selected_paths()
        if not paths:
            return
        chosen = QFileDialog.getExistingDirectory(self, "Export to folder", str(Path.home()),
                                                  QFileDialog.Option.DontUseNativeDialog)
        if not chosen:
            return
        chosen = Path(chosen).resolve()
        if chosen.is_relative_to(self.root):
            QMessageBox.warning(self, "Not exported", f"Pick a folder outside {self.root}")
            return
        try:
            listing = export_messages(paths, chosen)
        except OSError as err:
            QMessageBox.warning(self, "Export incomplete", str(err))
            return
        self.statusBar().showMessage(f"{len(paths)} exported to {chosen}, sums in {listing.name}")

    def move_items(self, items, destination):
        """destination is a folder, or None for the trash."""
        done, problems = [], []
        for item in items:
            source = Path(item.data(0, Qt.ItemDataRole.UserRole))
            try:
                real = source.resolve()
                if not real.is_relative_to(self.root):
                    raise PermissionError(f"outside {self.root}, not touched")
                folder = destination
                if folder is None:
                    folder = self.trash / real.parent.relative_to(self.root)
                    folder.mkdir(parents=True, exist_ok=True)
                target = move_file(source, folder)
            except OSError as err:
                problems.append(f"{source.name}: {err}")
                continue
            if target != source:
                done.append((target, source))
                self.messages.takeTopLevelItem(self.messages.indexOfTopLevelItem(item))
        if done:
            self.undo_stack.append(done)
        where = "trash" if destination is None else str(destination)
        self.statusBar().showMessage(f"{len(done)} moved to {where}. Ctrl+Z undoes.")
        if problems:
            QMessageBox.warning(self, "Not moved", "\n".join(problems[:15]))

    def delete_selected(self):
        self.move_items(self.selected(), None)

    def ask_folder(self):
        """Pick a destination from the same tree as the main window."""
        dialog = QDialog(self)
        dialog.setWindowTitle("Move to folder")
        dialog.resize(350, 500)
        tree = FolderTree(self.root)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                   | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout = QVBoxLayout(dialog)
        layout.addWidget(tree)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        return tree.current_path()

    def move_selected(self):
        items = self.selected()
        if not items:
            return
        chosen = self.ask_folder()
        if not chosen:
            return
        self.move_items(items, chosen)

    def undo(self):
        if not self.undo_stack:
            return
        restored, problems = 0, []
        for now, before in self.undo_stack.pop():
            try:
                if before.exists():
                    raise FileExistsError(f"{before} already exists")
                os.rename(now, before)
                restored += 1
            except OSError as err:
                problems.append(str(err))
        self.folders.reload()
        self.load_folder(self.folders.current_path() or self.root)
        self.statusBar().showMessage(f"{restored} restored")
        if problems:
            QMessageBox.warning(self, "Not restored", "\n".join(problems[:15]))

    def apply_filter(self, text):
        needle = text.casefold()
        for i in range(self.messages.topLevelItemCount()):
            item = self.messages.topLevelItem(i)
            line = " ".join(item.text(c) for c in range(3)).casefold()
            item.setHidden(needle not in line)

    def show_item(self, item, _previous=None):
        if item:
            self.statusBar().showMessage(item.data(0, Qt.ItemDataRole.UserRole))
            self.show_message(Path(item.data(0, Qt.ItemDataRole.UserRole)))

    def show_message(self, path):
        while self.attach_bar.count():
            widget = self.attach_bar.takeAt(0).widget()
            if widget:
                widget.deleteLater()
        try:
            msg = read_message(path)
            page = render(msg)
            self.attachments = list(msg.iter_attachments()) if msg.is_multipart() else []
        except Exception as err:
            page = f"<p>Could not read this message: {html.escape(str(err))}</p>"
            self.attachments = []
        self.page_file.write_text(page, encoding="utf-8", errors="replace")
        self.web.load(QUrl.fromLocalFile(str(self.page_file)))
        for number, part in enumerate(self.attachments):
            name = self.safe_name(part, number)
            button = QPushButton(name[:40])
            button.clicked.connect(lambda _, p=part, n=name: self.attachment(p, n))
            self.attach_bar.addWidget(button)
        self.attach_bar.addStretch()

    @staticmethod
    def safe_name(part, number):
        try:
            name = part.get_filename() or ""
        except Exception:
            name = ""
        name = os.path.basename(name.replace("\\", "/")).replace("\0", "").lstrip(".")
        fallback = ".eml" if part.get_content_type() == "message/rfc822" else ".bin"
        return name[-150:] or f"attachment-{number + 1}{fallback}"

    @staticmethod
    def payload(part):
        if part.get_content_type() == "message/rfc822":
            return part.get_payload(0).as_bytes()
        return part.get_payload(decode=True) or b""

    def attachment(self, part, name):
        box = QMessageBox(self)
        box.setText(name)
        safe = Path(name).suffix.lower() not in NEVER_OPEN
        opener = box.addButton("Open a copy", QMessageBox.ButtonRole.AcceptRole) if safe else None
        saver = box.addButton("Save as...", QMessageBox.ButtonRole.ActionRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.exec()
        if opener and box.clickedButton() == opener:
            target = Path(tempfile.mkdtemp(dir=self.tmp.name), name)
            target.write_bytes(self.payload(part))
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))
        elif box.clickedButton() == saver:
            target, _ = QFileDialog.getSaveFileName(self, "Save attachment",
                                                    str(Path.home() / name))
            if target:
                Path(target).write_bytes(self.payload(part))


def main():
    app = QApplication(sys.argv)
    app.setWindowIcon(QIcon(str(Path(__file__).resolve().with_name("emlview.svg"))))
    app.setDesktopFileName("emlview")
    args = app.arguments()[1:]
    edit = "--edit" in args
    args = [a for a in args if a != "--edit"]
    start = Path(args[0] if args else ".").expanduser().resolve()
    viewer = Viewer(start if start.is_dir() else start.parent, edit)
    viewer.show()
    if start.is_file():
        viewer.show_message(start)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
