"""Document-level national queue, using the existing serialized scanner's quota.
Only exact retailer scope verified ahead of time; no images or personal data written.
AI results are REVIEW CANDIDATES, never silently inserted into the public catalogue.
"""
import hashlib,io,json,re,time
from pathlib import Path
from datetime import date,datetime,timezone
from zoneinfo import ZoneInfo
from urllib.parse import urlsplit
from collections import Counter
import scan
import requests
from flyer_crop import photo_plan
from revision_batch import fingerprints, recover, approved_seed, valid as valid_revision_fingerprint
from flyer_coverage import OCRBudget,audit_document,physical_pages,retryable_empty_pages

HOSTS={'ARD':{'media.etihub.it'},'LIDL':{'assets.leaflets.schwarz'},
       'DECO':{'supermercatideco.gruppoarena.it'},
       'SUPERCONVENIENTE':{'superconveniente.gruppoarena.it'},
       'TODIS':{'www.todis.it'},'COOP':{'publish-p132368-e1284002.adobeaemcloud.com','app.coopgrupporadenza.it'},
       'DESPAR':{'s3-eu-west-1.amazonaws.com','static.volantinosmart.it'}}
STORE_HOSTS={'ARD':{'www.arddiscount.it'},'LIDL':{'www.lidl.it'},
             'DECO':{'supermercatideco.gruppoarena.it'},
             'SUPERCONVENIENTE':{'superconveniente.gruppoarena.it'},
             'TODIS':{'www.todis.it'},'COOP':{'coopetruria.coop.it'},'DESPAR':{'www.desparsicilia.it'}}
PREFIXES={'ARD':('ard-',),'LIDL':('lidl-',),'DECO':('arena-',),'SUPERCONVENIENTE':('superconveniente-',),'TODIS':('todis-',),'COOP':('coop-etruria-',),'DESPAR':('despar-',)}
def canonical_brand(value):
    return str(value or '').upper().replace('Ò','O')
CATEGORIES=set('DISPENSA PASTA CASA DOLCI FRESCHI BEVANDE VINI SURGELATI ALTRO'.split())

def exact_url(value,retailer):
    p=urlsplit(value)
    if retailer=='COOP' and p.hostname=='app.coopgrupporadenza.it':
        return p.scheme=='https' and p.port in (None,443) and not p.username and not p.password and not p.fragment and not p.query and bool(re.fullmatch(r'/api/frontend/volantino/scarica-pdf/0/\d+',p.path))
    if retailer=='DESPAR':
        if p.hostname=='s3-eu-west-1.amazonaws.com':
            if not re.fullmatch(r'/ergon-sicilia/catalog/catalogs/pdf/[A-Za-z0-9._-]+\.pdf',p.path):return False
        elif p.hostname=='static.volantinosmart.it':
            if not re.fullmatch(r'/publications/pub_\d+_[a-z0-9]+/volantino\.pdf',p.path):return False
        if p.query:return False
    return p.scheme=='https' and p.hostname in HOSTS.get(retailer,set()) and p.port in (None,443) and not p.username and not p.password and not p.fragment and p.path.lower().endswith('.pdf')

