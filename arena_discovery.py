"""Serialized, no-AI direct Arena store -> official PDF rollover discovery."""
import argparse,calendar,collections,concurrent.futures,datetime as dt,hashlib,html,io,json,math,re,subprocess,tempfile,time,threading,unicodedata,urllib.request,urllib.error
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit,urljoin,unquote
from urllib.robotparser import RobotFileParser
from zoneinfo import ZoneInfo
HOSTS={'DECO':'supermercatideco.gruppoarena.it','SUPERCONVENIENTE':'superconveniente.gruppoarena.it'}
MONTHS={x:i+1 for i,x in enumerate('gennaio febbraio marzo aprile maggio giugno luglio agosto settembre ottobre novembre dicembre'.split())}
MON='|'.join(MONTHS)
UA='SpesaVicino/1.0'
def day(s):
 try:return dt.date.fromisoformat(s)
 except (TypeError,ValueError):return None
def now_rome():return dt.datetime.now(ZoneInfo('Europe/Rome'))
def norm(s):return ''.join(c for c in unicodedata.normalize('NFKD',str(s).lower()) if c.isalnum() and not unicodedata.combining(c))
def clean(s):return html.unescape(re.sub('<[^>]+>','',s)).strip()
def sha(b):return hashlib.sha256(b).hexdigest()
def load(p,default):return json.loads(Path(p).read_text()) if Path(p).exists() else default
def atomic(p,v):
 p=Path(p);p.parent.mkdir(parents=True,exist_ok=True);t=p.with_suffix(p.suffix+'.tmp');t.write_text(json.dumps(v,ensure_ascii=False,separators=(',',':'))+'\n');t.replace(p)
def locator(retailer):return 'https://'+HOSTS[retailer]+'/punti-vendita/'
def valid_url(value,retailer,kind='store'):
 try:
  p=urlsplit(value);host=HOSTS[retailer]
  if p.scheme!='https' or p.hostname!=host or p.port not in (None,443) or p.username or p.password or p.query or p.fragment:return False
  if kind=='pdf':return bool(re.fullmatch(r'/wp-content/uploads/volantini/[A-Za-z0-9._-]+\.pdf',p.path))
  if kind=='locator':return p.path=='/punti-vendita/'
  if kind=='robots':return p.path=='/robots.txt'
  return bool(re.fullmatch(r'/punti-vendita/[a-z0-9-]+-\d+/',p.path))
 except (ValueError,TypeError,KeyError):return False
class StrictRedirect(urllib.request.HTTPRedirectHandler):
 def __init__(self,retailer,kind):self.retailer,self.kind=retailer,kind
 def redirect_request(self,req,fp,code,msg,headers,newurl):
  if not valid_url(newurl,self.retailer,self.kind) or urlsplit(newurl).hostname!=urlsplit(req.full_url).hostname:raise ValueError('redirect not allowlisted')
  # Store and PDF fetches must retain the exact requested path.
  if urlsplit(newurl).path!=urlsplit(req.full_url).path:raise ValueError('unexpected redirect')
  return super().redirect_request(req,fp,code,msg,headers,newurl)
class HTTP:
 def __init__(self):self.robots={};self.last={};self.locks={r:threading.Lock() for r in HOSTS}
 def robots_ok(self,retailer):
  if retailer in self.robots:return self.robots[retailer] is not None
  u='https://'+HOSTS[retailer]+'/robots.txt'
  try:
   raw=self._get(u,retailer,'robots',100_000);r=RobotFileParser();r.set_url(u);r.parse(raw.decode('utf-8','replace').splitlines());self.robots[retailer]=r
  except Exception:self.robots[retailer]=None
  return self.robots[retailer] is not None
 def _get(self,url,retailer,kind,limit):
  if not valid_url(url,retailer,kind):raise ValueError('source not allowed')
  req=urllib.request.Request(url,headers={'User-Agent':UA});op=urllib.request.build_opener(StrictRedirect(retailer,kind))
  with op.open(req,timeout=18) as r:
   if r.status!=200 or r.geturl()!=url:raise ValueError('unexpected source')
   b=r.read(limit+1)
  if len(b)>limit:raise ValueError('size limit')
  return b
 def get(self,url,retailer,kind):
  if not self.robots_ok(retailer) or not self.robots[retailer].can_fetch(UA,url):raise PermissionError('robots denied/unavailable')
  # Honor explicit crawl_delay conservatively; workflow limits concurrency too.
  delay=self.robots[retailer].crawl_delay(UA) or self.robots[retailer].crawl_delay('*') or 0
  if delay>0:
   # Serialize explicit host cooldown; never use parallel requests to evade crawl delay.
   if delay>60:raise PermissionError('robots crawl delay exceeds bounded job')
   with self.locks[retailer]:
    wait=delay-(time.monotonic()-self.last.get(retailer,0))
    if wait>0:time.sleep(wait)
    try:return self._get(url,retailer,kind,40_000_000 if kind=='pdf' else 3_000_000)
    finally:self.last[retailer]=time.monotonic()
  return self._get(url,retailer,kind,40_000_000 if kind=='pdf' else 3_000_000)
