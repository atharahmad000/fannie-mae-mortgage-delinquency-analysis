"""Synthetic-only targeted tests. Never opens the real dataset."""
import codecs
from datetime import date
from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from src.loan_reader import iter_records, load_schema, sample_quality


def synthetic(**changes):
    row = [''] * 113
    baseline = {'loan_key': '000000000001', 'report_month': '012025',
                'original_rate': '6.125', 'original_balance': '123000.00',
                'original_term': '360', 'loan_age': '-1', 'amortization': 'FRM',
                'delinquency': '00', 'payment_history': '00' * 24, 'deferral_modification': '7'}
    baseline.update(changes)
    positions = {f['name']: f['position'] for f in load_schema().fields}
    for name, value in baseline.items():
        row[positions[name] - 1] = value
    return '|'.join(row)


class ReaderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'synthetic.csv'

    def write(self, text):
        self.path.write_bytes(text.encode('utf-8') if isinstance(text, str) else text)

    def records(self, **kwargs):
        return list(iter_records(self.path, max_rows=kwargs.pop('max_rows', 10), **kwargs))

    def test_typed_values_preserve_identifier_and_precision(self):
        self.write(synthetic())
        record = self.records()[0]
        self.assertTrue(record.accepted)
        self.assertEqual(record.cells['loan_key'].value, '000000000001')
        self.assertEqual(record.cells['report_month'].value, date(2025, 1, 1))
        self.assertEqual(record.cells['original_rate'].value, Decimal('6.125'))
        self.assertEqual(record.cells['original_term'].value, 360)
        self.assertEqual(record.cells['loan_age'].value, -1)

    def test_empty_missing_and_invalid_are_distinct(self):
        self.write(synthetic(dti='', delinquency='XX', original_rate='NaN'))
        record = self.records()[0]
        self.assertEqual(record.cells['dti'].state, 'empty')
        self.assertEqual(record.cells['delinquency'].state, 'missing')
        self.assertEqual(record.cells['delinquency'].raw, 'XX')
        self.assertEqual(record.cells['original_rate'].state, 'invalid')
        self.assertFalse(record.accepted)

    def test_missing_codes_are_field_specific(self):
        self.write(synthetic(dti='XX', delinquency='00', purpose='U', occupancy='U', msa_msda='00000'))
        cells = self.records()[0].cells
        self.assertEqual(cells['dti'].state, 'invalid')
        self.assertEqual(cells['delinquency'].state, 'valid')
        self.assertEqual(cells['purpose'].state, 'valid')
        self.assertEqual(cells['occupancy'].state, 'missing')
        self.assertEqual(cells['msa_msda'].reason, 'outside_designated_metro')

    def test_partial_and_all_unknown_history_keep_tokens(self):
        self.write(synthetic(payment_history='XX' + '00' * 23) + '\n' +
                   synthetic(payment_history='XX' * 24))
        a, b = self.records()
        self.assertEqual(a.cells['payment_history'].state, 'valid')
        self.assertIsNone(a.cells['payment_history'].value[0])
        self.assertEqual(a.cells['payment_history'].value[-1], 0)
        self.assertEqual(b.cells['payment_history'].state, 'missing')
        report = sample_quality(self.path, max_rows=2)
        self.assertEqual(report['unknown_history_tokens'], 25)
        self.assertEqual(report['partial_history_records'], 1)

    def test_invalid_calendar_months(self):
        for value in ('132025', '002025', '0125', '010000', '01/2025', ' 012025'):
            with self.subTest(value=value):
                self.write(synthetic(report_month=value))
                record = self.records()[0]
                self.assertFalse(record.accepted)
                self.assertEqual(record.cells['report_month'].state, 'invalid')

    def test_empty_required_keeps_empty_state_and_rejects(self):
        self.write(synthetic(loan_key='', report_month=''))
        record = self.records()[0]
        self.assertEqual(record.cells['loan_key'].state, 'empty')
        self.assertEqual(len(record.issues), 2)
        self.assertFalse(record.accepted)

    def test_bad_delimiter_is_visible_and_next_row_is_read(self):
        self.write(synthetic().replace('|', ',') + '\n' + synthetic())
        a, b = self.records()
        self.assertEqual(a.field_count, 1)
        self.assertEqual(a.issues[0].code, 'row_width')
        self.assertEqual(b.line_number, 2)
        self.assertTrue(b.accepted)

    def test_width_112_114_and_empty_lines_are_not_dropped(self):
        fields = synthetic().split('|')
        self.write('|'.join(fields[:-1]) + '\n' + synthetic() + '|\n\n')
        records = self.records()
        self.assertEqual([r.field_count for r in records], [112, 114, 0])
        self.assertTrue(all(not r.accepted for r in records))

    def test_limit_counts_rejects_without_peeking_next_row(self):
        first = 'bad\n' + synthetic() + '\n'
        self.write(first.encode() + b'\xff\xff\xff\n')
        report = sample_quality(self.path, max_rows=2)
        self.assertEqual(report['records_examined'], 2)
        self.assertEqual(report['rejected_records'], 1)
        self.assertEqual(report['content_bytes_read'], len(first.encode()))
        self.assertEqual(report['stop_reason'], 'row_limit_eof_unchecked')
        self.assertNotIn('decode_error', report['issue_counts'])

    def test_zero_and_invalid_limits(self):
        self.write(synthetic())
        self.assertEqual(self.records(max_rows=0), [])
        for value in (-1, None, True, 1.5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.records(max_rows=value)

    def test_no_newline_crlf_and_bom(self):
        self.write(codecs.BOM_UTF8 + (synthetic() + '\r\n' + synthetic()).encode())
        records = self.records()
        self.assertEqual(len(records), 2)
        self.assertTrue(records[0].bom_removed)
        self.assertTrue(all(r.accepted for r in records))

    def test_bad_utf8_visible_and_configurable_encoding(self):
        self.write(synthetic(seller='Synthetic Caf\u00e9').encode('cp1252'))
        self.assertEqual(self.records()[0].issues[0].code, 'decode_error')
        self.assertTrue(self.records(encoding='cp1252')[0].accepted)
        with self.assertRaises(ValueError):
            self.records(encoding='utf-16')

    def test_oversized_record_stops_without_draining(self):
        self.write(b'x' * 1000 + b'\n' + synthetic().encode())
        records = self.records(max_record_bytes=32)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].bytes_read, 33)
        self.assertTrue(records[0].terminal)
        self.assertEqual(records[0].issues[0].code, 'record_too_large')

    def test_crt_population_and_disclosure_cutovers(self):
        self.write(synthetic(pool_reference='TEST', origination_classic_fico='700'))
        record = self.records()[0]
        self.assertEqual(record.cells['pool_reference'].reason, 'crt_only_populated')
        self.assertEqual(record.cells['origination_classic_fico'].reason, 'outside_disclosure_period')
        self.write(synthetic(report_month='032026', borrower_original_score='700'))
        self.assertEqual(self.records()[0].cells['borrower_original_score'].reason, 'outside_disclosure_period')

    def test_numeric_capacity_and_documented_domains(self):
        cases = {'original_rate': '100.000', 'dti': '100', 'original_ltv': '98',
                 'unit_count': '5', 'zero_balance_reason': '97', 'amortization': 'ARM'}
        for key, value in cases.items():
            with self.subTest(key=key):
                self.write(synthetic(**{key: value}))
                self.assertEqual(self.records()[0].cells[key].state, 'invalid')
        self.write(synthetic(dti='99', borrower_original_score='999'))
        self.assertTrue(self.records()[0].accepted)  # No undocumented economic limits invented.

    def test_no_global_whitespace_or_na_coercion(self):
        self.write(synthetic(dti='NA', original_term=' 360'))
        record = self.records()[0]
        self.assertEqual(record.cells['dti'].state, 'invalid')
        self.assertEqual(record.cells['original_term'].raw, ' 360')

    def test_commas_and_literal_quotes_in_names_do_not_shift_fields(self):
        self.write(synthetic(seller='Synthetic, "Example" LLC'))
        record = self.records()[0]
        self.assertEqual(record.field_count, 113)
        self.assertTrue(record.accepted)

    def test_reports_and_repr_do_not_expose_identifiers_or_values(self):
        self.write(synthetic(loan_key='000009876543', seller='PRIVATE_SYNTHETIC_MARKER', dti='BAD_VALUE'))
        record = self.records()[0]
        output = json.dumps(sample_quality(self.path, max_rows=1)) + repr(record) + repr(record.cells)
        for secret in ('000009876543', 'PRIVATE_SYNTHETIC_MARKER', 'BAD_VALUE'):
            self.assertNotIn(secret, output)

    def test_report_totals_and_input_unchanged(self):
        self.write(synthetic() + '\n' + synthetic(delinquency='XX') + '\nwrong\n')
        before = self.path.read_bytes()
        report = sample_quality(self.path, max_rows=10)
        self.assertEqual(report['records_examined'], 3)
        self.assertEqual(report['accepted_records'], 2)
        self.assertEqual(report['rejected_records'], 1)
        self.assertEqual(report['mapped_records'], 2)
        self.assertEqual(report['field_states']['delinquency']['missing'], 1)
        self.assertTrue(all(sum(v.values()) == 2 for v in report['field_states'].values()))
        self.assertEqual(report['stop_reason'], 'eof')
        self.assertEqual(self.path.read_bytes(), before)

    def test_empty_file_is_not_a_quality_pass(self):
        self.write('')
        report = sample_quality(self.path, max_rows=10)
        self.assertEqual(report['records_examined'], 0)
        self.assertFalse(report['quality_pass'])

    def test_cli_prevents_overwriting_input_or_existing_report(self):
        self.write(synthetic())
        script = Path(__file__).resolve().parents[1] / 'src/loan_reader.py'
        command = [sys.executable, '-B', str(script), '--input', str(self.path), '--max-rows', '1']
        original = self.path.read_bytes()
        result = subprocess.run(command + ['--report', str(self.path)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.path.read_bytes(), original)
        output = Path(self.temp.name) / 'quality.json'
        result = subprocess.run(command + ['--report', str(output)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0)
        self.assertTrue(json.loads(output.read_text())['quality_pass'])
        result = subprocess.run(command + ['--report', str(output)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)


if __name__ == '__main__':
    unittest.main()