def compile_jobs(catalog,known_sha=None):
    """Only existing reviewed public bindings and dates are eligible, never guessed national scope."""
    known_sha=known_sha or {}
    directory={x['id']:x for x in catalog['directory']}
    jobs=[]
    for doc,rows in catalog['documents'].items():
        if not rows or not all(x.get('verified') is True for x in rows):continue
        retailer=canonical_brand(rows[0].get('store') or doc.split('-')[0])
        if retailer not in HOSTS:continue
        scopes=[]
        for sid,links in catalog['bindings'].items():
            for link in links:
                if link.get('doc')!=doc:continue
                store=directory.get(sid,{})
                if canonical_brand(store.get('store'))!=retailer or link.get('storeURL')!=store.get('url') or not scan.valid_date(link.get('checked')):continue
                scopes.append({'storeId':sid,'storeURL':store['url'],'checked':link['checked']})
        if not scopes:continue
        urls={x['source'].split('#page=')[0] for x in rows}
        starts={x['start'] for x in rows};ends={x['end'] for x in rows}
        if len(urls)!=1:continue
        url=next(iter(urls));start=min(starts);end=max(ends)
        # Lidl rows can start on individual days; title verifies the outer dates.
        if retailer=='LIDL':
            match=re.search(r'Offerte-valide-dal-(\d{2})-(\d{2})-al-(\d{1,2})-(\d{2})',url)
            if not match or (int(start[8:]),int(start[5:7]),int(end[8:]),int(end[5:7]))!=tuple(map(int,match.groups())):continue
        elif len(starts)!=1 or len(ends)!=1:continue
        if not exact_url(url,retailer) or not valid_period(start,end):continue
        jobs.append(dict(doc=doc,retailer=retailer,url=url,start=start,end=end,
                         sha256=known_sha.get(url),scope=sorted(scopes,key=lambda x:x['storeId'])))
    return sorted(jobs,key=lambda x:x['doc'])

def valid_period(a,b):
    a,b=scan.valid_date(a),scan.valid_date(b)
    return bool(a and b and a<=b and (b-a).days<=45)

def quota_day(now=None):
    return (now or datetime.now(timezone.utc)).astimezone(ZoneInfo('America/Los_Angeles')).date().isoformat()

# Preparation sprint authorized until the initial catalogue is operational.
# Switch off at the verified completion checkpoint; never enable billing.
PREPARATION_SPRINT_ACTIVE = True

def daily_cap(now=None):
    return 450 if PREPARATION_SPRINT_ACTIVE else 100

def coverage_ocr_budget():
    """Bounded local CPU only; AI quota, pacing and retries stay unchanged."""
    if PREPARATION_SPRINT_ACTIVE:
        return OCRBudget(max_pages=60,max_seconds=180)
    return OCRBudget(max_pages=24,max_seconds=100)

def scheduler(cache,today,quota=None):
    s=cache.setdefault('_scheduler_v1',{})
    stamp=quota or today.isoformat()
    if s.get('quotaTimezone')!='America/Los_Angeles':
        # Conservative migration: retain existing usage on first Pacific quota day.
        s['quotaTimezone']='America/Los_Angeles';s['budgetDay']=stamp
        s['dailyBatchesUsed']=max(int(s.get('dailyBatchesUsed',0)),8 if quota else 0)
    elif s.get('budgetDay')!=stamp:
        s['budgetDay']=stamp;s['dailyBatchesUsed']=0;s.pop('haltAI',None)
    return s

def paced(scan_fn,cache,persist,*,interval=45,clock=time.time,sleep=time.sleep):
    """Same wrapper passed to both national and legacy flows, persists last attempt timestamp."""
    interval=max(45,min(120,int(interval)))
    def invoke(client,pdf,context):
        s=cache['_scheduler_v1'];last=float(s.get('lastRequestAt',0))
        delay=interval-(clock()-last)
        if delay>0:sleep(delay)
        s['lastRequestAt']=clock();persist(cache)
        try:return scan_fn(client,pdf,context)
        except Exception as exc:
            code=getattr(exc,'code',None) or getattr(exc,'status_code',None)
            if str(code) in ('401','403','429') or re.search(r'(?<!\d)(401|403|429)(?!\d)|RESOURCE_EXHAUSTED|PERMISSION_DENIED|UNAUTHENTICATED',str(exc),re.I):
                s['haltAI']=True;persist(cache)
            raise
    return invoke

