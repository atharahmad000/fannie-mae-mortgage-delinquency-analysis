"""Bounded Primary SF reader. See docs/PIPELINE.md; no full-file default exists."""
from __future__ import annotations

import argparse
import codecs
import csv
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
import hashlib
import io
import json
from pathlib import Path
import re
from typing import Iterator

SCHEMA_PATH = Path(__file__).resolve().parents[1] / 'schemas/primary_113.json'
READER_VERSION = 'reader-v1-buffered'
BUFFER_SIZE = 65536
STATES = ('valid', 'empty', 'missing', 'invalid')


@dataclass(frozen=True)
class Schema:
    schema_id: str
    sha256: str
    fields: tuple[dict, ...] = field(repr=False)


@dataclass(frozen=True)
class Cell:
    state: str
    raw: str = field(repr=False)
    value: object = field(repr=False)
    reason: str | None = None
    missing_tokens: int = 0


@dataclass(frozen=True)
class Issue:
    code: str
    position: int | None = None


@dataclass(frozen=True)
class Record:
    line_number: int
    bytes_read: int
    field_count: int | None
    cells: dict[str, Cell] = field(repr=False)
    raw_fields: tuple[str, ...] = field(repr=False)
    issues: tuple[Issue, ...] = ()
    terminal: bool = False
    bom_removed: bool = False

    @property
    def accepted(self) -> bool:
        return not self.issues


def load_schema(path: Path | str = SCHEMA_PATH) -> Schema:
    payload = Path(path).read_bytes()
    document = json.loads(payload)
    fields = document['fields']
    if (document['field_count'] != 113 or document['delimiter'] != '|'
            or document['header'] is not False
            or [f['position'] for f in fields] != list(range(1, 114))
            or len({f['name'] for f in fields}) != 113
            or fields[1]['name'] != 'loan_key' or fields[2]['name'] != 'report_month'
            or sum(f['applicability'] == 'SF' for f in fields) != 72):
        raise ValueError('Invalid provisional schema structure')
    return Schema(document['schema_id'], hashlib.sha256(payload).hexdigest(), tuple(fields))


def parse_month(raw: str) -> date:
    if not re.fullmatch(r'(0[1-9]|1[0-2])[0-9]{4}', raw):
        raise ValueError('invalid_month')
    return date(int(raw[2:]), int(raw[:2]), 1)


def _invalid(raw: str, reason: str) -> Cell:
    return Cell('invalid', raw, None, reason)


def parse_cell(spec: dict, raw: str) -> Cell:
    """No stripping, global NA coercion, imputation or raw values in errors."""
    pos = spec['position']
    if raw == '':
        reason = 'crt_not_applicable' if spec['applicability'] != 'SF' else 'unspecified_blank'
        if pos == 73:
            reason = 'no_mortgage_insurance'
        return Cell('empty', raw, None, reason)
    if spec['applicability'] != 'SF':
        return _invalid(raw, 'crt_only_populated')
    if raw in spec.get('missing_codes', {}):
        return Cell('missing', raw, None, spec['missing_codes'][raw])
    kind, fmt = spec['type'], spec['format']
    try:
        if kind == 'DATE':
            value = parse_month(raw)
        elif kind == 'NUMERIC':
            digits, fractional = re.fullmatch(r'9\.?\(([0-9]+)\)(?:\.([9]+))?', fmt).groups()
            tail = r'(?:\.[0-9]{1,' + str(len(fractional)) + r'})?' if fractional else ''
            if not re.fullmatch(r'[+-]?[0-9]{1,' + digits + r'}' + tail, raw):
                return _invalid(raw, 'numeric_format')
            value = Decimal(raw) if fractional else int(raw)
        else:
            width = int(re.search(r'\(([0-9]+)\)', fmt)[1])
            if len(raw) > width or any(ord(c) < 32 for c in raw):
                return _invalid(raw, 'text_format')
            value = raw
    except ValueError:
        return _invalid(raw, 'invalid_month')

    if 'allowed_codes' in spec and raw not in spec['allowed_codes']:
        return _invalid(raw, 'invalid_code')
    if pos in (2, 32, 33) and not re.fullmatch(r'[0-9]{' + str({2: 12, 32: 5, 33: 3}[pos]) + '}', raw):
        return _invalid(raw, 'digit_string_format')
    if pos == 20 and not 0 <= value <= 97:
        return _invalid(raw, 'primary_ltv_range')
    if pos == 29 and value not in (1, 2, 3, 4):
        return _invalid(raw, 'unit_count_range')
    if pos == 40 and not re.fullmatch(r'[0-9]{2}', raw):
        return _invalid(raw, 'delinquency_code')
    if pos == 41:
        if not re.fullmatch(r'(?:[0-9]{2}|XX){24}', raw):
            return _invalid(raw, 'history_format')
        tokens = tuple(None if raw[i:i+2] == 'XX' else int(raw[i:i+2]) for i in range(0, 48, 2))
        missing = tokens.count(None)
        return Cell('missing' if missing == 24 else 'valid', raw, tokens,
                    'all_history_unknown' if missing == 24 else None, missing)
    return Cell('valid', raw, value)


