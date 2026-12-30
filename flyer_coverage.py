"""Independent, conservative per-physical-page flyer completeness diagnostics.
No model/API calls, no publication, no raw OCR text retained.
A price signal is evidence for review, NOT a count of products or proof of coverage.
"""
import re, subprocess, time
from datetime import date
from decimal import Decimal, InvalidOperation
from collections import defaultdict

VERSION=1
# Exact two decimal places. Dot only when an adjacent currency symbol exists.
TOKEN=re.compile(r'(?<![\d.,/])(?P<lead>(?:€|EUR)\s*)?(?P<num>\d{1,4}[,.]\d{2})(?P<trail>\s*(?:€|EUR))?(?![\d.,/])',re.I)
UNIT_AFTER=re.compile(r'^\s*(?:€\s*)?(?:/\s*(?:k?g|l(?:t|itro)?|100\s*g|pz|pezzo)|(?:al|per)\s+(?:kg|chilo|litro|l|100\s*g|pz))\b',re.I)
REFERENCE_BEFORE=re.compile(r'(?:prezzo\s+(?:precedente|pieno|originario|di\s+listino)|anzich[eé]|prima|invece\s+di|risparmi(?:o|a)|sconto|al\s+kg|al\s+litro|€/kg|€/l|per\s+kg|per\s+litro)\s*[:=]?\s*$',re.I)
REFERENCE_AFTER=re.compile(r'^\s*(?:prezzo\s+(?:precedente|pieno|originario)|di\s+listino|di\s+sconto|di\s+risparmio)\b',re.I)

def cents(value):
    if isinstance(value,bool):return None
    try:
        v=Decimal(str(value).replace(',','.'))
        if not v.is_finite() or not 0<v<10000:return None
        return int((v*100).quantize(Decimal('1')))
    except (InvalidOperation,ValueError,TypeError):return None

def price_evidence(text):
    strong=set();weak=set();excluded=0
    # Preserve line context: avoid claiming distant words refer to a price.
    for line in str(text).replace('\xa0',' ').replace('\u202f',' ').splitlines():
        for m in TOKEN.finditer(line):
            explicit=bool(m['lead'] or m['trail'])
            if '.' in m['num'] and not explicit:continue
            val=cents(m['num'])
            if not val:continue
            before=line[max(0,m.start()-45):m.start()].rstrip(' ·•')
            after=line[m.end():m.end()+45]
            if REFERENCE_BEFORE.search(before) or REFERENCE_AFTER.match(after) or UNIT_AFTER.match(after):
                excluded+=1;continue
            (strong if explicit else weak).add(val)
    weak-=strong
    # Persist only derived prices, never OCR text. Low evidence can only trigger review.
    return dict(strong=sorted(strong),weak=sorted(weak),excludedReferenceOrUnit=excluded,
                readableChars=len(re.findall(r'[A-Za-zÀ-öø-ÿ0-9]',str(text))))

class OCRBudget:
    """Shared bounded local CPU budget, never an AI quota."""
    def __init__(self,max_pages=24,max_seconds=100,clock=time.monotonic):
        self.remaining=max(0,min(60,int(max_pages)))
        self.clock=clock;self.deadline=clock()+max_seconds
    def take(self):
        if self.remaining<=0 or self.clock()>=self.deadline:return False
        self.remaining-=1;return True

def read_page(page,budget):
    try:text=page.get_text("text")
    except Exception:text=''
    embedded=price_evidence(text)
    # Rich embedded text is cheap. Sparse/hybrid/raster pages require OCR.
    # No-price signals on text-rich ads are not proof of no products.
    markers=len(embedded['strong'])+len(embedded['weak'])
    try: has_images=bool(page.get_image_info())
    except Exception: has_images=True
    if (embedded['readableChars']>=120 and (markers or not has_images)) or (embedded['readableChars']>=40 and markers>=2):
        return dict(embedded,method='pdf-text',state='read')
    if not budget.take():return dict(embedded,method='pdf-text',state='pending-ocr')
    try:
        import fitz
        scale=min(3,1800/max(page.rect.width,page.rect.height,1))
        pix=page.get_pixmap(matrix=fitz.Matrix(scale,scale),colorspace=fitz.csGRAY,alpha=False)
        out=subprocess.run(['tesseract','stdin','stdout','--psm','11'],input=pix.tobytes('png'),
                           stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=8,check=True)
        other=price_evidence(out.stdout.decode('utf-8','replace'))
        strong=set(embedded['strong'])|set(other['strong'])
        weak=(set(embedded['weak'])|set(other['weak']))-strong
        evidence=dict(strong=sorted(strong),weak=sorted(weak),excludedReferenceOrUnit=max(embedded['excludedReferenceOrUnit'],other['excludedReferenceOrUnit']),
                      readableChars=max(embedded['readableChars'],other['readableChars']))
        return dict(evidence,method='pdf-text+local-ocr',state='read' if evidence['readableChars']>=20 or strong or weak else 'unreadable')
    except Exception:
        return dict(embedded,method='pdf-text+local-ocr',state='ocr-failed')

