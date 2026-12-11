"""Update ambulance dashboard while preserving historical records."""
import argparse, datetime as dt, io, json, math, re, urllib.request
from pathlib import Path
from urllib.parse import urlparse
from openpyxl import load_workbook

PAGE = 'https://www.england.nhs.uk/statistics/statistical-work-areas/ambulance-quality-indicators/ambulance-management-information/'
DATA = Path('ambulance-handover-data.json')

REGIONS = {
    'East of England', 'London', 'Midlands',
    'NE & Yorks', 'North East and Yorkshire',
    'North West', 'South East', 'South West'
}

LOCAL = {'RBS','RJR','RJN','REM','RBN','RBT','RWW','RBL'}
SCOPES = ('All handovers', 'ED', 'Non-ED')

FIELDS = {
    'known': 'Handover time known',
    'over15': 'Over 15 minutes',
    'over30': 'Over 30 minutes',
    'over45': 'Over 45 minutes',
    'over60': 'Over 60 minutes',
    'unknown': 'Handover time unknown',
    'total': 'All handovers',
    'hours': 'Total beyond 30 min / hours'
}

def number(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0 else None

def discover():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        try:
            page = b.new_page()
            page.goto(PAGE, timeout=90000)
            page.wait_for_timeout(10000)
            links = page.locator('a[href]').evaluate_all(
                '(elements) => elements.map(a => a.href)'
            )
        finally:
            b.close()

    return sorted({
        u for u in links
        if urlparse(u).scheme == 'https'
        and urlparse(u).hostname == 'www.england.nhs.uk'
        and urlparse(u).path.lower().endswith('.xlsx')
        and 'handover' in urlparse(u).path.lower()
        and 'time-series' not in urlparse(u).path.lower()
    })

def parse(content):
    w = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    out = []
    months = set()

    try:
        for scope in SCOPES:
            if scope not in w.sheetnames:
                raise ValueError('Missing setting: ' + scope)

            rows = list(w[scope].values)
            month = None

            for row in rows[:8]:
                for v in row[:5]:

                    # Accept native Excel dates
                    if isinstance(v, (dt.datetime, dt.date)):
                        month = v.strftime('%Y-%m')
                        break

                    # Accept text-based reporting months
                    if isinstance(v, str):
                        for fmt in ('%B %Y', '%b %Y'):
                            try:
                                month = dt.datetime.strptime(
                                    v.strip(), fmt
                                ).strftime('%Y-%m')
                                break
                            except ValueError:
                                pass

                    if month:
                        break

                if month:
                    break

            if not month:
                raise ValueError('No unambiguous reporting month')

            months.add(month)

            header = next(
                (i for i, r in enumerate(rows[:15])
                 if 'NHS Trust code' in r and 'NHS Trust Name' in r),
                None
            )

            if header is None:
                raise ValueError('Provider header absent')

            h = list(rows[header])
            cols = {k: h.index(v) for k, v in FIELDS.items()}

            for label in ('Region', 'NHS Trust code',
                          'NHS Trust Name', 'Total / hours'):
                if label not in h:
                    raise ValueError('Missing ' + label)

            seen = set()

            for r in rows[header + 1:]:
                region, code, name = (
                    r[h.index(k)]
                    for k in ('Region', 'NHS Trust code', 'NHS Trust Name')
                )

                if not isinstance(code, str):
                    continue
                if not re.fullmatch(r'[A-Z0-9]{3}', code):
                    continue
                if region not in REGIONS or not isinstance(name, str):
                    continue

                if code in seen:
                    raise ValueError('Duplicate provider ' + code)

                seen.add(code)

                d = dict(
                    code=code,
                    name=name,
                    region=region,
                    local=code in LOCAL,
                    month=month,
                    scope=scope
                )

                d.update({k: number(r[c]) for k, c in cols.items()})

                n = d['known']
                total_hours = number(r[h.index('Total / hours')])

                d['mean'] = (
                    total_hours * 60 / n
                    if n and total_hours is not None else None
                )

                for t in (15, 30, 45, 60):
                    count = d[f'over{t}']
                    d[f'p{t}'] = (
                        100 * count / n
                        if n and count is not None else None
                    )

                    if n is not None and count is not None and count > n:
                        raise ValueError('Invalid threshold count')

                out.append(d)

            if len(seen) < 80:
                raise ValueError(
                    'Unexpectedly low provider count: ' + str(len(seen))
                )

        if len(months) != 1:
            raise ValueError('Setting months differ')

        return months.pop(), out

    finally:
        w.close()

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--file', action='append', default=[])
    ap.add_argument('--data', type=Path, default=DATA)
    a = ap.parse_args()

    original = json.loads(a.data.read_text())

    records = {
        (r['month'], r['scope'], r['code']): r
        for r in original
    }

    sources = a.file or discover()
    print('Monthly sources:', len(sources))

    if not sources:
        raise RuntimeError('No monthly workbooks discovered')

    successes = {}
    failures = []
    ambiguous = set()

    for source in sources:
        try:
            if source.startswith('https://'):
                with urllib.request.urlopen(source, timeout=90) as response:
                    content = response.read()
            else:
                content = Path(source).read_bytes()

            month, rows = parse(content)

            if month in successes or month in ambiguous:
                successes.pop(month, None)
                ambiguous.add(month)
                raise RuntimeError(
                    'Multiple publications for ' + month
                    + '; review versions before updating'
                )

            successes[month] = rows
            print('Imported', month, len(rows), 'provider-setting records')

        except Exception as exc:
            failures.append(source)
            print('NOT IMPORTED:', source, str(exc))

    if not successes:
        raise RuntimeError('No compatible workbooks; data unchanged')

    for month, rows in successes.items():
        for r in rows:
            records[(month, r['scope'], r['code'])] = r

    result = list(records.values())
    tmp = a.data.with_suffix('.tmp')

    tmp.write_text(
        json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)
        + '\n'
    )

    tmp.replace(a.data)

    print('Months imported:', ', '.join(sorted(successes)))
    print('Records:', len(result))
    print('Unimported workbooks:', len(failures))

    if failures:
        print('::warning::Some workbooks could not be imported. Existing records were retained.')

if __name__ == '__main__':
    main()