def parse_locator(raw,retailer):
 s=raw.decode('utf-8','replace');m=re.search(r'var\s+all_markers\s*=\s*(\[.*?\]);',s,re.S)
 if not m:raise ValueError('official locator markers absent')
 data=json.loads(m[1]);out={};bad=0;conflicts=set()
 for x in data:
  try:
   code=str(x['codice_pv']);url=x['url'];title=clean(x['title']);content=clean(x['content'])
   address,city,cap=(z.strip() for z in content.rsplit(',',2))
   # The official locator also has geocoder-style addresses with a country
   # suffix. Accept only explicit CAP + municipality + matching title province.
   if not re.fullmatch(r'\d{5}',cap):
    tail=re.fullmatch(r'(.+?),\s*(\d{5})\s+(.+?)(?:,)?\s+([A-Z]{2}),\s*Italia',content)
    head=re.fullmatch(r'.+? a (.+?) \(([A-Z]{2})\)',title)
    if not tail or not head or norm(tail[3])!=norm(head[1]) or tail[4]!=head[2]:raise ValueError('ambiguous address suffix')
    address,cap,city=tail[1].strip(),tail[2],head[1].strip()
   fmt=re.sub(r' a .*? \([A-Z]+\)$','',title).strip();lat,lng=float(x['lat']),float(x['lng'])
   if not re.fullmatch(r'\d+',code) or not valid_url(url,retailer) or not url.endswith('-'+code+'/') or not re.fullmatch(r'\d{5}',cap) or not address or not city or not (35<lat<48 and 5<lng<20):raise ValueError('locator identity')
   sid='arena-'+code if retailer=='DECO' else urlsplit(url).path.strip('/').split('/')[-1]
   if retailer=='DECO' and not any(q in norm(fmt) for q in ('supermercati','maxistore','superstore','iperstore','gourmet','decolocal')):raise ValueError('format')
   if retailer=='SUPERCONVENIENTE' and norm(fmt)!='superconveniente':raise ValueError('format')
   item={'storeId':sid,'storeURL':url,'format':fmt,'city':city,'address':address,'cap':cap,'coord':[lat,lng],'retailer':retailer}
   if sid in out and out[sid]!=item:conflicts.add(sid)
   out[sid]=item
  except (KeyError,ValueError,TypeError):bad+=1
 for sid in conflicts:out.pop(sid,None)
 return sorted(out.values(),key=lambda x:x['storeId']),{'markers':len(data),'accepted':len(out),'invalid':bad,'conflicts':len(conflicts)}
class Branch(HTMLParser):
 def __init__(self):super().__init__(convert_charrefs=True);self.canonical=[];self.href=[];self.h1=[];self.inh=False
 def handle_starttag(self,tag,attrs):
  a=dict(attrs)
  if tag=='link' and a.get('rel','').lower()=='canonical' and a.get('href'):self.canonical.append(a['href'])
  if tag=='a' and a.get('href'):self.href.append(a['href'])
  if tag=='h1':self.inh=True
 def handle_endtag(self,tag):
  if tag=='h1':self.inh=False
 def handle_data(self,data):
  if self.inh:self.h1.append(data)