def clean_candidate(x,job,digest,absolute_page,*,batch_start,batch_count,raw,today):
    if not isinstance(x,dict):return None
    local=x.get('page')
    if type(local) is not int or not 1<=local<=batch_count or absolute_page!=batch_start+local:return None
    p=scan.num(x.get('price'));name=x.get('name')
    if isinstance(x.get('price'),bool) or not p or not isinstance(name,str) or not name.strip() or len(name)>200:return None
    if not isinstance(x.get('format'),str) or not x['format'].strip() or len(x['format'])>80:return None
    if any(not isinstance(x.get(k,''),str) or len(x.get(k,''))>300 for k in ('brand','detail','condition')):return None
    a=x.get('start') or job['start'];b=x.get('end') or job['end']
    if not valid_period(a,b) or not job['start']<=a<=b<=job['end']:return None
    category=x.get('category','ALTRO')
    if category not in CATEGORIES:category='ALTRO'
    item=dict(store=job['retailer'],name=name.strip(),brand=x.get('brand','').strip(),
              detail=x.get('detail','').strip(),format=x['format'].strip(),price=p,
              category=category,condition=x.get('condition','').strip(),
              start=a,end=b,observed=today.isoformat(),source=job['url']+'#page='+str(absolute_page),
              sourceType='scan',verified=False,base=None,baseType='',document=digest)
    identity=json.dumps([digest,absolute_page]+[item[k] for k in ('name','brand','detail','format','price','condition','start','end')],ensure_ascii=False)
    item['id']='nat-'+hashlib.sha256(identity.encode()).hexdigest()[:24]
    # Keep printed-prior claim separately pending review; do not generate or publish an estimate.
    ref=scan.num(x.get('printed_prior'))
    if ref and ref>p and not isinstance(x.get('printed_prior'),bool):item['printedPriorCandidate']=ref
    try:
        plan=photo_plan(item,x.get('photo'),digest=digest,page=absolute_page,url=job['url'],raw=raw)
        if plan:item['photoCandidate']=plan
    except Exception:pass
    return item

