"""Order-win gap-up short: rules, sizing, half booking, stops and the Kotak order flow (simulated)."""
import os
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from order_short import OrderShort, prev_session_close  # noqa: E402
from s3_algo import IST  # noqa: E402

DAY = datetime(2026, 12, 30, tzinfo=IST)          # a Wednesday


def at(h, m, s=0):
    return DAY.replace(hour=h, minute=m, second=s)


class Clock:
    def __init__(self, t): self.t = t
    def __call__(self): return self.t


class Api:
    """Upstox: 5-minute candles and quotes per instrument key."""
    def __init__(self):
        self.candles, self.quotes = {}, {}

    def get(self, path, params=None):
        if 'historical-candle/intraday' in path:
            key = next(k for k in self.candles if k.replace('|', '%7C') in path)
            return {'candles': self.candles[key]}
        key = params['instrument_key']
        return {key.replace('|', ':'): self.quotes[key]}

    def set(self, key, prev, bars, ltp, spread=.1):
        self.candles[key] = [[at(9, 15+5*i).isoformat(), *b] for i, b in enumerate(bars)]
        self.price(key, prev, ltp, spread)

    def price(self, key, prev, ltp, spread=.1):
        self.quotes[key] = {'last_price': ltp, 'net_change': ltp-prev,
                            'depth': {'buy': [{'price': ltp-spread/2}], 'sell': [{'price': ltp+spread/2}]}}


class Bot:
    def __init__(self, api):
        self.state, self.api, self.msgs = {}, api, []
    def emit(self, i, text): self.msgs.append(text)
    def save(self): pass


class Client:
    def __init__(self, scrips): self.scrips = scrips
    def search_scrip(self, exchange_segment, symbol):
        return [x for x in self.scrips if x['pTrdSymbol'].split('-')[0] == symbol]


class FakeKotak:
    """Order book with IOC limits that fill at their price and SL orders that wait for a trigger."""
    def __init__(self, scrips):
        self.c, self.ready, self.why, self.cash = Client(scrips), True, '', 500000.
        self.book, self.pos, self.n, self.last = [], {}, 0, {}

    def reason(self, r): return 'x'
    def funds(self): return self.cash
    def orders(self): return self.book

    def send(self, symbol, side, qty, price, tag, kind='L', trigger='0', validity='IOC', segment='nse_fo', product=None):
        assert segment == 'nse_cm' and product == 'MIS'
        self.n += 1
        o = dict(nOrdNo=str(self.n), GuiOrdId=tag, trdSym=symbol, trnsTp=side, qty=qty, prc=price, trg=float(trigger),
                 kind=kind, ordSt='trigger pending' if kind == 'SL' else 'complete', fldQty=0 if kind == 'SL' else qty, avgPrc=price)
        self.book.append(o)
        if kind != 'SL':
            self.pos[symbol] = self.pos.get(symbol, 0)+(qty if side == 'B' else -qty)
        return o['nOrdNo']

    def market(self, symbol, ltp):
        for o in self.book:
            if o['trdSym'] == symbol and o['ordSt'] == 'trigger pending' and ltp >= o['trg']:
                o.update(ordSt='complete', fldQty=o['qty'], avgPrc=ltp)
                self.pos[symbol] = self.pos.get(symbol, 0)+o['qty']

    def cancel(self, number):
        for o in self.book:
            if o['nOrdNo'] == number and o['ordSt'] == 'trigger pending':
                o['ordSt'] = 'cancelled'

    def net(self, symbol, product=None): return self.pos.get(symbol, 0)


class Live:
    def __init__(self, k): self.k, self.d = k, {'halted': False}
    def settle(self, number, tag, seconds=8):
        return next((o for o in self.k.book if o['nOrdNo'] == number or (tag and o['GuiOrdId'] == tag)), None)
    def find(self, number=None, tag=None): return self.settle(number, tag)


SCRIPS = [{'pTrdSymbol': 'ABC-EQ', 'pSymbol': '11', 'pISIN': 'INE000A01011'},
          {'pTrdSymbol': 'XYZ-EQ', 'pSymbol': '12', 'pISIN': 'INE000B01011'},
          {'pTrdSymbol': 'SME-BE', 'pSymbol': '13', 'pISIN': 'INE000C01011'}]
KA, KX = 'NSE_EQ|INE000A01011', 'NSE_EQ|INE000B01011'
GOOD = [(104, 105, 103, 104, 50000), (104, 104.5, 102.5, 103, 30000), (103, 103.5, 102, 102.5, 20000)]


