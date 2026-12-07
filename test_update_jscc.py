"""Offline tests. All prices, PDF bytes and HTTP responses are synthetic."""
import csv
import io
import os
import tempfile
import unittest
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import requests
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.pdfgen import canvas
from reportlab.platypus import Table, TableStyle
import update_jscc as u

D=date(2026,12,4)
D2=date(2026,12,7)
NOW=datetime(2026,12,7,10,0,tzinfo=timezone.utc)

def url(d=D):
    return f'https://www.jpx.co.jp/jscc/artificial-att/SettlementRates_{d:%Y%m%d}.pdf'

def html(d=D, extra=''):
    return (f'<html><h2>金利スワップ取引に関する清算値段【日次】</h2>'
            f'<a href="{url(d)}"><img alt="PDF"></a>{extra}</html>').encode()

def synthetic_rates(bump=Decimal(0)):
    return {t: Decimal('-0.12500')+Decimal(i)*Decimal('0.037')+bump for i,t in enumerate(u.TENORS)}

def pdf(d=D, *, mutation=None, bump=Decimal(0), title='Settlement Rates (Interest Rate Swaps)', definition=True):
    buf=io.BytesIO(); c=canvas.Canvas(buf,pagesize=landscape(A4))
    c.setFont('Helvetica-Bold',10); c.drawString(325,554,title)
    c.setFont('Helvetica',8); c.drawString(720,540,d.strftime('%Y/%m/%d'))
    rows=[['JPY OIS','','']]+[[t,u.fmt(v),'%'] for t,v in synthetic_rates(bump).items()]
    if mutation: mutation(rows)
    def draw_table(data,x):
        t=Table(data,colWidths=[30,44,19],rowHeights=[12]*len(data))
        t.setStyle(TableStyle([('SPAN',(0,0),(2,0)),('GRID',(0,0),(-1,-1),0.4,colors.black),
                               ('FONTSIZE',(0,0),(-1,-1),7),('BOTTOMPADDING',(0,0),(-1,-1),1),
                               ('TOPPADDING',(0,0),(-1,-1),1),('VALIGN',(0,0),(-1,-1),'MIDDLE')]))
        w,h=t.wrap(100,500); t.drawOn(c,x,528-h)
    draw_table(rows,100)
    for x,name in [(250,'JPY 3M Japanese Yen TIBOR'),(400,'JPY 6M Japanese Yen TIBOR'),(550,'JPY 1M Japanese Yen TIBOR')]:
        draw_table([[name,'',''],['1M','12.345','%'],['1Y','15.000','bp']],x)
    if definition: c.drawString(55,75,'OIS: The OIS outright rate in percentage.')
    c.showPage(); c.save(); return buf.getvalue()

class Response:
    def __init__(self,url,body,content_type,status=200):
        self.url=url; self.body=body; self.headers={'Content-Type':content_type}; self.status_code=status
    def __enter__(self): return self
    def __exit__(self,*_): pass
    def iter_content(self,_): yield self.body

class Session:
    def __init__(self,body=None,d=D,status=200,typ='application/pdf',index=None):
        self.body=pdf(d) if body is None else body; self.d=d; self.status=status; self.typ=typ; self.index=index
    def get(self,uri,**kwargs):
        assert kwargs['allow_redirects'] is False
        if uri==u.INDEX: return Response(uri,html(self.d) if self.index is None else self.index,'text/html')
        assert uri==url(self.d)
        return Response(uri,self.body,self.typ,self.status)