def job_valid(job,today):
    if not isinstance(job,dict) or not exact_url(job.get('url',''),job.get('retailer')):return False
    if not valid_period(job.get('start'),job.get('end')) or job['end']<today.isoformat():return False
    if not job.get('scope') or not isinstance(job.get('doc'),str):return False
    variant=job.get('scopeType')
    direct_todis=job.get('retailer')=='TODIS' and variant=='todis-official-locator-direct'
    radenza=job.get('retailer')=='COOP' and variant=='coop-radenza-official-directory'
    arena_covered=job.get('retailer')=='SUPERCONVENIENTE' and variant=='arena-official-store-covered-address'
    arena_direct=(job.get('retailer') in ('DECO','SUPERCONVENIENTE') and variant=='arena-official-store-direct') or arena_covered
    if variant and not (direct_todis or radenza or arena_direct):return False
    if arena_direct:
        retailer=job['retailer'];host=next(iter(HOSTS[retailer]));u=urlsplit(job['url']);proof=job.get('scopeProof');digest=job.get('sha256')
        if job.get('catalogSourceURL')!='https://'+host+'/punti-vendita/' or not re.fullmatch(r'/wp-content/uploads/volantini/[A-Za-z0-9._-]+\.pdf',u.path) or u.query or not isinstance(digest,str) or not re.fullmatch(r'[0-9a-f]{64}',digest):return False
        if not isinstance(proof,dict) or proof.get('method')!=('official-arena-branch-direct-or-printed-address' if arena_covered else 'official-arena-branch-direct-pdf') or proof.get('declaredStoreCount')!=len(job['scope']) or proof.get('printedStart')!=job['start'] or proof.get('printedEnd')!=job['end'] or proof.get('documentSHA')!=digest or proof.get('coverMethod') not in ('pdf-text','cover-ocr'):return False
        if len({v.get('storeId') for v in job['scope'] if isinstance(v,dict)})!=len(job['scope']):return False
        if arena_covered!=any(isinstance(s,dict) and s.get('scopeEvidence')=='printed-cover-address' for s in job['scope']):return False
        if arena_covered and not any(isinstance(s,dict) and not s.get('scopeEvidence') for s in job['scope']):return False
    if job.get('retailer') in ('TODIS','COOP'):
        proof=job.get('catalogSourceURL','');host=urlsplit(proof).hostname
        if not job.get('scopeProof'):return False
        if direct_todis:
            u=urlsplit(job['url'])
            if proof!='https://www.todis.it/volantini/' or not job.get('sha256') or u.path.endswith('_ACC.pdf') or not re.fullmatch(r'/wp-content/uploads/\d{4}/\d{2}/OS_\d+_\d{4}_[A-Z0-9_-]+\.pdf',u.path) or (u.query and not re.fullmatch(r'x\d+',u.query)):return False
            if not isinstance(job['scopeProof'],dict) or job['scopeProof'].get('declaredStoreCount')!=len(job['scope']) or job['scopeProof'].get('method')!='official-locator-cta-direct-pdf':return False
            if len({s.get('storeId') for s in job['scope'] if isinstance(s,dict)})!=len(job['scope']):return False
        elif radenza:
            u=urlsplit(job['url'])
            if proof!='https://coopgrupporadenza.it/volantini/' or u.hostname!='app.coopgrupporadenza.it' or not job.get('sha256'):return False
            if not isinstance(job['scopeProof'],dict) or job['scopeProof'].get('method')!='official-campaign-store-list' or job['scopeProof'].get('campaignId')!=u.path.rsplit('/',1)[-1] or job['scopeProof'].get('declaredStoreCount')!=len(job['scope']):return False
            if len({s.get('storeId') for s in job['scope'] if isinstance(s,dict)})!=len(job['scope']):return False
        else:
            if job['retailer']=='TODIS' and (host!='www.todis.it' or not urlsplit(proof).path.endswith('_ACC.pdf') or urlsplit(job['url']).path.endswith('_ACC.pdf')):return False
            if job['retailer']=='COOP' and (host!='coopetruria.coop.it' or urlsplit(job['url']).hostname=='app.coopgrupporadenza.it'):return False
    if job.get('retailer')=='DESPAR':
        proof=urlsplit(job.get('catalogSourceURL',''))
        if proof.scheme!='https' or not job.get('scopeProof') or not job.get('sha256'):return False
        if urlsplit(job['url']).hostname=='static.volantinosmart.it':
            if proof.hostname!='volantino.desparsicilia.it' or not re.fullmatch(r'/preview/pub_\d+_[a-z0-9]+',proof.path):return False
            if proof.path.split('/')[-1]!=urlsplit(job['url']).path.split('/')[2]:return False
        elif proof.hostname!='www.desparsicilia.it' or not re.fullmatch(r'/pages/sfogliabile/\d+/',proof.path):return False
    retailer=job['retailer'];expected=STORE_HOSTS.get(retailer,set())
    for scope in job['scope']:
        if not isinstance(scope,dict):return False
        sid=str(scope.get('storeId',''))
        if not (re.fullmatch(r'coop-\d+',sid) if radenza else sid.lower().startswith(PREFIXES.get(retailer,()))):return False
        if not scan.valid_date(scope.get('checked')) or scope['checked']>today.isoformat():return False
        if radenza:
            u=urlsplit(scope.get('storeURL',''))
            if u.scheme!='https' or u.hostname!='coopgrupporadenza.it' or u.port not in (None,443) or u.username or u.password or u.query or u.fragment or not u.path.startswith('/punti-vendita/'):return False
            if scope.get('campaignURL')!=job['catalogSourceURL']:return False
        elif arena_direct:
            u=urlsplit(scope.get('storeURL',''));code=re.fullmatch(r'/punti-vendita/([a-z0-9-]+)-(\d+)/',u.path)
            if u.scheme!='https' or u.hostname not in expected or u.port not in (None,443) or u.username or u.password or u.query or u.fragment or not code:return False
            if (retailer=='DECO' and sid!='arena-'+code.group(2)) or (retailer=='SUPERCONVENIENTE' and sid!=u.path.strip('/').split('/')[-1]):return False
            if scope.get('flyerURL')!=job['url'] or not re.fullmatch(r'[0-9a-f]{64}',str(scope.get('storeEvidenceSHA',''))):return False
            if scope.get('scopeEvidence')=='printed-cover-address':
                p=scope.get('coverProof')
                if not arena_covered or not isinstance(p,dict) or set(p)!={'method','city','address','cap','province','documentSHA','coverTextSHA','cell'} or p['method']!='exact-city-civic-cell-ocr' or p['documentSHA']!=job['sha256'] or not re.fullmatch(r'[0-9a-f]{64}',str(p['coverTextSHA'])):return False
                if not all(isinstance(p[k],str) and 1<=len(p[k])<=120 and not any(ord(ch)<32 for ch in p[k]) for k in ('city','address')) or not re.fullmatch(r'\d{5}',str(p['cap'])) or not re.fullmatch(r'[A-Z]{2}',str(p['province'])) or not re.search(r'[, ]\s*\d+[A-Za-z]?$',p['address']):return False
                cell=p['cell']
                if not isinstance(cell,list) or len(cell)!=4 or not all(type(v) in (int,float) and 0<=v<=1 for v in cell) or not (cell[0]<cell[1] and cell[2]<cell[3]):return False
                from arena_discovery import city_in_filename
                if not city_in_filename(p['city'],job['url']):return False
            elif scope.get('scopeEvidence') or scope.get('coverProof'):return False
        elif direct_todis:
            if not re.fullmatch(r'todis-\d+',sid) or scope.get('storeURL')!='https://www.todis.it/negozi-e-volantini/':return False
            u=urlsplit(scope.get('campaignURL',''))
            if u.scheme!='https' or u.hostname not in ('todis.it','www.todis.it') or u.port not in (None,443) or u.username or u.password or u.query or u.fragment or not re.fullmatch(r'/volantini(?:/|-)[a-z0-9-]+/?',u.path):return False
        elif urlsplit(scope.get('storeURL','')).hostname not in expected:return False
    digest=job.get('sha256')
    return not digest or bool(re.fullmatch(r'[0-9a-f]{64}',digest))

