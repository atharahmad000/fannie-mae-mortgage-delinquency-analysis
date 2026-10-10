"""Selected-field extraction and aggregate financial analysis; stdlib."""
import argparse
from collections import Counter, defaultdict, namedtuple
from contextlib import closing
from decimal import Decimal, InvalidOperation
import hashlib
from itertools import groupby
import json
from pathlib import Path
import sqlite3
import time

try:
    from .audit_checkpoint import open_source, identity
except ImportError:
    from audit_checkpoint import open_source, identity

VERSION = 'metrics-v2'
R = namedtuple('R','line k m o fp age z zm d bal ds bs')


def month_label(m):
    return f'{m//12:04d}-{m%12+1:02d}'


def parse_status(value):
    if value == '':
        return None,'empty'
    if value == 'XX':
        return None,'missing'
    if len(value)==2 and value.isascii() and value.isdigit():
        return int(value),'valid'
    return None,'invalid'


def parse_balance(value):
    if value == '':
        return None,'empty'
    try:
        amount=Decimal(value)*100
        if not amount.is_finite() or amount != amount.to_integral_value() or amount < 0:
            return None,'invalid'
        return int(amount),'valid'
    except InvalidOperation:
        return None,'invalid'


def extract(source_path,audit_path,dest,limit=None):
    """One buffered projection; every raw record matched to its coverage-audit fingerprint."""
    started=time.perf_counter()
    source_path,audit_path,dest=map(Path,(source_path,audit_path,dest))
    with dest.open('xb'):
        pass
    n=bytes_read=0
    with closing(sqlite3.connect(audit_path.resolve().as_uri()+'?mode=ro',uri=True)) as audit:
        cp=json.loads(audit.execute('SELECT payload FROM audit_state WHERE id=1').fetchone()[0])
        if cp['status']!='eof':
            raise ValueError('Completed coverage-audit checkpoint required')
        with closing(sqlite3.connect(dest)) as db, open_source(source_path) as source:
            before=identity(source,source_path)
            if before != cp['config']['source']:
                raise ValueError('Source identity differs from completed audit')
            db.execute('PRAGMA journal_mode=DELETE')
            db.execute('PRAGMA synchronous=FULL')
            db.execute('PRAGMA cache_size=-8192')
            db.execute('CREATE TABLE panel(line INTEGER PRIMARY KEY,k TEXT,m INT,o INT,fp INT,age INT,z TEXT,zm INT,d INT,bal INT,ds TEXT,bs TEXT)')
            db.execute('CREATE TABLE provenance(payload TEXT)')
            cursor=audit.execute('SELECT source_line,k,m,o,fp,age,z,zm,sig FROM obs ORDER BY source_line')
            pending=[]
            while limit is None or n<limit:
                raw=source.readline(65537)
                if not raw:
                    break
                if len(raw)>65536:
                    raise ValueError('Oversized source record')
                bytes_read+=len(raw)
                content=raw.removesuffix(b'\n').removesuffix(b'\r')
                if n==0:
                    content=content.removeprefix(b'\xef\xbb\xbf')
                fields=content.split(b'|')
                base=cursor.fetchone()
                n+=1
                if len(fields)!=113 or base is None or base[0]!=n or hashlib.sha256(content).digest()!=base[8]:
                    raise ValueError('Raw/audit reconciliation failed; no financial report permitted')
                d,ds=parse_status(fields[39].decode('utf-8'))
                bal,bs=parse_balance(fields[11].decode('utf-8'))
                pending.append((*base[:8],d,bal,ds,bs))
                if len(pending)==10000:
                    db.executemany('INSERT INTO panel VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',pending)
                    db.commit()
                    pending.clear()
                    if n%250000==0:
                        print(json.dumps({'projected_records':n,'seconds':round(time.perf_counter()-started,1)}),flush=True)
            db.executemany('INSERT INTO panel VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',pending)
            if identity(source,source_path)!=before:
                raise ValueError('Source changed')
            if limit is None and (n!=cp['last_row'] or bytes_read!=before['size'] or cursor.fetchone() is not None):
                raise ValueError('Full projection totals differ from audit')
            provenance={'version':VERSION,'records':n,'bytes':bytes_read,'scope':'bounded' if limit else 'full',
                        'complete':limit is None,'source':before,'schema_hash':cp['config']['schema_sha256'],
                        'every_row_fingerprint_matches':True,'seconds':round(time.perf_counter()-started,3)}
            db.execute('INSERT INTO provenance VALUES(?)',(json.dumps(provenance),))
            db.commit()
            db.execute('CREATE INDEX panel_loan_month ON panel(k,m)')
            db.commit()
    return provenance


