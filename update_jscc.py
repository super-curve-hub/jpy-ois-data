"""JSCC JPY OIS private collector. Never publish the collected data."""
from __future__ import annotations
import argparse
import csv
import hashlib
import io
import os
import re
import sys
import tempfile
import unicodedata
from datetime import date, datetime, timedelta, timezone, time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import pdfplumber
import requests
from bs4 import BeautifulSoup
from filelock import FileLock, Timeout

INDEX = 'https://www.jpx.co.jp/jscc/toukei_irs.html'
HOST = 'www.jpx.co.jp'
JST = ZoneInfo('Asia/Tokyo')
TENORS = ('1D','1W','2W','3W',*(f'{n}M' for n in range(1,12)),
          '1Y','15M','18M',*(f'{n}Y' for n in range(2,13)),
          '15Y','20Y','25Y','30Y','35Y','40Y')
FIELDS = ('valuation_date','instrument','tenor','rate_pct','rate_decimal','rate_bp',
          'unit','market_reference_jst','observed_at_utc','source_url','source_sha256')
PATH_RE = re.compile(r'/jscc/(?:en/)?[A-Za-z0-9_-]+-att/SettlementRates_(\d{8})\.pdf')
RATE_RE = re.compile(r'[+-]?\d+(?:\.\d+)?')
MIN_PCT, MAX_PCT = Decimal('-5'), Decimal('25')
MAX_MOVE_PCT = Decimal('1') # 100 bp; provisional operational review threshold
MAX_AGE_DAYS = 10
MAX_HTML, MAX_PDF = 3_000_000, 15_000_000

class Reject(Exception):
    """Only non-sensitive error codes are exposed."""

def require(condition, code):
    if not condition:
        raise Reject(code)

def clean(s):
    return ' '.join(unicodedata.normalize('NFKC', s or '').replace('−','-').split())

def iso_day(s):
    try:
        d = date.fromisoformat(s)
        require(d.isoformat() == s, 'INVALID_DATE')
        return d
    except (TypeError, ValueError):
        raise Reject('INVALID_DATE') from None

def pdf_url_date(url):
    u = urlsplit(url)
    require(u.scheme == 'https' and u.netloc == HOST and not u.query and not u.fragment,
            'UNAPPROVED_SOURCE')
    m = PATH_RE.fullmatch(u.path)
    require(m is not None, 'UNAPPROVED_PDF_PATH')
    try:
        return datetime.strptime(m.group(1), '%Y%m%d').date()
    except ValueError:
        raise Reject('INVALID_FILENAME_DATE') from None

def discover(html):
    """Only actual links from the official page; never synthesize a URL."""
    soup = BeautifulSoup(html, 'html.parser')
    urls = set()
    for a in soup.select('a[href]'):
        url = urljoin(INDEX, a['href'])
        if 'SettlementRates_' not in url:
            continue
        # Unexpected candidate sources are a failure, not a fallback.
        pdf_url_date(url)
        urls.add(url)
    require(bool(urls), 'NO_SETTLEMENT_LINK')
    latest = max(map(pdf_url_date, urls))
    candidates = [u for u in urls if pdf_url_date(u) == latest]
    require(len(candidates) == 1, 'AMBIGUOUS_SETTLEMENT_LINK')
    return candidates[0], latest

def fetch(session, url, kind):
    if kind == 'html':
        require(url == INDEX, 'UNAPPROVED_INDEX')
    else:
        pdf_url_date(url)
    limit = MAX_HTML if kind == 'html' else MAX_PDF
    try:
        with session.get(url, timeout=(10,40), allow_redirects=False, stream=True,
                         headers={'User-Agent':'SUPER-CURVE-JSCC-private/1.0',
                                  'Accept':'text/html' if kind=='html' else 'application/pdf'}) as r:
            require(r.status_code == 200 and r.url == url, 'HTTP_OR_REDIRECT')
            typ = r.headers.get('Content-Type','').split(';')[0].strip().lower()
            allowed = {'text/html','application/xhtml+xml'} if kind=='html' else {'application/pdf','application/octet-stream'}
            require(typ in allowed, 'CONTENT_TYPE')
            data = bytearray()
            for chunk in r.iter_content(65536):
                data.extend(chunk)
                require(len(data) <= limit, 'BODY_TOO_LARGE')
    except requests.RequestException:
        raise Reject('NETWORK_ERROR') from None
    require(bool(data), 'EMPTY_BODY')
    if kind == 'pdf':
        require(data.startswith(b'%PDF-'), 'NOT_PDF')
    return bytes(data)