def legacy_candidates(entry,job,digest,batch_start,batch_count,raw,today):
    res=[]
    for item in entry.get('offers',[]):
        try:
            page=int(item['source'].rsplit('#page=',1)[1])
            if not batch_start<page<=batch_start+batch_count or item.get('document')!=digest:continue
            x=dict(item,page=page-batch_start,printed_prior=item.get('base') if item.get('baseType','').startswith('Prezzo precedente stampato') else None)
            v=clean_candidate(x,job,digest,page,batch_start=batch_start,batch_count=batch_count,raw=raw,today=today)
            if v:res.append(v)
        except (ValueError,TypeError,KeyError):continue
    return res

def hydrate_legacy(entry,store,address,url,digest):
    """Legacy rows only when the legacy exact store discovery already proved this SAME PDF."""
    if not entry.get('nationalBatches'):return
    rows=list(entry.get('offers',[]))
    for batch in entry['nationalBatches'].values():
        for r in batch.get('rows',[]):
            p=int(r['source'].rsplit('#page=',1)[1])
            x={k:v for k,v in r.items() if k not in ('photoCandidate','printedPriorCandidate')}
            x.update(city='Caltagirone',cap='95041',zone='',store=store,address=address,
                     source=url+'#page='+str(p),base=None,baseType='')
            x['id']='scan-'+hashlib.sha256((scan.key(x)+store+str(x['price'])+x['start']+x['end']).encode()).hexdigest()[:20]
            rows.append(x)
    entry['offers']=list({x['id']:x for x in reversed(rows)}.values())

def download_national(url):
    # Whole official Lidl PDFs may be >40MB; bounded download, then <=5-page batches.
    with requests.get(url,timeout=(15,90),stream=True,headers={'User-Agent':'SpesaVicino/1.0'}) as r:
        r.raise_for_status();out=bytearray()
        if not any(exact_url(r.url,brand) for brand in HOSTS):raise ValueError('redirect not allowlisted')
        for chunk in r.iter_content(65536):
            out.extend(chunk)
            if len(out)>80_000_000:raise ValueError('PDF too large')
    if not out.startswith(b'%PDF-'):raise ValueError('not PDF')
    return bytes(out)

