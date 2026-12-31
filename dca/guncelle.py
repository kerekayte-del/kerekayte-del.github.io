#!/usr/bin/env python3
"""DCA hesaplayıcı veri güncelleyici. GitHub Actions çalıştırır (.github/workflows/dca.yml).

  python3 guncelle.py auto      zamanı geldiyse tam güncelleme, değilse yalnızca son fiyatlar
  python3 guncelle.py quick     yalnızca son fiyatlar (now.json)
  python3 guncelle.py refresh   listeler, aradaki günlerin kapanışları, temettü/bölünme düzeltmeleri, son fiyatlar

Dosyalar site/ altında ve "dca-data" dalında durur:
  now.json    {t, tf, fx, a}: son güncelleme, son tam güncelleme, dolar kuru, a[f] = [gün, dolar fiyat, fiyat zamanı]
  live.json   {t, r, e}: r[f] = {k: temel fiyat çarpanı, g: gün farkları, p: fiyatlar}  (temelden sonraki günler)
              e[f] = [eklenecek temettü, bölünme oranı]  (BIST'te henüz geçmişe işlenmemiş bugünkü hak kullanımı)
  index.json  varlık listesi
  state.json  temel dosyaların son günleri: yeni veri bunlarla karşılaştırılır
  d/*.json    temel geçmiş (çoğu güncellemede değişmez)
"""
from zoneinfo import ZoneInfo
import html, json, os, re, sys, time, statistics, subprocess, zlib, datetime as dt, concurrent.futures as cf

SITE = 'site'
UA = 'Mozilla/5.0'
NOW = int(time.time())
report = []
publish = []

def log(*a):
    print(*a, flush=True)

def http(url, tries=4, timeout=90):
    for i in range(tries):
        r = subprocess.run(['curl', '-s', '-m', str(timeout), '-A', UA, url], capture_output=True, text=True)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout
        if i < tries - 1:
            time.sleep(2 + 3 * i)
    raise RuntimeError('indirilemedi: ' + url)

def jget(url, ok=lambda j: True, tries=4):
    last = None
    for i in range(tries):
        try:
            j = json.loads(http(url, tries=2))
            if ok(j):
                return j
        except Exception as e:
            last = e
        time.sleep(2 + 3 * i)
    raise RuntimeError(f'geçersiz yanıt: {url} {last}')

def dn(day):  # 'YYYY-MM-DD' -> gün numarası
    return (dt.date.fromisoformat(day) - dt.date(1970, 1, 1)).days

def write_series(fn, rows):
    days = sorted(rows)
    n = [dn(d) for d in days]
    g = [n[0]] + [n[i] - n[i - 1] for i in range(1, len(n))]
    with open(f'{SITE}/d/{fn}.json', 'w') as f:
        json.dump({'g': g, 'p': [float(f'{rows[d]:.9g}') for d in days]}, f, separators=(',', ':'))
    publish.append({'as': f'd/{fn}.json', 'path': os.path.abspath(f'{SITE}/d/{fn}.json')})
    return days[0], days[-1]

# ---------------- CoinMarketCap ----------------
def is_stable(c):
    return any(t == 'stablecoin' or t.endswith('-stablecoin') for t in c.get('tags', []))

def cmc_top100():
    j = jget('https://api.coinmarketcap.com/data-api/v3/cryptocurrency/listing?start=1&limit=200&sortBy=market_cap&sortType=desc&convert=USD',
             ok=lambda j: len(j['data']['cryptoCurrencyList']) > 120)
    sel = [c for c in j['data']['cryptoCurrencyList'] if not is_stable(c)][:100]
    if len(sel) < 100:
        raise RuntimeError('CMC listesi eksik')
    out = []
    for c in sel:
        q = c['quotes'][0]
        out.append({'id': c['id'], 'name': c['name'], 'ticker': c['symbol'], 'rank': c['cmcRank'], 'dateAdded': c['dateAdded'],
                    'price': q['price'], 'ts': int(dt.datetime.fromisoformat(c['lastUpdated'].replace('Z', '+00:00')).timestamp())})
    return out

