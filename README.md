# Wolfdesk options paper broker

Standalone Python 3.11+ Linux worker. Wolfdesk provides directional research, Alpaca Paper owns orders and fills, and SQLite records this worker’s decisions. The project runs from a fresh checkout with the Python standard library and system timezone database.

## Wolfdesk platform and API access

Wolfdesk is a stock and options research platform. Its screener helps traders find stocks by momentum and volatility, then compare ranked calls and puts by expiration and liquidity. Traders can review news and insider transactions alongside each stock’s technical indicators. Trading communities can also schedule research briefings for their Discord channels. See the [Wolfdesk platform guide](https://www.wolfdesk.app/documentation).

To request a Wolfdesk API key for this broker, email [tradingsystemsfl@gmail.com](mailto:tradingsystemsfl@gmail.com).

## Project layout

The `wolfdesk_broker/` package contains the application. Use `scalp.py` for newsletter and bounce entries, `strategy.py` for the optional screener strategy, `trading.py` for position management, and `orders.py` for Alpaca order submission and reconciliation. The provider HTTP client lives in `api.py`. Session and quote validation live in `market.py`.

The daemon and interactive monitor share the SQLite journal through `journal.py`. Their entry points live in `daemon.py` and `monitor.py`, with command dispatch in `cli.py`. Edit `strategy.toml` to adjust the strategy parameters. Run `python3 -m unittest -v` from the project root to test the trading flow and CLI.

## Research and execution

The default `newsletter_bounces` strategy buys one standard call or put in Alpaca Paper. It checks two sources during the regular session.

1. **Daily options newsletter.** The broker reads the current trading day’s Wolfdesk top-ten report from `/agent/report/top-options/10?horizon=today`. It follows rank order and the report’s long call or long put direction. It tries any listed single-leg contract recommendations first. When a ranked name has no executable recommendation, it searches the current option chain for the same stock and direction. Spread ideas require a separate multi-leg strategy.
2. **Intraday bounces.** The broker scans up to 40 tier-one stocks and ETFs by average dollar volume, plus the newsletter names. It uses Alpaca IEX five-minute stock bars. A bullish SMA bounce tests the 20-bar simple moving average from above and closes back above it. A bullish Bollinger bounce tests the lower band and closes back inside. Both require a rising close above the candle open. The bearish patterns mirror these rules for puts. The bands use two population standard deviations of the 20 preceding closes. Only completed regular-session candles can trigger entries. Bounces rank by the size of the confirming price move.

Either source can authorize a trade on its own. The broker starts with the newsletter. After a filled newsletter trade it checks fresh bounces first, and after a bounce trade it starts with the highest-ranked newsletter idea again. When one source has no executable candidate, the other can continue trading. Both paths skip the gauntlet. The broker records the entry source, direction, signal time or newsletter rank, contract source, and bid and ask in the order journal. A stock and direction can produce one attempt per five-minute window. A new window can produce another trade after the prior position closes and the one-minute cooldown ends.

For chain selection the broker examines strikes within 3% of spot, expirations 1–60 days out, and contracts with at least five contracts of daily volume. It favors tight spreads, expirations around one week away, and strikes close to spot. Each entry requires an active standard contract, a fresh two-sided quote with a spread of at most 5%, sufficient buying power, and a premium within budget (default $750). The broker places a one-contract limit buy at the observed ask and cancels an unfilled entry after two minutes. It holds one bot position at a time and permits 20 entry attempts per session.

The profit target is **5% of the option entry fill**. When the executable bid reaches that gain, the broker places a sell-to-close limit at the observed bid. At a 10% loss it submits a market exit. It also flattens in the final 30 minutes of the session. Polling, quote changes and actual fills affect realized returns. While a position is open, the monitor shows the bid, its gain or loss from the fill, and both exit thresholds. Closed trades contribute to the session’s gross realized P/L before fees.

The hosted newsletter route can return a saved issue or queue an analysis. If it is unavailable, the worker retries and can use a matching daily issue in `state/options-newsletter.json`. To enable automatic regeneration on a host that also runs Signalbot, set `BROKER_LOCAL_SIGNALBOT_DIR` in the broker’s private `.env` to the built Signalbot checkout. The worker starts a temporary loopback-only instance of its agent API, requests the current day’s report, polls the job and saves its verified picks atomically. Generation runs in the background with email and Discord delivery disabled. The bounce scan continues during generation.

The earlier screener strategy is available with `entry_strategy = "research"`. Set `require_retest = true` for support-retest entries, `allow_thesis_entry = true` to accept a confirmed daily thesis, and `require_gauntlet = true` to require Signalbot’s full four-gate review for this strategy.

## Configure

Edit [strategy.toml](strategy.toml) or set `BROKER_STRATEGY_FILE` in the service’s `.env` to an absolute path to a TOML file containing only the settings to override. Each cycle reloads the settings. From the same environment, run `python3 broker.py config` to validate and print effective values without contacting either platform. Percentages use percentage points, so `5.0` means 5%.

| Settings | Effect |
| --- | --- |
| `entry_strategy` | Choose `newsletter_bounces` or `research`. |
| `take_profit_pct`, `stop_loss_pct`, `take_profit_enabled`, `stop_loss_enabled` | Premium exit thresholds and independent switches. Changes apply to held positions at the next check. |
| `require_retest`, `support_field`, `bar_minutes`, `approach_distance_pct`, `touch_tolerance_pct`, `signal_valid_seconds` | Control support-retest confirmation for the research strategy. Supported bars are 5 and 15 minutes. |
| `allow_thesis_entry`, `min_thesis_conviction` | Allow a passing daily thesis to substitute for a required retest in the research strategy. The minimum is a whole-number directional conviction score from 1 to 100. |
| `allow_reentry`, `max_entries_per_session`, `reentry_cooldown_minutes` | Controls subsequent trades across the account. Disabling re-entry ends new entries for the session after a filled exit. Canceled and rejected scalp entries count against the attempt limit. |
| `entry_limit_at`, `entry_timeout_seconds`, `max_entry_spread_pct`, `quote_max_age_seconds` | Bid or ask limit price, order lifetime, liquidity and data freshness. |
| `min_dte`, `max_dte`, `min_volume`, `min_contract_score`, `allow_watchlist` | Expiration limits apply to both strategies. `min_volume` applies to chain alternatives. The contract score and watchlist controls apply to the research strategy. |
| `flatten_before_close_minutes` | Entry cutoff and start of session liquidation. |

`MAX_PREMIUM_USD` in the environment sets the maximum premium for a one-contract entry. The daemon’s `--interval` flag sets the polling interval (15 seconds by default). Worker-managed stops require the daemon to be running during the session.

## Run the project

Clone the project on a Linux host with Python 3.11+ and the system timezone database. Both `python3 -m wolfdesk_broker` and the `broker.py` launcher load defaults from the private `.env` next to `broker.py`. Use one literal `KEY=value` assignment per line and quote values containing spaces. Exported environment variables take precedence. On a fresh install, create a private `.env` from [.env.example](.env.example).

For Wolfdesk research, set `WOLFDESK_AGENT_ENDPOINT=https://www.wolfdesk.app/agent` and put your agent session cookie value in `WOLFDESK_AGENT_COOKIE_VALUE`. For paper trading, set `ALPACA_API_KEY` and `ALPACA_API_SECRET` to your Alpaca Paper credentials.

```sh
python3 broker.py daemon
python3 broker.py interactive
```

`daemon` checks the Alpaca paper clock. During an open session it prints its PID, detaches, and runs a trading cycle every 15 seconds. At the reported close it finishes any cycle in progress and exits. A launch outside market hours exits successfully. The cron schedule below starts the next session automatically. Use `daemon --interval 30` to change the polling interval. Recoverable provider errors are recorded and retried. To stop a detached worker early, send SIGTERM to its printed PID.

`interactive` opens a read-only view of recent decisions and journaled orders. Enter refreshes orders. Type **q** followed by Enter to leave the monitor while the daemon continues. Use `interactive --snapshot` for a single display. A second terminal only needs access to the same state directory to watch activity.

`config` shows effective settings, `once` runs one trade cycle while the daemon is stopped, and `status` reconciles orders with Alpaca. By default the SQLite journal lives in `state/` next to the script. Set `BROKER_STATE_DIR` to an absolute path to retain the same account journal when relocating the checkout. The worker serializes orders and recovers uncertain submissions using stable Alpaca client order IDs. The monitor retains the last 2,000 activity events. Order history persists separately.

## Run during trading hours with cron

On a host where cron uses `America/New_York`, add these two lines to the worker user's crontab with `crontab -e`. Replace the example checkout path with its absolute path.

```cron
30-59 9 * * 1-5 /path/to/wolfdesk-options-broker/cron/run-session
* 10-15 * * 1-5 /path/to/wolfdesk-options-broker/cron/run-session
```

The launcher exports the checkout’s `.env`. Starting at 9:30 a.m. Eastern, cron checks each minute for a missing worker so it can recover after a restart. The worker starts only when Alpaca reports the market open. At the reported close (normally 4:00 p.m., earlier on shortened sessions), it finishes any cycle in progress and exits. Holidays are skipped. Use one supervisor per state directory. When switching an existing deployment to cron, stop its detached daemon or disable its always-on systemd service.

To restart this cron-managed broker during market hours, find its PID with `ps -eo pid,args | grep '[b]roker.py daemon'` and send `kill -TERM <PID>`. The worker finishes its current cycle and cron launches a replacement at the next scheduled minute. Run `python3 broker.py interactive --snapshot` to see the daemon status and reconciled trades.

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
