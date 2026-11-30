# Wolfdesk options paper broker

Standalone Python 3.11+ Linux worker. Wolfdesk provides directional research, Alpaca Paper owns orders and fills, and SQLite records this worker’s decisions. The project runs from a fresh checkout with the Python standard library and system timezone database.

## Research and execution

The worker reads the authenticated Wolfdesk agent API using the configured session cookie. It ranks the first 25 tier-one names from `GET /agent/data/screener?tier=tier1&sort=premiumBuyingScore&direction=desc&limit=25` and requests `GET /agent/data/options/{symbol}?bucket=suggested&limit=5` for directional names. These deployed routes returned structured data during integration. The model-backed top-options report returned HTTP 502 during the same check. The deterministic routes avoid report-generation jobs and preserve the exact contract. Wolfdesk’s own trading dashboard has a separate ledger. Orders from this project appear in the Alpaca paper account and this project's journal.

This paper experiment treats an aligned watchlist contract as a candidate when the screener bias, contract right and underlying agree. A watchlist entry is research, and the execution rule belongs to this broker. It skips spread structures, neutral signals and countertrend picks. It considers the current or preceding market session, 7–45 calendar days to expiration, volume of at least 10, score of at least 65, and standard contracts representing 100 shares. These are initial simulation parameters. Strategy profitability has not been evaluated.

The worker places one buy-to-open DAY limit at the indicative bid, up to the smaller of options buying power and `MAX_PREMIUM_USD` (default $750). Indicative quotes can differ from executable prices. It accepts a positive uncrossed market up to 20% wide, measured against midpoint. During market hours the quote must be at most two minutes old. Outside market hours it can stage a next-session bid using the prior session's closing window, including the 15 minutes following the underlying close. The Alpaca calendar handles weekends, holidays and early closes. A resting limit can expire unfilled.

The worker permits one new entry per session and one owned contract at a time. It skips occupied contracts. Reconciliation checks broker order IDs, filled quantities and actual positions before exits. During the session it requests a sell-to-close limit at the indicative bid at a 20% premium loss, a 30% gain, or within 30 minutes of the scheduled close. It cancels outstanding entries in that final window. An exit may remain unfilled, including overnight. The worker checks carryovers at the next open. A missing or mismatched position produces `review_position` and suspends entries. Use separate paper accounts for independently managed systems when ownership of the same contract could change concurrently.

## Run

Keep the checkout and its SQLite journal on persistent storage. Supply an Alpaca paper key pair and Wolfdesk agent cookie in a private environment file. Both Alpaca hosts are fixed in the client. The account must support long options. The initial integration used Alpaca's indicative feed because the account had no signed OPRA agreement.

```sh
cp .env.example .env
chmod 600 .env
# Populate .env with the credentials for this deployment.
set -a
. ./.env
set +a
python3 -m unittest -v
python3 broker.py status
python3 broker.py once
```

The status command reconciles known orders. The once command can submit a real paper order. Both serialize on the local state lock. Each order intent is committed before POST. A lost response is resolved using its stable Alpaca client order ID. An unresolved submission is reported for inspection. Retain the journal across upgrades. An external cancellation or rejection ends that session’s entry attempt. Set `BROKER_STATE_DIR` to move the entire state directory and keep only one active deployment per account.

## Unattended deployment

From the checkout on a Linux host with a systemd user manager, run the following once. If the checkout is already at the target location, skip the symlink command.

```sh
mkdir -p "$HOME/.local/share"
ln -s "$PWD" "$HOME/.local/share/wolfdesk-options-broker"
systemctl --user link "$PWD/systemd/wolfdesk-options-broker.service" "$PWD/systemd/wolfdesk-options-broker.timer"
systemctl --user enable --now wolfdesk-options-broker.timer
systemctl --user list-timers wolfdesk-options-broker.timer
journalctl --user -u wolfdesk-options-broker.service -n 20
```

The timer reconciles every minute while the user manager is running. A deployment that must survive logout or reboot requires a persistent user manager (systemd lingering) or a service supervisor on the target host. To pause subsequent cycles, stop the timer and wait for any active oneshot to finish. Open DAY orders remain at Alpaca and held positions require management while the timer is stopped.

```sh
systemctl --user disable --now wolfdesk-options-broker.timer
```

Only source, tests, unit files, the environment template, and this README belong in Git. Credentials and the operational journal are local deployment data.