KNOWN_BAD = {('TAO', '2023-03-05')}  # CMC'de açıkça hatalı ilk gün kaydı
DATA_START = {'SHEL': '1989-01-18', 'XPT': '2010-01-01', 'XPD': '2011-01-01'}  # Yahoo'da bu tarihten önceki SHEL verisi tutarsız (tek günde x2, sık -%30)
# Platin ve paladyumda Yahoo'nun daha eski verisinde aylarca boşluk var; eksiksiz olduğu yıldan başlatıldı.
BASE_V = 2   # artırılınca emtia temelleri bir kez yeniden kurulur (2: yaz saatinde bir gün erkene kayan tarihler düzeltildi)

def cmc_history(c):
    start = int(dt.datetime.fromisoformat(c['dateAdded'].replace('Z', '+00:00')).timestamp()) - 3 * 86400
    start = max(start, 1262304000)
    rows, t = {}, start
    today = dt.datetime.utcfromtimestamp(NOW).date().isoformat()
    while t < NOW:
        e = min(t + 700 * 86400, NOW + 86400)
        j = jget(f"https://api.coinmarketcap.com/data-api/v3/cryptocurrency/historical?id={c['id']}&convertId=2781&timeStart={t}&timeEnd={e}",
                 ok=lambda j: 'quotes' in j['data'])
        for q in j['data']['quotes']:
            day = q['timeOpen'][:10]
            v = q['quote']['close']
            if v and v > 0 and day < today and (c['ticker'], day) not in KNOWN_BAD:
                rows[day] = v
        t = e
        time.sleep(0.25)
    if not rows:
        raise RuntimeError('CMC geçmişi boş: ' + c['ticker'])
    return rows

# ---------------- Yahoo ----------------
def yahoo_chart(sym, full=True):
    rng = 'period1=0&period2=9999999999' if full else 'range=5d'
    return jget(f'https://query1.finance.yahoo.com/v8/finance/chart/{sym}?{rng}&interval=1d&events=div,split&includeAdjustedClose=true',
                ok=lambda j: j['chart']['result'])['chart']['result'][0]

def yahoo_rows(j, adj=True):
    tz = ZoneInfo(j['meta']['exchangeTimezoneName'])   # yaz/kış saati her gün için ayrı: gmtoffset yalnız bugünün farkını verir
    a = j['indicators'].get('adjclose', [{}])[0].get('adjclose') if adj else None
    c = j['indicators']['quote'][0]['close']
    rows = {}
    for i, t in enumerate(j.get('timestamp', [])):
        p = a[i] if a else c[i]
        if p is None or c[i] is None or p <= 0:
            continue
        rows[dt.datetime.fromtimestamp(t, tz).date().isoformat()] = p
    return rows

def yahoo_live(sym):
    m = yahoo_chart(sym, full=False)['meta']
    ts = m.get('regularMarketTime'); p = m.get('regularMarketPrice')
    if not ts or not p:
        return None
    day = dt.datetime.utcfromtimestamp(ts + m.get('gmtoffset', 0)).date().isoformat()
    return day, p, ts, m

def us_top50():
    j = jget('https://query1.finance.yahoo.com/v1/finance/screener/predefined/saved?scrIds=largest_market_cap&count=250',
             ok=lambda j: j['finance']['result'])
    EX = {'NMS', 'NGM', 'NCM', 'NYQ', 'ASE', 'PCX', 'BTS'}
    SKIP = {'BRK-A', 'GOOG'}  # aynı şirketin diğer sınıfı kullanılıyor: BRK-B, GOOGL
    seen, out = set(), []
    for x in j['finance']['result'][0]['quotes']:
        if x.get('quoteType') != 'EQUITY' or x.get('exchange') not in EX or not x.get('marketCap') or x['symbol'] in SKIP:
            continue
        nm = re.sub(r'[^a-z0-9]', '', (x.get('longName') or x.get('shortName') or '').lower())
        nm = re.sub(r'(inc|corp|corporation|class[abc]|co|ltd|plc|nv|sa|ag|the)+$', '', nm)
        if nm in seen:
            continue
        seen.add(nm)
        out.append({'ticker': x['symbol'], 'name': x.get('longName') or x.get('shortName'), 'mcap': x['marketCap']})
    if len(out) < 50:
        raise RuntimeError('ABD listesi eksik')
    return out[:50]

COMMODITIES = [('Altın', 'XAU', 'GC=F'), ('Gümüş', 'XAG', 'SI=F'), ('Platin', 'XPT', 'PL=F'), ('Paladyum', 'XPD', 'PA=F'), ('Bakır', 'COPPER', 'HG=F'),
               ('Brent Petrol', 'BRENT', 'BZ=F'), ('Doğalgaz', 'NATGAS', 'NG=F')]

