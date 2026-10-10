"""Crash tests use disposable synthetic sources; never open the real CSV."""
import codecs
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from src.audit_checkpoint import ResumeError, digest
from src.coverage_audit import audit
from src.loan_reader import load_schema, SCHEMA_PATH


def row(**changes):
    values = {'loan_key':'000000000001','report_month':'012025','origination_month':'122024',
              'first_payment_month':'012025','delinquency':'00','payment_history':'XX'*23+'00'}
    values.update(changes)
    return '|'.join(values.get(f['name'],'') for f in load_schema().fields).encode()


def semantic(report):
    return {k:v for k,v in report.items() if k not in ('elapsed_seconds','scratch_database_bytes')}


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.source = self.folder/'synthetic.csv'
        records = [row(), b'a|b', row(report_month='022025',delinquency='XX',payment_history='XX'*24),
                   row(loan_key='000000000002',dti='abc'), row(),
                   row(loan_key='000000000003',report_month='132025'), b'\xff',
                   row(loan_key='000000000002',report_month='022025',original_rate='NaN'),
                   row(loan_key='000000000003',report_month='032025'),
                   row(report_month='032025'), row(loan_key=''),
                   row(loan_key='000000000004',payment_history='',zero_balance_reason='01',zero_balance_month='012025')]
        self.source.write_bytes(codecs.BOM_UTF8+b'\r\n'.join(records))
        self.db = self.folder/'checkpoint.sqlite'

    def run_audit(self, **options):
        return audit(self.source,checkpoint_path=self.db,batch_size=4,**options)

    def crash(self, stage):
        code = '''import os,sys
from src.coverage_audit import audit
def fail(stage,n,db):
    if stage==sys.argv[3] and n==8:
        db.execute('PRAGMA cache_size=1')
        db.execute('SELECT count(*) FROM obs').fetchone()
        os._exit(86)
audit(sys.argv[1],checkpoint_path=sys.argv[2],batch_size=4,_failpoint=fail)
'''
        result = subprocess.run([sys.executable,'-B','-c',code,str(self.source),str(self.db),stage],
                                capture_output=True,text=True,timeout=30)
        self.assertEqual(result.returncode,86,result.stderr)

    def check_crash_resume(self, stage, committed):
        before = self.source.read_bytes()
        reference = audit(self.source,checkpoint_path=self.folder/'reference.sqlite',batch_size=4)
        self.crash(stage)
        # SQLite recovers any hot journal before exposing committed data.
        with closing(sqlite3.connect(self.db)) as db, db:
            p = json.loads(db.execute('SELECT payload FROM audit_state').fetchone()[0])
            self.assertEqual(p['last_row'],committed)
            self.assertEqual(p['state']['counts']['total_records'],committed)
            self.assertLessEqual(db.execute('SELECT max(source_line) FROM obs').fetchone()[0],committed)
        resumed = self.run_audit(resume=True)
        self.assertEqual(semantic(reference),semantic(resumed))
        self.assertEqual(resumed['counts']['total_records'],12)
        self.assertEqual(resumed['counts']['duplicate_excess_records'],1)
        self.assertEqual(resumed['counts']['duplicate_loan_month_groups'],1)
        self.assertEqual(resumed['loans']['counts']['duplicate_excess_records'],1)
        self.assertEqual(resumed['counts']['rejected_records'],6)
        self.assertEqual(self.source.read_bytes(),before)
        # Reopening an EOF checkpoint is idempotent, including all counters.
        self.assertEqual(semantic(resumed),semantic(self.run_audit(resume=True)))

    def test_hard_exit_before_batch_commit_rolls_back_everything(self):
        self.check_crash_resume('before_commit',4)

    def test_hard_exit_after_batch_commit_preserves_everything(self):
        self.check_crash_resume('after_commit',8)

    def test_resume_directly_recovers_hot_journal(self):
        reference = audit(self.source,checkpoint_path=self.folder/'reference.sqlite',batch_size=4)
        self.crash('before_commit')
        journal = Path(str(self.db)+'-journal')
        self.assertTrue(journal.exists())
        self.assertGreater(journal.stat().st_size,512)
        self.assertEqual(semantic(reference),semantic(self.run_audit(resume=True)))

    def test_bounded_resume_uses_logical_offset_and_original_line_numbers(self):
        first = self.run_audit(max_rows=5)
        expected = sum(len(line) for line in self.source.read_bytes().splitlines(keepends=True)[:5])
        self.assertEqual(first['checkpoint']['next_safe_position'],expected)
        self.assertLess(expected,self.source.stat().st_size)
        actual = self.run_audit(max_rows=12,resume=True)
        reference = audit(self.source,max_rows=12,checkpoint_path=self.folder/'reference.sqlite',batch_size=4)
        self.assertEqual(semantic(actual),semantic(reference))

    def test_changed_source_identity_is_refused(self):
        self.run_audit(max_rows=4)
        self.source.write_bytes(self.source.read_bytes()+b'\n')
        with self.assertRaisesRegex(ResumeError,'Source identity'):
            self.run_audit(resume=True)

    def test_same_size_mutation_even_restored_mtime_is_refused(self):
        self.run_audit(max_rows=4)
        stat = self.source.stat()
        data = self.source.read_bytes()
        self.source.write_bytes(data.replace(b'012025',b'022025',1))
        os.utime(self.source,ns=(stat.st_atime_ns,stat.st_mtime_ns))
        with self.assertRaisesRegex(ResumeError,'Source identity'):
            self.run_audit(resume=True)

    def test_prefix_hash_detects_content_mismatch_independently(self):
        self.run_audit(max_rows=4)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE batches SET raw_sha='incorrect' WHERE first_row=1")
        with self.assertRaisesRegex(ResumeError,'prefix hash'):
            self.run_audit(resume=True)

    def test_schema_and_code_changes_are_refused(self):
        self.run_audit(max_rows=4)
        schema = self.folder/'schema.json'
        data = json.loads(SCHEMA_PATH.read_bytes())
        data['schema_id'] += '-different'
        schema.write_text(json.dumps(data))
        with self.assertRaisesRegex(ResumeError,'schema'):
            self.run_audit(resume=True,schema_path=schema)
        with closing(sqlite3.connect(self.db)) as db, db:
            p = json.loads(db.execute('SELECT payload FROM audit_state').fetchone()[0])
            p['config']['code_sha256']='different'
            db.execute('UPDATE audit_state SET payload=?,sha=?',(json.dumps(p),digest(p)))
        with self.assertRaisesRegex(ResumeError,'code'):
            self.run_audit(resume=True)

    def test_legacy_database_refused_without_changes(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('CREATE TABLE obs(k TEXT)')
        before = self.db.read_bytes()
        with self.assertRaisesRegex(ResumeError,'Legacy'):
            self.run_audit(resume=True)
        self.assertEqual(before,self.db.read_bytes())
        with self.assertRaises(FileExistsError):
            self.run_audit()

    def test_corrupt_counter_or_deleted_row_refused(self):
        self.run_audit(max_rows=4)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('DELETE FROM obs WHERE source_line=1')
        with self.assertRaisesRegex(ResumeError,'consistency'):
            self.run_audit(resume=True)

    def test_corrupt_state_checksum_refused(self):
        self.run_audit(max_rows=4)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE audit_state SET sha='bad'")
        with self.assertRaisesRegex(ResumeError,'checksum'):
            self.run_audit(resume=True)

    def test_oversized_terminal_checkpoint_cannot_resume_mid_record(self):
        self.source.write_bytes(b'x'*65537)
        r = self.run_audit()
        self.assertIsNone(r['checkpoint']['next_safe_position'])
        self.assertEqual(r['counts']['rejected_records'],1)
        with self.assertRaisesRegex(ResumeError,'Oversized'):
            self.run_audit(resume=True)

    def test_empty_source_and_smaller_bound(self):
        self.run_audit(max_rows=4)
        with self.assertRaisesRegex(ResumeError,'below committed'):
            self.run_audit(max_rows=3,resume=True)
        empty = self.folder/'empty.csv'
        empty.write_bytes(b'')
        checkpoint=self.folder/'empty.sqlite'
        r = audit(empty,checkpoint_path=checkpoint)
        self.assertEqual(r['counts']['total_records'],0)
        self.assertEqual(semantic(r),semantic(audit(empty,checkpoint_path=checkpoint,resume=True)))

    def test_journal_and_sync_are_recoverable(self):
        def inspect(stage,n,db):
            self.assertEqual(db.execute('PRAGMA journal_mode').fetchone()[0],'delete')
            self.assertEqual(db.execute('PRAGMA synchronous').fetchone()[0],2)
        self.run_audit(_failpoint=inspect)

    def test_counter_edit_with_valid_checksum_is_still_refused(self):
        self.run_audit(max_rows=4)
        with closing(sqlite3.connect(self.db)) as db, db:
            p=json.loads(db.execute('SELECT payload FROM audit_state').fetchone()[0])
            p['state']['counts']['total_records']+=1
            db.execute('UPDATE audit_state SET payload=?,sha=?',(json.dumps(p),digest(p)))
        with self.assertRaisesRegex(ResumeError,'consistency'):
            self.run_audit(resume=True)

    @unittest.skipUnless(os.name=='nt','Windows sharing mode test')
    def test_source_write_is_denied_during_audit(self):
        def inspect(stage,n,db):
            with self.assertRaises(PermissionError):
                with self.source.open('r+b'):
                    pass
        self.run_audit(_failpoint=inspect)


if __name__ == '__main__':
    unittest.main()
