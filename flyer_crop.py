"""Private, deterministic candidate crops from the original leaflet bytes.
No network, no second AI call. Never publishes or mutates a public catalog.
"""
from pathlib import Path
from datetime import date
import hashlib,json,math,re,subprocess,unicodedata,io
from urllib.parse import urlsplit
from decimal import Decimal
FIELDS=('brand','name','format','price','start','end','source')
PHOTO_PROMPT="""
Per ogni offerta, nello STESSO JSON fornisci anche "photo": null oppure
{"product_box":[x0,y0,x1,y1],"outline_box":[x0,y0,x1,y1],"complete_package":true,"label_box":[x0,y0,x1,y1],"certainty":"high",
"brand":"identica a brand","name":"identico a name","format":"identico a format","price":0.0}.
Coordinate INTERE normalizzate 0..1000 rispetto alla pagina intera (origine alto-sinistra,
x orizzontale, y verticale; [sinistra,alto,destra,basso]). product_box racchiude
l’intera foto della referenza o confezione, con almeno un piccolo margine attorno al
profilo intero del prodotto, NON prezzo, scritte del volantino o prodotti adiacenti.
outline_box è il contorno completo visibile (dalla cima al fondo; per una bottiglia
include tappo, collo, corpo, etichetta e base). Mai ritagliare solo collo, etichetta,
porzione della scatola o pezzo non completo. complete_package è true SOLO se tutti
i bordi sono visibili, non tagliati da pagina, grafica o altri prodotti. Se invece
il prodotto è parzialmente visibile usa null, senza immaginare i pezzi mancanti. label_box racchiude invece SOLO il cartellino
della medesima offerta, contenente nome, formato e prezzo. Identifica il legame nel
layout, non indovinarlo. Usa null se confezione/taglio ambiguo, se diversi gusti o
varianti non corrispondono alla foto, se più prodotti sovrapposti, se il formato
è incerto, se il testo è illeggibile o la confezione non è distinguibile. Non
generare altre immagini e non effettuare altre chiamate. "high" solo per foto
singola inequivocabile e prezzo associato al cartellino; in dubbio null.
"""
def norm(value):
    s=unicodedata.normalize('NFKD',str(value or '')).casefold()
    return ' '.join(re.findall(r'[a-z0-9]+',''.join(c for c in s if not unicodedata.combining(c))))
def compact(v):return norm(v).replace(' ','')
def positive(v):
    try:
        x=Decimal(str(v));return x if x.is_finite() and x>0 else None
    except Exception:return None
def dates(item):
    try:
        a,b=date.fromisoformat(item['start']),date.fromisoformat(item['end']);return a<=b and (b-a).days<=45
    except (ValueError,TypeError,KeyError):return False
def box(value,*,product):
    if not isinstance(value,list) or len(value)!=4 or any(type(v) is not int or v<0 or v>1000 for v in value):return None
    x0,y0,x1,y1=value;w=x1-x0;h=y1-y0
    if w<25 or h<25 or w>850 or h>850:return None
    area=w*h/1_000_000
    if not (.003<=area<=.40 if product else .001<=area<=.40):return None
    return tuple(value)
def overlap(a,b):
    common=max(0,min(a[2],b[2])-max(a[0],b[0]))*max(0,min(a[3],b[3])-max(a[1],b[1]))
    area=lambda x:(x[2]-x[0])*(x[3]-x[1])
    return common/min(area(a),area(b))
def close(a,b):
    dx=max(0,a[0]-b[2],b[0]-a[2]);dy=max(0,a[1]-b[3],b[1]-a[3])
    return math.hypot(dx,dy)<=180
def validate_photo(item,proposal,*,digest,page,url,raw):
    if not dates(item) or not item.get('id') or not all(isinstance(item.get(k),str) and item[k].strip() for k in ('brand','name','format')) or positive(item.get('price')) is None:return None
    if digest!=hashlib.sha256(raw).hexdigest() or item.get('document')!=digest:return None
    parsed=urlsplit(url)
    if parsed.scheme!='https' or not parsed.hostname or parsed.username or parsed.password or parsed.fragment or item.get('source')!=url+'#page='+str(page) or not isinstance(page,int) or page<1:return None
    if not isinstance(proposal,dict) or proposal.get('certainty')!='high' or proposal.get('complete_package') is not True:return None
    if not all(proposal.get(k)==item[k] for k in ('brand','name','format')) or positive(proposal.get('price'))!=positive(item['price']):return None
    # Mixed variants/crops and unlabeled brands are deliberately rejected.
    if re.search(r'\b(?:vari tipi|vari gusti|vari formati|assortit\w*|oppure)\b|[/]',item['name'],re.I):return None
    a,b=box(proposal.get('product_box'),product=True),box(proposal.get('label_box'),product=False)
    outline=box(proposal.get('outline_box'),product=True)
    if a is None or b is None or outline is None or overlap(a,b)>.08 or not close(a,b):return None
    # Full product silhouette must be demonstrably inside the proposed crop,
    # and away from the original page boundaries. A touching edge fails closed.
    mx=max(3,round((a[2]-a[0])*.012));my=max(3,round((a[3]-a[1])*.012))
    if not(a[0]+mx<=outline[0]<outline[2]<=a[2]-mx and a[1]+my<=outline[1]<outline[3]<=a[3]-my):return None
    if min(outline[0],outline[1],1000-outline[2],1000-outline[3])<3:return None
    return a,b
