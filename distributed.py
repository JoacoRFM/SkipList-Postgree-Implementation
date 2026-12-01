import argparse,csv,json,random,time,subprocess,platform
from pathlib import Path
import psycopg

N=1_000_000
NODES='ABC'
LAT={('A','B'):20,('A','C'):40,('B','C'):25}
COMPOSE=['docker','compose','-p','bd2-distributed','-f','compose.distributed.yaml']

def connect(node):
    return psycopg.connect(f'host=127.0.0.1 port={55433+NODES.index(node)} dbname=bd2 user=bd2 password=bd2_local connect_timeout=3',autocommit=True)
def owner(strategy,key):
    return NODES[(key-1)%3 if strategy=='hash' else min(2,(key-1)*3//N)]
def setup(conns,strategy,n):
    for i,node in enumerate(NODES):
        print('Cargando',strategy,node,flush=True)
        with conns[node].cursor() as c:
            c.execute('CREATE EXTENSION IF NOT EXISTS skiplist')
            c.execute(f'DROP SCHEMA IF EXISTS exp_{strategy} CASCADE; CREATE SCHEMA exp_{strategy}')
            c.execute(f'SET search_path=exp_{strategy},public')
            c.execute('''CREATE TABLE customers(id int PRIMARY KEY, name text NOT NULL);
CREATE TABLE products(id int PRIMARY KEY, price int NOT NULL);
CREATE TABLE orders(id int PRIMARY KEY, customer_id int REFERENCES customers(id), region int NOT NULL, amount int NOT NULL);
CREATE TABLE details(order_id int REFERENCES orders(id), product_id int REFERENCES products(id), qty int NOT NULL, PRIMARY KEY(order_id,product_id));
INSERT INTO customers SELECT i,'customer_'||i FROM generate_series(1,10000) i;
INSERT INTO products SELECT i,10+i%100 FROM generate_series(1,1000) i;''')
            condition=f'(i-1)%3={i}' if strategy=='hash' else f'((i-1)::bigint*3/{n})={i}'
            c.execute(f'INSERT INTO orders SELECT i,1+(i-1)%10000,((i-1)::bigint*3/{n})::int,10+i%500 FROM generate_series(1,{n}) i WHERE {condition}')
            c.execute('INSERT INTO details SELECT id,1+(id-1)%1000,1+id%5 FROM orders; ANALYZE')
            c.execute('SELECT (SELECT count(*) FROM customers),(SELECT count(*) FROM products),(SELECT count(*) FROM orders),(SELECT count(*) FROM details)'); print(node,c.fetchone(),flush=True)

def call(conns,node,source,query,params=(),write=False):
    delay=0 if node==source else LAT[tuple(sorted((node,source)))]
    if delay: time.sleep(delay/1000)
    if node not in conns: raise ConnectionError(f'{node} indisponible')
    with conns[node].cursor() as c:
        if write:
            key,customer,region,amount,product,qty=params
            with conns[node].transaction():
                c.execute('INSERT INTO orders VALUES(%s,%s,%s,%s)',(key,customer,region,amount)); c.execute('INSERT INTO details VALUES(%s,%s,%s)',(key,product,qty))
            return None,delay,0
        c.execute(query,params); rows=c.fetchall(); return rows,delay,sum(len(str(row).encode('utf-8')) for row in rows)

def run(conns,strategy,scenario,rep,n):
    rng=random.Random(20261130+rep); types=['point']*50+['regional']*10+['global']*10+['write']*30; rng.shuffle(types)
    for pos,typ in enumerate(types):
        source='A' if scenario=='hotA' and rng.random()<.8 else rng.choice(NODES) if scenario!='hotA' else rng.choice('BC')
        region=NODES.index(source); lo=(region*n+2)//3+1; hi=((region+1)*n+2)//3
        key=rng.randint(lo,hi); dest=NODES[(key-1)%3 if strategy=='hash' else region]; start=time.perf_counter(); net=0; bytes_=0; status='ok'; visits=[]; result=None
        try:
            if typ=='point':
                visits=[dest]; rows,net,bytes_=call(conns,dest,source,'SELECT o.id,c.name,p.price,d.qty FROM orders o JOIN customers c ON c.id=o.customer_id JOIN details d ON d.order_id=o.id JOIN products p ON p.id=d.product_id WHERE o.id=%s',(key,)); assert len(rows)==1; result=rows[0][0]
            elif typ in ('global','regional'):
                # Agregación distribuida real, cada nodo devuelve un parcial; suma en Python.
                visits=[source] if typ=='regional' and strategy=='region' else list(NODES); total=0
                for node in visits:
                    if node!=source: net+=LAT[tuple(sorted((node,source)))]
                    query='SELECT coalesce(sum(o.amount*d.qty),0) FROM orders o JOIN details d ON d.order_id=o.id WHERE o.id<=%s'
                    params=(n,)
                    if typ=='regional': query+=' AND o.region=%s'; params+=(region,)
                    rows,_,b=call(conns,node,source,query,params); bytes_+=b; total+=rows[0][0]
                result=total
            else:
                # Nuevos pedidos de la región origen; hash asigna por la clave real nueva.
                key=n+1+rep*100+pos; dest=NODES[(key-1)%3] if strategy=='hash' else source; visits=[dest]
                if dest!=source: net=LAT[tuple(sorted((dest,source)))]
                call(conns,dest,source,None,(key,1+key%10000,region,50,1+key%1000,1),True)
        except (ConnectionError,psycopg.OperationalError) as e: status='unavailable'; result=str(e)
        elapsed=(time.perf_counter()-start)*1000
        if status=='unavailable' and typ=='point' and dest!=source: net=LAT[tuple(sorted((dest,source)))]
        yield [strategy,scenario,rep,pos,typ,source,','.join(visits),status,round(elapsed,6),net,bytes_,result]

def cleanup(conns,n):
    for conn in conns.values():
        with conn.cursor() as c:
            c.execute('DELETE FROM details WHERE order_id>%s',(n,)); c.execute('DELETE FROM orders WHERE id>%s',(n,))

def local_index(conns,strategy,out,n,reps):
    with (out/'local_index.csv').open('a',newline='',encoding='utf-8') as f:
        w=csv.writer(f)
        if f.tell()==0:w.writerow(['strategy','node','rep','method','operations','elapsed_ms','hits'])
        for node,conn in conns.items():
            with conn.cursor() as c:
                c.execute('SELECT id FROM orders ORDER BY id LIMIT 1000'); keys=[x[0] for x in c.fetchall()]
                for rep in range(1,reps+1):
                    c.execute("SELECT sl_build('orders'::regclass,'id')"); c.fetchone()
                    for method in ['btree','skiplist']:
                        start=time.perf_counter(); hits=0
                        for k in keys:
                            query='SELECT id FROM orders WHERE id=%s' if method=='btree' else 'SELECT id FROM orders WHERE ctid=(SELECT sl_search(%s))'
                            c.execute(query,(k,)); row=c.fetchone(); assert row and row[0]==k; hits+=1
                        w.writerow([strategy,node,rep,method,len(keys),(time.perf_counter()-start)*1000,hits]); f.flush()
                    c.execute('SELECT sl_clear()')

def main():
    p=argparse.ArgumentParser(); p.add_argument('--reps',type=int,default=5); p.add_argument('--n',type=int,default=N); p.add_argument('--out',default='results/distributed'); a=p.parse_args(); n=a.n
    out=Path(a.out); out.mkdir(parents=True,exist_ok=True)
    for name in ['allocation.csv','local_index.csv']:
        if (out/name).exists(): (out/name).unlink()
    conns={node:connect(node) for node in NODES}
    try:
        settings={}
        for node,conn in conns.items():
            settings[node]=conn.execute("SELECT name,setting,unit FROM pg_settings WHERE name IN ('server_version','shared_buffers','work_mem','fsync','synchronous_commit')").fetchall()
        (out/'metadata.json').write_text(json.dumps({'n':n,'reps':a.reps,'host':platform.platform(),'settings':settings,'latency_ms':{'AB':20,'AC':40,'BC':25},'model':'sequential simulated RTT per remote logical request; real SQL/transactions; local RTT not injected; bytes approximate textual result payload only, not wire bytes; 50 point 10 regional 10 global 30 inserts; hotA 80% origin A; seed=20261130+rep; static dimensions fully replicated; no order replicas; global queries contact all nodes; regional queries routed locally for region and fan-out for hash; unavailable node C stopped via Docker'},indent=2),encoding='utf-8')
        with (out/'distributed.csv').open('w',newline='',encoding='utf-8') as f:
            w=csv.writer(f); w.writerow(['strategy','scenario','rep','op','type','source','targets','status','elapsed_ms','simulated_rtt_ms','returned_payload_bytes','result']); f.flush()
            for strategy in ['region','hash']:
                setup(conns,strategy,n)
                with (out/'allocation.csv').open('a',newline='',encoding='utf-8') as af:
                    aw=csv.writer(af)
                    if af.tell()==0: aw.writerow(['strategy','node','customers','products','orders','details'])
                    for node,conn in conns.items():
                        counts=conn.execute('SELECT (SELECT count(*) FROM customers),(SELECT count(*) FROM products),(SELECT count(*) FROM orders),(SELECT count(*) FROM details)').fetchone(); aw.writerow([strategy,node,*counts])
                local_index(conns,strategy,out,n,a.reps)
                for scenario in ['normal','hotA','failureC']:
                    if scenario=='failureC':
                        conns.pop('C').close(); subprocess.run(COMPOSE+['stop','node-c'],check=True)
                    try:
                        for rep in range(1,a.reps+1):
                            cleanup(conns,n)
                            for row in run(conns,strategy,scenario,rep,n):w.writerow(row)
                            f.flush(); print(strategy,scenario,rep,flush=True)
                    finally:
                        if scenario=='failureC':
                            subprocess.run(COMPOSE+['up','-d','--wait','node-c'],check=True)
                            conns['C']=connect('C'); conns['C'].execute(f'SET search_path=exp_{strategy},public')
                        cleanup(conns,n)
    finally:
        for conn in conns.values():conn.close()
if __name__=='__main__': main()
