"""S3 ALGO - fully automatic PAPER execution of S3 buy signals. No broker orders.

Why it exists: S3 looks great on paper, but the option-chain snapshot it uses has no
timestamp, so nobody knows whether its prices could really be bought. This module
re-quotes the contract after every signal, "fills" only at a live ask, and exits on live bids.
"""
from datetime import datetime, time as dt_time, timedelta
import hashlib
import math
import os
import statistics
import time
from zoneinfo import ZoneInfo

IST = ZoneInfo('Asia/Kolkata')
LOT = int(os.getenv('NIFTY_LOT', '65'))
STOP_PCT = float(os.getenv('S3A_STOP_PCT', '0.10'))
MAX_SLIP = float(os.getenv('S3A_MAX_SLIP', '0.02'))      # limit = signal ask + 2%
MIN_EDGE = float(os.getenv('S3A_MIN_EDGE', '0.10'))      # target must still be 10% above fill
ORDER_DELAY = float(os.getenv('S3A_ORDER_DELAY', '2'))   # simulated order latency, seconds
MAX_QUOTE_AGE = float(os.getenv('S3A_MAX_QUOTE_AGE', '5'))
MAX_LOSSES = int(os.getenv('S3A_MAX_LOSSES', '2'))       # per day
POLL = float(os.getenv('S3A_POLL', '3'))
SQUARE_OFF = dt_time(15, 29)
EXPIRY_LAST_ENTRY = dt_time(14, 0)                       # expiry day: no alert or new trade from here on
EXPIRY_SQUARE_OFF = dt_time(14, 44)                      # expiry day: start selling here, to be out by 2:45

NEED_FILLS, NEED_DAYS = 30, 10


def costs(buy, sell, qty, brokerage=20., exchange_rate=.0003553):
    """Approximate charges in rupees for one buy and one sell order. Check against a contract note."""
    b, s = buy*qty, sell*qty
    c = dict(brokerage=2*brokerage, stt=.0015*s, exchange=exchange_rate*(b+s), stamp=.00003*b, sebi=.000001*(b+s))
    c['gst'] = .18*(c['brokerage']+c['exchange']+c['sebi'])
    return c


def entries_open(t, expiry):
    return t.date().isoformat() != expiry or t.time() < EXPIRY_LAST_ENTRY


def must_exit(t, expiry):
    return t.time() >= (EXPIRY_SQUARE_OFF if t.date().isoformat() == expiry else SQUARE_OFF)


def charges(buy, sell, lot=LOT, brokerage=20.):
    """Approximate rupee charges for one lot: 2 x Rs20 brokerage, 0.15% STT on sell,
    exchange fee, stamp duty and GST. Check against your own contract note."""
    return sum(costs(buy, sell, lot, brokerage).values())


