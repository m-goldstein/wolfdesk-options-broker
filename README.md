# Wolfdesk options paper broker

Standalone Python 3.11+ Linux worker. Wolfdesk provides directional research, Alpaca Paper owns orders and fills, and SQLite records this worker’s decisions. The project runs from a fresh checkout with the Python standard library and system timezone database.

## Wolfdesk platform and API access

Wolfdesk is a stock and options research platform. Its screener helps traders find stocks by momentum and volatility, then compare ranked calls and puts by expiration and liquidity. Traders can review news and insider transactions alongside each stock’s technical indicators. Trading communities can also schedule research briefings for their Discord channels. See the [Wolfdesk platform guide](https://www.wolfdesk.app/documentation).

To request a Wolfdesk API key for this broker, email [tradingsystemsfl@gmail.com](mailto:tradingsystemsfl@gmail.com).

## Project layout

The `wolfdesk_broker/` package contains the application. Use `strategy.py` for Wolfdesk signals and contract selection, `trading.py` for position management, and `orders.py` for Alpaca order submission and reconciliation. The provider HTTP client lives in `api.py`. Session and quote validation live in `market.py`.

The daemon and interactive monitor share the SQLite journal through `journal.py`. Their entry points live in `daemon.py` and `monitor.py`, with command dispatch in `cli.py`. Edit `strategy.toml` to adjust the strategy parameters. Run `python3 -m unittest -v` from the project root to test the trading flow and CLI.

## Research and execution

The worker fetches tier-one names from the authenticated Wolfdesk screener, then reads each directional name’s `/agent/data/symbol/{symbol}` packet. The snapshot supplies the support level and the packet supplies the ranked contracts. The default level is Wolfdesk’s 20-day low, which its sentiment technicals use as support. You can select its 52-week low, 20-day SMA, or 50-day SMA instead.

With `require_gauntlet = true`, each otherwise eligible underlying must also clear Signalbot’s four-gate review. The worker calls `GET /agent/analyze/gauntlet/{symbol}` over the existing authenticated HTTPS connection with the proposed direction and the session’s exact planned flatten time. It checks the symbol, direction, exit, version, and all four gate statuses, then checks the report time against the current broker clock. A rejected, incomplete, malformed, or stale report cannot authorize an entry. An unavailable research service stops the entry cycle and the daemon retries on its normal interval. Successful entries retain the report in the journal.

Deploy the Signalbot endpoint first. Once its IV history and calendars cover your symbols, enable `require_gauntlet` in this deployment’s strategy file. It defaults to false to support independent rollouts. Signalbot owns the research rules and history. This worker owns order selection, sizing, and exits.

During regular market hours, the worker checks two consecutive completed five-minute underlying bars from `/agent/data/bars/{symbol}/5Min`. For calls, the first closes more than 0.35% above support, the second trades within 0.25% of support at its low and closes back above. For puts, the first closes below former support by the same distance, then the second tests it from below at its high and closes below. A confirmation lasts three minutes. Each underlying and confirmation bar can produce one entry attempt.

The worker bids for one standard contract subject to the $750 premium budget, available buying power and a 5% maximum entry spread. It cancels an unfilled entry after two minutes on the next cycle. It skips occupied contracts and spread structures. Aligned watchlist contracts are eligible by default. The worker holds at most one contract and permits four entry attempts per session. A filled exit starts a five-minute cooldown. With retests enabled, both bars for the next entry must start after the cooldown ends.

Exit thresholds use the actual option entry fill and the current indicative option bid. At +5% the worker submits a sell-to-close limit at the observed bid. At −10% it submits a sell-to-close market order. It also attempts a market exit in the last 30 minutes of the session and for a carryover at the next open. The worker evaluates these triggers on its timer. Stale quotes, gaps, downtime, cancellation latency and actual fills can move realized returns beyond either threshold. A missing or mismatched broker position suspends entries for review.

## Configure

Edit [strategy.toml](strategy.toml) or set `BROKER_STRATEGY_FILE` in the service’s `.env` to an absolute path to a TOML file containing only the settings to override. Each cycle reloads the settings. From the same environment, run `python3 broker.py config` to validate and print effective values without contacting either platform. Percentages use percentage points, so `5.0` means 5%.

| Settings | Effect |
| --- | --- |
| `take_profit_pct`, `stop_loss_pct`, `take_profit_enabled`, `stop_loss_enabled` | Premium exit thresholds and independent switches. Changes apply to held positions at the next check. |
| `require_retest`, `support_field`, `bar_minutes`, `approach_distance_pct`, `touch_tolerance_pct`, `signal_valid_seconds` | Entry confirmation. Turning off retests allows directional entries during the regular session. Supported bars are 5 and 15 minutes. |
| `allow_reentry`, `max_entries_per_session`, `reentry_cooldown_minutes` | Controls subsequent trades across the account. Disabling re-entry ends new entries for the session after a filled exit. Canceled and rejected scalp entries count against the attempt limit. |
| `entry_limit_at`, `entry_timeout_seconds`, `max_entry_spread_pct`, `quote_max_age_seconds` | Bid or ask limit price, order lifetime, liquidity and data freshness. |
| `min_dte`, `max_dte`, `min_volume`, `min_contract_score`, `allow_watchlist` | Contract selection. |
| `flatten_before_close_minutes` | Entry cutoff and start of session liquidation. |

`MAX_PREMIUM_USD` in the environment sets the maximum premium for a one-contract entry. The daemon’s `--interval` flag sets the polling interval (60 seconds by default). Worker-managed stops require the daemon to be running during the session.

## Run the project

Clone the project on a Linux host with Python 3.11+ and the system timezone database. Both `python3 -m wolfdesk_broker` and the `broker.py` launcher load defaults from the private `.env` next to `broker.py`. Use one literal `KEY=value` assignment per line and quote values containing spaces. Exported environment variables take precedence. On a fresh install, create a private `.env` from [.env.example](.env.example).

For Wolfdesk research, set `WOLFDESK_AGENT_ENDPOINT=https://www.wolfdesk.app/agent` and put your agent session cookie value in `WOLFDESK_AGENT_COOKIE_VALUE`. For paper trading, set `ALPACA_API_KEY` and `ALPACA_API_SECRET` to your Alpaca Paper credentials.

```sh
python3 broker.py daemon
python3 broker.py interactive
```

`daemon` checks the Alpaca paper clock. During an open session it prints its PID, detaches, and runs a trading cycle every 60 seconds. At the reported close it finishes any cycle in progress and exits. A launch outside market hours exits successfully. The cron schedule below starts the next session automatically. Use `daemon --interval 30` to change the polling interval. Recoverable provider errors are recorded and retried. To stop a detached worker early, send SIGTERM to its printed PID.

`interactive` opens a read-only view of recent decisions and journaled orders. Enter refreshes orders. Type **q** followed by Enter to leave the monitor while the daemon continues. Use `interactive --snapshot` for a single display. A second terminal only needs access to the same state directory to watch activity.

`config` shows effective settings, `once` runs one trade cycle while the daemon is stopped, and `status` reconciles orders with Alpaca. By default the SQLite journal lives in `state/` next to the script. Set `BROKER_STATE_DIR` to an absolute path to retain the same account journal when relocating the checkout. The worker serializes orders and recovers uncertain submissions using stable Alpaca client order IDs. The monitor retains the last 2,000 activity events. Order history persists separately.

## Run during trading hours with cron

On a host where cron uses `America/New_York`, add these two lines to the worker user's crontab with `crontab -e`. Replace the example checkout path with its absolute path.

```cron
30-59 9 * * 1-5 /path/to/wolfdesk-options-broker/cron/run-session
* 10-15 * * 1-5 /path/to/wolfdesk-options-broker/cron/run-session
```

The launcher exports the checkout’s `.env`. Starting at 9:30 a.m. Eastern, cron checks each minute for a missing worker so it can recover after a restart. The worker starts only when Alpaca reports the market open. At the reported close (normally 4:00 p.m., earlier on shortened sessions), it finishes any cycle in progress and exits. Holidays are skipped. Use one supervisor per state directory. When switching an existing deployment to cron, stop its detached daemon or disable its always-on systemd service.

## Run continuously under systemd

The optional user service passes `--no-market-session` to keep the process alive between sessions. When reconciliation permits, the worker sleeps until the next open reported by Alpaca. Use cron for deployments that should exit at the close. To deploy the continuous service, create the link below if it does not already exist and keep the private `.env` in that directory. For a migration from the older timer, disable and stop that timer before enabling the service.

```sh
mkdir -p "$HOME/.local/share"
ln -s "$PWD" "$HOME/.local/share/wolfdesk-options-broker"
systemctl --user link "$PWD/systemd/wolfdesk-options-broker.service"
systemctl --user daemon-reload
systemctl --user enable --now wolfdesk-options-broker.service
python3 broker.py interactive
```

Use `systemctl --user disable --now wolfdesk-options-broker.service` to stop this deployment. Stopping the worker suspends monitoring and worker-managed exits. Resting orders and held positions remain at Alpaca. A persistent user manager supports unattended trading across logouts and host restarts.
