import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch
from nifty_options_bot import Bot, IST, stamp
from s3_algo import charges, LOT

T=datetime(2026,12,28,10,0,0,tzinfo=IST)

class API:
    """Plays back (bid, ask, age) quotes."""
    def __init__(self):self.quotes=[];self.bot=None;self.now=T
    def get(self,path,params=None):
        assert path=='/v2/market-quote/quotes'
        bid,ask,age=self.quotes.pop(0) if len(self.quotes)>1 else self.quotes[0]
        return {'NSE_FO:X':{'instrument_token':params['instrument_key'],
            'last_trade_time':str(int((self.now.timestamp()-age)*1000)),
            'depth':{'buy':[{'price':bid}],'sell':[{'price':ask}]}}}

class S3AlgoTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.api=API()
        self.bot=Bot(self.api,self.tmp.name);self.a=self.bot.algo
        self.a.clock=lambda:self.api.now
        def sleep(s):self.api.now+=timedelta(seconds=s)
        self.a.sleep=sleep
    def tearDown(self):
        self.bot.executor.shutdown(wait=False);self.tmp.cleanup()
    def signal(self,strike=25000,ask=100.,target=118.,direction='UP',n=''):
        return dict(id=f's{strike}{direction}{n}',day=self.api.now.date().isoformat(),key=f'K{strike}',strike=strike,side='CE',
            expiry='2026-12-29',entered=stamp(self.api.now),target=target,direction=direction,
            features_snapshot={'spot':25010,'market':{'ask_price':ask}})
    def enter(self,**k):
        self.api.quotes=[(99.5,100,1)];self.a.on_signals([self.signal(**k)]);return self.a.rows[-1]
    def test_fill_then_target(self):
        r=self.enter();self.assertEqual((r['status'],r['fill'],r['stop']),('OPEN',100,90))
        self.api.quotes=[(130,131,1)];self.a.manage()
        self.assertEqual((r['status'],r['exit']),('TARGET',118))
        self.assertAlmostEqual(r['net_rs'],18*LOT-charges(100,118),1)
        self.assertEqual(len(self.bot.state['outbox']),2)
    def test_moved_price_is_missed_not_filled(self):
        self.api.quotes=[(99,100,1),(108,109,1)];self.a.on_signals([self.signal()])
        self.assertEqual((self.a.rows[0]['status'],self.a.rows[0]['reason']),('MISSED','price already moved'))
        self.assertEqual(self.bot.state['outbox'],[])
    def test_stale_quote_rejected(self):
        self.api.quotes=[(99,100,40)];self.a.on_signals([self.signal()])
        self.assertEqual(self.a.rows[0]['reason'],'live quote too old')
    def test_stop_uses_real_bid(self):
        r=self.enter();self.api.quotes=[(80,81,1)];self.a.manage()
        self.assertEqual((r['status'],r['exit']),('STOP',80));self.assertLess(r['net_pct'],-20)
    def test_one_position_nearest_atm_and_no_sells(self):
        self.api.quotes=[(99.5,100,1)]
        self.a.on_signals([self.signal(25200),self.signal(25000),self.signal(25050,direction='DOWN')])
        self.a.on_signals([self.signal(25100)])
        self.assertEqual([r['strike'] for r in self.a.rows],[25000])
    def test_two_losses_stop_the_day(self):
        for n in 'ab':
            self.enter(n=n);self.api.quotes=[(85,86,1)];self.a.manage()
        self.api.quotes=[(99.5,100,1)];self.a.on_signals([self.signal(n='c')])
        self.assertEqual(len(self.a.rows),2)
    def test_square_off_and_no_late_entry(self):
        r=self.enter();self.api.now=T.replace(hour=15,minute=28);self.a.manage();self.assertEqual(r['status'],'OPEN')
        self.api.now=T.replace(hour=15,minute=29);self.a.manage();self.assertEqual(r['status'],'SQUARE_OFF')
        self.api.now=T.replace(day=29,hour=14,minute=31);self.a.on_signals([self.signal(n='z')]);self.assertEqual(len(self.a.rows),1)
    def test_overnight_position_is_unverified_and_uncounted(self):
        r=self.enter();self.api.now=T+timedelta(days=1);self.a.manage()
        self.assertEqual(r['status'],'UNVERIFIED');self.assertNotIn('net_pct',r)
    def test_restart_keeps_position(self):
        self.enter();b=Bot(self.api,self.tmp.name)
        self.assertEqual(b.algo.open_row()['fill'],100);b.executor.shutdown(wait=False)
    def test_verdicts(self):
        def fill(v):
            self.a.rows[:]=[dict(day=f'2026-12-{d+1:02d}',strike=1,side='CE',status='X',fill=1,exit=1,net_rs=1,net_pct=v(d,i)) for d in range(10) for i in range(3)]
            return self.a.report('2026-12-31')[-1]
        self.assertIn('PASS',fill(lambda d,i:5+d%3));self.assertIn('FAIL',fill(lambda d,i:-3+d%3))
        self.assertIn('NOT PROVEN',fill(lambda d,i:20 if d==0 else -1))
    def test_algo_error_does_not_block_other_strategies(self):
        chain=[{'key':'x','spot':25000}];day={'date':T.date().isoformat(),'diagnostics':{},'expiry':'2026-12-29'}
        b=self.bot;self.api.chain=lambda e:chain
        with patch.object(b,'prepare',return_value=day),patch.object(b,'fresh',return_value=True),patch.object(b,'monitor'),\
             patch.object(b,'opening_strategy'),patch.object(b,'valuation_strategy'),patch.object(b,'flush'),\
             patch.object(b,'learning_strategy') as s1,patch.object(b,'s4_strategy') as s4,\
             patch.object(b.algo,'on_signals',side_effect=RuntimeError('x')):
            b.tick(T)
        s1.assert_called_once();s4.assert_called_once();self.assertIn('S3_algo',day['diagnostics'])

if __name__=='__main__':unittest.main()
