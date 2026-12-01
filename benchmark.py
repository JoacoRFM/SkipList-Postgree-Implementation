import argparse, csv, json, os, platform, random, statistics, time
from pathlib import Path
import psycopg

SQL = '''
CREATE OR REPLACE FUNCTION pg_temp.run_read(m text, w text)
RETURNS TABLE(hits bigint, checksum bigint) LANGUAGE plpgsql AS $$
DECLARE r record; t tid; tids tid[]; c bigint; s bigint;
BEGIN
 hits:=0; checksum:=0;
 FOR r IN SELECT * FROM bench_ops WHERE workload=w ORDER BY pos LOOP
  IF w='W4' THEN
   IF m='skiplist' THEN
    SELECT ARRAY(SELECT sl_range(r.lo,r.hi)) INTO tids;
    SELECT count(*),coalesce(sum(id),0) INTO c,s FROM bench_data WHERE ctid=ANY(tids);
   ELSE
    SELECT count(*),coalesce(sum(id),0) INTO c,s FROM bench_data WHERE id BETWEEN r.lo AND r.hi;
   END IF;
  ELSE
   IF m='skiplist' THEN
    t:=sl_search(r.lo);
    SELECT count(*),coalesce(sum(id),0) INTO c,s FROM bench_data WHERE ctid=t;
   ELSE
    SELECT count(*),coalesce(sum(id),0) INTO c,s FROM bench_data WHERE id=r.lo;
   END IF;
  END IF;
  hits:=hits+c; checksum:=checksum+s;
 END LOOP;
 RETURN NEXT;
END $$;
CREATE OR REPLACE FUNCTION pg_temp.run_insert(m text) RETURNS bigint LANGUAGE plpgsql AS $$
DECLARE r record; t tid; n bigint:=0;
BEGIN
 FOR r IN SELECT * FROM bench_ops WHERE workload='W3' ORDER BY pos LOOP
  INSERT INTO bench_data(id,payload) VALUES(r.lo, r.lo % 1000) RETURNING ctid INTO t;
  IF m='skiplist' AND NOT sl_insert(r.lo,t) THEN RAISE EXCEPTION 'sl_insert failed'; END IF;
  n:=n+1;
 END LOOP;
 RETURN n;
END $$;
'''

def copy(cur, table, columns, rows):
    with cur.copy(f'COPY {table} ({columns}) FROM STDIN') as cp:
        for row in rows: cp.write_row(row)

