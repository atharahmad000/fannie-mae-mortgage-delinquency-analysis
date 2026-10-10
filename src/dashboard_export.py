"""Aggregate Power BI export: saved aggregates plus one missing interaction table."""
import csv
import json
from collections import Counter, defaultdict
from pathlib import Path
from contextlib import closing
import sqlite3
import calendar
try:
    from .paths import DATA_FILE, WORK_DIR, REPORT_DIR
except ImportError:
    from paths import DATA_FILE, WORK_DIR, REPORT_DIR

OUT=WORK_DIR/'dashboard_export'
VERSION='export-v1'
FACT_FIELDS=['row_id','slice_key','report_month','first_observed_month','period_start','period_end','data_as_of_date','horizon_months','numerator','denominator','eligible_loans','competing_exits','baseline_excluded','reference_numerator','reference_denominator','missingness','other_exclusions','status','display_note']
DIM_FIELDS=['slice_key','family','metric','scope','attribute','segment','fico_band','ltv_band','unit','definition','reference_label','display_order','version']

def end_month(s):
    y,m=map(int,s.split('-')[:2]); return f'{y:04d}-{m:02d}-{calendar.monthrange(y,m)[1]:02d}'

def shift(s,n):
    y,m=map(int,s.split('-')[:2]); t=y*12+m-1+n
    return f'{t//12:04d}-{t%12+1:02d}-01'

def safe_segment(n,e):
    return n>=100 and e>=5 and n-e>=5

def shield(row,secondary=False):
    if secondary or not safe_segment(row['denominator'],row['numerator']):
        for k in ['numerator','denominator','eligible_loans','competing_exits','baseline_excluded','reference_numerator','reference_denominator']: row[k]=None
        row['status']='Suppressed'
        row['display_note']='Primary or complementary suppression; not zero. No values in tooltip/export.'
    return row

