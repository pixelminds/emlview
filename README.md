# emlView

A small viewer for folders of `.eml` files and Maildir folders. No import, no
account setup, no database of its own. Read-only unless you ask to edit.

## Install (Debian 13)

```sh
sudo apt install python3-pyqt6 python3-pyqt6.qtwebengine
sudo apt install notmuch    # optional, for full-archive search
```

## Run

```sh
python3 emlview.py                        # current folder
python3 emlview.py /path/to/folder        # a folder
python3 emlview.py /path/to/message.eml   # one message
python3 emlview.py --edit /path/to/copy   # allow moving and deleting
```

**Use `--edit` only on a replaceable copy, never on the master archive.**

## Keys

Message keys act on the message list and folder keys on the tree, so click there first.

| Key | Action | Needs `--edit` |
|---|---|---|
| type in the search box | filter the current list | no |
| Enter in the search box | search with notmuch | no |
| Shift+click, Ctrl+click | select several messages | no |
| Ctrl+N (folder tree) | new folder inside the selected one | yes |
| F2 (folder tree) | rename folder | yes |
| F5 | reload the folder tree | no |
| Ctrl+E | export copies | no |
| Ctrl+Shift+C | copy file paths | no |
| Ctrl+M | move to another folder | yes |
| Del | move to trash | yes |
| Ctrl+Z | undo moves and deletions (until the window closes) | yes |

Export, path, move and delete are also in the right-click menu.

## Vim keys

| Key | Action |
|---|---|
| j, k | down, up (scrolls in the message pane) |
| h, l | previous or next pane: folders, list, message. In the tree, close or open |
| gg, G | first, last |
| J, K | extend the selection |
| / | type a filter or search; Esc returns to the list |
| dd | move selected to trash (needs `--edit`) |
| u | undo (needs `--edit`) |

## Editing

- Only files and folders inside the starting folder can be changed.
- Renaming a folder also renames its Maildir++ subfolders. Ctrl+Z undoes it.
- A new folder inside a Maildir is a Maildir++ dot folder. File managers hide
  these; Ctrl+H shows them in Dolphin.
- There is no folder deletion.
- Del moves messages to `<folder>-trash`, next to the starting folder.
  Nothing is erased.
- A move never replaces an existing file.
- Close other mail clients using the same files while pruning.
- Run `notmuch new` afterwards to update the index.

## Search

Needs a notmuch index (`notmuch setup`, then `notmuch new`). Up to 500 results,
newest first. Set `NOTMUCH_CONFIG` to use another configuration.

```
from:name@example.org
subject:planol
date:2009..2012
id:abc123@example.org
```

## Export and evidence

Export writes byte-for-byte `.eml` copies and a `SHA256SUMS.txt` with each
checksum, original path and Message-ID. To check the copies, in that folder:

```sh
sha256sum -c SHA256SUMS.txt
```

If there are several exports in one folder, check each `SHA256SUMS (n).txt` too.
A checksum shows a copy has not changed since export, not that the message is
authentic.

## Finding an original by Message-ID

Leave out the `< >`.

```sh
notmuch search --output=files id:abc123@example.org
grep -rlF 'abc123@example.org' /path/to/master    # unindexed folders
```

In Gmail: `rfc822msgid:abc123@example.org`

## Privacy and limits

- JavaScript and remote content are blocked. Links ask before opening.
- Attachments open as temporary copies; scripts, HTML and similar can only be
  saved.
- Large folders are slow to load.

## License

GPL-3.0-or-later. See [LICENSE](LICENSE.md).