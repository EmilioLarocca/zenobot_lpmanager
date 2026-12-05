# DLMM Advisor

A read-only analyst for your Meteora DLMM positions. Every few minutes it checks your open positions. It suggests range, size, entry, exit and rebalance (withdraw and re-add) actions. Those suggestions are based on indicators and on rules learned from your own closed positions. It sends you suggestions on Telegram, and **it never touches your funds**.

## Scalps (quick, tight positions)

Positions held for up to `scalp_max_minutes` (30 by default) are recognised automatically as scalps, for example a 17-bin Spot opened for a minute on a volume spike. They are analysed **after** they close and kept apart from the regular rules:
- **Card in Telegram** within about 5 minutes of closing. It shows hold time, bins, size, fees earned against the loss from price movement, and the conditions at entry: the pool's 5-minute volume, the price move in the 30 minutes before, and whether the pool was under 1 hour old. It ends with how this trade compares with your better-performing scalps.
- **`/scalps`** shows what your history says: win rate, fees against price loss, and results by entry volume, hold time, bin count, pre-entry pump, pool age and size, plus your best setup so far.
- No price replay is needed. Meteora's records give fees, P&L and timing, and one request of 5-minute candles per scalp gives the entry context.
- The same check (one cheap call every 5 minutes) also reports regular positions shortly after they close, with what an exit rule or a different width would have changed.

## Range extensions (chasing the price)

When price runs above your range, you may close and reopen in the same pool with the **same bottom** and a **higher top**. The advisor recognises this: same pool, reopened within `chain_gap_minutes` (10 by default), same lower bin (or the same price within 1.5 bins), higher upper edge. The mirror case (same top, lower bottom) is recognised too. Each step is **not** counted as a scalp or a separate position. The whole chain counts as one trade, with combined P&L, fees and holding time, in every statistic and learned rule. You get a short "🔁 Range extended" card instead of a trade report, and the final close reports the combined result. Cards wait about 3 minutes after a close, so the reopen can be seen first.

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

What does see your address: Meteora's API, because that is how it returns your positions. That information is already public on-chain. Nothing else receives your wallet.

Rebalances are **suggested, not executed**. Executing them automatically would need your private key on the server, which is exactly the risk you wanted to avoid.

## What it does

