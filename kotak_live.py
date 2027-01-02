#!/usr/bin/env python3
"""Kotak Neo live execution for S3 buy signals. S3 itself is not changed here.

Orders are sent ONLY when LIVE_TRADING=YES. Otherwise everything runs except the orders.
Check the setup without trading:  python kotak_live.py --check
Telegram commands (private chat with your bot): STATUS, STOP, START, or the 6-digit login code.
"""
from datetime import datetime, timedelta, time as dt_time, timezone
import json
import math
import os
from pathlib import Path
import time
import uuid

import requests

from s3_algo import IST, MAX_QUOTE_AGE, MIN_EDGE, SQUARE_OFF, STOP_PCT, costs, entries_open, must_exit

ENDED = ('complete', 'rejected', 'cancelled', 'canceled')
NSE_EPOCH = 315511200        # documented Kotak offset for nse_fo lExpiryDate


def env(name, default=''):
    return os.getenv(name, default).strip()


def tick(price, up=False):
    """Round to the Rs 0.05 option tick."""
    n = price/.05
    return round((math.ceil(n-1e-6) if up else math.floor(n+1e-6))*.05, 2)


def f(v):
    try:
        x = float(v)
        return x if math.isfinite(x) else 0.
    except (TypeError, ValueError):
        return 0.


class Unknown(Exception):
    """Kotak did not give a clear answer, so nothing may be assumed."""


class Kotak:
    """Thin wrapper that turns every SDK reply into a clear answer or an exception."""

    def __init__(self, session_file, client=None):
        self.file = Path(session_file)
        if client is None:
            from neo_api_client import NeoAPI
            client = NeoAPI(consumer_key=env('KOTAK_CONSUMER_KEY'), environment='prod', timeout=10)
        self.c = client
        self.why, self.book_day, self.book = '', None, {}
        self.restore()

    # ---- session (kept outside the state folder, so it can never be committed to GitHub) ----
    KEYS = ('edit_token', 'edit_sid', 'edit_rid', 'data_center', 'base_url', 'ucc')

    def restore(self):
        try:
            saved = json.loads(self.file.read_text())
        except (OSError, ValueError):
            return
        if saved.get('day') == datetime.now(IST).date().isoformat():
            for k in self.KEYS:
                setattr(self.c.configuration, k, saved.get(k))

    @property
    def ready(self):
        return bool(self.c.configuration.edit_token and self.c.configuration.edit_sid)

    def login(self, code):
        """Returns '' on success, otherwise a short reason. Never returns secrets."""
        try:
            first = self.c.totp_login(mobile_number=env('KOTAK_MOBILE'), ucc=env('KOTAK_UCC'), totp=code)
            if not (isinstance(first, dict) and (first.get('data') or {}).get('token')):
                return 'login code step refused: '+self.reason(first)
            second = self.c.totp_validate(mpin=env('KOTAK_MPIN'))
            if not (isinstance(second, dict) and (second.get('data') or {}).get('token')):
                return 'MPIN step refused: '+self.reason(second)
        except Exception as exc:
            return type(exc).__name__
        data = {k: getattr(self.c.configuration, k, None) for k in self.KEYS}
        data['day'] = datetime.now(IST).date().isoformat()
        self.file.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as h:
            json.dump(data, h)
        return ''

    def forget(self):
        self.c.configuration.edit_token = self.c.configuration.edit_sid = None
        self.file.unlink(missing_ok=True)

    @staticmethod
    def reason(r):
        if not isinstance(r, dict):
            return 'no reply'
        e = r.get('error')
        if isinstance(e, list) and e and isinstance(e[0], dict):
            return str(e[0].get('message'))[:150]
        return str(r.get('errMsg') or r.get('emsg') or r.get('message') or r.get('stat') or 'unclear reply')[:150]

    # ---- reads ----
    def rows(self, reply):
        if isinstance(reply, dict):
            if reply.get('stCode') == 5203:                       # documented "No Data"
                return []
            if str(reply.get('stat', '')).lower() == 'ok' and isinstance(reply.get('data'), list):
                return reply['data']
        raise Unknown(self.reason(reply))

    def orders(self):
        return self.rows(self.c.order_report())

    def net(self, symbol, product=None):
        q = 0
        for p in self.rows(self.c.positions()):
            if p.get('trdSym') == symbol and p.get('prod') == (product or env('KOTAK_PRODUCT', 'NRML')):
                q += f(p.get('cfBuyQty'))+f(p.get('flBuyQty'))-f(p.get('cfSellQty'))-f(p.get('flSellQty'))
        return int(q)

    def ip(self):
        r = self.c.whatsmyip()
        try:
            return r['data'][0]['ip']
        except (KeyError, IndexError, TypeError):
            return 'unknown'

    def funds(self):
        r = self.c.limits()
        return f(r.get('Net')) if isinstance(r, dict) else 0.

    def load_contracts(self):
        """Read today's NIFTY option list once; a per-order lookup would waste seconds.
        Expiry is worked out here because SDK 3.0.13 reads NSE expiry dates about 10 years wrong."""
        found = self.c.search_scrip(exchange_segment='nse_fo', symbol='NIFTY', option_type='CE,PE')
        if not isinstance(found, list):
            raise Unknown('contract list: '+self.reason(found))
        book = {}
        for x in found:
            if str(x.get('pSymbolName')).strip().upper() == 'NIFTY':
                key = (self.expiry(x), round(f(x.get('dStrikePrice;'))/100, 2), str(x.get('pOptionType')).strip().upper())
                book.setdefault(key, []).append(x)
        self.book, self.book_day = book, datetime.now(IST).date()

    def contract(self, expiry, strike, side):
        """Exactly one matching contract, or an exception."""
        if self.book_day != datetime.now(IST).date():
            self.load_contracts()
        good = self.book.get((expiry, round(float(strike), 2), side), [])
        if len(good) != 1 or int(f(good[0].get('lLotSize'))) <= 0:
            raise Unknown(f'{len(good)} contracts match {expiry} {strike:g} {side}')
        x = good[0]
        return {'symbol': str(x['pTrdSymbol']).strip(), 'token': str(x['pSymbol']).strip(), 'lot': int(f(x['lLotSize'])),
                'freeze': int(f(x.get('lFreezeQty')))}

    @staticmethod
    def expiry(x):
        text = x.get('readableExpiryDate')
        if text:
            try:
                return datetime.strptime(str(text).strip().title(), '%d-%b-%Y').date().isoformat()
            except ValueError:
                pass
        raw = f(x.get('lExpiryDate'))
        if raw <= 0:
            return None
        return datetime.fromtimestamp(raw+NSE_EPOCH, timezone.utc).astimezone(IST).date().isoformat()

    def bid(self, token):
        r = self.c.quotes(instrument_tokens=[{'instrument_token': token, 'exchange_segment': 'nse_fo'}], quote_type='all')
        try:
            return f(r[0]['depth']['buy'][0]['price'])
        except (KeyError, IndexError, TypeError):
            return 0.

    # ---- orders ----
    def send(self, symbol, side, qty, price, tag, kind='L', trigger='0', validity='IOC', segment='nse_fo', product=None):
        """Order number if accepted, '' if clearly refused (self.why has the reason), Unknown otherwise."""
        r = self.c.place_order(exchange_segment=segment, product=product or env('KOTAK_PRODUCT', 'NRML'), price=f'{price:.2f}',
            order_type=kind, quantity=str(int(qty)), validity=validity, trading_symbol=symbol, transaction_type=side,
            trigger_price=trigger if isinstance(trigger, str) else f'{trigger:.2f}', tag=tag)
        self.why = self.reason(r)
        if isinstance(r, dict) and r.get('nOrdNo'):
            return str(r['nOrdNo'])
        if isinstance(r, dict) and r.get('stCode') and (r.get('emsg') or r.get('errMsg')) and int(f(r['stCode'])) not in (1005, 424, 500, 502, 503, 504):
            return ''
        raise Unknown(self.why)

    def cancel(self, number):
        self.c.cancel_order(order_id=number)      # result is confirmed from the order book


