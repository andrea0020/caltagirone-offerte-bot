import io,hashlib,copy,unittest
from datetime import date
import fitz
from pypdf import PdfReader
import importlib.util,sys,types
# Tests inject all network suppliers; optional stub keeps these offline tests runnable locally.
if importlib.util.find_spec('requests') is None:sys.modules['requests']=types.ModuleType('requests')
import national_scan,scan
from flyer_coverage import OCRBudget,audit_document,physical_pages,price_evidence,retryable_empty_pages,page_date_windows,date_diagnostics

def synthetic_pdf():
    doc=fitz.open()
    lines=[
        'Prodotto A speciale EUR 1,99',
        'Prodotto B speciale EUR 2,49',
        'Nessuna offerta: informazioni e orari di apertura',
        'Prezzo precedente: EUR 9,99\nEUR 2,49/kg\nRisparmio: EUR 2,00',
        'Prodotto E speciale 3,99',
        'Prodotto F speciale EUR 4,99',
    ]
    for line in lines:
        page=doc.new_page(width=600,height=800)
        page.insert_text((50,50),line,fontsize=15)
        page.insert_textbox(fitz.Rect(50,150,550,450),('Informazioni prodotto confezione speciale supermercato senza collegamenti esterni. ' * 4),fontsize=12)
    return doc.tobytes()

def row(price,page,brand='Marca',name='Prodotto'):
    return dict(name=name,brand=brand,detail='',format='500 g',condition='',category='DISPENSA',price=price,page=page,start='2026-12-28',end='2027-01-03',photo=None)

