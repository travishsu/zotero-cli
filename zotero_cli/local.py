""" Backend that reads directly from the local Zotero data directory.

Zotero keeps an exclusive lock on ``zotero.sqlite`` while it is running, and
writing to that file from the outside can corrupt it. We therefore never touch
the live database: it is copied (together with its write-ahead log) into a
private snapshot that is refreshed whenever the original changes, and all
queries run against that snapshot.

Writes (creating and editing notes) are delegated to the Zotero Web API if an
API key is configured; Zotero then syncs the change back into the local
database.
"""
import glob
import logging
import os
import re
import shutil
import sqlite3
import sys
import time
from contextlib import closing
from io import open

import click
from pathlib import Path

from zotero_cli.backend import CITEKEY_PAT, ZoteroBackend
from zotero_cli.common import APP_NAME, Annotation, Item, load_config
from zotero_cli.index import SearchIndex

LINK_MODES = {
    0: 'imported_file',
    1: 'imported_url',
    2: 'linked_file',
    3: 'linked_url',
    4: 'embedded_image',
}
# Zotero stores dates as "YYYY-MM-DD <date as entered>"
MULTIPART_DATE_PAT = re.compile(r'^\d{4}-\d{2}-\d{2} (.*)$')
PREF_PAT = re.compile(
    r'user_pref\("extensions\.zotero\.baseAttachmentPath",\s*"(.*)"\);')

FIELD_QUERY = """
    SELECT d.itemID, f.fieldName, v.value
    FROM itemData d
    JOIN fields f USING (fieldID)
    JOIN itemDataValues v USING (valueID)
    WHERE f.fieldName IN ('title', 'abstractNote', 'date', 'extra')
"""
# Same semantics as the Web API's /items/top: everything except annotations
# and notes/attachments that belong to a parent item
TOPLEVEL_QUERY = """
    SELECT i.itemID, i.key, n.title FROM items i
    JOIN libraries l USING (libraryID)
    JOIN itemTypes t USING (itemTypeID)
    LEFT JOIN itemNotes n USING (itemID)
    WHERE l.type = 'user'
      AND t.typeName != 'annotation'
      AND i.itemID NOT IN (SELECT itemID FROM itemNotes
                           WHERE parentItemID IS NOT NULL)
      AND i.itemID NOT IN (SELECT itemID FROM itemAttachments
                           WHERE parentItemID IS NOT NULL)
      AND i.itemID NOT IN (SELECT itemID FROM deletedItems)
"""
CREATOR_QUERY = """
    SELECT ic.itemID, ic.creatorTypeID, c.lastName, c.firstName
    FROM itemCreators ic JOIN creators c USING (creatorID)
    ORDER BY ic.itemID, ic.orderIndex
"""
NOTES_QUERY = """
    SELECT n.itemID, i.key, i.version, n.note FROM itemNotes n
    JOIN items i USING (itemID)
    JOIN items p ON p.itemID = n.parentItemID
    JOIN libraries l ON l.libraryID = p.libraryID
    WHERE p.key = ? AND l.type = 'user'
      AND n.itemID NOT IN (SELECT itemID FROM deletedItems)
    ORDER BY n.itemID
"""
ATTACHMENTS_QUERY = """
    SELECT a.itemID, i.key, a.linkMode, a.contentType, a.path,
           (SELECT v.value FROM itemData d
              JOIN fields f USING (fieldID)
              JOIN itemDataValues v USING (valueID)
             WHERE d.itemID = a.itemID AND f.fieldName = 'title') AS title
    FROM itemAttachments a
    JOIN items i USING (itemID)
    LEFT JOIN items p ON p.itemID = a.parentItemID
    JOIN libraries l ON l.libraryID = i.libraryID
    WHERE l.type = 'user'
      -- children of the item, or the item itself if it is a standalone file
      AND (p.key = :key OR (a.parentItemID IS NULL AND i.key = :key))
      AND a.itemID NOT IN (SELECT itemID FROM deletedItems)
    ORDER BY a.itemID
"""
ANNOTATIONS_QUERY = """
    SELECT i.key, a.type, a.pageLabel, a.text, a.comment, a.color,
           (SELECT v.value FROM itemData d
              JOIN fields f USING (fieldID)
              JOIN itemDataValues v USING (valueID)
             WHERE d.itemID = att.itemID AND f.fieldName = 'title') AS title,
           a.sortIndex
    FROM itemAnnotations a
    JOIN items i USING (itemID)
    JOIN items att ON att.itemID = a.parentItemID
    JOIN itemAttachments ia ON ia.itemID = att.itemID
    LEFT JOIN items p ON p.itemID = ia.parentItemID
    JOIN libraries l ON l.libraryID = i.libraryID
    WHERE l.type = 'user'
      AND (p.key = :key OR att.key = :key)
      AND a.itemID NOT IN (SELECT itemID FROM deletedItems)
    ORDER BY title, a.sortIndex
"""
ANNOTATION_TYPES = {
    1: 'highlight',
    2: 'note',
    3: 'image',
    4: 'ink',
    5: 'underline',
    6: 'text',
}


