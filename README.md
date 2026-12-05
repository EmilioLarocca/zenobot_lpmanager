# DLMM Advisor

A read-only analyst for your Meteora DLMM positions. Every few minutes it checks your open positions. It suggests range, size, entry, exit and rebalance (withdraw and re-add) actions. Those suggestions are based on indicators and on rules learned from your own closed positions. It sends you suggestions on Telegram, and **it never touches your funds**.

## Security model

| Risk | How it's handled |
|---|---|
| Funds stolen if the server is compromised | The tool only needs your **public** address. It has no signing code. It refuses to start if the wallet value looks like a private key, a byte array or a seed phrase. An attacker who gets into the server can read data that is already public on-chain, and that's all. |
| Address leaked in logs or messages | Wallets and tokens are masked everywhere, e.g. `9WzD…AWWM`. Telegram messages never contain the full address. |
| Talking to unexpected servers | Outbound HTTPS only, through a hard allowlist: `dlmm.datapi.meteora.ag`, `api.jup.ag`, `api.telegram.org`. Plain HTTP and any other host are refused in code. |
| Inbound attacks | No port is opened, and there is no web UI. |
| Process compromise | systemd sandbox: dedicated `dlmmadv` user with no shell, read-only code, a write-only data dir, no capabilities, a syscall filter, a 250 MB memory cap and a 25% CPU cap. |
| Secrets on disk | `/etc/dlmm-advisor/env` is root-only (600). systemd injects it, and the service user cannot read the file. The database is 600. |
| Someone else controlling the bot | It answers only your `TELEGRAM_CHAT_ID`. Every other chat is ignored. |

What does see your address: Meteora's API, because that is how it returns your positions. That information is already public on-chain. Jupiter only receives token mints, never your wallet.

Rebalances are **suggested, not executed**. Executing them automatically would need your private key on the server, which is exactly the risk you wanted to avoid.

## What it does

**Live, every `poll_minutes`, for each open position:**
- Pulls pool-price candles on your timeframe and computes ATR, RSI, ADX/DI, Bollinger bands, EMA20/50 slope, and 1h and 24h change. Token prices come from Jupiter charts, with the pool's own Meteora OHLCV as a fallback and cross-check.
- Classifies the market as `range`, `trend_up` or `trend_down`.
- Measures where the price sits in your range, how long it has been out of range, your P&L, your peak P&L, your fees, the pool's fee/TVL and your position size versus your bankroll.
- Decides on one action:
  - `EXIT`: stop hit, crash, out of range too long while trending away, or blacklisted pool.
  - `REBALANCE`: out of range in a market where re-centring has paid off. Includes the suggested new range and the fee breakeven time.
  - `RESHAPE`: still in range, but price is at the edge and trending toward it. Shift the range before it breaks.
  - `WATCH`: out of range but within the learned patience window.
  - `TAKE_PROFIT`: giving back a large part of the peak P&L.
  - `HOLD`
- Always shows a **suggested range**: width = learned multiple × volatility over your typical holding time. Placement follows the trend. It also suggests a shape (Spot, Bid-Ask or Curve) and the number of bins needed, and tells you when that's more than one position can hold.
- Telegram alerts fire only when the action changes. Urgent ones repeat every 2h while they stay active. A daily digest is sent at `digest_hour`.

**Learning from closed positions** (on start, daily, and whenever a position closes). It uses Meteora's own pool candles, fetched once per pool. Pools with no new closed positions are skipped, so after the first pass a re-learn takes seconds. The first pass over a big history (hundreds of pools) takes roughly 20 to 40 minutes. It logs its progress and can be interrupted and resumed. The service does it in the background, so monitoring starts right away.
1. For each closed position it rebuilds the price path the position lived through. It then calibrates a fee rate so the model reproduces the fees you actually earned.
2. It replays alternatives on that same path:
   - **Range width**: the same entry with narrower or wider ranges, 0.5× to 8× volatility. Fees scale with liquidity concentration.
   - **Exit rules**: exiting after 0.5h to 48h out of range, and/or at a 3% to 20% stop.
   - **Rebalancing**: withdraw and re-add centred on the price after 0.5h to 24h out of range, minus `rebalance_cost_pct`.
3. It aggregates the results per market regime at entry, with a penalty on downside deviation. Small groups are blended toward the global answer.
4. **A rule only changes when it beats what you actually did** in a paired comparison: at least +0.2 points per position and at least one standard error. Otherwise it keeps your habit. This stops it from chasing noise.
5. It also works out position size (¼ Kelly from your win rate and average win/loss, capped), entry-timing statistics (your results by RSI and Bollinger position at entry), best and worst pools, where your losses come from, and manual rebalances it detects.
6. **Model check**: it reports how closely the replay reproduces each position's real P&L, so you can see whether to trust the counterfactuals.

## Running next to zenobot_alerts (same server)

Same server, separate everything else: the advisor has **its own Telegram bot and chat**. Only the `zenobot` CX23 is shared, and the advisor is built not to affect the bot:

