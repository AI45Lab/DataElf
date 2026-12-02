"""Content-addressed integrity data for bounded reads across role subprocesses."""
import codecs
import hashlib
import os
from dataclasses import dataclass

from .errors import ArchiveError

BLOCK_BYTES = 64 * 1024
# Authenticate the intersecting leaves of a partial block. A 4 KiB text page
# can start just before a leaf boundary when the previous page ended on UTF-8.
LEAF_BYTES = 2 * 1024
DIGEST_BYTES = hashlib.sha256().digest_size

SCHEMA = """
CREATE TABLE IF NOT EXISTS object_index(
    hash TEXT PRIMARY KEY, utf8_valid INTEGER NOT NULL, utf8_error_offset INTEGER);
CREATE TABLE IF NOT EXISTS object_blocks(
    hash TEXT NOT NULL, block_idx INTEGER NOT NULL, block_hash BLOB NOT NULL, leaf_hashes BLOB NOT NULL,
    PRIMARY KEY(hash, block_idx)) WITHOUT ROWID;
"""


def corrupt():
    return ArchiveError('CONTEXT_CONTENT_CORRUPT', 'saved bytes do not match the archived content')


@dataclass
class ContentIndex:
    digest: str
    size: int
    utf8_error: int | None
    blocks: list[tuple[bytes, bytes]]

    @classmethod
    def scan(cls, source, target=None):
        """Consume fixed-size blocks once, optionally copying native output."""
        sha = hashlib.sha256()
        decoder = codecs.getincrementaldecoder('utf-8')('strict')
        error_at = None
        size = 0
        blocks = []
        while chunk := source.read(BLOCK_BYTES):
            sha.update(chunk)
            if target is not None:
                target.write(chunk)
            if error_at is None:
                start = size - len(decoder.getstate()[0])
                try:
                    decoder.decode(chunk)
                except UnicodeDecodeError as error:
                    error_at = start + error.start
            view = memoryview(chunk)
            leaves = b''.join(hashlib.sha256(view[i:i + LEAF_BYTES]).digest()
                              for i in range(0, len(view), LEAF_BYTES))
            blocks.append((hashlib.sha256(view).digest(), leaves))
            size += len(chunk)
        if error_at is None:
            start = size - len(decoder.getstate()[0])
            try:
                decoder.decode(b'', final=True)
            except UnicodeDecodeError as error:
                error_at = start + error.start
        return cls(sha.hexdigest(), size, error_at, blocks)

    def insert(self, db):
        # Header and all block digests are committed with the caller's event.
        cursor = db.execute('INSERT OR IGNORE INTO object_index VALUES(?,?,?)',
                            (self.digest, int(self.utf8_error is None), self.utf8_error))
        if cursor.rowcount:
            db.executemany('INSERT INTO object_blocks VALUES(?,?,?,?)',
                           ((self.digest, i, block, leaves) for i, (block, leaves) in enumerate(self.blocks)))


def page_bytes(db, fd, digest, size, begin, end):
    """Read and authenticate only the requested window and its edge leaves."""
    if begin == end:
        return b''
    first, last = begin // BLOCK_BYTES, (end - 1) // BLOCK_BYTES
    rows = db.execute('SELECT block_idx,block_hash,leaf_hashes FROM object_blocks '
                      'WHERE hash=? AND block_idx BETWEEN ? AND ? ORDER BY block_idx', (digest, first, last))
    page = bytearray()
    for index, block_hash, leaf_hashes in rows:
        start = index * BLOCK_BYTES
        block_end = min(size, start + BLOCK_BYTES)
        left = max(begin, start)
        right = min(end, block_end)
        base = left // LEAF_BYTES * LEAF_BYTES
        stop = min(block_end, (right + LEAF_BYTES - 1) // LEAF_BYTES * LEAF_BYTES)
        data = os.pread(fd, stop - base, base)
        if len(data) != stop - base:
            raise corrupt()
        if base == start and stop == block_end:
            if hashlib.sha256(data).digest() != block_hash:
                raise corrupt()
        else:
            for offset in range(0, len(data), LEAF_BYTES):
                pos = ((base + offset - start) // LEAF_BYTES) * DIGEST_BYTES
                if hashlib.sha256(data[offset:offset + LEAF_BYTES]).digest() != leaf_hashes[pos:pos + DIGEST_BYTES]:
                    raise corrupt()
        page.extend(data[left - base:right - base])
    if len(page) != end - begin:
        raise corrupt()
    return bytes(page)
