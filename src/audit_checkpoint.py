"""Transactional audit recovery. Databases contain private identifiers; never publish."""
from contextlib import contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3

FORMAT = 'audit-checkpoint-v1'


class ResumeError(ValueError):
    """Fail closed without disclosing source records."""


def packed(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'))


def digest(value):
    return hashlib.sha256(packed(value).encode()).hexdigest()


@contextmanager
def open_source(path):
    """On Windows deny write/delete sharing while the read handle is open."""
    if os.name == 'nt':
        import ctypes
        import msvcrt
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        create = kernel.CreateFileW
        create.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                           ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
        create.restype = ctypes.c_void_p
        handle = create(str(Path(path).resolve()), 0x80000000, 1, None, 3, 0x08000080, None)
        if handle == ctypes.c_void_p(-1).value:
            raise ResumeError('Cannot exclusively protect source from writes/deletion')
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        stream = io.open(fd, 'rb', buffering=65536)
    else:
        stream = Path(path).open('rb', buffering=65536)
    try:
        yield stream
    finally:
        stream.close()


def identity(stream, path):
    stat = os.fstat(stream.fileno())
    if not stat.st_ino:
        raise ResumeError('Stable source file identity unavailable')
    change = stat.st_ctime_ns
    if os.name == 'nt':
        import ctypes
        import msvcrt
        class BasicInfo(ctypes.Structure):
            _fields_ = [('creation', ctypes.c_int64), ('access', ctypes.c_int64),
                        ('write', ctypes.c_int64), ('change', ctypes.c_int64),
                        ('attributes', ctypes.c_uint32)]
        query = ctypes.WinDLL('kernel32', use_last_error=True).GetFileInformationByHandleEx
        query.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        query.restype = ctypes.c_int
        info = BasicInfo()
        if not query(msvcrt.get_osfhandle(stream.fileno()), 0, ctypes.byref(info), ctypes.sizeof(info)):
            raise ResumeError('Source change timestamp unavailable')
        change = info.change
    current = Path(path).stat()
    if (stat.st_dev, stat.st_ino) != (current.st_dev, current.st_ino):
        raise ResumeError('Source path replaced while open')
    return {'path': str(Path(path).resolve()), 'device': stat.st_dev, 'inode': stat.st_ino,
            'size': stat.st_size, 'mtime_ns': stat.st_mtime_ns, 'change_time': change}


class BatchStream:
    def __init__(self, stream):
        self.stream = stream
        self.reset()

    def reset(self):
        self.hash = hashlib.sha256()

    def readline(self, size):
        data = self.stream.readline(size)
        self.hash.update(data)
        return data

    def tell(self):
        return self.stream.tell()


class Checkpoint:
    def __init__(self, path, *, resume, source, schema_hash, code_hash, state):
        self.path = Path(path)
        self.config = {'format': FORMAT, 'source': source, 'schema_sha256': schema_hash,
                       'code_sha256': code_hash, 'encoding': 'utf-8', 'max_record_bytes': 65536}
        if resume:
            if not self.path.is_file():
                raise ResumeError('Checkpoint database does not exist')
            # Ownership probe ignores a possible hot journal; only fixed schema is inspected.
            # The writable connection then lets SQLite recover the owned database normally.
            probe = sqlite3.connect(self.path.resolve().as_uri()+'?mode=ro&immutable=1', uri=True)
            try:
                if not probe.execute("SELECT 1 FROM sqlite_master WHERE name='audit_state'").fetchone():
                    raise ResumeError('Legacy database has no atomic checkpoint; resume refused')
            finally:
                probe.close()
        else:
            with self.path.open('xb'):
                pass  # Exclusive creation: never overwrite any existing database.
        self.db = sqlite3.connect(self.path.resolve().as_uri()+'?mode=rw', uri=True, timeout=5)
        try:
            self.db.execute('PRAGMA journal_mode=DELETE')
            self.db.execute('PRAGMA synchronous=FULL')
            self.db.execute('PRAGMA cache_size=-8192')
            self.db.execute('PRAGMA temp_store=FILE')
            if not resume:
                with self.db:
                    self.db.execute('CREATE TABLE obs(source_line INTEGER PRIMARY KEY,k TEXT,m INT,o INT,fp INT,age INT,z TEXT,zm INT,hs TEXT,mask INT,bad INT,ds TEXT,sig BLOB)')
                    self.db.execute('CREATE TABLE loan_month(k TEXT,m INT,n INT,PRIMARY KEY(k,m)) WITHOUT ROWID')
                    self.db.execute('CREATE TABLE batches(first_row INT,last_row INT,start_offset INT,end_offset INT,nobs INT,raw_sha TEXT)')
                    self.db.execute('CREATE TABLE audit_state(id INTEGER PRIMARY KEY CHECK(id=1),payload TEXT NOT NULL,sha TEXT NOT NULL)')
                    initial = {'config': self.config, 'next_position': 0, 'consumed_position': 0,
                               'last_row': 0, 'observation_rows': 0, 'status': 'ready', 'state': state}
                    self.db.execute('INSERT INTO audit_state VALUES(1,?,?)', (packed(initial), digest(initial)))
            self.payload, self.token = self.read()
            if self.payload['config'] != self.config:
                raise ResumeError('Source identity, schema, code or parser configuration changed')
            if self.payload['status'] == 'blocked_terminal':
                raise ResumeError('Oversized partial record has no safe resume position')
            self.validate()
        except BaseException:
            self.db.close()
            raise

    def read(self):
        row = self.db.execute('SELECT payload,sha FROM audit_state WHERE id=1').fetchone()
        if row is None:
            raise ResumeError('Missing checkpoint state')
        payload = json.loads(row[0])
        if digest(payload) != row[1]:
            raise ResumeError('Checkpoint checksum mismatch')
        return payload, row[1]

    def validate(self):
        p = self.payload
        c = p['state']['counts']
        n, high = self.db.execute('SELECT count(*),coalesce(max(source_line),0) FROM obs').fetchone()
        mapped = c.get('mapped_records', 0)
        if (self.db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]
                or n != p['observation_rows'] or high > p['last_row']
                or mapped-c.get('records_without_valid_identifier',0) != n
                or c.get('total_records',0) != p['last_row']
                or c.get('content_bytes_read',0) != p['consumed_position']
                or c.get('accepted_records',0)+c.get('rejected_records',0) != p['last_row']
                or sum(p['state']['widths'].values()) != p['last_row']
                or any(sum(v.values()) != mapped for v in p['state']['fields'].values())):
            raise ResumeError('Checkpoint/data/counter consistency failure')
        duplicate = self.db.execute('SELECT coalesce(sum(n-1),0),coalesce(sum(n>1),0) FROM loan_month').fetchone()
        if tuple(duplicate) != (c.get('duplicate_excess_records',0),c.get('duplicate_loan_month_groups',0)):
            raise ResumeError('Duplicate counters inconsistent')
        expected_row, expected_offset, obs = 0, 0, 0
        for first, last, start, end, nobs, _ in self.db.execute('SELECT * FROM batches ORDER BY first_row'):
            if first != expected_row+1 or start != expected_offset or last < first or end <= start:
                raise ResumeError('Checkpoint batch sequence is inconsistent')
            actual = self.db.execute('SELECT count(*) FROM obs WHERE source_line BETWEEN ? AND ?', (first,last)).fetchone()[0]
            if actual != nobs:
                raise ResumeError('Checkpoint batch data count differs')
            expected_row, expected_offset, obs = last, end, obs+nobs
        if (expected_row, expected_offset, obs) != (p['last_row'],p['consumed_position'],n):
            raise ResumeError('Checkpoint positions do not match committed batches')
        if p['next_position'] != p['consumed_position'] or not 0 <= expected_offset <= self.config['source']['size']:
            raise ResumeError('No consistent safe next position')

    def verify_prefix(self, stream):
        """Rehash committed bytes before resuming; no parsing or counter changes."""
        stream.seek(0)
        for first,last,start,end,_,wanted in self.db.execute('SELECT * FROM batches ORDER BY first_row'):
            remaining, lines, final_byte = end-start, 0, b''
            sha = hashlib.sha256()
            while remaining:
                data = stream.read(min(1024*1024, remaining))
                if not data:
                    raise ResumeError('Source prefix truncated')
                sha.update(data)
                lines += data.count(b'\n')
                final_byte = data[-1:]
                remaining -= len(data)
            if final_byte != b'\n':
                if end != self.config['source']['size']:
                    raise ResumeError('Checkpoint is not at a physical record boundary')
                lines += 1
            if sha.hexdigest() != wanted or lines != last-first+1:
                raise ResumeError('Source prefix hash or record boundaries changed')
        if stream.tell() != self.payload['next_position']:
            raise ResumeError('Source seek position mismatch')

    def commit(self, rows, state, position, raw_sha, status, failpoint=None):
        c = state['counts']
        last = c.get('total_records',0)
        self.db.execute('BEGIN IMMEDIATE')
        try:
            _, current = self.read()
            if current != self.token:
                raise ResumeError('Concurrent writer advanced checkpoint; reload required')
            for row in rows:
                if row[2] is not None:
                    count = self.db.execute('INSERT INTO loan_month VALUES(?,?,1) ON CONFLICT(k,m) DO UPDATE SET n=n+1 RETURNING n', (row[1],row[2])).fetchone()[0]
                    c['duplicate_excess_records'] += count > 1
                    c['duplicate_loan_month_groups'] += count == 2
            self.db.executemany('INSERT INTO obs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)', rows)
            if last > self.payload['last_row']:
                self.db.execute('INSERT INTO batches VALUES(?,?,?,?,?,?)',
                                (self.payload['last_row']+1,last,self.payload['consumed_position'],position,len(rows),raw_sha))
            p = {'config': self.config, 'last_row': last, 'consumed_position': position,
                 'next_position': None if status == 'blocked_terminal' else position,
                 'observation_rows': self.payload['observation_rows']+len(rows),
                 'status': status, 'state': state}
            token = digest(p)
            self.db.execute('UPDATE audit_state SET payload=?,sha=? WHERE id=1', (packed(p),token))
            if failpoint:
                failpoint('before_commit',last,self.db)
            self.db.commit()
            # Decode to avoid retaining the caller's mutating counters in committed state.
            self.payload, self.token = json.loads(packed(p)), token
            if failpoint:
                failpoint('after_commit',last,self.db)
        except BaseException:
            self.db.rollback()
            raise

    def close(self):
        self.db.close()
