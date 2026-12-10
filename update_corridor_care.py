#!/usr/bin/env python3
"""Import published NHS England monthly corridor care data, retaining previous months."""
import argparse
import calendar
import datetime as dt
import io
import json
import math
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from openpyxl import load_workbook

BASE = 'https://www.england.nhs.uk/statistics/wp-content/uploads/sites/2/'
DATA = Path('corridor-care-data.json')
REGIONS = {v.upper(): v for v in ('East of England', 'London', 'Midlands', 'North East and Yorkshire', 'North West', 'South East', 'South West')}

def shift(year, month, offset):
    x = year * 12 + month - 1 + offset
    return x // 12, x % 12 + 1

def normal(v):
    return ' '.join(str(v if v is not None else '').strip().lower().split())

def number(v):
    if v is None or normal(v) in ('', '-', '–', '—', 'n/a', 'na', 'not reported', '..'):
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
        raise ValueError(f'Unexpected value: {v!r}')
    return v

def read_sheet(sheet, month, ward=False):
    rows = list(sheet.values)
    year, mo = map(int, month.split('-'))
    period = next((str(r[2]) for r in rows[:15] if len(r)>2 and normal(r[1])=='period:'), '')
    if not re.search(r'\b'+calendar.month_name[mo]+r'\s+'+str(year)+r'\b', period, re.I):
        raise ValueError(f'Wrong or unknown reporting period: {period!r}')
    # Locate monthly average columns from metric labels, not daily columns.
    metrics = ['corridorcare_bed_adult', 'corridorcare_bed_paeds', 'corridorcare_bed_total'] if ward else ['corridorcare_ed']
    cols = {}
    for r in rows[:25]:
        for i, v in enumerate(r):
            for metric in metrics:
                if normal(v).startswith('monthly average'+metric):
                    cols.setdefault(metric, i)
    if set(cols)!=set(metrics):
        raise ValueError(f'Unknown monthly-average layout in {sheet.title}: {cols}')
    # Locate the actual provider-level table below the region and ICB summaries.
    header = next((i for i,r in enumerate(rows) if len(r)>4 and normal(r[1])=='region' and normal(r[2]) in ('icb name','icb','system','system name') and normal(r[3]) in ('code','org code','provider code') and normal(r[4]) in ('name','org name','provider name')), None)
    if header is None:
        raise ValueError(f'Provider table not found in {sheet.title}')
    result = {}
    for r in rows[header+1:]:
        if not any(r):
            continue
        region = str(r[1] or '').strip().upper()
        code = str(r[3] or '').strip().upper()
        if not re.fullmatch(r'[A-Z0-9]{3,5}', code) or region not in REGIONS or not r[4]:
            # Fail rather than silently drop any apparent provider record.
            if r[4] and r[3]:
                raise ValueError(f'Unexpected provider row: {r[:6]!r}')
            continue
        if code in result:
            raise ValueError(f'Duplicate provider {code}')
        system = str(r[2] or '').strip()
        if 'cheshire' in system.lower() and 'merseyside' in system.lower():
            system = 'Cheshire and Merseyside'
        record = dict(code=code, name=str(r[4]).strip(), month=month, region=REGIONS[region], system=system, provider_type=str(r[5] or '').strip())
        if ward:
            record.update(ward_adult=number(r[cols[metrics[0]]]), ward_paediatric=number(r[cols[metrics[1]]]), ward=number(r[cols[metrics[2]]]))
        else:
            record['ed']=number(r[cols[metrics[0]]])
        result[code]=record
    if len(result)<100 or set(x['region'] for x in result.values())!=set(REGIONS.values()):
        raise ValueError(f'Unexpected national coverage: {len(result)} providers')
    return result

def national_total(sheet, metric):
    """Use the official England summary cell, not a sum of provider means."""
    rows = list(sheet.values)
    cols = [i for r in rows[:25] for i, v in enumerate(r)
            if normal(v).startswith('monthly average' + metric)]
    if len(set(cols)) != 1:
        raise ValueError(f'Unknown national metric layout: {metric}')
    matches = [r for r in rows[:40] if normal(r[4] if len(r)>4 else None) == 'england (all acute trusts)']
    if len(matches) != 1:
        raise ValueError(f'Official England summary not found in {sheet.title}')
    total = number(matches[0][cols[0]])
    if total is None:
        raise ValueError(f'National total missing for {metric}')
    return total

