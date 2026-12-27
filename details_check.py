#!/usr/bin/env python3
"""Checks the saved details and the Upstox data feed. Never prints a value.

On the server:  sudo /opt/nifty-bot/venv/bin/python details_check.py
Add --fix-token if the Upstox token was pasted more than once: it keeps one copy,
and only if Upstox accepts it.
"""
import base64
import datetime as dt
import json
import os
import re
import shlex
import sys

import requests

CONF = '/etc/nifty-bot.env'
FORMATS = {
    'UPSTOX_ACCESS_TOKEN': r'eyJ[\w-]+\.[\w-]+\.[\w-]+',
    'TELEGRAM_BOT_TOKEN': r'\d+:[\w-]{30,}',
    'TELEGRAM_CHAT_ID': r'-?\d+',
    'TELEGRAM_CONTROL_ID': r'\d+',
    'KOTAK_CONSUMER_KEY': r'[\w-]{20,}',
    'KOTAK_MOBILE': r'\+91\d{10}',
    'KOTAK_UCC': r'\w{4,8}',
    'KOTAK_MPIN': r'\d{6}',
}


def load(path=CONF):
    out = {}
    for line in open(path):
        if '=' in line and not line.startswith('#'):
            key, value = line.strip().split('=', 1)
            out[key] = ''.join(shlex.split(value))
    return out


def copies(value):
    """The distinct tokens inside a value that holds several pasted together."""
    head = value.split('.', 1)[0] + '.'
    if not value.startswith('eyJ'):
        return []
    return list(dict.fromkeys(head + part for part in value.split(head) if part))


def accepted(token):
    r = requests.get('https://api.upstox.com/v2/option/contract', timeout=25,
                     params={'instrument_key': 'NSE_INDEX|Nifty 50'},
                     headers={'Authorization': 'Bearer ' + token, 'Accept': 'application/json'})
    return r.status_code == 200


def fix_token(path=CONF):
    value = load(path).get('UPSTOX_ACCESS_TOKEN', '')
    found = copies(value)
    print('Token pasted', value.count(value.split('.', 1)[0] + '.'), 'times;', len(found), 'different')
    good = next((t for t in found if re.fullmatch(FORMATS['UPSTOX_ACCESS_TOKEN'], t) and accepted(t)), None)
    if not good:
        print('Upstox accepted none of them. Nothing changed.')
        return
    lines = [f"UPSTOX_ACCESS_TOKEN='{good}'\n" if x.startswith('UPSTOX_ACCESS_TOKEN=') else x for x in open(path)]
    tmp = path + '.new'
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as f:
        f.writelines(lines)
    os.replace(tmp, path)
    print('Fixed: one copy kept, accepted by Upstox.')


def main():
    if '--fix-token' in sys.argv:
        fix_token()
    v = load()
    for key, pattern in FORMATS.items():
        x = v.get(key, '')
        print(f'{key:21}', 'looks right' if re.fullmatch(pattern, x) else 'CHECK THIS', f'(length {len(x)})')
    print('Mode                 ', 'LIVE - real orders' if v.get('LIVE_TRADING') == 'YES' else 'dry run')
    try:
        part = v['UPSTOX_ACCESS_TOKEN'].split('.')[1]
        exp = json.loads(base64.urlsafe_b64decode(part + '=' * (-len(part) % 4)))['exp']
        ist = dt.timezone(dt.timedelta(hours=5, minutes=30))
        print('Upstox token expires ', dt.datetime.fromtimestamp(exp, ist).strftime('%d %b %Y %H:%M IST'))
    except (KeyError, IndexError, ValueError):
        print('Upstox token expires  unknown')
    for name in ('TELEGRAM_CHAT_ID', 'TELEGRAM_CONTROL_ID'):
        try:  # looks the chat up; sends no message
            r = requests.get(f"https://api.telegram.org/bot{v.get('TELEGRAM_BOT_TOKEN', '')}/getChat",
                             params={'chat_id': v.get(name, '')}, timeout=20).json()
            print(f'{name:21}', 'reachable, ' + r['result']['type'] if r.get('ok') else r.get('description'))
        except Exception as exc:
            print(f'{name:21}', 'failed:', type(exc).__name__)
    today = dt.date.today()
    day = lambda n: (today - dt.timedelta(n)).isoformat()
    key = 'NSE_INDEX%7CNifty%2050'
    for name, path in (
        ('Upstox history', f'/v3/historical-candle/{key}/days/1/{day(1)}/{day(18)}'),
        ('Upstox contracts', f'/v2/option/contract?instrument_key={key}'),
        ('Upstox intraday', f'/v3/historical-candle/intraday/{key}/minutes/1')):
        try:
            r = requests.get('https://api.upstox.com' + path, timeout=25, headers={
                'Authorization': 'Bearer ' + v.get('UPSTOX_ACCESS_TOKEN', ''), 'Accept': 'application/json'})
            note = '' if r.ok else [(e.get('errorCode'), e.get('message')) for e in r.json().get('errors') or []]
            print(f'{name:21}', r.status_code, note)
        except Exception as exc:
            print(f'{name:21}', 'failed:', type(exc).__name__)


if __name__ == '__main__':
    main()