def iter_records(input_path: Path | str, *, max_rows: int, schema: Schema | None = None,
                 encoding: str = 'utf-8', max_record_bytes: int = 65536) -> Iterator[Record]:
    """Yield every examined physical record, including rejects; limit counts rejects.

    An oversized line yields one terminal reject and stops without draining it.
    Consumer owns sensitive raw_fields/cells; close the iterator after early exit.
    """
    if type(max_rows) is not int or max_rows < 0:
        raise ValueError('max_rows must be a nonnegative integer')
    if type(max_record_bytes) is not int or max_record_bytes < 1:
        raise ValueError('max_record_bytes must be a positive integer')
    if codecs.lookup(encoding).name not in ('utf-8', 'ascii', 'iso8859-1', 'cp1252'):
        raise ValueError('Unsupported line-safe encoding')
    schema = schema or load_schema()
    if max_rows == 0:
        return
    with Path(input_path).open('rb', buffering=0) as raw:
        with io.BufferedReader(raw, buffer_size=BUFFER_SIZE) as stream:
            yield from _iter_stream(stream, max_rows=max_rows, schema=schema,
                                    encoding=encoding, max_record_bytes=max_record_bytes)


def _iter_stream(stream, *, max_rows, schema, encoding='utf-8',
                 max_record_bytes=65536, start_line=0):
    """Internal shared parser; caller owns a buffered stream and logical position.

    Public iter_records keeps its original interface. Buffer prefetch does not
    constitute parsed records; bytes_read measures logical consumed bytes.
    """
    for line_number in range(start_line + 1, start_line + max_rows + 1):
        data = stream.readline(max_record_bytes + 1)
        if not data:
            break
        nbytes = len(data)
        if nbytes > max_record_bytes:
            yield Record(line_number, nbytes, None, {}, (), (Issue('record_too_large'),), True)
            return
        bom = line_number == 1 and data.startswith(codecs.BOM_UTF8) and codecs.lookup(encoding).name == 'utf-8'
        if bom:
            data = data[len(codecs.BOM_UTF8):]
        try:
            text = data.decode(encoding, errors='strict').removesuffix('\n').removesuffix('\r')
        except UnicodeDecodeError:
            yield Record(line_number, nbytes, None, {}, (), (Issue('decode_error'),))
            continue
        try:
            raw = tuple(next(csv.reader([text], delimiter='|', quoting=csv.QUOTE_NONE, strict=True)))
        except csv.Error:
            yield Record(line_number, nbytes, None, {}, (), (Issue('record_syntax'),))
            continue
        if len(raw) != 113:
            yield Record(line_number, nbytes, len(raw), {}, raw, (Issue('row_width'),), bom_removed=bom)
            continue
        cells, issues = {}, []
        for spec, token in zip(schema.fields, raw):
            cell = parse_cell(spec, token)
            cells[spec['name']] = cell
            if cell.state == 'invalid':
                issues.append(Issue(cell.reason, spec['position']))
            elif spec.get('required_for_reader') and cell.state != 'valid':
                issues.append(Issue('required_empty_or_missing', spec['position']))
        reporting = cells['report_month']
        if reporting.state == 'valid':
            for spec in schema.fields:
                cell = cells[spec['name']]
                if cell.state != 'valid':
                    continue
                month = reporting.value.isoformat()[:7]
                if ((spec.get('populated_from') and month < spec['populated_from']) or
                        (spec.get('not_populated_from') and month >= spec['not_populated_from'])):
                    cells[spec['name']] = _invalid(cell.raw, 'outside_disclosure_period')
                    issues.append(Issue('outside_disclosure_period', spec['position']))
        yield Record(line_number, nbytes, len(raw), cells, raw, tuple(issues), bom_removed=bom)