class Coverage(unittest.TestCase):
    def test_sprint_expands_only_local_ocr_budget(self):
        from unittest.mock import patch
        for sprint,pages,seconds,cap in [(True,60,180,450),(False,24,100,100)]:
            with patch.object(national_scan,'PREPARATION_SPRINT_ACTIVE',sprint):
                b=national_scan.coverage_ocr_budget()
                self.assertEqual(b.remaining,pages)
                self.assertGreater(b.deadline-b.clock(),seconds-1)
                self.assertLessEqual(b.deadline-b.clock(),seconds)
                self.assertEqual(national_scan.daily_cap(),cap)
                self.assertTrue(all(b.take() for _ in range(pages)))
                self.assertFalse(b.take())

    def test_date_window_cross_year_and_mixed(self):
        p=(date(2026,12,28),date(2027,1,6))
        w=page_date_windows('Da lunedì 28/12 al 6/01\nDa mercoledì 30/12 al 3/01\nDa lunedì 4/01',p)
        self.assertEqual(w,[{'start':'2026-12-28','end':'2027-01-06'},{'start':'2026-12-30','end':'2027-01-03'},{'start':'2027-01-04','end':None}])
        a=date_diagnostics({},w,[{'docId':'a','start':'2026-12-28','end':'2027-01-06'}])
        self.assertTrue(a['dateReviewRequired']) # mixed page requires review even though whole-campaign match exists
        self.assertEqual(a['dateMismatchRows'],[])
        self.assertEqual(page_date_windows('da 31/02 al 6/01; da 4/01/2027; 53/2026',p),[])

    def test_future_page_dates_quarantine_cached_candidates_no_ai(self):
        doc=fitz.open()
        for line in ['Da lunedi 4/01 al 6/01','Da lunedi 28/12 al 6/01','Da lunedi 4/01','Da lunedi 28/12 al 3/01','No date heading']:
            p=doc.new_page(width=600,height=800)
            p.insert_text((50,50),line+'\nProdotto EUR 1,99',fontsize=15)
            p.insert_textbox(fitz.Rect(50,150,550,450),('Informazioni prodotto confezione speciale supermercato. '*4))
        raw=doc.tobytes();entry={'campaign':{'start':'2026-12-28','end':'2027-01-06'}}
        rows=[dict(row(1.99,n),docId=str(n),source='https://x#page='+str(n),end='2027-01-06') for n in range(1,6)]
        original=copy.deepcopy(rows)
        a=audit_document(raw,entry,rows,5,set(range(1,6)),OCRBudget(0))
        self.assertEqual(a['dateReviewPages'],[1,3,4])
        self.assertEqual(a['dateMismatchRows'],3)
        self.assertEqual(a['pages'][0]['dateMismatchRows'],['1'])
        self.assertEqual(a['pages'][1]['dateMismatchRows'],[])
        self.assertNotIn('printedDateWindows',a['pages'][4])
        self.assertEqual(rows,original)
        self.assertEqual(retryable_empty_pages(a,entry),[])
        dates=copy.deepcopy(entry['pageDateEvidenceV1'])
        rows[0]['start']='2027-01-04'
        b=audit_document(raw,entry,rows,5,set(range(1,6)),OCRBudget(0))
        self.assertEqual(b['dateMismatchRows'],2)
        self.assertEqual(entry['pageDateEvidenceV1'],dates)

    def test_price_semantics_conservative(self):
        e=price_evidence('€ 1,99\nanziché € 4,99\n€ 5,00/kg\n2,99 per litro\n3,99\nprezzo precedente: 6,99\n14.12.2026\n0,00\nrisparmio: 0,50')
        self.assertEqual(e['strong'],[199])
        self.assertEqual(e['weak'],[399])
        self.assertGreaterEqual(e['excludedReferenceOrUnit'],4)

    def test_page_counts_and_gap(self):
        raw=synthetic_pdf();entry={}
        rows=[dict(row(1.99,1),source='https://x#page=1')]
        a=audit_document(raw,entry,rows,6,physical_pages(['0'],6),OCRBudget(0))
        self.assertEqual(a['pagesTotal'],6);self.assertEqual(a['pagesProcessed'],5)
        self.assertEqual(a['missingScanPages'],[6])
        self.assertIn(2,a['suspectPages']);self.assertIn(3,a['reviewPages'])
        self.assertFalse(a['completenessProven'])
        self.assertEqual(retryable_empty_pages(a,entry),[2])
        entry['pageCoverageRetriesV1']['2']={'status':'attempted'}
        self.assertEqual(retryable_empty_pages(a,entry),[])

    def test_national_focus_rescan_once_in_quota(self):
        raw=synthetic_pdf();digest=hashlib.sha256(raw).hexdigest();today=date(2026,12,29)
        job=dict(doc='lidl-test',retailer='LIDL',url='https://assets.leaflets.schwarz/leaflets/pdfs/test.pdf',start='2026-12-28',end='2027-01-03',sha256=digest,scope=[dict(storeId='lidl-x',storeURL='https://www.lidl.it/s/it-IT/test/',checked=today.isoformat())])
        cache={'_scheduler_v1':{'quotaTimezone':'America/Los_Angeles','budgetDay':'2026-12-29','dailyBatchesUsed':0}};calls=[];checkpoints=[]
        def fake(client,pdf,context):
            n=len(PdfReader(io.BytesIO(pdf)).pages)
            calls.append((n,context.copy()))
            if context.get('focus'):return {'offers':[row(2.49,1,name='Prodotto B')]}
            return {'offers':[row(1.99 if n==5 else 4.99,1)]}
        def persist(v):checkpoints.append(copy.deepcopy(v['_scheduler_v1']))
        result,remain=national_scan.run_national(cache,None,[job],5,today=today,download_fn=lambda _:raw,scan_fn=fake,persist=persist,daily_limit=450,quota='2026-12-29')
        self.assertEqual([x[0] for x in calls],[5,1,1])
        self.assertEqual(remain,2);self.assertEqual(len(result['jobs'][0]['rows']),3)
        self.assertEqual(result['dailyBatchesUsed'],3) # same existing quota counter
        self.assertEqual(result['jobs'][0]['coverage']['pagesTotal'],6)
        self.assertFalse(result['jobs'][0]['coverage']['completenessProven'])
        self.assertNotEqual(result['jobs'][0]['status'],'complete')
        self.assertTrue(result['jobs'][0]['batchesComplete']);self.assertEqual(result['jobs'][0]['batchesTotal'],2)
        self.assertEqual(cache[digest]['pageCoverageRetriesV1']['2']['added'],1)
        self.assertTrue(any(x.get('dailyBatchesUsed')==3 for x in checkpoints))
        before=len(calls)
        result2,remain2=national_scan.run_national(cache,None,[job],5,today=today,download_fn=lambda _:raw,scan_fn=fake,persist=persist,daily_limit=450,quota='2026-12-29')
        self.assertEqual(len(calls),before);self.assertEqual(remain2,5)
        self.assertEqual(len(result2['jobs'][0]['rows']),3)
    
    def test_failed_focus_retry_does_not_repeat_or_erase(self):
        raw=synthetic_pdf();digest=hashlib.sha256(raw).hexdigest();today=date(2026,12,29)
        job=dict(doc='lidl-test',retailer='LIDL',url='https://assets.leaflets.schwarz/leaflets/pdfs/test.pdf',start='2026-12-28',end='2027-01-03',sha256=digest,scope=[dict(storeId='lidl-x',storeURL='https://www.lidl.it/s/it-IT/test/',checked=today.isoformat())])
        cache={'_scheduler_v1':{'quotaTimezone':'America/Los_Angeles','budgetDay':'2026-12-29','dailyBatchesUsed':0}};calls=[]
        def fake(client,pdf,context):
            n=len(PdfReader(io.BytesIO(pdf)).pages);calls.append((n,bool(context.get('focus'))))
            if context.get('focus'):raise RuntimeError('transient')
            return {'offers':[row(1.99 if n==5 else 4.99,1)]}
        def go(budget):return national_scan.run_national(cache,None,[job],budget,today=today,download_fn=lambda _:raw,scan_fn=fake,daily_limit=450,quota='2026-12-29')
        first,left=go(2)
        self.assertEqual(left,0);self.assertEqual(calls,[(5,False),(1,False)])
        self.assertIn(2,first['jobs'][0]['coverage']['suspectPages'])
        second,left=go(1)
        self.assertEqual(left,0);self.assertEqual(calls[-1],(1,True))
        self.assertEqual(cache[digest]['pageCoverageRetriesV1']['2']['status'],'failed-review-required')
        self.assertEqual(len(second['jobs'][0]['rows']),2)
        third,left=go(5)
        self.assertEqual(len(calls),3);self.assertEqual(left,5)
        self.assertIn(2,third['jobs'][0]['coverage']['suspectPages'])

    def test_legacy_no_false_completion(self):
        raw=synthetic_pdf();today=date(2026,12,29);cache={};calls=[]
        def fake(client,pdf,context):
            n=len(PdfReader(io.BytesIO(pdf)).pages);calls.append(n)
            return {'start':'2026-12-28','end':'2027-01-03','offers':[row(1.99 if n==5 else 4.99,1)]}
        statuses,remain=scan.fair_scan(cache,None,2,sources=[('Decò','test','https://x.org','pdf')],discover_fn=lambda *_:['https://x.org/test.pdf'],download_fn=lambda _:raw,scan_fn=fake,today=today)
        self.assertEqual(calls,[5,1]);self.assertEqual(remain,0)
        doc=statuses[0]['documents'][0]
        self.assertEqual(doc['pagesRead'],6);self.assertEqual(doc['pagesTotal'],6)
        self.assertEqual(doc['batchesRead'],2);self.assertTrue(doc['batchesComplete'])
        self.assertNotEqual(doc['status'],'completo');self.assertIn(2,doc['coverage']['suspectPages'])
        self.assertEqual(statuses[0]['pendingDocuments'],0);self.assertEqual(statuses[0]['reviewDocuments'],1)

    def test_raster_evidence_budget(self):
        source=fitz.open(stream=synthetic_pdf(),filetype='pdf')
        doc=fitz.open();p=doc.new_page(width=600,height=800);p.insert_image(p.rect,pixmap=source[1].get_pixmap(matrix=fitz.Matrix(2,2)))
        raw=doc.tobytes();entry={}
        first=audit_document(raw,entry,[],1,{1},OCRBudget(0))
        self.assertEqual(first['pendingEvidencePages'],[1])
        second=audit_document(raw,entry,[],1,{1},OCRBudget(1))
        self.assertNotIn(1,second['pendingEvidencePages'])
        self.assertFalse(second['completenessProven'])
        before=copy.deepcopy(entry['pageCoverageEvidenceV1'])
        third=audit_document(raw,entry,[],1,{1},OCRBudget(0))
        self.assertEqual(entry['pageCoverageEvidenceV1'],before)

if __name__=='__main__':unittest.main()