# ---------------- İş Yatırım + TCMB ----------------
def isy_rows(t):
    base = 'https://www.isyatirim.com.tr/_layouts/15/Isyatirim.Website/Common/Data.aspx/HisseTekil?hisse={}&startdate={}&enddate={}'
    end = dt.date.today().strftime('%d-%m-%Y')
    for ranges in ([('01-01-1990', end)], [('01-01-1990', '31-12-2010'), ('01-01-2011', end)]):
        try:
            v = []
            for a, b in ranges:
                v += jget(base.format(t, a, b), ok=lambda j: j.get('ok') and j['value'], tries=2)['value']
            return v
        except Exception:
            continue
    raise RuntimeError('İş Yatırım verisi alınamadı: ' + t)

def isy_fix_mistimed(t, R):
    """İş Yatırım bir bölünmeyi hak kullanım gününden sonra işlemişse, aradaki günleri
    kaynağın kendi sonraki oranıyla düzeltir. R: tarih sıralı [(gün, düzeltilmiş, ham)]."""
    fixed = []
    for i in range(1, len(R)):
        f = (R[i][1] / R[i][2]) / (R[i - 1][1] / R[i - 1][2])
        if f < 1.15 or abs(R[i][2] / R[i - 1][2] * f - 1) < 0.25:
            continue
        for k in range(i - 1, max(0, i - 30), -1):
            if abs(R[k][2] / R[k - 1][2] * f - 1) < 0.03:
                r = R[i][1] / R[i][2]
                for m in range(k, i):
                    R[m] = (R[m][0], R[m][2] * r, R[m][2])
                fixed.append((R[k][0], R[i - 1][0]))
                break
    if fixed:
        report.append(f'{t}: İş Yatırım bölünmeyi geç işlemiş, düzeltildi: ' + ', '.join(f'{a}..{b}' for a, b in fixed))
    return R

def tcmb_today_selling():
    s = http('https://www.tcmb.gov.tr/kurlar/today.xml', tries=3, timeout=12)
    blk = re.search(r'Kod="USD".*?</Currency>', s, re.S).group(0)
    return float(re.search(r'<ForexSelling>([^<]+)</ForexSelling>', blk).group(1))

def bist_top50():
    """İş Yatırım'ın tüm hisseler tablosundan piyasa değerine göre ilk 50."""
    s = http('https://www.isyatirim.com.tr/tr-tr/analiz/hisse/Sayfalar/Temel-Degerler-Ve-Oranlar.aspx')
    for m in re.finditer(r'<table.*?</table>', s, re.S):
        rows = [[html.unescape(re.sub(r'<[^>]+>', '', c)).strip() for c in re.findall(r'<t[hd].*?</t[hd]>', r, re.S)]
                for r in re.findall(r'<tr.*?</tr>', m.group(0), re.S)]
        if not rows or 'Kod' not in rows[0] or not any('Piyasa Değeri(mn TL)' in c for c in rows[0]):
            continue
        col = next(i for i, c in enumerate(rows[0]) if 'Piyasa Değeri(mn TL)' in c)
        out = []
        for r in rows[1:]:
            try:
                out.append((float(r[col].replace('.', '').replace(',', '.')), r[0], r[1]))
            except (ValueError, IndexError):
                pass
        out.sort(reverse=True)
        if len(out) > 300:
            return [{'ticker': t, 'name': n} for _, t, n in out[:50]]
    raise RuntimeError('BIST piyasa değeri tablosu okunamadı')

# ---------------- pencere (son günler) ----------------
EPOCH = dt.date(1970, 1, 1)
def day_of(n):
    return (EPOCH + dt.timedelta(n)).isoformat()

def isy_usd(t, v):
    v = sorted(v, key=lambda r: dt.datetime.strptime(r['HGDG_TARIH'], '%d-%m-%Y'))
    R = [(dt.datetime.strptime(r['HGDG_TARIH'], '%d-%m-%Y').date().isoformat(), r['HGDG_KAPANIS'], r['HG_KAPANIS'], r['DD_DEGER'])
         for r in v if r['HGDG_KAPANIS'] and r['HG_KAPANIS'] and r['DD_DEGER']]
    fx = {d: x for d, _, _, x in R}
    return {d: a / fx[d] for d, a, _ in isy_fix_mistimed(t, [(d, a, b) for d, a, b, _ in R])}

