import io, unittest, subprocess
from unittest.mock import patch
from PIL import Image
import fitz
import arena_discovery as a
class TestCover(unittest.TestCase):
 def render(self):
  d=fitz.open();d.new_page(width=836.4,height=808.08);return d.tobytes()
 def test_fallback_strict(self):
  expected=('2026-12-28','2027-01-04')
  with patch.object(a.subprocess,'run') as r:
   def invoke(*args,**kwargs):
    im=Image.open(io.BytesIO(kwargs['input']))
    if r.call_count<=3:return subprocess.CompletedProcess(args,0,b'No dates',b'')
    self.assertLessEqual(kwargs['timeout'],8);self.assertLessEqual(im.width*im.height,6_010_000)
    return subprocess.CompletedProcess(args,0,b'OFFERTE VALIDE DA LUNEDI 28 DICEMBRE 2026 A LUNEDI 4 GENNAIO 2027',b'')
   r.side_effect=invoke
   self.assertEqual(a.cover_check(self.render(),expected),(True,1,'cover-ocr'))
   self.assertEqual(r.call_count,4)
 def test_mismatch_and_no_year(self):
  for text in ['OFFERTE VALIDE DA LUNEDI 28 DICEMBRE 2025 A LUNEDI 4 GENNAIO 2027','OFFERTE VALIDE DA LUNEDI 28 DICEMBRE 2026 A LUNEDI 5 GENNAIO 2027','OFFERTE VALIDE DA LUNEDI 28 DICEMBRE A LUNEDI 4 GENNAIO']:
   with patch.object(a.subprocess,'run',return_value=subprocess.CompletedProcess([],0,text.encode(),b'')) as r:
    self.assertEqual(a.cover_check(self.render(),('2026-12-28','2027-01-04')),(False,1,None));self.assertEqual(r.call_count,5)
if __name__=='__main__':unittest.main()
class TestLocator(unittest.TestCase):
 def test_address_suffix(self):
  import json
  marker={'codice_pv':'477','url':'https://superconveniente.gruppoarena.it/punti-vendita/superconveniente-ct-477/','title':'SUPERCONVENIENTE a Catania (CT)','content':'Via S. Giuseppe Alla Rena, 67, 95121 Catania CT, Italia','lat':37.4,'lng':15.1}
  def parse(m):
   return a.parse_locator(('var all_markers = '+json.dumps([m])+';').encode(),'SUPERCONVENIENTE')[0]
  r=parse(marker);self.assertEqual(len(r),1);self.assertEqual((r[0]['address'],r[0]['city'],r[0]['cap']),('Via S. Giuseppe Alla Rena, 67','Catania','95121'))
  for c in ('Via S. Giuseppe Alla Rena, 67, Catania CT, Italia','Via S. Giuseppe Alla Rena, 67, 95121 Catania RG, Italia','Via S. Giuseppe Alla Rena, 67, 95121 Ragusa CT, Italia'):
   self.assertEqual(parse({**marker,'content':c}),[])
