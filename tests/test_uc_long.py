"""UC buy: S1 alert reading, 5x MIS then CNC fallback, target / stop / time exit (simulated Kotak)."""
import base64
import json
import os
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from uc_long import UcLong  # noqa: E402
from s3_algo import IST  # noqa: E402

DAY = datetime(2026, 12, 31, tzinfo=IST)
KEY = 'NSE_EQ|INE000A01011'


def at(h, m, s=0):
    return DAY.replace(hour=h, minute=m, second=s)


class Clock:
    def __init__(self, t): self.t = t
    def __call__(self): return self.t


class Resp:
    def __init__(self, code, body=None, etag=None):
        self.status_code, self.body, self.headers = code, body, {'ETag': etag} if etag else {}
    def json(self): return self.body
    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


class GitHub:
    """Serves S1's state file; answers 304 when the ETag matches."""
    def __init__(self): self.state, self.n, self.calls = None, 0, 0
    def set(self, state): self.state, self.n = state, self.n+1
    def get(self, url, headers=None, timeout=None):
        self.calls += 1
        tag = f'"v{self.n}"'
        if headers.get('If-None-Match') == tag:
            return Resp(304)
        return Resp(200, {'content': base64.b64encode(json.dumps(self.state).encode()).decode()}, tag)


def s1_state(sym='ABC', t='09:20:05', price=100.0, variant='S1', date='2026-12-31'):
    return {'date': date, 'stocks': [{'symbol': sym, 'alerted_today': True, 'alert_price': price, 'variant': variant,
                                      'alert_time': f'{date} {t}', 'instrument_key': KEY}]}


class Api:
    def __init__(self): self.ltp = 100.
    def get(self, path, params=None):
        return {'NSE_EQ:INE000A01011': {'last_price': self.ltp, 'depth': {'buy': [{'price': self.ltp-.05}], 'sell': [{'price': self.ltp+.05}]}}}


class Bot:
    def __init__(self, api): self.state, self.api, self.msgs = {}, api, []
    def emit(self, i, text): self.msgs.append(text)
    def save(self): pass


class Client:
    def search_scrip(self, exchange_segment, symbol):
        return [x for x in ({'pTrdSymbol': 'ABC-EQ', 'pSymbol': '11'}, {'pTrdSymbol': 'SME-BE', 'pSymbol': '13'})
                if x['pTrdSymbol'].split('-')[0] == symbol]


class FakeKotak:
    def __init__(self, refuse_mis=False, fill_ratio=1.0):
        self.c, self.ready, self.why, self.cash = Client(), True, '', 100000.
        self.book, self.pos, self.n = [], {}, 0
        self.refuse_mis, self.fill_ratio = refuse_mis, fill_ratio

    def reason(self, r): return 'x'
    def funds(self): return self.cash
    def orders(self): return self.book

    def send(self, symbol, side, qty, price, tag, kind='L', trigger='0', validity='IOC', segment='nse_fo', product=None):
        assert segment == 'nse_cm' and product in ('MIS', 'CNC')
        if side == 'B' and product == 'MIS' and self.refuse_mis:
            self.why = 'RMS: margin exceeds'
            return ''
        self.n += 1
        filled = 0 if kind == 'SL' else int(qty*self.fill_ratio)
        o = dict(nOrdNo=str(self.n), GuiOrdId=tag, trdSym=symbol, trnsTp=side, qty=qty, prc=price, trg=float(trigger), kind=kind,
                 prod=product, ordSt='trigger pending' if kind == 'SL' else ('complete' if filled else 'cancelled'),
                 fldQty=filled, avgPrc=price)
        self.book.append(o)
        if filled:
            self.pos[(symbol, product)] = self.pos.get((symbol, product), 0)+(filled if side == 'B' else -filled)
        return o['nOrdNo']

    def market(self, symbol, ltp):
        for o in self.book:
            if o['trdSym'] == symbol and o['ordSt'] == 'trigger pending' and ltp <= o['trg']:
                o.update(ordSt='complete', fldQty=o['qty'], avgPrc=ltp)
                self.pos[(symbol, o['prod'])] -= o['qty']

    def cancel(self, number):
        for o in self.book:
            if o['nOrdNo'] == number and o['ordSt'] == 'trigger pending':
                o['ordSt'] = 'cancelled'

    def net(self, symbol, product=None): return self.pos.get((symbol, product), 0)