def expected_from_calendar(path, today):
    """Operator-maintained verified calendar, including every intervening date."""
    try:
        with Path(path).open(encoding='utf-8-sig', newline='') as f:
            reader = csv.DictReader(f)
            require(reader.fieldnames == ['date','is_business_day'], 'CALENDAR_SCHEMA')
            days = {}
            for row in reader:
                require(None not in row and row['is_business_day'] in ('0','1'), 'CALENDAR_ROW')
                d = iso_day(row['date'])
                require(d not in days, 'CALENDAR_DUPLICATE')
                days[d] = row['is_business_day'] == '1'
    except (OSError, UnicodeError, csv.Error):
        raise Reject('CALENDAR_READ') from None
    # Morning collection policy: strictly previous JSCC business date.
    for n in range(1, MAX_AGE_DAYS+1):
        d = today - timedelta(days=n)
        require(d in days, 'CALENDAR_GAP')
        if days[d]:
            return d
    raise Reject('CALENDAR_NO_SESSION')

def check_fresh(d, expected, now):
    require(now.tzinfo is not None, 'CLOCK_WITHOUT_ZONE')
    local = now.astimezone(JST)
    require(0 <= (local.date()-d).days <= MAX_AGE_DAYS, 'STALE_OR_FUTURE')
    require(d == expected, 'UNEXPECTED_VALUATION_DATE')
    require(d < local.date() or local.time() >= time(15,2), 'BEFORE_REFERENCE_TIME')
    require(d.weekday() < 5, 'WEEKEND_VALUATION')

def parse_rate(s):
    require(bool(RATE_RE.fullmatch(s)), 'INVALID_RATE')
    try:
        v = Decimal(s)
    except InvalidOperation:
        raise Reject('INVALID_RATE') from None
    require(v.is_finite() and MIN_PCT <= v <= MAX_PCT, 'RATE_RANGE')
    return v

def parse_pdf(raw, expected):
    """Read the ruled JPY OIS table only; fail closed on format changes."""
    require(raw.startswith(b'%PDF-'), 'NOT_PDF')
    try:
        with pdfplumber.open(io.BytesIO(raw)) as pdf:
            require(len(pdf.pages) == 1, 'PDF_PAGE_COUNT')
            page = pdf.pages[0]
            text = clean(page.extract_text())
            require('Settlement Rates (Interest Rate Swaps)' in text, 'WRONG_DOCUMENT')
            require('JPY OIS' in text, 'MISSING_OIS_HEADER')
            require(re.search(r'OIS\s*:\s*The OIS outright rate in percentage', text, re.I) is not None,
                    'MISSING_PERCENT_DEFINITION')
            # Exact date in header (before table heading), not a disclaimer date.
            head = text.split('JPY OIS',1)[0]
            dates = set(re.findall(r'(?<!\d)(\d{4}/\d{1,2}/\d{1,2})(?!\d)', head))
            require(len(dates)==1, 'PDF_DATE_MISSING_OR_AMBIGUOUS')
            d = datetime.strptime(dates.pop(), '%Y/%m/%d').date()
            require(d == expected, 'PDF_DATE_MISMATCH')
            matches = []
            for table in page.find_tables():
                rows = [[clean(c) for c in row] for row in table.extract()]
                rows = [row for row in rows if any(row)]
                if not rows:
                    continue
                if ' '.join(c for c in rows[0] if c) == 'JPY OIS':
                    matches.append(rows[1:])
            require(len(matches)==1, 'OIS_TABLE_MISSING_OR_AMBIGUOUS')
            result = {}
            for row in matches[0]:
                require(len(row)==3 and all(row), 'OIS_ROW_SCHEMA')
                tenor, rate, unit = row
                require(tenor in TENORS and tenor not in result, 'TENOR_UNKNOWN_OR_DUPLICATE')
                require(unit=='%', 'WRONG_UNIT')
                result[tenor] = parse_rate(rate)
            require(tuple(result)==TENORS, 'TENOR_COVERAGE_OR_ORDER')
            return result
    except Reject:
        raise
    except Exception:
        raise Reject('PDF_PARSE_ERROR') from None

