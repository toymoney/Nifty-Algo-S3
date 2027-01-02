"""Runs the real Kotak SDK against a simulated Kotak server. Skipped where the SDK is not installed."""
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch
from urllib.parse import parse_qs

try:
    import httpx
    from neo_api_client import NeoAPI
except ImportError:
    raise unittest.SkipTest('kotakneoapi not installed')

import kotak_live
from kotak_live import Kotak, KotakLive, NSE_EPOCH, tick
from nifty_options_bot import Bot, IST, stamp

SYM='NIFTY26DEC25000CE'
CSV_HEAD='pSymbol,pTrdSymbol,pExchSeg,pSymbolName,pOptionType,dStrikePrice;,pExpiryDate,lExpiryDate,lLotSize\n'

class Server:
    """Minimal Kotak back end with an order book, positions and a market price."""
    def __init__(self):
        self.orders=[];self.bid=100.;self.ask=100.5;self.n=0;self.refuse=None;self.lost=0;self.dead=False
        self.reject_sl=False;self.liquid=True;self.pos={};self.cash='500000';self.drop_after_accept=False
        e=int(datetime(2026,12,29,14,30,tzinfo=IST).timestamp())-NSE_EPOCH
        old=int(datetime(2027,1,5,14,30,tzinfo=IST).timestamp())-NSE_EPOCH
        row=lambda tok,sym,name,side,x:f'{tok},{sym},nse_fo,{name},{side},2500000,{x},{x},65\n'
        self.csv=CSV_HEAD+row(1,SYM,'NIFTY','CE',e)+row(2,'NIFTY26DEC25000PE','NIFTY','PE',e)+row(3,'NIFTY27105','NIFTY','CE',old)+row(4,'BANKNIFTY26DEC25000CE','BANKNIFTY','CE',e)
    @property
    def net(self):return sum(self.pos.values())
    @net.setter
    def net(self,v):self.pos={SYM:v}
    def match(self):
        for o in self.orders:
            if o['ordSt'] in('complete','rejected','cancelled'):continue
            if o['ordSt']=='trigger pending':
                if self.bid<=float(o['trgPrc']):o['ordSt']='open'
                else:continue
            px=self.ask if o['trnsTp']=='B' else self.bid
            ok=self.liquid and (float(o['prc'])>=px if o['trnsTp']=='B' else float(o['prc'])<=px)
            if ok:
                o.update(ordSt='complete',fldQty=o['qty'],avgPrc=str(px));self.pos[o['trdSym']]=self.pos.get(o['trdSym'],0)+o['qty']*(1 if o['trnsTp']=='B' else -1)
            elif o['vldt']=='IOC':o['ordSt']='cancelled'
    def __call__(self,q):
        u=str(q.url);J=lambda d,c=200:httpx.Response(c,json=d)
        body={k:v[0] for k,v in parse_qs(q.content.decode()).items()} if q.content else {}
        if 'jData' in body:body=json.loads(body['jData'])
        if 'tradeApiLogin' in u:
            ok=json.loads(q.content)['totp']=='123456'
            return J({'data':{'token':'view','sid':'s','ucc':'U'}}) if ok else J({'error':[{'code':'x','message':'Invalid TOTP'}]},401)
        if 'tradeApiValidate' in u:return J({'data':{'token':'trade','sid':'s2','rid':'r','baseUrl':'https://k.test','dataCenter':''}})
        if 'file-paths' in u:return J({'data':{'filesPaths':['https://csv.test/nse_fo.csv']}})
        if self.dead:return J({'stat':'Not_Ok','errMsg':'Invalid session','stCode':100022},403)
        if 'order' in u and ('place' in u or 'rule/ms' in u):
            if self.refuse:return J({'stat':'Not_Ok','emsg':self.refuse,'stCode':1004})
            if self.lost:self.lost-=1;raise httpx.ReadTimeout('x')
            self.n+=1
            o=dict(nOrdNo=str(self.n),GuiOrdId=body['ig'],trdSym=body['ts'],qty=int(body['qt']),prc=body['pr'],trgPrc=body['tp'],
                   trnsTp=body['tt'],vldt=body['rt'],prcTp=body['pt'],prod=body['pc'],fldQty=0,avgPrc='0.00',rejRsn='--',ordSt='trigger pending' if body['pt']=='SL' else 'open')
            if body['pt']=='SL' and self.reject_sl:o.update(ordSt='rejected',rejRsn='RMS')
            self.orders.append(o);self.match()
            if min(self.pos.values(),default=0)<0:raise AssertionError('NAKED SHORT')
            if self.drop_after_accept:self.drop_after_accept=False;raise httpx.ReadTimeout('x')
            return J({'nOrdNo':o['nOrdNo'],'stat':'Ok','stCode':200})
        if 'cancel' in u:
            o=next(o for o in self.orders if o['nOrdNo']==body['on'])
            if o['ordSt']=='complete':return J({'stCode':1021,'errMsg':'order is completed'})
            o['ordSt']='cancelled';return J({'nOrdNo':o['nOrdNo'],'stat':'Ok','stCode':200})
        if 'positions' in u:
            return J({'stat':'ok','stCode':200,'data':[dict(trdSym=k,prod='NRML',flBuyQty=str(v),flSellQty='0',cfBuyQty='0',cfSellQty='0') for k,v in self.pos.items()]}) if self.net else J({'stat':'Not_Ok','errMsg':'No Data','stCode':5203})
        if 'orders' in u:
            self.match();return J({'stat':'Ok','stCode':200,'data':self.orders}) if self.orders else J({'stat':'Not_Ok','errMsg':'No Data','stCode':5203})
        if 'limits' in u:return J({'stat':'Ok','stCode':200,'Net':self.cash})
        raise AssertionError('unexpected '+u)

class LiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.now=datetime(2026,12,28,10,0,tzinfo=IST);self.mono=0.
        p=patch.dict(os.environ,{'LIVE_TRADING':'YES','KOTAK_CONSUMER_KEY':'k','KOTAK_MOBILE':'+91','KOTAK_UCC':'U','KOTAK_MPIN':'1',
            'NEO_SCRIP_CACHE_DIR':self.tmp.name+'/c','NEO_LOG_FILE_ENABLED':'false','TELEGRAM_BOT_TOKEN':'t','TELEGRAM_CHAT_ID':'7','KOTAK_TOTP_SECRET':'','KOTAK_FUND':'13500','KOTAK_FULL_UPTO':'0','KOTAK_MAX_ABOVE':'0.02','KOTAK_WATCH_SECONDS':'0'})
        p.start();self.addCleanup(p.stop)
        p=patch.object(kotak_live.time,'monotonic',lambda:self.mono);p.start();self.addCleanup(p.stop)
        self.srv=Server()
        p=patch('neo_api_client.services.scrip_search.httpx.get',lambda *a,**k:httpx.Response(200,text=self.srv.csv,request=httpx.Request('GET','http://x')));p.start();self.addCleanup(p.stop)
        self.live=self.make()
        self.assertEqual(self.live.k.login('123456'),'')
    def make(self):
        self.bot=Bot(None,self.tmp.name+'/s');self.addCleanup(self.bot.executor.shutdown,False)
        self.bot.algo.quote=lambda key:{'bid':self.srv.bid,'ask':self.srv.ask,'age':1}
        c=NeoAPI(consumer_key='k',transport=httpx.MockTransport(self.srv))
        def sleep(s):self.mono+=s
        return KotakLive(self.bot,Kotak(self.tmp.name+'/sess.json',c),lambda:self.now,sleep)
    def sig(self,**k):
        return [dict(id='a',day='2026-12-28',key='U1',strike=25000.,side=k.get('side','CE'),expiry='2026-12-29',entered=stamp(self.now),target=k.get('target',120.),
            direction=k.get('direction','UP'),features_snapshot={'spot':25010,'market':{'ask_price':k.get('ask',100.5)}})]
    def buy(self):self.live.on_signals(self.sig());return self.live.d['rows'][-1]
    def price(self,b):self.srv.bid,self.srv.ask=b,b+.5
    def texts(self):return ' | '.join(x['text'] for x in self.bot.state['outbox'])
    def go(self,n=6):
        for _ in range(n):self.live.manage()

    def test_entry_places_stop_at_broker(self):
        r=self.buy();self.assertEqual((r['status'],r['qty'],r['fill'],r['stop']),('OPEN',65,100.5,90.45))
        b,s=self.srv.orders;self.assertEqual((b['vldt'],b['prc'],b['prod'],b['trdSym']),('IOC','102.50','NRML',SYM))
        self.assertEqual((s['prcTp'],s['trgPrc'],s['trnsTp'],s['ordSt']),('SL','90.45','S','trigger pending'))
    def test_target_cancels_stop_then_sells_once(self):
        r=self.buy();self.price(121);self.go()
        self.assertEqual((r['status'],r['exit'],self.srv.net),('TARGET',121,0));self.assertEqual(self.srv.orders[1]['ordSt'],'cancelled')
        self.assertEqual(len(self.srv.orders),3);self.assertGreater(r['net_rs'],1300)
    def test_broker_stop_fill_is_recorded(self):
        r=self.buy();self.price(89);self.go()
        self.assertEqual((r['status'],r['exit'],self.srv.net,len(self.srv.orders)),('STOP',89,0,2));self.assertLess(r['net_rs'],0)
    def test_gap_through_stop_limit_is_chased(self):
        r=self.buy();self.price(70);self.go()
        self.assertEqual((r['status'],self.srv.net,r['exit']),('STOP',0,70))
    def test_stop_order_rejected_bot_watches(self):
        self.srv.reject_sl=True;r=self.buy();self.price(95);self.go(2);self.assertEqual(r['status'],'OPEN');self.assertIn('watching the stop itself',self.texts())
        self.price(88);self.go();self.assertEqual((r['status'],self.srv.net),('STOP',0))
    def test_stop_and_target_race_never_goes_short(self):
        r=self.buy();r['exiting']='TARGET';self.price(89);self.srv.match();self.go()
        self.assertEqual((r['status'],self.srv.net),('STOP',0))
    def test_square_off(self):
        r=self.buy();self.now=self.now.replace(hour=15,minute=28,second=59);self.go();self.assertEqual(r['status'],'OPEN')
        self.now=self.now.replace(hour=15,minute=29,second=0);self.go();self.assertEqual((r['status'],self.srv.net),('SQUARE_OFF',0))
        self.live.on_signals(self.sig());self.assertEqual(len(self.live.d['rows']),1)
    def test_expiry_day_exit_by_245(self):
        self.now=datetime(2026,12,29,13,59,59,tzinfo=IST);self.assertEqual(self.live.k.login('123456'),'');self.live.on_signals([dict(self.sig()[0],day='2026-12-29')])
        r=self.live.d['rows'][-1];self.assertEqual(r['status'],'OPEN')
        self.now=self.now.replace(hour=14,minute=43);self.go();self.assertEqual(r['status'],'OPEN')
        self.now=self.now.replace(minute=44,second=0);self.go();self.assertEqual((r['status'],self.srv.net),('SQUARE_OFF',0))
    def test_wide_spread_is_not_bought(self):
        self.srv.bid=97.;self.srv.ask=100.5;self.live.on_signals(self.sig());self.assertEqual(self.srv.orders,[]);self.assertIn('spread too wide: bid 97.00, ask 100.50 (3.5%, limit 3%)',self.texts())
    def test_expiry_day_cutoff(self):
        self.now=datetime(2026,12,29,14,0,tzinfo=IST);self.live.on_signals(self.sig());self.assertEqual(self.srv.orders,[]);self.assertIn('expiry day, after 2 pm',self.texts())
    def test_no_s3_scan_from_2pm_on_expiry_day(self):
        ran=[];b=self.bot;none=lambda *a,**k:None
        b.prepare=lambda t:b.state['days'].setdefault(t.date().isoformat(),{'date':t.date().isoformat(),'expiry':'2026-12-29','diagnostics':{}})
        b.api=type('A',(),{'chain':lambda s,e:[1]})();b.fresh=lambda *a:True
        for n in('monitor','opening_strategy','flush','learning_strategy','s4_strategy'):setattr(b,n,none)
        b.valuation_strategy=lambda d,c,t:ran.append(t.strftime('%d %H:%M'));b.live=self.live
        for d,h,m in((28,14,5),(29,13,59),(29,14,0),(29,14,44),(29,15,10)):
            b.tick(datetime(2026,12,d,h,m,tzinfo=IST))
        self.assertEqual(ran,['28 14:05','29 13:59'])
    def test_empty_account_sends_no_order(self):
        for cash in ('0','-25.5'):
            self.srv.cash=cash;self.live.on_signals(self.sig())
        self.assertEqual((self.srv.orders,self.live.d['rows']),([],[]));self.assertIn('Kotak shows Rs 0 available',self.texts())
    def test_profit_is_set_aside_and_loss_is_not_withdrawn(self):
        r=lambda d,n:dict(day=d,net_rs=n,status='TARGET',qty=65,sold=65,name='x',limit=1)
        self.live.d['rows']=[r('2026-12-23',-500.),r('2026-12-24',900.4),r('2026-12-24',100.),r('2026-12-28',300.)]
        self.assertEqual(self.live.equity(),13500+300)
        self.bot.state['days']['2026-12-28']={}
        self.now=self.now.replace(hour=15,minute=35);self.live.withdrawal();self.assertNotIn('WITHDRAW',self.texts())  # holiday
        self.bot.state['days']['2026-12-28']={'market_seen':True}
        self.now=self.now.replace(hour=15,minute=30);self.live.withdrawal();self.assertNotIn('WITHDRAW',self.texts())
        self.now=self.now.replace(hour=15,minute=31);self.live.withdrawal();self.live.withdrawal()
        x=self.texts();self.assertEqual(x.count('WITHDRAW PROFIT: Rs 500'),1);self.assertNotIn('2026-12-23',x);self.assertNotIn('2026-12-28: Rs',x)
        self.now=datetime(2026,12,29,15,40,tzinfo=IST);self.bot.state['days']['2026-12-29']={'market_seen':True}
        self.live.withdrawal();self.assertIn('WITHDRAW PROFIT: Rs 300',self.texts());self.assertEqual(self.live.equity(),13500)
    def test_profit_refills_fund_before_withdrawal(self):
        self.live.fund=100000.;q=lambda d,n:dict(day=d,net_rs=n,status='TARGET')
        seen=[]
        for d,n in (('2026-12-21',6000.),('2026-12-22',-4000.),('2026-12-23',2000.),('2026-12-24',5000.)):
            self.live.d['rows'].append(q(d,n));self.now=datetime.fromisoformat(d).replace(hour=15,minute=40,tzinfo=IST)
            seen.append(self.live.equity())
        self.now=datetime(2026,12,28,9,30,tzinfo=IST)
        self.assertEqual(seen,[106000,96000,98000,103000]);self.assertEqual(self.live.ledger(),(100000,{'2026-12-21':6000,'2026-12-24':3000}))
    def test_summary_withdrawal_line(self):
        c=dict(brokerage=0,stt=0,gst=0,exchange=0,sebi=0,stamp=0)
        def text(n):
            r=dict(day='2026-12-28',net_rs=n,gross_rs=n,costs=c,status='TARGET',qty=65,sold=65,name='x',fill=1.,signal_ask=1.,exit=1.,group='g')
            self.live.d['rows']=[dict(day='2026-12-24',net_rs=-4000.,status='STOP'),r];return self.live.summary_text([r],[])
        self.assertIn('No withdrawal: the fund is Rs 2000 below Rs 13500',text(2000.));self.assertIn('To withdraw: Rs 1000 (above Rs 13500)',text(5000.))
        self.assertIn('No withdrawal today',text(4000.))
    def lots(self):return [o['qty']//65 for o in self.srv.orders if o['trnsTp']=='B']
    def test_sizes(self):
        self.live.fund=100000;self.live.on_signals(self.sig());self.assertEqual(self.lots(),[7])       # half fund: 50,000 / 6,696
        self.assertEqual(self.live.free(),100000-7*65*100.5)
        self.live.on_signals(self.sig(side='PE')*4);self.assertEqual(self.lots(),[7,8])                # burst: all the money left
        n=len(self.srv.orders);self.live.on_signals(self.sig());self.assertEqual(len(self.srv.orders),n);self.assertIn('free fund is',self.texts())
        self.assertEqual({k:v//65 for k,v in self.srv.pos.items()},{SYM:7,'NIFTY26DEC25000PE':8})
        self.price(121);self.go();self.assertEqual(self.srv.net,0);self.assertGreater(self.live.equity(),117000)
    def test_full_money_up_to_80k_then_half(self):
        self.live.fund=100000.;self.live.full_upto=80000.;one=102.5*65*1.005
        for cash,use in ((10000,10000),(25000,25000),(80000,80000),(80001,40000.5),(88000,44000),(500000,50000)):
            self.srv.cash=str(cash);self.assertEqual(self.live.lots_for(102.5,65,False),int(use//one),cash)
        # 88k: the first alert takes 44k, the second one still counts the 88k and takes the other half
        self.srv.cash='88000';self.live.on_signals(self.sig());spent=self.live.equity()-self.live.free();self.srv.cash=str(88000-spent)
        self.assertEqual(self.live.lots_for(102.5,65,False),6)
    def test_move_tracker_cannot_break_a_trade(self):
        class Bad:
            def watch(self,s):raise ValueError
        self.live.moves=Bad();self.assertEqual(self.buy()['status'],'OPEN')
    def test_separate_control_bot(self):
        got=[];posts=[]
        class R:
            def json(s):return {'ok':True,'result':[{'update_id':5,'message':{'message_id':1,'date':self.now.timestamp(),'text':'status','from':{'id':9},'chat':{'id':9}}}]}
        with patch.dict(os.environ,{'TELEGRAM_CONTROL_TOKEN':'c','TELEGRAM_CONTROL_ID':'9'}),\
             patch.object(kotak_live.requests,'get',lambda u,**k:(got.append(u),R())[1]),patch.object(kotak_live.requests,'post',lambda u,**k:posts.append((u,k['json']))):
            self.live.commands();self.live.private_out()
        self.assertIn('/botc/getUpdates',got[0]);self.assertIn('/botc/sendMessage',posts[0][0]);self.assertEqual(posts[0][1]['chat_id'],'9')
        self.assertIn('logged in: yes',posts[0][1]['text']);self.assertIn('logged in: yes',self.texts());self.assertEqual(len(posts),1)
    def test_code_with_space_and_ignored_code(self):
        self.live.command('123 456');self.assertIn('already logged in',self.texts())
        self.live.k.forget();self.live.command('123 456');self.assertIn('KOTAK logged in',self.texts())
    def test_status_shows_real_kotak_money(self):
        self.srv.cash='60000';self.live.command('STATUS');self.assertIn('Money available at Kotak: Rs 60000\nBar for withdrawals: Rs 13500 (now Rs 13500)',self.texts())
    def test_warm_does_the_slow_reads_early(self):
        calls=[];k=self.live.k
        for n in('orders','funds','load_contracts'):
            real=getattr(k,n);setattr(k,n,lambda real=real,n=n:(calls.append(n),real())[1])
        k.book_day=None;self.live.warm();self.assertEqual(calls,['load_contracts','orders','funds']);self.assertTrue(self.live.is_warm())
        calls.clear();self.live.warm();self.assertEqual(calls,[])            # not again within 25 seconds
        sent=[];real=k.send;k.send=lambda *a,**b:(sent.append(list(calls)),real(*a,**b))[1]
        self.live.on_signals(self.sig());self.assertEqual(sent[0],[])         # nothing slow before the order
        r=self.live.d['rows'][-1];self.assertEqual(r['status'],'OPEN');self.assertIn('delay',r);self.assertFalse(self.live.is_warm())
        self.live.warm_try=None;calls.clear();self.live.warm();self.assertEqual(calls,[])   # an open trade comes first
    def test_cold_or_dead_session_is_still_checked(self):
        self.srv.dead=True;self.live.warm_try=None
        with self.assertRaises(kotak_live.Unknown):self.live.warm()
        self.assertFalse(self.live.is_warm());self.live.on_signals(self.sig());self.assertEqual(self.srv.orders,[]);self.assertIn('session not working',self.texts())
    def test_warm_cash_is_the_cash_limit(self):
        self.live.fund=100000.;self.live.full_upto=80000.;self.srv.cash='10000';self.live.warm();self.assertEqual(self.live.lots_for(100.,65,False),1)
    def watch(self,prices):
        """5% / 10 seconds, with one ask price per look."""
        self.live.max_above=.05;self.live.watch_seconds=10;seen=[];real=self.live.look
        def look(key,limit):
            self.srv.ask=prices[min(len(seen),len(prices)-1)];self.srv.bid=self.srv.ask-.5;seen.append(self.mono);return real(key,limit)
        self.live.look=look;self.live.on_signals(self.sig());return seen
    def test_price_comes_back_within_10_seconds(self):
        ask=float(self.sig()[0]['features_snapshot']['market']['ask_price'])
        seen=self.watch([ask*1.08]*6+[ask*1.04]);r=self.live.d['rows'][-1]
        self.assertEqual((len(seen),r['status']),(7,'OPEN'));self.assertAlmostEqual(r['limit'],tick(ask*1.05));self.assertAlmostEqual(r['delay'],3.0)
        self.assertNotIn('not taken',self.texts())
    def test_price_stays_away_for_10_seconds(self):
        ask=float(self.sig()[0]['features_snapshot']['market']['ask_price'])
        seen=self.watch([ask*1.08]);self.assertEqual(self.srv.orders,[]);self.assertLessEqual(seen[-1]-seen[0],10.5);self.assertGreater(len(seen),15)
        self.assertEqual(self.texts().count('not taken'),1)
    def test_unfilled_order_is_tried_again_but_never_twice_bought(self):
        ask=float(self.sig()[0]['features_snapshot']['market']['ask_price']);n=[];real=self.live.k.send
        def send(*a,**b):
            n.append(1);self.srv.liquid=len(n)>1;return real(*a,**b)
        self.live.k.send=send;self.watch([ask]);rows=self.live.d['rows']
        self.assertEqual([r['status'] for r in rows],['NOT_FILLED','OPEN']);self.assertEqual(self.srv.net,rows[-1]['qty'])
    def test_unfilled_gives_up_after_three(self):
        ask=float(self.sig()[0]['features_snapshot']['market']['ask_price']);self.srv.liquid=False;self.watch([ask])
        self.assertEqual([r['status'] for r in self.live.d['rows']],['NOT_FILLED']*3);self.assertIn('found no seller',self.texts())
    def test_refused_or_unclear_order_is_never_repeated(self):
        ask=float(self.sig()[0]['features_snapshot']['market']['ask_price']);self.srv.refuse='margin short';self.watch([ask]);self.assertEqual(len(self.live.d['rows']),1)
    def test_unconfirmed_order_is_never_repeated(self):
        ask=float(self.sig()[0]['features_snapshot']['market']['ask_price']);self.live.settle=lambda *a,**k:None;self.watch([ask])
        self.assertEqual((len(self.live.d['rows']),self.live.d['halted']),(1,True))
    def test_uc_fund_lent_to_nifty_on_no_uc_day(self):
        self.live.fund=100000.;self.live.full_upto=80000.;self.srv.cash='500000'
        base=self.live.lots_for(100.,65,True)
        class UC:
            def __init__(s,x):s.x=x
            def spare(s):return s.x
        self.live.uc=UC(100000.)
        self.assertEqual(self.live.lots_for(100.,65,True),int(200000//(100*65*1.005)))   # up to Rs 2 lakh
        self.assertGreater(self.live.lots_for(100.,65,True),base)
        self.live.uc=UC(0.)
        self.assertEqual(self.live.lots_for(100.,65,True),base)                           # UC traded: back to Rs 1 lakh
        self.srv.cash='120000';self.live.uc=UC(100000.)
        self.assertEqual(self.live.lots_for(100.,65,True),int(120000//(100*65*1.005)))   # never beyond Kotak's real cash
    def test_cash_below_3_lakh_is_split_in_three(self):
        self.live.fund=100000.;self.live.full_upto=80000.;self.srv.cash='145000'
        class Part:
            def __init__(s,x):s.x=x
            def spare(s):return s.x
        self.live.uc=Part(0.);self.live.short=object()
        one=100*65*1.005
        self.assertEqual(self.live.d['day_cash'] if 'day_cash' in self.live.d else None, None)
        self.assertEqual(self.live.lots_for(100.,65,True),int(145000/3//one))             # Rs 48,333 each, not the full Rs 1 lakh
        self.assertEqual(self.live.d['day_cash'][self.live.today()],145000.)
        self.srv.cash='60000'                                                             # later in the day cash is lower: share stays fixed,
        self.assertEqual(self.live.lots_for(100.,65,True),int(48333//one))                 # Kotak's real cash still caps it
        self.live.uc=Part(145000/3)                                                       # no UC today: NIFTY also gets UC's share
        self.assertEqual(self.live.lots_for(100.,65,True),int(60000//one))
        self.srv.cash='500000'
        self.assertEqual(self.live.lots_for(100.,65,True),int(2*145000/3//one))
    def test_three_together_is_half_fund_nearest_atm(self):
        self.live.fund=100000;z=self.sig()[0];far=dict(z,strike=25200.);self.live.on_signals([far,z,dict(z,strike=24800.)]);self.assertEqual(self.lots(),[7]);self.assertEqual(self.srv.orders[0]['trdSym'],SYM)
    def test_kotak_balance_caps_size(self):
        self.live.fund=100000;self.srv.cash='14000';self.live.on_signals(self.sig()*5);self.assertEqual(self.lots(),[2])
    def test_big_trade_is_split_and_counts_as_one_stop(self):
        self.live.fund=100000;self.live.freeze=200;self.live.on_signals(self.sig()*5);self.assertEqual(self.lots(),[3,3,3,3,2]);self.assertEqual(self.srv.net,14*65)
        self.price(89);self.go();self.assertEqual(self.srv.net,0);self.assertEqual(self.live.stops_today(),1);self.assertEqual(len(self.srv.orders),10)
    def test_split_trade_exits_at_target_without_short(self):
        self.live.fund=100000;self.live.freeze=200;self.live.on_signals(self.sig()*5);self.price(121);self.go();self.assertEqual(self.srv.net,0);self.assertTrue(all(r['status']=='TARGET' for r in self.live.d['rows']))
    def test_three_stops_end_the_day(self):
        self.live.fund=200000
        for i in range(3):
            self.price(100);self.live.on_signals(self.sig());self.price(89);self.go()
        self.price(100);n=len(self.srv.orders);self.live.on_signals(self.sig());self.assertEqual(len(self.srv.orders),n);self.assertIn('3 stop-losses hit today',self.texts())
        self.now+=timedelta(days=1);self.live.on_signals([dict(self.sig()[0],day='2026-12-29')]);self.assertGreater(len(self.srv.orders),n)
    def test_summary_once_with_fund(self):
        self.live.brokerage=20;self.buy();self.price(121);self.go();self.live.summary();self.assertNotIn('SUMMARY',self.texts())
        self.now=self.now.replace(hour=15,minute=31);self.live.summary();self.live.summary();x=self.texts();self.assertEqual(x.count('LIVE SUMMARY'),1)
        r=self.live.d['rows'][0];self.assertAlmostEqual(r['net_rs'],r['gross_rs']-sum(r['costs'].values()),1);self.assertEqual(r['costs']['brokerage'],40)
        self.assertIn(f'now Rs {13500+r["net_rs"]:.0f}',x)
    def test_unfilled_ioc_leaves_nothing(self):
        self.srv.liquid=False;r=self.buy();self.assertEqual(r['status'],'NOT_FILLED');self.assertEqual(len(self.srv.orders),1)
    def test_refused_order(self):
        self.srv.refuse='Insufficient balance.';r=self.buy();self.assertEqual(r['status'],'NOT_FILLED');self.assertIn('Insufficient balance',self.texts());self.assertFalse(self.live.d['halted'])
    def test_timeout_but_order_filled_is_found_by_tag(self):
        self.srv.drop_after_accept=True;r=self.buy();self.assertEqual((r['status'],self.srv.net),('OPEN',65));self.assertEqual(len(self.srv.orders),2)
    def test_timeout_and_never_arrived_halts_then_clears(self):
        self.srv.lost=1;r=self.buy();self.assertEqual(r['status'],'ENTERING');self.assertTrue(self.live.d['halted']);self.assertEqual(self.srv.orders,[])
        self.now+=timedelta(minutes=3);self.go(1);self.assertEqual(r['status'],'NOT_FILLED')
    def test_sell_timeout_not_sold_twice(self):
        r=self.buy();self.price(121);real=self.live.k.send
        def send(*a,**k):self.srv.drop_after_accept=True;return real(*a,**k)
        self.live.k.send=send;self.go(1);self.live.k.send=real;self.go()
        self.assertEqual((r['status'],self.srv.net,len(self.srv.orders)),('TARGET',0,3))
    def test_illiquid_exit_keeps_trying(self):
        r=self.buy();self.price(121);self.srv.liquid=False;self.go(2);self.assertEqual(r['status'],'OPEN');self.srv.liquid=True;self.go();self.assertEqual((r['status'],self.srv.net),('TARGET',0))
    def test_manual_close_in_app(self):
        r=self.buy();self.srv.net=0;self.price(121);self.go();self.assertEqual(r['status'],'CLOSED_ELSEWHERE');self.assertNotIn('net_rs',r);self.assertEqual(self.srv.net,0)
    def test_restart_keeps_position_and_session(self):
        self.buy();self.live=self.make();self.assertTrue(self.live.k.ready);self.price(121);self.go();self.assertEqual(self.live.d['rows'][0]['status'],'TARGET')
    def test_expired_session_blocks_entry(self):
        self.srv.dead=True;self.live.on_signals(self.sig());self.assertEqual(self.live.d['rows'],[]);self.assertFalse(self.live.k.ready)
    def test_expired_session_with_open_trade(self):
        r=self.buy();self.srv.dead=True;self.go(5);self.assertFalse(self.live.k.ready);self.assertIn('not answering',self.texts());self.srv.dead=False
        self.live.command('123456');self.price(121);self.go();self.assertEqual(r['status'],'TARGET')
    def test_dry_run_sends_nothing(self):
        self.live.armed=False;r=self.buy();self.assertEqual((r['status'],self.srv.orders),('DRY',[]))
    def test_bad_signals_not_bought(self):
        for k in(dict(ask=90.),dict(target=105.),dict(direction='DOWN')):self.live.on_signals(self.sig(**k));self.assertEqual(self.srv.orders,[])
    def test_wrong_expiry_or_index_never_chosen(self):
        self.assertEqual(self.live.k.contract('2026-12-29',25000,'CE')['symbol'],SYM)
        self.assertEqual(self.live.k.contract('2027-01-05',25000,'CE')['symbol'],'NIFTY27105')
        with self.assertRaises(kotak_live.Unknown):self.live.k.contract('2026-12-22',25000,'CE')
    def test_stop_command(self):
        r=self.buy();self.live.command('STOP');self.go();self.assertEqual((r['status'],self.srv.net),('MANUAL_STOP',0))
        self.live.on_signals(self.sig());self.assertEqual(len(self.live.d['rows']),1);self.live.command('START');self.assertFalse(self.live.d['halted'])
    def test_only_owner_private_chat_can_command(self):
        def msg(i,frm,chat,t='STOP'):return dict(update_id=i,message=dict(message_id=i,date=self.now.timestamp(),text=t,**{'from':{'id':frm},'chat':{'id':chat}}))
        class R:
            def json(s):return {'ok':True,'result':u}
        with patch.object(kotak_live.requests,'get',return_value=R()):
            u=[msg(1,9,9),msg(2,9,7),msg(3,7,-5)];self.live.commands();self.assertFalse(self.live.d['halted'])
            u=[msg(4,7,7)];self.live.commands();self.assertTrue(self.live.d['halted'])
    def test_login_lockout_and_no_secret_in_state(self):
        self.live.k.forget()
        for _ in range(5):self.live.command('000000')
        self.assertEqual(self.texts().count('login failed'),3)
        self.live.tries=0;self.live.command('123456');self.assertTrue(self.live.k.ready)
        self.assertNotIn('trade',json.dumps(self.bot.state['kotak_live']));self.assertEqual(os.stat(self.tmp.name+'/sess.json').st_mode&0o777,0o600)
    def test_leftover_from_yesterday(self):
        r=self.buy();self.now+=timedelta(days=1);self.go();self.assertEqual(r['status'],'CHECK');self.assertTrue(self.live.d['halted'])
    def test_bot_tick_sends_s3_signal_to_kotak_and_loop_exits_it(self):
        b=self.bot;b.live=self.live;day={'date':'2026-12-28','diagnostics':{},'expiry':'2026-12-29'}
        class A:
            chain=lambda s,e:[{'key':'x','spot':25000}]
        b.api=A();z=self.sig()[0];z.update(strategy='S3',shadow=False,status='OPEN')
        self.now=self.now.replace(microsecond=0)
        with patch.object(b,'prepare',return_value=day),patch.object(b,'fresh',return_value=True),patch.object(b,'monitor'),patch.object(b,'opening_strategy'),\
             patch.object(b,'valuation_strategy',side_effect=lambda *a:b.state['trades'].append(z)),patch.object(b,'flush'),patch.object(b,'learning_strategy'),patch.object(b,'s4_strategy'),\
             patch.object(b.algo,'on_signals') as paper,patch.object(self.live,'commands'),patch.object(b.algo,'sleep',side_effect=lambda s:setattr(self,'mono',self.mono+s)):
            b.tick(self.now);paper.assert_not_called();self.assertEqual(self.srv.net,65)
            self.price(121);b.algo.wait(30)
        self.assertEqual((self.live.d['rows'][0]['status'],self.srv.net),('TARGET',0))
    def test_tick(self):self.assertEqual((tick(102.51),tick(90.45),tick(.07,True)),(102.5,90.45,.1))

if __name__=='__main__':unittest.main()
