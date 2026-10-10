"""Coverage audit: one source pass, disk-backed histories, aggregate-only output."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
import hashlib
from itertools import groupby
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time

try:
    from .loan_reader import _iter_stream, load_schema, STATES
    from .audit_checkpoint import Checkpoint, BatchStream, ResumeError, identity, open_source
except ImportError:
    from loan_reader import _iter_stream, load_schema, STATES
    from audit_checkpoint import Checkpoint, BatchStream, ResumeError, identity, open_source

VERSION = 'coverage-v2-checkpoint'
HORIZONS = (3, 6, 9, 12)


def month(value):
    return None if value is None else value.year * 12 + value.month - 1


def label(value):
    return None if value is None else f'{value // 12:04d}-{value % 12 + 1:02d}'


def summarize_loans(db, cutoff):
    """Sorted disk cursor; retain at most 10000 observations for one loan."""
    counts, firsts, lasts, lengths, ages, spans, reasons = (Counter() for _ in range(7))
    windows = {str(h): Counter() for h in HORIZONS}
    sql = 'SELECT k,m,o,fp,age,z,zm,hs,mask,bad,ds,sig FROM obs ORDER BY k,m,rowid'
    for _, group in groupby(db.execute(sql), key=lambda row: row[0]):
        rows = []
        for row in group:
            if len(rows) == 10000:
                raise MemoryError('per-loan observation limit')
            rows.append(row)
        counts['distinct_loans'] += 1
        valid = [r for r in rows if r[1] is not None]
        if not valid:
            counts['loans_without_valid_report_month'] += 1
            for w in windows.values():
                w['no_valid_reporting_month'] += 1
            continue
        by_month = {}
        duplicate_months = set()
        for r in valid:
            if r[1] in by_month:
                counts['duplicate_excess_records'] += 1
                duplicate_months.add(r[1])
                counts['duplicate_records_differing_from_first'] += r[11] != by_month[r[1]][11]
            else:
                by_month[r[1]] = r
        counts['duplicate_loan_month_groups'] += len(duplicate_months)
        counts['loans_with_duplicates'] += bool(duplicate_months)
        first, last = min(by_month), max(by_month)
        firsts[label(first)] += 1
        lasts[label(last)] += 1
        lengths[str(len(by_month))] += 1
        spans[str(last - first + 1)] += 1
        gaps = last - first + 1 - len(by_month)
        counts['missing_internal_loan_months'] += gaps
        counts['loans_with_internal_gaps'] += gaps > 0
        counts['first_observation_outside_2025Q1'] += not (2025*12 <= first <= 2025*12+2)
        origins = {r[2] for r in rows if r[2] is not None}
        anchors = {r[3] for r in rows if r[3] is not None}
        counts['loans_with_changing_origination_month'] += len(origins) > 1
        counts['loans_with_changing_first_payment_month'] += len(anchors) > 1
        zero = [r for r in valid if r[5] and r[6] is not None and r[6] <= r[1]]
        counts['loans_with_dated_removal_evidence'] += bool(zero)
        for code in {r[5] for r in zero}:
            reasons[code] += 1
        counts['loans_with_multiple_removal_codes'] += len({r[5] for r in zero}) > 1
        if last < cutoff:
            counts['loans_ending_before_dataset_cutoff'] += 1
            counts['early_ends_with_dated_removal_evidence' if zero else 'early_ends_without_dated_removal_evidence'] += 1
        else:
            counts['loans_at_dataset_cutoff'] += 1
            counts['at_cutoff_without_dated_removal_evidence'] += not zero
        for r in valid:
            # Bit 0 denotes current reporting month; XX is never imputed.
            in_span = min(24, r[1] - first + 1)
            within = (r[8] & ((1 << in_span) - 1)).bit_count()
            counts['unknown_history_tokens_within_observed_span'] += within
            counts['unknown_history_tokens_before_first_observation'] += r[8].bit_count() - within
            if r[7] == 'empty':
                counts['empty_history_with_dated_removal_evidence' if any(z[6] <= r[1] for z in zero)
                       else 'empty_history_without_dated_removal_evidence'] += 1
        previous = None
        for m, r in by_month.items():
            if r[4] is not None:
                ages[str(r[4])] += 1
                if previous and previous[4] is not None:
                    counts['loan_age_progression_comparisons'] += 1
                    counts['loan_age_progression_mismatches'] += r[4] - previous[4] != m - previous[1]
            previous = r
        for h in HORIZONS:
            w = windows[str(h)]
            if len(anchors) != 1:
                w['missing_or_changing_first_payment_anchor'] += 1
                continue
            start = next(iter(anchors))
            end = start + h - 1
            wanted = range(start, end + 1)
            if first > start:
                reason = 'left_truncated'
            elif any(z[6] <= end for z in zero):
                reason = 'removal_on_or_before_window_end'
            elif last < end:
                reason = 'insufficient_end_coverage'
            elif any(m not in by_month for m in wanted):
                reason = 'missing_window_month'
            elif any(m in duplicate_months for m in wanted):
                reason = 'duplicate_window_month'
            elif any(by_month[m][9] for m in wanted):
                reason = 'invalid_record_in_window'
            elif any(by_month[m][10] != 'valid' for m in wanted):
                reason = 'unknown_or_empty_current_status'
            else:
                reason = 'complete'
            w[reason] += 1
    return {'counts': dict(counts), 'first_observation_month_loans': dict(firsts),
            'last_observation_month_loans': dict(lasts), 'observed_month_count_loans': dict(lengths),
            'calendar_span_months_loans': dict(spans), 'reported_loan_age_unique_months': dict(ages),
            'removal_code_loans_nonexclusive': dict(reasons), 'first_payment_windows': windows}


COUNTERS = ('counts', 'widths', 'issues', 'reports', 'origins', 'payments', 'temporal', 'history')


def _state(schema, saved=None):
    state = {k: Counter(saved[k] if saved else {}) for k in COUNTERS}
    state['fields'] = {f['name']: Counter(saved['fields'][f['name']] if saved else {s:0 for s in STATES}) for f in schema.fields}
    state['counts'].setdefault('duplicate_excess_records', 0)
    state['counts'].setdefault('duplicate_loan_month_groups', 0)
    for key in ('total_records', 'content_bytes_read', 'accepted_records', 'rejected_records'):
        state['counts'].setdefault(key, 0)
    return state


def _accumulate(state, record):
    counts, widths, issues, reports, origins, payments, temporal, history = (state[k] for k in COUNTERS)
    fields = state['fields']
    counts['total_records'] += 1
    counts['content_bytes_read'] += record.bytes_read
    counts['accepted_records'] += record.accepted
    counts['rejected_records'] += not record.accepted
    widths[str(record.field_count)] += 1
    issues.update(f'{i.code}@{i.position}' for i in record.issues)
    c = record.cells
    if c:
        counts['mapped_records'] += 1
        for name, cell in c.items():
            fields[name][cell.state] += 1
        def val(name):
            return c[name].value if c[name].state == 'valid' else None
        m, o, fp, zm = (month(val(n)) for n in ('report_month', 'origination_month', 'first_payment_month', 'zero_balance_month'))
        for v, counter in ((m, reports), (o, origins), (fp, payments)):
            if v is not None:
                counter[label(v)] += 1
        for name, condition in {
            'report_outside_expected_2025_01_to_2026_03': m is not None and not 2025*12 <= m <= 2026*12+2,
            'origination_after_reporting': m is not None and o is not None and o > m,
            'first_payment_before_origination': fp is not None and o is not None and fp < o,
            'zero_balance_date_after_reporting': m is not None and zm is not None and zm > m,
            'removal_code_without_valid_date': val('zero_balance_reason') is not None and zm is None,
            'removal_date_without_valid_code': zm is not None and val('zero_balance_reason') is None,
        }.items():
            temporal[name] += condition
        hc = c['payment_history']
        history[hc.state + '_records'] += 1
        history['unknown_tokens'] += hc.missing_tokens
        history['valid_token_slots'] += 24 if hc.state in ('valid', 'missing') else 0
        mask = 0
        if isinstance(hc.value, tuple):
            mask = sum(1 << i for i, token in enumerate(reversed(hc.value)) if token is None)
            if c['delinquency'].state == 'valid' and hc.value[-1] is not None:
                history['latest_token_comparisons'] += 1
                history['latest_token_mismatches'] += hc.value[-1] != int(c['delinquency'].value)
        if val('loan_key') is not None:
            return (record.line_number, val('loan_key'), m, o, fp, val('loan_age'), val('zero_balance_reason'), zm,
                    hc.state, mask, int(not record.accepted), c['delinquency'].state,
                    hashlib.sha256('|'.join(record.raw_fields).encode()).digest())
        else:
            counts['records_without_valid_identifier'] += 1
    else:
        counts['unmapped_records'] += 1


def audit(input_path, *, max_rows=None, temp_parent=None, max_seconds=7200,
          max_disk_bytes=4*1024**3, progress=False, checkpoint_path=None,
          resume=False, batch_size=10000, schema_path=None, _failpoint=None):
    """max_rows is a cumulative target, including committed rows on resume.

    Persistent recovery requires an explicit new checkpoint_path. No legacy
    database is migrated. _failpoint is synthetic-test fault injection only.
    """
    if type(batch_size) is not int or not 1 <= batch_size <= 10000:
        raise ValueError('batch_size must be 1..10000')
    if max_rows is not None and (type(max_rows) is not int or max_rows < 1):
        raise ValueError('max_rows must be positive')
    if checkpoint_path is None:
        if resume:
            raise ResumeError('Resume requires an explicit checkpoint database')
        with tempfile.TemporaryDirectory(prefix='audit-private-',dir=temp_parent) as directory:
            return audit(input_path,max_rows=max_rows,max_seconds=max_seconds,
                         max_disk_bytes=max_disk_bytes,progress=progress,
                         checkpoint_path=Path(directory)/'audit.sqlite',batch_size=batch_size,
                         schema_path=schema_path,_failpoint=_failpoint)
    path, dbpath = Path(input_path), Path(checkpoint_path)
    if path.resolve() == dbpath.resolve():
        raise ResumeError('Database must be distinct from source')
    schema = load_schema(schema_path) if schema_path else load_schema()
    code_hash = hashlib.sha256(b''.join((Path(__file__).parent/name).read_bytes() for name in
                              ('loan_reader.py','coverage_audit.py','audit_checkpoint.py'))).hexdigest()
    started = time.monotonic()
    if shutil.disk_usage(dbpath.parent).free < max_disk_bytes+256*1024**2:
        raise OSError('insufficient checkpoint space')
    with open_source(path) as source:
        before = identity(source,path)
        limit = before['size']+1 if max_rows is None else max_rows
        cp = Checkpoint(dbpath,resume=resume,source=before,schema_hash=schema.sha256,
                        code_hash=code_hash,state=_state(schema))
        try:
            if limit < cp.payload['last_row']:
                raise ResumeError('Requested row bound is below committed progress')
            if resume:
                cp.verify_prefix(source)
                if identity(source,path) != before:
                    raise ResumeError('Source changed during prefix verification')
            state = _state(schema,cp.payload['state'])
            counts = state['counts']
            stream = BatchStream(source)
            pending, pending_count = [], 0
            stop = 'eof' if cp.payload['status']=='eof' else None
            def commit(status):
                if identity(source,path) != before:
                    raise ResumeError('Source changed before checkpoint commit')
                cp.commit(pending,state,stream.tell(),stream.hash.hexdigest(),status,_failpoint)
                pending.clear()
                stream.reset()
            if stop is None:
                with closing(_iter_stream(stream,max_rows=limit-counts['total_records'],schema=schema,
                                          start_line=counts['total_records'])) as records:
                    for record in records:
                        projected = _accumulate(state,record)
                        if projected is not None:
                            pending.append(projected)
                        pending_count += 1
                        if record.terminal:
                            stop = 'reader_terminal'
                            commit('blocked_terminal')
                            pending_count = 0
                            break
                        if pending_count == batch_size:
                            commit('ready')
                            pending_count = 0
                            if progress:
                                print(json.dumps({'records':counts['total_records'],
                                                  'bytes':counts['content_bytes_read'],
                                                  'seconds':round(time.monotonic()-started,1)}),flush=True)
                            if time.monotonic()-started > max_seconds or dbpath.stat().st_size > max_disk_bytes:
                                stop = 'resource_limit'
                                break
                stop = stop or ('eof' if counts['total_records'] < limit else 'row_limit_eof_unchecked')
                if stop != 'reader_terminal':
                    commit(stop)
            cutoff = max((int(x[:4])*12+int(x[5:])-1 for x in state['reports']),default=0)
            try:
                loans = summarize_loans(cp.db,cutoff)
            except MemoryError:
                loans = {'unavailable':'per-loan resource limit'}
                stop = 'resource_limit'
            if identity(source,path) != before:
                raise ResumeError('Source changed before report')
            size = dbpath.stat().st_size
            report = {'version':VERSION,'schema_id':schema.schema_id,'schema_sha256':schema.sha256,
                      'scope':'full' if max_rows is None else 'bounded','stop_reason':stop,
                      'scan_complete':stop=='eof' and counts['content_bytes_read']==before['size'],
                      'source_bytes':before['size'],'source_mtime_ns':before['mtime_ns'],
                      'source_metadata_unchanged':True,'elapsed_seconds':round(time.monotonic()-started,3),
                      'scratch_database_bytes':size,'sqlite_cache_kib':8192,'counts':dict(counts),
                      'field_widths':dict(state['widths']),'reader_issues':dict(state['issues']),
                      'field_states':{k:dict(v) for k,v in state['fields'].items()},
                      'reporting_month_records':dict(state['reports']),'origination_month_records':dict(state['origins']),
                      'first_payment_month_records':dict(state['payments']),'temporal_checks':dict(state['temporal']),
                      'payment_history':dict(state['history']),'loans':loans,
                      'checkpoint':{'last_committed_row':cp.payload['last_row'],
                                    'next_safe_position':cp.payload['next_position'],
                                    'status':cp.payload['status'],'format':cp.config['format']},
                      'acquisition_date':{'status':'unverified','reason':'No explicit acquisition-date field; first observation is a consistency proxy only.'}}
        finally:
            cp.close()
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--max-rows', type=int)
    mode.add_argument('--full', action='store_true')
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--checkpoint', type=Path, required=True)
    parser.add_argument('--resume', action='store_true')
    parser.add_argument('--batch-size', type=int, default=10000)
    args = parser.parse_args()
    if args.report.exists() or args.report.resolve() in (args.input.resolve(),args.checkpoint.resolve()):
        parser.error('report must be new and distinct from source')
    try:
        result = audit(args.input, max_rows=args.max_rows, progress=True, checkpoint_path=args.checkpoint,
                       resume=args.resume, batch_size=args.batch_size)
        with args.report.open('x', encoding='utf-8') as stream:
            json.dump(result, stream, indent=2)
            stream.write('\n')
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(json.dumps({'status': 'BLOCKED', 'error_type': type(exc).__name__, 'reason': str(exc) if isinstance(exc,ResumeError) else 'Audit failed; inspect checkpoint before retry', 'do_not_restart_full_scan': True}))
        return 2
    print(json.dumps({k: result[k] for k in ('version','scope','stop_reason','scan_complete','counts','elapsed_seconds')}))
    return 0 if result['source_metadata_unchanged'] and result['stop_reason'] in ('eof','row_limit_eof_unchecked') else 1


if __name__ == '__main__':
    raise SystemExit(main())