def generate(family,n,quick):
    rng=random.Random(20261130+n)
    keys=list(range(1,n+1)) if family=='D1' else rng.sample(range(1,1_000_000_001),n)
    sorted_keys=sorted(keys)
    rng=random.Random(20261201+n)
    q=100 if quick else 10000; ranges=10 if quick else 1000
    if family=='D3':
        hot=keys[:max(1,n//5)]
        successful=[rng.choice(hot if rng.random()<0.8 else keys[len(hot):] or hot) for _ in range(q)]
    else: successful=rng.choices(keys,k=q)
    missing=[-i-1 for i in rng.sample(range(1,1_000_001),q)]
    new=list(range(n+1,n+n//10+1)) if family=='D1' else rng.sample(range(1_000_000_001,2_000_000_001),n//10)
    width=min(n,100)
    bounds=[rng.randrange(n-width+1) for _ in range(ranges)]
    ops={'W1':[(k,k) for k in successful], 'W2':[(k,k) for k in missing], 'W4':[(sorted_keys[i],sorted_keys[i+width-1]) for i in bounds], 'W3':[(k,k) for k in new]}
    expected={'W1':(q,sum(successful)), 'W2':(0,0), 'W4':(ranges*width,sum(sum(sorted_keys[i:i+width]) for i in bounds)), 'W3':(len(new),0)}
    return keys,ops,expected

def main():
    p=argparse.ArgumentParser(); p.add_argument('--families',nargs='+',choices=['D1','D2','D3'],default=['D2','D3','D1']); p.add_argument('--sizes',nargs='+',type=int,default=[100000,500000,1000000]); p.add_argument('--reps',type=int,default=5); p.add_argument('--quick',action='store_true'); p.add_argument('--out',default='results/index'); a=p.parse_args()
    out=Path(a.out); out.mkdir(parents=True,exist_ok=True); stamp=time.strftime('%Y%m%d-%H%M%S'); path=out/f'index-{stamp}.csv'
    conn=psycopg.connect(os.getenv('BD2_DSN','host=127.0.0.1 port=55432 dbname=bd2 user=bd2 password=bd2_local'),autocommit=True)
    with conn, conn.cursor() as cur, path.open('w',newline='',encoding='utf-8') as f:
        cur.execute('CREATE EXTENSION IF NOT EXISTS skiplist'); cur.execute('SET jit=off'); cur.execute('SET max_parallel_workers_per_gather=0'); cur.execute('SET search_path=pg_temp,public');
        cur.execute("SELECT name,setting,unit FROM pg_settings WHERE name IN ('shared_buffers','work_mem','maintenance_work_mem','effective_cache_size','jit','max_parallel_workers_per_gather','server_version','fsync','synchronous_commit')")
        meta={'settings':cur.fetchall(),'host':platform.platform(),'python':platform.python_version(),'families':a.families,'sizes':a.sizes,'reps':a.reps,'quick':a.quick,'seed_data':'20261130+N','seed_ops':'20261201+N','skew':'80% from first 20% of keys; 20% from remaining','range_rows':100,'timing':'wall time including one function call per workload; serial SQL per operation; warm data after ANALYZE and scan; no forced cold cache; build separate; insertion one transaction','memory':'allocated total_bytes of skiplist_backend; B-tree relation bytes on disk'}
        (out/f'metadata-{stamp}.json').write_text(json.dumps(meta,indent=2),encoding='utf-8')
        writer=csv.writer(f); writer.writerow(['dataset','n','rep','method','workload','operations','elapsed_ms','ms_per_op','hits','checksum','index_bytes']); f.flush()
        def record(fam,n,rep,m,w,ops,elapsed,hits='',checksum='',size=''):
            writer.writerow([fam,n,rep,m,w,ops,round(elapsed,6),round(elapsed/ops,9) if ops else '',hits,checksum,size]); f.flush(); print(f'{fam} {n} rep={rep} {m} {w}: {elapsed:.3f} ms',flush=True)
        def timed(query,params=None):
            start=time.perf_counter(); cur.execute(query,params); result=cur.fetchone() if cur.description else None; return (time.perf_counter()-start)*1000,result
        cur.execute('CREATE TEMP TABLE bench_ops(workload text,pos integer,lo integer,hi integer)'); cur.execute(SQL)
        for fam in a.families:
          for n in a.sizes:
            keys,ops,expected=generate(fam,n,a.quick)
            workloads=['W1'] if fam=='D3' else ['W1','W2','W4','W3']
            cur.execute('TRUNCATE bench_ops'); copy(cur,'bench_ops','workload,pos,lo,hi',((w,i,l,h) for w in workloads for i,(l,h) in enumerate(ops[w])))
            for rep in range(1,a.reps+1):
              methods=['seq','btree','skiplist']; methods=methods[(rep-1)%3:]+methods[:(rep-1)%3]
              for m in methods:
                cur.execute('SELECT sl_clear()'); cur.execute('DROP TABLE IF EXISTS pg_temp.bench_data'); cur.execute('CREATE TEMP TABLE bench_data(id integer NOT NULL,payload integer NOT NULL) ON COMMIT PRESERVE ROWS'); copy(cur,'bench_data','id,payload',((k,k%1000) for k in keys)); cur.execute('ANALYZE bench_data'); cur.execute('SELECT sum(id) FROM bench_data'); cur.fetchone()
                if m=='btree':
                    elapsed,_=timed('CREATE INDEX bench_data_idx ON bench_data USING btree(id)'); cur.execute("SELECT pg_relation_size('bench_data_idx')"); size=cur.fetchone()[0]
                elif m=='skiplist':
                    elapsed,res=timed("SELECT sl_build('bench_data'::regclass,'id')"); assert res[0]==n,res; cur.execute("SELECT coalesce(sum(total_bytes),0) FROM pg_backend_memory_contexts WHERE name='skiplist_backend'"); size=cur.fetchone()[0]; assert size>0
                else: elapsed,size=0,0
                record(fam,n,rep,m,'build',1,elapsed,size=size)
                if rep==1:
                    if m=='skiplist':
                        eq='SELECT id FROM bench_data WHERE ctid=(SELECT sl_search(%s))'; ran='SELECT id FROM bench_data WHERE ctid=ANY(ARRAY(SELECT sl_range(%s,%s)))'
                    else: eq='SELECT id FROM bench_data WHERE id=%s'; ran='SELECT id FROM bench_data WHERE id BETWEEN %s AND %s'
                    with (out/f'plans-{stamp}.txt').open('a',encoding='utf-8') as log:
                        for name,query,params in [('W1',eq,(ops['W1'][0][0],)),('W4',ran,ops['W4'][0])]:
                            cur.execute('EXPLAIN (ANALYZE, BUFFERS) '+query,params); log.write(f'\n{fam} {n} {m} {name}\n'+'\n'.join(x[0] for x in cur.fetchall())+'\n')
                for w in workloads:
                    if w=='W3':
                        elapsed,res=timed('SELECT pg_temp.run_insert(%s)',(m,)); assert res[0]==expected[w][0]; cur.execute('SELECT count(*) FROM bench_data'); assert cur.fetchone()[0]==n+len(ops[w]);
                        if m=='skiplist':
                            cur.execute('SELECT sl_count()'); assert cur.fetchone()[0]==n+len(ops[w]); cur.execute('SELECT id FROM bench_data WHERE ctid=(SELECT sl_search(%s))',(ops[w][-1][0],)); assert cur.fetchone()[0]==ops[w][-1][0]
                        record(fam,n,rep,m,w,len(ops[w]),elapsed,res[0])
                    else:
                        elapsed,res=timed('SELECT * FROM pg_temp.run_read(%s,%s)',(m,w)); assert res==expected[w],(fam,n,m,w,res,expected[w]); record(fam,n,rep,m,w,len(ops[w]),elapsed,*res)
    print('CSV:',path)

if __name__=='__main__': main()
