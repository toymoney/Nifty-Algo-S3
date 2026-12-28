"""Watches how the price moves right after each S3 buy alert. Measures only: it never sends an
order and never changes one. It runs in its own thread with its own connection, so a slow or
failed quote here cannot delay a real trade.

For every alert it answers: how far had the price moved at the first look, and would a wider
limit (1, 2, 3, 5%) or checking for longer (once, 10 s, 60 s) have got in, and how did it end?
"""
from collections import deque
from datetime import datetime, time as dt_time
import json
from pathlib import Path
import threading
import time

import requests

from s3_algo import IST, LOT, MAX_QUOTE_AGE, MIN_EDGE, SQUARE_OFF, STOP_PCT, charges, entries_open

LIMITS = (1, 2, 3, 5)                    # % above the alert price
WATCH = ((0, 'one look'), (10, '10 sec'), (60, '60 sec'))
MARKS = (5, 10, 30, 60, 300)             # seconds after the alert
REPORT = dt_time(15, 32)


class MoveTracker:
    def __init__(self, path, token, fetch=None, clock=None, mono=time.monotonic, sleep=time.sleep):
        self.path, self.token = Path(path), token
        self.fetch = fetch or self.quotes
        self.clock = clock or (lambda: datetime.now(IST))
        self.mono, self.sleep = mono, sleep
        self.new, self.messages = deque(), deque()   # the only things shared with the main thread
        self.items, self.thread, self.session = [], None, None

    # ---------- main thread ----------
    def watch(self, signals):
        """Hands the alerts over and returns at once."""
        t = self.clock()
        if t.time() >= SQUARE_OFF:
            return
        for side in ('CE', 'PE'):
            group = [z for z in signals if z['direction'] == 'UP' and z['side'] == side and entries_open(t, z['expiry'])]
            if not group:
                continue
            best = min(group, key=lambda x: abs(x['strike']-x['features_snapshot']['spot']))
            for z in group:
                self.new.append(dict(day=t.date().isoformat(), at=t.strftime('%H:%M:%S'), key=z['key'],
                    name=f'Nifty {z["strike"]:g} {z["side"]}', alert=float(z['features_snapshot']['market']['ask_price']),
                    target=float(z['target']), chosen=z is best, together=len(group), t0=self.mono(), looks=0,
                    first=None, moves={}, entries={}, lowest=None, told=False))
        if self.new and not (self.thread and self.thread.is_alive()):
            self.thread = threading.Thread(target=self.run, daemon=True, name='moves')
            self.thread.start()

    # ---------- own thread ----------
    def quotes(self, keys):
        self.session = self.session or requests.Session()
        r = self.session.get('https://api.upstox.com/v2/market-quote/quotes', params={'instrument_key': ','.join(keys)}, timeout=5,
                             headers={'Authorization': 'Bearer '+self.token, 'Accept': 'application/json'})
        if r.status_code == 429:
            self.sleep(10)
        r.raise_for_status()
        out = {}
        for v in r.json()['data'].values():
            best = lambda side: float((((v.get('depth') or {}).get(side) or [{}])[0]).get('price') or 0)
            try:
                age = time.time()-float(v['last_trade_time'])/1000
            except (KeyError, TypeError, ValueError):
                age = float('inf')
            out[v.get('instrument_token')] = (best('buy'), best('sell'), age)
        return out

    def run(self):
        while True:
            try:
                wait = self.once()
            except Exception as exc:
                print(f'Move tracker: {type(exc).__name__}', flush=True)
                wait = 2
            if wait is None:
                self.sleep(1)                        # idle: wait for the next alert
            else:
                self.sleep(wait)

    def once(self):
        while self.new:
            self.items.append(self.new.popleft())
        if not self.items:
            return None
        try:
            got = self.fetch(sorted({x['key'] for x in self.items}))
        except Exception:
            got = {}
        t = self.clock()
        for x in list(self.items):
            self.update(x, got.get(x['key']), self.mono()-x['t0'], t)
        youngest = min((self.mono()-x['t0'] for x in self.items), default=999)
        return 1 if youngest < 30 else 3 if youngest < 300 else 10

    def update(self, x, q, sec, t):
        over = t.time() >= SQUARE_OFF or t.date().isoformat() != x['day']
        bid, ask, age = q or (0, 0, float('inf'))
        if q:
            x['looks'] += 1
        if bid > 0 and ask > 0:
            pct = round((ask/x['alert']-1)*100, 2)
            if x['first'] is None:
                x['first'] = dict(sec=round(sec, 1), ask=ask, pct=pct)
            for m in MARKS:
                if sec >= m and m not in x['moves'] and sec < m*1.5+3:
                    x['moves'][m] = pct
            for e in x['entries'].values():
                if 'exit' not in e:
                    if bid >= x['target']:
                        e.update(exit=x['target'], how='TARGET')
                    elif bid <= e['price']*(1-STOP_PCT):
                        e.update(exit=bid, how='STOP')
                    elif over:
                        e.update(exit=bid, how='3:29')
            if sec <= WATCH[-1][0] and not over:
                x['lowest'] = pct if x['lowest'] is None else min(x['lowest'], pct)
                for limit in LIMITS:
                    if (limit not in x['entries'] and age <= MAX_QUOTE_AGE and ask <= x['alert']*(1+limit/100)
                            and x['target']/ask-1 >= MIN_EDGE):
                        x['entries'][limit] = dict(price=ask, sec=round(sec, 1), look=x['looks'])
        if not x['told'] and (sec > WATCH[-1][0] or over):
            x['told'] = True
            if x['chosen']:
                self.messages.append(self.text(x))
        if over or (sec > 300 and all('exit' in e for e in x['entries'].values())):
            self.items.remove(x)
            row = {k: v for k, v in x.items() if k not in ('t0', 'told')}
            with self.path.open('a') as f:
                f.write(json.dumps(row)+'\n')

    def text(self, x):
        head = f'S3 MOVE CHECK | {x["name"]} | {x["at"]}'+(f' | {x["together"]} alerts together' if x['together'] > 1 else '')
        if not x['first']:
            return head+'\nNo live price in the first minute.'
        a = x['first']
        lines = [head, f'Alert price {x["alert"]:.2f}', f'First look after {a["sec"]:.1f} sec: {a["ask"]:.2f} ({a["pct"]:+.1f}%)']
        later = ' | '.join(f'{m}s {x["moves"][m]:+.1f}%' for m in MARKS if m in x['moves'])
        if later:
            lines.append(later)
        for limit in LIMITS:
            e = x['entries'].get(limit)
            lines.append(f'{limit}% limit: '+(f'in at {e["price"]:.2f}, look {e["look"]} ({e["sec"]:.0f} sec)' if e else 'not possible in 60 sec'))
        return '\n'.join(lines)

    # ---------- evening report (main thread) ----------
    def rows(self):
        out = []
        if self.path.exists():
            for line in self.path.read_text().splitlines():
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
        return [x for x in out if x['chosen']]       # one per burst, like the real trades

    @staticmethod
    def table(rows):
        lines = []
        for limit in LIMITS:
            for seconds, label in WATCH:
                es = [x['entries'].get(str(limit)) for x in rows]
                es = [e for e in es if e and 'exit' in e and (e['look'] == 1 if not seconds else e['sec'] <= seconds)]
                net = [((e['exit']-e['price'])*LOT-charges(e['price'], e['exit'], brokerage=0))/(e['price']*LOT)*100 for e in es]
                n = lambda how: sum(e['how'] == how for e in es)
                lines.append(f'{limit}%, {label}: {len(es)} in'+(f', {n("TARGET")} target, {n("STOP")} SL, avg {sum(net)/len(net):+.1f}%' if es else ''))
        return lines

    def report(self, day):
        rows = self.rows()
        today = [x for x in rows if x['day'] == day]
        if not today:
            return None
        first = [x['first']['pct'] for x in today if x['first']]
        lines = [f'S3 ENTRY TEST | {day}', f'{len(today)} alerts (nearest ATM of each group). Simulated entries, after charges.']
        if first:
            lines.append(f'Move at first look: average {sum(first)/len(first):+.1f}%, already above 2%: {sum(p > 2 for p in first)} of {len(first)}')
        lines += ['\nTODAY (limit, how long to keep checking)', *self.table(today)]
        days = len({x['day'] for x in rows})
        if days > 1:
            lines += [f'\nALL {days} DAYS, {len(rows)} alerts', *self.table(rows)]
        lines.append('\nReal trades still use: 2%, one look. A few days are needed before changing it.')
        return '\n'.join(lines)


if __name__ == '__main__':                           # checks the real quote feed: sends and stores nothing
    from details_check import load
    token = load()['UPSTOX_ACCESS_TOKEN']
    rows = requests.get('https://api.upstox.com/v2/option/contract', params={'instrument_key': 'NSE_INDEX|Nifty 50'}, timeout=25,
                        headers={'Authorization': 'Bearer '+token, 'Accept': 'application/json'}).json()['data']
    expiry = min(c['expiry'] for c in rows if c['expiry'] >= datetime.now(IST).date().isoformat())
    keys = [c['instrument_key'] for c in rows if c['expiry'] == expiry][:4]
    got = MoveTracker('/dev/null', token).quotes(keys)
    print('Quote feed OK' if set(got) == set(keys) else 'Quote feed PROBLEM', len(got), 'of', len(keys), list(got.values())[:2])
