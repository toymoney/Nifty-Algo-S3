#!/usr/bin/env python3
"""UC BUY on Kotak Neo: intraday long on the S1 'BUY X for UC' alert that comes before 09:28 (UC_LONG_CUTOFF).

Signal: S1 in toymoney/Uccircuit (GitHub Actions). When S1 sends an alert it commits its state file
morning_925_watchlist.json; this module reads that file from the GitHub API every few seconds between
09:17 and 09:30 (conditional requests, so it costs nothing against GitHub's limit). Only the S1 alert
(with the bid/ask filter) counts, and only the first one of the day, and only if its alert time is before 09:28.

Money: its own fund UC_LONG_FUND (Rs 1,00,000), same bar rule as NIFTY: losses lower it, profits first refill
it, anything above the bar is withdrawn (reminder at 3:31 pm the next trading day). Never more than Kotak's free cash.
On a day without a UC trade, NIFTY may use this fund after the cutoff (spare()).
Entry: limit IOC buy at most UC_LONG_MAX_ABOVE (1%) above the alert price:
  1. MIS with UC_LONG_LEVERAGE (3x) of the fund.
  2. If Kotak refuses that order: immediately again as CNC with the fund only (no margin).
  The stock is still sold the same day (intraday only), also when bought as CNC.
Exit: stop-loss order -3% resting at Kotak; +5% target watched by the bot every few seconds
(then the stop is cancelled and the stock sold); everything left is sold at UC_LONG_EXIT (15:10).
Only EQ-series stocks (BE / T2T cannot be sold the same day). STOP / START / STATUS work as for NIFTY.
Orders only when UC_LONG_LIVE=YES; anything else is a dry run with Telegram reports.
"""
from datetime import datetime, time as dt_time
import base64
import json
import uuid

import requests

from kotak_live import ENDED, Unknown, env, f, tick
from order_short import eq_costs as _short_costs
from s3_algo import IST

SOURCE = 'https://api.github.com/repos/toymoney/Uccircuit/contents/morning_925_watchlist.json'


def eq_costs(buy, sell, qty, orders, brokerage):
    """Approximate intraday equity charges for a long trade (buy first, sell later)."""
    return _short_costs(sell, buy, qty, orders, brokerage)


