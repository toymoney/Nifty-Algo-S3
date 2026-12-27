import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
import s3_markets as m
from nifty_options_bot import Bot, IST, bs

def chain(spot,step,expiry,t,shift=0,n=8,base=None,vol=.14):
    """Options priced off spot+shift, so a shifted chain looks cheap against spot."""
    years=(datetime.fromisoformat(expiry).replace(hour=15,minute=30,tzinfo=IST)-t).total_seconds()/31536000
    mid=round(spot/step)*step;out=[]
    for i in range(-n,n+1):
        for side in('CE','PE'):
            k=mid+i*step;p=max(.05,round(bs(spot+shift,k,years,vol,side),2))
            out.append(dict(key=f'{k:g}{side}',strike=float(k),side=side,expiry=expiry,spot=spot,
                market=dict(ltp=p,bid_price=round(p*.998,2),ask_price=round(p*1.002,2),oi=90000,prev_oi=1,volume=9000),greeks=dict(iv=vol*100,delta=.5,gamma=.001,theta=-1,vega=1)))
    return out

class SameRules(unittest.TestCase):
    def test_identical_to_nifty_s3(self):
        found=0
        for shift in(-120,-90,-60,-45,-30,0,30,45,60,90,120):
            for spot in(25010.,25024.9,25025.,25049.,25371.3):
                for day,expiry in((28,'2026-12-29'),(24,'2026-12-29'),(29,'2026-12-29')):
                    t=datetime(2026,12,day,11,7,tzinfo=IST);c=chain(spot,50,expiry,t,shift)
                    with tempfile.TemporaryDirectory() as d:
                        b=Bot(None,d);b.fresh=lambda *a:True;b.valuation_strategy({'date':t.date().isoformat(),'expiry':expiry},c,t);b.executor.shutdown(wait=False)
                        a={(z['key'],z['target']) for z in b.state['trades'] if z['direction']=='UP'}
                    e={(z['key'],z['target']) for z in m.s3_signals(c,expiry,t)};self.assertEqual(a,e);found+=len(a)
        self.assertGreater(found,100)

class FakeAPI:
    def __init__(self,t):self.t=t;self.price={};self.chain_rows={};self.holiday=False
    def candles(self,key,t):return [] if self.holiday else [[(self.t()-timedelta(seconds=90)).isoformat(),1,1,1,1,1,1]]
    def get(self,path,params):
        if 'quotes' in path:return {k:{'instrument_token':k,'depth':{'buy':[{'price':self.price[k][0]}],'sell':[{'price':self.price[k][1]}]}} for k in params['instrument_key'].split(',') if k in self.price}
        return self.chain_rows[params['instrument_key']]

class PaperTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.now=datetime(2026,12,28,11,0,tzinfo=IST);self.mono=1e5
        self.api=FakeAPI(lambda:self.now)
        p=patch.object(m.time,'monotonic',lambda:self.mono);p.start();self.addCleanup(p.stop)
        self.sent=[];self.new()
    def new(self):
        def sleep(s):self.mono+=s;self.now+=timedelta(seconds=s)
        self.x=m.Markets(self.api,self.tmp.name,lambda:self.now,sleep,[]);self.x.send=lambda t:self.sent.append(t) or True
    def u(self,market='SENSEX',spot=85000.,step=100,shift=-150,expiry='2026-12-31',lot=20):
        c=chain(spot,step,expiry,self.now,shift);key=f'I{market}{spot:g}';rows={}
        for o in c:
            r=rows.setdefault(o['strike'],dict(strike_price=o['strike'],expiry=expiry,underlying_spot_price=spot))
            r['call_options' if o['side']=='CE' else 'put_options']=dict(instrument_key=key+o['key'],market_data=o['market'],option_greeks=o['greeks'])
            self.api.price[key+o['key']]=(o['market']['bid_price'],o['market']['ask_price'])
        self.api.chain_rows[key]=list(rows.values())
        v=dict(market=market,name=market,key=key,expiry=expiry,lots={key+o['key']:lot for o in c});self.x.universe.append(v);return v
    def test_every_alert_one_lot_and_money_needed(self):
        self.x.scan(self.u());o=self.x.s['open'];self.assertGreater(len(o),2);self.assertTrue(all(r['lot']==20 for r in o))
        need=sum(r['cost'] for r in o);self.assertAlmostEqual(self.x.money('SENSEX')['need'],need,1)
        self.x.scan(self.x.universe[0]);self.assertEqual(len(self.x.s['open']),len(o))
        r=o[0];self.assertAlmostEqual(r['fill'],r['ask']*1.005,2)
    def test_costs_add_up_and_money_moves(self):
        self.x.scan(self.u());need=self.x.money('SENSEX')['need']
        for r in list(self.x.s['open']):self.api.price[r['key']]=(r['target']+5,r['target']+6)
        self.x.manage();d=self.x.s['closed'];self.assertFalse(self.x.s['open'])
        for r in d:
            self.assertEqual(r['status'],'TARGET');self.assertAlmostEqual(r['net'],(r['exit']-r['fill'])*20-sum(r['costs'].values()),0);self.assertEqual(r['costs']['brokerage'],40);self.assertGreater(r['costs']['gst'],7.2)
        self.assertAlmostEqual(self.x.money('SENSEX')['net'],sum(r['net'] for r in d),1);self.assertEqual(self.x.money('SENSEX')['need'],need)
    def test_stop_and_time_exit(self):
        self.x.scan(self.u());a,b=self.x.s['open'][:2];self.api.price[a['key']]=(a['fill']*.8,1);self.x.manage();self.assertEqual(a['status'],'STOP');self.assertLess(a['net'],-.2*a['cost'])
        self.now=self.now.replace(hour=15,minute=28,second=59);self.x.manage();self.assertNotIn('status',b);self.now=self.now.replace(minute=29,second=0);self.x.manage();self.assertEqual(b['status'],'TIME');self.assertFalse(self.x.s['open'])
    def test_moved_price_is_missed(self):
        u=self.u()
        for k,(b,a) in list(self.api.price.items()):self.api.price[k]=(b*1.1,a*1.1)
        self.x.scan(u);self.assertEqual(self.x.s['open'],[]);self.assertTrue(self.x.s['missed'])
    def test_expiry_day_rule(self):
        self.now=datetime(2026,12,31,14,31,tzinfo=IST);u=self.u();self.x.scan(u);self.assertEqual(self.x.s['open'],[]);self.assertFalse(self.x.calls)
    def test_bse_charge_change(self):
        self.assertEqual((m.exchange_rate('SENSEX','2026-12-31'),m.exchange_rate('SENSEX','2027-01-01'),m.exchange_rate('STOCKS','2027-01-01')),(.000325,.000355,.0003553))
    def test_full_afternoon_loop_sends_one_summary(self):
        self.u();self.u('BANKNIFTY',58000.,100,-160,'2026-12-29',30);self.u('STOCKS',1500.,10,-6,'2026-12-29',500);self.x.load=lambda:None
        self.now=self.now.replace(hour=14,minute=50);self.x.run(m.dt_time(15,40));self.assertEqual(len(self.sent),1);s=self.sent[0]
        for w in('SENSEX','BANKNIFTY','STOCKS','Money needed today','Stocks scanned: 1 of 1'):self.assertIn(w,s)
        self.assertTrue((Path(self.tmp.name)/'2026-12-28.json').exists());self.assertEqual(self.x.s['open']+self.x.s['closed'],[])
        self.new();self.x.load=lambda:None;self.now=self.now.replace(hour=15,minute=33);self.x.run(m.dt_time(15,40));self.assertEqual(len(self.sent),1)
        if os.getenv('SHOW'):print('\n'+s)
    def test_handover_keeps_trades(self):
        self.x.scan(self.u());n=len(self.x.s['open']);self.new();self.assertEqual(len(self.x.s['open']),n)
    def test_holiday_quits_quietly(self):
        self.api.holiday=True;self.x.load=lambda:None;self.now=self.now.replace(hour=9,minute=30);self.x.run(m.dt_time(12,10));self.assertEqual(self.sent,[])
    def test_one_bad_symbol_does_not_stop_others(self):
        self.x.universe.append(dict(market='SENSEX',name='BAD',key='nope',expiry='2026-12-31',lots={}));self.u('BANKNIFTY',58000.,100,-160,'2026-12-29',30);self.x.step();self.assertTrue(self.x.s['open']);self.assertEqual(self.x.errors,1)
    def test_instrument_file(self):
        ms=lambda d:int(datetime(2026,12,d,23,59,59,tzinfo=IST).timestamp()*1000)
        row=lambda key,under,typ,sym,d,seg='NSE_FO',lot=30:dict(segment=seg,instrument_type='CE',underlying_key=under,underlying_type=typ,underlying_symbol=sym,expiry=ms(d),instrument_key=key,lot_size=lot)
        nse=[row('a','NSE_INDEX|Nifty Bank','INDEX','BANKNIFTY',29),row('b','NSE_INDEX|Nifty 50','INDEX','NIFTY',29),row('c','NSE_EQ|1','EQUITY','SBIN',29,lot=750),row('c2','NSE_EQ|1','EQUITY','SBIN',31,lot=9),row('d','NSE_EQ|2','EQUITY','071NSETEST',29),row('old','NSE_EQ|1','EQUITY','SBIN',20)]
        bse=[row('e','BSE_INDEX|SENSEX','INDEX','SENSEX',31,'BSE_FO',20)]
        class R:
            def __init__(s,x):s.content=m.gzip.compress(json.dumps(x).encode())
            def raise_for_status(s):pass
        with patch.object(m.requests,'get',side_effect=lambda u,timeout:R(nse if 'NSE.json' in u else bse)):self.x.load()
        self.assertEqual({u['name']:(u['market'],u['expiry'],u['lots']) for u in self.x.universe},{'BANKNIFTY':('BANKNIFTY','2026-12-29',{'a':30}),'SBIN':('STOCKS','2026-12-29',{'c':750}),'SENSEX':('SENSEX','2026-12-31',{'e':20})})

if __name__=='__main__':unittest.main()