def photo_plan(item,proposal,*,digest,page,url,raw):
    """Persist only normalized exact geometry and identity in the price cache.
    No image bytes, private credentials, OCR text, or user information.
    """
    geom=validate_photo(item,proposal,digest=digest,page=page,url=url,raw=raw)
    if not geom:return None
    a,b=geom
    return {'version':2,'docId':item['id'],'documentSHA':digest,'page':page,'source':url,
            'product_box':list(a),'outline_box':proposal['outline_box'],'complete_package':True,'label_box':list(b),'certainty':'high',
            **{k:item[k] for k in ('brand','name','format','price','start','end')}}
def ocr(im):
    stream=io.BytesIO();im.save(stream,'PNG')
    try:return subprocess.run(['tesseract','stdin','stdout','--psm','6'],input=stream.getvalue(),capture_output=True,timeout=12,check=True).stdout.decode(errors='replace')
    except (OSError,subprocess.SubprocessError):return ''
def label_evidence(item,label,package):
    # Independent OCR is a *review aid*, not an automatic release approval.
    brand=compact(item['brand']);fmt=compact(item['format']);full=compact(label);p=compact(package)
    price=positive(item['price'])
    if price is None:return False
    s=f'{price:.2f}'; before,after=s.split('.')
    price_ok=bool(re.search(r'(?<!\d)'+re.escape(before)+r'\s*[,.;]\s*'+after+r'(?!\d)',label))
    name_words=[x for x in norm(item['name']).split() if len(x)>=4 and not x.isdigit()]
    name_ok=bool(name_words) and all(t in norm(label).split() for t in name_words)
    distinct=any(t in norm(package).split() for t in name_words)
    return bool(brand and fmt and price_ok and brand in full and fmt in full and name_ok and brand in p and distinct)
def atomic_json(path,obj):
    tmp=path.with_suffix('.tmp');tmp.write_text(json.dumps(obj,ensure_ascii=False,indent=2));tmp.replace(path)
def crop_candidates(raw, digest, entries, output, *, ocr_fn=None):
    """entries: (validated_item, model_photo, absolute_page, exact_pdf_url).
    Returns per-item private review candidate references; isolates all failures.
    """
    import fitz
    from PIL import Image
    out=Path(output);out.mkdir(parents=True,exist_ok=True)
    records={}; prepared=[]
    for item,proof,page,url in entries:
        try:geometry=validate_photo(item,proof,digest=digest,page=page,url=url,raw=raw)
        except (ValueError,TypeError):geometry=None
        if geometry:prepared.append((item,proof,page,url,geometry))
    # A single box reused for different product identities indicates ambiguous layout.
    conflicted=set()
    for i,(it,_,p,_,(a,b)) in enumerate(prepared):
        for j,(other,_,p2,_,(a2,b2)) in enumerate(prepared[i+1:],i+1):
            if p==p2 and it['id']!=other['id'] and (overlap(a,a2)>.15 or overlap(b,b2)>.25):conflicted.update((i,j))
    try:pdf=fitz.open(stream=raw,filetype='pdf')
    except Exception:return records
    try:
        for i,(item,proof,page,url,(a,b)) in enumerate(prepared):
            if i in conflicted or page>len(pdf):continue
            pg=pdf[page-1]
            if pg.rotation!=0:continue
            size=pg.rect
            if not (20<=size.width<=4000 and 20<=size.height<=4000):continue
            cropid=hashlib.sha256(json.dumps([digest,page,a],separators=(',',':')).encode()).hexdigest()
            file=out/(cropid+'.webp');meta=out/(cropid+'.json')
            identity={k:item[k] for k in FIELDS};identity.update(docId=item['id'],documentSHA=digest,page=page,productBox=list(a),outlineBox=proof['outline_box'],completePackage=True,labelBox=list(b),imageEvidence=url+'#page='+str(page),candidateStatus='review_pending')
            if file.exists() and meta.exists():
                try:
                    old=json.loads(meta.read_text())
                    if all(old.get(k)==v for k,v in identity.items()) and old.get('imageSHA')==hashlib.sha256(file.read_bytes()).hexdigest():
                        records[item['id']]=old;continue
                    # Geometry collision against differently named SKU: fail closed.
                    continue
                except (OSError,ValueError):continue
            def render(rect,scale):
                clip=fitz.Rect(size.x0+rect[0]*size.width/1000,size.y0+rect[1]*size.height/1000,size.x0+rect[2]*size.width/1000,size.y0+rect[3]*size.height/1000)
                pix=pg.get_pixmap(matrix=fitz.Matrix(scale,scale),clip=clip,alpha=False)
                return Image.frombytes('RGB',(pix.width,pix.height),pix.samples)
            try:
                # Bound rendered pixel count; no huge whole-document image.
                scale=min(3,1800/max(size.width*(a[2]-a[0])/1000,size.height*(a[3]-a[1])/1000))
                im=render(a,scale)
                if min(im.size)<35 or max(im.size)<100:continue
                independently_consistent=False
                if ocr_fn is not None:
                    labelscale=min(4,1800/max(size.width*(b[2]-b[0])/1000,size.height*(b[3]-b[1])/1000))
                    label=render(b,labelscale)
                    independently_consistent=label_evidence(item,ocr_fn(label),ocr_fn(im))
                im.thumbnail((324,324));canvas=Image.new('RGB',(360,360),'white');canvas.paste(im,((360-im.width)//2,(360-im.height)//2));tmp=file.with_suffix('.tmp');canvas.save(tmp,'WEBP',quality=84);tmp.replace(file)
                identity.update(image=file.name,imageSHA=hashlib.sha256(file.read_bytes()).hexdigest(),ocrCorroborated=independently_consistent)
                atomic_json(meta,identity);records[item['id']]=identity
            except Exception:
                # Invalid image does not discard an otherwise valid price row.
                continue
    finally:pdf.close()
    return records