def row_page(row):
    try:return int(row['source'].rsplit('#page=',1)[1])
    except (KeyError,ValueError,TypeError,IndexError,AttributeError):return None

def physical_pages(batch_keys,n):
    out=set()
    for k in batch_keys:
        try:start=int(k)
        except (TypeError,ValueError):continue
        if start<0 or start>=n or start%5:continue
        out.update(range(start+1,min(n,start+5)+1))
    return out

# Date sub-windows printed inside a campaign can differ from its cover.
# These signals only quarantine candidates for review; they never infer
# a date from a neighboring page, overwrite a row, or trigger an AI retry.
DATE_HEADING=re.compile(r'\b(?:da|dal)\s+(?:(?:luned[iì]|marted[iì]|mercoled[iì]|gioved[iì]|venerd[iì]|sabato|domenica)\s+)?(\d{1,2})\s*/\s*(\d{1,2})(?![\d/])(?:\s+(?:al|fino\s+al)\s+(\d{1,2})\s*/\s*(\d{1,2})(?![\d/]))?',re.I)

def campaign_period(entry):
    try:
        p=entry['campaign'];a=date.fromisoformat(p['start']);b=date.fromisoformat(p['end'])
        if a<=b and (b-a).days<=90:return a,b
    except (KeyError,TypeError,ValueError):pass
    return None

def page_date_windows(text,period):
    if period is None:return []
    a,b=period
    def candidates(day,month):
        found=[]
        for year in range(a.year,b.year+1):
            try:
                dt=date(year,int(month),int(day))
                if a<=dt<=b:found.append(dt)
            except ValueError:pass
        return found
    windows=set()
    for m in DATE_HEADING.finditer(str(text)):
        starts=candidates(m[1],m[2])
        if len(starts)!=1:continue
        ends=candidates(m[3],m[4]) if m[3] else []
        if m[3] and (len(ends)!=1 or ends[0]<starts[0]):continue
        windows.add((starts[0].isoformat(),ends[0].isoformat() if ends else ''))
    return [dict(start=s,end=e or None) for s,e in sorted(windows)]

def date_diagnostics(result,windows,rows):
    if not windows:return result
    ids=[]
    for r in rows:
        start=r.get('start');end=r.get('end')
        if not isinstance(start,str) or not isinstance(end,str):continue
        if not any(w['start']<=start<=end and (w['end'] is None or end<=w['end']) for w in windows):
            if isinstance(r.get('docId'),str):ids.append(r['docId'])
            else:ids.append(str(r.get('name',''))[:100])
    return dict(result,printedDateWindows=windows,dateReviewRequired=len(windows)>1 or (bool(rows) and any(w['end'] is None for w in windows)) or bool(ids),dateMismatchRows=sorted(set(ids)))

