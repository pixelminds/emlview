#!/usr/bin/env python3
"""emlview: a read-only viewer for folders of .eml files (and Maildir cur/new).
Typing filters the list; Enter searches the whole notmuch index.

Usage: emlview.py [folder-or-message]
Debian: apt install python3-pyqt6 python3-pyqt6.qtwebengine notmuch
"""
import base64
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

from PyQt6.QtCore import QDir, Qt, QUrl
from PyQt6.QtGui import QDesktopServices, QFileSystemModel
from PyQt6.QtWebEngineCore import (QWebEnginePage, QWebEngineProfile,
                                   QWebEngineSettings, QWebEngineUrlRequestInterceptor)
from PyQt6.QtWebEngineWidgets import QWebEngineView
from PyQt6.QtWidgets import (QApplication, QFileDialog, QHBoxLayout, QLineEdit,
                             QMainWindow, QMessageBox, QPushButton, QSplitter,
                             QTreeView, QTreeWidget, QTreeWidgetItem, QVBoxLayout,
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
        for name in ("From", "To", "Cc", "Date", "Subject") if header(msg, name))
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


class Viewer(QMainWindow):
    def __init__(self, start):
        super().__init__()
        self.setWindowTitle("emlview (read-only)")
        self.resize(1200, 800)
        self.tmp = tempfile.TemporaryDirectory(prefix="emlview-")
        self.page_file = Path(self.tmp.name, "message.html")
        self.attachments = []

        self.fs = QFileSystemModel()
        self.fs.setReadOnly(True)
        self.fs.setFilter(QDir.Filter.AllDirs | QDir.Filter.NoDotAndDotDot | QDir.Filter.Hidden)
        self.fs.setRootPath(str(start))
        self.folders = QTreeView()
        self.folders.setModel(self.fs)
        self.folders.setRootIndex(self.fs.index(str(start)))
        for column in (1, 2, 3):
            self.folders.hideColumn(column)
        self.folders.setHeaderHidden(True)
        self.folders.selectionModel().currentChanged.connect(
            lambda index, _: self.load_folder(Path(self.fs.filePath(index))))

        self.filter = QLineEdit(placeholderText="Type to filter, press Enter to search with notmuch")
        self.filter.textChanged.connect(self.apply_filter)
        self.filter.returnPressed.connect(self.search)
        self.messages = QTreeWidget()
        self.messages.setHeaderLabels(["Date", "From", "Subject"])
        self.messages.setRootIsDecorated(False)
        self.messages.setSortingEnabled(True)
        self.messages.currentItemChanged.connect(self.show_item)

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

    def load_folder(self, folder):
        self.filter.clear()
        try:
            paths = [p for p in folder.iterdir() if is_message(p)]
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

    def apply_filter(self, text):
        needle = text.casefold()
        for i in range(self.messages.topLevelItemCount()):
            item = self.messages.topLevelItem(i)
            line = " ".join(item.text(c) for c in range(3)).casefold()
            item.setHidden(needle not in line)

    def show_item(self, item, _previous=None):
        if item:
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
    start = Path(sys.argv[1] if len(sys.argv) > 1 else ".").expanduser().resolve()
    viewer = Viewer(start if start.is_dir() else start.parent)
    viewer.show()
    if start.is_file():
        viewer.show_message(start)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
