import copy,hashlib,unittest,fitz,io,tempfile,json
from pathlib import Path
from unittest.mock import patch
from datetime import date
import importlib.util,sys,types
if 'requests' not in sys.modules and importlib.util.find_spec('requests') is None:sys.modules['requests']=types.ModuleType('requests')
import national_scan
from revision_batch import fingerprints,recover,sha,approved_seed
URL='https://assets.leaflets.schwarz/leaflets/pdfs/test.pdf'
JOB=dict(doc='lidl-test',retailer='LIDL',url=URL,start='2026-12-28',end='2027-01-06',scope=[{'storeId':'lidl-test','storeURL':'https://www.lidl.it/s/it-IT/supermercati/example/','checked':'2026-12-31'}])
def pdf(changed=False,metadata='a'):
 d=fitz.open()
 for n in range(11):
  p=d.new_page(width=200,height=300)
  p.insert_text((20,60),f'Prodotto {n}: EUR '+('2.99' if changed and n==0 else '1.99'))
 d.set_metadata({'title':metadata});return d.tobytes()
def prior(raw,job=JOB):
 digest=sha(raw);entry={'revisionFingerprintV1':fingerprints(raw,job,11),'nationalBatches':{},'pages':{}}
 for k in (0,5,10):
  rows=[]
  for n in range(k,min(k+5,11)):
   rows.append(dict(id=f'old-{n}',source=job['url']+'#page='+str(n+1),document=digest,verified=False,sourceType='scan',name=f'Prodotto {n}',brand='Marca',detail='',format='500 g',price=1.99,category='DISPENSA',condition='',start=job['start'],end=job['end'],printedPriorCandidate=2.49,photoCandidate={'old':'never reuse'}))
  entry['nationalBatches'][str(k)]=dict(rows=rows,origin='national-AI',count=len(rows),start=job['start'],end=job['end'])
 return entry
class RevisionBatch(unittest.TestCase):
 def setUp(self):
  self.a=pdf();self.b=pdf(True,'b');self.old=prior(self.a);self.new={'revisionFingerprintV1':fingerprints(self.b,JOB,11),'nationalBatches':{},'pages':{}}
 def recover(self,old=None,new=None):
  return recover(old or self.old,sha(self.a),new or self.new,sha(self.b),JOB,11,lambda x,p,k,count:national_scan.clean_candidate(x,JOB,sha(self.b),p,batch_start=k,batch_count=count,raw=self.b,today=date(2026,12,31)))
 def test_changed_page_rejects_entire_batch(self):
  result=self.recover();self.assertEqual(set(result),{'5','10'})
  for b in result.values():
   for r in b['rows']:
    self.assertFalse(r['verified']);self.assertNotIn('photoCandidate',r);self.assertEqual(r['document'],sha(self.b));self.assertEqual(r['printedPriorCandidate'],2.49);self.assertEqual(r['revisionReuseEvidence']['previousDocumentSHA'],sha(self.a))
 def test_actual_scope_and_version_must_match(self):
  old=copy.deepcopy(self.old);old['revisionFingerprintV1']['scope']['url']='https://assets.leaflets.schwarz/another.pdf';self.assertEqual(self.recover(old),{})
  old=copy.deepcopy(self.old);old['revisionFingerprintV1']['engine']='different';self.assertEqual(self.recover(old),{})
 def test_prior_row_must_be_unverified_and_exact_source(self):
  old=copy.deepcopy(self.old);old['nationalBatches']['5']['rows'][0]['verified']=True;self.assertEqual(set(self.recover(old)),{'10'})
  old=copy.deepcopy(self.old);old['nationalBatches']['5']['rows'][0]['source']='https://assets.leaflets.schwarz/another.pdf#page=6';self.assertEqual(set(self.recover(old)),{'10'})
 def test_no_partial_or_empty_batch_and_no_overwrite(self):
  old=copy.deepcopy(self.old);old['nationalBatches']['5']['rows']=[];self.assertEqual(set(self.recover(old)),{'10'})
  new=copy.deepcopy(self.new);new['pages']['10']=True;self.assertEqual(set(self.recover(new=new)),{'5'})
 def test_metadata_only_does_not_change_fingerprints(self):
  b=pdf(False,'different');self.assertNotEqual(sha(b),sha(self.a));self.assertEqual(fingerprints(b,JOB,11)['pages'],self.old['revisionFingerprintV1']['pages'])
 def test_seed_pinned_to_exact_audited_source_pair(self):
  with tempfile.TemporaryDirectory() as td:
   path=Path(td)/'revision_seed.json';old=copy.deepcopy(self.old);meta=old.pop('revisionFingerprintV1')
   item={'oldDocumentSHA':sha(self.a),'newDocumentSHA':sha(self.b),'previousFingerprint':meta}
   path.write_text(json.dumps([item]));cache={sha(self.a):old}
   with patch('revision_batch.Path',lambda _:Path(td)/'revision_batch.py'):
    result=approved_seed(cache,JOB,sha(self.b),11)
    self.assertEqual(result[0],sha(self.a));self.assertEqual(result[1]['revisionFingerprintV1'],meta)
    self.assertNotIn('revisionFingerprintV1',cache[sha(self.a)])
    self.assertIsNone(approved_seed(cache,JOB,'a'*64,11))
    self.assertIsNone(approved_seed(cache,{**JOB,'end':'2027-01-07'},sha(self.b),11))
    path.write_text(json.dumps([item,item]));self.assertIsNone(approved_seed(cache,JOB,sha(self.b),11))
 def test_run_national_no_ai_for_recovered_batches(self):
  # Existing previous raw is seen at same exact campaign. New source changes 1 of 11 pages.
  cache={sha(self.a):self.old,'_scheduler_v1':{'nationalJobs':{JOB['doc']:{'digest':sha(self.a),'url':JOB['url'],'start':JOB['start'],'end':JOB['end']}},'quotaTimezone':'America/Los_Angeles','budgetDay':'2026-12-31','dailyBatchesUsed':10}}
  job={**JOB,'sha256':sha(self.b)}
  # Patch job validation only to exercise scanner path offline; all raw hash checks remain.
  orig=national_scan.job_valid;national_scan.job_valid=lambda j,t:True
  try:
   result,left=national_scan.run_national(cache,None,[job],0,today=date(2026,12,31),download_fn=lambda _:self.b,scan_fn=lambda *args:(_ for _ in ()).throw(AssertionError('AI must not run')),daily_limit=450,quota='2026-12-31')
   self.assertEqual(left,0);self.assertEqual(cache['_scheduler_v1']['dailyBatchesUsed'],10);j=result['jobs'][0];self.assertEqual(j['reusedExactRevisionBatches'],2);self.assertEqual(j['reusedExactRevisionPages'],6);self.assertEqual(j['pagesRead'],6);self.assertTrue(j['reviewRequired']);self.assertNotEqual(j['status'],'complete')
  finally:national_scan.job_valid=orig
if __name__=='__main__':unittest.main()
