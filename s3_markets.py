#!/usr/bin/env python3
"""S3 on SENSEX, BANKNIFTY and all F&O stocks. PAPER ONLY - this file has no order code.

Every S3 buy alert is taken with exactly 1 lot at live prices, with slippage and charges.
It works out how much money you would have needed to take every alert, and sends one
Telegram summary after the close. Runs free on GitHub Actions.
"""
import argparse
from collections import deque
from datetime import datetime, time as dt_time, timedelta
import gzip
import json
import os
from pathlib import Path
import subprocess
import time

import requests

from nifty_options_bot import API, FAIR_GAP, IST, bs, liquid, num, peer_iv
from s3_algo import EXPIRY_LAST_ENTRY, MAX_SLIP, MIN_EDGE, SQUARE_OFF, STOP_PCT, costs, entries_open, must_exit

SLIPPAGE = float(os.getenv('PAPER_SLIPPAGE_PCT', '0.5'))/100      # added to every buy and every sell
BROKERAGE = float(os.getenv('PAPER_BROKERAGE', '20'))             # rupees per order
ALERTS = os.getenv('PAPER_ALERTS', 'false') == 'true'             # message on every trade, not only the summary
INDEXES = {'SENSEX': 'BSE_INDEX|SENSEX', 'BANKNIFTY': 'NSE_INDEX|Nifty Bank'}
FILES = {'NSE': 'https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz',
         'BSE': 'https://assets.upstox.com/market-quote/instruments/exchange/BSE.json.gz'}
ORDER = ('SENSEX', 'BANKNIFTY', 'STOCKS')
INDEX_EVERY, STOCK_GAP, QUOTE_EVERY = 30, 1.2, 10                 # seconds
CHAIN_LIMIT = 1500                                                # per 30 minutes; Upstox allows 2,000


def s3_signals(chain, expiry, t):
    """The same S3 rules as Bot.valuation_strategy, with 5 strikes each side of ATM for any
    strike spacing. Returns below-value (buy) candidates only. tests/ proves both give the same result."""
    if not chain or not dt_time(9, 20) <= t.time() <= dt_time(15, 0):
        return []
    end = datetime.fromisoformat(expiry).replace(hour=15, minute=30, tzinfo=IST)
    left = (end-t).total_seconds()
    if left < 1800:
        return []
    years = left/(365*86400)
    spot = chain[0]['spot']
    strikes = sorted({c['strike'] for c in chain})
    if spot <= 0 or len(strikes) < 3:
        return []
    mid = min(range(len(strikes)), key=lambda i: (abs(strikes[i]-spot), -strikes[i]))
    near = set(strikes[max(0, mid-5):mid+6])
    band = [c for c in chain if c['strike'] in near]
    out = []
    for c in band:
        if not liquid(c):
            continue
        vol = peer_iv(c, band)
        if vol is None:
            continue
        fair = bs(spot, c['strike'], years, vol, c['side'], float(os.getenv('RISK_FREE_RATE', '.06')), float(os.getenv('DIVIDEND_YIELD', '.012')))
        ltp, ask = num(c['market'].get('ltp')), num(c['market']['ask_price'])
        if fair >= 10 and (fair-ltp)/fair >= FAIR_GAP and (fair-ask)/fair >= FAIR_GAP:
            out.append({**c, 'target': round(fair, 2)})
    return out


def exchange_rate(market, day):
    if market != 'SENSEX':
        return .0003553
    return .000325 if day <= '2026-12-31' else .000355            # BSE charge rises on 1 Jan 2027


