#!/usr/bin/env python3
"""Build data/market-data.js: real, sourced metrics for every Nehemiah city.

Every value comes from a public dataset that needs no API key:
  - US Census ACS 2020-2024 5-year, table-based summary files (ZCTA level)
  - US Census Vintage 2024 county + metro population estimates
  - US Census 2024 Gazetteer (ZCTA + place centroids)
  - US Census 2020 ZCTA-to-county relationship file
  - FEMA National Risk Index, county table
  - USDA ERS Natural Amenities Scale (county)
  - FHFA House Price Index, annual ZIP5
  - OurAirports (large commercial airports)
  - OSRM public router (real road drive times)

Usage:
  python3 scripts/build_market_data.py --cache /path/to/download/dir [--skip-osrm]

The cache dir must already hold the downloads (see DOWNLOADS below); the
script fetches the FCC/OSRM lookups itself and caches them there too.
Needs xlrd + openpyxl for the two Excel sources.
"""
import argparse, csv, json, math, os, re, subprocess, sys, time
from datetime import date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ACS_YEAR = 2024
DOWNLOADS = {
    'acs': f'https://www2.census.gov/programs-surveys/acs/summary_file/{ACS_YEAR}/table-based-SF/data/5YRData/acsdt5y{ACS_YEAR}-<table>.dat',
    'popest': 'https://www2.census.gov/programs-surveys/popest/datasets/2020-2024/counties/totals/co-est2024-alldata.csv',
    'cbsapop': 'https://www2.census.gov/programs-surveys/popest/datasets/2020-2024/metro/totals/cbsa-est2024-alldata.csv',
    'gazzcta': 'https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2024_Gazetteer/2024_Gaz_zcta_national.zip',
    'gazplace': 'https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2024_Gazetteer/2024_Gaz_place_national.zip',
    'airports': 'https://davidmegginson.github.io/ourairports-data/airports.csv',
    'zcta_county': 'https://www2.census.gov/geo/docs/maps-data/data/rel2020/zcta520/tab20_zcta520_county20_natl.txt',
    'nri': 'https://www.fema.gov/about/reports-and-data/openfema/nri/v120/NRI_Table_Counties.zip',
    'fhfa': 'https://www.fhfa.gov/hpi/download/annual/hpi_at_zip5.csv (xlsx)',
    'natamen': 'https://www.ers.usda.gov/media/6172/natural-amenities-scale-including-the-6-components-for-us-counties.xls',
}
ACS_TABLES = ['b19013', 'b25077', 'b25075', 'b25004', 'b25001', 'b19001', 'b01003',
              'b01002', 'b07001', 'b15003', 'b08301', 'b25064']
ACS_KEYS = ['medIncome', 'medHomeValue', 'pctHomes1M', 'pctSeasonal', 'pctHH200k', 'medAge',
            'pctFromOtherState', 'pctBachelorsPlus', 'pctWFH', 'medRent']
UA = {'User-Agent': 'nehemiah-market-data-builder'}


def miles(a_lat, a_lng, b_lat, b_lng):
    R = 3958.8
    p1, p2 = math.radians(a_lat), math.radians(b_lat)
    dp, dl = p2 - p1, math.radians(b_lng - a_lng)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R * math.asin(math.sqrt(h))


def parse_index():
    html = open(os.path.join(ROOT, 'index.html'), encoding='utf-8').read()
    cities = [dict(name=m[0], state=m[1], lat=float(m[2]), lng=float(m[3]), zip=m[4]) for m in re.findall(
        r'\{ name: "([^"]+)", state: "([A-Z]{2})", lat: ([-0-9.]+), lng: ([-0-9.]+), score: \d+, zip: "(\d*)" \}', html)]
    resorts = [dict(name=m[0], city=m[1], state=m[2]) for m in re.findall(
        r'\{ name: "((?:[^"\\]|\\.)+)", city: "([^"]+)", state: "([A-Z]{2})", rooms:', html)]
    return cities, resorts


def read_acs(cache):
    out = {}
    for t in ACS_TABLES:
        with open(os.path.join(cache, f'acs24_{t}.txt')) as f:
            hdr = f.readline().strip().split('|')
            for line in f:
                row = line.rstrip('\n').split('|')
                z = row[0][-5:]
                d = out.setdefault(z, {})
                for k, v in zip(hdr[1:], row[1:]):
                    if '_E' in k:
                        try:
                            d[k] = float(v)
                        except ValueError:
                            pass
    return out


def read_tsv_zip_member(path):
    with open(path, encoding='utf-8', errors='replace') as f:
        rows = [r.rstrip('\n').split('\t') for r in f]
    hdr = [h.strip() for h in rows[0]]
    return [dict(zip(hdr, [c.strip() for c in r])) for r in rows[1:]]