def build(metrics_report,segment_report,mix,interactions):
    facts=[]; dims={}
    def add(key,family,metric,segment,n,d,*,scope='Quarter',attribute='',unit='loans',definition='',reference='',refn=None,refd=None,report='',first='',start='2025-02-01',end='2025-09-30',h=6,eligible=None,exits=None,excluded=None,missing='None observed',other='',status='Available',note='',fico='',ltv='',suppress=False,secondary=False):
        if key not in dims:
            dims[key]=dict(zip(DIM_FIELDS,[key,family,metric,scope,attribute,segment,fico,ltv,unit,definition,reference,len(dims)+1,VERSION]))
        row=dict(zip(FACT_FIELDS,[f'R{len(facts)+1:03d}',key,report,first,start,end,'2026-03-31',h,n,d,eligible if eligible is not None else d,exits,excluded,refn,refd,missing,other,status,note]))
        if suppress: shield(row,secondary)
        facts.append(row)
    incidence='First reported 30+ in months 1..H after initially current first observation (month 0); exits compete; zero unexplained censoring. Descriptive, not causal/predictive.'
    for m,c in metrics_report['monthly'].items():
        common=dict(scope='Reporting month',report=m+'-01',start=m+'-01',end=end_month(m),h=0,missing='Delinquency/balance missing or invalid: 0')
        add('MONTHLY_COUNT','Monthly','MonthlyCount','Outstanding loan-count delinquency',c['count_numerator_30plus'],c['count_denominator'],definition='Known status 01..99 / known-status unremoved loans in this reporting month.',other=f"Removal records excluded: {c.get('excluded_removal_records',0)}",**common)
        wn=c.get('weighted_eligible_loans',0)
        add('MONTHLY_UPB','Monthly','MonthlyUPB','Balance-weighted delinquency',c.get('balance_numerator_30plus_cents',0) if wn else None,c.get('balance_denominator_cents',0) if wn else None,unit='USD cents',eligible=wn,
            definition='Delinquent / eligible current UPB; excludes removed, date-age anomalies, first six observed months, age<=6, invalid/nonpositive balances.',status='Available' if wn else 'Unavailable',other=f"Additional balance-screen exclusions: {c['count_denominator']-wn}",note='Selective balance subset before November 2025; no unmask certification.' if wn else 'No eligible unmasked UPB; never display as zero risk.',**common)
        t=metrics_report['transitions_by_origin_month'][m]; td=t.get('transition_denominator',0)
        add('TRANSITION','Monthly','Transition','Current-to-30+ next-month transition',t.get('transition_numerator_30plus',0) if td else None,td if td else None,eligible=td,
            definition='Current unremoved origins with known unremoved consecutive destinations; numerator destination 01..99. Reporting month is origin.',status='Available' if td else 'Unavailable',
            other=f"Origin already delinquent: {t.get('excluded_origin_already_30plus',0)}; origin removed: {t.get('excluded_origin_removed',0)}; destination exits: {t.get('excluded_destination_exit',0)}; cutoff: {t.get('excluded_cutoff',0)}; unexplained gaps/status: 0",note='Conditional on unremoved destination; March-to-April unavailable.',**{**common,'end':end_month(shift(m,1))})
    for h in (6,12):
        for v in ('all','2025-01','2025-02','2025-03'):
            c=metrics_report['incidence'][f'{v}|{h}']['counts']; scope='Quarter' if v=='all' else 'Vintage'
            start=shift('2025-01' if v=='all' else v,1); end=end_month(shift('2025-03' if v=='all' else v,h))
            add(f'INC_{h}_{scope}','Incidence','FirstEntry',f'{h}-month first-entry incidence',c['first_30plus_events'],c['baseline_current_eligible'],scope=scope,first='' if v=='all' else v+'-01',start=start,end=end,h=h,definition=incidence,exits=c['competing_exits'],excluded=c.get('excluded_prevalent_30plus_at_baseline',0),missing='Baseline unknown/status and unexplained censoring: 0')
    for f,groups in segment_report['segments'].items():
        missing={'fico':'Loans with missing FICO are retained as a separate group; low precision.','dti':'Missing DTI present; small counts withheld with complementary suppression.'}.get(f,'Missing/invalid attribute: 0')
        for b,c in groups.items():
            add('SEG_'+f+'_'+b,'Segments','FirstEntry',b, c.get('event',0),c['eligible'],attribute=f,definition=incidence,reference=c['reference'],refn=c['reference_events'],refd=c['reference_eligible'],exits=c.get('exit',0),excluded=c.get('excluded_baseline_delinquent',0),missing=missing,suppress=True,secondary=f=='dti' and b=='31-36',note='Low precision: fewer than 30 events.' if c.get('event',0)<30 else '')
    ref=interactions[('780-850','<=80')]
    for (f,l),c in sorted(interactions.items()):
        add('INT_'+f+'_'+l,'Interactions','FirstEntry',f'FICO {f}, LTV {l}',c['event'],c['eligible'],attribute='fico_x_ltv',fico=f,ltv=l,definition=incidence,reference='FICO 780-850 / LTV <=80',refn=ref['event'],refd=ref['eligible'],exits=c['exit'],excluded=c['excluded'],missing='397 missing FICO omitted from selected matrix; LTV missing: 0.',other='Selected FICO extremes only; 700-779 intentionally not included. No row/column totals.',suppress=True)
    selections=[('fico','ltv','300-659','0-80'),('dti','purpose','44-50','Cash-out')]
    for f,g,b,d in selections:
        c=next(v for v in segment_report['combinations'] if v['fields']==[f,g] and v['bands']==[b,d])
        add('PRIORITY_'+f+'_'+g,'Priorities','FirstEntry',f'{f.upper()} {b} + {g.upper()} {d}',c['event'],c['eligible'],definition=incidence,exits=c['exit'],excluded=c.get('excluded_baseline_delinquent',0),missing='Only known qualifying attributes; missing FICO: 397 overall; missing DTI count withheld.',other='Overlaps other priorities; do not sum. No causal or predictive ranking.',suppress=True)
    c=segment_report['segments']['occupancy']['Investment']
    add('PRIORITY_INVESTOR','Priorities','FirstEntry','Investment occupancy',c['event'],c['eligible'],definition=incidence,exits=c['exit'],excluded=c['excluded_baseline_delinquent'],missing='Occupancy missing/invalid: 0',other='Overlaps other priorities; do not sum.',suppress=True)
    for l,c in mix['ltv_mix'].items():
        for field,label in [('purchase','Purchase share'),('fico_below_700','FICO below 700 share')]:
            add('MIX_'+l+'_'+field,'Mix','Composition',f'LTV {l}: {label}',c[field],c['eligible'],attribute='ltv',ltv=l,unit='loans',definition='Baseline characteristic share among six-month eligible loans; composition, not delinquency.',missing='Missing FICO retained in denominator; not treated as below 700.',start='2025-01-01',end='2025-03-31',h=0,suppress=True)
    return facts,list(dims.values())

def interactions_from_private():
    result=defaultdict(Counter)
    with closing(sqlite3.connect(WORK_DIR/'segment_baseline.sqlite'.resolve().as_uri()+'?mode=ro',uri=True)) as db:
        # Only missing table: no performance history, no raw source, no loan identifiers.
        for f,l,out,n in db.execute('SELECT fico,ltv,out6,count(*) FROM loans GROUP BY fico,ltv,out6'):
            if not f or not l: continue
            f,l=int(f),int(l)
            if not 300<=f<=850 or not 0<=l<=97: continue
            fb='300-699' if f<700 else '780-850' if f>=780 else None
            if fb is None: continue
            c=result[(fb,'<=80' if l<=80 else '>80')]
            if out.startswith('excluded_'): c['excluded']+=n
            else:
                c['eligible']+=n; c[out]+=n
    return result