def default_data_dir():
    """ Default location of the Zotero (>= 5) data directory. """
    return os.path.join(os.path.expanduser('~'), 'Zotero')


def _profile_dirs():
    home = os.path.expanduser('~')
    if sys.platform == 'darwin':
        pattern = os.path.join(home, 'Library', 'Application Support',
                               'Zotero', 'Profiles', '*')
    elif sys.platform == 'win32':
        pattern = os.path.join(os.environ.get('APPDATA', home),
                               'Zotero', 'Zotero', 'Profiles', '*')
    else:
        pattern = os.path.join(home, '.zotero', 'zotero', '*')
    return glob.glob(pattern)


def find_base_attachment_dir():
    """ Read the "Linked Attachment Base Directory" from Zotero's prefs. """
    for profile in _profile_dirs():
        prefs = os.path.join(profile, 'prefs.js')
        if not os.path.exists(prefs):
            continue
        with open(prefs, encoding='utf-8') as fp:
            match = PREF_PAT.search(fp.read())
        if match:
            # prefs.js stores JS string literals, unescape backslashes
            return match.group(1).replace('\\\\', '\\')
    return None


def _user_date(value):
    """ Strip Zotero's internal sort prefix from a date field. """
    match = MULTIPART_DATE_PAT.match(value or '')
    return match.group(1) if match else value


def _creator_summary(creators):
    """ Mimic the Web API's ``creatorSummary``.

    :param creators:    (creatorTypeID, lastName, firstName) tuples, ordered
    """
    if not creators:
        return None
    primary_type = creators[0][0]
    names = [last or first for type_id, last, first in creators
             if type_id == primary_type]
    if len(names) == 1:
        return names[0]
    elif len(names) == 2:
        return u"{} and {}".format(*names)
    return u"{} et al.".format(names[0])