def branch_links(raw,store):
 s=raw.decode('utf-8','replace');p=Branch();p.feed(s);retailer=store['retailer']
 if p.canonical!=[store['storeURL']] or norm(' '.join(p.h1))!=norm(store['format']):raise ValueError('branch canonical/format mismatch')
 urls=sorted({urljoin(store['storeURL'],h) for h in p.href if valid_url(urljoin(store['storeURL'],h),retailer,'pdf')})
 return urls
def branch_printed_address(raw,store):
 # The canonical branch can display its real postal address while the locator
 # marker uses a different reverse-geocoded street. Require both the branch's
 # own H2 and its own single marker to independently agree on the civic address.
 if store.get('retailer')!='SUPERCONVENIENTE':return None
 try:
  branch_links(raw,store)  # canonical and format must first be verified
  text=raw.decode('utf-8','replace')
  vals=re.findall(r'<div\s+class=["\']h2["\']\s*>([^<]+)</div>',text,re.I)
  if len(vals)!=1:return None
  m=re.fullmatch(r'(.+?)\s+(\d{5})\s*-\s*(.+?)\s*-\s*([A-Z]{2})',clean(vals[0]))
  if not m:return None
  address,cap,city,province=m.groups()
  if cap!=store['cap'] or norm(city)!=norm(store['city']) or not re.search(r'[, ]\s*\d+[A-Za-z]?$',address) or len(address)>120:return None
  marker=re.search(r'var\s+all_markers\s*=\s*(\[.*?\]);',text,re.S)
  if not marker:return None
  objs=json.loads(marker[1])
  if len(objs)!=1:return None
  obj=objs[0]
  if obj.get('url')!=store['storeURL'] or norm(obj.get('title'))!=norm(store['format']):return None
  parts=re.split(r'<br\s*/?>',obj.get('content',''),flags=re.I)
  if len(parts)<2 or norm(clean(parts[0]))!=norm(address) or not re.match(r'^'+cap+r'\b',clean(parts[1])):return None
  lat,lng=float(obj['lat']),float(obj['lng'])
  if not (35<lat<48 and 5<lng<20):return None
  return {'address':address,'cap':cap,'city':city,'province':province,'coord':[lat,lng]}
 except (KeyError,ValueError,TypeError):return None

def city_in_filename(city,url):
 def slug(v):return '-'.join(re.findall(r'[a-z0-9]+',''.join(c for c in unicodedata.normalize('NFKD',v.casefold()) if not unicodedata.combining(c))))
 return bool(slug(city)) and '-'+slug(city)+'-' in '-'+slug(Path(urlsplit(url).path).stem)+'-'

def match_cover_address(raw,identity):
 # Local named-address cover cells only. Exact city + full address/civic
 # consecutively inside ONE bounded OCR cell, never a town-name-only match.
 import fitz
 from PIL import Image,ImageOps
 city,address=norm(identity['city']),norm(identity['address'])
 if not city or not address:return None
 with fitz.open(stream=raw,filetype='pdf') as d:
  page=d[0];r=page.rect
  for x0,x1,y0,y1 in ((.185,.411,.145,.225),(.40,.68,.145,.225),(.66,.98,.145,.225),(.12,.53,.14,.29),(.50,.98,.14,.29)):
   try:
    rect=fitz.Rect(r.x0+r.width*x0,r.y0+r.height*y0,r.x0+r.width*x1,r.y0+r.height*y1)
    if rect.width*5*rect.height*5>4_000_000:continue
    pix=page.get_pixmap(matrix=fitz.Matrix(5,5),clip=rect,alpha=False)
    im=ImageOps.grayscale(Image.frombytes('RGB',(pix.width,pix.height),pix.samples)).point(lambda p:255 if p>190 else 0)
    buf=io.BytesIO();im.save(buf,'PNG')
    result=subprocess.run(['tesseract','stdin','stdout','--psm','6'],input=buf.getvalue(),capture_output=True,timeout=6,check=True)
    lines=[norm(v) for v in result.stdout.decode(errors='replace').splitlines() if norm(v)]
    citykeys={city,city+norm(identity['province'])}
    if not any((lines[i] in citykeys and i+1<len(lines) and lines[i+1]==address) or lines[i] in {v+address for v in citykeys} for i in range(len(lines))):continue
    return {'method':'exact-city-civic-cell-ocr','city':identity['city'],'address':identity['address'],'cap':identity['cap'],'province':identity['province'],'documentSHA':sha(raw),'coverTextSHA':sha(result.stdout),'cell':[x0,x1,y0,y1]}
   except (OSError,ValueError,subprocess.SubprocessError):continue
 return None