def fetch_full(a, extra):
    """Varlığın tüm geçmişi (yeni giren ya da temeli yeniden kurulması gerekenler)."""
    if a['c'] == 'crypto':
        return cmc_history(extra), None
    if a['c'] == 'bist':
        return isy_usd(a['t'], isy_rows(a['t'])), None
    j = yahoo_chart(a['y'])
    rows = yahoo_rows(j)
    if a['t'] in DATA_START:
        rows = {d: v for d, v in rows.items() if d >= DATA_START[a['t']]}
    return rows, j['meta']

def fetch_window(a, extra, first):
    """first (gün no) ve sonrası."""
    if a['c'] == 'crypto':
        rows, t = {}, first * 86400 - 86400
        today = dt.datetime.utcfromtimestamp(NOW).date().isoformat()
        while t < NOW:
            e = min(t + 700 * 86400, NOW + 86400)
            j = jget(f"https://api.coinmarketcap.com/data-api/v3/cryptocurrency/historical?id={extra['id']}&convertId=2781&timeStart={t}&timeEnd={e}",
                     ok=lambda j: 'quotes' in j['data'])
            for q in j['data']['quotes']:
                d, v = q['timeOpen'][:10], q['quote']['close']
                if v and v > 0 and d < today and (a['t'], d) not in KNOWN_BAD:
                    rows[d] = v
            t = e
        meta = None
    elif a['c'] == 'bist':
        b = (EPOCH + dt.timedelta(first)).strftime('%d-%m-%Y'); e = dt.date.today().strftime('%d-%m-%Y')
        u = f"https://www.isyatirim.com.tr/_layouts/15/Isyatirim.Website/Common/Data.aspx/HisseTekil?hisse={a['t']}&startdate={b}&enddate={e}"
        for i in range(5):  # sunucu ara sıra takılıyor: kısa süre bekle, yeniden dene
            try:
                j = json.loads(http(u, tries=1, timeout=(4, 6, 20, 20, 40)[i]))
                if j.get('ok') and j['value']:
                    break
            except Exception:
                j = None
            time.sleep(0.5 + i)
        if not j or not j.get('value'):
            raise RuntimeError('İş Yatırım yanıt vermedi')
        rows, meta = isy_usd(a['t'], j['value']), None
    else:
        j = jget(f"https://query1.finance.yahoo.com/v8/finance/chart/{a['y']}?period1={(first - 1) * 86400}&period2={NOW + 86400}&interval=1d&events=div,split&includeAdjustedClose=true",
                 ok=lambda j: j['chart']['result'])['chart']['result'][0]
        rows, meta = yahoo_rows(j), j['meta']
    return {d: v for d, v in rows.items() if dn(d) >= first}, meta

def factor(cat, tail, win):
    """Temel ile yeni pencerenin ortak günleri. Döner: çarpan k, ya da None = tüm geçmiş yeniden alınmalı."""
    r = [win[day_of(d)] / p for d, p in tail[:-1] if day_of(d) in win]  # son gün yarım olabilir, sayma
    if len(r) < 3:
        return None
    m = statistics.median(r); spread = max(abs(x / m - 1) for x in r)
    if cat == 'crypto':
        return 1 if abs(m - 1) < 0.02 else None      # CMC'nin tekil düzeltmeleri pencereyle gelir
    if spread > 2e-4:
        return None
    if abs(m - 1) < 2e-5:
        return 1
    return m if cat == 'us' else None                # ABD: temettü/bölünme tüm geçmişi aynı oranda ölçekler

def bist_live(a, rows, rate):
    j = yahoo_chart(a['y'], full=False)
    m = j['meta']; ts, p = m.get('regularMarketTime'), m.get('regularMarketPrice')
    last = max(rows)
    if not ts or not p:
        return [dn(last), rows[last], None], m, None
    loc = dt.datetime.utcfromtimestamp(ts + 10800)
    day = loc.date().isoformat()
    if day < last or (day == last and (loc.hour, loc.minute) >= (18, 5)):
        return [dn(last), rows[last], ts if day == last else None], m, None   # resmi kapanış İş Yatırım'da var
    ev = j.get('events', {}); add, mul = 0, 1
    after = lambda t: last < dt.datetime.utcfromtimestamp(int(t) + 10800).date().isoformat() <= day
    for t, x in ev.get('dividends', {}).items():
        if after(t): add += x['amount']
    for t, x in ev.get('splits', {}).items():
        if after(t): mul *= x['numerator'] / x['denominator']
    return [dn(day), (p + add) * mul / rate, ts], m, [add, mul, dn(day)] if (add, mul) != (0, 1) else None

