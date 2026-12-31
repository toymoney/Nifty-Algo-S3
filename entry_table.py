#!/usr/bin/env python3
"""Entry study at any hour, also when the bot is off. Read-only.  Default: 5% limit, 10 seconds."""
import json
import sys

from s3_algo import LOT, charges

LABELS = (('2% one look (old rule)', 2, 0), ('2% within 60 sec', 2, 60), ('2% within 5 min', 2, 300),
          ('3% within 10 sec', 3, 10), ('5% one look', 5, 0), ('5% within 10 sec (LIVE)', 5, 10))


def got(x, limit, seconds):
    """That way's finished entry for one alert, or None."""
    e = x['entries'].get(str(limit))
    ok = e and 'exit' in e and (e['look'] == 1 if not seconds else e['sec'] <= seconds)
    return e if ok else None


def pct(e):
    return ((e['exit']-e['price'])*LOT-charges(e['price'], e['exit'], brokerage=0))/(e['price']*LOT)*100


def main(path='/var/lib/nifty-bot/state/moves.jsonl', limit=5, seconds=10):
    rows = [x for x in map(json.loads, open(path)) if x['chosen']]
    print(f'EVERY ALERT, {limit}% within {seconds} sec')
    for x in rows:
        e = got(x, limit, seconds)
        first = f"{x['first']['pct']:+.1f}%" if x['first'] else 'none'
        print(x['day'][5:], x['at'][:5], x['name'].replace('Nifty ', ''), f"alert {x['alert']:g} | first look {first} |",
              f"in {e['price']:g} -> {e['exit']:g} {e['how']} {pct(e):+.1f}%" if e else 'not bought')
    for name, part in [(d, [x for x in rows if x['day'] == d]) for d in sorted({x['day'] for x in rows})]+[('ALL DAYS', rows)]:
        print(f'\n{name}: {len(part)} alerts')
        for label, lim, sec in LABELS:
            es = [e for e in (got(x, lim, sec) for x in part) if e]
            n = lambda how: sum(e['how'] == how for e in es)
            total = sum(map(pct, es))
            print(f'{label:24} {len(es)} in | {n("TARGET")} target {n("STOP")} SL {n("3:29")} time | '
                  + (f'avg {total/len(es):+.1f}% | total {total:+.0f}%' if es else '-'))


if __name__ == '__main__':
    main(*sys.argv[1:2])