def arena_scope_metadata(scope):
 covered=any(s.get('scopeEvidence')=='printed-cover-address' for s in scope)
 return ('arena-official-store-covered-address' if covered else 'arena-official-store-direct','official-arena-branch-direct-or-printed-address' if covered else 'official-arena-branch-direct-pdf')

def filename_period(url,today):
 name=unquote(urlsplit(url).path.rsplit('/',1)[-1]).lower()
 m=re.search(r'-(\d{1,2})(?:-('+MON+r'))?-(\d{1,2})-('+MON+r')(?=-|\.)',name)
 if not m:return None
 a,ma,b,mb=m.groups();m1=MONTHS[ma or mb];m2=MONTHS[mb];opts=[]
 for yr in (today.year-1,today.year,today.year+1):
  try:x=dt.date(yr,m1,int(a));y=dt.date(yr+(m2<m1),m2,int(b))
  except ValueError:continue
  if 0<=(y-x).days<=45 and y>=today and x<=today+dt.timedelta(days=21) and x>=today-dt.timedelta(days=45):opts.append((x,y))
 return (opts[0][0].isoformat(),opts[0][1].isoformat()) if len(opts)==1 else None
def date_cover(text,wanted):
 # Require both date endpoints on the actual cover, with at least one printed year.
 # OCR may replace accented weekday letters, but month/day/year must match exactly.
 a,b=map(day,wanted);s=unicodedata.normalize('NFKD',text.lower());s=''.join(c for c in s if not unicodedata.combining(c));s=' '.join(s.split())
 month=lambda m:next(k for k,v in MONTHS.items() if v==m)
 weekday=r'(?:[a-z]{3,15}\s+)?'
 ea=rf'(?<!\d){a.day}\s+{month(a.month)}(?:\s+({a.year}))?'
 eb=rf'(?<!\d){b.day}\s+{month(b.month)}(?:\s+({b.year}))?'
 # A year present and incorrect cannot be skipped by the interval pattern.
 pattern=rf'(?:valide|valido|dal|da)\s+(?:da[l]?\s+)?{weekday}{ea}\s+(?:a[l]?|fino al)\s+{weekday}{eb}(?!\s+20\d{{2}})'
 matches=list(re.finditer(pattern,s))
 return any(m.group(1) or m.group(2) for m in matches)
def cover_check(raw,wanted):
 import fitz
 from PIL import Image
 with fitz.open(stream=raw,filetype='pdf') as d:
  if len(d)<1 or len(d)>300:return False,0,None
  page=d[0];text=page.get_text()
  if date_cover(text,wanted):return True,len(d),'pdf-text'
  rect=page.rect
  if not (20<rect.width<4000 and 20<rect.height<4000):return False,len(d),None
  # Some city-specific SuperConveniente covers put the validity line below
  # large store labels/title; broad OCR misses it or corrupts accented weekdays.
  # Use bounded high-resolution central bands only after the standard checks.
  # The same exact printed endpoint/year gate remains mandatory.
  clips=[(fitz.Rect(rect.x0,rect.y0+rect.height*.80,rect.x1,rect.y1),3,6,18),(rect,1.7,11,18),(fitz.Rect(rect.x0,rect.y0,rect.x1,rect.y0+rect.height*.42),3,6,18)]
  for lo,hi,psm in ((.30,.43,11),(.32,.44,6)):
   band=fitz.Rect(rect.x0,rect.y0+rect.height*lo,rect.x1,rect.y0+rect.height*hi)
   if band.width*4<=6000 and band.height*4<=3000 and band.width*band.height*16<=6_000_000:clips.append((band,4,psm,8))
  for clip,scale,psm,timeout in clips:
   try:
    pix=page.get_pixmap(matrix=fitz.Matrix(scale,scale),clip=clip,alpha=False);buf=io.BytesIO();Image.frombytes('RGB',(pix.width,pix.height),pix.samples).save(buf,'PNG')
    r=subprocess.run(['tesseract','stdin','stdout','--psm',str(psm)],input=buf.getvalue(),capture_output=True,timeout=timeout,check=True)
    if date_cover(r.stdout.decode(errors='replace'),wanted):return True,len(d),'cover-ocr'
   except (OSError,ValueError,subprocess.SubprocessError):continue
  return False,len(d),None