def http_json(url, tries=4):
    # curl, not urllib: macOS's bundled Python links an old TLS library that
    # fails the handshake with some modern servers (OSRM among them).
    for i in range(tries):
        try:
            out = subprocess.run(['curl', '-sS', '-m', '30', '-A', UA['User-Agent'], url],
                                 capture_output=True, timeout=40, check=True).stdout
            return json.loads(out)
        except Exception:
            time.sleep(1.5 * (i + 1))
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--cache', required=True)
    ap.add_argument('--skip-osrm', action='store_true')
    a = ap.parse_args()
    C = a.cache
    X = os.path.join(C, 'x')

    cities, resorts = parse_index()
    print(f'{len(cities)} cities, {len(resorts)} resorts', file=sys.stderr)

    # ---------- ZCTA: ACS + centroids ----------
    acs = read_acs(C)
    zcta = {r['GEOID']: (float(r['INTPTLAT']), float(r['INTPTLONG'])) for r in read_tsv_zip_member(os.path.join(X, '2024_Gaz_zcta_national.txt'))}
    zpop = {z: d.get('B01003_E001', 0) for z, d in acs.items()}
    # grid for fast radius sums
    grid = {}
    for z, (la, ln) in zcta.items():
        grid.setdefault((int(la), int(ln)), []).append((la, ln, zpop.get(z, 0)))

    def pop_within(lat, lng, r):
        tot = 0
        span = int(r / 50) + 2
        for i in range(int(lat) - span, int(lat) + span + 1):
            for j in range(int(lng) - span * 2, int(lng) + span * 2 + 1):
                for la, ln, p in grid.get((i, j), []):
                    if miles(lat, lng, la, ln) <= r:
                        tot += p
        return int(tot)

    def nearest_zcta(lat, lng):
        best = None
        for z, (la, ln) in zcta.items():
            if abs(la - lat) > 0.5 or abs(ln - lng) > 0.7 or z not in acs:
                continue
            d = miles(lat, lng, la, ln)
            if best is None or d < best[0]:
                best = (d, z)
        return best[1] if best else None

    # ---------- County FIPS: Census 2020 ZCTA-to-county relationship file ----------
    # (county holding the largest land share of the town's ZCTA)
    zc_best = {}
    with open(os.path.join(X, 'zcta_county.txt'), encoding='utf-8-sig') as f:
        for r in csv.DictReader(f, delimiter='|'):
            z, cty = r['GEOID_ZCTA5_20'], r['GEOID_COUNTY_20']
            if not z or not cty:
                continue
            area = float(r['AREALAND_PART'] or 0)
            if z not in zc_best or area > zc_best[z][0]:
                zc_best[z] = (area, cty)
    fips = {}

    # ---------- County tables ----------
    popest = {}
    with open(os.path.join(C, 'popest'), encoding='latin-1') as f:
        for r in csv.DictReader(f):
            if r['SUMLEV'] != '050':
                continue
            k = r['STATE'] + r['COUNTY']
            p20, p24 = float(r['POPESTIMATE2020']), float(r['POPESTIMATE2024'])
            dom = sum(float(r[f'DOMESTICMIG{y}']) for y in (2021, 2022, 2023, 2024))
            popest[k] = dict(growth=round((p24 / p20 - 1) * 100, 2), dommig=round(dom / p20 * 100, 2), pop=int(p24))
    nri = {}
    with open(os.path.join(X, 'NRI_Table_Counties.csv'), encoding='utf-8-sig') as f:
        for r in csv.DictReader(f):
            try:
                nri[r['STCOFIPS'].zfill(5)] = dict(score=round(float(r['RISK_SCORE']), 1), rating=r['RISK_RATNG'])
            except (ValueError, KeyError):
                pass
    import xlrd
    sh = xlrd.open_workbook(os.path.join(C, 'natamen')).sheet_by_index(0)
    amen = {}
    for i in range(105, sh.nrows):
        r = sh.row_values(i)
        if not r[0] or not str(r[0]).strip().isdigit():
            continue
        amen[str(r[0]).zfill(5)] = dict(scale=r[20], topo=int(r[11]) if r[11] != '' else None, water=r[12],
                                        janSunZ=r[15], janTempZ=r[14], julTempZ=r[16], julHumZ=r[17])

    # ---------- FHFA ZIP5 HPI ----------
    import openpyxl
    src = os.path.join(C, 'fhfa.xlsx')
    hpi_cache = os.path.join(C, 'fhfa_parsed.json')
    hpi = {}
    if os.path.exists(hpi_cache):
        hpi = {z: {int(y): v for y, v in d.items()} for z, d in json.load(open(hpi_cache)).items()}
    for row in ([] if hpi else  openpyxl.load_workbook(src, read_only=True).active.iter_rows(min_row=7, values_only=True)):
        z, y, _, idx = row[0], row[1], row[2], row[3]
        if z and isinstance(y, int) and idx not in (None, '', '.'):
            try:
                hpi.setdefault(str(z).zfill(5), {})[y] = float(idx)
            except (TypeError, ValueError):
                pass
    json.dump(hpi, open(hpi_cache, 'w'))
    hpi_last = max(max(v) for v in hpi.values())

    # ---------- Metros >= 1M and airports ----------
    places = {}
    for r in read_tsv_zip_member(os.path.join(X, '2024_Gaz_place_national.txt')):
        base = r['NAME']
        for _ in range(3):
            base = re.sub(r' (city|town|CDP|village|borough|municipality|city and borough|urban county|metropolitan government|metro government|consolidated government|unified government|\(balance\))$', '', base)
        base = re.split(r'[-/]', base)[0].strip()
        places.setdefault((base, r['USPS']), (float(r['INTPTLAT']), float(r['INTPTLONG'])))
    metros = []
    with open(os.path.join(C, 'cbsapop'), encoding='latin-1') as f:
        for r in csv.DictReader(f):
            if r['LSAD'] != 'Metropolitan Statistical Area' or float(r['POPESTIMATE2024']) < 1_000_000:
                continue
            city = re.split(r'[-/]', r['NAME'].split(',')[0])[0].strip()
            st = r['NAME'].split(',')[1].strip().split('-')[0]
            ll = places.get((city, st))
            if ll:
                metros.append(dict(name=f'{city}, {st}', pop=int(r['POPESTIMATE2024']), lat=ll[0], lng=ll[1]))
            else:
                print('metro not located:', r['NAME'], file=sys.stderr)
    airports = []
    with open(os.path.join(C, 'airports'), encoding='utf-8') as f:
        for r in csv.DictReader(f):
            if r['type'] == 'large_airport' and r['iso_country'] == 'US' and r['scheduled_service'] == 'yes' and r['iata_code']:
                airports.append(dict(code=r['iata_code'], name=r['name'], lat=float(r['latitude_deg']), lng=float(r['longitude_deg'])))

    # ---------- OSRM drive times (cached) ----------
    city_ll = {f"{c['name']}|{c['state']}": (c['lat'], c['lng']) for c in cities}
    resort_cities = sorted({f"{r['city']}|{r['state']}" for r in resorts if f"{r['city']}|{r['state']}" in city_ll})
    osrm_path = os.path.join(C, 'osrm.json')
    osrm = json.load(open(osrm_path)) if os.path.exists(osrm_path) else {}

    def targets(c):
        lat, lng = c['lat'], c['lng']
        t = []
        for k in resort_cities:
            la, ln = city_ll[k]
            if k != f"{c['name']}|{c['state']}" and miles(lat, lng, la, ln) <= 30:
                t.append(('r', k, la, ln))
        for m in sorted(metros, key=lambda m: miles(lat, lng, m['lat'], m['lng']))[:2]:
            t.append(('m', m['name'], m['lat'], m['lng']))
        for ap_ in sorted(airports, key=lambda x: miles(lat, lng, x['lat'], x['lng']))[:2]:
            t.append(('a', ap_['code'], ap_['lat'], ap_['lng']))
        return t

    def route(c):
        key = f"{c['name']}|{c['state']}"
        t = targets(c)
        sig = '|'.join(x[1] for x in t)
        if key in osrm and osrm[key].get('sig') == sig:
            return key, osrm[key]
        coords = ';'.join([f"{c['lng']},{c['lat']}"] + [f'{x[3]},{x[2]}' for x in t])
        j = http_json(f'https://router.project-osrm.org/table/v1/driving/{coords}?sources=0&annotations=duration')
        if not j or j.get('code') != 'Ok':
            return key, None
        durs = j['durations'][0][1:]
        res = {'sig': sig, 'r': {}, 'm': {}, 'a': {}}
        for (kind, name, _, _), d in zip(t, durs):
            if d is not None:
                res[kind][name] = round(d / 60)
        time.sleep(0.4)
        return key, res

    if not a.skip_osrm:
        n = 0
        for c in cities:
            k, v = route(c)
            if v:
                osrm[k] = v
            n += 1
            if n % 100 == 0:
                json.dump(osrm, open(osrm_path, 'w'))
                print(f'osrm {n}/{len(cities)}', file=sys.stderr)
        json.dump(osrm, open(osrm_path, 'w'))

    # ---------- Assemble ----------
    def near_zctas(lat, lng, r=15):
        cand = []
        for zz, (la, ln) in zcta.items():
            if abs(la - lat) < 0.25 and abs(ln - lng) < 0.35 and zz in acs:
                dd = miles(lat, lng, la, ln)
                if dd <= r:
                    cand.append((dd, zz))
        return [zz for _, zz in sorted(cand)]

    def acs_metrics(d):
        if not d:
            return {}
        def v(k):
            x = d.get(k)
            return None if x is None or x < 0 else x  # ACS uses negative sentinels for suppressed values
        out = {
            'medIncome': v('B19013_E001'),
            'medHomeValue': v('B25077_E001'),
            'pctHomes1M': ratio(d, ['B25075_E025', 'B25075_E026', 'B25075_E027'], 'B25075_E001'),
            'pctSeasonal': ratio(d, ['B25004_E006'], 'B25001_E001'),
            'pctHH200k': ratio(d, ['B19001_E017'], 'B19001_E001'),
            'population': v('B01003_E001'),
            'medAge': v('B01002_E001'),
            'pctFromOtherState': ratio(d, ['B07001_E065'], 'B07001_E001'),
            'pctBachelorsPlus': ratio(d, ['B15003_E022', 'B15003_E023', 'B15003_E024', 'B15003_E025'], 'B15003_E001'),
            'pctWFH': ratio(d, ['B08301_E021'], 'B08301_E001'),
            'medRent': v('B25064_E001'),
        }
        return {k: x for k, x in out.items() if x is not None}

    def ratio(d, num, den):
        n = sum(d.get(k, 0) for k in num)
        dd = d.get(den, 0)
        return round(n / dd * 100, 2) if dd else None

    out = {}
    for c in cities:
        key = f"{c['name']}|{c['state']}"
        z = c['zip'] if c['zip'] in acs else nearest_zcta(c['lat'], c['lng'])
        d = acs.get(z, {}) if z else {}
        rec = {'zcta': z}
        rec.update(acs_metrics(d))
        # Fill suppressed/missing ACS values from the nearest ZCTAs (<=15 mi) that report them.
        need = [k for k in ACS_KEYS if rec.get(k) is None]
        if need:
            for nz in near_zctas(c['lat'], c['lng']):
                nd = acs_metrics(acs[nz])
                for k in list(need):
                    if nd.get(k) is not None:
                        rec[k] = nd[k]
                        need.remove(k)
                if not need:
                    break
        rec['pop20mi'] = pop_within(c['lat'], c['lng'], 20)
        rec['pop140mi'] = pop_within(c['lat'], c['lng'], 140)
        for hz in [c['zip'], z] + near_zctas(c['lat'], c['lng']):
            h = hpi.get(hz or '')
            if h and hpi_last in h and (hpi_last - 5) in h:
                rec['hpa5yr'] = round((h[hpi_last] / h[hpi_last - 5] - 1) * 100, 1)
                break
        fp = zc_best[z][1] if z in zc_best else None
        rec['countyFips'] = fp
        if fp in popest:
            rec['countyGrowth'] = popest[fp]['growth']
            rec['countyDomMig'] = popest[fp]['dommig']
        if fp in nri:
            rec['nriRisk'] = nri[fp]['score']
            rec['nriRating'] = nri[fp]['rating']
        if fp in amen:
            rec.update({'amenScale': amen[fp]['scale'], 'topo': amen[fp]['topo'], 'waterPct': amen[fp]['water'],
                        'climateZ': round(sum(amen[fp][k] for k in ('janSunZ', 'janTempZ', 'julTempZ', 'julHumZ')), 2)})
        o = osrm.get(key)
        if o:
            rec['driveToResortCity'] = o['r']
            if o['m']:
                n_, m_ = min(o['m'].items(), key=lambda kv: kv[1])
                rec['metroMin'], rec['metroName'] = m_, n_
            if o['a']:
                n_, m_ = min(o['a'].items(), key=lambda kv: kv[1])
                rec['airportMin'], rec['airportCode'] = m_, n_
        out[key] = {k: v for k, v in rec.items() if v is not None}

    meta = {
        'builtAt': date.today().isoformat(),
        'acs': f'US Census ACS {ACS_YEAR - 4}-{ACS_YEAR} 5-year estimates (ZCTA)',
        'hpiYears': f'{hpi_last - 5}-{hpi_last}',
        'metros': len(metros), 'airports': len(airports),
    }
    os.makedirs(os.path.join(ROOT, 'data'), exist_ok=True)
    with open(os.path.join(ROOT, 'data', 'market-data.js'), 'w') as f:
        f.write('// Generated by scripts/build_market_data.py; do not edit by hand.\n')
        f.write('window.NEHEMIAH_MARKET_DATA = ')
        json.dump({'meta': meta, 'cities': out}, f, separators=(',', ':'))
        f.write(';\n')
    print('wrote data/market-data.js', len(out), 'cities', meta, file=sys.stderr)


if __name__ == '__main__':
    main()