class TestCollector(unittest.TestCase):
    def setUp(self):
        env=patch.dict(os.environ, {'GITHUB_ACTIONS':'','GITHUB_WORKSPACE':''}); env.start(); self.addCleanup(env.stop)
        self.temp=tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name); self.out=self.root/'private'; self.target=self.out/'jscc_jpy_ois.csv'
        self.clock=lambda:NOW
    def run_collect(self,s=None,d=D):
        return u.collect(self.out,d,session=s or Session(d=d),clock=self.clock)
    def assert_reject(self,code,fn):
        with self.assertRaisesRegex(u.Reject,'^'+code+'$'): fn()
    def seed(self):
        self.assertEqual(self.run_collect(),'UPDATED'); return self.target.read_bytes()
    def check_preserved(self,code,session,d=D):
        old=self.seed(); self.assert_reject(code,lambda:self.run_collect(session,d)); self.assertEqual(self.target.read_bytes(),old)
    def test_valid_pdf_35_tenors_and_tibor_exclusion(self):
        self.assertEqual(u.parse_pdf(pdf(),D),synthetic_rates()); self.assertEqual(len(u.TENORS),35)
    def test_units_and_observation(self):
        self.seed(); rows=u.read_history(self.target); self.assertEqual(len(rows),35)
        self.assertEqual(rows[0]['rate_pct'],'-0.12500'); self.assertEqual(Decimal(rows[0]['rate_decimal']),Decimal('-0.00125'))
        self.assertEqual(Decimal(rows[0]['rate_bp']),Decimal('-12.5')); self.assertEqual(rows[0]['observed_at_utc'],u.utcstamp(NOW))
        self.assertEqual(rows[0]['market_reference_jst'],'2026-12-04T15:02:00+09:00')
    def test_apple_csv_rejected_preserve(self):
        self.check_preserved('CONTENT_TYPE',Session(b'Date,AAPL.Open,AAPL.Close\n2015-02-17,123,124\n',typ='text/csv'))
    def test_apple_disguised_as_pdf(self):
        self.check_preserved('NOT_PDF',Session(b'Date,AAPL.Open,AAPL.Close\n2015-02-17,123,124\n'))
    def test_existing_apple_csv_not_overwritten(self):
        self.out.mkdir(mode=0o700); original=b'Date,AAPL.Open,AAPL.Close\n2015-02-17,123,124\n'; self.target.write_bytes(original)
        self.assert_reject('EXISTING_CSV_SCHEMA_REJECTED',lambda:self.run_collect()); self.assertEqual(self.target.read_bytes(),original)
    def test_wrong_title(self):
        self.check_preserved('WRONG_DOCUMENT',Session(pdf(title='Apple stock price')))
    def test_missing_definition(self):
        self.check_preserved('MISSING_PERCENT_DEFINITION',Session(pdf(definition=False)))
    def test_bp_unit(self):
        self.check_preserved('WRONG_UNIT',Session(pdf(mutation=lambda r:r[1].__setitem__(2,'bp'))))
    def test_missing_tenor(self):
        self.check_preserved('TENOR_COVERAGE_OR_ORDER',Session(pdf(mutation=lambda r:r.pop())))
    def test_duplicate_tenor(self):
        self.check_preserved('TENOR_UNKNOWN_OR_DUPLICATE',Session(pdf(mutation=lambda r:r[2].__setitem__(0,r[1][0]))))
    def test_missing_value(self):
        self.check_preserved('OIS_ROW_SCHEMA',Session(pdf(mutation=lambda r:r[1].__setitem__(1,''))))
    def test_non_numeric(self):
        self.check_preserved('INVALID_RATE',Session(pdf(mutation=lambda r:r[1].__setitem__(1,'NaN'))))
    def test_out_of_range(self):
        self.check_preserved('RATE_RANGE',Session(pdf(mutation=lambda r:r[1].__setitem__(1,'123.45'))))
    def test_pdf_date_mismatch(self):
        self.check_preserved('PDF_DATE_MISMATCH',Session(pdf(date(2026,12,3))))
    def test_stale(self):
        self.check_preserved('STALE_OR_FUTURE',Session(d=date(2026,11,20)))
    def test_future(self):
        self.check_preserved('STALE_OR_FUTURE',Session(d=date(2026,12,8)))
    def test_wrong_expected_date(self):
        self.check_preserved('UNEXPECTED_VALUATION_DATE',Session(d=date(2026,12,3)))
    def test_http_error(self): self.check_preserved('HTTP_OR_REDIRECT',Session(status=404))
    def test_redirect(self): self.check_preserved('HTTP_OR_REDIRECT',Session(status=302))
    def test_html_error(self): self.check_preserved('CONTENT_TYPE',Session(b'<html>error</html>',typ='text/html'))
    def test_corrupt_pdf(self): self.check_preserved('PDF_PARSE_ERROR',Session(b'%PDF-1.4\ninvalid'))
    def test_no_link(self): self.check_preserved('NO_SETTLEMENT_LINK',Session(index=b'<html>unrelated</html>'))
    def test_external_link_rejected(self):
        self.check_preserved('UNAPPROVED_SOURCE',Session(index=html(extra='<a href="https://evil.invalid/SettlementRates_20261204.pdf">x</a>')))
    def test_same_day_idempotent(self):
        old=self.seed(); self.assertEqual(self.run_collect(),'UNCHANGED'); self.assertEqual(self.target.read_bytes(),old)
    def test_same_day_revision_rejected(self):
        self.check_preserved('SAME_DAY_REVISION_REVIEW',Session(pdf(bump=Decimal('0.01'))))
    def test_next_day_appends(self):
        self.seed(); self.assertEqual(self.run_collect(Session(pdf(D2,bump=Decimal('0.03')),d=D2),D2),'UPDATED'); self.assertEqual(len(u.read_history(self.target)),70)
    def test_jump_rejected(self):
        self.check_preserved('RATE_JUMP_REVIEW',Session(pdf(D2,bump=Decimal('1.01')),d=D2),D2)
    def test_rollback(self):
        self.run_collect(Session(d=D2),D2); old=self.target.read_bytes(); self.assert_reject('DATE_ROLLBACK',lambda:self.run_collect()); self.assertEqual(self.target.read_bytes(),old)
    def test_atomic_replace_failure(self):
        old=self.seed()
        with patch.object(u.os,'replace',side_effect=OSError('disk failure')):
            with self.assertRaises(OSError): self.run_collect(Session(d=D2),D2)
        self.assertEqual(self.target.read_bytes(),old); self.assertEqual(list(self.out.glob('.ois-*.tmp')),[])
    def test_network_failure(self):
        old=self.seed()
        with patch.object(Session,'get',side_effect=requests.ConnectionError('offline')):
            self.assert_reject('NETWORK_ERROR',lambda:self.run_collect(Session()))
        self.assertEqual(self.target.read_bytes(),old)
    def test_github_environment_forbidden(self):
        with patch.dict(os.environ,{'GITHUB_ACTIONS':'true'}): self.assert_reject('GITHUB_RUNTIME_FORBIDDEN',lambda:self.run_collect())
        self.assertFalse(self.target.exists())
    def test_git_directory_forbidden(self):
        (self.root/'.git').mkdir(); self.assert_reject('GIT_DIRECTORY_FORBIDDEN',lambda:self.run_collect()); self.assertFalse(self.target.exists())
    @unittest.skipUnless(os.name=='posix','POSIX permissions')
    def test_public_directory_forbidden(self):
        self.out.mkdir(); self.out.chmod(0o755); self.assert_reject('OUTPUT_DIRECTORY_NOT_PRIVATE',lambda:self.run_collect())
    def test_calendar_weekend(self):
        p=self.root/'cal.csv'; p.write_text('date,is_business_day\n2026-12-04,1\n2026-12-05,0\n2026-12-06,0\n'); self.assertEqual(u.expected_from_calendar(p,D2),D)
    def test_calendar_gap(self):
        p=self.root/'cal.csv'; p.write_text('date,is_business_day\n2026-12-04,1\n'); self.assert_reject('CALENDAR_GAP',lambda:u.expected_from_calendar(p,D2))
    def test_today_before_reference(self):
        self.assert_reject('BEFORE_REFERENCE_TIME',lambda:u.check_fresh(D2,D2,datetime(2026,12,7,3,0,tzinfo=timezone.utc)))
    def test_existing_history_conversion_corrupt(self):
        self.seed(); text=self.target.read_text(); rows=list(csv.DictReader(io.StringIO(text))); rows[0]['rate_bp']='999'
        with self.target.open('w',newline='') as f:
            w=csv.DictWriter(f,fieldnames=u.FIELDS); w.writeheader(); w.writerows(rows)
        old=self.target.read_bytes(); self.assert_reject('HISTORY_UNIT_CONVERSION',lambda:self.run_collect()); self.assertEqual(self.target.read_bytes(),old)

if __name__=='__main__': unittest.main()