def scope_entry(store,checked,html_sha,url):
 return {'storeId':store['storeId'],'storeURL':store['storeURL'],'checked':checked,'storeEvidenceSHA':html_sha,'flyerURL':url}
def job_id(retailer,url,start,end,digest):
 name=unquote(urlsplit(url).path.rsplit('/',1)[-1]).lower();prefix=re.split(r'-\d{1,2}(?:-('+MON+r'))?-\d{1,2}-('+MON+r')',name,maxsplit=1)[0];kind=re.sub(r'^\d+-','',prefix);kind=re.sub(r'^deco-','',kind);kind=re.sub(r'[^a-z0-9]+','-',kind).strip('-') or 'flyer'
 return retailer.lower()+'-'+kind+'-'+start+'-'+end+'-'+digest[:10]
def merge_jobs(existing,verified):
 # Keep other retailers and old evidence. For same official URL+SHA+dates, reuse
 # existing doc id; do not generate duplicate AI work. Preserve prior reviewed scope
 # until the printed expiry even when the branch already points to tomorrow's flyer.
 out=list(existing);lookup={(j.get('retailer'),j.get('url'),j.get('sha256'),j.get('start'),j.get('end')):i for i,j in enumerate(out)}
 for v in verified:
  k=(v['retailer'],v['url'],v['sha256'],v['start'],v['end']);i=lookup.get(k)
  if i is None:
   # Same immutable URL with different bytes must not keep two active jobs that
   # ask the scanner to fetch contradictory SHA. Old cache remains historical.
   conflict=[n for n,j in enumerate(out) if j.get('retailer')==v['retailer'] and j.get('url')==v['url'] and j.get('start')==v['start'] and j.get('end')==v['end']]
   if conflict:
    i=conflict[0];out[i]=v
   else:lookup[k]=len(out);out.append(v)
  else:
   old=out[i];current={s['storeId']:s for s in v['scope']}
   # Older v2 exact branch evidence retained; old legacy evidence kept only if
   # refreshed directly now (otherwise leave legacy job unchanged, defer upgrade).
   if any(s['storeId'] not in current and not s.get('storeEvidenceSHA') for s in old.get('scope',[])):
    merged={s['storeId']:s for s in old['scope']};merged.update({k:v for k,v in current.items() if not v.get('scopeEvidence')});out[i]={**old,'scope':sorted(merged.values(),key=lambda x:x['storeId'])}
    continue
   for s in old.get('scope',[]):
    if s.get('storeEvidenceSHA') and s.get('flyerURL')==v['url']:current.setdefault(s['storeId'],s)
   scope=sorted(current.values(),key=lambda x:x['storeId']);kind,method=arena_scope_metadata(scope);out[i]={**v,'doc':old['doc'],'scope':scope,'scopeType':kind,'scopeProof':{**v['scopeProof'],'method':method,'declaredStoreCount':len(scope)}}
 return out
