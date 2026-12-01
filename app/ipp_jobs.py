# SPDX-License-Identifier: GPL-3.0-or-later
# Windows ARM64 adaptation, modified 2026-12-01.
"""Durable IPP job IDs and outcomes. Print documents live in the spool directory."""
from contextlib import closing, contextmanager
import logging
import sqlite3
import time
import uuid
from spool import ROOT
import ipp_codec as p
import spool

DATABASE = ROOT / 'ipp-jobs.sqlite3'
MAX_UNFINISHED_JOBS = 100
TERMINAL = (7, 8, 9)
log = logging.getLogger('canon')


@contextmanager
def database(*, write=False):
    with closing(sqlite3.connect(DATABASE, timeout=10)) as db:
        db.row_factory = sqlite3.Row
        with db:
            if write:
                db.execute('BEGIN IMMEDIATE')
            yield db


def _expire_incoming(db):
    cutoff = int(time.time()) - 120
    stale = 'state=3 AND submitted=0 AND created < ?'
    if not db.execute('SELECT 1 FROM jobs WHERE ' + stale + ' LIMIT 1', (cutoff,)).fetchone():
        return
    if not db.in_transaction:
        db.execute('BEGIN IMMEDIATE')
    for row in db.execute('SELECT key FROM jobs WHERE ' + stale, (cutoff,)).fetchall():
        key = row['key']
        # A previous process may have crashed after renaming the flushed
        # document and before committing submitted=1. Its age does not matter.
        if not any((spool.JOBS / f'{key}.{suffix}').exists() for suffix in ('part', 'pending.pdf', 'pending.pwg')):
            db.execute("UPDATE jobs SET state=8, message='Document did not arrive' WHERE key=?", (key,))


def initialize():
    with database(write=True) as db:
        db.execute('''CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT UNIQUE NOT NULL,
            name TEXT NOT NULL, state INTEGER NOT NULL DEFAULT 3,
            submitted INTEGER NOT NULL DEFAULT 0, message TEXT NOT NULL DEFAULT '',
            pages INTEGER NOT NULL DEFAULT 0, created INTEGER NOT NULL)''')
        _expire_incoming(db)


def new(name):
    key = f'{time.time_ns():020d}-{uuid.uuid4().hex[:8]}'
    with database(write=True) as db:
        _expire_incoming(db)
        count = db.execute('SELECT COUNT(*) FROM jobs WHERE state IN (3,4,5)').fetchone()[0]
        if count >= MAX_UNFINISHED_JOBS:
            raise p.IppError(0x0507, 'The local print queue is full. Complete or cancel waiting jobs.')
        old = db.execute('SELECT key FROM jobs WHERE state IN (7,8,9) AND id < '
                         '(SELECT COALESCE(MAX(id),0)-100 FROM jobs)').fetchall()
        if old:
            # Keep the terminal record until Windows lets us delete its spool file.
            on_disk = {f.name.partition('.')[0] for f in spool.JOBS.iterdir()}
            db.executemany('DELETE FROM jobs WHERE key=?',
                           [(row['key'],) for row in old if row['key'] not in on_disk])
        cursor = db.execute('INSERT INTO jobs(key,name,created) VALUES (?,?,?)',
                            (key, str(name)[:255], int(time.time())))
        return db.execute('SELECT * FROM jobs WHERE id=?', (cursor.lastrowid,)).fetchone()


def get(job_id):
    with database() as db:
        return db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()


def recent():
    with database() as db:
        _expire_incoming(db)
        return db.execute('SELECT * FROM jobs ORDER BY id DESC').fetchall()


def _mark(db, key, state, message='', pages=0):
    db.execute('UPDATE jobs SET state=?, message=?, pages=?, submitted=1 '
               'WHERE key=? AND state NOT IN (7,8,9)', (state, str(message)[:250], pages, key))


def mark(key, state, message='', pages=0):
    with database(write=True) as db:
        _mark(db, key, state, message, pages)


def discard(path):
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        log.debug('Spool cleanup deferred: %s', exc)


def publish(part, suffix):
    with database(write=True) as db:
        row = db.execute('SELECT state,submitted FROM jobs WHERE key=?', (part.stem,)).fetchone()
        if not row or row['state'] != 3 or row['submitted']:
            raise p.IppError(p.STATUS_NOT_POSSIBLE, 'The job no longer accepts a document.')
        # The worker cannot claim the document until this transaction commits.
        # A crash after the rename leaves a fully flushed pending file to recover.
        spool.move_job(part, 'pending', suffix)
        _mark(db, part.stem, 3)
        return db.execute('SELECT * FROM jobs WHERE key=?', (part.stem,)).fetchone()


def claim(pending):
    key = pending.name.partition('.')[0]
    with database(write=True) as db:
        row = db.execute('SELECT state,submitted FROM jobs WHERE key=?', (key,)).fetchone()
        if not row or row['state'] != 3 or not row['submitted']:
            return None
        try:
            active = spool.move_job(pending, 'active')
        except FileNotFoundError:
            return None
        _mark(db, key, 5)
        return active


