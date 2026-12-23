"""Public official sources: regional edition discovery and zero-token text extraction."""
import json,re,os,io,hashlib,subprocess,tempfile,unicodedata
from datetime import date
from urllib.request import Request,urlopen
from urllib.parse import urljoin,urlsplit
from urllib.robotparser import RobotFileParser
from html.parser import HTMLParser
from pathlib import Path
import xml.etree.ElementTree as ET
ROOT=Path(os.environ.get('SV_ROOT','.'))
TODIS=[
 ('Lazio','https://www.todis.it/volantini/lazio/'),
 ('Campania-Calabria','https://www.todis.it/volantini/campania-calabria/'),
 ('Umbria-Toscana','https://www.todis.it/volantini/umbria-toscana/'),
 ('Abruzzo-Marche-Molise','https://www.todis.it/volantini/abruzzo-marche-molise/'),
 ('Puglia','https://www.todis.it/volantini/puglia/'),
 ('Sicilia','https://www.todis.it/volantini/sicilia/')]
# Source-specific, confirmed municipality and official store pages; regional flyer validity must be checked in-store.
STORES=[
 ('Lazio','Roma','Via del Poggio di Acilia 41'),('Lazio','Fiumicino','Via Arturo Pompeati Luchini 60'),('Lazio','Alatri','Via San Francesco di Fuori 2'),('Lazio','Anguillara Sabazia','Via Anguillarese 131'),('Lazio','Anzio','Viale Marconi 2'),('Lazio','Ardea','Via delle Pinete 94'),('Lazio','Ardea','Via Livorno 2'),
 ('Puglia','Bari','Strada San Girolamo 57'),('Puglia','Barletta','Via Giovanni Boccaccio 12'),('Puglia','Acquaviva delle Fonti','Via Maselli Campagna 201'),('Umbria-Toscana','Arezzo','Strada Regionale 71 Umbro Casentinese Romagnola 60'),('Umbria-Toscana','Arrone','Vocabolo Isola 5'),('Umbria-Toscana','Attigliano','Viale Cesare Battisti 34'),('Umbria-Toscana','Assisi','Via San Bernardino da Siena'),
 ('Abruzzo-Marche-Molise','Avezzano','Via dei Fiori 47'),('Abruzzo-Marche-Molise','Bolognano','Strada Statale 5 5 102'),('Sicilia','Bagheria','Via Papa Giovanni XXIII'),('Sicilia','Butera','Via Don Luigi Sturzo 80'),('Campania-Calabria','Baia Domizia','Via delle Pietre Bianche 1')]
# Official entry pages, not assumed geographic coverage. New PDF candidates are recorded for geographical validation.
REGISTRY=[
 ('Conad','https://www.conad.it/ricerca-negozi'),
 ('Lidl','https://www.lidl.it/c/volantino-lidl/s10018048'),
 ('Eurospin','https://www.eurospin.com/it-it/volantino/'),
 ('ALDI','https://www.aldi.it/volantino-online'),
 ('Penny','https://www.penny.it/offerte'),
 ('Esselunga','https://www.esselunga.it/it-it/promozioni/volantini.html'),
 ('Coop','https://www.coop.it/spesa-e-servizi'),
 ('Coop Radenza','https://coopgrupporadenza.it/'),
 ('Despar','https://www.despar.it/it/'),
 ('Famila','https://www.famila.it/'),
 ('Todis','https://www.todis.it/negozi-e-volantini/'),
 ('Pewex','https://www.pewex-supermercati.it/promozioni/volantini'),
 ('Carrefour','https://www.carrefour.it/volantino'),
 ('MD','https://www.mdspa.it/'),('ARD','https://www.arddiscount.it/volantino/'),
 ('Decò','https://supermercatideco.gruppoarena.it/volantini/'),
 ('Superconveniente','https://superconveniente.gruppoarena.it/volantini/'),
 ('Tigre','https://www.oasitigre.it/it/il-mio-negozio.906.html'),
 ('CRAI','https://www.crai.it/negozi-e-volantini'),('Pam Panorama','https://www.pampanorama.it/punti-vendita/'),
 ('Unes','https://www.unes.it/it'),('DPiù','https://www.d-piu.com/')]
UA='SpesaVicino/1.0'
def fetch(u,limit=20_000_000):
    with urlopen(Request(u,headers={'User-Agent':UA}),timeout=25) as r:
        if r.status!=200:raise ValueError('HTTP '+str(r.status))
        b=r.read(limit+1)
        if len(b)>limit:raise ValueError('dimensione')
        return b
