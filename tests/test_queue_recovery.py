# SPDX-License-Identifier: GPL-3.0-or-later
"""Queue transitions using separate SQLite connections and a private spool."""
from io import BytesIO
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

os.environ.setdefault('LOCALAPPDATA', tempfile.gettempdir())
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
import ipp_codec as ipp
import ipp_jobs as ledger
import ipp_server
import spool


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.jobs = self.root / 'jobs'
        self.jobs.mkdir()
        self.enterContext(patch.object(spool, 'JOBS', self.jobs))
        self.enterContext(patch.object(ipp_server, 'JOBS', self.jobs))
        self.enterContext(patch.object(ledger, 'DATABASE', self.root / 'jobs.sqlite3'))
        ledger.initialize()

    def submit(self):
        job = ledger.new('Test document')
        return ipp_server.submit(job, BytesIO(b'%PDF-1.6\n%%EOF'), threading.Event())

    def test_worker_can_claim_before_submit_returns(self):
        publish = ledger.publish

        def claim_at_handoff(part, suffix):
            accepted = publish(part, suffix)
            ledger.claim(next(self.jobs.glob('*.pending.pdf')))
            return accepted

        with patch.object(ledger, 'publish', claim_at_handoff):
            job = self.submit()
        self.assertEqual(job['state'], 3)
        self.assertEqual(ledger.get(job['id'])['state'], 5)
        self.assertEqual(len(spool.job_files('active')), 1)

    def test_locked_completed_file_is_never_retried(self):
        job = self.submit()
        active = ledger.claim(spool.job_files('pending')[0])
        original_unlink = Path.unlink

        def sharing_violation(path, *args, **kwargs):
            if path == active:
                raise PermissionError('Document is still open')
            return original_unlink(path, *args, **kwargs)

        with patch.object(Path, 'unlink', sharing_violation):
            ledger.finish(active, 2)
            self.assertEqual(ledger.pending_documents(startup=True), [])
            self.assertTrue(active.exists())
            self.assertNotIn(job['key'], ledger.unfinished())
            self.assertEqual(spool.job_files('held'), [])
            # History pruning must keep this row while the file is locked.
            with ledger.database() as db:
                db.executemany('INSERT INTO jobs(key,name,state,created) VALUES(?,?,9,0)',
                               [(str(i), 'Test') for i in range(110)])
            ledger.new('Another job')
            row = ledger.get(job['id'])
            self.assertEqual((row['state'], row['pages']), (9, 2))
        self.assertEqual(ledger.pending_documents(), [])
        self.assertFalse(active.exists())

    def test_recover_confirmed_output_after_database_error(self):
        job = self.submit()
        active = ledger.claim(spool.job_files('pending')[0])
        with patch.object(ledger, 'mark', side_effect=sqlite3.OperationalError('database is busy')):
            with self.assertLogs('canon', level='WARNING'):
                ledger.finish(active, 3)
        for _ in range(2):
            self.assertEqual(ledger.pending_documents(startup=True), [])
            row = ledger.get(job['id'])
            self.assertEqual((row['state'], row['pages']), (9, 3))
        self.assertEqual(list(self.jobs.iterdir()), [])

    def test_only_a_committed_waiting_part_is_resumed(self):
        for state in (7, 8, 9):
            job = ledger.new('Terminal job')
            ledger.mark(job['key'], state)
            (self.jobs / (job['key'] + '.part')).write_bytes(b'%PDF-data')
        incoming = ledger.new('Incomplete transfer')
        part = self.jobs / (incoming['key'] + '.part')
        part.write_bytes(b'%PDF-incomplete')
        waiting = ledger.new('Fully received by older helper')
        ledger.mark(waiting['key'], 3)
        (self.jobs / (waiting['key'] + '.part')).write_bytes(b'RaS2complete')
        expected = [self.jobs / (waiting['key'] + '.pending.pwg')]
        self.assertEqual(ledger.pending_documents(), expected)
        self.assertTrue(part.exists())  # A live upload owns this file.
        self.assertEqual(ledger.pending_documents(startup=True), expected)
        self.assertEqual(list(self.jobs.iterdir()), expected)

    def test_stale_status_window_cannot_reopen_or_cancel_active_job(self):
        job = self.submit()
        active = ledger.claim(spool.job_files('pending')[0])
        self.assertEqual(ledger.pending_documents(startup=True), [])
        held = spool.job_files('held')[0]
        ledger.retry_held(held)
        active = ledger.claim(spool.job_files('pending')[0])
        with self.assertRaises(ipp.IppError):
            ledger.cancel(job['key'])
        ledger.finish(active, 1)
        with self.assertRaises(ipp.IppError):
            ledger.retry_held(held)
        self.assertEqual(ledger.get(job['id'])['state'], 9)

    def test_pre_ipp_file_and_missing_spool_entry(self):
        legacy = self.jobs / '1234567890000000000-legacy.pending.pdf'
        legacy.write_bytes(b'%PDF-legacy')
        missing = ledger.new('Interrupted older installation')
        ledger.mark(missing['key'], 3)
        self.assertEqual(ledger.pending_documents(startup=True), [legacy])
        self.assertEqual(ledger.get(missing['id'])['state'], 8)
        self.assertIsNotNone(ledger.claim(legacy))

    def test_old_fully_written_page_survives_restart_before_sqlite_commit(self):
        flushed = ledger.new('Already written')
        abandoned = ledger.new('Never sent')
        pending = self.jobs / (flushed['key'] + '.pending.pdf')
        pending.write_bytes(b'%PDF-1.6\n%%EOF')
        with ledger.database() as db:
            db.execute('UPDATE jobs SET created=0')
        ledger.initialize()
        self.assertEqual(ledger.pending_documents(startup=True), [pending])
        self.assertTrue(ledger.get(flushed['id'])['submitted'])
        self.assertEqual(ledger.get(abandoned['id'])['state'], 8)

    def test_resubmitting_an_aborted_document_fails(self):
        job = ledger.new('Incomplete input')
        with self.assertRaises(ipp.IppError):
            ipp_server.submit(job, BytesIO(b'%PDF-incomplete'), threading.Event())
        with self.assertRaises(ipp.IppError):
            ipp_server.submit(job, BytesIO(b'%PDF-1.6\n%%EOF'), threading.Event())
        self.assertEqual(ledger.get(job['id'])['state'], 8)
        self.assertEqual(ledger.pending_documents(), [])


if __name__ == '__main__':
    unittest.main()