def removed(r):
    return bool(r.z and r.zm is not None and r.zm<=r.m)


def stock(c,r,first,anomaly=False):
    c['observed_records']+=1
    if removed(r):
        c['excluded_removal_records']+=1
        c['removal_with_30plus_status']+=r.d is not None and r.d>=1
        return
    if r.d is None:
        c['excluded_status_'+r.ds]+=1
        return
    c['count_denominator']+=1
    c['count_numerator_30plus']+=r.d>=1
    if anomaly:
        c['weight_excluded_date_age_anomaly']+=1
    elif r.age is None:
        c['weight_excluded_missing_age']+=1
    elif r.m-first<6 or r.age<=6:
        c['weight_excluded_potential_masking']+=1
        c['masked_zone_zero_balance']+=r.bal==0
    elif r.bal is None:
        c['weight_excluded_balance_'+r.bs]+=1
    elif r.bal<=0:
        c['weight_excluded_nonpositive_balance']+=1
    else:
        c['weighted_eligible_loans']+=1
        c['weighted_30plus_loans']+=r.d>=1
        c['balance_denominator_cents']+=r.bal
        c['balance_numerator_30plus_cents']+=r.bal if r.d>=1 else 0


def transition(c,r,next_row,cutoff):
    c['origin_records']+=1
    if removed(r):
        c['excluded_origin_removed']+=1
    elif r.d is None:
        c['excluded_origin_status_'+r.ds]+=1
    elif r.d!=0:
        c['excluded_origin_already_30plus']+=1
    else:
        c['origin_current_loans']+=1
        if next_row is None or next_row.m!=r.m+1:
            c['excluded_cutoff' if r.m==cutoff else 'excluded_no_consecutive_destination']+=1
        elif removed(next_row):
            c['excluded_destination_exit']+=1
        elif next_row.d is None:
            c['excluded_destination_status_'+next_row.ds]+=1
        else:
            c['transition_denominator']+=1
            c['transition_numerator_30plus']+=next_row.d>=1


def new_incidence():
    return {'counts':Counter(),'risksets':{str(i):Counter() for i in range(1,13)}}


def incidence(bucket,rows,horizon,exclude_anomaly=False,anomaly=False,exit_first=False):
    c=bucket['counts']
    c['cohort_loans']+=1
    if exclude_anomaly and anomaly:
        c['excluded_date_age_anomaly']+=1
        return
    first=rows[0]
    if removed(first):
        c['excluded_removed_at_baseline']+=1
        return
    if first.d is None:
        c['excluded_baseline_status_'+first.ds]+=1
        return
    if first.d>=1:
        c['excluded_prevalent_30plus_at_baseline']+=1
        return
    c['baseline_current_eligible']+=1
    by_month={r.m:r for r in rows}
    for t in range(1,horizon+1):
        risk=bucket['risksets'][str(t)]
        r=by_month.get(first.m+t)
        if r is None or r.d is None:
            risk['censored_before_observation']+=1
            c['censored_missing_status' if r is not None else 'censored_missing_month_or_cutoff']+=1
            return
        risk['at_risk_observed']+=1
        event=r.d>=1
        exit=removed(r)
        c['event_exit_same_month']+=event and exit
        if event and not (exit and exit_first):
            risk['first_30plus_events']+=1
            c['first_30plus_events']+=1
            return
        if exit:
            risk['competing_exits']+=1
            c['competing_exits']+=1
            c['exit_code_'+r.z]+=1
            return
    c['event_free_observed_through_horizon']+=1