class UcLong:
    def __init__(self, bot, live, clock=None, http=None):
        self.bot, self.live, self.k = bot, live, live.k
        self.clock = clock or (lambda: datetime.now(IST))
        self.http = http or requests
        self.d = bot.state.setdefault('uc_long', {'rows': [], 'days': {}})
        self.armed = env('UC_LONG_LIVE') == 'YES'
        self.fund = float(env('UC_LONG_FUND', '100000'))
        self.lev = float(env('UC_LONG_LEVERAGE', '3'))
        self.target_pct = float(env('UC_LONG_TARGET', '0.05'))
        self.stop_pct = float(env('UC_LONG_STOP', '0.03'))
        self.max_above = float(env('UC_LONG_MAX_ABOVE', '0.01'))
        self.cash_use = float(env('UC_LONG_CASH_USE', '0.97'))        # leave a little for charges
        self.brokerage = float(env('UC_LONG_BROKERAGE', env('KOTAK_BROKERAGE', '0')))
        self.poll = float(env('UC_LONG_POLL_SECONDS', '3'))
        self.source = env('UC_LONG_SOURCE_URL', SOURCE)
        self.gh_token = env('UC_LONG_GITHUB_TOKEN')                   # optional, only raises GitHub's limit
        hh, mm = env('UC_LONG_EXIT', '15:10').split(':')
        self.exit_at = dt_time(int(hh), int(mm))
        hh, mm = env('UC_LONG_CUTOFF', '09:28').split(':')
        self.cutoff = dt_time(int(hh), int(mm))
        end = int(hh)*60+int(mm)+2                                  # keep looking 2 min past the cutoff (commit delay)
        self.watch_from, self.watch_until = dt_time(9, 16, 30), dt_time(end//60, end % 60)
        self.etag, self.last_poll = None, 0.

    # ---------- helpers ----------
    def say(self, text, key=None):
        self.bot.emit('uclong-'+(key or uuid.uuid4().hex[:12]), text)

    def today(self):
        return self.clock().date().isoformat()

    def day(self):
        return self.d['days'].setdefault(self.today(), {'taken': False, 'seen': []})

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

    def spare(self):
        """Rupees NIFTY may borrow today: the whole UC fund once the UC window is over without a UC trade."""
        t = self.clock()
        if t.time() <= self.watch_until:
            return 0.
        traded = [r for r in self.d['rows'] if r['day'] == self.today() and r['status'] not in ('NOT_FILLED',)]
        return 0. if traded else self.cap()

    def cap(self):
        """UC's part of today's cash: equal share of Kotak's morning cash, at most the UC fund."""
        f = getattr(self.live, 'cap', None)
        return f(max(0., self.equity())) if f else max(0., self.equity())

    def withdrawal(self):
        t = self.clock()
        if t.weekday() > 4 or not dt_time(15, 31) <= t.time() < dt_time(15, 58):
            return
        told = self.d.setdefault('withdraw_told', [])
        due = {d: int(x) for d, x in self.ledger()[1].items() if x >= 1 and d not in told}
        if not due:
            return
        self.say(f'UC BUY - WITHDRAW PROFIT: Rs {sum(due.values()):,} (above the Rs {self.fund:,.0f} bar)\n'
                 + '\n'.join(f'{d}: Rs {x:,}' for d, x in sorted(due.items()))
                 + '\nKotak Neo app > Funds > Withdraw, before 4 pm today.', 'withdraw-'+self.today())
        told += due
        self.bot.save()

    def blocked(self):
        if self.live.d.get('halted'):
            return 'STOP is on (send START)'
        if self.armed and not self.k.ready:
            return 'not logged in to Kotak'
        return ''

    # ---------- 1. the S1 alert ----------
    def fetch_state(self):
        """S1's state file from GitHub, or None if unchanged since the last look."""
        h = {'Accept': 'application/vnd.github+json', 'User-Agent': 'nifty-bot-uc-long', 'X-GitHub-Api-Version': '2022-11-28'}
        if self.etag:
            h['If-None-Match'] = self.etag                          # a 304 answer does not count against the limit
        if self.gh_token:
            h['Authorization'] = f'Bearer {self.gh_token}'
        r = self.http.get(self.source, headers=h, timeout=6)
        if r.status_code == 304:
            return None
        r.raise_for_status()
        self.etag = r.headers.get('ETag')
        body = r.json()
        return json.loads(base64.b64decode(body['content'])) if isinstance(body, dict) and 'content' in body else body

    def s1_alert(self, state):
        """First S1 alert of today before the cutoff: dict(symbol, price, time, key) or None."""
        if not state or state.get('date') != self.today():
            return None
        hits = []
        for s in state.get('stocks', []):
            if not s.get('alerted_today') or s.get('variant', 'S1') != 'S1':
                continue
            at = str(s.get('alert_time', ''))[11:19]
            if at and at < self.cutoff.strftime('%H:%M:%S'):
                hits.append(dict(symbol=s['symbol'], price=f(s.get('alert_price')), time=at, key=s.get('instrument_key')))
        return min(hits, key=lambda x: x['time']) if hits else None

    def watch(self):
        t = self.clock()
        day = self.day()
        if day['taken'] or t.weekday() > 4 or not self.watch_from <= t.time() <= self.watch_until:
            return
        if t.timestamp()-self.last_poll < self.poll:
            return
        self.last_poll = t.timestamp()
        try:
            a = self.s1_alert(self.fetch_state())
        except Exception as exc:
            day.setdefault('errors', []).append(type(exc).__name__)
            return
        if not a:
            return
        day['taken'] = True
        day['alert'] = a
        self.bot.save()
        why = self.blocked()
        if why:
            return self.skip(a['symbol'], why)
        if not a['price'] or a['price'] <= 0:
            return self.skip(a['symbol'], 'alert has no price')
        self.enter(a)

    # ---------- 2. entry ----------
    def scrip(self, sym):
        rows = self.k.c.search_scrip(exchange_segment='nse_cm', symbol=sym)
        if not isinstance(rows, list):
            raise Unknown('scrip search: '+self.k.reason(rows))
        for x in rows:
            if str(x.get('pTrdSymbol', '')).strip().upper() == f'{sym}-EQ':
                return {'token': str(x.get('pSymbol')).strip(), 'symbol': str(x['pTrdSymbol']).strip()}
        return None

    def quote(self, key):
        row = next(iter(self.bot.api.get('/v2/market-quote/quotes', {'instrument_key': key}).values()), {})
        depth = row.get('depth') or {}
        best = lambda side: f(((depth.get(side) or [{}])[0]).get('price'))   # noqa: E731
        return {'ltp': f(row.get('last_price')), 'bid': best('buy'), 'ask': best('sell')}

    def send(self, r, side, qty, price, tag, kind='L', trigger='0', validity='IOC', product=None):
        return self.k.send(r['symbol'], side, qty, price, tag, kind, trigger, validity, segment='nse_cm', product=product or r['product'])

    def buy_ioc(self, r, qty, limit, product, tag):
        """-> (qty filled, avg price, refused reason). qty None = cannot confirm."""
        if not self.armed:
            return qty, limit, ''
        try:
            number = self.send(r, 'B', qty, limit, tag, product=product)
        except Unknown:
            o = None
            try:
                o = self.live.find(tag=tag)
            except Unknown:
                pass
            if not o:
                return None, 0., ''
            number = str(o.get('nOrdNo'))
        if number == '':
            return 0, 0., self.k.why or 'refused'
        o = self.live.settle(number, tag)
        if o is None:
            return None, 0., ''
        if str(o.get('ordSt')).lower() == 'rejected':
            return 0, 0., str(o.get('rejRsn') or o.get('rejectionReason') or 'rejected')
        q = int(f(o.get('fldQty')))
        if str(o.get('ordSt')).lower() == 'complete' and not q:
            q = qty
        return q, (f(o.get('avgPrc')) or limit), ''

    def enter(self, a):
        sym = a['symbol']
        try:
            s = self.scrip(sym)
        except Exception as exc:
            return self.skip(sym, f'Kotak scrip lookup failed ({type(exc).__name__})')
        if not s:
            return self.skip(sym, 'not EQ series at Kotak (BE/T2T stocks cannot be sold the same day)')
        limit = tick(a['price']*(1+self.max_above))
        kotak = self.k.funds() if self.armed else float(env('UC_LONG_DRY_CASH', '1000000'))
        cash = min(self.cap(), kotak)                    # UC's share of today's cash (max the fund), never more than Kotak has free
        if cash <= 0:
            return self.skip(sym, f'no money (UC fund Rs {self.equity():,.0f}, Kotak free Rs {kotak:,.0f})')
        r = dict(tag='UL'+uuid.uuid4().hex[:14], day=self.today(), name=sym, symbol=s['symbol'], token=s['token'], key=a['key'],
                 alert_price=a['price'], alert_time=a['time'], limit=limit, status='ENTERING', sold=0, proceeds=0., orders=0,
                 at=self.clock().isoformat(), cash=round(cash, 2))
        self.d['rows'].append(r)
        self.bot.save()
        tries = [('MIS', int(cash*self.lev*self.cash_use//limit), f'{self.lev:g}x margin'),
                 ('CNC', int(cash*self.cash_use//limit), 'no margin')]
        refused = []
        for product, qty, label in tries:
            if qty < 1:
                refused.append(f'{product}: 1 share does not fit')
                continue
            r['orders'] += 1
            got, avg, why = self.buy_ioc(r, qty, limit, product, r['tag']+product[0])
            if got is None:
                r['status'] = 'CHECK'
                self.live.d['halted'] = True
                self.say(f'UC BUY WARNING: cannot confirm the {product} buy of {sym}. New entries stopped (NIFTY too). Check the Kotak Neo app now.')
                return self.bot.save()
            if got:
                r.update(status='OPEN', product=product, qty=got, fill=avg, wanted=qty, how=label,
                         target=tick(avg*(1+self.target_pct), up=True), stop=tick(avg*(1-self.stop_pct)))
                self.protect(r)
                self.bot.save()
                mode = '' if self.armed else 'DRY RUN (no order sent): '
                part = f' (of {qty} asked)' if got < qty else ''
                self.say(f'{mode}UC BUY {sym}: {got}{part} at {avg:.2f} = Rs {got*avg:,.0f} ({product}, {label})\n'
                         f'Target {r["target"]:.2f} (+{self.target_pct*100:g}%) | SL {r["stop"]:.2f} (-{self.stop_pct*100:g}%) | exit by {self.exit_at:%H:%M}'
                         + ('\nWARNING: SL order NOT at Kotak; the bot is watching the stop itself.' if self.armed and not r.get('sl') else ''))
                return
            refused.append(f'{product}: {why or "not filled (price above the 1% limit)"}')
            if not why:                       # not refused, just no seller at our price: CNC would not fill either
                break
        r.update(status='NOT_FILLED', reason='; '.join(refused))
        self.say(f'UC BUY: {sym} not bought (limit {limit:.2f}, alert {a["price"]:.2f}). {r["reason"]}.')
        self.bot.save()

    def skip(self, sym, why):
        self.day().setdefault('skips', []).append([sym, why])
        self.say(f'UC BUY: {sym} not taken - {why}.')
        self.bot.save()

    def protect(self, r):
        """Stop-loss SELL order resting at Kotak for everything still held."""
        r['sl'] = None
        if not self.armed:
            return
        r['sl_tag'] = 'ULS'+uuid.uuid4().hex[:13]
        self.bot.save()
        left = r['qty']-r['sold']
        try:
            r['sl'] = self.send(r, 'S', left, tick(r['stop']*.99), r['sl_tag'], 'SL', f'{r["stop"]:.2f}', 'DAY') or None
        except Exception:
            try:
                o = self.live.find(tag=r['sl_tag'])
                r['sl'] = str(o['nOrdNo']) if o else None
            except Unknown:
                pass

    def drop_sl(self, r):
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
            r['sold'] += q
            r['proceeds'] += q*f(o.get('avgPrc'))
        return q

    # ---------- 3. manage ----------
    def price(self, r):
        try:
            q = self.quote(r['key'])
            return q['ltp'], (q['bid'] or q['ltp'])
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
                print(f'UC long check failed: {type(exc).__name__}', flush=True)
        self.bot.save()

    def manage_row(self, r, t, book):
        if r['status'] != 'OPEN':
            return
        if r['day'] != self.today():
            r['status'] = 'CHECK'
            self.say(f'UC BUY WARNING: {r["name"]} still open from {r["day"]}. Check the Kotak Neo app.')
            return
        sl = book.get(r.get('sl') or '')
        if sl and str(sl.get('ordSt')).lower() in ENDED:
            if self.count(r, r['sl'], sl):
                r['exiting'] = 'STOP'
            r['sl'] = None
        if r['sold'] >= r['qty']:
            return self.close(r)
        ltp, bid = self.price(r)
        if not r.get('exiting'):
            if t.time() >= self.exit_at:
                r['exiting'] = 'TIME_EXIT'
            elif self.live.d.get('halted'):
                r['exiting'] = 'MANUAL_STOP'
            elif ltp and ltp >= r['target']:
                r['exiting'] = 'TARGET'
            elif ltp and ltp <= r['stop']:
                r['below'] = r.get('below', 0)+1
                if not (self.armed and r.get('sl')) or r['below'] >= 3:   # give the Kotak SL order a moment first
                    r['exiting'] = 'STOP'
            else:
                r['below'] = 0
        if r.get('exiting'):
            self.exit(r, bid)

    def exit(self, r, bid):
        if not self.drop_sl(r):
            return
        left = r['qty']-r['sold']
        if left <= 0:
            return self.close(r)
        if self.armed:
            try:
                held = self.k.net(r['symbol'], product=r['product'])
            except Unknown:
                return
            if held <= 0:
                r['exiting'] = 'CLOSED_ELSEWHERE'
                return self.close(r)
            left = min(left, held)
        if not bid:
            return
        attempt = r['attempt'] = r.get('attempt', 0)+1
        limit = tick(bid*(1-min(.003*attempt, .03)))
        tag = 'ULX'+uuid.uuid4().hex[:13]
        if not self.armed:
            got, avg = left, bid
        else:
            try:
                number = self.send(r, 'S', left, limit, tag)
            except Unknown:
                number = None
            o = self.live.settle(number, tag) if number else None
            got = int(f(o.get('fldQty'))) if o else 0
            avg = f(o.get('avgPrc')) if o else 0.
        if got:
            r['sold'] += got
            r['proceeds'] += got*avg
            r['orders'] += 1
        if r['sold'] >= r['qty']:
            self.close(r)
        elif attempt in (3, 10):
            self.say(f'UC BUY WARNING: selling {r["name"]} is not filling ({self.k.why if self.armed else ""}). Retrying; check the Kotak Neo app.')

    def close(self, r):
        status = r.get('exiting') or 'STOP'
        r.update(status=status, closed=self.clock().isoformat())
        if status == 'CLOSED_ELSEWHERE':
            self.say(f'UC BUY: {r["name"]} was closed outside the bot; not counted.')
            return self.bot.save()
        out = r['proceeds']/r['sold'] if r['sold'] else r['fill']
        c = eq_costs(r['fill'], out, r['qty'], r['orders']+1, self.brokerage)
        r['gross_rs'] = round((out-r['fill'])*r['qty'], 2)
        r['net_rs'] = round(r['gross_rs']-sum(c.values()), 2)
        r['exit'] = round(out, 2)
        mode = '' if self.armed else 'DRY RUN: '
        self.say(f'{mode}UC BUY CLOSED ({status}) {r["name"]}: {r["qty"]} bought {r["fill"]:.2f}, sold {out:.2f} '
                 f'({(out/r["fill"]-1)*100:+.1f}%)\nNet Rs {r["net_rs"]:+,.0f} after charges ({r["product"]}) | UC fund Rs {self.equity():,.0f} (bar Rs {self.fund:,.0f})')
        self.bot.save()

    # ---------- control ----------
    def start(self):
        pass

    def status_line(self):
        rows = self.open_rows()
        return (f'UC BUY {"LIVE" if self.armed else "DRY RUN"} | fund Rs {self.equity():,.0f} (bar Rs {self.fund:,.0f}, {self.lev:g}x) | '
                f'open: {", ".join(r["name"] for r in rows) or "none"} | today Rs {sum(r["net_rs"] for r in self.done_today()):+,.0f}'
                + (f' | lent to NIFTY today: Rs {self.spare():,.0f}' if self.spare() else ''))

    def step(self):
        for part in (self.watch, self.manage, self.withdrawal):
            try:
                part()
            except Exception as exc:
                print(f'UC long {part.__name__} failed: {type(exc).__name__}', flush=True)
