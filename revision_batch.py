"""Conservative private candidate reuse across byte-changing official Lidl PDFs.

Exact rendered pixels at 2x, native textual layout and ordered image pixel
digests/geometry must all match at every physical page in an existing batch.
Never reuse photo geometry, never upgrade verification, never publish here.
"""
import hashlib,json,re
from pathlib import Path

def sha(b):return hashlib.sha256(b).hexdigest()
HEX=re.compile(r'[0-9a-f]{64}\Z')

def scope(job,n):
    return {k:job[k] for k in ('doc','url','start','end','retailer')}|{'pageCount':n}

def fingerprints(raw,job,n):
    import fitz
    if job['retailer']!='LIDL' or not 1<=n<=100:return None
    d=fitz.open(stream=raw,filetype='pdf')
    try:
        if len(d)!=n:return None
        values=[]
        for p in d:
            if p.rect.width<=0 or p.rect.height<=0 or p.rect.width*p.rect.height*4>12_000_000:return None
            # Disable embedded image byte copying in this text-only extraction.
            # Separate image infos record decoded native image digests and geometry.
            txt=p.get_text('dict',flags=fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES)
            blocks=[x for x in txt['blocks'] if x['type']==0]
            imgs=[(x['bbox'],x['transform'],x['width'],x['height'],x['digest'].hex()) for x in p.get_image_info(hashes=True)]
            pix=p.get_pixmap(matrix=fitz.Matrix(2,2),alpha=False)
            values.append(sha(json.dumps([p.rect[:],p.rotation,blocks,imgs,pix.width,pix.height,sha(pix.samples)],sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()))
        return {'schema':1,'engine':fitz.VersionBind,'scope':scope(job,n),'documentSHA':sha(raw),'pages':values}
    finally:d.close()

def valid(meta,digest,job,n):
    if not isinstance(meta,dict) or meta.get('schema')!=1 or meta.get('documentSHA')!=digest or meta.get('scope')!=scope(job,n):return False
    values=meta.get('pages')
    return isinstance(meta.get('engine'),str) and isinstance(values,list) and len(values)==n and all(isinstance(x,str) and HEX.fullmatch(x) for x in values)

def recover(old,old_digest,new,new_digest,job,n,clean):
    """Return candidate-only batches; clean validates the same way as fresh AI.
    No empty/partial batches, source changes, or old plan/verification reuse.
    """
    if old_digest==new_digest or not HEX.fullmatch(old_digest or '') or not HEX.fullmatch(new_digest or ''):return {}
    a=old.get('revisionFingerprintV1');b=new.get('revisionFingerprintV1')
    if not valid(a,old_digest,job,n) or not valid(b,new_digest,job,n) or a['engine']!=b['engine']:return {}
    existing=new.get('nationalBatches',{});legacy=new.get('pages',{});recovered={}
    for k in range(0,n,5):
        key=str(k);count=min(5,n-k)
        if key in existing or key in legacy or a['pages'][k:k+count]!=b['pages'][k:k+count]:continue
        batch=old.get('nationalBatches',{}).get(key)
        if not isinstance(batch,dict) or batch.get('start')!=job['start'] or batch.get('end')!=job['end']:continue
        rows=batch.get('rows');out=[]
        if not isinstance(rows,list) or not rows or len(rows)!=batch.get('count'):continue
        for r in rows:
            try:
                if not isinstance(r,dict) or r.get('document')!=old_digest or r.get('verified') is not False or r.get('sourceType')!='scan':raise ValueError()
                prefix,pg=r['source'].rsplit('#page=',1);pn=int(pg)
                if prefix!=job['url'] or not k<pn<=k+count:raise ValueError()
                # Only expected factual fields; never pass old geometry or photo proof.
                item={x:r[x] for x in ('name','brand','detail','format','price','category','condition','start','end')};item['page']=pn-k
                if 'printedPriorCandidate' in r:item['printed_prior']=r['printedPriorCandidate']
                v=clean(item,pn,k,count)
                if not v or v.get('document')!=new_digest or v.get('verified') is not False or 'photoCandidate' in v:raise ValueError()
                v['revisionReuseEvidence']={'method':'exact-render-text-native-image-batch-v1','previousDocumentSHA':old_digest,'currentDocumentSHA':new_digest,'physicalPage':pn,'pageFingerprint':b['pages'][pn-1]}
                out.append(v)
            except (TypeError,KeyError,ValueError,AttributeError):out=[];break
        if len(out)==len(rows) and len({r['id'] for r in out})==len(rows):
            recovered[key]=dict(rows=out,origin='exact-revision-batch-private',count=len(out),start=job['start'],end=job['end'])
    return recovered

def approved_seed(cache,job,new_digest,n):
    """Optional one-time exact historical proof for an otherwise un-fingerprinted
    already cached revision; no raw PDF or candidate data shipped with the seed.
    Only the explicitly audited pair and matching current fingerprint are eligible.
    """
    p=Path(__file__).with_name('revision_seed.json')
    if not p.is_file():return None
    d=json.loads(p.read_text())
    if not isinstance(d,list) or len(d)>4:return None
    matches=[e for e in d if isinstance(e,dict) and e.get('newDocumentSHA')==new_digest and e.get('oldDocumentSHA') in cache and valid(e.get('previousFingerprint'),e.get('oldDocumentSHA'),job,n)]
    if len(matches)!=1:return None
    e=matches[0];old_digest=e['oldDocumentSHA'];previous=cache[old_digest]
    fingerprint=e['previousFingerprint']
    if previous.get('revisionFingerprintV1') is not None and previous['revisionFingerprintV1']!=fingerprint:return None
    return old_digest,{**previous,'revisionFingerprintV1':fingerprint}
