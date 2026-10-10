"""Bounded reader diagnosis only; never starts or resumes a full audit."""
import argparse
from collections import Counter
from contextlib import nullcontext
import cProfile
import hashlib
import json
from pathlib import Path
import sqlite3
import statistics
import tempfile
import time
from unittest.mock import patch

try:
    from . import loan_reader
    from .coverage_audit import month
except ImportError:
    import loan_reader
    from coverage_audit import month


class BufferedSource:
    """Benchmark-only adapter; leaves parser and every validation rule intact."""
    def __init__(self, path):
        self.path = Path(path)

    def open(self, mode, **kwargs):
        assert mode == 'rb' and kwargs.get('buffering') == 0
        return self.path.open(mode, buffering=65536)


def measure_reader(path, limit, schema, *, buffered=False, profile=False):
    digest = hashlib.sha256()
    counts = Counter()
    profiler = cProfile.Profile() if profile else None
    adapter = patch.object(loan_reader, 'Path', BufferedSource) if buffered else nullcontext()
    with adapter:
        started, cpu = time.perf_counter(), time.process_time()
        if profiler:
            profiler.enable()
        for r in loan_reader.iter_records(path, max_rows=limit, schema=schema):
            counts['records'] += 1
            counts['bytes'] += r.bytes_read
            counts['accepted'] += r.accepted
            # Include every parsed value/state and issue in private equivalence digest.
            payload = (r.line_number, r.bytes_read, r.field_count, r.raw_fields,
                       [(n,c.state,c.raw,c.value,c.reason,c.missing_tokens) for n,c in r.cells.items()],
                       [(i.code,i.position) for i in r.issues],r.terminal,r.bom_removed)
            digest.update(repr(payload).encode('utf-8'))
        if profiler:
            profiler.disable()
        wall, cpu = time.perf_counter()-started, time.process_time()-cpu
    result = {'wall_seconds': wall, 'cpu_seconds': cpu, 'counts': dict(counts),
              'parsed_equivalence_sha256': digest.hexdigest()}
    if profiler:
        entries = []
        for entry in profiler.getstats():
            code = entry.code
            name = code if isinstance(code,str) else Path(code.co_filename).name+':'+code.co_name
            entries.append({'function': name,'calls':entry.callcount,'self_seconds':entry.inlinetime,
                            'cumulative_seconds':entry.totaltime})
        result['profile_top_self'] = sorted(entries,key=lambda x:x['self_seconds'],reverse=True)[:12]
    return result


def projected_rows(path, limit, schema):
    rows = []
    with patch.object(loan_reader, 'Path', BufferedSource):
        for r in loan_reader.iter_records(path, max_rows=limit, schema=schema):
            if not r.cells or r.cells['loan_key'].state != 'valid':
                continue
            c = r.cells
            def val(n):
                return c[n].value if c[n].state == 'valid' else None
            h = c['payment_history']
            mask = sum(1 << i for i,t in enumerate(reversed(h.value)) if t is None) if isinstance(h.value,tuple) else 0
            rows.append((val('loan_key'),month(val('report_month')),month(val('origination_month')),
                         month(val('first_payment_month')),val('loan_age'),val('zero_balance_reason'),
                         month(val('zero_balance_month')),h.state,mask,int(not r.accepted),c['delinquency'].state,
                         hashlib.sha256('|'.join(r.raw_fields).encode()).digest()))
    return rows


def measure_writes(path, rows, batch):
    db = sqlite3.connect(path)
    try:
        db.execute('PRAGMA cache_size=-8192')
        db.execute('PRAGMA temp_store=FILE')
        db.execute('PRAGMA journal_mode=OFF')
        db.execute('PRAGMA synchronous=OFF')
        db.execute('CREATE TABLE obs(k TEXT,m INT,o INT,fp INT,age INT,z TEXT,zm INT,hs TEXT,mask INT,bad INT,ds TEXT,sig BLOB)')
        sql = 'INSERT INTO obs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)'
        started, cpu = time.perf_counter(), time.process_time()
        if batch:
            db.executemany(sql,rows)
        else:
            for row in rows:
                db.execute(sql,row)
        db.commit()
        wall, cpu = time.perf_counter()-started, time.process_time()-cpu
        count = db.execute('SELECT COUNT(*) FROM obs').fetchone()[0]
        assert count == len(rows)
        assert db.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
        return {'wall_seconds':wall,'cpu_seconds':cpu,'rows':count}
    finally:
        db.close()


