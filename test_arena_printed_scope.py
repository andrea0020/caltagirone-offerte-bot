import copy,datetime as dt,importlib.util,sys,types,unittest,subprocess
from unittest.mock import patch
from pathlib import Path
import fitz
if importlib.util.find_spec('requests') is None:
 sys.modules['requests']=types.ModuleType('requests');sys.modules['requests'].__spec__=importlib.util.spec_from_loader('requests',loader=None)
import arena_discovery as a
from national_scan import job_valid
D=dt.date(2027,1,1);URL='https://superconveniente.gruppoarena.it/wp-content/uploads/volantini/3-IPER-RAGUSA-GELA-VITTORIA-28-DICEMBRE-4-GENNAIO-AED51.pdf'
IDENTITY=dict(city='Ragusa',address='Via Giorgio la Pira,7',cap='97100',province='RG',coord=[36.919,14.711])
SID='superconveniente-rg-492';BRANCH='https://superconveniente.gruppoarena.it/punti-vendita/'+SID+'/'
def test_pdf():
 d=fitz.open();d.new_page(width=836.4,height=808.08);return d.tobytes()
def branch_html(address='Via Giorgio la Pira,7',city='Ragusa',cap='97100',canonical=BRANCH):
 return ('<link rel="canonical" href="'+canonical+'"><h1>SUPERCONVENIENTE</h1><div class="h2">'+address+' '+cap+' - '+city+' - RG</div><script>var all_markers = [{"url":"'+BRANCH+'","title":"SUPERCONVENIENTE","content":"'+address+'<br>'+cap+'  - RG <br>Telefono ","lat":36.919,"lng":14.711}];</script>').encode()
STORE=dict(storeId=SID,storeURL=BRANCH,format='SUPERCONVENIENTE',city='Ragusa',cap='97100',address='reverse geocoder wrong street',coord=[36.919,14.711],retailer='SUPERCONVENIENTE')
class PrintedScope(unittest.TestCase):
 def test_branch_explicit_not_reverse_geocoder(self):
  self.assertEqual(a.branch_printed_address(branch_html(),STORE),IDENTITY)
  self.assertIsNone(a.branch_printed_address(branch_html(cap='97101'),STORE))
  self.assertIsNone(a.branch_printed_address(branch_html(canonical='https://example.test/'),STORE))
  self.assertIsNone(a.branch_printed_address(branch_html(address='Via Giorgio la Pira'),STORE))
 def test_exact_address_cell_and_filename(self):
  raw=test_pdf()
  for text,expected in [(b'RAGUSA\nVIA GIORGIO LA PIRA, 7',True),(b'RAGUSA\nVIA GIORGIO LA PIRA, 17',False),(b'GELA\nVIA GIORGIO LA PIRA, 7',False),(b'RAGUSA\nVia GIORGIO LA PIRA',False),(b'RAGUSA\nALTRO TESTO\nVIA GIORGIO LA PIRA, 7',False)]:
   with patch.object(a.subprocess,'run',return_value=subprocess.CompletedProcess([],0,text,b'')) as r:
    self.assertEqual(bool(a.match_cover_address(raw,IDENTITY)),expected);self.assertLessEqual(r.call_count,5)
  self.assertTrue(a.city_in_filename('Ragusa',URL));self.assertFalse(a.city_in_filename('Ragusa',URL.replace('RAGUSA-','')))
 def test_scope_and_strict_job(self):
  raw=test_pdf();h=a.sha(raw);proof={'method':'exact-city-civic-cell-ocr','city':'Ragusa','address':'Via Giorgio la Pira,7','cap':'97100','province':'RG','documentSHA':h,'coverTextSHA':'a'*64,'cell':[.185,.411,.145,.225]}
  direct={**STORE,'storeId':'superconveniente-rg-490','storeURL':BRANCH.replace('492','490'),'city':'Vittoria','cap':'97019'}
  def fetch(url,retailer,kind):
   if kind=='pdf':return raw
   if url==BRANCH:return branch_html()
   return ('<link rel="canonical" href="'+direct['storeURL']+'"><h1>SUPERCONVENIENTE</h1><a href="'+URL+'">Volantino</a>').encode()
  state={}
  with patch.object(a,'match_cover_address',return_value=proof) as match:
   jobs,report=a.process([STORE,direct],state,D,fetch=fetch,cover=lambda *_:(True,1,'cover-ocr'),max_pdfs=1,now=dt.datetime(2027,1,1,12,tzinfo=dt.timezone.utc))
   self.assertEqual(len(jobs),1);self.assertEqual(report['pdfChecks'],1);self.assertEqual(report['aiCalls'],0);self.assertEqual(match.call_count,1);j=jobs[0]
   self.assertEqual(len(j['scope']),2);self.assertTrue(job_valid(j,D));self.assertEqual(j['scopeType'],'arena-official-store-covered-address')
   again,report2=a.process([STORE,direct],state,D,fetch=fetch,cover=lambda *_:(True,1,'cover-ocr'),max_pdfs=1,now=dt.datetime(2027,1,1,12,10,tzinfo=dt.timezone.utc))
   self.assertEqual(again,jobs);self.assertEqual(report2['pdfChecks'],0);self.assertEqual(match.call_count,1)
  bad=copy.deepcopy(j);next(x for x in bad['scope'] if x.get('coverProof'))['coverProof']['documentSHA']='b'*64;self.assertFalse(job_valid(bad,D))
  bad=copy.deepcopy(j);next(x for x in bad['scope'] if x.get('coverProof'))['coverProof']['city']='Roma';self.assertFalse(job_valid(bad,D))
  bad=copy.deepcopy(j);bad['scopeType']='arena-official-store-direct';self.assertFalse(job_valid(bad,D))
  # On a current branch that actually has a direct flyer, don't attach the
  # previously discovered alternate cover as a guessed second campaign.
  state['branches'][SID]['urls']=['https://superconveniente.gruppoarena.it/wp-content/uploads/volantini/ALTRO-28-DICEMBRE-4-GENNAIO-AED51.pdf']
  jobs2,_=a.process([STORE,direct],state,D,fetch=fetch,cover=lambda *_:(True,1,'cover-ocr'),now=dt.datetime(2027,1,1,12,15,tzinfo=dt.timezone.utc))
  orig=next(x for x in jobs2 if x['url']==URL);self.assertEqual(len(orig['scope']),1);self.assertEqual(orig['scopeType'],'arena-official-store-direct')
if __name__=='__main__':unittest.main()