def run_national(cache,client,jobs,budget,*,today,download_fn=download_national,scan_fn=scan.scan_part,
                 persist=lambda _:None,daily_limit=100,download_limit=40,quota=None):
    from pypdf import PdfReader,PdfWriter
    today_str=today.isoformat();s=scheduler(cache,today,quota)
    daily_limit=min(450,max(0,int(daily_limit)))
    remain=max(0,min(int(budget),daily_limit-int(s.get('dailyBatchesUsed',0))))
    state=s.setdefault('nationalJobs',{});run={};downloaded={};blocked=set();results=[]
    previous={k:dict(v) for k,v in state.items() if isinstance(v,dict)}
    fingerprint_pages_left=200
    # Interleave editions instead of exhausting one document. Future dates sorted
    # before today's expiring leaflet, with broadest verified scope first.
    eligible=[j for j in jobs if job_valid(j,today)]
    eligible.sort(key=lambda j:(j['end']==today_str,-len(j['scope']),j['doc']))
    for j in eligible:
        st=state.setdefault(j['doc'],{});st.update(status='queued',url=j['url'],start=j['start'],end=j['end'],scopeCount=len(j['scope']))
        st.pop('reusedExactRevisionBatches',None);st.pop('reusedExactRevisionPages',None)
    persist(cache)
    for j in eligible:
        if len(downloaded)>=download_limit and j['url'] not in downloaded:continue
        try:
            if j['url'] not in downloaded:downloaded[j['url']]=download_fn(j['url'])
            raw=downloaded[j['url']];digest=hashlib.sha256(raw).hexdigest()
            if j.get('sha256') and j['sha256']!=digest:raise ValueError('document hash changed')
            pdf=PdfReader(io.BytesIO(raw));n=len(pdf.pages)
            if not 0<n<=150:raise ValueError('page limit')
            e=cache.setdefault(digest,{'pages':{},'campaign':{},'offers':[]})
            e.setdefault('nationalBatches',{})
            if e.get('campaign') and e['campaign']!={'start':j['start'],'end':j['end']}:
                # A legacy mistaken date must not contaminate verified national dates.
                state[j['doc']]['legacyDateConflict']=True
            else:e['campaign']={'start':j['start'],'end':j['end']}
            # The exact prior job scope is preserved before resetting queue state.
            # Bounded deterministic fingerprints are candidate-cache optimizations only.
            if j['retailer']=='LIDL' and n<=100:
                try:
                    if not valid_revision_fingerprint(e.get('revisionFingerprintV1'),digest,j,n) and n<=fingerprint_pages_left:
                        fingerprint_pages_left-=n
                        meta=fingerprints(raw,j,n)
                        if meta:e['revisionFingerprintV1']=meta
                    prior=previous.get(j['doc'],{});old_digest=prior.get('digest')
                    old_entry=None
                    if (old_digest and old_digest!=digest and all(prior.get(k)==j[k] for k in ('url','start','end')) and old_digest in cache):
                        old_entry=cache[old_digest]
                    # A narrowly pinned, independently retained source-pair may seed
                    # the fingerprints for a previously cached edition. The new
                    # raw PDF is still independently fingerprinted now.
                    if old_entry is None or not valid_revision_fingerprint(old_entry.get('revisionFingerprintV1'),old_digest,j,n):
                        seeded=approved_seed(cache,j,digest,n)
                        if seeded:old_digest,old_entry=seeded
                    if old_entry is not None:
                        recovered=recover(old_entry,old_digest,e,digest,j,n,
                            lambda x,pn,k,count: clean_candidate(x,j,digest,pn,batch_start=k,batch_count=count,raw=raw,today=today))
                        if recovered:
                            e['nationalBatches'].update(recovered)
                            e.setdefault('pages',{}).update({k:True for k in recovered})
                            state[j['doc']]['reusedExactRevisionBatches']=len(recovered)
                            state[j['doc']]['reusedExactRevisionPages']=sum(min(5,n-int(k)) for k in recovered)
                except Exception:
                    # No cache reuse on unavailable or ambiguous evidence.
                    pass
            run[j['doc']]=(j,raw,digest,pdf,n,e)
            state[j['doc']].update(digest=digest,pagesTotal=n,batchesTotal=(n+4)//5)
            if any((b['start'],b['end'])!=(j['start'],j['end']) for b in e['nationalBatches'].values()):
                del run[j['doc']];raise ValueError('same hash date conflict')
        except Exception as exc:state[j['doc']].update(status='blocked: PDF/hash',error=type(exc).__name__)
    persist(cache)
    while True:
        progress=False
        for doc,(j,raw,digest,pdf,n,e) in run.items():
            batches=e['nationalBatches'];pages=e.setdefault('pages',{})
            pending=[k for k in range(0,n,5) if str(k) not in batches and (digest,k) not in blocked]
            if not pending:continue
            k=pending[0];bcount=min(5,n-k);key=str(k)
            if key in pages:
                rows=legacy_candidates(e,j,digest,k,bcount,raw,today)
                batches[key]=dict(rows=rows,origin='legacy-cache',count=len(rows),start=j['start'],end=j['end'])
                progress=True;persist(cache);continue
            if remain<=0 or s.get('haltAI'):continue
            w=PdfWriter();out=io.BytesIO()
            for pg in pdf.pages[k:k+bcount]:w.add_page(pg)
            w.write(out)
            if out.tell()>15_000_000:
                blocked.add((digest,k));state[doc]['error']='batch too large for safe inline request';progress=True;continue
            # Charge before the call; failures and crash cannot bypass quota.
            remain-=1;s['dailyBatchesUsed']=int(s.get('dailyBatchesUsed',0))+1;persist(cache);progress=True
            try:
                reply=scan_fn(client,out.getvalue(),{'start':j['start'],'end':j['end']})
                if not isinstance(reply,dict) or not isinstance(reply.get('offers'),list):raise ValueError('response')
                # A contradictory campaign returned by model is rejected as a whole.
                if (reply.get('start') and reply['start']!=j['start']) or (reply.get('end') and reply['end']!=j['end']):raise ValueError('campaign mismatch')
                rows=[]
                for x in reply['offers']:
                    if not isinstance(x,dict) or type(x.get('page')) is not int:continue
                    r=clean_candidate(x,j,digest,k+x['page'],batch_start=k,batch_count=bcount,raw=raw,today=today)
                    if r:rows.append(r)
                rows=list({x['id']:x for x in rows}.values())
                if reply['offers'] and not rows:raise ValueError('no valid rows')
                batches[key]=dict(rows=rows,origin='national-AI',count=len(rows),start=j['start'],end=j['end'])
                pages[key]=True
            except Exception as exc:
                blocked.add((digest,k));state[doc]['error']=type(exc).__name__
            persist(cache)
        if not progress:break
    # Independent page evidence, using only existing PDF bytes and a bounded local OCR budget.
    # A returned five-page batch is not evidence that every page/product was captured.
    ocr_budget=coverage_ocr_budget()
    retry_budget=min(4,remain)
    for doc,(j,raw,digest,pdf,n,e) in run.items():
        batches=e['nationalBatches']
        keys=[key for key,b in batches.items() if (b['start'],b['end'])==(j['start'],j['end'])]
        existing=[r for key in keys for r in batches[key]['rows']]
        covered=physical_pages(keys,n)
        audit=audit_document(raw,e,existing,n,covered,ocr_budget)
        # One charged, page-specific retry for a strongly indicated empty page.
        # Reserve and persist the attempt BEFORE calling the same paced scanner.
        # Never replace older candidates or consume an additional independent quota.
        for pn in retryable_empty_pages(audit,e):
            if retry_budget<=0 or remain<=0 or s.get('haltAI'):break
            key=str(((pn-1)//5)*5)
            if key not in batches:continue
            w=PdfWriter();out=io.BytesIO();w.add_page(pdf.pages[pn-1]);w.write(out)
            if out.tell()>15_000_000:continue
            attempts=e['pageCoverageRetriesV1'];attempts[str(pn)]=dict(status='attempted',date=today_str)
            retry_budget-=1;remain-=1;s['dailyBatchesUsed']=int(s.get('dailyBatchesUsed',0))+1;persist(cache)
            try:
                reply=scan_fn(client,out.getvalue(),{'start':j['start'],'end':j['end'],'focus':'Una pagina rimasta senza offerte estratte: trova tutte le offerte leggibili, non una selezione.'})
                if not isinstance(reply,dict) or not isinstance(reply.get('offers'),list):raise ValueError('response')
                if (reply.get('start') and reply['start']!=j['start']) or (reply.get('end') and reply['end']!=j['end']):raise ValueError('campaign mismatch')
                added=[]
                for x in reply['offers']:
                    if not isinstance(x,dict) or type(x.get('page')) is not int or x['page']!=1:continue
                    r=clean_candidate(x,j,digest,pn,batch_start=pn-1,batch_count=1,raw=raw,today=today)
                    if r:added.append(r)
                old=batches[key]['rows'];seen={x['id'] for x in old}
                new=[r for r in {x['id']:x for x in added}.values() if r['id'] not in seen]
                old.extend(new);batches[key]['count']=len(old)
                attempts[str(pn)].update(status='review-candidates' if new else 'still-unresolved',added=len(new))
            except Exception as exc:
                attempts[str(pn)].update(status='failed-review-required',error=type(exc).__name__)
            persist(cache)
    for doc,(j,raw,digest,pdf,n,e) in run.items():
        rows=[]
        for key,b in sorted(e['nationalBatches'].items(),key=lambda x:int(x[0])):
            if (b['start'],b['end'])!=(j['start'],j['end']):continue
            for r in b['rows']:
                # Same SHA may have multiple exact retailer document URLs; bind
                # only this verified job's own scope and exact official URL.
                x={**r,'source':j['url']+'#page='+r['source'].rsplit('#page=',1)[1]}
                x['docId']=r['id'];x.pop('id',None)
                photo=x.pop('photoCandidate',None)
                if photo and photo.get('source')==j['url']:x['photoCandidate']=photo
                rows.append(x)
        keys=[key for key,b in e['nationalBatches'].items() if (b['start'],b['end'])==(j['start'],j['end'])]
        # Recompute after focused retries from cached evidence (no second OCR pass).
        audit=audit_document(raw,e,rows,n,physical_pages(keys,n),OCRBudget(0))
        batches_complete=not audit['missingScanPages']
        state[doc].update(status=audit['status'],pagesRead=audit['pagesProcessed'],pagesTotal=n,pagesProcessed=audit['pagesProcessed'],batchesRead=len(keys),batchesTotal=(n+4)//5,batchesComplete=batches_complete,offers=len(rows),coverage=audit)
        results.append(dict(doc=doc,url=j['url'],start=j['start'],end=j['end'],sha256=digest,scope=j['scope'],rows=rows,reviewRequired=True,status=state[doc]['status'],pagesRead=audit['pagesProcessed'],pagesTotal=n,batchesRead=len(keys),batchesTotal=(n+4)//5,batchesComplete=batches_complete,coverage=audit,catalogSourceURL=j.get('catalogSourceURL',j['url']),scopeProof=j.get('scopeProof'),reusedExactRevisionBatches=state[doc].get('reusedExactRevisionBatches',0),reusedExactRevisionPages=state[doc].get('reusedExactRevisionPages',0)))
    persist(cache)
    return {'version':1,'updated':today_str,'dailyBatchesUsed':s['dailyBatchesUsed'],'reviewRequired':True,'jobs':results},remain