def benchmark(source, *, limit=10000):
    if not 1 <= limit <= 10000:
        raise ValueError('benchmark limit must be 1..10000')
    source = Path(source)
    before = source.stat()
    schema = loan_reader.load_schema()
    reader_path = Path(loan_reader.__file__)
    reader_hash = hashlib.sha256(reader_path.read_bytes()).hexdigest()
    with tempfile.TemporaryDirectory(prefix='reader-benchmark-') as directory:
        sample = Path(directory)/'bounded.csv'
        count = byte_count = 0
        start = time.perf_counter()
        with source.open('rb') as src, sample.open('xb') as dst:
            for _ in range(limit):
                line = src.readline(65537)
                if not line:
                    break
                if len(line) > 65536:
                    raise ValueError('oversized sample record')
                dst.write(line)
                count += 1
                byte_count += len(line)
        copy_time = time.perf_counter()-start
        baseline = measure_reader(sample,limit,schema)
        buffered = measure_reader(sample,limit,schema,buffered=True)
        profiled = measure_reader(sample,limit,schema,profile=True)
        assert baseline['counts'] == buffered['counts'] == profiled['counts']
        assert baseline['parsed_equivalence_sha256'] == buffered['parsed_equivalence_sha256'] == profiled['parsed_equivalence_sha256']
        rows = projected_rows(sample,limit,schema)
        writes = {'per_row': [], 'executemany': []}
        for i in range(3):
            for key in (('per_row','executemany') if i % 2 == 0 else ('executemany','per_row')):
                writes[key].append(measure_writes(Path(directory)/f'{key}{i}.sqlite', rows, key=='executemany'))
    after = source.stat()
    assert reader_hash == hashlib.sha256(reader_path.read_bytes()).hexdigest()
    return {'version':'reader-benchmark-v1','source_records_sampled':count,'sample_content_bytes':byte_count,
            'source_size_mtime_unchanged':(before.st_size,before.st_mtime_ns)==(after.st_size,after.st_mtime_ns),
            'reader_sha256_unchanged':reader_hash,'schema_sha256':schema.sha256,
            'sample_copy_seconds':copy_time,'baseline_reader':baseline,'buffered_reader':buffered,
            'profiled_baseline_reader':profiled,'database_writes':writes,
            'database_median_seconds':{k:statistics.median(r['wall_seconds'] for r in v) for k,v in writes.items()},
            'reader_speedup':baseline['wall_seconds']/buffered['wall_seconds'],
            'validation_equivalent_on_sample':True,
            'limitations':['Same 10000-row prefix reused locally; cached sample, not full-file performance forecast',
                          'Reader timings include identical equivalence digest overhead; profile run reported separately',
                          'Database timings exclude tuple construction and use original unsafe journal settings only for comparison',
                          'Buffered reads may prefetch bytes; logical row/byte results identical; no production change or resume']}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--input',type=Path,required=True)
    p.add_argument('--report',type=Path,required=True)
    args = p.parse_args()
    if args.report.exists() or args.report.resolve()==args.input.resolve():
        p.error('report must be new and distinct from input')
    result = benchmark(args.input)
    with args.report.open('x',encoding='utf-8') as stream:
        json.dump(result,stream,indent=2)
        stream.write('\n')
    print(json.dumps({k:result[k] for k in ('source_records_sampled','sample_content_bytes','reader_speedup',
                                          'database_median_seconds','validation_equivalent_on_sample','source_size_mtime_unchanged')}))


if __name__ == '__main__':
    main()