def make(live_env='NO', t=None):
    api, clock = Api(), Clock(t or at(9, 31))
    bot, k = Bot(api), FakeKotak(SCRIPS)
    with patch.dict(os.environ, {'ORDER_SHORT_LIVE': live_env, 'ORDER_SHORT_FUND': '100000', 'ORDER_SHORT_LEVERAGE': '3'}):
        s = OrderShort(bot, Live(k), clock=clock)
    return s, api, clock, bot, k


class Rules(unittest.TestCase):
    def test_previous_close_skips_weekend(self):
        monday = datetime(2026, 12, 28, 9, 0, tzinfo=IST)
        self.assertEqual(prev_session_close(monday), datetime(2026, 12, 25, 15, 30, tzinfo=IST))

    def test_candidates_only_outside_market_hours(self):
        s, *_ = make(t=at(9, 16))
        s.nse_filings = lambda a, b: [{'symbol': 'ABC', 'filed': '29-Dec-2026 19:05:00'},     # last evening: yes
                                      {'symbol': 'OLD', 'filed': '29-Dec-2026 11:00:00'},     # during market: no
                                      {'symbol': 'XYZ', 'filed': '30-Dec-2026 08:10:00'}]     # this morning: yes
        s.queue_filings = lambda: []
        s.load_candidates()
        self.assertEqual(sorted(s.day()['candidates']), ['ABC', 'XYZ'])
        self.assertIn('watchlist', s.bot.msgs[-1])

    def test_go_and_size(self):
        s, api, *_ = make()
        api.set(KA, prev=100, bars=GOOD, ltp=102.5)
        s.day()['candidates'] = {'ABC': '29-Dec 19:05'}
        s.decide()
        r = s.d['rows'][0]
        self.assertEqual(r['status'], 'OPEN')
        self.assertEqual(r['qty'], int(300000//(102.5-.05)))          # fund x 3 at the bid
        self.assertAlmostEqual(r['fill'], 102.45, places=2)             # dry run: filled at the bid
        self.assertAlmostEqual(r['stop'], 105.55, places=2)            # +3%, rounded up to the tick
        self.assertIn('SHORT', s.bot.msgs[0])

    def test_skips(self):
        s, api, *_ = make()
        api.set(KA, prev=100, bars=[(101, 102, 100.5, 101, 5e4)]+GOOD[1:], ltp=101)        # gap +1%
        rising = [GOOD[0], (104, 104.5, 102.5, 103, 60000), GOOD[2]]
        api.set(KX, prev=100, bars=rising, ltp=103)
        s.day()['candidates'] = {'ABC': '', 'XYZ': '', 'SME': ''}
        s.decide()
        text = s.bot.msgs[0]
        self.assertIn('ABC: SKIP - opened +1.0%', text)
        self.assertIn('XYZ: SKIP - volume rising', text)
        self.assertIn('SME: SKIP - not EQ series', text)
        self.assertEqual(s.d['rows'], [])

    def test_two_signals_split_money(self):
        s, api, *_ = make()
        api.set(KA, prev=100, bars=GOOD, ltp=102.5)
        api.set(KX, prev=100, bars=GOOD, ltp=102.5)
        s.day()['candidates'] = {'ABC': '', 'XYZ': ''}
        s.decide()
        self.assertEqual([r['qty'] for r in s.d['rows']], [int(150000//102.45)]*2)

    def test_waits_for_the_925_candle(self):
        s, api, clock, *_ = make()
        api.set(KA, prev=100, bars=GOOD[:2], ltp=102.5)
        s.day()['candidates'] = {'ABC': ''}
        s.decide()
        self.assertFalse(s.day()['decided'])
        api.set(KA, prev=100, bars=GOOD, ltp=102.5)
        clock.t = at(9, 31, 30)
        s.decide()
        self.assertEqual(s.d['rows'][0]['status'], 'OPEN')


class DryRun(unittest.TestCase):
    def setUp(self):
        self.s, self.api, self.clock, self.bot, _ = make()
        self.api.set(KA, prev=100, bars=GOOD, ltp=102.5)
        self.s.day()['candidates'] = {'ABC': ''}
        self.s.decide()
        self.r = self.s.d['rows'][0]

    def move(self, ltp, t=None):
        self.api.price(KA, 100, ltp)
        if t:
            self.clock.t = t
        self.s.manage()

    def test_half_then_stop_at_entry(self):
        fill = self.r['fill']
        self.move(fill*.988, at(10, 0))
        self.assertTrue(self.r['half'])
        self.assertEqual(self.r['bought'], self.r['qty']//2)
        self.assertAlmostEqual(self.r['stop'], round(fill, 2), delta=.05)
        self.move(fill+.2, at(11, 0))
        self.assertEqual(self.r['status'], 'BE_STOP')
        self.assertGreater(self.r['net_rs'], 0)                         # half booked pays for the scratch
        self.assertEqual(self.s.d['consec_stops'], 0)

    def test_two_stops_in_a_row_pause_until_start(self):
        self.move(self.r['fill']*1.035, at(9, 45))
        self.assertEqual(self.r['status'], 'STOP')
        self.assertLess(self.r['net_rs'], -8000)                        # about 3% of Rs 3 lakh
        self.s.d['consec_stops'] = 1
        self.s.close(dict(self.r, status='OPEN', exiting='STOP', net_rs=None))
        self.assertTrue(self.s.d['halted'])
        self.assertIn('2 stop-losses in a row', self.s.blocked())
        self.s.start()
        self.assertEqual(self.s.blocked(), '')

    def test_time_exit(self):
        self.move(self.r['fill']*.995, at(15, 10))
        self.assertEqual(self.r['status'], 'TIME_EXIT')

    def test_manual_stop_closes(self):
        self.s.live.d['halted'] = True
        self.move(self.r['fill'], at(12, 0))
        self.assertEqual(self.r['status'], 'MANUAL_STOP')

    def test_withdrawal_next_day(self):
        self.move(self.r['fill']*.97, at(10, 0))                       # half at -1%
        self.move(self.r['fill']*.95, at(15, 10))                      # rest at 3:10
        self.assertGreater(self.s.equity(), 100000)
        self.clock.t = at(15, 32)+timedelta(days=1)
        self.s.withdrawal()
        self.assertIn('WITHDRAW PROFIT', self.bot.msgs[-1])


class Split(unittest.TestCase):
    def test_short_uses_its_share_of_todays_cash(self):
        s, api, clock, bot, k = make('YES')
        s.live.cap = lambda fund: min(fund, 145000/3)
        k.cash = 10**7 if hasattr(k, 'cash') else None
        self.assertEqual(s.size(100., 1), int(min(145000/3*3, s.k.funds()*3*.95)//100))


class LiveOrders(unittest.TestCase):
    def test_full_order_flow(self):
        s, api, clock, bot, k = make('YES')
        api.set(KA, prev=100, bars=GOOD, ltp=102.5)
        s.day()['candidates'] = {'ABC': ''}
        s.decide()
        r = s.d['rows'][0]
        self.assertEqual(k.pos['ABC-EQ'], -r['qty'])                    # short at Kotak
        sl = [o for o in k.book if o['kind'] == 'SL']
        self.assertEqual(len(sl), 1)
        self.assertEqual(sl[0]['qty'], r['qty'])
        # price falls 1.2%: half bought back, old SL cancelled, new SL at entry for the rest
        api.price(KA, 100, r['fill']*.988)
        clock.t = at(10, 5)
        s.manage()
        self.assertTrue(r['half'])
        self.assertEqual(sl[0]['ordSt'], 'cancelled')
        new = [o for o in k.book if o['kind'] == 'SL' and o['ordSt'] == 'trigger pending']
        self.assertEqual(len(new), 1)
        self.assertEqual(new[0]['qty'], r['qty']-r['bought'])
        self.assertAlmostEqual(new[0]['trg'], round(r['fill'], 2), delta=.05)
        # 3:10 exit: SL cancelled, the rest bought back, nothing left short
        api.price(KA, 100, r['fill']*.97)
        clock.t = at(15, 10)
        s.manage()
        self.assertEqual(r['status'], 'TIME_EXIT')
        self.assertEqual(k.pos['ABC-EQ'], 0)
        self.assertEqual(new[0]['ordSt'], 'cancelled')

    def test_kotak_stop_fills(self):
        s, api, clock, bot, k = make('YES')
        api.set(KA, prev=100, bars=GOOD, ltp=102.5)
        s.day()['candidates'] = {'ABC': ''}
        s.decide()
        r = s.d['rows'][0]
        k.market('ABC-EQ', r['stop']+.1)                                # the resting SL order fills at Kotak
        clock.t = at(9, 50)
        s.manage()
        self.assertEqual(r['status'], 'STOP')
        self.assertEqual(k.pos['ABC-EQ'], 0)

    def test_not_logged_in_blocks(self):
        s, api, clock, bot, k = make('YES')
        k.ready = False
        api.set(KA, prev=100, bars=GOOD, ltp=102.5)
        s.day()['candidates'] = {'ABC': ''}
        s.decide()
        self.assertEqual(s.d['rows'], [])
        self.assertIn('not logged in', bot.msgs[0])


if __name__ == '__main__':
    unittest.main()