def retry_held(path):
    key = path.name.partition('.')[0]
    with database(write=True) as db:
        row = db.execute('SELECT state FROM jobs WHERE key=?', (key,)).fetchone()
        if not row or row['state'] != 4 or path not in spool.job_files('held'):
            raise p.IppError(p.STATUS_NOT_POSSIBLE, 'This job is no longer held.')
        discard(path.with_suffix('.txt'))
        spool.move_job(path, 'pending')
        _mark(db, key, 3)


def cancel(key):
    with database(write=True) as db:
        row = db.execute('SELECT state FROM jobs WHERE key=?', (key,)).fetchone()
        if not row or row['state'] not in (3, 4):
            raise p.IppError(p.STATUS_NOT_POSSIBLE, 'The job is already printing or finished.')
        _mark(db, key, 7, 'Canceled')
    # Cancellation is durable before cleanup. The worker claims jobs under
    # the same SQLite write lock, including requests from the status window.
    for stage in ('pending', 'held'):
        for suffix in ('pdf', 'pwg', 'txt'):
            discard(spool.JOBS / f'{key}.{stage}.{suffix}')


def _hold(db, active, key, message):
    _mark(db, key, 4, message)
    try:
        held = spool.move_job(active, 'held')
        held.with_suffix('.txt').write_text(str(message)[:250], encoding='utf-8')
    except OSError as exc:
        # A sharing violation can outlive the renderer. The next worker pass
        # reconciles the file with the durable held state.
        log.debug('Held spool file still in use: %s', exc)


def hold(active, message):
    key = active.name.partition('.')[0]
    with database(write=True) as db:
        _hold(db, active, key, message)


def finish(active, pages):
    key = active.name.partition('.')[0]
    while True:
        try:
            mark(key, 9, pages=pages)
        except sqlite3.Error:
            # A scanner may hold the document open as well. A separate receipt
            # records confirmed output without needing to rename that document.
            try:
                active.with_name(f'{key}.printed-{pages}.txt').touch()
            except OSError:
                spool.write_status('Printed. Waiting to save the job result.')
                time.sleep(3)
                continue
            log.warning('The printer confirmed output. The job history update was deferred.')
        else:
            discard(active)
        return


def _recover_parts(db, startup):
    for part in spool.JOBS.glob('*.part'):
        key = part.stem
        row = db.execute('SELECT state,submitted FROM jobs WHERE key=?', (key,)).fetchone()
        if row and row['state'] == 3 and row['submitted']:
            # Older versions recorded submitted after flushing the part but
            # before publishing it. Prefer an already published copy.
            if any(f.suffix in ('.pdf', '.pwg') for f in spool.JOBS.glob(key + '.*')):
                discard(part)
                continue
            try:
                with part.open('rb') as file:
                    suffix = '.pdf' if file.read(5) == b'%PDF-' else '.pwg'
                spool.move_job(part, 'pending', suffix)
            except OSError as exc:
                log.debug('Spool recovery deferred: %s', exc)
        elif startup or (row and row['state'] in TERMINAL):
            discard(part)


def pending_documents(*, startup=False):
    """Reconcile spool files between jobs and return the documents ready to print."""
    pending = []
    if not startup and not any(spool.JOBS.iterdir()):
        return pending
    with database(write=True) as db:
        _recover_parts(db, startup)
        for path in spool.JOBS.glob('*.printed-*.txt'):
            key, _, tail = path.name.partition('.printed-')
            count = tail.partition('.')[0]
            if not count.isascii() or not count.isdigit() or len(count) > 10:
                continue
            row = db.execute('SELECT state FROM jobs WHERE key=?', (key,)).fetchone()
            if row and row['state'] not in TERMINAL:
                _mark(db, key, 9, pages=int(count))
            else:
                discard(path)  # The completion was committed on an earlier pass.
        for stage in ('active', 'held', 'pending'):
            for path in spool.job_files(stage):
                key = path.name.partition('.')[0]
                row = db.execute('SELECT state,submitted,message FROM jobs WHERE key=?', (key,)).fetchone()
                if row and row['state'] in TERMINAL:
                    discard(path)
                    discard(path.with_suffix('.txt'))
                    continue
                if not row:
                    # Preserve jobs from installations that predate the IPP ledger.
                    db.execute('INSERT INTO jobs(key,name,state,submitted,created) VALUES(?,?,3,1,?)',
                               (key, 'Recovered print job', int(time.time())))
                if stage == 'active' or (stage == 'pending' and row and row['state'] in (4, 5)):
                    reason = row['message'] if row and row['state'] == 4 else ''
                    _hold(db, path, key, reason or 'The helper stopped during printing.')
                elif stage == 'held':
                    if not row or row['state'] != 4:
                        _mark(db, key, 4, 'The previous print was interrupted.')
                else:
                    if row and not row['submitted']:
                        _mark(db, key, 3)
                    pending.append(path)
        if startup:
            on_disk = {f.name.partition('.')[0] for f in spool.JOBS.iterdir()
                       if f.suffix in ('.part', '.pdf', '.pwg')}
            for row in db.execute('SELECT key FROM jobs WHERE submitted=1 AND state IN (3,4,5)').fetchall():
                if row['key'] not in on_disk:
                    _mark(db, row['key'], 8, 'The spool document was missing at startup.')
    return pending


def unfinished():
    with database() as db:
        _expire_incoming(db)
        return dict(db.execute('SELECT key,state FROM jobs WHERE state IN (3,4,5)'))