class LocalBackend(ZoteroBackend):
    def __init__(self, api_key=None, library_id=None, library_type='user',
                 autosync=False):
        """ Backend that reads from the local Zotero data directory.

        Takes the same arguments as :py:class:`ZoteroBackend`. API key and
        library ID are optional and only needed for writing notes.
        """
        self._logger = logging.getLogger()
        app_dir = click.get_app_dir(APP_NAME)
        self.config = load_config()
        self.note_format = self.config['zotcli.note_format']
        self.data_dir = Path(os.path.expanduser(
            self.config.get('zotcli.data_dir') or default_data_dir()))
        self.storage_dir = self.data_dir / 'storage'
        base_dir = (self.config.get('zotcli.base_attachment_dir')
                    or find_base_attachment_dir())
        self.base_attachment_dir = Path(base_dir) if base_dir else None
        self._db_path = self.data_dir / 'zotero.sqlite'
        if not self._db_path.exists():
            raise ValueError(
                "Could not find a Zotero database at {}. Set `data_dir` in "
                "the configuration.".format(self._db_path))
        self._snapshot_dir = Path(app_dir) / 'snapshot'
        self._snapshot_path = self._snapshot_dir / 'zotero.sqlite'

        api_key = api_key or self.config.get('zotcli.api_key')
        library_id = library_id or self.config.get('zotcli.library_id')
        self._zot = None
        if api_key and library_id:
            from pyzotero.zotero import Zotero
            self._zot = Zotero(library_id=library_id, api_key=api_key,
                               library_type=library_type)

        self._index = SearchIndex(os.path.join(app_dir, 'index.sqlite'))
        if autosync and self._source_mtime() > self._index.last_modified:
            num_updated = self.synchronize()
            self._logger.debug("Re-indexed %d items from local database",
                               num_updated)

    # ---- Snapshot handling ------------------------------------------------

    def _source_files(self):
        return [Path(str(self._db_path) + suffix) for suffix in ('', '-wal')]

    def _source_mtime(self):
        return int(max(f.stat().st_mtime for f in self._source_files()
                       if f.exists()))

    def _refresh_snapshot(self):
        """ Copy the live database into our snapshot if it has changed. """
        if (self._snapshot_path.exists() and
                self._snapshot_path.stat().st_mtime >= self._source_mtime()):
            return
        if not self._snapshot_dir.exists():
            self._snapshot_dir.mkdir(parents=True)
        tmp_dir = Path(str(self._snapshot_dir) + '.tmp')
        for attempt in range(3):
            if tmp_dir.exists():
                shutil.rmtree(str(tmp_dir))
            tmp_dir.mkdir()
            for src in self._source_files():
                if src.exists():
                    shutil.copy2(str(src), str(tmp_dir / src.name))
            tmp_db = tmp_dir / 'zotero.sqlite'
            try:
                # Fold the WAL into the copy and make it a standalone file
                with closing(sqlite3.connect(str(tmp_db))) as conn:
                    conn.execute("PRAGMA journal_mode=DELETE").fetchone()
                    conn.execute("SELECT count(*) FROM items").fetchone()
                break
            except sqlite3.DatabaseError as e:
                # Zotero wrote to the database while we were copying it
                self._logger.debug("Snapshot attempt %d failed: %s",
                                   attempt + 1, e)
                time.sleep(0.5)
        else:
            raise click.ClickException(
                "Could not take a consistent snapshot of {}"
                .format(self._db_path))
        os.utime(str(tmp_db), None)
        if self._snapshot_path.exists():
            self._snapshot_path.unlink()
        shutil.move(str(tmp_db), str(self._snapshot_path))
        shutil.rmtree(str(tmp_dir))

    def _connect(self):
        self._refresh_snapshot()
        uri = 'file:{}?mode=ro'.format(self._snapshot_path.as_posix())
        return closing(sqlite3.connect(uri, uri=True))

    # ---- Reading ------------------------------------------------------------

    def synchronize(self):
        """ Rebuild the search index from the local Zotero database. """
        items = tuple(self.items())
        with self._connect() as conn:
            version = conn.execute(
                "SELECT version FROM libraries WHERE type = 'user'"
            ).fetchone()[0]
        self._index.rebuild(items, version)
        return len(items)

    def items(self, query=None, limit=None, recursive=False, since=0):
        """ Get all top-level items in the user library.

        Only the arguments needed for indexing are supported; filtering is
        done through :py:meth:`search`.
        """
        with self._connect() as conn:
            fields = {}
            for item_id, name, value in conn.execute(FIELD_QUERY):
                fields.setdefault(item_id, {})[name] = value
            creators = {}
            for item_id, type_id, last, first in conn.execute(CREATOR_QUERY):
                creators.setdefault(item_id, []).append(
                    (type_id, last, first))
            rows = conn.execute(TOPLEVEL_QUERY).fetchall()
        for item_id, key, note_title in rows:
            data = fields.get(item_id, {})
            if note_title and 'title' not in data:
                data['title'] = note_title
            matches = CITEKEY_PAT.finditer(data.get('extra') or '')
            yield Item(key=key,
                       creator=_creator_summary(creators.get(item_id)),
                       title=data.get('title', "Untitled"),
                       abstract=data.get('abstractNote'),
                       date=_user_date(data.get('date')),
                       citekey=next((m.group(1) for m in matches), None))

    def notes(self, item_id):
        """ Get all notes for a given item, in the Web API's format. """
        with self._connect() as conn:
            rows = conn.execute(NOTES_QUERY, (item_id,)).fetchall()
        for _, key, version, html in rows:
            note = {'key': key, 'version': version,
                    'data': {'key': key, 'version': version,
                             'itemType': 'note', 'parentItem': item_id,
                             'note': html or ''}}
            note['data']['note'] = self._make_note(note)
            yield note

    def attachments(self, item_id):
        """ Get all file attachments for a given item, with resolved paths.

        Attachments whose files are not available locally are skipped.
        """
        with self._connect() as conn:
            rows = conn.execute(ATTACHMENTS_QUERY,
                                {'key': item_id}).fetchall()
        attachments = []
        for _, key, link_mode, content_type, path, title in rows:
            fpath = self._resolve_path(key, path)
            if fpath is None or not fpath.exists():
                continue
            attachments.append({
                'key': key,
                'data': {'key': key,
                         'title': title or fpath.name,
                         'linkMode': LINK_MODES.get(link_mode, 'unknown'),
                         'contentType': content_type,
                         'filename': fpath.name,
                         'path': str(fpath)}})
        return attachments

    def annotations(self, item_id):
        """ Get all annotations on the attachments of an item.

        :param item_id:     ID/key of the item (or of a standalone attachment)
        :returns:           List of :py:class:`zotero_cli.common.Annotation`,
                            in reading order
        """
        with self._connect() as conn:
            rows = conn.execute(ANNOTATIONS_QUERY,
                                {'key': item_id}).fetchall()
        return [Annotation(key=key,
                           type=ANNOTATION_TYPES.get(type_id, 'unknown'),
                           page=page, text=text, comment=comment,
                           color=color, attachment=title,
                           sort_index=sort_index)
                for (key, type_id, page, text, comment, color, title,
                     sort_index) in rows]

    def _resolve_path(self, key, path):
        if not path:
            return None
        if path.startswith('storage:'):
            return self.storage_dir / key / path[len('storage:'):]
        if path.startswith('attachments:'):
            if self.base_attachment_dir is None:
                self._logger.warning(
                    "Attachment %s is relative to the linked attachment base "
                    "directory, but it is unknown. Set `base_attachment_dir` "
                    "in the configuration.", key)
                return None
            return self.base_attachment_dir / path[len('attachments:'):]
        return Path(path)

    def get_attachment_path(self, attachment):
        return Path(attachment['data']['path'])

    # ---- Writing (via Web API) --------------------------------------------

    def check_writable(self):
        if self._zot is None:
            raise click.ClickException(
                "Writing notes requires a Zotero API key. Run `zotcli "
                "configure` or pass --api-key and --library-id.")

    def create_note(self, item_id, note_text):
        self.check_writable()
        super(LocalBackend, self).create_note(item_id, note_text)

    def save_note(self, note):
        """ Update an existing note through the Web API.

        The current server version of the note is fetched first, so that
        edits made in Zotero which have not reached the local database yet
        are not silently overwritten.
        """
        self.check_writable()
        remote = self._zot.item(note['key'])
        if remote['version'] > note['version']:
            self._logger.error(
                "Note %s was changed on the server since Zotero last synced. "
                "Sync Zotero and try again.", note['key'])
            self._write_backup(note['data']['note']['text'])
            return
        remote['data']['note'] = note['data']['note']
        super(LocalBackend, self).save_note(remote)

    def _write_backup(self, text):
        with open("note_backup.txt", "w", encoding='utf-8') as fp:
            fp.write(text)
        self._logger.warning(
            "You can find the note markup in 'note_backup.txt' in the "
            "current directory")
