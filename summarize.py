import csv, statistics, sys
from collections import defaultdict
from pathlib import Path

def summarize_index(folder):
    for p in folder.glob('index-*.csv'):
        groups=defaultdict(list)
        with p.open(encoding='utf-8') as f:
            for r in csv.DictReader(f):groups[tuple(r[k] for k in ('dataset','n','method','workload'))].append(r)
        with p.with_name(p.stem+'-summary.tsv').open('w',newline='',encoding='utf-8') as f:
            w=csv.writer(f,delimiter='\t'); w.writerow(['dataset','n','method','workload','repetitions','median_elapsed_ms','median_ms_per_op','median_index_bytes'])
            for k,rs in sorted(groups.items()):
                def med(col):
                    x=[float(r[col]) for r in rs if r[col]!='']; return statistics.median(x) if x else ''
                w.writerow([*k,len(rs),med('elapsed_ms'),med('ms_per_op'),med('index_bytes')])

def summarize_dist(folder):
    p=folder/'distributed.csv'
    if not p.exists():return
    groups=defaultdict(list)
    with p.open(encoding='utf-8') as f:
        for r in csv.DictReader(f):groups[tuple(r[k] for k in ('strategy','scenario','type'))].append(r)
    with (folder/'distributed-summary.tsv').open('w',newline='',encoding='utf-8') as f:
        w=csv.writer(f,delimiter='\t');w.writerow(['strategy','scenario','type','attempts','successes','availability_pct','median_success_ms','median_success_rtt_ms','median_returned_payload_bytes'])
        for k,rs in sorted(groups.items()):
            ok=[r for r in rs if r['status']=='ok']; med=lambda col: statistics.median(float(r[col]) for r in ok) if ok else ''
            w.writerow([*k,len(rs),len(ok),100*len(ok)/len(rs),med('elapsed_ms'),med('simulated_rtt_ms'),med('returned_payload_bytes')])

if __name__=='__main__':
    root=Path(sys.argv[1] if len(sys.argv)>1 else 'results');summarize_index(root/'index');summarize_dist(root/'distributed')