def private_target(directory):
    require(not os.getenv('GITHUB_ACTIONS') and not os.getenv('GITHUB_WORKSPACE'), 'GITHUB_RUNTIME_FORBIDDEN')
    p = Path(directory).expanduser().resolve()
    require(not any((q/'.git').exists() for q in (p,*p.parents)), 'GIT_DIRECTORY_FORBIDDEN')
    p.mkdir(mode=0o700, parents=True, exist_ok=True)
    require(p.is_dir(), 'OUTPUT_NOT_DIRECTORY')
    if os.name == 'posix':
        require(p.stat().st_mode & 0o077 == 0, 'OUTPUT_DIRECTORY_NOT_PRIVATE')
    target = p/'jscc_jpy_ois.csv'
    require(not target.is_symlink(), 'SYMLINK_FORBIDDEN')
    return target

def fmt(v):
    return format(v,'f')

def utcstamp(now):
    return now.astimezone(timezone.utc).isoformat(timespec='microseconds')

def make_rows(d, rates, url, raw, now):
    require(tuple(rates) == TENORS, 'TENOR_COVERAGE_OR_ORDER')
    require(pdf_url_date(url)==d, 'FILENAME_DATE_MISMATCH')
    digest = hashlib.sha256(raw).hexdigest()
    reference = datetime.combine(d,time(15,2),JST).isoformat()
    return [dict(zip(FIELDS,(d.isoformat(),'JPY OIS',t,fmt(v),fmt(v/100),fmt(v*100),'%',
                             reference,utcstamp(now),url,digest))) for t,v in rates.items()]

def validate_history(rows):
    groups = {}
    for row in rows:
        require(set(row)==set(FIELDS) and all(isinstance(v,str) and v for v in row.values()),'HISTORY_SCHEMA')
        d = iso_day(row['valuation_date'])
        require(row['instrument']=='JPY OIS' and row['unit']=='%', 'HISTORY_INSTRUMENT_OR_UNIT')
        rate = parse_rate(row['rate_pct'])
        require(parse_rate_decimal(row['rate_decimal']) == rate/100 and
                parse_rate_decimal(row['rate_bp']) == rate*100,'HISTORY_UNIT_CONVERSION')
        require(pdf_url_date(row['source_url'])==d and re.fullmatch('[0-9a-f]{64}',row['source_sha256']), 'HISTORY_PROVENANCE')
        require(row['market_reference_jst']==datetime.combine(d,time(15,2),JST).isoformat(), 'HISTORY_REFERENCE')
        try:
            obs = datetime.fromisoformat(row['observed_at_utc'])
            require(obs.utcoffset()==timedelta(0) and obs >= datetime.combine(d,time(15,2),JST), 'HISTORY_OBSERVATION')
        except (TypeError, ValueError):
            raise Reject('HISTORY_OBSERVATION') from None
        groups.setdefault(d,[]).append(row)
    require(list(groups)==sorted(groups), 'HISTORY_DATE_ORDER')
    for group in groups.values():
        require(tuple(r['tenor'] for r in group)==TENORS, 'HISTORY_TENORS')
        for field in ('source_url','source_sha256','observed_at_utc','market_reference_jst'):
            require(len({r[field] for r in group})==1,'HISTORY_INCONSISTENT_METADATA')
    return groups

def parse_rate_decimal(s):
    require(bool(RATE_RE.fullmatch(s)), 'HISTORY_INVALID_NUMBER')
    try:
        v=Decimal(s)
        require(v.is_finite(),'HISTORY_INVALID_NUMBER')
        return v
    except InvalidOperation:
        raise Reject('HISTORY_INVALID_NUMBER') from None