def save_json(name, obj):
    with open(f'{SITE}/{name}', 'w') as f:
        json.dump(obj, f, ensure_ascii=False, separators=(',', ':'))
    publish.append({'as': name, 'path': os.path.abspath(f'{SITE}/{name}')})

def scan(cat, t, rows):
    days = sorted(rows)
    lim = (3.0, 0.3) if cat == 'crypto' else (1.6, 0.55)
    for i in range(1, len(days)):
        ch = rows[days[i]] / rows[days[i - 1]]
        if ch > lim[0] or ch < lim[1]:
            report.append(f'{t}: {days[i - 1]} → {days[i]} günlük değişim x{ch:.3f} (kontrol edilmeli)')

def make_tail(rows):
    return [[dn(d), float(f'{rows[d]:.9g}')] for d in sorted(rows)[-12:]]

SRC = {'crypto': 'CoinMarketCap', 'us': 'Yahoo Finance (temettü+bölünme düzeltmeli)',
       'bist': 'İş Yatırım (düzeltilmiş) + TCMB döviz satış', 'commodity': 'Yahoo Finance (vadeli işlem)'}

def refresh():
    load = lambda n: json.load(open(f'{SITE}/{n}'))
    os.makedirs(f'{SITE}/d', exist_ok=True)
    prev = load('index.json')['assets']; state = load('state.json')
    oldr, olda = load('live.json').get('r', {}), load('now.json').get('a', {})
    pname = {a['f']: a['n'] for a in prev}
    # güncel listeler
    assets, extra = [], {}
    for c in cmc_top100():
        f = f"cmc_{c['id']}"; extra[f] = c
        assets.append({'c': 'crypto', 't': c['ticker'], 'n': c['name'], 'f': f, 'rank': c['rank']})
    for u in us_top50():
        assets.append({'c': 'us', 't': u['ticker'], 'n': u['name'], 'f': 'us_' + re.sub(r'[^A-Za-z0-9]', '_', u['ticker']), 'y': u['ticker']})
    for b in bist_top50():
        f = 'bist_' + b['ticker']
        assets.append({'c': 'bist', 't': b['ticker'], 'n': pname.get(f) or b['name'], 'f': f, 'y': b['ticker'] + '.IS'})
    for name, t, y in COMMODITIES:
        assets.append({'c': 'commodity', 't': t, 'n': name, 'f': 'cmd_' + re.sub(r'[^A-Za-z0-9]', '_', y), 'y': y})
    counts = {c: sum(a['c'] == c for a in assets) for c in SRC}
    if counts != {'crypto': 100, 'us': 50, 'bist': 50, 'commodity': len(COMMODITIES)}:
        raise RuntimeError(f'varlık sayıları hatalı: {counts}')
    try:
        rate = tcmb_today_selling()
    except Exception:
        rate = load('now.json')['fx']; report.append('Dolar kuru alınamadı, önceki kur kullanıldı')
    today = (dt.date.today() - EPOCH).days
    # temeli çok eskiyenler azar azar yeniden kurulur (120-360 gün arası, çalışma başına en çok 15)
    stale = [a['f'] for a in assets if a['f'] in state and today - state[a['f']][-1][0] > 120 + zlib.crc32(a['f'].encode()) % 240][:15]
    if state.get('_v') != BASE_V:
        stale += [a['f'] for a in assets if a['c'] == 'commodity']

    times, events = [], {}
    def job(a):
        t0 = time.time(); r = job0(a); times.append((round(time.time() - t0, 1), a['t'], a['c'])); return r
    def job0(a):
        f, x = a['f'], extra.get(a['f'])
        for attempt in range(2):
            try:
                rows, k, note, ev = None, None, None, None
                if f in state and f not in stale:
                    rows, meta = fetch_window(a, x, state[f][0][0])
                    k = factor(a['c'], state[f], rows)
                    if k is None:
                        note = 'geçmiş yeniden indirildi (temettü, bölünme ya da kaynak düzeltmesi)'
                if k is None:
                    rows, meta = fetch_full(a, x)
                if not rows:
                    raise RuntimeError('veri boş')
                if a['c'] == 'crypto':
                    live = [dn(dt.datetime.utcfromtimestamp(x['ts']).date().isoformat()), x['price'], x['ts']]
                elif a['c'] == 'bist':
                    live, meta, ev = bist_live(a, rows, rate)
                else:
                    ts = meta['regularMarketTime']
                    live = [dn(dt.datetime.utcfromtimestamp(ts + meta.get('gmtoffset', 0)).date().isoformat()), meta['regularMarketPrice'], ts]
                if ev: events[f] = ev
                return a, rows, k, live, meta, note, None
            except Exception as e:
                err = e; time.sleep(3)
        return a, None, None, None, None, None, err

    recent, live, failed, out = {}, {}, [], []
    log('listeler hazır', round(time.time() - NOW), 'sn')
    groups = [([a for a in assets if a['c'] == 'crypto'], 6), ([a for a in assets if a['c'] in ('us', 'commodity')], 6), ([a for a in assets if a['c'] == 'bist'], 6)]
    with cf.ThreadPoolExecutor(3) as outer:
        def run(g):
            with cf.ThreadPoolExecutor(g[1]) as ex:
                return list(ex.map(job, g[0]))
        results = [r for part in outer.map(run, groups) for r in part]
    log('veriler hazır', round(time.time() - NOW), 'sn; tür başına toplam:', {c: round(sum(t for t, _, x in times if x == c)) for c in SRC}, 'en yavaşlar:', sorted(times, reverse=True)[:4])
    for a, rows, k, lv, meta, note, err in results:
        f = a['f']; a['src'] = SRC[a['c']]
        if err is not None:
            failed.append(a['t'])
            if f not in state:
                continue  # yeni varlık ama verisi yok: listeye ekleme
            if f in oldr: recent[f] = oldr[f]
            if f in olda: live[f] = olda[f]
            out.append(a); continue
        if k is None:
            if f not in state: scan(a['c'], a['t'], rows)
            write_series(f, rows); state[f] = make_tail(rows)
            if note: report.append(f"{a['t']}: {note}")
        else:
            n = [dn(d) for d in sorted(rows)]
            recent[f] = {'k': float(f'{k:.10g}'), 'g': [n[0]] + [n[i] - n[i - 1] for i in range(1, len(n))], 'p': [float(f'{rows[day_of(x)]:.9g}') for x in n]}
            scan(a['c'], a['t'], rows)
        last = max(rows)
        if lv[0] < dn(last): lv = [dn(last), rows[last], None]
        live[f] = lv
        ch = lv[1] / rows[last]
        if a['c'] != 'crypto' and not 0.7 < ch < 1.4:
            report.append(f"{a['t']}: son fiyat önceki kapanışın x{ch:.2f} katı (kontrol edilmeli)")
        if today - dn(last) > (3 if a['c'] == 'crypto' else 12):
            report.append(f"{a['t']}: kaynakta son gün {last}")
        if a['c'] == 'bist' and f not in pname and meta and meta.get('longName'):
            a['n'] = meta['longName']
        out.append(a)
    if not any(err is not None and a['c'] == 'commodity' for a, *_, err in results):
        state['_v'] = BASE_V
    if len(failed) > 20:
        raise RuntimeError(f'{len(failed)} varlığın verisi alınamadı: ' + ', '.join(failed[:30]))
    if failed:
        report.append('Bu varlıklarda yeni veri alınamadı, önceki veri duruyor: ' + ', '.join(failed))
    pk = {a['f']: a for a in prev}; nk = {a['f']: a for a in out}
    ins = [f"{a['t']} ({a['c']})" for f, a in nk.items() if f not in pk]; outs = [f"{a['t']} ({a['c']})" for f, a in pk.items() if f not in nk]
    if ins: report.append('Listeye giren: ' + ', '.join(ins))
    if outs: report.append('Listeden çıkan: ' + ', '.join(outs))
    save_json('index.json', {'assets': out})
    save_json('live.json', {'t': NOW, 'r': recent, 'e': events})
    save_json('now.json', {'t': int(time.time()), 'tf': NOW, 'fx': rate, 'a': live})
    save_json('state.json', state)