def page_status(page,scanned,evidence,rows):
    # Distinct candidate rows; multiple stores/identical facts do not inflate coverage.
    unique={(str(r.get('brand','')),str(r.get('name','')),str(r.get('format','')),str(r.get('condition','')),cents(r.get('price')),str(r.get('start','')),str(r.get('end',''))) for r in rows}
    prices={cents(r.get('price')) for r in rows}-{None}
    references={cents(r.get('printedPriorCandidate')) for r in rows}|{cents(r.get('base')) for r in rows if str(r.get('baseType','')).startswith('Prezzo precedente stampato')}
    references-={None}
    result=dict(page=page,candidateRows=len(unique),state='not-processed')
    if not scanned:return result
    if evidence is None:return dict(result,state='pending-evidence')
    strong=set(evidence['strong']);weak=set(evidence['weak'])
    unmatched_strong=strong-prices-references;unmatched_weak=weak-prices-references
    result.update(evidenceMethod=evidence['method'],priceSignals=len(strong|weak),unmatchedStrongCents=sorted(unmatched_strong),unmatchedWeakCents=sorted(unmatched_weak))
    if evidence['state']=='pending-ocr':state='pending-evidence'
    elif evidence['state'] in ('unreadable','ocr-failed'):state='unreadable-evidence'
    elif (not rows and (unmatched_strong or len(unmatched_weak)>=2)) or len(unmatched_strong)>=2 or (len(unmatched_weak)>=3 and len(unmatched_weak)>len(prices)):state='possible-gap'
    elif unmatched_strong or unmatched_weak:state='weak-signal-review'
    elif strong or weak:state='price-signals-explained'
    elif not rows:state='no-price-signal-review'
    else:state='candidate-rows-no-price-signal'
    return dict(result,state=state)

def audit_document(raw,entry,rows,n,scanned,ocr_budget):
    # Entry is keyed by exact PDF SHA outside this function. Same immutable bytes reuse proof.
    cache=entry.setdefault('pageCoverageEvidenceV1',{})
    period=campaign_period(entry)
    date_cache=entry.setdefault('pageDateEvidenceV1',{})
    if period is not None:
        date_key=[p.isoformat() for p in period]
        if date_cache.get('campaign')!=date_key:
            date_cache.clear();date_cache.update(campaign=date_key,pages={})
    dates=date_cache.get('pages',{}) if period is not None else {}
    by_page=defaultdict(list)
    for row in rows:
        page=row_page(row)
        if page and 1<=page<=n:by_page[page].append(row)
    result=[]
    try:
        import fitz
        with fitz.open(stream=raw,filetype='pdf') as doc:
            if len(doc)!=n:raise ValueError('physical page mismatch')
            for page in range(1,n+1):
                key=str(page);old=cache.get(key)
                if page in scanned and (old is None or old.get('state')=='pending-ocr'):
                    current=read_page(doc[page-1],ocr_budget)
                    # Retry local OCR only when not yet attempted; don't rerun identical failures hourly.
                    cache[key]=current
                if period is not None and page in scanned and key not in dates:
                    try:dates[key]=page_date_windows(doc[page-1].get_text("text"),period)
                    except Exception:pass
                s=page_status(page,page in scanned,cache.get(key),by_page[page])
                result.append(date_diagnostics(s,dates.get(key,[]) if page in scanned else [],by_page[page]))
    except Exception:
        result=[date_diagnostics(page_status(page,page in scanned,cache.get(str(page)),by_page[page]),dates.get(str(page),[]) if page in scanned else [],by_page[page]) for page in range(1,n+1)]
    missing=[r['page'] for r in result if r['state']=='not-processed']
    pending=[r['page'] for r in result if r['state']=='pending-evidence']
    suspect=[r['page'] for r in result if r['state']=='possible-gap']
    date_review=[r['page'] for r in result if r.get('dateReviewRequired')]
    review=[r['page'] for r in result if r['state'] not in ('not-processed','price-signals-explained') or r.get('dateReviewRequired')]
    # This metric is intentionally NOT 'complete'; one-to-many prices and OCR omissions mean manual/independent ground truth still required.
    status='pending' if missing else ('audit-pending' if pending else ('review-needed' if review else 'scanned-review-required'))
    return dict(version=VERSION,status=status,pagesTotal=n,pagesProcessed=len(scanned),pagesWithCandidates=sum(bool(r['candidateRows']) for r in result),missingScanPages=missing,pendingEvidencePages=pending,suspectPages=suspect,reviewPages=review,dateReviewPages=date_review,dateMismatchRows=sum(len(r.get('dateMismatchRows',[])) for r in result),pages=result,completenessProven=False)

def retryable_empty_pages(audit,entry):
    """High-signal empty pages only; at most one charged focused retry per exact PDF SHA and page.
    Other ambiguity stays in the review queue, not in an infinite AI retry loop.
    """
    attempts=entry.setdefault('pageCoverageRetriesV1',{})
    return [r['page'] for r in audit['pages'] if r['state']=='possible-gap' and not r['candidateRows'] and str(r['page']) not in attempts]