class S3Algo:
    def __init__(self, bot, clock=None, sleep=time.sleep):
        self.bot, self.sleep = bot, sleep
        self.clock = clock or (lambda: datetime.now(IST))
        self.rows = bot.state.setdefault('s3_algo', [])

    # ---------- live quote ----------
    def quote(self, key):
        data = self.bot.api.get('/v2/market-quote/quotes', {'instrument_key': key})
        row = next((v for v in data.values() if v.get('instrument_token') == key), None)
        if not row:
            return None
        def best(side):
            levels = (row.get('depth') or {}).get(side) or []
            return float(levels[0].get('price') or 0) if levels else 0.
        try:
            age = self.clock().timestamp()-float(row['last_trade_time'])/1000
        except (KeyError, TypeError, ValueError):
            age = math.inf
        return {'bid': best('buy'), 'ask': best('sell'), 'age': age}

    def open_row(self):
        return next((r for r in self.rows if r['status'] == 'OPEN'), None)

    # ---------- entry ----------
    def on_signals(self, signals):
        """signals = S3 trades created on this tick. Take ONE: the below-value option nearest ATM."""
        buys = [z for z in signals if z['direction'] == 'UP']
        if not buys:
            return
        t = self.clock()
        today = [r for r in self.rows if r['day'] == t.date().isoformat()]
        if (self.open_row() or not entries_open(t, buys[0]['expiry']) or
                sum(r.get('net_pct', 0) < 0 for r in today) >= MAX_LOSSES):
            return
        z = min(buys, key=lambda x: abs(x['strike']-x['features_snapshot']['spot']))
        signal_ask = float(z['features_snapshot']['market']['ask_price'])
        limit = signal_ask*(1+MAX_SLIP)
        row = dict(id=hashlib.sha256(('S3A'+z['id']).encode()).hexdigest()[:12], day=z['day'], key=z['key'], expiry=z['expiry'],
                   strike=z['strike'], side=z['side'], signal_at=z['entered'], signal_ask=signal_ask,
                   target=z['target'], status='MISSED')
        first = self.quote(z['key'])
        self.sleep(ORDER_DELAY)
        q = self.quote(z['key'])
        row.update(first_quote=self.clean(first), fill_quote=self.clean(q),
                   delay_s=round((self.clock()-datetime.fromisoformat(z['entered'])).total_seconds(), 1))
        if not q or q['ask'] <= 0 or q['bid'] <= 0:
            row['reason'] = 'no live bid/ask'
        elif q['age'] > MAX_QUOTE_AGE:
            row['reason'] = 'live quote too old'
        elif q['ask'] > limit:
            row['reason'] = 'price already moved'
        elif z['target']/q['ask']-1 < MIN_EDGE:
            row['reason'] = 'not enough room to target'
        else:
            row.update(status='OPEN', fill=q['ask'], stop=round(q['ask']*(1-STOP_PCT), 2),
                       opened=self.clock().isoformat(), low=q['bid'], high=q['bid'], last_bid=q['bid'])
            self.bot.emit('s3a-in-'+row['id'], f'S3 ALGO (paper) BUY\nNifty {row["strike"]:g} {row["side"]} '
                f'filled {row["fill"]:.2f}\nTarget {row["target"]:.2f} | SL {row["stop"]:.2f}')
        self.rows.append(row)
        self.bot.save()

    @staticmethod
    def clean(q):
        if not q:
            return None
        return {**q, 'age': round(q['age'], 2) if math.isfinite(q['age']) else None}

    # ---------- exit ----------
    def manage(self):
        r = self.open_row()
        if not r:
            return
        t = self.clock()
        if r['day'] != t.date().isoformat():
            # Runner died before square-off: never invent an exit.
            r.update(status='UNVERIFIED', reason='bot was not running at square-off')
            self.bot.emit('s3a-out-'+r['id'], f'S3 ALGO: {r["strike"]:g} {r["side"]} exit unverified; excluded from results.')
            self.bot.save()
            return
        q = self.quote(r['key'])
        if not q or q['bid'] <= 0:
            return
        bid = q['bid']
        r.update(last_bid=bid, low=min(r['low'], bid), high=max(r['high'], bid))
        if bid >= r['target']:
            self.close(r, 'TARGET', r['target'], t)     # resting limit order
        elif bid <= r['stop']:
            self.close(r, 'STOP', bid, t)               # real bid, so gaps hurt
        elif must_exit(t, r.get('expiry')):
            self.close(r, 'SQUARE_OFF', bid, t)

    def close(self, r, status, price, t):
        cost = charges(r['fill'], price)
        rupees = (price-r['fill'])*LOT-cost
        r.update(status=status, exit=price, closed=t.isoformat(), charges=round(cost, 2),
                 net_rs=round(rupees, 2), net_pct=round(rupees/(r['fill']*LOT)*100, 2))
        self.bot.emit('s3a-out-'+r['id'], f'S3 ALGO (paper) {status}\nNifty {r["strike"]:g} {r["side"]} '
            f'{r["fill"]:.2f} -> {price:.2f}\nNet after charges, 1 lot: Rs {rupees:+.0f} ({r["net_pct"]:+.1f}%)')
        self.bot.save()

    def wait(self, seconds):
        """Replaces the 30-second sleep: checks an open position every few seconds."""
        end = time.monotonic()+seconds
        while True:
            live = self.bot.live
            if live:
                live.step()
            try:
                self.manage()
                self.bot.flush()
            except Exception as exc:
                print(f'S3 algo check failed: {type(exc).__name__}', flush=True)
            left = end-time.monotonic()
            if left <= 0:
                return
            self.sleep(min(left, POLL) if live or self.open_row() else left)

    # ---------- report ----------
    def report(self, date):
        rows = [r for r in self.rows if r['day'] <= date]
        done = [r for r in rows if 'net_pct' in r]
        today = [r for r in rows if r['day'] == date]
        lines = [f'\nS3 ALGO (paper, live quotes): {len(today)} signals today']
        for r in today:
            tail = (f'{r["fill"]:.2f} -> {r["exit"]:.2f}, net Rs {r["net_rs"]:+.0f}' if 'exit' in r else r.get('reason', ''))
            lines.append(f'{r["strike"]:g} {r["side"]}: {r["status"]}; {tail}')
        if not rows:
            return lines
        missed = sum(r['status'] == 'MISSED' for r in rows)
        lines.append(f'All days: {len(rows)-missed} filled, {missed} missed '
                     f'({sum(r.get("reason") == "price already moved" for r in rows)} because price had already moved).')
        if done:
            days = {}
            for r in done:
                days.setdefault(r['day'], []).append(r['net_pct'])
            daily = [statistics.mean(v) for v in days.values()]
            lines.append(f'Closed {len(done)}: {sum(r["net_pct"] > 0 for r in done)} profitable, average {statistics.mean(r["net_pct"] for r in done):+.1f}%, '
                         f'total Rs {sum(r["net_rs"] for r in done):+.0f} on 1 lot.')
            if len(done) < NEED_FILLS or len(daily) < NEED_DAYS:
                lines.append(f'VERDICT: still collecting ({len(done)}/{NEED_FILLS} closed trades, {len(daily)}/{NEED_DAYS} days).')
            else:
                mean = statistics.mean(daily)
                error = statistics.stdev(daily)/math.sqrt(len(daily))
                lines.append('VERDICT: '+('PASS - profit held up on live quotes. Consider a 1-lot trial.' if mean > 2*error
                             else 'FAIL - no profit on live quotes. Do not trade it.' if mean <= 0
                             else 'NOT PROVEN - positive but could be luck. Keep collecting.'))
        return lines