class Links(HTMLParser):
    def __init__(self):super().__init__();self.links=[]
    def handle_starttag(self,t,a):
        h=dict(a).get('href')
        if h:self.links.append(h)
def accessible_pdf(u):
    p=Links();p.feed(fetch(u,2_000_000).decode('utf-8','replace'))
    candidates=[urljoin(u,h) for h in p.links if re.search(r'_ACC\.pdf(?:\?|$)',h,re.I) and urlsplit(urljoin(u,h)).hostname=='www.todis.it']
    if not candidates:raise ValueError('PDF accessibile assente')
    return candidates[0]
MONTH={x:i+1 for i,x in enumerate('gennaio febbraio marzo aprile maggio giugno luglio agosto settembre ottobre novembre dicembre'.split())}
def dates(heading,year):
    m=re.search(r'(?:dal|da)\s+(?:\w+\s+)?(\d{1,2})\s*(\w+)?\s+al?\s+(?:\w+\s+)?(\d{1,2})\s+(\w+)',heading.lower())
    if not m:
        m=re.search(r'dal\s+(\d{1,2})\s+al\s+(\d{1,2})\s+(\w+)',heading.lower())
        if not m:return None
        a,b,month=m.groups();m1=m2=MONTH.get(month)
    else:
        a,mo,b,month=m.groups();m1=MONTH.get(mo or month);m2=MONTH.get(month)
    if not m1 or not m2:return None
    try:
        start=date(year,m1,int(a));end=date(year if m2>=m1 else year+1,m2,int(b))
        if (end-start).days<0 or (end-start).days>45:return None
        return start.isoformat(),end.isoformat()
    except ValueError:return None
def category(name,heading):
    n=name.lower()
    if any(w in n for w in ('pasta','riso','lasagne','tortellini','spaghetti','penne')):return 'PASTA'
    if any(w in n for w in ('olio','passata','caffè','farina','sugo','legumi','tonno','latte')):return 'DISPENSA'
    if any(w in n for w in ('biscott','pandoro','panettone','cioccolat','merendin')):return 'DOLCI'
    if any(w in n for w in ('detersiv','lavatrice','asciugatutto','igienica')):return 'CASA'
    if any(w in heading.lower()+' '+n for w in ('carne','ortofrutta','fresch','surgel','salmone','mozzarella','prosciutto','formaggio')):return 'FRESCHI'
    return 'ALTRO'
def extract_text(txt,source):
    match=re.search(r'\b20\d{2}\b',txt[:500])
    if not match:return []
    year=int(match.group());results=[]
    if year<date.today().year-1 or year>date.today().year+1:return []
    for page_no,page in enumerate(txt.split('\f'),1):
        block=page.splitlines();heading=' '.join(block[:5])
        d=dates(heading,year)
        if not d:continue
        header=next((l for l in block if 'PRODOTTO' in l and 'PROMOZIONE' in l and 'PREZZO' in l),None)
        if not header:continue
        promo=header.index('PROMOZIONE');price_col=header.index('PREZZO')
        # Layout rows are separated with blank lines; require explicit pack and a single unambiguous price.
        body=page[page.find(header)+len(header):]
        for row in re.split(r'\n\s*\n',body):
            lines=[l for l in row.splitlines() if l.strip()]
            if not lines:continue
            product=' '.join(l[:promo].strip() for l in lines).strip()
            conditions=' '.join(l[promo:price_col].strip() for l in lines).strip()
            prices=' '.join(l[price_col:].strip() for l in lines).strip()
            # Price alignment may move left slightly with PDF conversion; skip ambiguous rows.
            if not product or len(product)>170 or not prices.startswith('€'):continue
            if re.search(r'\b(?:al kg|l.etto|per \d+ pezzi|paghi|omaggio|risparmi)\b',prices,re.I):continue
            if re.search(r'\bdal\s+\d|\bsolo il\b|\bsolo l.',conditions,re.I):continue
            m=re.search(r'\(\s*(\d+(?:[,.]\d+)?)\s*(kg|g|ml|cl|l|rotoli|pezzi)\b',product,re.I)
            if not m:continue
            price=re.match(r'€\s*(\d+,\d{2})(?:\s|$)',prices)
            if not price:continue
            val=float(price[1].replace(',','.'))
            if not 0<val<1000:continue
            tail=prices[price.end():]
            old=re.search(r'€\s*(\d+,\d{2})\s+prezzo senza\s+APP',tail,re.I)
            if 'solo con APP' not in prices and re.search(r'€',tail):continue
            base=float(old[1].replace(',','.')) if old else None
            name=re.sub(r'\s*\(.*','',product).strip()
            if not name or 'OMAGGIO' in name:continue
            fmt=m[1]+' '+m[2].lower().replace('pezzi','pz')
            note=('Solo con App Todis; ' if 'solo con APP' in prices else '')+' '.join(conditions.split())
            results.append(dict(name=name.capitalize(),brand='',format=fmt,price=val,base=base,baseType='Prezzo senza app riportato' if base else '',condition=note,category=category(name,heading),start=d[0],end=d[1],source=source.split('#')[0]+'#page='+str(page_no),page=page_no))
    return results