def parse(blob, month, provisional, source):
    wb=load_workbook(io.BytesIO(blob), read_only=True, data_only=True)
    try:
        ed=read_sheet(wb['CC ED Activity'], month)
        ward=read_sheet(wb['CC In Hospital'], month, True)
        national_ed=national_total(wb['CC ED Activity'], 'corridorcare_ed')
        national_ward=national_total(wb['CC In Hospital'], 'corridorcare_bed_total')
    finally:
        wb.close()
    if set(ed)!=set(ward):
        raise ValueError('Provider lists differ between ED and inpatient sheets')
    records=[]
    for code, r in ed.items():
        w=ward[code]
        if any(r[k]!=w[k] for k in ('name','region','system')):
            raise ValueError(f'Metadata mismatch for {code}')
        r.update({k:w[k] for k in ('ward','ward_adult','ward_paediatric')})
        r.update(comparable=False, provisional=provisional, source_url=source, national_ed=national_ed, national_ward=national_ward)
        records.append(r)
    for metric in ('ed','ward'):
        if sum(r[metric] is not None for r in records)<100:
            raise ValueError(f'Unexpectedly few reported {metric} values')
    return records

def candidates(year, mo, today):
    # The November direct link was tested in GitHub. Earlier/future filenames
    # are candidates based on that convention, not assumed to exist.
    for status, offsets in (('final',(2,1,3)), ('prov',(1,2))):
        for off in offsets:
            y,m=shift(year,mo,off)
            if (y,m)>(today.year,today.month):
                continue
            for version in (1,2):
                yield status, BASE+f'{y}/{m:02d}/Corridor-Care-Publication-{year}.{mo:02d}-{calendar.month_name[mo]}-{status}-v{version}.xlsx'

def download(url):
    req=urllib.request.Request(url)
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            data=response.read(20_000_001)
    except urllib.error.HTTPError as e:
        if e.code in (404,410):
            return None
        raise
    if len(data)>20_000_000:
        raise ValueError('Unexpectedly large workbook')
    if not data.startswith(b'PK\x03\x04'):
        return None
    return data

def main():
    p=argparse.ArgumentParser()
    p.add_argument('--local', type=Path, help='Validate a local workbook without modifying the published file')
    p.add_argument('--month', default='2026-11')
    args=p.parse_args()
    if args.local:
        r=parse(args.local.read_bytes(),args.month,True,'local-validation')
        print(f'Validated {len(r)} records, {sum(x["ed"] is not None for x in r)} ED returns, {sum(x["ward"] is not None for x in r)} inpatient returns')
        return
    old=json.loads(DATA.read_text(encoding='utf-8'))
    if not isinstance(old,list) or not old:
        raise ValueError('Existing published dataset missing or invalid; refusing to overwrite')
    by_month={}
    for row in old:
        by_month.setdefault(row['month'],[]).append(row)
    today=dt.datetime.now(dt.timezone.utc).date()
    last=shift(today.year,today.month,-1)
    year,mo=2026,5
    missing=[]
    errors=[]
    found=0
    while (year,mo)<=last:
        month=f'{year}-{mo:02d}'
        existing=by_month.get(month,[])
        # Already imported final figures are retained. Revisit provisional data.
        needs_totals = bool(existing) and any(r.get('national_ed') is None or r.get('national_ward') is None for r in existing)
        existing_final = bool(existing) and all(r.get('provisional') is False for r in existing)
        # Backfill official national totals using the already verified source URL.
        if needs_totals:
            urls = {r.get('source_url') for r in existing}
            if len(urls)==1:
                source=next(iter(urls))
                if isinstance(source,str) and source.startswith(BASE):
                    try:
                        blob=download(source)
                        if blob is None: raise ValueError('Existing source unavailable')
                        records=parse(blob,month,not existing_final,source)
                        by_month[month]=records
                        existing=records
                        needs_totals=False
                        found+=1
                        print(f'Added official national totals for {month}',flush=True)
                    except Exception as exc:
                        errors.append(f'{source}: {exc}')
        if not existing or needs_totals or any(r.get('provisional',True) for r in existing):
            for status,url in candidates(year,mo,today):
                if existing_final and status=='prov':
                    break
                if existing and not needs_totals and status=='prov' and all(r.get('source_url') for r in existing):
                    # Avoid replacing already published provisional data with an older version.
                    break
                try:
                    blob=download(url)
                    if blob is None:
                        continue
                    records=parse(blob,month,status=='prov',url)
                except Exception as exc:
                    errors.append(f'{url}: {exc}')
                    continue
                by_month[month]=records
                found+=1
                print(f'Imported {month}: {len(records)} providers ({status})',flush=True)
                break
        if month not in by_month:
            missing.append(month)
        year,mo=shift(year,mo,1)
    for msg in errors:
        print('WARNING:',msg,file=sys.stderr)
    print('Months available:', ', '.join(sorted(by_month)))
    print('Months not yet imported:', ', '.join(missing) or 'none')
    if found:
        output=[row for m in sorted(by_month) for row in sorted(by_month[m],key=lambda r:r['code'])]
        tmp=DATA.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(output,ensure_ascii=False,indent=2,allow_nan=False)+'\n',encoding='utf-8')
        tmp.replace(DATA)
    if missing or errors:
        print('Some sources could not be imported. Existing records preserved.',file=sys.stderr)
        # Workflow should still publish valid additions, but expose incomplete imports.
        if not found:
            raise SystemExit(1)

if __name__=='__main__':
    main()
