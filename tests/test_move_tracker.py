import tempfile
import time
import unittest
from datetime import datetime, timedelta

from move_tracker import IST, MoveTracker


class MoveTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.s=0.;self.start=datetime(2026,12,28,10,0,tzinfo=IST);self.price=None
        self.m=MoveTracker(self.tmp.name+'/m.jsonl','t',fetch=lambda keys:{k:self.price for k in keys} if self.price else {},
            clock=lambda:self.start+timedelta(seconds=self.s),mono=lambda:self.s)
        self.m.thread=type('T',(),{'is_alive':lambda s:True})()      # drive it by hand
    def sig(self,strike=25000,**k):
        return dict(key=f'K{strike}',strike=strike,side='CE',direction='UP',expiry='2026-12-29',target=120.,
            features_snapshot={'spot':25010,'market':{'ask_price':100.}},**k)
    def at(self,s,ask,age=1):
        self.s=s;self.price=(ask-.5,ask,age);self.m.once()
    def test_limits_looks_and_outcome(self):
        self.m.watch([self.sig(),self.sig(25200)])
        self.at(.5,103.2);self.at(5,102.6);self.at(12,101.5);self.at(30,100.5);self.assertEqual(len(self.m.messages),0)
        self.at(61,104);self.assertEqual(len(self.m.messages),1)      # only the option nearest ATM
        x=self.m.messages[0]
        self.assertIn('First look after 0.5 sec: 103.20 (+3.2%)',x);self.assertIn('5s +2.6% | 10s +1.5% | 30s +0.5% | 60s +4.0%',x)
        self.assertIn('1% limit: in at 100.50, look 4 (30 sec)',x);self.assertIn('2% limit: in at 101.50, look 3 (12 sec)',x)
        self.assertIn('3% limit: in at 102.60, look 2 (5 sec)',x);self.assertIn('5% limit: in at 103.20, look 1 (0 sec)',x)
        self.at(200,92.6)                                             # bid 92.1: only the 103.20 entry is stopped (92.88)
        self.at(301,121);self.assertEqual(self.m.items,[])
        r=self.m.report('2026-12-28');self.assertIn('1 alerts',r);self.assertIn('5%, one look: 1 in, 0 target, 1 SL',r)
        self.assertIn('2%, one look: 0 in\n',r);self.assertIn('2%, 10 sec: 0 in\n',r);self.assertIn('2%, 60 sec: 1 in, 1 target, 0 SL',r)
        self.assertIn('already above 2%: 1 of 1',r);self.assertIsNone(self.m.report('2026-12-29'))
    def test_old_quote_or_no_room_is_no_entry(self):
        z=self.sig();z['target']=111.;self.m.watch([z]);self.at(1,100,age=9);self.assertEqual(self.m.items[0]['entries'],{})
        self.at(2,101.5);self.assertEqual(self.m.items[0]['entries'],{});self.at(3,100.5);self.assertIn(1,self.m.items[0]['entries'])
    def test_no_price_and_close_at_329(self):
        self.start=datetime(2026,12,28,15,28,tzinfo=IST);self.m.watch([self.sig()]);self.m.once();self.at(5,100)
        self.at(60,99);self.assertEqual(self.m.items,[]);self.assertIn('2%, 10 sec: 1 in, 0 target, 0 SL, avg -1.7%',self.m.report('2026-12-28'))
        self.m.watch([self.sig()]);self.assertFalse(self.m.new)
    def test_expiry_day_after_cutoff_is_ignored(self):
        self.start=datetime(2026,12,29,14,31,tzinfo=IST);self.m.watch([self.sig()]);self.assertFalse(self.m.new)
    def test_thread_survives_errors(self):
        n=[]
        def bad(keys):n.append(1);raise OSError
        m=MoveTracker(self.tmp.name+'/x','t',fetch=bad,sleep=lambda s:time.sleep(.01),clock=lambda:self.start)
        m.watch([self.sig()]);time.sleep(.2);self.assertTrue(m.thread.is_alive());self.assertGreater(len(n),2)
        self.assertTrue(m.thread.daemon);m.fetch=lambda k:{};m.clock=lambda:self.start.replace(hour=15,minute=30);time.sleep(.05);self.assertEqual(m.items,[])


if __name__=='__main__':
    unittest.main()
