"""Private durable delivery state. Provider work is distinct from Teams delivery."""
from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import time
from .privacy import WITHHELD, contains_sensitive_material
from .formatting import display_name
from .resource_limits import RETENTION_MAINTENANCE_SECONDS, SENT_ID_CANDIDATES

STALE_REPLY_CONTEXT='Retained reply context changed; owner review required'


class StateError(Exception):
    pass


class InstanceLock:
    def __init__(self, path):
        self.path = Path(path)
        self.handle = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = self.path.open('a+b')
        try:
            self.handle.seek(0)
            if self.path.stat().st_size == 0:
                self.handle.write(b'0')
                self.handle.flush()
            self.handle.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, IOError):
            self.handle.close()
            self.handle = None
            raise StateError('Another Teams assistant is already running') from None
        return self

    def __exit__(self, *args):
        if self.handle is not None:
            self.handle.close()
            self.handle = None


class Store:
    def __init__(self, path, clock=time.time):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        first_use = (not self.path.exists() and not (self.path.parent/'status.json').exists()
                     and not any(Path(str(self.path)+suffix).exists() for suffix in ('-wal','-shm','-journal')))
        self.db = sqlite3.connect(self.path, timeout=10)
        self.db.row_factory = sqlite3.Row
        # Existing stores keep their page layout. Only an empty database can
        # enable incremental reclamation without a blocking full rewrite.
        empty = self.db.execute('PRAGMA page_count').fetchone()[0] == 0
        if empty:
            self.db.execute('PRAGMA auto_vacuum=INCREMENTAL')
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.execute('PRAGMA journal_size_limit=4194304')
        self._last_prune = None
        self._prune_retention = None
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS conversations(id TEXT PRIMARY KEY, cursor TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS messages(
                key TEXT PRIMARY KEY, conversation TEXT NOT NULL, source_id TEXT NOT NULL,
                destination TEXT NOT NULL, sender TEXT NOT NULL, question TEXT NOT NULL,
                created TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'queued',
                provider TEXT, reply TEXT, response_id TEXT, last_error TEXT,
                attempts INTEGER NOT NULL DEFAULT 0, next_attempt REAL NOT NULL DEFAULT 0,
                sending_at REAL, updated REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS messages_pending ON messages(state,next_attempt,created);
            CREATE INDEX IF NOT EXISTS messages_history ON messages(conversation,state,created);
            CREATE INDEX IF NOT EXISTS messages_response_identity ON messages(response_id,conversation,state);
            CREATE TABLE IF NOT EXISTS progress(
                message_key TEXT PRIMARY KEY, conversation TEXT NOT NULL,
                reply TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'prepared',
                response_id TEXT, sending_at REAL, next_attempt REAL NOT NULL DEFAULT 0,
                last_error TEXT, updated REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS progress_response_identity ON progress(response_id,conversation,state);
            CREATE TABLE IF NOT EXISTS native_lessons(
                message_key TEXT NOT NULL, ordinal INTEGER NOT NULL,
                conversation TEXT NOT NULL, sender TEXT NOT NULL,
                project TEXT NOT NULL, source_id TEXT NOT NULL,
                content TEXT NOT NULL, observed REAL NOT NULL,
                PRIMARY KEY(message_key,ordinal));
            CREATE INDEX IF NOT EXISTS native_lessons_scope
                ON native_lessons(conversation,sender,observed DESC,message_key DESC);
            CREATE INDEX IF NOT EXISTS native_lessons_recency
                ON native_lessons(observed DESC,message_key DESC);
            CREATE TABLE IF NOT EXISTS request_scopes(
                request_ref TEXT PRIMARY KEY, source_key TEXT NOT NULL UNIQUE,
                sender_ref TEXT NOT NULL, conversation_ref TEXT NOT NULL, profile_epoch TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS request_contexts(
                source_key TEXT PRIMARY KEY, parent_key TEXT, known INTEGER NOT NULL CHECK(known IN (0,1)));
            INSERT OR IGNORE INTO request_contexts SELECT key,NULL,0 FROM messages;
        ''')
        if first_use and empty:
            self.db.execute("INSERT INTO metadata VALUES ('execution_epoch',?)", (os.urandom(32).hex(),))
            self.db.execute("INSERT INTO metadata VALUES ('execution_origin','fresh')")
        # Additive upgrade preserves delivery tombstones and unknown-send holds.
        columns={row[1] for row in self.db.execute('PRAGMA table_info(messages)')}
        for column in ('sender_name','reply_route','native_learning_source','privacy_digest'):
            if column not in columns:
                self.db.execute('ALTER TABLE messages ADD COLUMN '+column+' TEXT')
        for column,default in (('action','reply'),('reaction','')):
            if column not in columns:
                self.db.execute("ALTER TABLE messages ADD COLUMN "+column+" TEXT NOT NULL DEFAULT '"+default+"'")
        self.db.commit()
        self._native_learning_schema = True
        if os.name != 'nt':
            os.chmod(self.path.parent, 0o700)
            os.chmod(self.path, 0o600)

    def close(self):
        self.db.close()

    def initialize_execution_state(self, action_dir):
        from .execution_state import bind_registration
        first_use = self.get_meta('execution_origin') == 'fresh' and self.get_meta('execution_binding') is None
        return bind_registration(self.path, action_dir, first_use=first_use)

    def bind(self, tenant, user, started):
        identity = hashlib.sha256((tenant + ':' + user).encode()).hexdigest()
        with self.db:
            old = self.get_meta('identity')
            if old and old != identity:
                raise StateError('This state belongs to another Teams identity; use a separate state directory')
            self.db.execute('INSERT OR IGNORE INTO metadata VALUES (?,?)', ('identity', identity))
            self.db.execute('INSERT OR IGNORE INTO metadata VALUES (?,?)', ('started', started))
        # Interrupted inference is safe to retry; an interrupted POST is not.
        with self.db:
            self.db.execute("UPDATE messages SET state='queued' WHERE state='generating'")
            self.db.execute("UPDATE messages SET state='uncertain' WHERE state='sending'")
            self.db.execute("UPDATE progress SET state='uncertain' WHERE state='sending'")

    def get_meta(self, key):
        row = self.db.execute('SELECT value FROM metadata WHERE key=?', (key,)).fetchone()
        return row['value'] if row else None

    def cursor(self, conversation, default=None):
        row = self.db.execute('SELECT cursor FROM conversations WHERE id=?', (conversation,)).fetchone()
        return row['cursor'] if row else (self.get_meta('started') if default is None else default)

    def monitoring_start(self, conversation, boundary=None):
        """Pin eligible first monitoring before content reads, apart from scan success."""
        name='monitoring-start:'+conversation
        if boundary is not None:
            with self.db:
                self.db.execute('INSERT OR IGNORE INTO metadata(key,value) VALUES (?,?)',(name,boundary))
        return self.get_meta(name)

    def source_guard(self, key, snapshots=None):
        """Retain bounded revision hashes, never image bytes or source contents."""
        name='source-guard:'+key
        if snapshots is None:
            raw=self.get_meta(name)
            if raw is None:return None
            try:
                value=json.loads(raw)
                if (not isinstance(value,list) or len(value)>4 or any(not isinstance(item,dict)
                        or set(item)!={'id','revision'} or not isinstance(item['id'],str)
                        or not isinstance(item['revision'],str) for item in value)):
                    raise ValueError('Invalid source revision')
                return value
            except (ValueError,TypeError):raise StateError('Source revision is unavailable') from None
        if not isinstance(snapshots,list) or len(snapshots)>4:raise StateError('Invalid source revisions')
        with self.db:
            self.db.execute('INSERT INTO metadata(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                (name,json.dumps(snapshots,sort_keys=True)))

    def _ingest_record(self, conversation, record):
        key=hashlib.sha256((conversation+'\0'+record['id']).encode()).hexdigest()
        destination=json.dumps(record['destination'],sort_keys=True)
        existing=self.get(key)
        if existing and existing['destination']!=destination:
            try:previous=json.loads(existing['destination'])
            except (TypeError,ValueError):raise StateError('Stored source destination is unavailable') from None
            current=record['destination']
            # Channel reply IDs are scoped to their parent thread. Keep every
            # legacy identity intact; only a distinct same-channel parent gets
            # a separate deterministic identity when its ID collides.
            if (isinstance(previous,dict) and previous.get('kind')==current.get('kind')=='channel'
                    and all(previous.get(name)==current.get(name) for name in ('team_id','channel_id'))
                    and all(isinstance(item.get('parent_id'),str) and item['parent_id'] for item in (previous,current))
                    and previous['parent_id']!=current['parent_id']):
                identity=['channel-thread',conversation,record['id'],current['parent_id']]
                key=hashlib.sha256(json.dumps(identity,separators=(',',':')).encode()).hexdigest()
        self.db.execute('''INSERT OR IGNORE INTO messages
            (key,conversation,source_id,destination,sender,question,created,updated,sender_name)
            VALUES (?,?,?,?,?,?,?,?,?)''',
            (key,conversation,record['id'],destination,record['sender'],record['question'],record['created'],
             self.clock(),display_name(record.get('sender_name'))))
        old=self.get(key)
        from .execution_state import remember_scope, ExecutionStateError
        try:remember_scope(self.db,key,old['sender'],old['conversation'])
        except ExecutionStateError:raise StateError('Trusted request scope is unavailable') from None
        if (old['state'] in ('queued','generating','prepared') and old['sender']==record['sender']
                and old['destination']==destination and old['created']==record['created']
                and old['response_id'] is None and old['sending_at'] is None
                and not self.db.execute("SELECT 1 FROM progress WHERE message_key=? AND state IN ('sending','uncertain')",(key,)).fetchone()):
            from .execution_state import remember_parent
            prior_context=self.db.execute('SELECT known FROM request_contexts WHERE source_key=?',(key,)).fetchone()
            known=record.get('parent_known',True)
            if prior_context is not None and prior_context[0]!=1:known=False
            try:remember_parent(self.db,key,record.get('parent_key'),known=known)
            except ExecutionStateError:
                self.db.execute("UPDATE messages SET state='rejected',last_error=?,updated=? WHERE key=?",
                                (STALE_REPLY_CONTEXT,self.clock(),key))
                return
        source_skip=old['state']=='ignored' and old['last_error'] in (
            'Original message changed or is unavailable','Original message changed; retained inference withheld',
            'Source changed before delivery','Reaction source changed','Source no longer mentions you','Source no longer addresses you')
        unanswered=old['state'] in ('queued','generating','prepared')
        guards=self.source_guard(key)
        previous=next((item['revision'] for item in guards or () if item['id']==record['id']),None)
        changed_revision=previous is not None and isinstance(record.get('source_revision'),str) and previous!=record['source_revision']
        if (not (source_skip or unanswered) or old['sender']!=record['sender']
                or old['destination']!=destination or old['created']!=record['created']
                or old['response_id'] is not None or old['sending_at'] is not None
                or source_skip and old['question']==record['question'] and not changed_revision and old['next_attempt']>self.clock()
                or self.db.execute("SELECT 1 FROM progress WHERE message_key=? AND state IN ('sending','uncertain')",(key,)).fetchone()
                or not source_skip and old['question']==record['question'] and not changed_revision):return
        parent_bound=any(item['id']!=record['id'] for item in guards or ())
        if parent_bound and (changed_revision or old['question']!=record['question']):
            # Intake precedes processing: never erase the proof that binds a
            # retained native result to its original reply context.
            self.db.execute("UPDATE messages SET state='rejected',last_error=?,updated=? WHERE key=?",
                            (STALE_REPLY_CONTEXT,self.clock(),key))
            return
        self.db.execute('''UPDATE messages SET question=?,state='queued',reply=NULL,action='reply',reaction='',
            next_attempt=0,last_error=NULL,updated=? WHERE key=?''',(record['question'],self.clock(),key))
        if not parent_bound:self.db.execute('DELETE FROM metadata WHERE key=?',('source-guard:'+key,))

    def ingest(self, conversation, cursor, records):
        """Persist every discovered eligible message before advancing a scan boundary."""
        with self.db:
            for record in records:
                self._ingest_record(conversation,record)
            self.db.execute('''INSERT INTO conversations VALUES (?,?)
                ON CONFLICT(id) DO UPDATE SET cursor=excluded.cursor''', (conversation,cursor))

    def ingest_event(self, conversation, records):
        """Persist notification messages without moving a complete-scan boundary."""
        with self.db:
            for record in records:
                self._ingest_record(conversation,record)

    def pending(self, limit=10):
        return [dict(r) for r in self.db.execute('''SELECT m.* FROM messages m
            WHERE m.state IN ('queued','prepared','uncertain') AND m.next_attempt<=?
            AND NOT EXISTS (SELECT 1 FROM messages older
                WHERE older.conversation=m.conversation
                AND older.state IN ('queued','generating','prepared','sending','uncertain')
                AND NOT (older.action='react' AND older.state='uncertain')
                AND (older.created<m.created OR (older.created=m.created AND older.key<m.key)))
            ORDER BY m.created,m.key LIMIT ?''', (self.clock(),limit))]

    def get(self,key):
        row=self.db.execute('SELECT * FROM messages WHERE key=?',(key,)).fetchone()
        return dict(row) if row else None

    def bind_request_parent(self,key,parent_key,*,known=True):
        from .execution_state import remember_parent,ExecutionStateError
        try:
            with self.db:remember_parent(self.db,key,parent_key,known=known)
        except ExecutionStateError:raise StateError('Trusted request dependency is unavailable') from None

    def record_execution_mode(self,key,read_only):
        if type(read_only) is not bool or self.get(key) is None:raise StateError('Invalid execution evidence')
        with self.db:
            self.db.execute('''INSERT INTO metadata VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value''',
                            ('execution-mode:'+key,'read_only' if read_only else 'native_allowed'))

    def request_parent(self,key,*,require_known=True):
        row=self.db.execute('SELECT parent_key,known FROM request_contexts WHERE source_key=?',(key,)).fetchone()
        if row is None or require_known and row['known']!=1:raise StateError('Trusted request dependency is unavailable')
        return row['parent_key']

    def sent_response(self,conversation,destination,identity):
        value=self.sent_response_record(conversation,destination,identity)
        return value['correlation'] if value else None

    def sent_response_record(self,conversation,destination,identity):
        """One positive text/progress receipt in this exact destination, never a reaction."""
        from .reply_followup import message_id
        if not isinstance(conversation,str) or not isinstance(destination,dict) or not message_id(identity):
            raise StateError('Invalid sent-response target')
        encoded=json.dumps(destination,sort_keys=True)
        rows=self.db.execute('''
            SELECT 'sent_final_reply' AS correlation,key AS source_key FROM messages
            WHERE response_id=? AND conversation=? AND destination=? AND state='sent' AND action='reply'
            UNION ALL SELECT 'sent_progress',m.key FROM progress p JOIN messages m ON p.message_key=m.key
            WHERE p.response_id=? AND p.conversation=? AND m.destination=? AND p.state='sent'
            LIMIT 2''',(identity,conversation,encoded,identity,conversation,encoded)).fetchall()
        return (dict(rows[0]) if len(rows)==1 else
                {'correlation':None,'source_key':None,'ambiguous':True} if rows else None)

    def sent_ids(self,conversation,destination=None,candidate_ids=None):
        if candidate_ids is not None:
            if (not isinstance(candidate_ids,(list,tuple,set,frozenset)) or len(candidate_ids)>SENT_ID_CANDIDATES
                    or any(not isinstance(value,str) or not value or len(value)>512 for value in candidate_ids)):
                raise StateError('Invalid sent-response candidates')
            candidates=tuple(dict.fromkeys(candidate_ids))
            if not candidates:return set()
            # Small chunks also work with SQLite builds using the historical
            # 999-variable limit. Result memory is bounded by the candidates,
            # never by a conversation's lifetime delivery identities.
            result=set()
            for start in range(0,len(candidates),200):
                chunk=candidates[start:start+200]
                placeholders=','.join('?' for _ in chunk)
                final='SELECT response_id FROM messages WHERE response_id IN ('+placeholders+") AND conversation=? AND state='sent'"
                progress=('SELECT p.response_id FROM progress p '+
                          ('JOIN messages m ON p.message_key=m.key ' if destination is not None else '')+
                          'WHERE p.response_id IN ('+placeholders+") AND p.conversation=? AND p.state='sent'")
                final_values=(*chunk,conversation)
                progress_values=(*chunk,conversation)
                if destination is not None:
                    encoded=json.dumps(destination,sort_keys=True)
                    final+=' AND destination=?';final_values+= (encoded,)
                    progress+=' AND m.destination=?';progress_values+= (encoded,)
                result.update(row[0] for row in self.db.execute(final+' UNION '+progress,final_values+progress_values) if row[0])
            return result
        if destination is not None:
            encoded=json.dumps(destination,sort_keys=True)
            return {r[0] for r in self.db.execute('''
                SELECT response_id FROM messages WHERE conversation=? AND destination=? AND state='sent'
                UNION SELECT p.response_id FROM progress p JOIN messages m ON p.message_key=m.key
                WHERE p.conversation=? AND m.destination=? AND p.state='sent' ''',
                (conversation,encoded,conversation,encoded)) if r[0]}
        return {r[0] for r in self.db.execute('''SELECT response_id FROM messages WHERE conversation=? AND state='sent'
            UNION SELECT response_id FROM progress WHERE conversation=? AND state='sent' ''',(conversation,conversation)) if r[0]}

    def progress_get(self,key):
        row=self.db.execute('SELECT * FROM progress WHERE message_key=?',(key,)).fetchone()
        return dict(row) if row else None

    def recent_progress(self,conversation,limit=3):
        if isinstance(limit,bool) or not isinstance(limit,int) or not 1<=limit<=10:
            raise StateError('Invalid acknowledgement history limit')
        return [row[0] for row in self.db.execute('''SELECT reply FROM progress
            WHERE conversation=? AND state='sent' AND reply<>''
            ORDER BY updated DESC,message_key DESC LIMIT ?''',(conversation,limit))]

    def progress_prepare(self,row,reply):
        if not isinstance(reply,str) or not reply.strip() or len(reply)>300:raise StateError('Invalid progress text')
        with self.db:
            self.db.execute('''INSERT OR IGNORE INTO progress(message_key,conversation,reply,updated)
                VALUES (?,?,?,?)''',(row['key'],row['conversation'],reply,self.clock()))
        return self.progress_get(row['key'])

    def progress_update(self,key,state,**values):
        if state not in ('prepared','sending','sent','uncertain','cancelled','rejected') or set(values)-{'response_id','sending_at','next_attempt','last_error','reply'}:
            raise StateError('Invalid progress update')
        if 'reply' in values and (not isinstance(values['reply'],str) or len(values['reply'])>300):
            raise StateError('Invalid progress text')
        values.update(state=state,updated=self.clock())
        with self.db:
            self.db.execute('UPDATE progress SET '+','.join(k+'=?' for k in values)+' WHERE message_key=?',(*values.values(),key))

    def update(self, key, state, **values):
        allowed = {'provider','reply','response_id','last_error','attempts','next_attempt','sending_at','question','reply_route','action','reaction','privacy_digest'}
        if set(values) - allowed:
            raise StateError('Invalid state update')
        if 'privacy_digest' in values and values['privacy_digest'] is not None and (
                not isinstance(values['privacy_digest'],str) or len(values['privacy_digest'])!=64
                or any(char not in '0123456789abcdef' for char in values['privacy_digest'])):
            raise StateError('Invalid reply privacy marker')
        if 'reply_route' in values and values['reply_route'] not in (None,'project','general','blocked'):
            raise StateError('Invalid reply route')
        if 'action' in values and values['action'] not in ('reply','react'):
            raise StateError('Invalid delivery action')
        if 'reaction' in values:
            from .conversation import REACTIONS
            if values['reaction'] not in ('',*REACTIONS):raise StateError('Invalid delivery reaction')
        values.update(state=state, updated=self.clock())
        assignments = ','.join(k+'=?' for k in values)
        with self.db:
            self.db.execute('UPDATE messages SET '+assignments+' WHERE key=?', (*values.values(),key))

    def history(self, conversation, sender=None, turns=6, exclude_key=None):
        if isinstance(turns,bool) or not isinstance(turns,int) or not 1<=turns<=10:
            raise StateError('Invalid history depth')
        if not isinstance(sender,str) or not sender:
            return []
        rows = self.db.execute('''SELECT question,reply FROM messages
            WHERE conversation=? AND state='sent' AND reply IS NOT NULL AND question<>'' AND (? IS NULL OR sender=?)
            AND question<>? AND (? IS NULL OR key<>?)
            ORDER BY created DESC,key DESC LIMIT ?''', (conversation,sender,sender,WITHHELD,exclude_key,exclude_key,turns)).fetchall()
        result = []
        for row in reversed(rows):
            if contains_sensitive_material(row['question']) or contains_sensitive_material(row['reply']):
                continue
            result.extend([{'role':'user','content':row['question'][:4000]},
                           {'role':'assistant','content':row['reply'][:4000]}])
        return result

    def counts(self):
        return dict(self.db.execute('SELECT state,count(*) FROM messages GROUP BY state').fetchall())

    def _learning_cutoff(self):
        try:
            value = float(self.get_meta('learning_cutoff') or 0)
            return max(0,value) if math.isfinite(value) else self.clock()
        except (ValueError, TypeError):
            # Corrupted private metadata must not revive forgotten context.
            return self.clock()

    def _has_native_learning(self):
        """Desktop's read-only Store views may precede the additive worker upgrade."""
        if getattr(self, '_native_learning_schema', False):
            return True
        if not self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_lessons'").fetchone():
            return False
        return any(row[1] == 'native_learning_source' for row in self.db.execute('PRAGMA table_info(messages)'))

    def learned_context(self, conversation, sender, question, exclude_key=None, exclude_history=()):
        from .learning import MAX_CANDIDATES, select_context
        if not isinstance(conversation, str) or not conversation or not isinstance(sender, str) or not sender:
            return []
        if not isinstance(exclude_history, (list, tuple)) or len(exclude_history) > 20:
            raise StateError('Invalid recent conversation context')
        rows = self.db.execute('''SELECT substr(question,1,8001) AS question,substr(created,1,48) AS created,state,reply_route FROM messages
            WHERE conversation=? AND sender=? AND state='sent' AND question<>''
            AND (? IS NULL OR key<>?) ORDER BY created DESC,key DESC LIMIT ?''',
            (conversation,sender,exclude_key,exclude_key,MAX_CANDIDATES)).fetchall()
        return select_context([dict(row) for row in rows],question,self.clock(),
                              cutoff=self._learning_cutoff(),exclude_history=exclude_history)

    def remember_native_lessons(self, message_key, lessons, project='', source_id=''):
        """The coordinator learns only after this identity's real reply was sent."""
        from .learning import (MAX_NOTES, MAX_AGE_DAYS, MAX_NATIVE_PER_SCOPE, MAX_NATIVE_TOTAL,
                               created_epoch, native_note_text, native_project_label, native_source_id)
        if (not isinstance(message_key, str) or not message_key or len(message_key) > 128
                or not isinstance(lessons, (tuple, list))):
            raise StateError('Invalid delivered native learning context')
        if len(lessons) > MAX_NOTES or any(not isinstance(note, (str, dict)) for note in lessons):
            raise StateError('Native learning exceeds its bounded note format')
        if any(isinstance(note, dict) and (set(note) != {'content', 'project'}
                or not isinstance(note['content'], str) or not isinstance(note['project'], str)) for note in lessons):
            raise StateError('Native learning has invalid project metadata')
        try:
            project, source_id = native_project_label(project), native_source_id(source_id)
        except ValueError:
            raise StateError('Invalid delivered native learning provenance') from None
        now, cutoff = self.clock(), self._learning_cutoff()
        if not isinstance(now, (int, float)) or isinstance(now, bool) or not math.isfinite(now):
            raise StateError('Invalid learning calendar')
        with self.db:
            row = self.db.execute('SELECT * FROM messages WHERE key=?', (message_key,)).fetchone()
            if (row is None or row['state'] != 'sent' or not row['response_id']
                    or row['provider'] not in ('codex', 'claude') or row['action'] != 'reply'
                    or row['reply_route'] == 'blocked' or not row['question']
                    or row['question'] == WITHHELD or not row['reply']
                    or contains_sensitive_material(row['question']) or contains_sensitive_material(row['reply'])
                    or row['native_learning_source'] is not None):
                return 0
            created = created_epoch(row['created'])
            observed = row['updated']
            if (created is None or not now - MAX_AGE_DAYS * 86400 <= created <= now
                    or created <= cutoff or not isinstance(observed, (int, float))
                    or not math.isfinite(observed) or not created <= observed <= now):
                return 0
            clean, seen = [], set()
            for value in lessons:
                if isinstance(value, dict):
                    try:
                        label = native_project_label(value['project'] or project)
                    except ValueError:
                        continue
                    value = value['content']
                else:
                    label = project
                text = native_note_text(value)
                identity = (label.casefold(), text.casefold())
                if text and identity not in seen:
                    clean.append((text, label))
                    seen.add(identity)
            self.db.execute('UPDATE messages SET native_learning_source=? WHERE key=?', (source_id, message_key))
            self.db.executemany('''INSERT INTO native_lessons
                (message_key,ordinal,conversation,sender,project,source_id,content,observed)
                VALUES (?,?,?,?,?,?,?,?)''', ((message_key, index, row['conversation'], row['sender'],
                    label, source_id, text, observed) for index, (text, label) in enumerate(clean)))
            self.db.execute('DELETE FROM native_lessons WHERE observed<? OR observed<=?',
                            (now - MAX_AGE_DAYS * 86400, cutoff))
            self.db.execute('''DELETE FROM native_lessons WHERE conversation=? AND sender=?
                AND rowid NOT IN (SELECT rowid FROM native_lessons WHERE conversation=? AND sender=?
                    ORDER BY observed DESC,rowid DESC LIMIT ?)''',
                (row['conversation'],row['sender'],row['conversation'],row['sender'],MAX_NATIVE_PER_SCOPE))
            self.db.execute('''DELETE FROM native_lessons WHERE rowid NOT IN
                (SELECT rowid FROM native_lessons ORDER BY observed DESC,rowid DESC LIMIT ?)''',
                (MAX_NATIVE_TOTAL,))
        return len(clean)

    def native_project_context(self, conversation, sender, question, exclude_key=None):
        """Private same-sender/chat observations, never current result evidence."""
        from .learning import MAX_CANDIDATES, select_native_context
        if not isinstance(conversation, str) or not conversation or not isinstance(sender, str) or not sender:
            return []
        if not self._has_native_learning():
            return []
        rows = self.db.execute('''SELECT n.content,n.project,n.source_id,n.observed FROM native_lessons n
            JOIN messages m ON m.key=n.message_key
            WHERE n.conversation=? AND n.sender=? AND m.state='sent' AND m.response_id IS NOT NULL
            AND m.question<>'' AND m.question<>? AND m.reply_route IS NOT 'blocked'
            AND m.provider IN ('codex','claude') AND m.action='reply' AND m.native_learning_source=n.source_id
            AND (? IS NULL OR n.message_key<>?)
            ORDER BY n.observed DESC,n.rowid DESC LIMIT ?''',
            (conversation,sender,WITHHELD,exclude_key,exclude_key,MAX_CANDIDATES)).fetchall()
        return select_native_context([dict(row) for row in rows],question,self.clock(),cutoff=self._learning_cutoff())

    def learning_review(self, limit=80):
        from .learning import MAX_CANDIDATES, eligible_note, select_native_context
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise StateError('Invalid learning review limit')
        rows = self.db.execute('''SELECT substr(question,1,8001) AS question,substr(created,1,48) AS created,state,reply_route,
            substr(sender_name,1,120) AS sender_name,conversation,sender
            FROM messages WHERE state='sent' AND question<>''
            ORDER BY created DESC,key DESC LIMIT ?''',(MAX_CANDIDATES,)).fetchall()
        now, cutoff = self.clock(), self._learning_cutoff()
        result = []
        for row in rows:
            text = eligible_note(dict(row), now, cutoff)
            if text:
                result.append({'content':text, 'created':row['created'],
                    'sender_name':display_name(row['sender_name']),
                    'scope':hashlib.sha256((row['conversation']+'\0'+row['sender']).encode()).hexdigest()[:12]})
        native = self.db.execute('''SELECT n.content,n.project,n.source_id,n.observed,
            n.conversation,n.sender,substr(m.sender_name,1,120) AS sender_name
            FROM native_lessons n JOIN messages m ON m.key=n.message_key
            WHERE m.state='sent' AND m.response_id IS NOT NULL AND m.question<>'' AND m.question<>?
                AND m.reply_route IS NOT 'blocked' AND m.provider IN ('codex','claude') AND m.action='reply'
                AND m.native_learning_source=n.source_id
            ORDER BY n.observed DESC,n.rowid DESC LIMIT ?''', (WITHHELD,MAX_CANDIDATES)).fetchall() if self._has_native_learning() else []
        for row in native:
            # Review is not a topic search. Reuse the same validation with the
            # actual note text so every retained safe note remains reviewable.
            contexts = select_native_context([dict(row)],row['content'],now,cutoff=cutoff)
            if not contexts:
                continue
            item = contexts[0]
            result.append({**item, 'content':'Project lesson (recheck before use): '+item['content'],
                'created':item['observed_at'], 'sender_name':display_name(row['sender_name']),
                'scope':hashlib.sha256((row['conversation']+'\0'+row['sender']).encode()).hexdigest()[:12]})
        return sorted(result, key=lambda row: row['created'], reverse=True)[:limit]

    def forget_learning(self):
        """Forget recall context without deleting history or delivery tombstones."""
        with self.db:
            self.db.execute('''INSERT INTO metadata(key,value) VALUES ('learning_cutoff',?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value''',(str(self.clock()),))
            if self._has_native_learning():
                self.db.execute('DELETE FROM native_lessons')

    def prune(self, retention_days=14):
        # Pending/uncertain work is retained until resolved; never erase delivery uncertainty.
        if (isinstance(retention_days,bool) or not isinstance(retention_days,(int,float))
                or not math.isfinite(retention_days) or retention_days<0):
            raise StateError('Invalid history retention')
        now=self.clock()
        if (self._last_prune is not None and self._prune_retention==retention_days
                and 0<=now-self._last_prune<RETENTION_MAINTENANCE_SECONDS):return
        cutoff=now-retention_days*86400
        with self.db:
            # Keep compact deduplication tombstones even after conversational content expires.
            self.db.execute("UPDATE messages SET question='',reply=NULL WHERE state IN ('sent','ignored','rejected') AND updated<? AND (question<>'' OR reply IS NOT NULL)",(cutoff,))
            self.db.execute("UPDATE progress SET reply='' WHERE state IN ('sent','cancelled','rejected') AND updated<? AND reply<>''",(cutoff,))
            self.db.execute("DELETE FROM metadata WHERE key IN (SELECT 'source-guard:'||key FROM messages WHERE question='' AND state IN ('sent','ignored','rejected'))")
            self.db.execute("DELETE FROM metadata WHERE key IN (SELECT 'execution-mode:'||key FROM messages WHERE question='' AND state IN ('sent','ignored','rejected'))")
            self.db.execute('''DELETE FROM native_lessons WHERE observed<? OR observed<=?
                OR NOT EXISTS (SELECT 1 FROM messages m WHERE m.key=native_lessons.message_key
                    AND m.state='sent' AND m.question<>'')''',
                (max(cutoff,now-30*86400),self._learning_cutoff()))
        if self.db.execute('PRAGMA auto_vacuum').fetchone()[0]==2:
            # At most 256 free pages per maintenance pass; no full VACUUM or
            # legacy schema rewrite can block a normal reply cycle.
            self.db.execute('PRAGMA incremental_vacuum(256)').fetchall()
        self.db.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchall()
        self._last_prune,self._prune_retention=now,retention_days