class KotakLive:
    def __init__(self, bot, broker=None, clock=None, sleep=time.sleep):
        self.bot, self.sleep = bot, sleep
        self.clock = clock or (lambda: datetime.now(IST))
        self.d = bot.state.setdefault('kotak_live', {'rows': [], 'halted': False, 'offset': 0})
        self.k = broker or Kotak(env('KOTAK_SESSION_FILE') or Path(__file__).resolve().parent/'secrets'/'kotak_session.json')
        self.armed = env('LIVE_TRADING') == 'YES'
        self.fund = float(env('KOTAK_FUND', '100000'))
        self.single = float(env('KOTAK_SINGLE_SHARE', '0.5'))      # share of the fund for a normal alert
        self.burst = int(env('KOTAK_BURST_MIN', '4'))              # this many same-side alerts together = burst
        self.max_stops = int(env('KOTAK_MAX_STOPS', '3'))          # stop-losses in a day before entries stop
        self.freeze = int(env('KOTAK_FREEZE_QTY', '1800'))
        self.brokerage = float(env('KOTAK_BROKERAGE', '0'))
        self.full_upto = float(env('KOTAK_FULL_UPTO', '80000'))    # money up to this is used in full on one alert
        self.max_above = float(env('KOTAK_MAX_ABOVE', '0.05'))     # buy at most this far above the alert price
        self.watch_seconds = float(env('KOTAK_WATCH_SECONDS', '10'))   # and keep looking this long after the alert
        self.max_spread = float(env('KOTAK_MAX_SPREAD', '0.03'))   # widest bid-ask gap allowed when buying
        self.moves = None                                          # move_tracker.py, measuring only
        self.short = None                                          # order_short.py, its own fund
        self.uc = None                                             # uc_long.py, S1 UC buy; its fund is lent to NIFTY on no-UC days
        self.tries, self.fails, self.last_auto = 0, 0, 0.
        self.cash, self.warmed, self.warm_try = 0., None, None       # see warm(): work done before an alert comes
        self.alert_at = None
        self.private, self.replied, self.told = [], set(), set()

    # ---------- helpers ----------
    def say(self, text, key=None):
        self.bot.emit('live-'+(key or uuid.uuid4().hex[:12]), text)

    def today(self):
        return self.clock().date().isoformat()

    def open_rows(self):
        return [r for r in self.d['rows'] if r['status'] in ('ENTERING', 'OPEN')]

    # ---------- money ----------
    def equity(self):
        """This morning's fund plus or minus today."""
        return self.ledger()[0]+self.by_day().get(self.today(), 0)

    def ledger(self):
        """(this morning's fund, {past day: rupees to withdraw}). Losses lower the fund; profits
        first refill it to the starting fund, and only what is above that is withdrawn."""
        fund, out = self.fund, {}
        for day, net in sorted(self.by_day().items()):
            if day < self.today():
                fund += net
                if fund > self.fund:
                    out[day], fund = fund-self.fund, self.fund
        return fund, out

    def by_day(self):
        days = {}
        for r in self.d['rows']:
            if 'net_rs' in r:
                days[r['day']] = days.get(r['day'], 0)+r['net_rs']
        return days

    def free(self):
        return self.equity()-sum((r.get('fill') or r['limit'])*(r['qty']-r['sold']) for r in self.open_rows())

    def stops_today(self):
        """A trade split into several orders counts once."""
        return len({r.get('group') for r in self.done() if r['status'] == 'STOP'})

    # ---------- the owner's split (2 Jan 2027): Kotak's cash in equal parts, each at most its own fund ----------
    def parts(self):
        return 1+(1 if self.uc else 0)+(1 if self.short else 0)

    def day_cash(self):
        """Kotak's free cash the first time anyone sizes a trade today (before any order), kept for the whole day."""
        dc, t = self.d.setdefault('day_cash', {}), self.today()
        if t not in dc:
            try:                                       # the warm-up figure if fresh: no slow Kotak call at alert time
                cash = (self.cash if self.is_warm() else self.k.funds()) if self.armed else float(env('DRY_DAY_CASH', '300000'))
            except Exception:
                return None
            if cash <= 0:
                return None
            dc.clear()
            dc[t] = round(cash, 2)
            self.bot.save()
        return dc[t]

    def cap(self, fund):
        """What one part may use today: its own fund (Rs 1 lakh bar), but never more than an equal share of the cash."""
        if self.parts() == 1:                          # NIFTY alone: nothing to share
            return fund
        cash = self.day_cash()
        return fund if cash is None else max(0., min(fund, cash/self.parts()))

    def spare(self):
        """UC fund lent to NIFTY on a day without a UC trade (owner's rule, 2 Jan 2027). Not part of the NIFTY bar."""
        try:
            return self.uc.spare() if self.uc else 0.
        except Exception:
            return 0.

    def lots_for(self, limit, lot, burst):
        one = limit*lot*1.005+2*self.brokerage*1.18    # one lot with room for charges
        in_use = self.equity()-self.free()
        free = max(0., min(self.free(), self.cap(self.equity())-in_use))+self.spare()
        total = free+in_use
        account = self.cash if self.is_warm() else self.k.funds()   # never plan beyond what Kotak really shows
        if account > 0 or self.armed:                  # live with an empty account: no order at all
            free = max(0, min(free, account))
            total = min(total, account+in_use)         # all the money: free now plus in open trades
        budget = free if burst or total <= self.full_upto else min(free, total*self.single)
        return int(budget//one) or (1 if free >= one else 0)

    def done(self):
        return [r for r in self.d['rows'] if r['day'] == self.today() and 'net_rs' in r]

    def find(self, number=None, tag=None):
        for o in self.k.orders():
            if (number and str(o.get('nOrdNo')) == number) or (tag and o.get('GuiOrdId') == tag):
                return o
        return None

    def settle(self, number, tag, seconds=8):
        """Wait for a final order state. Returns the order, or None if it cannot be confirmed."""
        end = time.monotonic()+seconds
        o = None
        while True:
            try:
                o = self.find(number, tag)
                if o and str(o.get('ordSt')).lower() in ENDED:
                    return o
            except Unknown:
                pass
            if time.monotonic() >= end:
                return None
            self.sleep(.5)

    # ---------- entry ----------
    def on_signals(self, signals):
        """Each side is one decision: the option nearest ATM, sized from the fund."""
        self.alert_at = time.monotonic()
        if self.moves and signals:
            try:
                self.moves.watch(signals)              # only queues them; takes no time
            except Exception as exc:
                print(f'Move tracker: {type(exc).__name__}', flush=True)
        for side in ('CE', 'PE'):
            group = [z for z in signals if z['direction'] == 'UP' and z['side'] == side]
            if group:
                self.take(min(group, key=lambda x: abs(x['strike']-x['features_snapshot']['spot'])), len(group))

    def skip(self, name, why, key=None):
        self.d['skipped'] = [x for x in self.d.get('skipped', []) if x[0] == self.today()]+[[self.today(), name, why]]
        self.say(f'KOTAK: {name} not taken - {why}.', key)

    def take(self, z, count):
        name = f'Nifty {z["strike"]:g} {z["side"]}'
        t = self.clock()
        if not entries_open(t, z['expiry']):
            return self.skip(name, 'expiry day, after 2 pm')
        if t.time() >= SQUARE_OFF:
            return
        if self.d['halted']:
            return self.skip(name, 'STOP is on; send START to allow trades')
        if self.stops_today() >= self.max_stops:
            return self.skip(name, f'{self.max_stops} stop-losses hit today')
        if not self.k.ready:
            return self.skip(name, 'not logged in to Kotak')
        limit = tick(min(float(z['features_snapshot']['market']['ask_price'])*(1+self.max_above), z['target']/(1+MIN_EDGE)))
        end, tries = self.alert_at+self.watch_seconds, 0
        while True:                                    # keep looking for a few seconds: the price often comes back
            why = self.look(z['key'], limit)
            if not why:
                result = self.order(z, name, limit, count)
                tries += 1
                if result != 'UNFILLED':
                    return                             # bought, refused, skipped or unclear: finished either way
                why = 'the order found no seller at the limit'
            if tries >= 3 or time.monotonic() >= end:
                return self.skip(name, why)
            if self.open_rows():                       # other open trades still need their target and stop checks
                try:
                    self.manage()
                except Exception as exc:
                    print(f'Kotak manage failed: {type(exc).__name__}', flush=True)
            self.sleep(.5)

    def look(self, key, limit):
        """'' when the option can be bought right now, otherwise the reason why not."""
        q = self.bot.algo.quote(key)
        if not q or q['ask'] <= 0 or q['bid'] <= 0 or q['age'] > MAX_QUOTE_AGE:
            return 'no fresh live price'
        if q['ask'] > limit:
            return f'price already moved to {q["ask"]:.2f}, above the limit {limit:.2f}'
        spread = (q['ask']-q['bid'])/((q['ask']+q['bid'])/2)
        if spread > self.max_spread:
            return f'spread too wide: bid {q["bid"]:.2f}, ask {q["ask"]:.2f} ({spread*100:.1f}%, limit {self.max_spread*100:g}%)'
        return ''

    def order(self, z, name, limit, count):
        """Size and send the buy. 'UNFILLED' only when Kotak confirmed that nothing was bought."""
        try:
            if not self.is_warm():
                self.k.orders()                        # proves the session is still alive
        except Unknown as exc:
            self.k.forget()
            return self.skip(name, f'Kotak session not working ({exc}); logging in again')
        try:
            c = self.k.contract(z['expiry'], z['strike'], z['side'])
        except Unknown as exc:
            return self.skip(name, str(exc))
        lots = self.lots_for(limit, c['lot'], count >= self.burst)
        if not lots:
            return self.skip(name, f'needs about Rs {limit*c["lot"]:.0f} for 1 lot, free fund is Rs {self.free():.0f}, Kotak shows Rs {self.k.funds():.0f} available')
        top = min(x for x in (c.pop('freeze'), self.freeze) if x > 0)
        per_order = max(1, top//c['lot'])              # exchange limit on one order: split bigger trades
        group = uuid.uuid4().hex[:10]
        kind = f'{count} alerts together' if count > 1 else 'single alert'
        if not self.armed:
            self.d['rows'].append(dict(day=self.today(), name=name, status='DRY', limit=limit, qty=lots*c['lot'], sold=0))
            self.say(f'KOTAK DRY RUN: would BUY {name}\n{c["symbol"]}, {lots} lots ({lots*c["lot"]} qty), limit {limit:.2f}, '
                     f'about Rs {limit*lots*c["lot"]:.0f} ({kind}). No order sent.')
            return
        warmed, self.warmed = self.warmed, None        # the money changes now: ask Kotak again next time
        while lots > 0:
            n = min(lots, per_order)
            lots -= n
            r = dict(tag='S3'+uuid.uuid4().hex[:14], group=group, day=self.today(), name=name, key=z['key'], expiry=z['expiry'], qty=n*c['lot'], limit=limit,
                     signal_ask=float(z['features_snapshot']['market']['ask_price']),
                     target=tick(z['target']), at=self.clock().isoformat(), status='ENTERING', sold=0, proceeds=0., orders=1, **c)
            if not self.buy(r) or self.d['halted']:
                if r['status'] == 'NOT_FILLED' and r.get('final') == 'cancelled' and not any(x['group'] == group and x['status'] != 'NOT_FILLED' for x in self.d['rows']):
                    self.warmed = warmed               # nothing was bought, so the money is unchanged
                    return 'UNFILLED'
                break                                  # refused or unclear: do not send the rest

    def buy(self, r):
        if self.alert_at is not None:
            r['delay'] = round(time.monotonic()-self.alert_at, 1)   # seconds from alert to order
        self.d['rows'].append(r)
        self.bot.save()                                # written BEFORE the order, so a crash cannot lose it
        try:
            r['buy'] = self.k.send(r['symbol'], 'B', r['qty'], r['limit'], r['tag'])
            if not r['buy']:
                r.update(status='NOT_FILLED', reason=self.k.why)
                self.say(f'KOTAK: BUY {r["name"]} refused - {self.k.why}')
                self.bot.save()
                return False
        except Exception as exc:
            r['reason'] = f'unclear reply ({type(exc).__name__})'
        self.bot.save()
        self.entered(r, self.settle(r.get('buy'), r['tag']))
        return r['status'] == 'OPEN'

    def entered(self, r, o):
        if o is None:
            if not r.get('warned'):
                r['warned'] = True
                self.d['halted'] = True
                self.say(f'KOTAK WARNING: cannot confirm the BUY of {r["name"]}. New entries are stopped. '
                         'I keep checking, but please look in the Kotak Neo app now.')
            self.bot.save()
            return
        filled = int(f(o.get('fldQty')))
        if str(o.get('ordSt')).lower() == 'complete' and not filled:
            filled = r['qty']
        if not filled:
            r.update(status='NOT_FILLED', reason=str(o.get('rejRsn') or o.get('ordSt')), final=str(o.get('ordSt')).lower())
            self.say(f'KOTAK: BUY {r["name"]} not filled ({r["reason"]}). No position.')
        else:
            fill = f(o.get('avgPrc')) or r['limit']
            r.update(status='OPEN', buy=str(o.get('nOrdNo')), qty=filled, fill=fill, stop=tick(fill*(1-STOP_PCT)))
            self.bot.save()
            self.protect(r)
            self.say(f'KOTAK LIVE BUY FILLED\n{r["name"]}: {filled//r["lot"]} lots ({filled} qty) at {fill:.2f} = Rs {fill*filled:.0f}\nTarget {r["target"]:.2f} | SL {r["stop"]:.2f}'
                     +('' if r.get('sl') else '\nWARNING: stop-loss order is NOT at Kotak; the bot is watching the stop itself.'))
        self.bot.save()

    def protect(self, r):
        """Stop-loss order resting at Kotak, so a server failure does not leave the trade unprotected."""
        r['sl_tag'] = 'SL'+uuid.uuid4().hex[:14]
        self.bot.save()
        try:
            r['sl'] = self.k.send(r['symbol'], 'S', r['qty'], tick(r['stop']*.9), r['sl_tag'], 'SL', r['stop'], 'DAY') or None
        except Exception:
            r['sl'] = None
            self.sleep(1)
            try:
                o = self.find(tag=r['sl_tag'])
                r['sl'] = str(o['nOrdNo']) if o else None
            except Unknown:
                pass
        self.bot.save()

    # ---------- monitor and exit ----------
    def manage(self):
        rows = self.open_rows()
        if not rows or not self.k.ready:
            return
        old = [r for r in rows if r['day'] != self.today()]
        if old:
            for r in old:
                r['status'] = 'CHECK'
            self.d['halted'] = True
            self.say('KOTAK WARNING: still open from an earlier day: '+', '.join(r['name'] for r in old)
                     +'. Check the Kotak Neo app and close it there, then send START.')
            self.bot.save()
            return
        try:
            book = {str(o.get('nOrdNo')): o for o in self.k.orders()}
            self.fails = 0
        except Unknown:
            self.trouble(rows[0])
            return
        for r in rows:
            try:
                self.manage_row(r, book)
            except Unknown:
                self.trouble(r)
            except Exception as exc:                   # one bad trade must not leave the others unwatched
                print(f'Kotak trade check failed: {type(exc).__name__}', flush=True)

    def manage_row(self, r, book):
        if r['status'] == 'ENTERING':
            o = next((o for o in book.values() if o.get('GuiOrdId') == r['tag'] or str(o.get('nOrdNo')) == r.get('buy')), None)
            if o and str(o.get('ordSt')).lower() in ENDED:
                self.entered(r, o)
            elif not o and self.clock()-datetime.fromisoformat(r['at']) > timedelta(minutes=2) and self.k.net(r['symbol']) == 0:
                r.update(status='NOT_FILLED', reason='never reached Kotak')
                self.say(f'KOTAK: confirmed, the BUY of {r["name"]} never went through. Send START to allow new entries.')
                self.bot.save()
            return
        if not r.get('sl') and r.get('sl_tag'):        # stop order may have arrived after an unclear reply
            late = next((n for n, o in book.items() if o.get('GuiOrdId') == r['sl_tag']), None)
            if late:
                r['sl'] = late
        sl = book.get(r.get('sl') or '')
        if sl and str(sl.get('ordSt')).lower() in ENDED:
            if self.count_sale(r, r['sl'], sl):
                r['exiting'] = 'STOP'
            elif not r.get('exiting') and not r.get('sl_lost'):
                r['sl_lost'] = True
                self.say(f'KOTAK WARNING: stop-loss order for {r["name"]} is {sl.get("ordSt")}. The bot is watching the stop itself.')
            r['sl'] = None
        if r['sold'] >= r['qty']:
            self.close(r)
            return
        if not r.get('exiting'):
            bid = self.price(r)
            if must_exit(self.clock(), r.get('expiry')):
                r['exiting'] = 'SQUARE_OFF'
            elif bid and bid >= r['target']:
                r['exiting'] = 'TARGET'
            elif bid and bid <= r['stop']:
                # Give the Kotak stop order two checks to fill before replacing it.
                r['below'] = r.get('below', 0)+1
                if not r.get('sl') or r['below'] >= 3:
                    r['exiting'] = 'STOP'
            else:
                r['below'] = 0
        if r.get('exiting'):
            self.exit(r)
        self.bot.save()

    def trouble(self, r):
        self.fails += 1
        if self.fails == 5:
            self.k.forget()                            # session probably expired: ask for a new login
            self.say(f'KOTAK WARNING: Kotak is not answering while {r["name"]} is open'
                     +(' (stop-loss order is at Kotak)' if r.get('sl') else ' WITHOUT a stop-loss order')
                     +'. Logging in again; please watch the Kotak Neo app.')
            self.fails = 0

    def price(self, r):
        try:
            q = self.bot.algo.quote(r['key'])
            if q and q['bid'] > 0:
                return q['bid']
        except Exception:
            pass
        try:
            return self.k.bid(r['token'])
        except Exception:
            return 0.

    def count_sale(self, r, number, o):
        """Add an order's sold quantity exactly once."""
        qty = int(f(o.get('fldQty')))
        if str(o.get('ordSt')).lower() == 'complete' and not qty:
            qty = int(f(o.get('qty')))
        if qty and number not in r.setdefault('counted', []):
            r['counted'].append(number)
            r['sold'] += qty
            r['proceeds'] += qty*f(o.get('avgPrc'))
        return qty

    def exit(self, r):
        """Never sells while another sell of ours could still fill, and never more than Kotak shows we hold."""
        if r.get('sl'):
            number = r['sl']
            self.k.cancel(number)
            o = self.settle(number, None, 5)
            if o is None:
                return                                 # still unconfirmed: try again in a few seconds
            if self.count_sale(r, number, o):
                r['exiting'] = 'STOP'                  # the stop filled before our cancel
            r['sl'] = None
            self.bot.save()
        if r.get('sell_tag'):                          # an earlier sell had an unclear reply
            o = self.settle(None, r['sell_tag'], 5)
            if o:
                self.count_sale(r, str(o.get('nOrdNo')), o)
            elif self.find(tag=r['sell_tag']):
                return
            r['sell_tag'] = None
        left = r['qty']-r['sold']
        if left <= 0:
            self.close(r)
            return
        others = sum(x['qty']-x['sold'] for x in self.open_rows() if x is not r and x.get('symbol') == r['symbol'])
        held = self.k.net(r['symbol'])-others          # what belongs to this trade
        if held <= 0:
            r['exiting'] = 'CLOSED_ELSEWHERE'
            self.close(r)
            return
        bid = self.price(r)
        if not bid:
            return
        attempt = r['attempt'] = r.get('attempt', 0)+1
        price = max(.05, tick(bid*(1-min(.02*attempt, .10))))
        r['sell_tag'] = 'SX'+uuid.uuid4().hex[:14]
        self.bot.save()
        r['orders'] = r.get('orders', 1)+1
        try:
            number = self.k.send(r['symbol'], 'S', min(left, held), price, r['sell_tag'])
        except Exception:
            return                                     # resolved by its tag on the next check
        if not number:
            r['sell_tag'] = None
            if attempt in (1, 5, 20):
                self.say(f'KOTAK WARNING: SELL {r["name"]} refused - {self.k.why}. Retrying; please check the Kotak Neo app.')
            return
        o = self.settle(number, None, 5)
        if o is None:
            return
        self.count_sale(r, number, o)
        r['sell_tag'] = None
        if r['sold'] >= r['qty']:
            self.close(r)

    def close(self, r):
        r.update(status=r.get('exiting') or 'STOP', closed=self.clock().isoformat())
        if r['status'] == 'CLOSED_ELSEWHERE':
            self.say(f'KOTAK: {r["name"]} is no longer in your account (closed outside the bot). '
                     'Its profit or loss is not counted in my daily limit.')
        else:
            price = r['proceeds']/r['sold']
            c = costs(r['fill'], price, r['sold'], self.brokerage*max(2, len(r['counted'])+1)/2)
            r.update(exit=round(price, 2), gross_rs=round((price-r['fill'])*r['sold'], 2), costs={k: round(v, 2) for k, v in c.items()})
            r['net_rs'] = round(r['gross_rs']-sum(c.values()), 2)
            self.say(f'KOTAK LIVE {r["status"]}\n{r["name"]} ({r["sold"]} qty) {r["fill"]:.2f} -> {price:.2f}\n'
                     f'Net Rs {r["net_rs"]:+.0f} after charges | Today Rs {sum(x["net_rs"] for x in self.done()):+.0f}\nFund now Rs {self.equity():.0f}')
            if self.stops_today() == self.max_stops and r['status'] == 'STOP':
                self.say(f'KOTAK: {self.max_stops} stop-losses today. No more new trades until tomorrow.', 'maxstops-'+self.today())
        self.bot.save()

    # ---------- end of day ----------
    def summary(self):
        t = self.clock()
        if t.weekday() > 4 or t.time() < dt_time(15, 31) or self.d.get('summary') == self.today():
            return
        if self.open_rows() and t.time() < dt_time(15, 46):
            return                                     # still trying to close
        rows = [r for r in self.d['rows'] if r['day'] == self.today()]
        skipped = [x for x in self.d.get('skipped', []) if x[0] == self.today()]
        if not rows and not skipped and not (self.bot.state['days'].get(self.today()) or {}).get('market_seen'):
            return                                     # holiday
        self.d['summary'] = self.today()
        self.say(self.summary_text(rows, skipped), 'summary-'+self.today())
        self.bot.save()

    def withdrawal(self):
        """Kotak has no withdrawal API and F&O profit is paid out from the next trading day,
        so remind the owner then, after trading and before Kotak's 4 pm cut-off."""
        t = self.clock()
        if (t.weekday() > 4 or not dt_time(15, 31) <= t.time() < dt_time(15, 58)
                or not (self.bot.state['days'].get(self.today()) or {}).get('market_seen')):
            return
        told = self.d.setdefault('withdraw_told', [])
        due = {d: int(x) for d, x in self.ledger()[1].items() if x >= 1 and d not in told}
        if not due:
            return
        self.say(f'WITHDRAW PROFIT: Rs {sum(due.values())}\n'
                 + '\n'.join(f'{d}: Rs {x}' for d, x in sorted(due.items()))
                 + '\nKotak Neo app > Funds > Withdraw, before 4 pm today. If Kotak shows less as withdrawable, take that amount.'
                   '\nThe bot already leaves this money out of its trading fund.', 'withdraw-'+self.today())
        told += due
        self.bot.save()

    def summary_text(self, rows, skipped):
        done = [r for r in rows if 'net_rs' in r]
        n = lambda s: len({r.get('group') for r in done if r['status'] == s})
        total = lambda k: sum(r['costs'][k] for r in done)
        slip = sum((r['fill']-r['signal_ask'])*r['sold'] for r in done)
        net = sum(r['net_rs'] for r in done)
        lines = [f'NIFTY LIVE SUMMARY | {self.today()}'+('' if self.armed else ' | DRY RUN, no real orders')]
        for r in rows:
            lines.append(f'{r["name"]}: {r["status"]}, {r["qty"]} qty'+(f', {r["fill"]:.2f} -> {r["exit"]:.2f}, Rs {r["net_rs"]:+.0f}' if 'exit' in r else ''))
        lines += [f'\nTargets {n("TARGET")}, stop-losses {n("STOP")}, time exits {n("SQUARE_OFF")}, not taken {len(skipped)}',
                  f'Before charges: Rs {sum(r["gross_rs"] for r in done):+.0f}',
                  f'Brokerage {total("brokerage"):.0f} | STT {total("stt"):.0f} | GST {total("gst"):.0f} | Exchange, SEBI, stamp {total("exchange")+total("sebi")+total("stamp"):.0f}',
                  f'Entry slippage (already inside the prices): Rs {slip:+.0f}',
                  f'Net today: Rs {net:+.0f}',
                  f'\nFund: started Rs {self.fund:.0f}, this morning Rs {self.equity()-net:.0f}, now Rs {self.equity():.0f}']
        extra = self.equity()-self.fund
        if extra >= 1:
            lines.append(f'To withdraw: Rs {int(extra)} (above Rs {self.fund:.0f}). Kotak releases it the next trading day; I will remind you at 3:31 pm.')
        elif done:
            lines.append(f'No withdrawal: the fund is Rs {max(0, -extra):.0f} below Rs {self.fund:.0f}.' if extra < 0 else 'No withdrawal today.')
        left = [r['name'] for r in rows if r['status'] in ('ENTERING', 'OPEN', 'CHECK', 'CLOSED_ELSEWHERE')]
        if left:
            lines.append('NOT COUNTED, check the Kotak Neo app: '+', '.join(left))
        if len(skipped):
            lines.append('Not taken: '+'; '.join(f'{x[1]} ({x[2]})' for x in skipped[:8]))
        lines.append('Charges are estimates; your Kotak contract note is final.')
        return '\n'.join(lines)

    # ---------- login and Telegram control ----------
    def reply(self, text, key=None):
        """Answers go to the channel, and also privately when a separate control bot is set."""
        self.say(text, key)
        if env('TELEGRAM_CONTROL_TOKEN') and (not key or key not in self.replied):
            self.replied.add(key)
            self.private.append(text)
            self.told.add(text)

    def private_out(self):
        while self.private:
            text = self.private.pop(0)                 # best effort: the channel has the reliable copy
            requests.post(f"https://api.telegram.org/bot{env('TELEGRAM_CONTROL_TOKEN')}/sendMessage",
                          json={'chat_id': env('TELEGRAM_CONTROL_ID'), 'text': text}, timeout=5)

    def after_login(self, why):
        if why:
            self.tries += 1
            self.reply(f'KOTAK login failed: {why}.'+(' Too many tries; restart the bot to try again.' if self.tries >= 3 else ' Send a fresh 6-digit code.'))
            return
        self.tries = 0
        try:
            self.k.load_contracts()
        except Exception as exc:
            self.reply(f'KOTAK WARNING: contract list not loaded ({type(exc).__name__}); will retry at the first signal.')
        self.reply(f'KOTAK logged in. Mode: {"LIVE" if self.armed else "DRY RUN (no orders)"}\n'
                 f'Server IP seen by Kotak: {self.k.ip()}\nAvailable funds: Rs {self.k.funds():.0f}')

    def ensure_login(self):
        t = self.clock()
        if self.k.ready or self.tries >= 3 or t.weekday() > 4 or not dt_time(8, 45) <= t.time() <= dt_time(15, 30):
            return
        secret = env('KOTAK_TOTP_SECRET')
        if secret:
            if time.monotonic()-self.last_auto > 60 or not self.last_auto:
                self.last_auto = time.monotonic()
                import pyotp
                self.after_login(self.k.login(pyotp.TOTP(secret.replace(' ', '')).now()))
        else:
            self.reply('KOTAK login needed. Reply here with the 6-digit code from your authenticator app.', f'login-{t:%Y%m%d%H}')

    def is_warm(self):
        """Kotak answered less than 45 seconds ago, so its session and our cash figure are current."""
        return self.warmed is not None and time.monotonic()-self.warmed < 45

    def warm(self):
        """Do the slow Kotak reads BEFORE an alert, so an order only needs a price check and one call.
        If anything here fails, the entry simply does its own reads as before."""
        t = self.clock()
        if (not self.k.ready or t.weekday() > 4 or not dt_time(9, 0) <= t.time() < SQUARE_OFF or self.open_rows()
                or self.warm_try is not None and time.monotonic()-self.warm_try < 25):
            return
        self.warm_try = time.monotonic()
        if self.k.book_day != datetime.now(IST).date():
            self.k.load_contracts()                    # the big one: the whole NIFTY option list
        self.k.orders()                                # raises if the session is dead
        self.cash = self.k.funds()
        self.warmed = time.monotonic()
        if self.parts() > 1:
            self.day_cash()                            # from 09:00: today's cash is fixed before any trade

    def commands(self):
        # A bot whose messages go to a website (webhook) cannot be read here, so commands may use their own bot.
        token, owner = env('TELEGRAM_CONTROL_TOKEN') or env('TELEGRAM_BOT_TOKEN'), env('TELEGRAM_CONTROL_ID') or env('TELEGRAM_CHAT_ID')
        try:
            body = requests.get(f'https://api.telegram.org/bot{token}/getUpdates',
                params={'offset': self.d['offset'], 'timeout': 0, 'allowed_updates': '["message"]'}, timeout=10).json()
        except (requests.RequestException, ValueError):
            return                                     # never print: the URL holds the bot token
        for u in body.get('result', []) if body.get('ok') else []:
            self.d['offset'] = u['update_id']+1
            m = u.get('message') or {}
            # Only you, in a private chat with the bot.
            if str((m.get('from') or {}).get('id')) != owner or str((m.get('chat') or {}).get('id')) != owner:
                continue
            self.command((m.get('text') or '').strip().upper().lstrip('/'), self.clock().timestamp()-f(m.get('date')))
            if (m.get('text') or '').replace(' ', '').isdigit():
                try:
                    requests.post(f'https://api.telegram.org/bot{token}/deleteMessage',
                                  json={'chat_id': owner, 'message_id': m['message_id']}, timeout=10)
                except requests.RequestException:
                    pass

    def command(self, text, age=0):
        if text.replace(' ', '').isdigit():
            text = text.replace(' ', '')
        if text == 'STOP':                             # honoured even if it waited while the bot was down
            self.d['halted'] = True
            rows = self.open_rows()
            for r in rows:
                r['exiting'] = r.get('exiting') or 'MANUAL_STOP'
            self.reply('KOTAK: STOPPED. No new trades until you send START.'+(f' Closing {len(rows)} open position(s) now.' if rows else ''))
        elif age > 120:
            self.reply('KOTAK: your message arrived too late and was ignored. Please send it again.', 'late')
        elif text == 'START':
            self.d['halted'] = False
            if self.short:
                self.short.start()
            if self.uc:
                self.uc.start()
            self.reply(f'KOTAK: entries allowed again. Mode: {"LIVE" if self.armed else "DRY RUN"}.')
        elif text == 'MOVES' and self.moves:           # the recorded entry study, only when asked
            self.reply(self.moves.report() or 'No finished price records yet.')
        elif text == 'STATUS':
            rows = self.open_rows()
            self.reply(f'KOTAK {"LIVE" if self.armed else "DRY RUN"} | logged in: {"yes" if self.k.ready else "NO"} | '
                     f'{"STOPPED" if self.d["halted"] else "active"}\nOpen: {", ".join(r["name"]+" ("+r["status"]+")" for r in rows) or "none"}\n'
                     f'Today: {len(self.done())} closed, Rs {sum(x["net_rs"] for x in self.done()):+.0f}, stop-losses {self.stops_today()} of {self.max_stops}\n'
                     + (f'Money available at Kotak: Rs {self.k.funds():.0f}\n' if self.k.ready else '')
                     + f'Bar for withdrawals: Rs {self.fund:.0f} (now Rs {self.equity():.0f})'
                     + (f'\n{self.short.status_line()}' if self.short else '')
                     + (f'\n{self.uc.status_line()}' if self.uc else ''))
        elif len(text) == 6 and text.isdigit() and not self.k.ready and self.tries < 3:
            self.after_login(self.k.login(text))
        elif text.isdigit():
            self.reply('KOTAK: already logged in, no code needed.' if self.k.ready else 'KOTAK: code not used. Send 6 digits; after 3 failed tries the bot must be restarted.')
        self.bot.save()

    def step(self):
        """Called every few seconds. One part failing must not stop the others."""
        parts = [self.commands, self.ensure_login, self.manage, self.summary, self.withdrawal, self.warm]
        if self.uc:
            parts.insert(0, self.uc.step)                     # UC buy: first, it is the time-critical one
        if self.short:
            parts.append(self.short.step)                     # order-win short: own fund, own errors
        for part in parts+[self.private_out]:
            try:
                part()
            except Exception as exc:
                print(f'Kotak {part.__name__} failed: {type(exc).__name__}', flush=True)


def check():
    """Login, IP, funds and contract lookup. Sends no order."""
    import pyotp
    k = Kotak(env('KOTAK_SESSION_FILE') or Path(__file__).resolve().parent/'secrets'/'kotak_session.json')
    if not k.ready:
        secret = env('KOTAK_TOTP_SECRET')
        why = k.login(pyotp.TOTP(secret.replace(' ', '')).now() if secret else input('6-digit code: ').strip())
        if why:
            raise SystemExit('LOGIN FAILED: '+why)
    print('Login OK\nServer IP seen by Kotak:', k.ip(), '(whitelist exactly this one)')
    print('Funds: Rs', round(k.funds()), '\nOrders readable:', len(k.orders()), 'today')
    s = requests.get('https://api.upstox.com/v2/option/contract', params={'instrument_key': 'NSE_INDEX|Nifty 50'},
        headers={'Authorization': 'Bearer '+env('UPSTOX_ACCESS_TOKEN'), 'Accept': 'application/json'}, timeout=25).json()['data']
    expiry = min(c['expiry'] for c in s if c['expiry'] >= datetime.now(IST).date().isoformat())
    strikes = sorted({c['strike_price'] for c in s if c['expiry'] == expiry})
    strike = strikes[len(strikes)//2]
    c = k.contract(expiry, strike, 'CE')
    print(f'Contract OK: {expiry} {strike:g} CE = {c["symbol"]}, lot {c["lot"]}, bid {k.bid(c["token"])}')
    print('ALL CHECKS PASSED. Mode:', 'LIVE' if env('LIVE_TRADING') == 'YES' else 'DRY RUN')


if __name__ == '__main__':
    import sys
    if '--check' in sys.argv:
        check()
    else:
        print(__doc__)
