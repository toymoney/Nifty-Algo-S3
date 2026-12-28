#!/usr/bin/env python3
"""Why does the bot not hear Telegram commands? Read-only; never prints a token or a message."""
import json
import subprocess
import time

import requests

from details_check import load


def main():
    v = load()
    url = f"https://api.telegram.org/bot{v.get('TELEGRAM_CONTROL_TOKEN') or v['TELEGRAM_BOT_TOKEN']}/"

    def call(method, **params):
        try:
            return requests.get(url+method, params=params, timeout=15).json()
        except Exception as exc:                     # the URL holds the token: name the error only
            return {'ok': False, 'description': type(exc).__name__}

    me = call('getMe').get('result') or {}
    print('1. Write to this bot, in private:  @'+str(me.get('username')))
    print('2. Another program takes its messages (webhook):', 'YES' if (call('getWebhookInfo').get('result') or {}).get('url') else 'no')
    owner = (call('getChat', chat_id=v['TELEGRAM_CONTROL_ID']).get('result') or {})
    print('3. Saved owner ID belongs to:', owner.get('first_name'), '@'+str(owner.get('username')))
    clash = seen = other = 0
    for _ in range(6):
        r = call('getUpdates', timeout=0)            # no offset: nothing is marked as read
        clash += r.get('error_code') == 409
        for u in r.get('result') or []:
            m = u.get('message') or {}
            mine = str((m.get('from') or {}).get('id')) == v['TELEGRAM_CONTROL_ID'] == str((m.get('chat') or {}).get('id'))
            seen += mine
            other += not mine
        time.sleep(1)
    print('4. Clashes with another reader:', clash, 'of 6 | waiting from you:', seen, '| waiting, other:', other)
    try:
        s = json.load(open('/var/lib/nifty-bot/state/state.json'))
        print('5. Bot has read commands before:', 'yes' if s['kotak_live']['offset'] else 'NO',
              '| unsent messages:', sum(not x['sent'] for x in s['outbox']))
    except Exception as exc:
        print('5. State:', type(exc).__name__)
    print('6. Service:', subprocess.run(['systemctl', 'is-active', 'nifty-bot'], capture_output=True, text=True).stdout.strip())
    print(subprocess.run('journalctl -u nifty-bot -n 8 --no-pager -o cat | cut -c1-160', shell=True, capture_output=True, text=True).stdout)


if __name__ == '__main__':
    main()