def pdftext(b):
    if not b.startswith(b'%PDF-'):raise ValueError('PDF non valido')
    with tempfile.NamedTemporaryFile(suffix='.pdf') as f:
        f.write(b);f.flush()
        return subprocess.check_output(['pdftotext','-layout',f.name,'-'],timeout=30).decode('utf8','replace')
def check_sources():
    # One request per domain per run; respect robots and never circumvent denials.
    status=[]
    for store,url in REGISTRY:
        try:
            root=urlsplit(url); robots=RobotFileParser();robots.parse(fetch(root.scheme+'://'+root.netloc+'/robots.txt',500000).decode('utf8','replace').splitlines())
            if not robots.can_fetch(UA,url):raise ValueError('robots.txt')
            h=Links();h.feed(fetch(url,2_000_000).decode('utf8','replace'))
            pdfs=list(dict.fromkeys(urljoin(url,x) for x in h.links if re.search(r'\.pdf(?:[?#]|$)',x,re.I) and re.search(r'volant|flyer|offert|_ACC|leaflet',x,re.I)))[:15]
            status.append({'store':store,'url':url,'status':'PDF da associare a edizione' if pdfs else 'pagina ufficiale, richiede adattatore','candidate_pdfs':pdfs})
        except Exception as e:
            status.append({'store':store,'url':url,'status':'accesso non disponibile o non consentito','candidate_pdfs':[]})
    return status
def main():
    out=[];status=[]
    for region,page in TODIS:
        try:
            u=accessible_pdf(page);b=fetch(u);rows=extract_text(pdftext(b),u)
            valid=[x for x in rows if x['end']>=date.today().isoformat()]
            for reg,city,address in STORES:
                if reg!=region:continue
                for x in valid:
                    item=dict(x,city=city,cap='',zone='',address=address,store='Todis',detail='',sourceType='scan',extraction='text',verified=False,observed=date.today().isoformat(),condition=(x['condition']+' · Edizione '+region+'; verifica adesione del punto vendita').strip(' ·'))
                    item['id']='todis-'+hashlib.sha256(str((city,address,x['name'],x['format'],x['price'],x['start'],x['end'])).encode()).hexdigest()[:20]
                    out.append(item)
            status.append({'store':'Todis','edition':region,'url':page,'status':'letto' if valid else 'nessuna offerta attiva validata','offers':len(valid)})
        except Exception as e:
            print(region,type(e).__name__);status.append({'store':'Todis','edition':region,'url':page,'status':'non disponibile','offers':0})
    p=ROOT/'docs/spesavicino-national.json';p.parent.mkdir(parents=True,exist_ok=True)
    # Retain previously successful, unexpired observations on transient failures.
    try:old=json.loads(p.read_text()).get('offers',[])
    except (OSError,ValueError):old=[]
    failed={x['edition'] for x in status if x['status']=='non disponibile'}
    current={x['id']:x for x in old if x['end']>=date.today().isoformat() and any(('Edizione '+e+';') in x.get('condition','') for e in failed)}
    current.update({x['id']:x for x in out})
    p.write_text(json.dumps({'version':1,'updated':date.today().isoformat(),'offers':list(current.values()),'sources':status},ensure_ascii=False,separators=(',',':')))
    print('Offerte territoriali',len(current),status)
    q=ROOT/'docs/spesavicino-sources.json';q.write_text(json.dumps({'updated':date.today().isoformat(),'sources':check_sources()},ensure_ascii=False,separators=(',',':')))
if __name__=='__main__':main()