def read_history(target):
    if not target.exists():
        return []
    require(not target.is_symlink(), 'SYMLINK_FORBIDDEN')
    try:
        with target.open(encoding='utf-8',newline='') as f:
            reader=csv.DictReader(f)
            require(reader.fieldnames==list(FIELDS), 'EXISTING_CSV_SCHEMA_REJECTED')
            rows=list(reader)
        require(bool(rows),'EMPTY_HISTORY')
        validate_history(rows)
        return rows
    except (OSError, UnicodeError,csv.Error):
        raise Reject('HISTORY_READ') from None

def atomic_csv(target, rows):
    fd, tmp = tempfile.mkstemp(prefix='.ois-',suffix='.tmp',dir=target.parent)
    try:
        with os.fdopen(fd,'w',encoding='utf-8',newline='') as f:
            writer=csv.DictWriter(f,fieldnames=FIELDS,lineterminator='\n')
            writer.writeheader(); writer.writerows(rows)
            f.flush(); os.fsync(f.fileno())
        os.replace(tmp,target) # commit point; previous bytes survive any earlier failure
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)

def persist(target, incoming):
    lockpath = target.with_suffix('.lock')
    require(not lockpath.is_symlink(),'SYMLINK_FORBIDDEN')
    try:
        with FileLock(str(lockpath),timeout=10,mode=0o600):
            old = read_history(target)
            groups = validate_history(old)
            newgroups = validate_history(incoming)
            require(len(newgroups)==1,'INCOMING_DATE_COUNT')
            d = next(iter(newgroups))
            if groups:
                last=max(groups)
                require(d>=last,'DATE_ROLLBACK')
                prev=groups[last]
                diffs=[abs(Decimal(a['rate_pct'])-Decimal(b['rate_pct'])) for a,b in zip(incoming,prev)]
                if d==last:
                    require(all(x==0 for x in diffs),'SAME_DAY_REVISION_REVIEW')
                    return 'UNCHANGED' # keep first observation; no revision silently overwritten
                if (d-last).days <= MAX_AGE_DAYS:
                    require(max(diffs)<=MAX_MOVE_PCT,'RATE_JUMP_REVIEW')
            combined=old+incoming
            validate_history(combined)
            atomic_csv(target,combined)
            return 'UPDATED'
    except Timeout:
        raise Reject('LOCK_TIMEOUT') from None

def collect(directory, expected, *, session=None, clock=lambda:datetime.now(timezone.utc)):
    target=private_target(directory)
    # Never silently overwrite an existing Apple CSV or malformed historical file.
    read_history(target)
    if session is None:
        with requests.Session() as s:
            return collect(directory,expected,session=s,clock=clock)
    html=fetch(session,INDEX,'html')
    url,d=discover(html)
    check_fresh(d,expected,clock())
    raw=fetch(session,url,'pdf')
    observed=clock() # completed HTTP response, not assumed publication time
    check_fresh(d,expected,observed)
    rates=parse_pdf(raw,d)
    return persist(target,make_rows(d,rates,url,raw,observed))

def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output-dir',required=True,help='private directory outside all Git worktrees')
    mode=p.add_mutually_exclusive_group(required=True)
    mode.add_argument('--expected-date',help='verified YYYY-MM-DD valuation date')
    mode.add_argument('--calendar',help='verified JSCC daily calendar CSV; previous business day')
    args=p.parse_args(argv)
    try:
        now=datetime.now(timezone.utc)
        d=iso_day(args.expected_date) if args.expected_date else expected_from_calendar(args.calendar,now.astimezone(JST).date())
        check_fresh(d,d,now)
        status=collect(args.output_dir,d)
        print(status) # never log real values, source bytes, or rows
        return 0
    except Reject as e:
        print('REJECTED: '+str(e),file=sys.stderr)
        return 2
    except Exception:
        print('REJECTED: UNEXPECTED_ERROR',file=sys.stderr)
        return 3

if __name__=='__main__':
    sys.exit(main())