class Live:
    def __init__(self, k): self.k, self.d = k, {'halted': False}
    def settle(self, number, tag, seconds=8):
        return next((o for o in self.k.book if o['nOrdNo'] == number or (tag and o['GuiOrdId'] == tag)), None)
    def find(self, number=None, tag=None): return self.settle(number, tag)


def make(k=None, t=None):
    api, gh, clock = Api(), GitHub(), Clock(t or at(9, 20, 10))
    bot, k = Bot(api), k or FakeKotak()
    with patch.dict(os.environ, {'UC_LONG_LIVE': 'YES', 'UC_LONG_LEVERAGE': '3', 'UC_LONG_FUND': '100000'}):
        u = UcLong(bot, Live(k), clock=clock, http=gh)
    return u, api, gh, clock, bot, k


class Entry(unittest.TestCase):
    def test_s1_alert_buys_1_lakh_3x_mis_with_sl_at_kotak(self):
        u, api, gh, clock, bot, k = make()
        gh.set(s1_state())
        u.step()
        r = u.d['rows'][0]
        self.assertEqual((r['status'], r['product']), ('OPEN', 'MIS'))
        self.assertEqual(r['qty'], int(100000*3*.97//101.0))           # UC fund Rs 1 lakh x3 at the 1% limit
        buy = k.book[0]
        self.assertEqual((buy['trnsTp'], buy['prc'], buy['kind']), ('B', 101.0, 'L'))
        sl = k.book[1]
        self.assertEqual((sl['trnsTp'], sl['kind'], sl['trg'], sl['qty']), ('S', 'SL', 97.95, r['qty']))
        self.assertEqual(r['target'], 106.05)
        self.assertIn('UC BUY ABC', bot.msgs[-1])

    def test_alert_at_0927_is_still_taken(self):                        # like BAJEL on 1 Jan 2027
        u, api, gh, clock, bot, k = make(t=at(9, 28, 5))
        gh.set(s1_state(t='09:27:54'))
        u.step()
        self.assertEqual(u.d['rows'][0]['status'], 'OPEN')

    def test_mis_refused_goes_cnc_with_cash_only(self):
        u, api, gh, clock, bot, k = make(FakeKotak(refuse_mis=True))
        gh.set(s1_state())
        u.step()
        r = u.d['rows'][0]
        self.assertEqual((r['status'], r['product'], r['qty']), ('OPEN', 'CNC', int(100000*.97//101.0)))
        self.assertIn('no margin', bot.msgs[-1])
        self.assertEqual(k.book[-1]['prod'], 'CNC')                     # the stop is on the CNC position too

    def test_no_seller_at_limit_does_not_try_cnc(self):
        u, api, gh, clock, bot, k = make(FakeKotak(fill_ratio=0))
        gh.set(s1_state())
        u.step()
        self.assertEqual(u.d['rows'][0]['status'], 'NOT_FILLED')
        self.assertEqual(len(k.book), 1)

    def test_ignores_late_alert_no_ba_variant_old_date_and_be_series(self):
        for state, t in ((s1_state(t='09:28:01'), at(9, 29)), (s1_state(variant='S1NB'), None),
                         (s1_state(date='2026-12-30'), None)):
            u, api, gh, clock, bot, k = make(t=t)
            gh.set(state)
            u.step()
            self.assertEqual(u.d['rows'], [])
            self.assertEqual(k.book, [])
        u, api, gh, clock, bot, k = make()
        gh.set(s1_state(sym='SME'))
        u.step()
        self.assertEqual(k.book, [])
        self.assertIn('not EQ series', bot.msgs[-1])

    def test_only_one_trade_a_day_and_etag_polling(self):
        u, api, gh, clock, bot, k = make()
        gh.set({'date': '2026-12-31', 'stocks': []})
        u.step()
        clock.t = at(9, 20, 20)
        u.step()                                                       # unchanged -> 304
        self.assertEqual(gh.calls, 2)
        gh.set(s1_state())
        clock.t = at(9, 20, 30)
        u.step()
        clock.t = at(9, 21)
        u.step()
        self.assertEqual(len([o for o in k.book if o['trnsTp'] == 'B']), 1)

    def test_stop_command_blocks_entry(self):
        u, api, gh, clock, bot, k = make()
        u.live.d['halted'] = True
        gh.set(s1_state())
        u.step()
        self.assertEqual(k.book, [])
        self.assertIn('STOP is on', bot.msgs[-1])


class Money(unittest.TestCase):
    def test_fund_capped_by_kotak_free_cash(self):
        k = FakeKotak()
        k.cash = 40000.
        u, api, gh, clock, bot, k = make(k)
        gh.set(s1_state())
        u.step()
        self.assertEqual(u.d['rows'][0]['qty'], int(40000*3*.97//101.0))

    def test_spare_lent_to_nifty_only_after_window_and_without_uc_trade(self):
        u, api, gh, clock, bot, k = make(t=at(9, 20))
        self.assertEqual(u.spare(), 0)                                  # UC window still open
        clock.t = at(9, 31)
        self.assertEqual(u.spare(), 100000)                             # no UC today: NIFTY may use it
        u, api, gh, clock, bot, k = make()
        gh.set(s1_state())
        u.step()
        clock.t = at(11, 0)
        self.assertEqual(u.spare(), 0)                                  # UC traded today: not lent

    def test_loss_lowers_fund_profit_above_bar_is_reminded(self):
        u, api, gh, clock, bot, k = make()
        u.d['rows'] += [dict(day='2026-12-29', status='STOP', net_rs=-5000.), dict(day='2026-12-30', status='TARGET', net_rs=8000.)]
        self.assertEqual(u.equity(), 100000)                            # -5k then +8k: refilled, 3k above the bar
        self.assertEqual(u.ledger()[1], {'2026-12-30': 3000.0})
        clock.t = at(15, 32)
        u.step()
        self.assertIn('UC BUY - WITHDRAW PROFIT: Rs 3,000', bot.msgs[-1])


class Split(unittest.TestCase):
    def test_uses_its_share_of_todays_cash(self):
        u, api, gh, clock, bot, k = make()
        u.live.cap = lambda fund: min(fund, 145000/3)                  # Rs 1.45 lakh in Kotak -> Rs 48,333 for UC
        gh.set(s1_state())
        u.step()
        self.assertEqual(u.d['rows'][0]['qty'], int(145000/3*3*.97//101.0))
        clock.t = at(11, 0)
        self.assertEqual(u.spare(), 0)

    def test_spare_is_the_share_not_the_whole_fund(self):
        u, api, gh, clock, bot, k = make(t=at(9, 31))
        u.live.cap = lambda fund: min(fund, 145000/3)
        self.assertAlmostEqual(u.spare(), 145000/3)


class Exit(unittest.TestCase):
    def opened(self):
        u, api, gh, clock, bot, k = make()
        gh.set(s1_state())
        u.step()
        return u, api, gh, clock, bot, k, u.d['rows'][0]

    def test_target_cancels_sl_and_sells(self):
        u, api, gh, clock, bot, k, r = self.opened()
        api.ltp = 106.2
        clock.t = at(9, 24)
        u.step()
        self.assertEqual(r['status'], 'TARGET')
        self.assertEqual(k.book[1]['ordSt'], 'cancelled')
        self.assertEqual(k.net('ABC-EQ', 'MIS'), 0)
        self.assertGreater(r['net_rs'], 0)

    def test_stop_filled_at_kotak_is_counted(self):
        u, api, gh, clock, bot, k, r = self.opened()
        api.ltp = 97.5
        k.market('ABC-EQ', 97.9)
        clock.t = at(9, 40)
        u.step()
        self.assertEqual(r['status'], 'STOP')
        self.assertLess(r['net_rs'], 0)
        self.assertEqual(k.net('ABC-EQ', 'MIS'), 0)

    def test_time_exit_1510(self):
        u, api, gh, clock, bot, k, r = self.opened()
        api.ltp = 102
        clock.t = at(15, 10)
        u.step()
        self.assertEqual(r['status'], 'TIME_EXIT')
        self.assertEqual(k.net('ABC-EQ', 'MIS'), 0)


if __name__ == '__main__':
    unittest.main()
