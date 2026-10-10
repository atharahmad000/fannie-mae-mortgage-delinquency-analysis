"""Definition validation and segment analysis. Private baselines; aggregate-only reports; stdlib."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
import hashlib
from itertools import groupby
import json
from pathlib import Path
import sqlite3
import time
try:
    from .paths import DATA_FILE, WORK_DIR, REPORT_DIR
except ImportError:
    from paths import DATA_FILE, WORK_DIR, REPORT_DIR
try:
    from .delinquency_metrics import R, removed, stock, finish_stock
    from .audit_checkpoint import open_source, identity
except ImportError:
    from delinquency_metrics import R, removed, stock, finish_stock
    from audit_checkpoint import open_source, identity

VERSION='segments-v1'
PANEL=WORK_DIR/'delinquency_panel.sqlite'
DB=WORK_DIR/'segment_baseline.sqlite'
REFS={'fico':'780-850','ltv':'0-80','dti':'0-30','occupancy':'Principal','purpose':'Purchase'}
FIELDS=list(REFS)

def ro(path):
    return sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True)

def save(path,obj):
    with Path(path).open('x',encoding='utf-8') as f:
        json.dump(obj,f,indent=2)
        f.write('\n')

def outcome(rows,h):
    first=rows[0]
    if removed(first): return 'excluded_baseline_exit'
    if first.d is None: return 'excluded_baseline_unknown'
    if first.d>=1: return 'excluded_baseline_delinquent'
    by_month={r.m:r for r in rows}
    for t in range(1,h+1):
        r=by_month.get(first.m+t)
        if r is None or r.d is None: return 'censored'
        if r.d>=1: return 'event'
        if removed(r): return 'exit'
    return 'event_free'

def band(field,value):
    if value=='': return 'Missing'
    codes={'occupancy':{'P':'Principal','S':'Second home','I':'Investment','U':'Unknown'},
           'purpose':{'P':'Purchase','C':'Cash-out','R':'Refinance','U':'Refinance unspecified'}}
    if field in codes: return codes[field].get(value,'Invalid')
    if not value.isascii() or not value.isdigit(): return 'Invalid'
    n=int(value)
    if field=='fico':
        if not 300<=n<=850: return 'Invalid'
        return next(label for upper,label in [(659,'300-659'),(699,'660-699'),(739,'700-739'),(779,'740-779'),(850,'780-850')] if n<=upper)
    if field=='ltv':
        if n>97: return 'Invalid'
        return next(label for upper,label in [(80,'0-80'),(90,'81-90'),(95,'91-95'),(97,'96-97')] if n<=upper)
    if n>99: return 'Invalid'
    return next(label for upper,label in [(30,'0-30'),(36,'31-36'),(43,'37-43'),(50,'44-50'),(99,'51-99')] if n<=upper)

def prepare():
    with DB.open('xb'): pass
    counts={6:Counter(),12:Counter()}; march=Counter(); quality=Counter(); pending=[]
    with closing(ro(PANEL)) as source, closing(sqlite3.connect(DB)) as db:
        db.execute('CREATE TABLE loans(line INTEGER PRIMARY KEY,k TEXT UNIQUE,first INT,out6 TEXT,out12 TEXT,anomaly INT,fico TEXT,ltv TEXT,dti TEXT,occupancy TEXT,purpose TEXT)')
        db.execute('CREATE TABLE metadata(payload TEXT)')
        for _,group in groupby(source.execute('SELECT * FROM panel ORDER BY k,m,line'),lambda r:r[1]):
            rows=[R(*r) for r in group]
            assert len({r.m for r in rows})==len(rows),'Duplicate loan-month'
            anomaly=(len({r.o for r in rows if r.o is not None})>1 or len({r.fp for r in rows if r.fp is not None})>1 or
                     any(a.age is not None and b.age is not None and b.age-a.age!=b.m-a.m for a,b in zip(rows,rows[1:])))
            c6,c12=outcome(rows,6),outcome(rows,12)
            counts[6][c6]+=1; counts[12][c12]+=1
            pending.append((rows[0].line,rows[0].k,rows[0].m,c6,c12,int(anomaly)))
            for r in rows:
                if r.m!=2026*12+2: continue
                stock(march,r,rows[0].m,anomaly)
                if not removed(r):
                    quality['outstanding']+=1
                    quality['missing_or_invalid_balance']+=r.bal is None
                    quality['nonpositive_balance']+=r.bal is not None and r.bal<=0
                    quality['whole_thousand_balances']+=r.bal is not None and r.bal%100000==0
                    quality['total_disclosed_upb_cents']+=r.bal or 0
                    quality['missing_or_age_le_6']+=r.age is None or r.age<=6
                    quality['less_than_six_months_since_first']+=r.m-rows[0].m<6
            if len(pending)>=2000:
                db.executemany('INSERT INTO loans(line,k,first,out6,out12,anomaly) VALUES(?,?,?,?,?,?)',pending); pending.clear()
        db.executemany('INSERT INTO loans(line,k,first,out6,out12,anomaly) VALUES(?,?,?,?,?,?)',pending)
        old=json.loads((REPORT_DIR/'delinquency_metrics.json').read_text())
        for h in (6,12):
            expected=old['incidence'][f'all|{h}']['counts']
            for key,oldkey in [('event','first_30plus_events'),('exit','competing_exits'),('event_free','event_free_observed_through_horizon'),('excluded_baseline_delinquent','excluded_prevalent_30plus_at_baseline')]:
                assert counts[h][key]==expected[oldkey],'Material incidence discrepancy'
            assert counts[h]['censored']==0,'Unexpected partial follow-up'
            assert sum(counts[h].values())==sum(expected[k] for k in ('first_30plus_events','competing_exits','event_free_observed_through_horizon','excluded_prevalent_30plus_at_baseline'))
        assert finish_stock(march)==old['monthly']['2026-03'],'Material March discrepancy'
        assert quality['missing_or_invalid_balance']==quality['nonpositive_balance']==quality['missing_or_age_le_6']==quality['less_than_six_months_since_first']==0
        db.commit()
    result={'version':VERSION,'definition_validation':'PASS','outcomes':counts,'march':finish_stock(march),'march_quality':dict(quality),
            'anchor':'First observed month 0, current and unremoved; events in next 6/12 calendar months. Exits compete; censoring is not event-free.',
            'balance_conclusion':'Complete populated positive March UPB for outstanding loans; past both masking screens. Date/age-anomalous loans excluded by the metrics stage. No official per-cell unmask flag; retain that screen.'}
    save(REPORT_DIR/'definition_validation.json',result)
    print(json.dumps({'definition_validation':'PASS','outcomes':counts,'march_quality':dict(quality)}),flush=True)

def extract(source_path):
    start=time.perf_counter(); n=matched=byte_count=0; pending=[]
    with closing(sqlite3.connect(DB)) as db, closing(ro(WORK_DIR/'coverage_audit.sqlite')) as audit:
        assert db.execute('SELECT count(*) FROM loans WHERE fico IS NOT NULL').fetchone()[0]==0,'Already extracted'
        audit.execute('ATTACH DATABASE ? AS seg',(DB.resolve().as_uri()+'?mode=ro',))
        # Baseline metadata only; finish the attached read before updating its table.
        targets=iter(audit.execute('SELECT o.source_line,o.k,o.sig FROM obs o JOIN seg.loans l ON l.line=o.source_line ORDER BY o.source_line').fetchall())
        target=next(targets,None)
        cp=json.loads(audit.execute('SELECT payload FROM audit_state').fetchone()[0])
        with open_source(source_path) as raw:
            before=identity(raw,source_path)
            assert before==cp['config']['source'],'Source identity changed'
            while True:
                line=raw.readline(65537)
                if not line: break
                assert len(line)<=65536,'Oversized record'
                n+=1; byte_count+=len(line)
                if target is None or n!=target[0]: continue
                content=line.removesuffix(b'\n').removesuffix(b'\r')
                if n==1: content=content.removeprefix(b'\xef\xbb\xbf')
                assert hashlib.sha256(content).digest()==target[2],'Baseline fingerprint changed'
                fields=content.decode('utf-8').split('|')
                assert len(fields)==113 and fields[1]==target[1],'Baseline mismatch'
                pending.append((fields[23],fields[19],fields[22],fields[29],fields[26],n))
                matched+=1; target=next(targets,None)
                if len(pending)>=2000:
                    db.executemany('UPDATE loans SET fico=?,ltv=?,dti=?,occupancy=?,purpose=? WHERE line=?',pending); pending.clear()
            assert identity(raw,source_path)==before
            assert target is None and n==cp['last_row'] and byte_count==before['size']
        db.executemany('UPDATE loans SET fico=?,ltv=?,dti=?,occupancy=?,purpose=? WHERE line=?',pending)
        assert matched==db.execute('SELECT count(*) FROM loans').fetchone()[0]
        provenance={'version':VERSION,'source':before,'schema_hash':cp['config']['schema_sha256'],'physical_rows_read':n,'baseline_records_extracted':matched,'baseline_fingerprints_matched':matched,'seconds':round(time.perf_counter()-start,3)}
        db.execute('INSERT INTO metadata VALUES(?)',(json.dumps(provenance),)); db.commit()
    print(json.dumps(provenance),flush=True)

def tally(c,out,anomaly):
    c['all_loans']+=1
    if out.startswith('excluded_'): c[out]+=1; return
    c['eligible']+=1; c[out]+=1
    c['anomalous_eligible']+=anomaly
    c['anomalous_events']+=anomaly and out=='event'

def finish(c):
    n=c.get('eligible',0); e=c.get('event',0)
    return {**dict(c),'rate_pct':100*e/n if n and not c.get('censored',0) else None}

def analyze():
    segments={f:defaultdict(Counter) for f in FIELDS}; joints=defaultdict(Counter); total=Counter(); vintage=defaultdict(Counter)
    pairs=[('fico','ltv'),('fico','dti'),('dti','purpose')]
    with closing(ro(DB)) as db:
        provenance=json.loads(db.execute('SELECT payload FROM metadata').fetchone()[0])
        for out,anomaly,first,*values in db.execute('SELECT out6,anomaly,first,fico,ltv,dti,occupancy,purpose FROM loans'):
            assert all(v is not None for v in values),'Incomplete attributes'
            b={f:band(f,v) for f,v in zip(FIELDS,values)}
            tally(total,out,anomaly)
            for f in FIELDS:
                tally(segments[f][b[f]],out,anomaly)
                tally(vintage[(f,b[f],str(first%12+1))],out,anomaly)
            for f,g in pairs: tally(joints[(f,g,b[f],b[g])],out,anomaly)
    expected=json.loads((REPORT_DIR/'delinquency_metrics.json').read_text())['incidence']['all|6']['counts']
    assert (total['eligible'],total['event'],total['exit'],total['event_free'],total['censored'])==(expected['baseline_current_eligible'],expected['first_30plus_events'],expected['competing_exits'],expected['event_free_observed_through_horizon'],0)
    output={}
    for f,groups in segments.items():
        for metric in ('all_loans','eligible','event','exit','event_free','censored','excluded_baseline_delinquent'):
            assert sum(c[metric] for c in groups.values())==total[metric],'Segment reconciliation failed'
        ref=groups[REFS[f]]; ref_rate=ref['event']/ref['eligible']
        output[f]={}
        for b,c in sorted(groups.items()):
            v=finish(c); v['reference']=REFS[f]; v['relative_risk']=v['rate_pct']/100/ref_rate if v['rate_pct'] is not None and ref_rate else None
            v['reference_events']=ref['event']; v['reference_eligible']=ref['eligible']; output[f][b]=v
    combos=[]
    unknown={'Missing','Invalid','Unknown'}
    for (f,g,b,d),c in joints.items():
        if b in unknown or d in unknown: continue
        universe=Counter()
        for (ff,gg,bb,dd),cc in joints.items():
            if ff==f and gg==g and bb not in unknown and dd not in unknown: universe.update(cc)
        n,e=c['eligible'],c['event']; othern,othere=universe['eligible']-n,universe['event']-e
        if n<1000 or e<30: continue
        v=finish(c); v.update(fields=[f,g],bands=[b,d],reference='All other loans with both attributes known',reference_eligible=othern,reference_events=othere,
                             relative_risk=(e/n)/(othere/othern) if othere and othern else None,
                             excluded_unknown_eligible=total['eligible']-universe['eligible'])
        combos.append(v)
    result={'version':VERSION,'provenance':provenance,'total':finish(total),'segments':output,'combinations':sorted(combos,key=lambda v:v['rate_pct'],reverse=True),
            'vintage_segments':{'|'.join(k):finish(v) for k,v in vintage.items()},
            'rules':{'fico':'Baseline primary borrower origination FICO, position 24, no future field-111 substitution; 300..850 range from FICO.',
                     'fields':'LTV 20; DTI 23; occupancy 30; purpose 27. Baseline values in this release; not historical as-of snapshots.',
                     'missing':'Blank, documented Unknown and invalid separate groups, retained in totals. Other bands do not impute.',
                     'combinations':'Three prespecified pairs: FICO x LTV, FICO x DTI, DTI x purpose; display only >=1000 eligible and >=30 events; exploratory unadjusted risks, not causal or multiplicity-adjusted.',
                     'risk':'Six months AFTER initially current first observation. Exits compete, censoring makes simple rate unavailable. Not lifetime risk. Sparse counters absent mean zero.'},
            'reconciliation':'PASS: outcomes equal the metrics stage; all five segment partitions reconcile eligible/event/exit/exclusion counts.'}
    save(REPORT_DIR/'segment_analysis.json',result)
    print(json.dumps({'status':'PASS','total':finish(total),'combinations_reported':len(combos)}))

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__); p.add_argument('action',choices=['prepare','extract','analyze']); p.add_argument('--input',type=Path,default=DATA_FILE); a=p.parse_args()
    {'prepare':prepare,'extract':lambda:extract(a.input),'analyze':analyze}[a.action]()
