import unittest
from collections import Counter
from src.delinquency_metrics import R
from src.segment_analysis import outcome,band,tally,finish

def row(m,d=0,z=None):
    return R(m+1,'synthetic',m,0,0,m,z,m if z else None,d,10000,'valid','valid')

class SegmentTests(unittest.TestCase):
    def test_window_starts_after_baseline(self):
        self.assertEqual(outcome([row(i,1 if i==6 else 0) for i in range(7)],6),'event')
        self.assertEqual(outcome([row(i,1 if i==7 else 0) for i in range(8)],6),'event_free')
        self.assertEqual(outcome([row(0,1)],6),'excluded_baseline_delinquent')

    def test_exits_compete_and_absence_censors(self):
        self.assertEqual(outcome([row(0),row(1,0,'01')],6),'exit')
        self.assertEqual(outcome([row(0),row(1)],6),'censored')
        self.assertEqual(outcome([row(0),row(2,1)],6),'censored')
        self.assertEqual(outcome([row(0),row(1,None)],6),'censored')

    def test_event_absorbs_later_exit_and_tie(self):
        self.assertEqual(outcome([row(0),row(1,1),row(2,0,'01')],6),'event')
        self.assertEqual(outcome([row(0),row(1,1,'06')],6),'event')

    def test_bands_and_missing_codes(self):
        for f,x,want in [('fico','659','300-659'),('fico','660','660-699'),('fico','780','780-850'),('fico','999','Invalid'),('ltv','80','0-80'),('ltv','81','81-90'),('dti','43','37-43'),('dti','44','44-50'),('dti','','Missing'),('occupancy','U','Unknown'),('purpose','U','Refinance unspecified')]:
            self.assertEqual(band(f,x),want)

    def test_exclusions_and_competing_denominator(self):
        c=Counter()
        for out in ['event','exit','event_free','excluded_baseline_delinquent']: tally(c,out,False)
        self.assertEqual(c['eligible'],3)
        self.assertAlmostEqual(finish(c)['rate_pct'],100/3)
        tally(c,'censored',False)
        self.assertIsNone(finish(c)['rate_pct'])

if __name__=='__main__': unittest.main()
