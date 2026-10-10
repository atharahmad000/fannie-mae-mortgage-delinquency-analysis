from collections import Counter
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from src.delinquency_metrics import (R,stock,transition,finish_stock,finish_transition,new_incidence,
                                  incidence,finish_incidence,parse_status,parse_balance,extract,analyze)
from src.coverage_audit import audit
from src.loan_reader import load_schema


def row(m=0,d=0,bal=10000,**kwargs):
    values=dict(line=m+1,k='synthetic',m=24300+m,o=24299,fp=24300,age=m,
                z=None,zm=None,d=d,bal=bal,ds='valid' if d is not None else 'missing',bs='valid')
    values.update(kwargs)
    return R(**values)


class FinanceTests(unittest.TestCase):
    def test_count_and_balance_weighted_denominators(self):
        c=Counter()
        stock(c,row(7,1,30000),24300)
        stock(c,row(7,0,10000),24300)
        stock(c,row(7,1,99999,z='01',zm=24307),24300)
        r=finish_stock(c)
        self.assertEqual(r['count_rate_30plus_pct'],50)
        self.assertEqual(r['weighted_rate_30plus_pct'],75)
        self.assertEqual(r['balance_denominator_cents'],40000)
        self.assertEqual(r['excluded_removal_records'],1)

    def test_observed_rounding_boundary_excludes_age_six(self):
        c=Counter()
        stock(c,row(6,1,30000000),24300)
        stock(c,row(7,0,29912345),24300)
        self.assertEqual(c['weight_excluded_potential_masking'],1)
        self.assertEqual(c['weighted_eligible_loans'],1)
        self.assertEqual(finish_stock(c)['weighted_rate_30plus_pct'],0)

    def test_masking_missing_invalid_and_anomalies_are_explicit(self):
        c=Counter()
        stock(c,row(0,0,0),24300)
        stock(c,row(7,None),24300)
        stock(c,row(7,0,None,bs='empty'),24300)
        stock(c,row(7,0,0),24300)
        stock(c,row(7,0),24300,True)
        r=finish_stock(c)
        self.assertEqual(r['count_denominator'],4)
        self.assertIsNone(r['weighted_rate_30plus_pct'])
        self.assertEqual(r['weight_excluded_potential_masking'],1)
        self.assertEqual(r['excluded_status_missing'],1)
        self.assertEqual(r['weight_excluded_balance_empty'],1)
        self.assertEqual(r['weight_excluded_nonpositive_balance'],1)
        self.assertEqual(r['weight_excluded_date_age_anomaly'],1)

    def test_transition_requires_consecutive_known_nonexit_months(self):
        c=Counter()
        transition(c,row(),row(1,2),24312)
        transition(c,row(),row(2,1),24312)
        transition(c,row(),row(1,0,z='01',zm=24301),24312)
        transition(c,row(),row(1,None),24312)
        r=finish_transition(c)
        self.assertEqual(r['transition_denominator'],1)
        self.assertEqual(r['transition_rate_pct'],100)
        self.assertEqual(r['excluded_no_consecutive_destination'],1)
        self.assertEqual(r['excluded_destination_exit'],1)

    def test_competing_risk_without_censoring(self):
        b=new_incidence()
        for rows in ([row(),row(1,1)],[row(),row(1,0,z='01',zm=24301)],
                     [row(),row(1),row(2,1)],[row(),row(1),row(2)]):
            incidence(b,rows,2)
        r=finish_incidence(b,2)
        self.assertEqual(r['counts']['baseline_current_eligible'],4)
        self.assertEqual(r['competing_risk_30plus_incidence_pct'],50)
        self.assertEqual(r['competing_exit_incidence_pct'],25)

    def test_censoring_changes_risk_set_not_negative_label(self):
        b=new_incidence()
        for rows in ([row(),row(1,1)],[row(),row(1,0,z='01',zm=24301)],
                     [row(),row(1),row(2,1)],[row(),row(1)]):
            incidence(b,rows,2)
        r=finish_incidence(b,2)
        self.assertEqual(r['first_entry_observed_fraction_pct'],50)
        self.assertEqual(r['competing_risk_30plus_incidence_pct'],75)
        self.assertEqual(r['counts']['censored_missing_month_or_cutoff'],1)

    def test_baseline_prevalence_and_exit_tie_sensitivity(self):
        b=new_incidence()
        incidence(b,[row(d=1),row(1,1)],1)
        self.assertEqual(b['counts']['excluded_prevalent_30plus_at_baseline'],1)
        x,y=new_incidence(),new_incidence()
        rows=[row(),row(1,1,z='06',zm=24301)]
        incidence(x,rows,1)
        incidence(y,rows,1,exit_first=True)
        self.assertEqual(finish_incidence(x,1)['competing_risk_30plus_incidence_pct'],100)
        self.assertEqual(finish_incidence(y,1)['competing_risk_30plus_incidence_pct'],0)

    def test_unobserved_horizon_is_not_zero_incidence(self):
        b=new_incidence()
        incidence(b,[row()],6)
        self.assertIsNone(finish_incidence(b,6)['competing_risk_30plus_incidence_pct'])

    def test_status_and_exact_cents(self):
        self.assertEqual(parse_status('00'),(0,'valid'))
        self.assertEqual(parse_status('99'),(99,'valid'))
        self.assertEqual(parse_status('XX'),(None,'missing'))
        self.assertEqual(parse_status(''),(None,'empty'))
        self.assertEqual(parse_status('bad'),(None,'invalid'))
        self.assertEqual(parse_balance('123.45'),(12345,'valid'))
        self.assertEqual(parse_balance('-1'),(None,'invalid'))
        self.assertEqual(parse_balance('NaN'),(None,'invalid'))

    def test_extraction_reconciles_audit_and_anomaly_isolation(self):
        with tempfile.TemporaryDirectory() as d:
            d=Path(d)
            source=d/'sample.csv'
            schema=load_schema()
            data=[]
            for i in range(8):
                values={'loan_key':'000000000001','report_month':f'{i+1:02}2025','origination_month':'122024',
                        'first_payment_month':'012025','loan_age':str(i),'delinquency':'01' if i==6 else '00',
                        'current_balance':'100.00'}
                if i==7:
                    values['first_payment_month']='022025'
                data.append('|'.join(values.get(f['name'],'') for f in schema.fields))
            source.write_text('\n'.join(data)+'\n')
            audit(source,checkpoint_path=d/'audit.sqlite')
            p=extract(source,d/'audit.sqlite',d/'panel.sqlite')
            self.assertEqual(p['records'],8)
            r=analyze(d/'panel.sqlite')
            self.assertEqual(r['date_age_anomalies']['union_date_age_anomaly_loans'],1)
            self.assertEqual(r['monthly']['2025-07']['count_rate_30plus_pct'],100)
            self.assertIsNone(r['monthly']['2025-07']['weighted_rate_30plus_pct'])
            self.assertEqual(r['incidence']['all|6']['competing_risk_30plus_incidence_pct'],100)
            self.assertEqual(r['incidence']['clean_dates|6']['counts']['excluded_date_age_anomaly'],1)


if __name__=='__main__':
    unittest.main()