class Markets:
    def __init__(self, api, directory, clock=None, sleep=time.sleep, universe=None):
        self.api, self.sleep = api, sleep
        self.clock = clock or (lambda: datetime.now(IST))
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir/'markets_state.json'
        self.s = json.loads(self.path.read_text()) if self.path.exists() else {
            'open': [], 'closed': [], 'missed': [], 'money': {}, 'history': [], 'sent': '', 'started': self.clock().date().isoformat()}
        self.universe = universe
        self.calls, self.next_stock = deque(), 0
        self.last = {}
        self.scanned, self.errors, self.day = set(), 0, None

    # ---------- instruments ----------
    def load(self):
        """Nearest expiry and lot size of every underlying, from the public Upstox files."""
        today = self.clock().date()
        found = {}
        for url in FILES.values():
            r = requests.get(url, timeout=90)
            r.raise_for_status()
            rows = json.loads(gzip.decompress(r.content) if r.content[:2] == b'\x1f\x8b' else r.content)
            for x in rows:
                if x.get('segment') not in ('NSE_FO', 'BSE_FO') or x.get('instrument_type') not in ('CE', 'PE'):
                    continue
                key = x.get('underlying_key') or ''
                market = next((m for m, k in INDEXES.items() if k == key), None)
                if not market and x['segment'] == 'NSE_FO' and x.get('underlying_type') == 'EQUITY' and 'NSETEST' not in str(x.get('underlying_symbol')):
                    market = 'STOCKS'
                if not market:
                    continue
                d = datetime.fromtimestamp(x['expiry']/1000, IST).date()
                if d < today:
                    continue
                u = found.setdefault(key, dict(market=market, name=str(x.get('underlying_symbol')), key=key, expiry='9999', lots={}))
                if d.isoformat() < u['expiry']:
                    u.update(expiry=d.isoformat(), lots={})
                if d.isoformat() == u['expiry']:
                    u['lots'][x['instrument_key']] = int(x['lot_size'])
        if not found:
            raise RuntimeError('Upstox instrument file had no usable options')
        self.universe = sorted(found.values(), key=lambda u: u['name'])

    # ---------- prices ----------
    def quotes(self, keys):
        out = {}
        for i in range(0, len(keys), 200):
            for row in self.api.get('/v2/market-quote/quotes', {'instrument_key': ','.join(keys[i:i+200])}).values():
                depth = row.get('depth') or {}
                best = lambda side: num(((depth.get(side) or [{}])[0]).get('price'))
                out[row.get('instrument_token')] = (best('buy'), best('sell'))
        return out

    def chain(self, u):
        now = time.monotonic()
        while self.calls and now-self.calls[0] > 1800:
            self.calls.popleft()
        if len(self.calls) >= CHAIN_LIMIT:
            return None
        self.calls.append(now)
        rows = self.api.get('/v2/option/chain', {'instrument_key': u['key'], 'expiry_date': u['expiry']})
        out = []
        for row in rows:
            for part, side in (('call_options', 'CE'), ('put_options', 'PE')):
                o = row.get(part) or {}
                if o.get('instrument_key'):
                    out.append(dict(key=o['instrument_key'], strike=num(row['strike_price']), side=side, expiry=row['expiry'],
                                    market=o.get('market_data') or {}, greeks=o.get('option_greeks') or {}, spot=num(row['underlying_spot_price'])))
        return out

    def fresh(self, key, t):
        bars = [b for b in self.api.candles(key, t) if datetime.fromisoformat(b[0])+timedelta(minutes=1) <= t]
        return bool(bars and (t-datetime.fromisoformat(bars[-1][0])).total_seconds() <= 180)

    # ---------- money ----------
    def money(self, market):
        return self.s['money'].setdefault(market, {'net': 0., 'need': 0., 'need_today': 0.})

    def track(self, market):
        """Smallest starting amount that would have covered every alert so far, 1 lot each.
        Profit is added to the pot and losses are taken out as trades close."""
        m = self.money(market)
        tied = sum(r['cost'] for r in self.s['open'] if r['market'] == market)
        m['need'] = max(m['need'], tied-m['net'])
        m['need_today'] = max(m['need_today'], tied)

    # ---------- trades ----------
    def scan(self, u):
        t = self.clock()
        if not entries_open(t, u['expiry']):
            return
        chain = self.chain(u)
        if chain is None:
            return
        self.scanned.add(u['key'])
        day = t.date().isoformat()
        seen = {r['key'] for part in ('open', 'closed', 'missed') for r in self.s[part] if r['day'] == day}
        new = [c for c in s3_signals(chain, u['expiry'], t) if c['key'] not in seen and self.fresh(c['key'], t)]
        if not new:
            return
        self.sleep(2)                                              # order delay, as in the NIFTY algo
        q = self.quotes([c['key'] for c in new])
        for c in new:
            bid, ask = q.get(c['key'], (0, 0))
            signal = num(c['market']['ask_price'])
            r = dict(day=day, expiry=u['expiry'], market=u['market'], key=c['key'], name=f'{u["name"]} {c["strike"]:g} {c["side"]}', signal=signal, target=c['target'])
            lot = u['lots'].get(c['key'], 0)
            limit = min(signal*(1+MAX_SLIP), c['target']/(1+MIN_EDGE))
            if not lot or bid <= 0 or ask <= 0 or ask > limit:
                r['why'] = 'price moved' if ask > limit else 'no live price' if lot else 'lot size unknown'
                self.s['missed'].append(r)
                continue
            fill = round(ask*(1+SLIPPAGE), 2)
            r.update(lot=lot, ask=ask, fill=fill, stop=round(fill*(1-STOP_PCT), 2), cost=round(fill*lot, 2), opened=t.isoformat())
            self.s['open'].append(r)
            self.track(u['market'])
            if ALERTS:
                self.send(f'PAPER BUY {r["name"]} at {fill:.2f}, 1 lot = Rs {r["cost"]:.0f}\nTarget {r["target"]:.2f} | SL {r["stop"]:.2f}')
        self.save()

    def manage(self):
        t = self.clock()
        day = t.date().isoformat()
        for r in [r for r in self.s['open'] if r['day'] != day]:
            self.s['open'].remove(r)                               # never invent an exit
            self.s['missed'].append({**r, 'why': 'bot was not running at the close; not counted'})
        if not self.s['open']:
            return
        q = self.quotes([r['key'] for r in self.s['open']])
        for r in list(self.s['open']):
            bid, _ = q.get(r['key'], (0, 0))
            if bid <= 0:
                continue
            r['bid'] = bid
            if bid >= r['target']:
                self.close(r, 'TARGET', r['target'], t)
            elif bid <= r['stop']:
                self.close(r, 'STOP', bid, t)
            elif must_exit(t, r.get('expiry')):
                self.close(r, 'TIME', bid, t)
        self.save()

    def close(self, r, status, price, t):
        exit_price = round(price*(1-SLIPPAGE), 2)
        c = costs(r['fill'], exit_price, r['lot'], BROKERAGE, exchange_rate(r['market'], r['day']))
        gross = (price-r['ask'])*r['lot']
        slip = (r['fill']-r['ask']+price-exit_price)*r['lot']
        r.update(status=status, exit=exit_price, closed=t.isoformat(), gross=round(gross, 2), slip=round(slip, 2),
                 costs={k: round(v, 2) for k, v in c.items()}, net=round(gross-slip-sum(c.values()), 2))
        self.s['open'].remove(r)
        self.s['closed'].append(r)
        self.money(r['market'])['net'] += r['net']
        self.track(r['market'])
        if ALERTS:
            self.send(f'PAPER {status} {r["name"]} {r["fill"]:.2f} -> {exit_price:.2f}, net Rs {r["net"]:+.0f}')

    # ---------- summary ----------
    def summary(self):
        day = self.clock().date().isoformat()
        lines = [f'S3 PAPER SUMMARY | {day}', '1 lot per alert. Slippage and all charges included.']
        for m in ORDER:
            done = [r for r in self.s['closed'] if r['day'] == day and r['market'] == m]
            missed = [r for r in self.s['missed'] if r['day'] == day and r['market'] == m]
            stuck = [r for r in self.s['open'] if r['market'] == m]
            money, n = self.money(m), lambda s: sum(r['status'] == s for r in done)
            total = lambda k: sum(r['costs'][k] for r in done)
            lines.append(f'\n{m}: {len(done)+len(stuck)} trades, {len(missed)} missed')
            if done:
                lines += [f'Target {n("TARGET")} | SL {n("STOP")} | time exit {n("TIME")}',
                          f'Before costs Rs {sum(r["gross"] for r in done):+.0f} | slippage {sum(r["slip"] for r in done):.0f} | brokerage {total("brokerage"):.0f} | '
                          f'STT {total("stt"):.0f} | GST {total("gst"):.0f} | other {total("exchange")+total("sebi")+total("stamp"):.0f}',
                          f'Net today Rs {sum(r["net"] for r in done):+.0f}',
                          f'Money needed today for all alerts: Rs {money["need_today"]:.0f} (biggest lot Rs {max(r["cost"] for r in done):.0f})']
                if m == 'STOCKS':
                    best = sorted(done, key=lambda r: r['net'])
                    lines.append('Best: '+', '.join(f'{r["name"]} {r["net"]:+.0f}' for r in best[::-1][:3]))
                    lines.append('Worst: '+', '.join(f'{r["name"]} {r["net"]:+.0f}' for r in best[:3]))
            if stuck:
                lines.append(f'{len(stuck)} could not be closed (no buyer at 3:29) and are not counted')
            if money['need']:
                lines.append(f'Since {self.s["started"]}: money needed Rs {money["need"]:.0f}, now Rs {money["need"]+money["net"]:.0f} (net Rs {money["net"]:+.0f})')
        stocks = sum(u['market'] == 'STOCKS' for u in self.universe or [])
        covered = sum(u['market'] == 'STOCKS' and u['key'] in self.scanned for u in self.universe or [])
        lines.append(f'\nStocks scanned: {covered} of {stocks}.'+(f' Data errors: {self.errors}.' if self.errors else ''))
        return '\n'.join(lines)

    def send(self, text):
        token, chat = os.getenv('TELEGRAM_BOT_TOKEN', ''), os.getenv('TELEGRAM_CHAT_ID', '')
        for i in range(0, len(text), 3900):
            for attempt in range(3):
                try:
                    r = requests.post(f'https://api.telegram.org/bot{token}/sendMessage', json={'chat_id': chat, 'text': text[i:i+3900]}, timeout=20)
                    if r.ok:
                        break
                except requests.RequestException:
                    pass                                           # never print: the URL holds the bot token
                self.sleep(2**attempt)
            else:
                print('Telegram message not delivered', flush=True)
                return False
        return True

    def finish_day(self):
        day = self.clock().date().isoformat()
        if self.s['sent'] == day or not self.s.get('traded_on') == day:
            return
        if self.send(self.summary()):
            self.s['sent'] = day
        for m in ORDER:
            done = [r for r in self.s['closed'] if r['day'] == day and r['market'] == m]
            self.s['history'].append(dict(day=day, market=m, trades=len(done), net=round(sum(r['net'] for r in done), 2), need=self.money(m)['need_today']))
            self.money(m)['need_today'] = 0.
        (self.dir/f'{day}.json').write_text(json.dumps({k: [r for r in self.s[k] if r['day'] == day] for k in ('closed', 'missed', 'open')}, indent=1))
        # The day's file keeps the detail, so the running state stays small.
        self.s['closed'], self.s['missed'], self.s['open'] = [], [], []
        self.save()

    # ---------- loop ----------
    def save(self):
        temp = self.path.with_suffix('.tmp')
        temp.write_text(json.dumps(self.s, indent=1))
        temp.replace(self.path)

    def push(self, force=False):
        if os.getenv('GIT_STATE') != 'true' or (not force and time.monotonic()-self.last.get('push', 0) < 300):
            return
        self.last['push'] = time.monotonic()
        git = lambda *a: subprocess.run(['git', '-C', str(self.dir), *a], capture_output=True, text=True)
        git('add', '-A')
        if git('status', '--porcelain').stdout.strip():
            git('commit', '-m', 'Save paper state [skip ci]')
        if git('push', 'origin', 'HEAD:markets-state').returncode:
            print('State push failed; will retry', flush=True)

    def due(self, name, seconds):
        now = time.monotonic()
        if now-self.last.get(name, -1e9) < seconds:
            return False
        self.last[name] = now
        return True

    def guard(self, fn, *a):
        try:
            fn(*a)
        except Exception as exc:                                   # one bad symbol must not stop the rest
            self.errors += 1
            if self.errors <= 20:
                print(f'{self.clock():%H:%M} {fn.__name__} failed: {type(exc).__name__}', flush=True)

    def step(self):
        """One short piece of work, so open trades are never left waiting for a long scan."""
        t = self.clock()
        if self.due('quotes', QUOTE_EVERY) or (t.time() >= SQUARE_OFF and self.s['open'] and self.due('exit', 3)):
            self.guard(self.manage)
        if dt_time(9, 20) <= t.time() <= dt_time(15, 0):
            for u in self.universe:
                if u['market'] in INDEXES and self.due(u['key'], INDEX_EVERY):
                    self.guard(self.scan, u)
            stocks = [u for u in self.universe if u['market'] == 'STOCKS']
            if stocks and self.due('stock', STOCK_GAP):
                self.guard(self.scan, stocks[self.next_stock % len(stocks)])
                self.next_stock += 1

    def market_open_today(self, t):
        key = INDEXES['BANKNIFTY']
        return any(datetime.fromisoformat(b[0]).date() == t.date() for b in self.api.candles(key, t))

    def run(self, until):
        while self.clock().time() < dt_time(9, 18):
            self.sleep(20)
        self.load()
        day = self.clock().date().isoformat()
        while self.clock().time() < until:
            if self.s.get('traded_on') != day:
                try:
                    if self.market_open_today(self.clock()):
                        self.s['traded_on'] = day
                    elif self.clock().time() > dt_time(10, 0):
                        print('No market today', flush=True)
                        return
                except Exception as exc:
                    print(f'Market check failed: {type(exc).__name__}', flush=True)
                if self.s.get('traded_on') != day:
                    self.sleep(60)
                    continue
            self.step()
            t = self.clock().time()
            if t >= dt_time(15, 31) and (not self.s['open'] or t >= dt_time(15, 34)):
                self.finish_day()
                return
            self.guard(self.push)
            self.sleep(.3)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--until', default='15:40')
    ap.add_argument('--test', action='store_true', help='check data and Telegram, then stop')
    a = ap.parse_args()
    m = Markets(API(), os.getenv('STATE_DIR', 'state_markets'))
    if a.test:
        m.load()
        count = lambda k: sum(u['market'] == k for u in m.universe)
        text = ', '.join(f'{k} {count(k)}' for k in ORDER)
        for u in m.universe:
            if u['market'] in INDEXES:
                text += f'\n{u["name"]}: expiry {u["expiry"]}, lot {max(u["lots"].values())}, {len(m.chain(u))} options in chain'
        print(text)
        m.send('S3 paper bot test OK\nFound: '+text)
        return
    try:
        m.run(datetime.strptime(a.until, '%H:%M').time())
    finally:
        m.save()
        m.push(force=True)


if __name__ == '__main__':
    main()
