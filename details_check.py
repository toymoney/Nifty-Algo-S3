#!/usr/bin/env python3
"""Checks the saved details and the Upstox data feed. Never prints a value.

On the server:  sudo /opt/nifty-bot/venv/bin/python details_check.py
"""
import datetime as dt
import re
import shlex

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


def main():
    v = load()
    for key, pattern in FORMATS.items():
        x = v.get(key, '')
        print(f'{key:21}', 'looks right' if re.fullmatch(pattern, x) else 'CHECK THIS', f'(length {len(x)})')
    print('Mode                 ', 'LIVE' if v.get('KOTAK_LIVE') == 'YES' else 'dry run')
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
