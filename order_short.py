#!/usr/bin/env python3
"""ORDER-WIN GAP-UP SHORT on Kotak Neo (intraday, MIS). Separate fund from the NIFTY S3 algo.

Rule (from the backtests in toymoney/NseIndia_arvnd_mix):
  1. NSE 'order win' filing made OUTSIDE market hours (after the last 15:30 close, before 09:15).
  2. Next session opens +2% to +9.5% above the previous close.
  3. The 09:20 and 09:25 five-minute candles each have volume <= the 09:15 candle.
  4. Stock is in the EQ series at Kotak (BE / T2T / SME stocks cannot be shorted intraday).
  -> SHORT at ~09:30. Stop-loss +3% above entry (an SL order rests at Kotak).
     At -1%: buy back HALF, and move the stop on the rest to the entry price.
     Everything left is bought back at 15:10 (Kotak closes MIS positions around 15:15-15:20).

Money: ORDER_SHORT_FUND (Rs 1,00,000) x ORDER_SHORT_LEVERAGE (3) per trade, split equally when
several stocks qualify on the same morning. Profits refill the fund to the bar first; anything
above it is reported for withdrawal. After 2 stop-losses in a row no new trades until START.

Orders are sent ONLY when ORDER_SHORT_LIVE=YES. Otherwise it runs as a dry run (no orders) and
reports what it would have done. Candles and volumes come from Upstox, orders from Kotak.
"""
from datetime import datetime, timedelta, time as dt_time
import gzip
import json
import math
import os
import uuid

import requests

from kotak_live import ENDED, Unknown, env, f

from s3_algo import IST
ORDER_WORDS = ('bagging', 'receiving of order')
QUEUE_URL = 'https://raw.githubusercontent.com/toymoney/NseIndia_arvnd_mix/orders-queue/orders_queue.json'
OPEN, DECIDE_FROM, DECIDE_UNTIL = dt_time(9, 15), dt_time(9, 30, 20), dt_time(9, 40)


def tick(price, up=False):
    """Round to the Rs 0.05 tick (valid for every NSE equity price band)."""
    n = price/.05
    return round((math.ceil(n-1e-6) if up else math.floor(n+1e-6))*.05, 2)


def eq_costs(sell, buy, qty, orders, brokerage):
    """Approximate intraday equity charges (short: sell first, buy back)."""
    s, b = sell*qty, buy*qty
    c = dict(brokerage=brokerage*orders, stt=.00025*s, exchange=.0000297*(s+b), stamp=.00003*b, sebi=.000001*(s+b))
    c['gst'] = .18*(c['brokerage']+c['exchange']+c['sebi'])
    return c


def prev_session_close(t):
    """Most recent weekday 15:30 before today's open (exchange holidays only widen the window)."""
    d = t.date()-timedelta(days=1)
    while d.weekday() > 4:
        d -= timedelta(days=1)
    return datetime.combine(d, dt_time(15, 30), IST)


def filed_at(text):
    for fmt in ('%d-%b-%Y %H:%M:%S', '%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S'):
        try:
            return datetime.strptime(str(text)[:19], fmt).replace(tzinfo=IST)
        except ValueError:
            continue
    return None