def process(stores,state,today,*,fetch,cover=cover_check,local_pdfs=None,max_pages=90,max_pdfs=7,workers=4,recheck_hours=10,now=None):
 now=now or now_rome();stamp=today.isoformat();local_pdfs=local_pdfs or {};branches=state.setdefault('branches',{});documents=state.setdefault('documents',{})
 def stale(s):
  old=branches.get(s['storeId'],{});last=old.get('attemptAt',0)
  if s['retailer']=='SUPERCONVENIENTE' and old.get('status')=='ok' and old.get('urls')==[] and 'printedAddress' not in old:return True # one bounded state migration
  return not(last and now.timestamp()-last<recheck_hours*3600 and old.get('status')=='ok')
 queue=sorted((s for s in stores if stale(s)),key=lambda s:(branches.get(s['storeId'],{}).get('attemptAt',0),s['retailer'],s['storeId']))[:max_pages]
 def check(s):
  try:
   raw=fetch(s['storeURL'],s['retailer'],'store');urls=branch_links(raw,s)
   return s,{'status':'ok','checked':stamp,'attemptAt':now.timestamp(),'htmlSHA':sha(raw),'urls':urls,'storeURL':s['storeURL'],'printedAddress':branch_printed_address(raw,s)}
  except Exception as e:return s,{'status':'failed','attemptAt':now.timestamp(),'error':type(e).__name__,'storeURL':s['storeURL']}
 with concurrent.futures.ThreadPoolExecutor(max_workers=max(1,min(4,workers))) as ex:
  for s,r in ex.map(check,queue):branches[s['storeId']]=r
 grouped=collections.defaultdict(list);pending=collections.Counter()
 for s in stores:
  record=branches.get(s['storeId'],{})
  if record.get('status')!='ok' or record.get('storeURL')!=s['storeURL'] or not day(record.get('checked')):continue
  # Scope is based solely on a branch's actual direct link; stale link evidence
  # older than 36h is not used to create/expand a new job.
  if (today-day(record['checked'])).days>1:continue
  for url in record['urls']:
   period=filename_period(url,today)
   if period:grouped[(s['retailer'],url,period)].append(scope_entry(s,record['checked'],record['htmlSHA'],url))
   else:pending['expired_or_unrecognized_filename']+=1
 verified=[];download_count=0;seen_sha={};address_budget=2
 for (retailer,url,interval),scope in sorted(grouped.items(),key=lambda x:(-len(x[1]),x[0][1])):
  doc=documents.get(url,{})
  # Reuse the normally downloaded verified local PDF. Only missing-link
  # canonical branches with a fresh exact civic address and named city in
  # the edition filename are eligible. No extra AI or guessed assignments.
  candidates=[]
  if retailer=='SUPERCONVENIENTE':
   for st in stores:
    rec=branches.get(st['storeId'],{});identity=rec.get('printedAddress')
    if st['retailer']==retailer and rec.get('status')=='ok' and rec.get('checked')==stamp and rec.get('storeURL')==st['storeURL'] and rec.get('urls')==[] and identity and rec.get('htmlSHA') and city_in_filename(identity['city'],url):
     candidates.append((st,rec))
  # A single missing branch per named local document, at most two bounded
  # OCR address checks per run. Ambiguity stays in review, never fans out.
  candidates=sorted(candidates,key=lambda x:x[0]['storeId']) if len(candidates)==1 else []
  candidate_signature=sha(json.dumps([[s['storeId'],r['htmlSHA'],r['printedAddress']] for s,r in candidates],sort_keys=True).encode())
  if doc.get('checked')==stamp and doc.get('status')=='verified' and tuple(doc.get('period',[]))==interval and (not candidates or doc.get('coverCandidatesSHA')==candidate_signature or address_budget<=0):pass
  elif doc.get('status')=='failed' and now.timestamp()-doc.get('attemptAt',0)<4*3600:
   pending['pdf_retry_wait']+=1;continue
  else:
   if download_count>=max_pdfs:pending['pdf_budget']+=1;continue
   download_count+=1
   try:
    local=local_pdfs.get(url) or local_pdfs.get(Path(urlsplit(url).path).name)
    raw=Path(local).read_bytes() if local else fetch(url,retailer,'pdf')
    if not raw.startswith(b'%PDF-') or len(raw)>40_000_000:raise ValueError('invalid pdf')
    h=sha(raw)
    if (h,interval) in seen_sha:ok,pages,method=seen_sha[(h,interval)]
    else:ok,pages,method=seen_sha.setdefault((h,interval),cover(raw,interval))
    if not ok:raise ValueError('printed cover interval unverified')
    covered=[];attempted=not candidates
    for st,rec in candidates:
     if address_budget<=0:break
     address_budget-=1;attempted=True
     match=match_cover_address(raw,rec['printedAddress'])
     if match:
      covered.append({**scope_entry(st,stamp,rec['htmlSHA'],url),'scopeEvidence':'printed-cover-address','coverProof':match})
    doc={'status':'verified','checked':stamp,'attemptAt':now.timestamp(),'period':list(interval),'sha256':h,'pages':pages,'coverMethod':method,'coverCandidatesSHA':candidate_signature if attempted else None,'coverAddressScopes':covered}
   except Exception as e:
    doc={'status':'failed','checked':stamp,'attemptAt':now.timestamp(),'period':list(interval),'reason':type(e).__name__};pending['pdf_or_cover_failed']+=1
   documents[url]=doc
  if doc.get('status')!='verified':continue
  a,b=interval
  approved={st['storeId']:rec for st,rec in candidates}
  for entry in doc.get('coverAddressScopes',[]):
   rec=approved.get(entry.get('storeId'));proof=entry.get('coverProof',{})
   if rec and rec.get('htmlSHA')==entry.get('storeEvidenceSHA') and proof.get('documentSHA')==doc['sha256'] and entry.get('flyerURL')==url:scope.append(entry)
  scope=sorted({s['storeId']:s for s in scope}.values(),key=lambda x:x['storeId'])
  kind,scope_method=arena_scope_metadata(scope)
  verified.append({'doc':job_id(retailer,url,a,b,doc['sha256']),'retailer':retailer,'url':url,'start':a,'end':b,'sha256':doc['sha256'],'scope':scope,'scopeType':kind,'catalogSourceURL':locator(retailer),'scopeProof':{'method':scope_method,'declaredStoreCount':len(scope),'printedStart':a,'printedEnd':b,'coverMethod':doc['coverMethod'],'documentSHA':doc['sha256']}})
 return verified,{'branchChecks':len(queue),'branchSuccess':sum(branches.get(s['storeId'],{}).get('status')=='ok' for s in stores),'branchFailures':sum(branches.get(s['storeId'],{}).get('status')=='failed' for s in stores),'pdfChecks':download_count,'verifiedJobs':len(verified),'addressCoverChecks':2-address_budget,'pending':dict(pending),'aiCalls':0}
