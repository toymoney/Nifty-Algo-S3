#!/usr/bin/env python3
"""If the price runs away after an S3 alert, does waiting for it to come back to the alert price pay?

Read-only: past one-minute prices from Upstox, no orders. Give the alerts as one argument:
  id,yyyy-mm-dd,HH:MM,alert price,target,expiry(1 = expiry day);...
The minute of the alert itself is left out, because its order of prices is unknown. When a minute
touches both target and stop-loss, it counts as a stop-loss.
"""
import sys
import time

import requests

from s3_algo import LOT, STOP_PCT, charges

WAITS = (1, 3, 5, 15, 30)


def minutes(hhmm):
    return int(hhmm[:2])*60+int(hhmm[3:5])


def outcome(bars, start, price, target, last):
    """Exit price and reason for a buy at `price` during bar number `start`."""
    stop = price*(1-STOP_PCT)
    for i in range(start, len(bars)):
        t, o, high, low, close = bars[i]
        if low <= stop:
            return (min(stop, o) if i > start else stop), 'SL'
        if i > start and high >= target:              # same-minute targets may have come before the buy
            return target, 'TARGET'
        if t >= last:
            return close, 'TIME'
    return bars[-1][4], 'TIME'


def study(alert, bars):
    """{'now': (...), wait minutes: None or (entry, exit, reason)} for one alert."""
    at, price, target, expiry = alert
    last = minutes('14:44') if expiry else minutes('15:29')
    bars = [b for b in bars if at < b[0] <= last]
    if not bars:
        return None
    out = {'now': (bars[0][1], *outcome(bars, 0, bars[0][1], target, last))}
    back = None
    for i, (t, o, high, low, close) in enumerate(bars):
        if low <= price:
            back = i
            break
        if high >= target:
            break                                     # reached the target without coming back
    for w in WAITS:
        hit = back is not None and bars[back][0]-at <= w
        out[w] = (price, *outcome(bars, back, price, target, last)) if hit else None
    out['ran'] = back is None and any(b[2] >= target for b in bars)
    return out


def line(label, results, total):
    net = [((x-e)*LOT-charges(e, x, brokerage=0))/(e*LOT)*100 for e, x, _ in results]
    n = lambda k: sum(r[2] == k for r in results)
    return f'{label:22} {len(results):3} of {total} bought | target {n("TARGET"):2} | SL {n("SL"):2} | time {n("TIME"):2} | average {sum(net)/len(net) if net else 0:+.1f}%'


def fetch(session, key, day):
    path = f'https://api.upstox.com/v3/historical-candle/NSE_FO%7C{key}/minutes/1/{day}/{day}'
    r = session.get(path, timeout=25)
    if r.status_code == 200 and not r.json()['data']['candles']:
        r = session.get(f'https://api.upstox.com/v3/historical-candle/intraday/NSE_FO%7C{key}/minutes/1', timeout=25)
    if r.status_code != 200:
        return r.status_code, []
    rows = sorted((c for c in r.json()['data']['candles'] if c[0][:10] == day), key=lambda c: c[0])
    return 200, [(minutes(c[0][11:16]), *map(float, c[1:5])) for c in rows]


def main(text):
    from details_check import load
    session = requests.Session()
    session.headers.update({'Authorization': 'Bearer '+load()['UPSTOX_ACCESS_TOKEN'], 'Accept': 'application/json'})
    done, missing = [], {}
    for item in text.strip(' ;').split(';'):
        key, day, at, price, target, expiry = item.split(',')
        code, bars = fetch(session, key, day)
        result = study((minutes(at), float(price), float(target), expiry == '1'), bars) if bars else None
        if result:
            done.append((day, result))
        else:
            missing.setdefault((day, code), []).append(key)
        time.sleep(.3)
    print('Alerts with price data:', len(done), 'on', len({d for d, _ in done}), 'days')
    for (day, code), keys in missing.items():
        print('  no data:', day, len(keys), 'alerts, reply', code)
    if not done:
        return
    rs = [r for _, r in done]
    print(line('Buy next minute', [r['now'] for r in rs], len(rs)))
    for w in WAITS:
        print(line(f'Same price in {w} min', [r[w] for r in rs if r[w]], len(rs)))
    print('Went to target without coming back:', sum(r['ran'] for r in rs))


if __name__ == '__main__':
    main(sys.argv[1])