def sample_quality(input_path: Path | str, *, max_rows: int, encoding: str = 'utf-8',
                   max_record_bytes: int = 65536) -> dict:
    """Aggregate diagnostics only. Never retains IDs, rows or borrower values."""
    schema = load_schema()
    path = Path(input_path)
    before = path.stat()
    rows = accepted = rejected = byte_count = mapped = bom_count = 0
    terminal = False
    widths, errors, examples = Counter(), Counter(), []
    by_field = {f['name']: Counter({s: 0 for s in STATES}) for f in schema.fields}
    unknown_history_tokens = partial_history_rows = 0
    for record in iter_records(path, max_rows=max_rows, schema=schema, encoding=encoding,
                               max_record_bytes=max_record_bytes):
        rows += 1
        byte_count += record.bytes_read
        bom_count += record.bom_removed
        accepted += record.accepted
        rejected += not record.accepted
        mapped += bool(record.cells)
        widths[str(record.field_count) if record.field_count is not None else 'unparsed'] += 1
        for name, cell in record.cells.items():
            by_field[name][cell.state] += 1
            unknown_history_tokens += cell.missing_tokens
            partial_history_rows += name == 'payment_history' and cell.state == 'valid' and cell.missing_tokens > 0
        errors.update(issue.code for issue in record.issues)
        if record.issues and len(examples) < 5:
            examples.append({'line_number': record.line_number,
                             'issues': [{'code': i.code, 'position': i.position} for i in record.issues]})
        terminal = record.terminal
    after = path.stat()
    unchanged = (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns)
    stop = 'record_too_large' if terminal else 'row_limit_eof_unchecked' if rows == max_rows else 'eof'
    return {
        'reader_version': READER_VERSION, 'schema_id': schema.schema_id, 'schema_sha256': schema.sha256,
        'max_rows': max_rows, 'encoding': encoding, 'max_record_bytes': max_record_bytes,
        'source_bytes': before.st_size, 'source_mtime_ns': before.st_mtime_ns,
        'source_size_mtime_unchanged': unchanged, 'records_examined': rows,
        'accepted_records': accepted, 'rejected_records': rejected, 'mapped_records': mapped,
        'content_bytes_read': byte_count, 'stop_reason': stop, 'field_count_histogram': dict(widths),
        'issue_counts': dict(errors), 'rejected_examples': examples,
        'field_states': {k: dict(v) for k, v in by_field.items()},
        'unknown_history_tokens': unknown_history_tokens, 'partial_history_records': partial_history_rows,
        'bom_records': bom_count, 'quality_pass': not rejected and unchanged and rows > 0,
        'scope': 'bounded prefix only; no cohort, completeness, economic-domain or publication certification',
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', required=True, type=Path)
    parser.add_argument('--max-rows', type=int, default=1000)
    parser.add_argument('--encoding', default='utf-8')
    parser.add_argument('--max-record-bytes', type=int, default=65536)
    parser.add_argument('--report', type=Path, help='Write aggregate JSON to a NEW file; never overwrite')
    args = parser.parse_args()
    if args.report and (args.report.resolve() == args.input.resolve() or args.report.exists()):
        parser.error('Report destination must be a new file distinct from input')
    try:
        report = sample_quality(args.input, max_rows=args.max_rows, encoding=args.encoding,
                                max_record_bytes=args.max_record_bytes)
        if args.report:
            with args.report.open('x', encoding='utf-8') as output:
                json.dump(report, output, indent=2)
                output.write('\n')
    except (OSError, ValueError, LookupError) as exc:
        parser.exit(2, 'Reader failed (' + type(exc).__name__ + '); no record values logged.\n')
    summary_keys = ('reader_version', 'records_examined', 'accepted_records', 'rejected_records',
                    'content_bytes_read', 'stop_reason', 'field_count_histogram', 'issue_counts',
                    'source_size_mtime_unchanged', 'quality_pass')
    print(json.dumps({k: report[k] for k in summary_keys}, sort_keys=True))
    return 0 if report['quality_pass'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
