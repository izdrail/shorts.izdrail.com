"""SQLite ETagged edits and independent recovery snapshots."""
import json
import time

from .model import Document, migrate, uid


class Conflict(ValueError):
    pass


class EditorStore:
    def __init__(self, db):
        self.db = db
        with db.conn() as c:
            c.executescript('''
            CREATE TABLE IF NOT EXISTS editor_projects(id TEXT PRIMARY KEY, title TEXT NOT NULL,
                revision INTEGER NOT NULL, body TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS editor_revisions(project_id TEXT NOT NULL, revision INTEGER NOT NULL,
                body TEXT NOT NULL, updated REAL NOT NULL, PRIMARY KEY(project_id, revision));
            CREATE TABLE IF NOT EXISTS editor_recovery(project_id TEXT NOT NULL, client TEXT NOT NULL,
                revision INTEGER NOT NULL, body TEXT NOT NULL, updated REAL NOT NULL, PRIMARY KEY(project_id, client));
            CREATE TABLE IF NOT EXISTS editor_voice_profiles(project_id TEXT PRIMARY KEY, settings TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS editor_media(id TEXT PRIMARY KEY, data TEXT NOT NULL, created REAL NOT NULL);
            ''')

    def list(self):
        with self.db.conn() as c:
            return [dict(r) for r in c.execute('SELECT id,title,revision,created,updated FROM editor_projects ORDER BY updated DESC LIMIT 500')]

    def new(self, doc: Document, *, source_id=None, voice_profile=None):
        pid = source_id or uid()
        now = time.time()
        with self.db.conn() as c:
            row = c.execute('INSERT INTO editor_projects VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING',
                            (pid, doc.title, 1, doc.model_dump_json(), now, now))
            if row.rowcount and voice_profile:
                c.execute('INSERT INTO editor_voice_profiles VALUES(?,?)', (pid,json.dumps(voice_profile)))
        return self.read(pid)

    def voice_profile(self, pid):
        with self.db.conn() as c:
            row = c.execute('SELECT settings FROM editor_voice_profiles WHERE project_id=?', (pid,)).fetchone()
        return json.loads(row[0]) if row else None

    def read(self, pid):
        with self.db.conn() as c:
            row = c.execute('SELECT id,title,revision,body,created,updated FROM editor_projects WHERE id=?', (pid,)).fetchone()
        if not row:
            raise KeyError(pid)
        return {**{k: row[k] for k in ('id', 'title', 'revision', 'updated')}, 'document': migrate(json.loads(row['body']))}

    def save(self, pid, revision, doc, client):
        now = time.time()
        with self.db.conn() as c:
            c.execute('BEGIN IMMEDIATE')
            old = c.execute('SELECT * FROM editor_projects WHERE id=?', (pid,)).fetchone()
            if not old:
                raise KeyError(pid)
            if old['revision'] != revision:
                raise Conflict('The saved project changed. Download this edit or restore it as a copy.')
            c.execute('INSERT INTO editor_revisions VALUES(?,?,?,?)', (pid, revision, old['body'], old['updated']))
            c.execute('UPDATE editor_projects SET title=?,revision=?,body=?,updated=? WHERE id=?',
                      (doc.title, revision+1, doc.model_dump_json(), now, pid))
            c.execute('DELETE FROM editor_recovery WHERE project_id=? AND client=?', (pid, client))
            c.execute('DELETE FROM editor_revisions WHERE project_id=? AND revision<?', (pid, revision-24))
        return self.read(pid)

    def autosave(self, pid, revision, doc, client):
        self.read(pid)
        with self.db.conn() as c:
            c.execute('INSERT OR REPLACE INTO editor_recovery VALUES(?,?,?,?,?)',
                      (pid, client, revision, doc.model_dump_json(), time.time()))
            c.execute('DELETE FROM editor_recovery WHERE project_id=? AND client NOT IN '
                      '(SELECT client FROM editor_recovery WHERE project_id=? ORDER BY updated DESC LIMIT 12)', (pid,pid))

    def snapshots(self, pid):
        self.read(pid)
        with self.db.conn() as c:
            rows = c.execute('SELECT client,revision,updated FROM editor_recovery WHERE project_id=? ORDER BY updated DESC', (pid,)).fetchall()
            revs = c.execute('SELECT revision,updated FROM editor_revisions WHERE project_id=? ORDER BY revision DESC', (pid,)).fetchall()
        return {'recovery': [dict(r) for r in rows], 'revisions': [dict(r) for r in revs]}

    def snapshot(self, pid, which, key):
        sql = {'recovery': 'SELECT body FROM editor_recovery WHERE project_id=? AND client=?',
               'revisions': 'SELECT body FROM editor_revisions WHERE project_id=? AND revision=?'}[which]
        with self.db.conn() as c:
            row = c.execute(sql, (pid, key)).fetchone()
        if not row:
            raise KeyError(key)
        return migrate(json.loads(row['body']))