def qa(facts,dims,metrics_report,segment_report,interactions):
    checks=0
    def check(ok):
        nonlocal checks
        assert ok,'Handoff reconciliation failed'; checks+=1
    lookup={d['slice_key']:d for d in dims}
    check(len(lookup)==len(dims)); check(len({r['row_id'] for r in facts})==len(facts))
    for r in facts:
        check(r['slice_key'] in lookup)
        if r['status']=='Suppressed':
            check(all(r[k] is None for k in ['numerator','denominator','eligible_loans','competing_exits','baseline_excluded','reference_numerator','reference_denominator']))
        elif r['status']=='Available':
            check(0<=r['numerator']<=r['denominator'] and r['denominator']>0)
            if lookup[r['slice_key']]['family'] in ['Segments','Interactions','Priorities']: check(safe_segment(r['eligible_loans'],r['numerator']))
        else: check(r['numerator'] is None and r['denominator'] is None)
    for h in (6,12):
        quarter=next(r for r in facts if r['slice_key']==f'INC_{h}_Quarter')
        vintage=[r for r in facts if r['slice_key']==f'INC_{h}_Vintage']
        for k in ('numerator','denominator','competing_exits','baseline_excluded'): check(sum(r[k] for r in vintage)==quarter[k])
    for r in facts:
        if r['slice_key']=='MONTHLY_COUNT':
            c=metrics_report['monthly'][r['report_month'][:7]]; check((r['numerator'],r['denominator'])==(c['count_numerator_30plus'],c['count_denominator']))
        if r['slice_key']=='MONTHLY_UPB' and r['status']=='Available':
            c=metrics_report['monthly'][r['report_month'][:7]]; check((r['numerator'],r['denominator'])==(c['balance_numerator_30plus_cents'],c['balance_denominator_cents']))
        if r['slice_key']=='TRANSITION' and r['status']=='Available':
            c=metrics_report['transitions_by_origin_month'][r['report_month'][:7]]; check((r['numerator'],r['denominator'])==(c['transition_numerator_30plus'],c['transition_denominator']))
        if r['slice_key'].startswith('SEG_') and r['status']=='Available':
            d=lookup[r['slice_key']]; c=segment_report['segments'][d['attribute']][d['segment']]
            check((r['numerator'],r['denominator'])==(c.get('event',0),c['eligible']))
    for f in ('300-699','780-850'):
        expected=[segment_report['segments']['fico'][b] for b in (['300-659','660-699'] if f=='300-699' else ['780-850'])]
        for k,old in [('eligible','eligible'),('event','event'),('exit','exit')]: check(sum(c[k] for (fb,l),c in interactions.items() if fb==f)==sum(c.get(old,0) for c in expected))
    check(not any(r['slice_key'].startswith('INT_') and '700-779' in r['slice_key'] for r in facts))
    return checks

def main():
    metrics_report=json.loads((REPORT_DIR/'delinquency_metrics.json').read_text())
    segment_report=json.loads((REPORT_DIR/'segment_analysis.json').read_text())
    mix=json.loads((REPORT_DIR/'ltv_mix_check.json').read_text())
    interactions=interactions_from_private()
    facts,dims=build(metrics_report,segment_report,mix,interactions); checks=qa(facts,dims,metrics_report,segment_report,interactions)
    OUT.mkdir(parents=True,exist_ok=True)
    for name,fields,rows in [('dashboard_facts.csv',FACT_FIELDS,facts),('dashboard_dimensions.csv',DIM_FIELDS,dims)]:
        with (OUT/name).open('x',newline='',encoding='utf-8-sig') as f:
            writer=csv.DictWriter(f,fieldnames=fields); writer.writeheader(); writer.writerows(rows)
    result={'version':VERSION,'status':'PASS','aggregate_checks_passed':checks,'fact_rows':len(facts),'dimension_rows':len(dims),'suppressed_rows':sum(r['status']=='Suppressed' for r in facts),'unavailable_rows':sum(r['status']=='Unavailable' for r in facts),'raw_rows_read':0,'new_private_query':'Baseline FICO x LTV grouped outcomes only','sources':['delinquency_metrics.json','segment_analysis.json','ltv_mix_check.json','segment_baseline.sqlite'],'pages':['Early Delinquency Overview','Risk Drivers & Interactions','Monitoring Priorities'],'privacy':'Local aggregate export only; analyst minimum 100 loans/5 events/5 non-events, DTI complementary suppression; not a publication-rights clearance. Middle-FICO interaction rows and other cross-tabs omitted to limit differencing.'}
    (REPORT_DIR/'dashboard_export_qa.json').write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result))

if __name__=='__main__': main()