| Shared resource | Why there's no conflict |
|---|---|
| **Telegram** | A separate bot, created with @BotFather; Telegram bots are free. Each bot has its own token and its own chat, so nothing crosses over. As a safety net, the installer rejects zenobot's token. The service and the CLI also **refuse to start** if the advisor's token belongs to zenobot's bot, even after a token reset. If another program ever reads the same bot's messages, the advisor turns its own commands off instead of fighting over them. |
| **Server IP and Jupiter limits** | zenobot uses `api.jup.ag` heavily. The advisor is capped at 6 Jupiter calls per minute (hard ceiling 12). It actually uses about 0.4 per minute: one per pool every 5 minutes, because SOL pairs are fetched directly in SOL. Learning uses **Meteora** candles only: zero Jupiter calls. After any 429 it **stops calling Jupiter for 15 minutes** and switches to Meteora. It never retries. |
| **Different IP for Jupiter** | The advisor calls Jupiter over the server's **IPv6** address. zenobot's Docker container uses IPv4 only, so Jupiter sees two different addresses, each with its own limits. If IPv6 doesn't work, it falls back to IPv4 automatically, with the budget above still applying. `doctor` shows which one is in use. |
| **Meteora** | At most 60 calls per minute, and typically far fewer. zenobot budgets 300 per minute against a limit of about 30 per second. |
| **CPU, RAM, disk I/O** | Runs at low priority with a CPU cap of 25% and a memory cap of 250 MB, so zenobot always wins (`Nice=10`, `CPUWeight=20`, idle I/O). It typically uses about 40 MB of RAM. |
| **Ports, firewall, Docker** | No ports opened. `ufw`, Docker and Caddy are not touched. It is a plain systemd service on the host. |
| **Files** | It uses `/opt/dlmm-advisor`, `/etc/dlmm-advisor` and `/var/lib/dlmm-advisor`. The sandbox makes `/opt/zenobot_alerts`, `/var/lib/docker` and the Docker socket **invisible** to it. The installer only *reads* zenobot's `.env`, to check that the advisor's bot is a different one and to suggest your chat id. |
| **Commands** | `dlmm-advisor …` vs `zenobot …`: different names, no overlap. |

`deploy/uninstall.sh` removes everything the advisor installed and nothing else.

## Install on the server

**First, create the advisor's bot (2 minutes, free):**
1. In Telegram, open **@BotFather** and send `/newbot`.
2. Name it, e.g. `DLMM Advisor`. Give it a username ending in `bot`, e.g. `emilio_dlmm_advisor_bot`.
3. Copy the token it gives you.
4. Open the new bot and press **Start**. A bot can't message you until you do.
5. Your chat id is the same number you used for zenobot. @userinfobot shows it, and the installer suggests it.

From your computer:
```bash
scp dlmm-advisor.zip root@167.233.17.24:~
ssh root@167.233.17.24
```
On the server:
```bash
apt-get install -y unzip            # only if unzip is missing
unzip dlmm-advisor.zip && cd dlmm-advisor
sudo bash deploy/install.sh         # paste the NEW bot's token, your chat id and your PUBLIC address
dlmm-advisor doctor                 # checks APIs, data formats and coexistence
dlmm-advisor learn                  # first learning pass (a few minutes)
dlmm-advisor report                 # analysis right now
sudo systemctl enable --now dlmm-advisor
journalctl -u dlmm-advisor -f
```
You can also use the Hetzner web console (the `>_` button) instead of `ssh`. Upload the zip with `scp` from your computer first.

## Commands

```
dlmm-advisor doctor                 # config + connectivity + data-format check
dlmm-advisor learn [--reset] [--json]  # analyse closed positions, update rules (--reset: start over)
dlmm-advisor params [--json]        # show learned rules and insights
dlmm-advisor report [--json]        # analyse open positions now
dlmm-advisor plan <POOL> [--capital 1000]   # entry check + range/size/exit plan for a new position
dlmm-advisor digest                 # print the daily digest
dlmm-advisor test-telegram
```
These run at low priority too.

**In the advisor's Telegram chat:** `/status` analyses all open positions, `/plan <pool> [capital]` plans a new position, `/learn` re-learns from closed positions, `/params` shows the learned rules, `/help` lists them.

## Updating

```bash
unzip -o dlmm-advisor.zip && cd dlmm-advisor && sudo bash deploy/install.sh   # restarts the service if running
```
Your config, secrets and learned data are kept.

## Limits

- The value model assumes a **Spot** distribution (equal value per bin). Curve and Bid-Ask positions are approximated. The model check in `params` tells you how far off it is on your own history.
- Fees in the replay scale with concentration (same capital over fewer bins earns more per bin). That's first-order: it ignores your liquidity becoming a large share of the active bin.
- Counterfactuals are measured in the pool's quote token (SOL or USDC). USD P&L also moves with SOL's own price.
- `api.jup.ag/_datapi/v2/charts` is Jupiter's internal chart feed, not a documented API. zenobot uses the same feed. If it changes, the tool falls back to Meteora's pool OHLCV automatically, and `doctor` will show it.
- Learned rules need history. Until you have `min_samples` (8) usable closed positions, defaults are blended in, and the messages say so.
- Run `python3 -m unittest discover tests` for the offline test suite. It uses a simulated Meteora and Jupiter.
