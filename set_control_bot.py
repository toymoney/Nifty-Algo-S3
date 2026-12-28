#!/usr/bin/env python3
"""Saves a separate Telegram bot for your commands (STATUS, STOP, START, login code).
Needed when the alert bot's messages already go to a website. Run with sudo."""
import getpass
import os
import re
import sys

import requests

from details_check import CONF, load


def main():
    v = load()
    print('Paste the token of your NEW bot from @BotFather once, then press Enter. It will not show.')
    for _ in range(3):
        token = getpass.getpass('New bot token: ').strip()
        if not re.fullmatch(r'\d+:[\w-]{30,}', token):
            print('That does not look like one bot token. Copy it again and paste it once.')
            continue
        if token == v['TELEGRAM_BOT_TOKEN']:
            print('That is the alert bot. Use the new bot.')
            continue
        call = lambda m, **p: requests.post(f'https://api.telegram.org/bot{token}/{m}', json=p, timeout=15).json()
        try:
            me = call('getMe')
            if not me.get('ok'):
                print('Telegram does not accept this token.')
                continue
            name = '@'+me['result']['username']
            if call('getWebhookInfo')['result'].get('url'):
                print(name, 'already sends its messages to a website. Use a new bot.')
                continue
            while not call('sendMessage', chat_id=v['TELEGRAM_CONTROL_ID'], text='Nifty control bot connected. Send STATUS here in about a minute.').get('ok'):
                input(f'Open {name} in Telegram, press Start, then press Enter here: ')
        except requests.RequestException as exc:     # never print it: the URL holds the token
            print('Telegram not reachable:', type(exc).__name__)
            continue
        lines = [x for x in open(CONF) if not x.startswith('TELEGRAM_CONTROL_TOKEN=')]
        with os.fdopen(os.open(CONF+'.new', os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as f:
            f.writelines(lines+['' if lines[-1].endswith('\n') else '\n', f"TELEGRAM_CONTROL_TOKEN='{token}'\n"])
        os.replace(CONF+'.new', CONF)
        print('SAVED. Your commands now go to', name)
        return
    sys.exit('Not saved.')


if __name__ == '__main__':
    main()
