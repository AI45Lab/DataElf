"""One transactional index, immutable content, and role-scoped opaque references."""
from contextlib import contextmanager
from io import BytesIO
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import time
import uuid
from .errors import ArchiveError
from .identity import ARCHIVE_APPLICATION_ID, ARCHIVE_DIR_NAME, archive_root_usable
from .offload import return_facts
from .index import BLOCK_BYTES, SCHEMA, ContentIndex, corrupt, page_bytes


def encode(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()


class ArchiveStore:
    def __init__(self, workspace, role, *, journal_mode=None, graph_root=None):
        if journal_mode not in (None, 'delete', 'wal'):
            raise ValueError('context sqlite_journal_mode must be delete, wal or null')
        self.workspace=Path(workspace).resolve();self.role=role
        self.root=self.workspace/ARCHIVE_DIR_NAME
        self.graph_root=Path(graph_root).resolve() if graph_root else self.workspace/'ontology'/'graphs'
        if self.root.is_symlink():
            raise ArchiveError("CONTEXT_PATH_CONFLICT", "archive directory cannot be a symlink")
        self.root.mkdir(exist_ok=True, mode=0o700)

        def check_identity():
            if not archive_root_usable(self.workspace):
                raise ArchiveError("CONTEXT_PATH_CONFLICT",
                                   f"private archive path is unusable: {self.root}")

        check_identity()
        objects = self.root / "objects"
        index = self.root / "index.sqlite"
        lock_path = self.root / ".initialize.lock"
        if objects.is_symlink() or (objects.exists() and not objects.is_dir()):
            raise ArchiveError("CONTEXT_PATH_CONFLICT", "archive objects must be a directory")
        if index.is_symlink() or lock_path.is_symlink():
            raise ValueError("archive index and initialization lock cannot be symlinks")
        fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        with os.fdopen(fd, "wb") as lock:
            if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
                raise ValueError("archive initialization lock must be a regular file")
            fcntl.flock(lock,fcntl.LOCK_EX)
            check_identity()
            for entry in ("index.sqlite", "index.sqlite-journal", "index.sqlite-wal", "index.sqlite-shm", "objects"):
                if (self.root / entry).is_symlink():
                    raise ValueError("archive storage entries cannot be symlinks")
            objects.mkdir(exist_ok=True, mode=0o700)
            existing = index.exists() and index.stat().st_size > 0
            self.db=sqlite3.connect(index,timeout=30)
            try:
                self.db.row_factory=sqlite3.Row
                if not existing:
                    # The role preflight inspects only the main file. Make DECX
                    # durable before switching to WAL, even while this connection stays open.
                    self.db.execute('PRAGMA journal_mode=delete')
                    self.db.execute('PRAGMA synchronous=FULL')
                    self.db.execute(f'PRAGMA application_id={ARCHIVE_APPLICATION_ID}')
                elif self.db.execute('PRAGMA application_id').fetchone()[0] != ARCHIVE_APPLICATION_ID:
                    raise ArchiveError("CONTEXT_PATH_CONFLICT", "archive database identity mismatch")
                current=self.db.execute('PRAGMA journal_mode').fetchone()[0].lower()
                selected=journal_mode or (current if existing else 'delete')
                if existing and selected!=current:
                    raise ValueError(f'CONTEXT_STORAGE_MODE_CONFLICT: existing index uses {current}, requested {selected}; '
                                     'no live conversion; preserve the existing mode or use a new workspace')
                if selected not in ('delete','wal'):
                    raise ValueError('CONTEXT_STORAGE_MODE_UNSUPPORTED: '+selected)
                actual=self.db.execute('PRAGMA journal_mode='+selected).fetchone()[0].lower()
                if actual!=selected:
                    raise RuntimeError(f'CONTEXT_STORAGE_MODE_UNAVAILABLE: requested {selected}, SQLite returned {actual}')
                # Never disable durability to work around a shared-filesystem failure.
                self.db.execute('PRAGMA synchronous=FULL')
                self.storage={'requested_journal_mode':journal_mode,'effective_journal_mode':actual,
                              'selection':'existing_index' if existing and journal_mode is None else 'explicit' if journal_mode else 'new_index_default',
                              'synchronous':'full'}
                self.db.executescript("""BEGIN;
              CREATE TABLE IF NOT EXISTS events(
              seq INTEGER PRIMARY KEY AUTOINCREMENT,ref TEXT UNIQUE,hash TEXT,kind TEXT,role TEXT,visibility TEXT,
              session TEXT,call_id TEXT,tool TEXT,artifact TEXT,created REAL,size INTEGER,metadata TEXT);
              CREATE TABLE IF NOT EXISTS artifacts(id TEXT,role TEXT,ref TEXT,previous TEXT,state TEXT,binding TEXT,
              PRIMARY KEY(id,role));
              CREATE INDEX IF NOT EXISTS event_call ON events(role,session,call_id,tool,kind);
              CREATE TABLE IF NOT EXISTS metrics(seq INTEGER PRIMARY KEY,created REAL,role TEXT,event TEXT,data TEXT);""" + SCHEMA + "COMMIT;")

            except BaseException:
                self.db.close()
                raise


    def _sync_objects(self):
        # A published ref must survive process restart, including the rename entry.
        fd=os.open(self.root/'objects',os.O_RDONLY|getattr(os,'O_DIRECTORY',0))
        try:os.fsync(fd)
        finally:os.close(fd)

    def save(self,value,*,kind='tool_result',session='',call_id='',tool='',artifact='',visibility='private',metadata=None,raw=False):
        if kind not in ('tool_result','tool_input','assistant_text','artifact_snapshot'):raise ValueError('unknown content kind')
        if visibility not in ('private','review_evidence'):raise ValueError('invalid visibility')
        data=value if raw else encode(value)
        index = ContentIndex.scan(BytesIO(data))
        digest = index.digest
        path = self.root / 'objects' / digest
        if path.is_symlink():raise ValueError('object cannot be a symlink')
        if path.exists():
            self._verify_path(path, digest)
        else:
            temporary=path.with_name('.'+uuid.uuid4().hex)
            with temporary.open('xb') as handle:
                os.chmod(temporary,0o600);handle.write(data);handle.flush();os.fsync(handle.fileno())
            os.replace(temporary,path)
            self._sync_objects()
        ref='ctx_'+uuid.uuid4().hex
        meta={'fidelity':'original_bytes' if raw else 'canonical_json','nature':'model_narrative' if kind=='assistant_text' else 'computed_result',**(metadata or {})}
        with self.db:
            index.insert(self.db)
            self.db.execute('INSERT INTO events(ref,hash,kind,role,visibility,session,call_id,tool,artifact,created,size,metadata) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                (ref,digest,kind,self.role,visibility,session,call_id,tool,artifact,time.time(),len(data),json.dumps(meta)))
        return self.get(ref)

    def _published_artifact(self, path, expected_hash):
        """Only accept a file named in a revision reachable from this task's graph head."""
        if not self.graph_root.is_relative_to(self.workspace) or not path.is_relative_to(self.graph_root):
            return False
        parts = path.relative_to(self.graph_root).parts
        if len(parts) != 4 or parts[1] != "revisions":
            return False
        from dataelf.ontology.graph.service import GraphService
        from dataelf.ontology.graph.contracts import GraphRef
        graph_id, _, revision, filename = parts
        service = GraphService(self.graph_root, self.workspace)
        cursor = service.store.head(graph_id)
        seen = set()
        while cursor and cursor not in seen:
            seen.add(cursor)
            ref = GraphRef(graph_id=graph_id, revision_id=cursor)
            bundle = service.store.path(ref)
            manifest = json.loads((bundle / "manifest.json").read_text())
            if (manifest.get("graph_id") != graph_id or manifest.get("revision_id") != cursor
                    or manifest.get("status") != "completed"
                    or manifest.get("schemaVersion") != "dataelf.ontology.graph.manifest.v2"):
                return False
            if cursor == revision:
                if bundle / filename != path or manifest["artifacts"].get(filename) != expected_hash:
                    return False
                service.state(ref)  # GraphService verifies the complete immutable bundle.
                return True
            cursor = manifest.get("parent_revision")
        return False

    def register_existing(self,relative,expected_hash,*,session='',tool='',native_read=None,call_id='',original_complete=None):
        from dataelf.discovery.domain_services import evidence
        relative = str(relative)
        path = self.workspace / relative
        parts = Path(relative).parts
        if (not parts or Path(relative).is_absolute() or '..' in parts
                or any((self.workspace / Path(*parts[:i])).is_symlink() for i in range(1, len(parts)+1))):
            raise ArchiveError('CONTEXT_UNSAFE_PATH', 'unsafe resource')
        if path.is_relative_to(self.graph_root):
            trusted = self._published_artifact(path, expected_hash)
        else:
            trusted = any(row.get('response_file') == relative and row.get('response_hash') == expected_hash
                          for row in evidence(self.workspace).records())
        if not trusted:
            raise ArchiveError('CONTEXT_UNSAFE_PATH', 'resource is not bound to registered evidence or a published graph')
        with self._open(path) as source:
            index = ContentIndex.scan(source)
        if index.digest != expected_hash:
            raise corrupt()
        ref='ctx_'+uuid.uuid4().hex
        metadata={'fidelity':'original_bytes','nature':'original_source','completeness_version':2,'existing_path':relative,'native_read':native_read}
        if original_complete is False:
            metadata['original_complete'] = False
        with self.db:
            index.insert(self.db)
            self.db.execute('INSERT INTO events(ref,hash,kind,role,visibility,session,call_id,tool,artifact,created,size,metadata) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                (ref,expected_hash,'tool_result',self.role,'review_evidence',session,call_id,tool,'',time.time(),index.size,json.dumps(metadata)))
        return self.get(ref)

    def import_native(self, filename, *, session, call_id):
        """Persist Pi's completed file bytes once; never archive its truncated tail."""
        import re,stat
        path=Path(filename)
        if not path.is_absolute() or path.is_symlink():raise ArchiveError('CONTEXT_UNSAFE_PATH','untrusted native output path')
        if any(parent.is_symlink() for parent in path.parents):raise ArchiveError('CONTEXT_UNSAFE_PATH','native output symlink forbidden')
        persistent=path.parent==self.root/'objects' and bool(re.fullmatch('[0-9a-f]{64}',path.name))
        temporary=path.parent==self.workspace/'.pi-tmp' and bool(re.fullmatch(r'pi-bash-[0-9a-f]{16}\.log',path.name))
        if not (persistent or temporary):raise ArchiveError('CONTEXT_UNSAFE_PATH','not a recognized Pi output or immutable task object')
        if persistent:
            refs = self.db.execute("SELECT * FROM events WHERE hash=?", (path.name,))
            if not any(self.visible(row) for row in refs):
                raise ArchiveError('CONTEXT_PERMISSION_DENIED', 'no visible reference to this immutable task object')
        fd=os.open(path,os.O_RDONLY|os.O_NONBLOCK|os.O_NOFOLLOW)
        pending=None
        try:
            with os.fdopen(fd,'rb') as source:
                before=os.fstat(source.fileno())
                if not stat.S_ISREG(before.st_mode) or before.st_uid!=os.getuid() or before.st_nlink!=1:
                    raise ArchiveError('CONTEXT_UNSAFE_PATH','native file must be owned, regular and unlinked')
                if not persistent:
                    pending=self.root/'objects'/('.'+uuid.uuid4().hex)
                    target=pending.open('xb');os.chmod(pending,0o600)
                else:target=None
                try:
                    index = ContentIndex.scan(source, target)
                    if target:target.flush();os.fsync(target.fileno())
                finally:
                    if target:target.close()
                after=os.fstat(source.fileno())
                if (before.st_size,before.st_mtime_ns,before.st_ctime_ns)!=(after.st_size,after.st_mtime_ns,after.st_ctime_ns):
                    raise ArchiveError('CONTEXT_SOURCE_CHANGED','native output changed during persistence')
            content_hash=index.digest;dest=self.root/'objects'/content_hash
            if persistent and path.name!=content_hash:raise ArchiveError('CONTEXT_CONTENT_CORRUPT','immutable native file hash mismatch')
            if dest.is_symlink():raise ArchiveError('CONTEXT_UNSAFE_PATH','object symlink forbidden')
            if pending:
                if dest.exists():
                    self._verify_path(dest, content_hash)
                    pending.unlink()
                else:os.replace(pending,dest)
                pending=None
                self._sync_objects()
            ref='ctx_'+uuid.uuid4().hex
            meta={'fidelity':'original_bytes','representation':'native command output bytes','nature':'computed_result','original_complete':True,'native_source_path':str(path),'handling':'native_file_reuse' if persistent else 'native_file_persist'}
            with self.db:
                index.insert(self.db)
                self.db.execute('INSERT INTO events(ref,hash,kind,role,visibility,session,call_id,tool,artifact,created,size,metadata) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                    (ref,content_hash,'tool_result',self.role,'private',session,call_id,'bash','',time.time(),index.size,json.dumps(meta)))
            return self.get(ref)
        finally:
            if pending:pending.unlink(missing_ok=True)

    def visible(self,row):
        if row['role']==self.role:return True
        if not self.role.endswith('reviewer') or row['visibility']!='review_evidence':return False
        binding=json.loads(row['metadata']).get('review_binding')
        parts=self.role.split(':')
        return not binding or (len(parts)==4 and parts[2]==binding)

    def get(self,ref):
        row=self.db.execute('SELECT * FROM events WHERE ref=?',(ref,)).fetchone()
        if row is None:raise ArchiveError('CONTEXT_REF_NOT_FOUND','reference unavailable in this task')
        if not self.visible(row):raise ArchiveError('CONTEXT_PERMISSION_DENIED','reference unauthorized for this role/version')
        return dict(row)

    def _path(self, row):
        relative = json.loads(row['metadata']).get('existing_path')
        if relative:
            parts = Path(relative).parts
            if Path(relative).is_absolute() or '..' in parts:
                raise ArchiveError('CONTEXT_UNSAFE_PATH', 'unsafe resource')
            return self.workspace / relative
        return self.root / 'objects' / row['hash']

    @contextmanager
    def _open(self, path, expected_size=None):
        # Open each component relative to its verified directory descriptor so a
        # symlink swap after a path check cannot redirect a page to another file.
        parts = path.relative_to(self.workspace).parts
        if not parts or '..' in parts:
            raise ArchiveError('CONTEXT_UNSAFE_PATH', 'unsafe archive resource')
        dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        try:
            directory = os.open(self.workspace, dir_flags)
            try:
                for name in parts[:-1]:
                    child = os.open(name, dir_flags, dir_fd=directory)
                    os.close(directory)
                    directory = child
                fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            finally:
                os.close(directory)
        except OSError as error:
            raise ArchiveError('CONTEXT_CONTENT_UNAVAILABLE', 'saved content is unavailable') from error
        with os.fdopen(fd, 'rb') as source:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or (expected_size is not None and info.st_size != expected_size):
                raise corrupt()
            yield source

    def _verify_path(self, path, digest):
        with self._open(path) as source:
            actual = hashlib.file_digest(source, 'sha256').hexdigest()
        if actual != digest:
            raise corrupt()

    def verify(self, ref):
        row = self.get(ref)
        self._verify_path(self._path(row), row['hash'])

    def bytes(self, ref):
        """Explicit full-content API. Pagination and search never call this."""
        row = self.get(ref)
        with self._open(self._path(row), row['size']) as source:
            data = source.read()
        if hashlib.sha256(data).hexdigest() != row['hash']:
            raise corrupt()
        return row, data

    def _encoding_error(self, row):
        lookup = 'SELECT utf8_error_offset FROM object_index WHERE hash=?'
        key = (row['hash'],)
        index = self.db.execute(lookup, key).fetchone()
        if index is not None:
            return index[0]
        # An old index has event hashes but no blocks. Serialize the first scan
        # across bridge processes and publish all digests in one transaction.
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            index = self.db.execute(lookup, key).fetchone()
            if index is not None:
                return index[0]
            with self._open(self._path(row), row['size']) as source:
                scanned = ContentIndex.scan(source)
            if scanned.digest != row['hash']:
                raise corrupt()
            scanned.insert(self.db)
            return scanned.utf8_error

    def _matches(self, row, needle):
        # Exact UTF-8 substring matching also works across block boundaries.
        # Finish hashing even after a match, as an unexamined suffix may have changed.
        sha = hashlib.sha256()
        overlap = b''
        found = False
        with self._open(self._path(row), row['size']) as source:
            while chunk := source.read(BLOCK_BYTES):
                sha.update(chunk)
                if not found:
                    window = overlap + chunk
                    found = needle in window
                    overlap = window[-(len(needle)-1):] if len(needle) > 1 else b''
        if sha.hexdigest() != row['hash']:
            raise corrupt()
        return found

    def read(self,ref,cursor=None,max_bytes=4096,offset_bytes=None):
        if type(max_bytes)!=int or not 4<=max_bytes<=16000:raise ValueError('max_bytes must be 4..16000')
        if cursor is not None and offset_bytes is not None:
            raise ArchiveError('CONTEXT_INVALID_OFFSET','cursor and offset_bytes are mutually exclusive')
        if offset_bytes is not None and (type(offset_bytes)!=int or offset_bytes<0):
            raise ArchiveError('CONTEXT_INVALID_OFFSET','offset_bytes must be an integer >= 0 at a UTF-8 character boundary')
        row = self.get(ref)
        size = row['size']
        error_at = self._encoding_error(row)
        if error_at is not None:
            raise ArchiveError('CONTEXT_ENCODING_UNSUPPORTED', f'original bytes are not UTF-8 at byte {error_at}; hash preserved')
        offset = offset_bytes or 0
        if cursor is not None:
            prefix=f'{ref}:{row["hash"]}:'
            if not isinstance(cursor,str) or not cursor.startswith(prefix) or not cursor[len(prefix):].isdigit():raise ArchiveError('CONTEXT_INVALID_CURSOR','cursor does not match content version or byte offset; use a saved cursor unchanged or omit it and use offset_bytes')
            offset=int(cursor[len(prefix):])
        position_error='CONTEXT_INVALID_CURSOR' if cursor is not None else 'CONTEXT_INVALID_OFFSET'
        if not 0 <= offset <= size:
            raise ArchiveError(position_error, f'offset_bytes outside saved content; allowed range 0..{size}')
        with self._open(self._path(row), size) as source:
            chunk = page_bytes(self.db, source.fileno(), row['hash'], size, offset, min(size, offset + max_bytes))
        if chunk and chunk[0] & 0xC0 == 0x80:
            raise ArchiveError(position_error, 'offset_bytes splits a UTF-8 character; use the previous page end_bytes')
        try:
            text = chunk.decode('utf-8')
        except UnicodeDecodeError as error:
            # The full stream is verified UTF-8; only the last scalar can be partial.
            if error.reason != 'unexpected end of data':
                raise corrupt() from error
            chunk = chunk[:error.start]
            text = chunk.decode('utf-8')
        end = offset + len(chunk)
        next_cursor = f'{ref}:{row["hash"]}:{end}' if end < size else None
        meta=json.loads(row['metadata'])
        return {'ref':ref,'content_hash':row['hash'],**return_facts(meta),'nature':meta.get('nature'),'fidelity':meta.get('fidelity'),'native_read':meta.get('native_read'),'text':text,'representation':'UTF-8 text fragment, not a complete JSON value',
                'offset_bytes':offset,'end_bytes':end,'total_bytes':size,'eof':next_cursor is None,'next_cursor':next_cursor,
                'next_request':{'tool':'context_read','arguments':{'ref':ref,'offset_bytes':end,'max_bytes':max_bytes}} if next_cursor else None}

    def find(self,kind=None,tool=None,artifact=None,version=None,keyword=None,after=0,limit=20,after_seq=None):
        if after_seq is not None:
            if after:raise ArchiveError('CONTEXT_INVALID_SEQUENCE','use after_seq or legacy after, not both')
            after=after_seq
        if type(limit)!=int or not 1<=limit<=50 or type(after)!=int or after<0:raise ValueError('invalid page')
        last_seq=self.db.execute('SELECT COALESCE(MAX(seq),0) FROM events').fetchone()[0]
        if after>last_seq:raise ArchiveError('CONTEXT_INVALID_SEQUENCE','after_seq is an event sequence, not a timestamp; start with after_seq=0 and reuse next_request')
        clauses=['seq>?','(role=? OR (?=1 AND visibility="review_evidence"))'];values=[after,self.role,int(self.role.endswith('reviewer'))]
        for column,value in [('kind',kind),('tool',tool),('artifact',artifact),('hash',version)]:
            if value is not None:clauses.append(column+'=?');values.append(value)
        rows=self.db.execute('SELECT * FROM events WHERE '+' AND '.join(clauses)+' ORDER BY seq LIMIT 201',values).fetchall()
        found=[];last=after;unsupported=[]
        for row in rows[:200]:
            last=row['seq']
            if not self.visible(row):continue
            if keyword:
                if self._encoding_error(row) is not None:
                    unsupported.append(row['ref']);continue
                if not self._matches(row, keyword.encode('utf-8')):continue
            item={k:row[k] for k in ('ref','seq','hash','kind','tool','artifact','size')}
            item['created_at_unix_seconds']=row['created']
            meta=json.loads(row['metadata'])
            item['representation']=meta.get('representation','saved bytes')
            item['nature']=meta.get('nature')
            item['native_read']=meta.get('native_read')
            item.update(return_facts(meta))
            item['next_request']={'tool':'context_read','arguments':{'ref':row['ref'],'max_bytes':4096}}
            artifact_version=self.db.execute('SELECT * FROM artifacts WHERE id=? AND role=?',(row['artifact'],row['role'])).fetchone()
            if artifact_version:item.update(current=artifact_version['ref']==row['ref'],validation_state=artifact_version['state'] if artifact_version['ref']==row['ref'] else 'historical_snapshot',previous_reference=artifact_version['previous'] if artifact_version['ref']==row['ref'] else None)
            found.append(item)
            if len(found)==limit:break
        more=bool(rows) and (last<rows[-1]['seq'] or len(rows)>200)
        args={k:v for k,v in {'kind':kind,'tool':tool,'artifact':artifact,'version':version,'keyword':keyword,'limit':limit}.items() if v is not None}
        return {'items':found,'scan_limit':200,'sequence_unit':'monotonic task event sequence, not time',
                'time_unit':'Unix seconds','unsupported_encoding_refs':unsupported,
                'next_request':{'tool':'context_find','arguments':{**args,'after_seq':last}} if more else None}

    def metric(self,event,data):
        with self.db:self.db.execute('INSERT INTO metrics(created,role,event,data) VALUES(?,?,?,?)',(time.time(),self.role,event,json.dumps(data)))

    def close(self):self.db.close()