class OrderShort:
    def __init__(self, bot, live, clock=None, http=None):
        self.bot, self.live, self.k = bot, live, live.k
        self.clock = clock or (lambda: datetime.now(IST))
        self.http = http or requests
        self.d = bot.state.setdefault('order_short', {'rows': [], 'days': {}, 'consec_stops': 0, 'halted': False})
        self.armed = env('ORDER_SHORT_LIVE') == 'YES'
        self.fund = float(env('ORDER_SHORT_FUND', '100000'))
        self.lev = float(env('ORDER_SHORT_LEVERAGE', '3'))
        self.stop_pct = float(env('ORDER_SHORT_STOP', '0.03'))
        self.half_pct = float(env('ORDER_SHORT_HALF', '0.01'))
        self.gap_min, self.gap_max = float(env('ORDER_SHORT_GAP_MIN', '2')), float(env('ORDER_SHORT_GAP_MAX', '9.5'))
        self.max_consec = int(env('ORDER_SHORT_MAX_CONSEC_STOPS', '2'))
        self.brokerage = float(env('ORDER_SHORT_BROKERAGE', env('KOTAK_BROKERAGE', '0')))
        hh, mm = env('ORDER_SHORT_EXIT', '15:10').split(':')
        self.exit_at = dt_time(int(hh), int(mm))
        self.queue_url = env('ORDER_SHORT_QUEUE_URL', QUEUE_URL)
        self.isin_cache = {}

    # ---------- helpers ----------
    def say(self, text, key=None):
        self.bot.emit('short-'+(key or uuid.uuid4().hex[:12]), text)

    def today(self):
        return self.clock().date().isoformat()

    def day(self):
        return self.d['days'].setdefault(self.today(), {'candidates': {}, 'decided': False, 'skips': []})

    def open_rows(self):
        return [r for r in self.d['rows'] if r['status'] in ('ENTERING', 'OPEN')]

    def done_today(self):
        return [r for r in self.d['rows'] if r['day'] == self.today() and 'net_rs' in r]

    # ---------- money (same bar rule as the NIFTY fund) ----------
    def by_day(self):
        days = {}
        for r in self.d['rows']:
            if 'net_rs' in r:
                days[r['day']] = days.get(r['day'], 0)+r['net_rs']
        return days

    def ledger(self):
        fund, out = self.fund, {}
        for day, net in sorted(self.by_day().items()):
            if day < self.today():
                fund += net
                if fund > self.fund:
                    out[day], fund = fund-self.fund, self.fund
        return fund, out

    def equity(self):
        return self.ledger()[0]+self.by_day().get(self.today(), 0)

    # ---------- 1. candidates: order filings since the last close ----------
    def nse_filings(self, since, until):
        """Directly from NSE (may be blocked from some server IPs)."""
        try:
            from curl_cffi import requests as cffi
            s = cffi.Session(impersonate='chrome')
        except ImportError:
            s = requests.Session()
        h = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36',
             'Accept-Language': 'en-IN,en;q=0.9'}
        r = s.get('https://www.nseindia.com', headers=h, timeout=12)
        base = str(r.url).split('/', 3)
        base = f'{base[0]}//{base[2]}' if len(base) > 2 else 'https://www.nseindia.com'
        api = {**h, 'Accept': 'application/json, text/plain, */*', 'Referer': base+'/companies-listing/corporate-filings-announcements'}
        url = (f'{base}/api/corporate-announcements?index=equities&from_date={since:%d-%m-%Y}&to_date={until:%d-%m-%Y}')
        r = s.get(url, headers=api, timeout=15)
        if r.status_code != 200:
            raise RuntimeError(f'NSE HTTP {r.status_code}')
        data = r.json()
        data = data.get('data', []) if isinstance(data, dict) else data
        return [{'symbol': x.get('symbol'), 'filed': x.get('an_dt')} for x in data
                if any(w in (x.get('desc') or '').lower() for w in ORDER_WORDS)]

    def queue_filings(self):
        """Fallback list published by the GitHub order watcher."""
        r = self.http.get(self.queue_url, timeout=10)
        r.raise_for_status()
        return r.json().get('filings', [])

    def load_candidates(self):
        t = self.clock()
        day = self.day()
        if t.weekday() > 4 or not dt_time(8, 50) <= t.time() < DECIDE_FROM or day.get('last_load', 0) > t.timestamp()-180:
            return
        day['last_load'] = t.timestamp()
        since, until = prev_session_close(t), datetime.combine(t.date(), OPEN, IST)
        found, errors = [], []
        for name, fn in (('NSE', lambda: self.nse_filings(since, until)), ('GitHub list', self.queue_filings)):
            try:
                found += fn()
            except Exception as exc:
                errors.append(f'{name}: {type(exc).__name__}')
        for x in found:
            when = filed_at(x.get('filed'))
            sym = str(x.get('symbol') or '').strip().upper()
            if sym and when and since < when < until:
                day['candidates'].setdefault(sym, when.strftime('%d-%b %H:%M'))
        day['sources_failed'] = errors
        if t.time() >= dt_time(9, 16) and not day.get('told'):
            day['told'] = True
            c = day['candidates']
            self.say(('ORDER SHORT watchlist today: '+', '.join(f'{s} (filed {w})' for s, w in sorted(c.items()))
                      if c else 'ORDER SHORT: no order-win filings since the last close. No trade today.')
                     + (f'\n(Could not read: {"; ".join(errors)})' if errors and len(errors) == 2 else ''),
                     'watch-'+self.today())
        self.bot.save()

    # ---------- 2. the 09:30 check ----------
    def scrip(self, sym):
        """Kotak EQ-series row (token, trading symbol, ISIN) or None if not EQ series."""
        rows = self.k.c.search_scrip(exchange_segment='nse_cm', symbol=sym)
        if not isinstance(rows, list):
            raise Unknown('scrip search: '+self.k.reason(rows))
        for x in rows:
            if str(x.get('pTrdSymbol', '')).strip().upper() == f'{sym}-EQ':
                return {'token': str(x.get('pSymbol')).strip(), 'symbol': str(x['pTrdSymbol']).strip(),
                        'isin': str(x.get('pISIN') or x.get('pIsin') or '').strip()}
        return None

    def upstox_key(self, sym, isin):
        if isin:
            return f'NSE_EQ|{isin}'
        if not self.isin_cache:
            r = requests.get('https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz', timeout=90)
            rows = json.loads(gzip.decompress(r.content) if r.content[:2] == b'\x1f\x8b' else r.content)
            self.isin_cache = {x['trading_symbol']: x['instrument_key'] for x in rows if x.get('segment') == 'NSE_EQ'}
        return self.isin_cache.get(sym)

    def candles(self, key):
        """Today's 5-minute candles from Upstox as {HH:MM: (open, high, low, close, volume)}."""
        enc = requests.utils.quote(key, safe='')
        rows = self.bot.api.get(f'/v3/historical-candle/intraday/{enc}/minutes/5')['candles']
        out = {}
        for r in rows:
            ts = datetime.fromisoformat(str(r[0]))
            if ts.date() == self.clock().date():
                out[ts.strftime('%H:%M')] = tuple(float(v) for v in r[1:6])
        return out

    def quote(self, key):
        row = next(iter(self.bot.api.get('/v2/market-quote/quotes', {'instrument_key': key}).values()), {})
        ltp = f(row.get('last_price'))
        prev = ltp-f(row.get('net_change')) if ltp else 0.
        depth = row.get('depth') or {}
        best = lambda side: f(((depth.get(side) or [{}])[0]).get('price'))   # noqa: E731
        return {'ltp': ltp, 'prev': prev, 'bid': best('buy'), 'ask': best('sell')}

    def check(self, sym):
        """('GO', info) or ('SKIP', reason)."""
        s = self.scrip(sym)
        if not s:
            return 'SKIP', 'not EQ series at Kotak (cannot short intraday)'
        key = self.upstox_key(sym, s['isin'])
        if not key:
            return 'SKIP', 'no Upstox price key'
        c = self.candles(key)
        if not all(x in c for x in ('09:15', '09:20', '09:25')):
            return 'WAIT', '09:25 candle not ready'
        q = self.quote(key)
        if not q['prev']:
            return 'SKIP', 'no previous close'
        gap = (c['09:15'][0]/q['prev']-1)*100
        v1, v2, v3 = c['09:15'][4], c['09:20'][4], c['09:25'][4]
        info = dict(s, key=key, gap=round(gap, 2), vols=[int(v1), int(v2), int(v3)], ref=c['09:25'][3])
        if not self.gap_min <= gap < self.gap_max:
            return 'SKIP', f'opened {gap:+.1f}% (needs +{self.gap_min:g}% to +{self.gap_max:g}%)'
        if v2 > v1 or v3 > v1:
            return 'SKIP', f'volume rising after the open (9:15 {int(v1):,} | 9:20 {int(v2):,} | 9:25 {int(v3):,})'
        return 'GO', info

    def decide(self):
        t = self.clock()
        day = self.day()
        if day['decided'] or t.weekday() > 4 or not DECIDE_FROM <= t.time() <= DECIDE_UNTIL:
            return
        if not day['candidates']:
            day['decided'] = True
            return
        go, lines, waiting = [], [], False
        for sym in sorted(day['candidates']):
            try:
                verdict, x = self.check(sym)
            except Exception as exc:
                verdict, x = 'SKIP', f'check failed ({type(exc).__name__})'
            if verdict == 'WAIT' and t.time() < dt_time(9, 34):
                waiting = True
                continue
            if verdict == 'GO':
                go.append((sym, x))
                lines.append(f'{sym}: SHORT (gap {x["gap"]:+.1f}%, vol {x["vols"][0]:,}/{x["vols"][1]:,}/{x["vols"][2]:,})')
            else:
                lines.append(f'{sym}: SKIP - {x}')
                day['skips'].append([sym, str(x)])
        if waiting:
            return
        day['decided'] = True
        self.bot.save()
        blocked = self.blocked()
        if go and blocked:
            lines.append(f'No order: {blocked}.')
            go = []
        self.say('ORDER SHORT 9:30 CHECK\n'+'\n'.join(lines), 'check-'+self.today())
        for sym, x in go:
            self.enter(sym, x, len(go))

    def blocked(self):
        if self.live.d.get('halted'):
            return 'STOP is on (send START)'
        if self.d['halted']:
            return f'{self.max_consec} stop-losses in a row; send START to allow trades again'
        if self.armed and not self.k.ready:
            return 'not logged in to Kotak'
        return ''

    # ---------- 3. orders ----------
    def send(self, r, side, qty, price, tag, kind='L', trigger='0', validity='IOC'):
        return self.k.send(r['symbol'], side, qty, price, tag, kind, trigger, validity, segment='nse_cm', product='MIS')

    def fill(self, r, side, qty, price, tag, dry=None):
        """Marketable IOC order. Returns (qty filled, average price). Dry run: filled at the touch price."""
        if not self.armed:
            return qty, (dry or price)
        try:
            number = self.send(r, side, qty, price, tag)
        except Exception:
            number = None
        if number == '':
            return 0, 0.
        o = self.live.settle(number, tag)
        if o is None:
            return None, 0.                                   # unknown: caller stops and warns
        q = int(f(o.get('fldQty')))
        if str(o.get('ordSt')).lower() == 'complete' and not q:
            q = qty
        return q, (f(o.get('avgPrc')) or price)

    def size(self, price, n):
        cap = getattr(self.live, 'cap', None)               # equal share of today's cash, at most the fund (owner's split)
        budget = (cap(self.equity()) if cap else self.equity())*self.lev/max(1, n)
        if self.armed:
            room = self.k.funds()*self.lev*.95                # Kotak's free cash also funds the NIFTY trades
            budget = min(budget, room) if room > 0 else 0
        return int(budget//price)

    def enter(self, sym, x, n):
        q = self.quote(x['key'])
        price_ref = q['bid'] or q['ltp'] or x['ref']
        qty = self.size(price_ref, n)
        if qty < 1:
            return self.skip(sym, f'not enough money (fund Rs {self.equity():.0f}, Kotak free Rs {self.k.funds() if self.armed else 0:.0f})')
        r = dict(tag='OS'+uuid.uuid4().hex[:14], day=self.today(), name=sym, symbol=x['symbol'], token=x['token'], key=x['key'],
                 gap=x['gap'], qty=qty, status='ENTERING', bought=0, cost=0., half=False, at=self.clock().isoformat(), orders=1)
        self.d['rows'].append(r)
        self.bot.save()
        limit = tick(price_ref*(1-.003))
        got, avg = self.fill(r, 'S', qty, limit, r['tag'], dry=price_ref)
        if got is None:
            r.update(status='CHECK')
            self.live.d['halted'] = True
            self.say(f'ORDER SHORT WARNING: cannot confirm the SHORT of {sym}. New entries stopped (NIFTY too). Check the Kotak Neo app now.')
            return self.bot.save()
        if not got:
            r.update(status='NOT_FILLED', reason=self.k.why if self.armed else '')
            self.say(f'ORDER SHORT: {sym} short not filled ({r["reason"] or "price moved"}).')
            return self.bot.save()
        r.update(status='OPEN', qty=got, fill=avg, stop=tick(avg*(1+self.stop_pct), up=True), half_at=tick(avg*(1-self.half_pct)))
        self.protect(r)
        self.bot.save()
        mode = '' if self.armed else 'DRY RUN (no order sent): '
        self.say(f'{mode}ORDER SHORT ENTERED\n{sym}: sold {got} at {avg:.2f} = Rs {got*avg:,.0f}\n'
                 f'SL {r["stop"]:.2f} (+{self.stop_pct*100:g}%) | book half at {r["half_at"]:.2f} | exit by {self.exit_at:%H:%M}'
                 + ('' if r.get('sl') or not self.armed else '\nWARNING: SL order NOT at Kotak; the bot is watching the stop itself.'))

    def skip(self, sym, why):
        self.day()['skips'].append([sym, why])
        self.say(f'ORDER SHORT: {sym} not taken - {why}.')
        self.bot.save()

    def protect(self, r):
        """Stop-loss BUY order resting at Kotak for everything still short."""
        r['sl'] = None
        if not self.armed:
            return
        r['sl_tag'] = 'OSL'+uuid.uuid4().hex[:13]
        self.bot.save()
        left = r['qty']-r['bought']
        try:
            r['sl'] = self.send(r, 'B', left, tick(r['stop']*1.01, up=True), r['sl_tag'], 'SL', f'{r["stop"]:.2f}', 'DAY') or None
        except Exception:
            try:
                o = self.live.find(tag=r['sl_tag'])
                r['sl'] = str(o['nOrdNo']) if o else None
            except Unknown:
                pass

    def drop_sl(self, r):
        """Cancel the resting SL; counts it if it filled first. False = cannot confirm yet."""
        if not (self.armed and r.get('sl')):
            r['sl'] = None
            return True
        number = r['sl']
        self.k.cancel(number)
        o = self.live.settle(number, None, 5)
        if o is None:
            return False
        self.count(r, number, o)
        r['sl'] = None
        return True

    def count(self, r, number, o):
        q = int(f(o.get('fldQty')))
        if str(o.get('ordSt')).lower() == 'complete' and not q:
            q = int(f(o.get('qty')))
        if q and number not in r.setdefault('counted', []):
            r['counted'].append(number)
            r['bought'] += q
            r['cost'] += q*f(o.get('avgPrc'))
        return q

    # ---------- 4. manage ----------
    def price(self, r):
        try:
            q = self.quote(r['key'])
            return q['ltp'], (q['ask'] or q['ltp'])
        except Exception:
            return 0., 0.

    def manage(self):
        rows = self.open_rows()
        if not rows:
            return
        t = self.clock()
        book = {}
        if self.armed:
            try:
                book = {str(o.get('nOrdNo')): o for o in self.k.orders()}
            except Unknown:
                return
        for r in rows:
            try:
                self.manage_row(r, t, book)
            except Exception as exc:
                print(f'Order short check failed: {type(exc).__name__}', flush=True)
        self.bot.save()

    def manage_row(self, r, t, book):
        if r['status'] != 'OPEN':
            return
        if r['day'] != self.today():
            r['status'] = 'CHECK'
            self.say(f'ORDER SHORT WARNING: {r["name"]} still open from {r["day"]}. Check the Kotak Neo app.')
            return
        sl = book.get(r.get('sl') or '')
        if sl and str(sl.get('ordSt')).lower() in ENDED:
            if self.count(r, r['sl'], sl):
                r['exiting'] = 'BE_STOP' if r['half'] else 'STOP'
            r['sl'] = None
        if r['bought'] >= r['qty']:
            return self.close(r)
        ltp, ask = self.price(r)
        if not r.get('exiting'):
            if t.time() >= self.exit_at:
                r['exiting'] = 'TIME_EXIT'
            elif self.live.d.get('halted'):
                r['exiting'] = 'MANUAL_STOP'
            elif ltp and ltp >= r['stop']:
                r['above'] = r.get('above', 0)+1
                if not (self.armed and r.get('sl')) or r['above'] >= 3:   # give the Kotak SL order a moment first
                    r['exiting'] = 'BE_STOP' if r['half'] else 'STOP'
            else:
                r['above'] = 0
            if not r.get('exiting') and not r['half'] and ltp and ltp <= r['half_at']:
                self.book_half(r, ask)
                return
        if r.get('exiting'):
            self.exit(r, ask)

    def book_half(self, r, ask):
        half = (r['qty']-r['bought'])//2
        if half < 1:
            r['half'] = True
            return
        if self.armed and not self.drop_sl(r):                     # never two buy orders at once
            return
        tag = 'OSH'+uuid.uuid4().hex[:13]
        if r['bought'] >= r['qty']:                                # the SL filled before we could cancel it
            r['exiting'] = 'STOP'
            return self.close(r)
        got, avg = self.fill(r, 'B', half, tick(ask*1.003, up=True), tag, dry=ask)
        if got:
            r['bought'] += got
            r['cost'] += got*avg
            r.setdefault('counted', []).append(tag)
            r['orders'] += 1
        r['half'] = True
        r['stop'] = tick(r['fill'], up=True)                       # stop on the rest moves to entry
        if r['bought'] < r['qty']:
            self.protect(r)
        self.say(f'ORDER SHORT: {r["name"]} half booked ({got} at {avg:.2f}). SL on the other {r["qty"]-r["bought"]} moved to entry {r["stop"]:.2f}.')

    def exit(self, r, ask):
        if not self.drop_sl(r):
            return
        left = r['qty']-r['bought']
        if left <= 0:
            return self.close(r)
        if self.armed:
            try:
                held = -self.k.net(r['symbol'], product='MIS')
            except Unknown:
                return
            if held <= 0:
                r['exiting'] = 'CLOSED_ELSEWHERE'
                return self.close(r)
            left = min(left, held)
        if not ask:
            return
        attempt = r['attempt'] = r.get('attempt', 0)+1
        got, avg = self.fill(r, 'B', left, tick(ask*(1+min(.003*attempt, .03)), up=True), 'OSX'+uuid.uuid4().hex[:13], dry=ask)
        if got is None:
            return
        if got:
            r['bought'] += got
            r['cost'] += got*avg
            r['orders'] += 1
        if r['bought'] >= r['qty']:
            self.close(r)
        elif attempt in (3, 10):
            self.say(f'ORDER SHORT WARNING: buying back {r["name"]} is not filling ({self.k.why if self.armed else ""}). Retrying; check the Kotak Neo app.')

    def close(self, r):
        status = r.get('exiting') or 'STOP'
        r.update(status=status, closed=self.clock().isoformat())
        if status == 'CLOSED_ELSEWHERE':
            self.say(f'ORDER SHORT: {r["name"]} was closed outside the bot; not counted.')
            return self.bot.save()
        back = r['cost']/r['bought'] if r['bought'] else r['fill']
        c = eq_costs(r['fill'], back, r['qty'], r['orders']+1, self.brokerage)
        r['gross_rs'] = round((r['fill']-back)*r['qty'], 2)
        r['net_rs'] = round(r['gross_rs']-sum(c.values()), 2)
        r['exit'] = round(back, 2)
        if status == 'STOP' and r['net_rs'] < 0:
            self.d['consec_stops'] = self.d.get('consec_stops', 0)+1
        else:
            self.d['consec_stops'] = 0
        mode = '' if self.armed else 'DRY RUN: '
        self.say(f'{mode}ORDER SHORT CLOSED ({status})\n{r["name"]} {r["qty"]} qty: sold {r["fill"]:.2f}, bought back avg {back:.2f}\n'
                 f'Net Rs {r["net_rs"]:+,.0f} after charges | Fund now Rs {self.equity():,.0f}')
        if self.d['consec_stops'] >= self.max_consec and not self.d['halted']:
            self.d['halted'] = True
            self.say(f'ORDER SHORT: {self.max_consec} stop-losses in a row. No new order-short trades until you send START.')
        self.bot.save()

    # ---------- 5. end of day ----------
    def summary(self):
        t = self.clock()
        if t.weekday() > 4 or t.time() < dt_time(15, 31) or self.d.get('summary') == self.today():
            return
        if self.open_rows() and t.time() < dt_time(15, 46):
            return
        day = self.d['days'].get(self.today())
        rows = [r for r in self.d['rows'] if r['day'] == self.today()]
        if not day or (not rows and not day.get('candidates')):
            self.d['summary'] = self.today()
            return
        self.d['summary'] = self.today()
        net = sum(r['net_rs'] for r in self.done_today())
        lines = [f'ORDER SHORT SUMMARY | {self.today()}'+('' if self.armed else ' | DRY RUN')]
        for r in rows:
            lines.append(f'{r["name"]}: {r["status"]}'+(f', {r["qty"]} qty {r["fill"]:.2f} -> {r["exit"]:.2f}, Rs {r["net_rs"]:+,.0f}' if 'exit' in r else ''))
        for s, why in day.get('skips', [])[:10]:
            lines.append(f'{s}: skipped - {why}')
        lines.append(f'Net today Rs {net:+,.0f} | Fund Rs {self.equity():,.0f} (bar Rs {self.fund:,.0f})')
        extra = self.equity()-self.fund
        if extra >= 1:
            lines.append(f'Above the bar: Rs {int(extra):,}. I will remind you to withdraw it next trading day at 3:31 pm.')
        left = [r['name'] for r in rows if r['status'] in ('ENTERING', 'OPEN', 'CHECK')]
        if left:
            lines.append('CHECK IN THE KOTAK NEO APP: '+', '.join(left))
        lines.append('Charges are estimates; your contract note is final.')
        self.say('\n'.join(lines), 'summary-'+self.today())
        self.bot.save()

    def withdrawal(self):
        t = self.clock()
        if t.weekday() > 4 or not dt_time(15, 31) <= t.time() < dt_time(15, 58):
            return
        told = self.d.setdefault('withdraw_told', [])
        due = {d: int(x) for d, x in self.ledger()[1].items() if x >= 1 and d not in told}
        if not due:
            return
        self.say(f'ORDER SHORT – WITHDRAW PROFIT: Rs {sum(due.values()):,}\n'+'\n'.join(f'{d}: Rs {x:,}' for d, x in sorted(due.items()))
                 + '\nKotak Neo app > Funds > Withdraw, before 4 pm. The bot already leaves this money out of its fund.', 'withdraw-'+self.today())
        told += due
        self.bot.save()

    # ---------- control ----------
    def start(self):
        self.d['halted'] = False
        self.d['consec_stops'] = 0

    def status_line(self):
        rows = self.open_rows()
        return (f'ORDER SHORT {"LIVE" if self.armed else "DRY RUN"} | {"PAUSED (2 SL in a row)" if self.d["halted"] else "active"} | '
                f'open: {", ".join(r["name"] for r in rows) or "none"} | today Rs {sum(r["net_rs"] for r in self.done_today()):+,.0f} | '
                f'fund Rs {self.equity():,.0f}')

    def step(self):
        for part in (self.load_candidates, self.decide, self.manage, self.summary, self.withdrawal):
            try:
                part()
            except Exception as exc:
                print(f'Order short {part.__name__} failed: {type(exc).__name__}', flush=True)
