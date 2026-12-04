# Pelosi trade alerts

Polls the House Clerk for new **Periodic Transaction Reports** (PTRs) from a
member of Congress (Nancy Pelosi by default). For each new report it reads the
trades from the PDF, sends an alert and appends the trades to `trades.csv`.

The House Clerk is the primary source: Capitol Trades, Quiver, Unusual Whales
and similar sites all scrape it. Polling it yourself is as fast as any of them.

## What it checks

| Source | URL | Why |
|---|---|---|
| Member search form | `FinancialDisclosure/ViewMemberSearchResult` | Shows a filing as soon as it posts |
| Yearly index ZIP | `public_disc/financial-pdfs/<YEAR>FD.zip` | Fallback, and adds the filing date |
| The PTR itself | `public_disc/ptr-pdfs/<YEAR>/<DocID>.pdf` | Ticker, buy/sell, size, dates, option details |

Each alert lists, for every trade: the action, ticker, asset type (`ST` stock,
`OP` option), the amount range, the trade date, **how many days before the
filing the trade happened**, and the option details when there are any (calls or
puts, contracts, strike, expiry).

## Setup

```bash
cd pelosi-trade-alerts
python3 -m pip install -r requirements.txt
python3 pelosi_alerts.py --dry-run --alert-existing   # see what it would send
python3 pelosi_alerts.py                              # first real run: records existing filings, no alerts
```

The first run only records the filings already posted, so you aren't flooded
with alerts. After that, each run alerts only on new filings.

## Alerts

Set any of these environment variables. All of them are optional, and every
alert is printed to stdout as well.

| Channel | Variables |
|---|---|
| Phone push via [ntfy](https://ntfy.sh) (free, no account) | `NTFY_TOPIC` (pick a long, hard-to-guess name and subscribe to it in the ntfy app). Optional: `NTFY_SERVER`, `NTFY_TOKEN` |
| Discord or Slack | `WEBHOOK_URL` (an incoming-webhook URL) |
| Email | `SMTP_HOST`, `SMTP_PORT` (587 STARTTLS or 465 SSL), `SMTP_USER`, `SMTP_PASSWORD`, `ALERT_EMAIL_TO`, optional `ALERT_EMAIL_FROM`. For Gmail, use an app password. |

## Scheduling

To poll every 10 minutes with cron (`crontab -e`):

```cron
*/10 * * * * cd /path/to/pelosi-trade-alerts && NTFY_TOPIC=your-topic /usr/bin/python3 pelosi_alerts.py >> alerts.log 2>&1
```

Or leave it running in the foreground with `python3 pelosi_alerts.py --loop 600`.
Polling more often than every few minutes gains little, because the Clerk posts
filings in batches. Keep it polite.

## Other options

```
--last / --first NAME   track another member (also MEMBER_LAST / MEMBER_FIRST)
--year 2025             check a specific filing year (repeatable)
--parse-pdf FILE.pdf    parse a downloaded PTR and print its trades as JSON
--state-file, --log-file  where to keep seen filings and the trade log
```

## Limits

- **Disclosures are late by design.** Members have 30 days after they learn of
  a trade, and no more than 45 days after the trade, to report it. By the time
  an alert fires, the trade can be weeks old, and the price may already reflect it.
- Amounts are ranges (for example `$1,000,001 - $5,000,000`), not exact sizes.
- Paper filings are scanned images with no text, so their trades can't be read.
  You still get an alert with the link.
- The parser follows the layout of electronically filed PTRs. If the Clerk
  changes that layout, check a filing with `--parse-pdf`.

This is a monitoring tool, not investment advice. Copying disclosed trades,
especially short-dated options, can lose money quickly.

## Tests

```bash
python3 -m pytest -q
```

The tests run offline against fixtures that follow the Clerk's formats.