def finish_incidence(bucket,horizon):
    c=bucket['counts']
    n=c['baseline_current_eligible']
    survival,cif,exit_cif=1.0,0.0,0.0
    unsupported=False
    risks=[]
    for t in range(1,horizon+1):
        r=bucket['risksets'][str(t)]
        y,e,x=r['at_risk_observed'],r['first_30plus_events'],r['competing_exits']
        if y:
            cif+=survival*e/y
            exit_cif+=survival*x/y
            survival*=1-(e+x)/y
        elif survival>1e-12 and n:
            unsupported=True
        risks.append({'month_after_first_observation':t,**dict(r)})
    return {'counts':dict(c),'risksets':risks,
            'first_entry_observed_fraction_pct':100*c['first_30plus_events']/n if n else None,
            'competing_risk_30plus_incidence_pct':100*cif if n and not unsupported else None,
            'competing_exit_incidence_pct':100*exit_cif if n and not unsupported else None,
            'unsupported_horizon':unsupported,
            'definition':'Initially current at first observation; first 30+ within next H calendar months. Exits compete; missing observations censor before that month; event precedes same-month exit unless sensitivity.'}


def finish_stock(c):
    result=dict(c)
    n,d=c['count_numerator_30plus'],c['count_denominator']
    bn,bd=c['balance_numerator_30plus_cents'],c['balance_denominator_cents']
    result.update(count_rate_30plus_pct=100*n/d if d else None,
                  weighted_rate_30plus_pct=100*bn/bd if bd else None)
    return result


def finish_transition(c):
    result=dict(c)
    result['transition_rate_pct']=100*c['transition_numerator_30plus']/c['transition_denominator'] if c['transition_denominator'] else None
    return result