# ---------------- yalnızca son fiyatlar ----------------
def spark(syms):
    out = {}
    def part(p):
        j = jget('https://query1.finance.yahoo.com/v7/finance/spark?symbols=' + ','.join(p) + '&range=1d&interval=1d', ok=lambda j: j['spark']['result'])
        return {x['symbol']: x['response'][0]['meta'] for x in j['spark']['result'] if x.get('response')}
    with cf.ThreadPoolExecutor(3) as ex:
        for r in ex.map(part, [syms[i:i + 20] for i in range(0, len(syms), 20)]):
            out.update(r)
    return out

def quick():
    load = lambda n: json.load(open(f'{SITE}/{n}'))
    assets = load('index.json')['assets']; lv = load('live.json'); now = load('now.json')
    a, r, e = now['a'], lv['r'], lv.get('e', {})
    try:
        fx = tcmb_today_selling()
    except Exception:
        fx = now['fx']; report.append('Dolar kuru alınamadı, önceki kur kullanıldı')
    coins = {f"cmc_{c['id']}": c for c in cmc_top100()}
    q = spark([x['y'] for x in assets if x['c'] != 'crypto'])
    miss = []
    for x in assets:
        f = x['f']
        if x['c'] == 'crypto':
            c = coins.get(f)
            if c: a[f] = [dn(dt.datetime.utcfromtimestamp(c['ts']).date().isoformat()), c['price'], c['ts']]
            continue
        m = q.get(x['y']) or {}
        p, ts = m.get('regularMarketPrice'), m.get('regularMarketTime')
        if not p or not ts:
            miss.append(x['t']); continue
        loc = dt.datetime.utcfromtimestamp(ts + m.get('gmtoffset', 0)); day = dn(loc.date().isoformat())
        if x['c'] == 'bist':
            last, lp = (sum(r[f]['g']), r[f]['p'][-1]) if f in r else (a[f][0], a[f][1])
            if day < last or (day == last and (loc.hour, loc.minute) >= (18, 5)):
                a[f] = [last, lp, ts if day == last else a[f][2]]; continue
            add, mul, ed = e.get(f, [0, 1, 0])
            if day == ed: p = (p + add) * mul
            p /= fx
        elif f in a and day < a[f][0]:
            continue
        a[f] = [day, p, ts]
    if len(miss) > 20:
        raise RuntimeError(f'{len(miss)} varlığın son fiyatı alınamadı')
    if miss: report.append('Son fiyatı alınamayan: ' + ', '.join(miss))
    save_json('now.json', {**now, 't': int(time.time()), 'fx': fx, 'a': a})