def main():
 p=argparse.ArgumentParser();p.add_argument('--jobs',default='data/national-ai-jobs.json');p.add_argument('--state',default='data/arena-discovery-state.json');p.add_argument('--report',default='data/arena-discovery-report.json');p.add_argument('--date');p.add_argument('--max-pages',type=int,default=90);p.add_argument('--max-pdfs',type=int,default=7);p.add_argument('--workers',type=int,default=4);p.add_argument('--fixture-directory');p.add_argument('--fixture-pdfs');a=p.parse_args()
 t=day(a.date) if a.date else now_rome().date();assert t
 state=load(a.state,{});existing=load(a.jobs,[]);assert isinstance(existing,list);stores=[];meta={};http=HTTP();local={}
 if a.fixture_directory:
  base=Path(a.fixture_directory);r='DECO';raw=(base/'locator.html').read_bytes();s,m=parse_locator(raw,r);stores+=s;meta[r]=m
  # Local fixtures are read-only and always require independent branch HTML checks.
  def fetch(url,retailer,kind):
   if kind=='store':
    code=urlsplit(url).path.strip('/').split('-')[-1];return (base/('arena-'+code+'.html')).read_bytes()
   raise ValueError('fixture missing exact PDF')
  if a.fixture_pdfs:
   for f in Path(a.fixture_pdfs).glob('*.pdf'):local[f.name]=str(f)
   for j in existing:
    if j['retailer']=='DECO' and j['doc'].startswith('deco-superstore-'):
     f=Path(a.fixture_pdfs)/(j['doc']+'.pdf')
     if f.exists():local[j['url']]=str(f)
 else:
  fetch=http.get
  for r in HOSTS:
   try:raw=fetch(locator(r),r,'locator');s,m=parse_locator(raw,r);stores+=s;meta[r]=m
   except Exception as e:meta[r]={'failed':type(e).__name__}
 v,report=process(stores,state,t,fetch=fetch,local_pdfs=local,max_pages=max(0,min(250,a.max_pages)),max_pdfs=max(0,min(12,a.max_pdfs)),workers=a.workers)
 merged=merge_jobs(existing,v);atomic(a.jobs,merged);atomic(a.state,state);atomic(a.report,{**report,'date':t.isoformat(),'locators':meta,'jobs':[{'doc':x['doc'],'start':x['start'],'end':x['end'],'stores':len(x['scope']),'sha256':x['sha256']} for x in v]});print(json.dumps({**report,'locators':meta},ensure_ascii=False))
if __name__=='__main__':main()


