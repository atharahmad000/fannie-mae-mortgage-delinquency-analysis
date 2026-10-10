import unittest
from src.dashboard_export import safe_segment,shield,shift,end_month

class HandoffTests(unittest.TestCase):
    def test_disclosure_boundaries(self):
        self.assertFalse(safe_segment(99,20))
        self.assertFalse(safe_segment(100,4))
        self.assertFalse(safe_segment(100,96))
        self.assertTrue(safe_segment(100,5))

    def test_secondary_suppression_removes_counts_and_reference(self):
        r=dict(numerator=20,denominator=1000,eligible_loans=1000,competing_exits=40,baseline_excluded=2,reference_numerator=50,reference_denominator=2000,status='Available')
        shield(r,secondary=True)
        self.assertEqual(r['status'],'Suppressed')
        for k in ['numerator','denominator','eligible_loans','competing_exits','baseline_excluded','reference_numerator','reference_denominator']:
            self.assertIsNone(r[k])

    def test_safe_cell_remains_exact(self):
        r=dict(numerator=9,denominator=400,status='Available')
        self.assertEqual(shield(r),dict(numerator=9,denominator=400,status='Available'))

    def test_period_rollover(self):
        self.assertEqual(shift('2025-03',12),'2026-03-01')
        self.assertEqual(end_month('2026-02-01'),'2026-02-28')
        self.assertEqual(shift('2025-12',1),'2026-01-01')

if __name__=='__main__': unittest.main()
