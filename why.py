#!/usr/bin/env python3
"""Why was (or wasn't) each S3 alert traded on its latest day? Read-only; prints no secrets."""
import json
import subprocess
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

STATE = '/var/lib/nifty-bot/state/state.json'


def main(path=STATE, day=None, short=False):
    s = json.load(open(path))
    k = s.get('kotak_live', {})
    today = datetime.now(ZoneInfo('Asia/Kolkata')).date().isoformat()
    days = [z['day'] for z in s['trades']]+[x[0] for x in k.get('skipped', [])]
    day = day or max(days, default=today)              # the latest day with anything on it
    print('Day', day, '| STOP is', 'ON' if k.get('halted') else 'off')
    groups = {}
    for z in s['trades']:
        if z['day'] == day and z['strategy'] == 'S3' and z['direction'] == 'UP' and not z['shadow']:
            groups.setdefault((z['entered'][11:19], z['side']), []).append(z)
    down = sum(z['day'] == day and z['strategy'] == 'S3' and z['direction'] != 'UP' and not z['shadow'] for z in s['trades'])
    print('\nS3 DOWN alerts (never bought):', down, '\nS3 buy alerts:', len(groups) or 'none')
    for (at, side), zs in groups.items():
        z = min(zs, key=lambda x: abs(x['strike']-x['features_snapshot']['spot']))
        print(f"{at} {z['strike']:g} {side} ask {z['features_snapshot']['market']['ask_price']} ({len(zs)} together)")
    print('\nEvery S3 alert (each option alerts once a day):')
    for z in s['trades']:
        if z['day'] == day and z['strategy'] == 'S3' and not z['shadow']:
            print('-', z['entered'][11:19], z['direction'], f"{z['strike']:g}", z['side'], z['features_snapshot']['market'].get('ask_price'))
    if short:
        return
    print('\nNot taken:')
    for x in k.get('skipped', []):
        if x[0] == day:
            print('-', x[1], '|', x[2])
    print('\nOrders:')
    for r in k.get('rows', []):
        if r['day'] == day:
            print('-', r.get('at', '')[11:19], r['name'], r['status'], 'qty', r['qty'], 'limit', r['limit'], 'fill', r.get('fill'), '| sent', r.get('delay', '?'), 'sec after the alert |', r.get('reason', ''))
    print('\nFaults noted by the bot:', json.dumps((s.get('days', {}).get(day) or {}).get('diagnostics') or 'none')[:900])
    print('\nLast Kotak, UC and order-short messages:')
    for x in [x for x in s.get('outbox', []) if any(w in x['text'] for w in ('KOTAK', 'UC BUY', 'ORDER SHORT')) and 'logged in: ' not in x['text']][-14:]:
        when = datetime.fromtimestamp(x['at'], ZoneInfo('Asia/Kolkata')).strftime('%d %b %H:%M') if x.get('at') else 'earlier'
        print('-', when, '|', x['text'].replace('\n', ' / ')[:230])
    print('\nPrice moves:')
    try:
        for line in open(path.replace('state.json', 'moves.jsonl')):
            x = json.loads(line)
            if x['day'] == day and x['chosen']:
                print('-', x['at'], x['name'], 'alert', x['alert'], 'first look', x['first'], 'later %', x['moves'])
    except OSError:
        print('- none finished yet')
    print('\nService:', subprocess.run(['systemctl', 'is-active', 'nifty-bot'], capture_output=True, text=True).stdout.strip())
    print(subprocess.run("journalctl -u nifty-bot --since yesterday -n 25 --no-pager -o short | cut -c8-170", shell=True, capture_output=True, text=True).stdout)


if __name__ == '__main__':
    args = [x for x in sys.argv[1:] if x != 'alerts']
    main(day=args[0] if args else None, short='alerts' in sys.argv)