def analyze(database):
    started=time.perf_counter()
    months,mobs,vintage_months,entry_ages,transitions,vintage_transitions=(defaultdict(Counter) for _ in range(6))
    buckets=defaultdict(new_incidence)
    anomalies=Counter()
    with closing(sqlite3.connect(Path(database).resolve().as_uri()+'?mode=ro',uri=True)) as db:
        db.execute('PRAGMA cache_size=-8192')
        db.execute('PRAGMA temp_store=FILE')
        provenance=json.loads(db.execute('SELECT payload FROM provenance').fetchone()[0])
        cutoff=db.execute('SELECT max(m) FROM panel').fetchone()[0]
        for _,group in groupby(db.execute('SELECT * FROM panel ORDER BY k,m,line'),key=lambda r:r[1]):
            rows=[]
            for r in group:
                if len(rows)>=10000:
                    raise ValueError('Unexpected unbounded loan history')
                rows.append(R(*r))
            if len({r.m for r in rows})!=len(rows):
                raise ValueError('Duplicate loan-month; analysis refused')
            first=rows[0].m
            v=month_label(first)
            o_change=len({r.o for r in rows if r.o is not None})>1
            fp_change=len({r.fp for r in rows if r.fp is not None})>1
            age_errors=sum(a.age is not None and b.age is not None and b.age-a.age!=b.m-a.m for a,b in zip(rows,rows[1:]))
            anomaly=o_change or fp_change or bool(age_errors)
            anomalies['loans']+=1
            anomalies['origination_change_loans']+=o_change
            anomalies['first_payment_change_loans']+=fp_change
            anomalies['age_progression_mismatches']+=age_errors
            anomalies['age_progression_affected_loans']+=bool(age_errors)
            anomalies['union_date_age_anomaly_loans']+=anomaly
            anomalies['union_date_age_anomaly_records']+=len(rows) if anomaly else 0
            for i,r in enumerate(rows):
                key=month_label(r.m)
                stock(months[key],r,first,anomaly)
                stock(vintage_months[v+'|'+key],r,first,anomaly)
                stock(entry_ages[v+'|'+str(r.m-first)],r,first,anomaly)
                if anomaly or r.age is None:
                    mobs['excluded_anomaly' if anomaly else 'excluded_missing_age']['excluded_records']+=1
                else:
                    stock(mobs[str(r.age)],r,first,False)
                nxt=rows[i+1] if i+1<len(rows) else None
                transition(transitions[key],r,nxt,cutoff)
                transition(vintage_transitions[v+'|'+key],r,nxt,cutoff)
            for h in (6,12):
                for group_name in ('all',v):
                    incidence(buckets[f'{group_name}|{h}'],rows,h)
                incidence(buckets[f'clean_dates|{h}'],rows,h,True,anomaly)
                incidence(buckets[f'exit_first_sensitivity|{h}'],rows,h,exit_first=True)
    return {'version':VERSION,'provenance':provenance,'analysis_seconds':round(time.perf_counter()-started,3),
            'monthly':{k:finish_stock(v) for k,v in sorted(months.items())},
            'reported_months_on_book':{k:finish_stock(v) for k,v in mobs.items()},
            'vintage_monthly':{k:finish_stock(v) for k,v in sorted(vintage_months.items())},
            'vintage_months_since_first_observation':{k:finish_stock(v) for k,v in entry_ages.items()},
            'transitions_by_origin_month':{k:finish_transition(v) for k,v in sorted(transitions.items())},
            'vintage_transitions_by_origin_month':{k:finish_transition(v) for k,v in sorted(vintage_transitions.items())},
            'incidence':{k:finish_incidence(v,int(k.split('|')[1])) for k,v in buckets.items()},
            'date_age_anomalies':dict(anomalies),
            'conventions':{'count_rate':'Known-status loans without effective removal code in reporting month; 01..99 numerator, 00 current.',
                           'weighted_rate':'Same status/removal rule, additionally exclude date/age anomalies, missing age, first six observed months or reported age<=6 (observed rounding boundary), missing/invalid/nonpositive current UPB; cents exact.',
                           'transition':'Current and unremoved at origin, consecutive observed destination, known and unremoved at destination; 01..99 event. Destination exits reported separately.',
                           'incidence_anchor':'First observation is month 0 (not certified acquisition or origination); baseline must be current. Follow next 6 or 12 months.',
                           'censoring':'Discrete competing-risk estimator; all exits compete, never implied defaults. Missing follow-up/status censored before month; noninformative-censor assumption. Event/exit ties sensitivity supplied.',
                           'sparse_counters':'Absent counter keys mean zero; undefined rates are null. Values are percentages, balance amounts integer cents.'}}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--database',type=Path,required=True)
    p.add_argument('--extract',action='store_true')
    p.add_argument('--input',type=Path)
    p.add_argument('--audit',type=Path)
    p.add_argument('--limit',type=int)
    p.add_argument('--report',type=Path,required=True)
    args=p.parse_args()
    if args.report.exists():
        p.error('Report must be new')
    if args.extract:
        if not args.input or not args.audit or (args.limit is not None and args.limit<1):
            p.error('Extraction requires source/audit and positive optional limit')
        extract(args.input,args.audit,args.database,args.limit)
    result=analyze(args.database)
    with args.report.open('x',encoding='utf-8') as out:
        json.dump(result,out,indent=2)
        out.write('\n')
    print(json.dumps({'version':VERSION,'records':result['provenance']['records'],
                      'analysis_seconds':result['analysis_seconds'],'loans':result['date_age_anomalies']['loans']}))


if __name__=='__main__':
    main()