**Live, every `poll_minutes`, for each open position:**
- Pulls the pool's own price candles from Meteora on your timeframe. After the first check it downloads only the newest candles. It then computes ATR, RSI, ADX/DI, Bollinger bands, EMA20/50 slope, and 1h and 24h change. Jupiter charts can be switched on with `price_source = "jup"`, but are off by default.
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
| **Jupiter (zenobot's busiest API)** | **Never contacted.** Prices come only from Meteora, and with the default settings Jupiter isn't even on the advisor's list of allowed hosts. zenobot's Jupiter limits are untouched. If you ever switch to `price_source = "jup"`, it is capped at 6 calls per minute and pauses for 15 minutes after any 429. |
| **Meteora load** | Learning and live checks have **separate** budgets, so background learning never delays alerts or commands. Learning uses up to `meteora_rpm` (120 per minute), during the first pass only. Live checks use up to `meteora_live_rpm` (60 per minute). After the first check, live checks need about 1 small call per pool every 5 minutes. Meteora allows about 1,800 per minute, and zenobot budgets 300. |
| **CPU, RAM, disk I/O** | Runs at low priority with a CPU cap of 25% and a memory cap of 250 MB, so zenobot always wins (`Nice=10`, `CPUWeight=20`, idle I/O). It typically uses about 40 MB of RAM. |
| **Solana RPC** | zenobot doesn't use one. The advisor reads one transaction per closed position, at most 40 a minute (the public limit is 100 per 10 seconds per IP), and only while learning. |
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
dlmm-advisor params [--json]        # show learned rules and insights (scalps included)
dlmm-advisor report [--json]        # analyse open positions now
dlmm-advisor plan <POOL> [--capital 1000]   # entry check + range/size/exit plan for a new position
dlmm-advisor digest                 # print the daily digest
dlmm-advisor test-telegram
```
These run at low priority too.

**In the advisor's Telegram chat:** `/status` analyses all open positions, `/plan <pool> [capital]` plans a new position, `/learn` re-learns from closed positions, `/params` shows the learned rules, `/scalps` shows what your quick scalps teach, `/help` lists them.

## Updating

```bash
unzip -o dlmm-advisor.zip && cd dlmm-advisor && sudo bash deploy/install.sh   # restarts the service if running
```
Your config, secrets and learned data are kept.

## How the replays are made more realistic

- **Fees follow volume.** In each replay, fees are earned candle by candle from the volume actually traded while the price was in range. They're calibrated so the replay of the real position earns exactly the fees it really earned.
- **Diminishing returns on concentration.** A narrower range earns more per dollar only while your liquidity is a small part of the active bin. How fast that fades is fitted **per pool** from your own positions in it: their liquidity per bin against fees per unit of volume. That needs at least 4 positions in the pool whose liquidity per bin differs at least 2×. Otherwise a default share (`fee_share_prior`, 30%) is assumed.
- **USD or quote token.** With `measure_in = "usd"` (default), SOL pairs are measured in USD using SOL's price history from Meteora's deepest SOL-USDC pool, found automatically. Stops then trigger on USD value, both live and in replays. After an early exit, proceeds are assumed to stay in the quote token until the original close time. `measure_in = "quote"` measures SOL pairs in SOL.
- **Rules by pool type.** Besides market type (ranging, trending up, trending down), rules are learned per pool volatility class: calm, medium or high, by hourly volatility at entry. Live advice uses the most specific group with at least 5 replayed positions, and each message says which group.
- **Candles are kept on disk.** Finished candles never change, so they're downloaded once. Re-learns, resets and restarts reuse them.
- **Out-of-sample check.** Rules are learned from your older 70% of positions and applied to the newest 30%, which they never saw, then compared with what you actually did. This covers range width, stop and exit timing, rebalancing, and the scalp volume levels. Results appear in `/params` and the "Learning finished" message. **A rule that made those recent positions worse is not applied**: the advisor keeps your usual approach or the default, and the message says so.
- **Real liquidity shapes.** For each closed position, the advisor reads the transaction that added its liquidity and decodes the DLMM instruction: Spot, Curve or Bid-Ask (one-sided or balanced), or the exact per-bin weights of a custom add. It needs one read per position, from Solana's free public RPC (no key); set `SOLANA_RPC_URL` in the env file to use your own. The decoded bin range must match the position's range, or the result is ignored and Spot is assumed. Replays then use the real shape. Curve holds more liquidity near the price, so it earns more fees per trade and takes more loss when the price moves; Bid-Ask is the opposite. `/params` compares your results by shape and pool type, and the suggested shape comes from your own results when one shape clearly leads. `doctor` decodes one of your recent positions to show it works.
- When the model changes, older results are re-analysed automatically on the next learning pass.

## Limits

- Shapes are modelled as Meteora's strategies describe them: Curve peaks at the active bin, Bid-Ask peaks at the edges, both linear. Exact per-bin weights are used only for custom adds. If a transaction can't be read (public RPC down or history pruned), that position assumes Spot.
- The public Solana RPC has no service guarantee. If reads keep failing, add a free Helius key as `SOLANA_RPC_URL`.
- The out-of-sample check measures gains on replays, so it's only as good as the replay model. Read it together with the model check.
- Volume per candle comes from Meteora's candles. Their unit isn't documented, but every use is calibrated per position or per pool, so the unit cancels out.
- Meteora returns at most about 72 candles per request. The advisor adapts and caches them.
- Run `python3 -m unittest discover tests` for the offline test suite. It uses a simulated Meteora.
