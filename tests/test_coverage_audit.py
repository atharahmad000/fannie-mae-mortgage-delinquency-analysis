"""Synthetic-only coverage-audit checks; no real dataset access."""
import json
from pathlib import Path
import tempfile
import unittest

from src.coverage_audit import audit
from src.loan_reader import load_schema


def row(**changes):
    values = dict(loan_key='000000000001', report_month='012025',
                  origination_month='122024', first_payment_month='012025',
                  loan_age='0', payment_history='XX'*23+'00', delinquency='00')
    values.update(changes)
    return '|'.join(values.get(f['name'], '') for f in load_schema().fields)


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)/'input.csv'

    def run_audit(self, rows, **options):
        self.path.write_text('\n'.join(rows)+'\n', encoding='utf-8')
        before = self.path.read_bytes()
        result = audit(self.path, temp_parent=self.temp.name, **options)
        self.assertEqual(before, self.path.read_bytes())
        self.assertEqual(list(Path(self.temp.name).iterdir()), [self.path])
        self.assertNotIn('000000000001', json.dumps(result))
        return result

    def test_full_scan_counts_and_complete_window_unsorted(self):
        r = self.run_audit([row(report_month=f'{m:02}2025', loan_age=str(m-1)) for m in (3,1,2)])
        self.assertTrue(r['scan_complete'])
        self.assertEqual(r['counts']['total_records'], 3)
        self.assertEqual(r['loans']['counts']['distinct_loans'], 1)
        self.assertEqual(r['loans']['counts']['loan_age_progression_mismatches'], 0)
        self.assertEqual(r['loans']['first_payment_windows']['3']['complete'], 1)
        self.assertEqual(r['loans']['first_payment_windows']['6']['insufficient_end_coverage'], 1)

    def test_duplicates_and_internal_gap(self):
        r = self.run_audit([row(), row(), row(loan_age='8'), row(report_month='032025')])
        c = r['loans']['counts']
        self.assertEqual(c['duplicate_excess_records'], 2)
        self.assertEqual(c['duplicate_loan_month_groups'], 1)
        self.assertEqual(c['duplicate_records_differing_from_first'], 1)
        self.assertEqual(c['missing_internal_loan_months'], 1)
        self.assertEqual(r['loans']['first_payment_windows']['3']['missing_window_month'], 1)

    def test_documented_exit_and_unexplained_early_end(self):
        r = self.run_audit([row(payment_history='', zero_balance_reason='01', zero_balance_month='012025'),
                            row(loan_key='000000000002'),
                            row(loan_key='000000000003', report_month='032025')])
        c = r['loans']['counts']
        self.assertEqual(c['early_ends_with_dated_removal_evidence'], 1)
        self.assertEqual(c['early_ends_without_dated_removal_evidence'], 1)
        self.assertEqual(c['empty_history_with_dated_removal_evidence'], 1)
        self.assertEqual(r['loans']['first_payment_windows']['3']['removal_on_or_before_window_end'], 1)

    def test_unknown_tokens_position_and_empty_history(self):
        r = self.run_audit([row(payment_history='XX'*24, delinquency='XX'),
                            row(report_month='022025', payment_history='')])
        c = r['loans']['counts']
        self.assertEqual(c['unknown_history_tokens_before_first_observation'], 23)
        self.assertEqual(c['unknown_history_tokens_within_observed_span'], 1)
        self.assertEqual(c['empty_history_without_dated_removal_evidence'], 1)
        self.assertEqual(r['field_states']['delinquency']['missing'], 1)
        self.assertEqual(r['payment_history']['valid_token_slots'], 24)

    def test_invalid_rows_are_not_silently_discarded(self):
        r = self.run_audit(['a|b', row(report_month='132025'), row(loan_key='', dti='abc')])
        self.assertEqual(r['counts']['total_records'], 3)
        self.assertEqual(r['counts']['rejected_records'], 3)
        self.assertEqual(r['counts']['unmapped_records'], 1)
        self.assertEqual(r['counts']['records_without_valid_identifier'], 1)
        self.assertEqual(r['loans']['counts']['distinct_loans'], 1)
        self.assertEqual(r['loans']['counts']['loans_without_valid_report_month'], 1)

    def test_bounded_limit_is_not_complete(self):
        r = self.run_audit([row(), row()], max_rows=1)
        self.assertEqual(r['counts']['total_records'], 1)
        self.assertFalse(r['scan_complete'])
        self.assertEqual(r['stop_reason'], 'row_limit_eof_unchecked')

    def test_unexpected_dates_and_history_mismatch(self):
        r = self.run_audit([row(report_month='122024', origination_month='012025',
                               first_payment_month='112024', zero_balance_month='022025',
                               payment_history='00'*24, delinquency='01')])
        for name in ('report_outside_expected_2025_01_to_2026_03','origination_after_reporting',
                     'first_payment_before_origination','zero_balance_date_after_reporting',
                     'removal_date_without_valid_code'):
            self.assertEqual(r['temporal_checks'][name], 1)
        self.assertEqual(r['payment_history']['latest_token_mismatches'], 1)

    def test_horizon_exclusion_unknown_and_duplicate(self):
        rows = [row(report_month=f'{m:02}2025', delinquency='XX') for m in (1,2,3)]
        r = self.run_audit(rows)
        self.assertEqual(r['loans']['first_payment_windows']['3']['unknown_or_empty_current_status'], 1)
        r = self.run_audit(rows+[rows[0]])
        self.assertEqual(r['loans']['first_payment_windows']['3']['duplicate_window_month'], 1)

    def test_left_truncation_and_changing_anchor(self):
        r = self.run_audit([row(report_month='022025')])
        self.assertEqual(r['loans']['first_payment_windows']['3']['left_truncated'], 1)
        r = self.run_audit([row(), row(report_month='022025', first_payment_month='022025')])
        self.assertEqual(r['loans']['first_payment_windows']['3']['missing_or_changing_first_payment_anchor'], 1)

    def test_terminal_oversize_prevents_complete_claim(self):
        r = self.run_audit(['x'*65537])
        self.assertFalse(r['scan_complete'])
        self.assertEqual(r['stop_reason'], 'reader_terminal')


if __name__ == '__main__':
    unittest.main()