# Tam güncelleme saatleri (UTC): kripto gün kapanışı · BIST açılışı · ABD açılışı · BIST kapanışı sonrası · ABD kapanışı
FULL_AT = [(0, 20), (7, 20), (14, 45), (16, 30), (21, 20)]
def full_due():
    try:
        now = json.load(open(f'{SITE}/now.json')); old = json.load(open(f'{SITE}/state.json')).get('_v') != BASE_V
    except Exception:
        return True
    n = dt.datetime.utcfromtimestamp(NOW)
    marks = [dt.datetime(n.year, n.month, n.day, h, m) - dt.timedelta(days=d) for d in (0, 1) for h, m in FULL_AT]
    due = max(x for x in marks if x <= n)
    since = lambda k: dt.datetime.utcfromtimestamp(now.get(k, 0))
    return (old or since('tf') < due) and (n - since('try')).total_seconds() > 1800   # başarısız denemeden sonra yarım saat bekle

def auto():
    if full_due():
        try:
            return refresh()
        except Exception as x:
            log('Tam güncelleme olmadı:', x); publish.clear()
            report.append('Tam güncelleme olmadı: ' + str(x))
            p = f'{SITE}/now.json'; now = json.load(open(p)); now['try'] = NOW; json.dump(now, open(p, 'w'))
    quick()

if __name__ == '__main__':
    try:
        {'refresh': refresh, 'quick': quick, 'auto': auto}[sys.argv[1] if len(sys.argv) > 1 else 'auto']()
    except Exception as e:
        open('report.txt', 'w').write('HATA, yayımlanmadı: ' + str(e) + '\n' + '\n'.join(report))
        log('HATA', e)
        sys.exit(1)
    json.dump(publish, open('publish_list.json', 'w'), ensure_ascii=False)
    open('report.txt', 'w').write('\n'.join(report) if report else 'Sorun yok.')
    log(f'Tamam: {len(publish)} dosya yayımlanacak. Rapor:')
    log(open('report.txt').read())
