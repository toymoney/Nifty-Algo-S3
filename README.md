# Nifty Algo S3

NIFTY live on Kotak Neo, everything else on paper.

| Part | Where it runs | File |
|---|---|---|
| NIFTY, real orders | Your server | `nifty_options_bot.py`, `s3_algo.py`, `kotak_live.py` |
| SENSEX, BANKNIFTY, F&O stocks, paper | GitHub Actions (free) | `s3_markets.py`, `.github/workflows/markets.yml` |

S3's signal rules are unchanged.

## NIFTY live rules
- Fund starts at Rs 1,00,000. Losses are taken off it. Profits first refill it to Rs 1,00,000; only what is above that is for you to withdraw: the bot reminds you the next trading day at 3:31 pm (Kotak has no withdrawal API).
- 1 to 3 alerts together on one side: the option nearest ATM. Up to Rs 80,000 in the account: all the free money. Above that: half of the money.
- 4 or more together on one side: the option nearest ATM, with all free money.
- New alert while a trade is open: taken with leftover money. Skipped if 1 lot does not fit.
- Entry is a limit order at most 5% above the signal price, looking for up to 10 seconds; if the price has gone, you get a "not taken" message.
- Exit: S3 target, 10% stop-loss order at Kotak, or 3:29 pm.
- No new trades after 3 stop-losses in a day, or from 2 pm on expiry day. On expiry day open trades are sold from 2:44 pm, to be out by 2:45.
- No buy when the bid-ask spread is above 3%.
- Trades above 1,800 quantity are split into several orders.
- Product is NRML, because MIS is closed by the broker before 3:29. If the server is down at 3:29, close the trade yourself.

## Order-win gap-up short (order_short.py) – separate Rs 1,00,000 fund
Intraday stock short on Kotak (MIS), from the backtests in toymoney/NseIndia_arvnd_mix.
- Candidates: NSE "order win" filings made after the last 15:30 close and before 09:15 (read from NSE, with a backup list published by the GitHub order watcher).
- 09:30 check, using Upstox 5-minute candles: opened +2% to +9.5%; the 09:20 and 09:25 candles each have volume no higher than the 09:15 candle; EQ series at Kotak. Telegram gets SHORT or SKIP with the reason for every stock.
- Size: fund x 3 (ORDER_SHORT_LEVERAGE), split equally if several qualify, never more than Kotak's free cash allows.
- Stop-loss order +3% above entry rests at Kotak. At -1% half is bought back and the stop on the rest moves to the entry price. Everything left is bought back at 15:10.
- Same STOP / START / STATUS commands. After 2 stop-losses in a row: no new order-short trades until START.
- Fund bar Rs 1,00,000: anything above it is reported for withdrawal the next trading day at 3:31 pm.
- Orders only with ORDER_SHORT_LIVE='YES' in /etc/nifty-bot.env; otherwise dry run with Telegram reports.

## UC buy (uc_long.py) – S1 alert before 09:28, intraday long
- Signal: the S1 alert `BUY X for UC — S1` from toymoney/Uccircuit (only S1 with the bid/ask filter, first alert of the day, alert time before 09:28, UC_LONG_CUTOFF). Read from S1's state file on GitHub every 3 seconds between 09:16:30 and 09:30.
- Money (owner's split, 2 Jan 2027): three funds of Rs 1 lakh each - UC buy (3x), NIFTY S3, order-win short (3x). Each has its own withdrawal bar of Rs 1 lakh: losses lower it, profits first refill it, anything above is withdrawn (3:31 pm reminder, next trading day). None of them ever plans beyond Kotak's real free cash.
- Less than Rs 3 lakh in Kotak: the free cash Kotak shows at 09:00 (before any trade) is split equally, each part at most its Rs 1 lakh fund. Rs 1.45 lakh = about Rs 48,333 each. The split is fixed for the day; Kotak's real free cash still limits every order.
- On a day without a UC trade, NIFTY may also use the UC part after 09:30 (so up to two parts, at most Rs 2 lakh); the NIFTY bar stays Rs 1 lakh.
- All three are live (ORDER_SHORT_LIVE, UC_LONG_LIVE, LIVE_TRADING = YES).
- Buy: limit IOC at most 1% above the alert price, UC fund Rs 1 lakh x3 (MIS). If Kotak refuses the order, the same buy is sent again at once as CNC with Rs 1 lakh only. If nobody sells within the 1% limit, no second order.
- Exit: SL order -3% resting at Kotak; +5% target watched every few seconds (SL cancelled, stock sold); everything left is sold at 15:10. Intraday only, also for CNC.
- Only EQ-series stocks (BE/T2T cannot be sold the same day). STOP / START / STATUS cover it.
- Settings in /etc/nifty-bot.env (`UC_LONG_*`). `UC_LONG_LIVE='YES'` = real orders, anything else = dry run.

## Paper rules
Every alert, 1 lot, at the live ask plus 0.5% slippage, with Rs 20 brokerage per order, STT, GST and exchange charges.
Same stop, target, 3:29 exit and expiry-day rule. Each stock is checked about every 5 minutes, so short moves are missed.
Optional GitHub repository variables: `PAPER_ALERTS=true`, `PAPER_BROKERAGE`, `PAPER_SLIPPAGE_PCT`.

## Server commands
- Install or update: `sudo bash install_server.sh`
- Check without trading: `nifty-check`
- Settings: `sudo nano /etc/nifty-bot.env`, then `sudo systemctl restart nifty-bot`
- Logs: `journalctl -u nifty-bot -n 50`

## Telegram
`STATUS`, `STOP` (close everything, no new trades), `START`, or the 6-digit login code.
