# Option Selling App

## Automatic Greeks + OI for Nifty option selling

**Single-session backtests** — Choose a saved Dhan dataset and click **Run backtest**. When OI is missing, the app checks the dated NSE catalog and cached history, then requests matching Dhan data if needed. It joins OI by expiry, strike, CE/PE and exact minute, preserving the original premium candles. Expired later series have narrower rolling coverage. If OI remains unavailable, import verified minute OI or use **Run with nearest expiry instead** for a separate result with that session's nearest expiry. An HTTP 401 requires a valid Dhan access token in **Connection** for uncached data. Neither action rewrites the saved dataset.

1. Open **Strategy settings → Management profile → Automatic Greeks + OI**. Select the Nifty setups you want. Set the earliest entry to **09:16** to include opening setups. Save changes. Other profiles remain available. Existing sessions keep their settings.
2. Open **Backtesting → Adaptive Nifty spread comparison**. Set the start date, last development date and final validation date. All dates use IST. Reserve later dates before looking at their results. Choose **Download and compare A–E** and open the completed job. **Open saved adaptive reports** also lists earlier comparisons.
3. Review matched results, excluded dates and the independent E results. Click a session for the setup, strikes, prices, risk limits and minute decisions. The CSV contains the E sessions. Historical IV and Greeks use the selected option's prior completed candle. Dhan OI and IV are retained when available. CSV option rows accept optional oi, iv and spot columns. Older premium-only data cannot supply historical OI.
4. For paper trading, select the nearest expiry on **Trading desk**, choose **Paper** and arm before the signal. Keep the server running. Use **Load decisions** to inspect the journal. Live requires a reviewed matching A–E report ID with completed E trades on matched dates in each period, explicit LIVE confirmation and the usual broker checks. This is a mechanical check only. A losing report can pass. Changing settings needs a fresh comparison. No backtest submits orders.

### Testing flexible entries without changing live orders

In **Backtesting**, select the opening strike rule and check **Test flexible entries against current rules**. Run a single session or **Download and compare A–F** for a date range. The checkbox applies the strike override to both tests. E is the current fully managed profile and F is the entry experiment. The E/F summary excludes dates incomplete in either version. The full range table uses dates complete across all six profiles. F supplies the main chart, details and CSV. These reports cannot authorize live trading.

- Both runs require the configured Nifty price-action confirmation and share the lower of the saved risk budget and INR 3,000. Existing daily loss, sizing, protective leg, capital, cost and stress limits still apply. Planned loss can differ from realized loss.
- F uses the confirmed Nifty direction as its entry trend until 09:36 IST, when the 21st minute closes. The normal EMA test applies from then on. A short call for a bearish signal or a short put for a bullish signal earns 0.15 score for falling premium and loses 0.15 for rising premium. Rising OI adds up to 0.05 plus 0.05 for two consecutive increases. Falling OI subtracts up to 0.05. Positive observed OI and volume are required on both legs. At 09:16, only the completed opening candle is available. Its open-to-close premium move is used and the OI change score is zero. Later checks compare the same contract at consecutive minute closes.
- F checks adverse fills against 1% of each leg's last observed premium, with a floor of INR 0.50 and a ceiling of INR 3. Estimated fills still use the next open with the saved slippage cost. The risk reserve uses at least the original exit buffer.
- A declined order can be reconsidered at +1, +2 and +3 minutes with freshly selected strikes and updated risk. A failed confirmation level, broken session extreme, invalid gap or shortcut, opposite directional breakout, opening deadline or square-off ends retries. First-colour setups without an explicit breakout use the confirming candle's open. Missing required history is reported separately. Only the accepted trade starts the management clock.
- The **Flexible entry checks** table records each check and its reason. Paper and live sessions continue using the original rules.

### Choosing an opening short strike

Use **Backtesting → Opening short strike for this backtest** to try a mode with either single-dataset button. This leaves saved settings unchanged. Use **Strategy settings → Automatic Greeks + OI → Opening short strike** to save a mode for range comparisons, paper and live. In A–E reports, A and B keep the original parameters, C applies the new strike rule without OI, and D and E apply it with OI. Live requires a matching report. Older reports count as OTM only.

| Opening rule | Candidates |
| --- | --- |
| OTM (default) | Short beyond the session extreme, 0.15–0.35 absolute delta |
| ATM | Nearest 50 to the last completed Nifty close, rounding midpoint ties up |
| ITM | One 50-point step above ATM for bullish puts or below ATM for bearish calls |
| Automatic ATM or ITM | Compare ATM with one-step ITM when the closed-minute trend aligns. With OI enabled, ITM also needs rising short OI and a falling short premium. Otherwise only ATM can qualify. |

ATM and ITM allow absolute delta from 0.25 through 0.75. The score favours 0.50 for ATM and 0.60 for ITM, with credit after costs, risk, theta and OI evidence. For Nifty 25,842.50, bearish ATM is 25,850 CE and ITM is 25,800 CE. A higher credit may include intrinsic value. Compare net results, drawdown and trade count across dates. No mode guarantees profits.

These three alternatives relax the requirement to sell beyond the session extreme for original entries only. Enabling the explicit structure filter still enforces it and may prevent entry. The session extreme remains the management reference. Missing strikes are never replaced by an unrelated option. Opposite adjustments and rolls retain the OTM search. Every spread still needs a protective leg, available risk and sufficient capital.

### Rules and limits

- The shared Nifty scan uses the stock engine's spot and near-month futures daily references, setup filters, round-level and second-sweep logic and 09:45 check. The breakout clock still affects entry direction. It does not delay management. A long buys a lower put and sells a higher put. A short buys a higher call and sells a lower call.
- Historical scans use the pre-session NSE contract catalog to resolve expiry and units. Expired history maps WEEK 1 to that expiry and keeps the actual strike at each timestamp. Listed derivatives use verified security IDs in a fixed opening range of ±750 points. The cache is separate from legacy history. Use refresh to redownload option data. An absent held contract makes a session incomplete.
- One-minute OI changes compare the same expiry, strike and type. A 09:16 opening signal lacks two intraday observations and can be skipped. Live snapshots are sampled each minute and can differ from historical candles. Paired PCR uses covered strikes only. With OI enabled, the default OTM short needs non-falling OI, liquidity on both legs and a strike beyond the observed session extreme. Two consecutive OI increases improve its score. The OTM engine considers credit after estimated costs, distance from 0.25 delta, theta and adverse shocks across 0.15–0.35 delta and widths of 50, 100, 150 and 200 points.
- **Lots** is a ceiling. The default INR 3,000 trade budget, daily loss and capital limits constrain whole lots. Projected expiry loss includes an allowance for estimated fees and closing slippage. Stress limits use negative gamma for a 50-point shock and negative vega for a two-point IV increase. Live Greeks use Dhan conventions. These are scenarios, not guaranteed loss bounds.
- The initial spread freezes the INR stop and target. Target choices are 20%, 25% or 30% of credit, capped by the saved target. Stops use combined after-cost P&L and the saved stop percentage of initial credit, capped by trade and daily limits. Price gaps, sequential fills and connectivity can lead to larger losses. Square-off and exits are managed by the app.
- After 21 completed candles the trend check uses the 9 and 21 EMAs, slope of the slower EMA and two closes on the trend side of the faster EMA. A break of the frozen setup level can also trigger evaluation. A losing position needs adverse premium and confirming risk evidence. The engine may hold, reduce whole lots, add a protected opposite spread, close and roll farther away, or exit. New spreads must pass risk checks. A hedge must reduce absolute delta at least 10% and lower combined modeled stress including costs. A roll must pass again after realizing the close. Rejections can be reconsidered. The initial release supports zero or one original trade and zero or one filled adjustment per session.
- A uses the legacy strategy fields. B uses unified signals and a fixed directional spread subject to budget. C adds dynamic Greeks. D adds OI. E adds active management. A session with incomplete data in any version is excluded from every matched comparison. Skips are zero trading activity. Win rate counts closed trades, drawdown includes minute marks and profit factor is undefined without losing trades. Simulated entries use minute opens plus slippage as proxies for the one-second delay. Historical bid/ask and broker margin are unavailable.

## Start the app in PowerShell

```powershell
Set-Location E:\option_selling
.\.venv\Scripts\python.exe .\run.py
```

The browser opens automatically at **http://127.0.0.1:8010**. Keep the PowerShell window open while the app is running. Activating the virtual environment is not required with this command.

For sign-in, open `data\admin-password.txt` locally and use the password stored there. Keep this file private.

### Start without opening a browser

```powershell
Set-Location E:\option_selling
.\.venv\Scripts\python.exe .\run.py --no-browser
```

### Use a different port

```powershell
.\.venv\Scripts\python.exe .\run.py --port 8011
```

Then open **http://127.0.0.1:8011**.

## MA Gap Mix on signal charts

Open **Nifty Signals**, **Bitcoin Futures** or **Natural Gas**. Expand **MA Gap Mix** at the top of the page, choose a research entry and exit, then select **Save & apply**. Each page remembers its own settings. Original liquidity signals remain visible. Changing research settings has no effect on real or paper orders, option premiums or saved trading results.

| Market | Candle source | Existing setup | MA Gap Mix |
| --- | --- | --- | --- |
| Nifty 50 spot | Dhan | 1 minute | 3 minutes |
| BTC/USDT perpetual | CoinDCX | 5 minutes | 5 minutes |
| Standard Natural Gas future | Dhan | 5 minutes | 5 minutes |

The Nifty bucket beginning at 09:15 uses the 09:15, 09:16 and 09:17 candles. Its value is known at 09:18 IST. A 09:19 signal uses that reading. The next update is at 09:21. Before the first bucket closes, the most recent reading is from the previous regular session. Markers sit on the last contributing candle and the panel shows the time the result became known.

The default source is the average of open, high, low and close. The Blend averages the percentage gaps for EMA 9/26, EMA 20/55, SMA 50/200 and source versus SMA 20. Each gap is 100 times the difference divided by its slower average. Click a histogram bar to inspect its candles.

**2 sessions** shows the full previous trading session alongside the selected session or the completed part of today. Both sessions show setup entries and MA Gap Mix zero crosses. Blue **▲ Indicator Long** marks an upward cross and orange **▼ Indicator Short** marks a downward cross. A count like **×3** groups nearby labels. Zoom in or select a time under **Previous setups** or **MA crossover signals** to inspect an individual candle. The previous session needs its own earlier reference and warm-up data. A warning identifies unavailable signals. Viewing previous entries leaves the selected session’s trade count and P&L unchanged.

| Research entry | Rule |
| --- | --- |
| Existing liquidity (default) | Use the original setup. |
| MA Gap only | Cross from zero or below to positive for long, or zero or above to negative for short. |
| Liquidity + direction | Wait for a positive Blend for long or negative for short. |
| Either signal | Take the earliest signal. Skip simultaneous opposite signals. |
| Liquidity + momentum | Require two consecutive increases for long or decreases for short by default. The Blend may still be on the other side of zero. |

The two confirmation modes check immediately and for up to three further setup candles by default. A touch of the original stop cancels the wait. A second simulated entry requires a first stop and a fresh same-direction signal. Uncheck **Filter second signal** to use a fresh price reversal alone.

**Backtest** compares all five modes on the same complete sessions using the selected exit settings. For Nifty, choose a saved option-buying run and then **Compare all sessions in this run**. The simulation uses the Nifty spot chart. Bitcoin and Natural Gas compare the selected dates automatically.

- Simulated fills use the next setup candle open. A signal at the last close cannot fill in that session. Open positions close at session end. A stop takes priority if the same candle touches both stop and target.
- Existing exits use the setup stop and Nifty's 60-point trailing trigger. Bitcoin and Natural Gas use the stop and session end. A standalone crossover uses its own candle extreme for a swing stop.
- ATR exits use Wilder ATR on the indicator timeframe. The default stop distance is one ATR and the target is four times this distance. Optional trailing replaces the target exit. Hybrid keeps the swing or day stop and activates candle trailing at the ATR target. A long exits after a red close below the latest green low, with the opposite rule for shorts.
- Net results use price movement times units, with per-side slippage and one round-trip cost per trade. Defaults are one underlying unit and zero costs. Set these inputs before comparing outcomes. Drawdown is measured at trade closes. Profit factor is undefined without losses.

Each calculation starts with at least 500 preceding complete indicator candles. That normally takes four regular Nifty sessions, two Bitcoin sessions or three Natural Gas sessions. The local database caches market data, indicator results, signals and settings. Live updates reuse rolling calculations. Natural Gas history stays separate by expiry and security ID. Missing warm-up data is reported and the affected session is excluded from the comparison.

## Bitcoin Futures signals

Open [Bitcoin Futures](http://127.0.0.1:8010/#bitcoin) in the sidebar. It uses public [CoinDCX futures data](https://docs.coindcx.com/) for the BTC/USDT perpetual contract (`B-BTC_USDT`). No broker credentials are needed. The workbench login still applies. Liquidity markers show reference prices. MA Gap Mix reports simulated trades separately. This page never submits orders.

- **Live market** subscribes to `B-BTC_USDT_5m-futures` while the page is in use. The live quote can change during a candle. The chart and signals use completed five-minute bars only. REST supplies initial history and fills gaps after disconnection. If any expected bar remains missing, the session is marked incomplete.
- **Backtest** accepts 1–31 completed session dates, including weekends. Each date identifies the 05:30 IST opening (00:00 UTC). The session contains 288 candles through the next 05:30 IST. Times marked **(+1d)** fall on the next local calendar date. Complete historical days are cached in the local database.
- The previous 24-hour candle sets long, short or flat bias. Select a **5, 8, 12 or 24 hour** reference window. The default five hours run from 00:30 to 05:30 IST. Both neighbours on each side must lie in the window, with strictly lower highs or higher lows than the pivot. Gray markers show pivots broken after confirmation but before session start. **Ignore already-swept swings** excludes them by default. Turning off **Weekend signals** skips Saturday and Sunday entries without erasing their history.
- A long needs a break below a reference low, a green close above the most recent red high, a later touch or break of the lowest low through that virtual reversal, then a fresh bullish reversal on a subsequent candle. Shorts mirror the rule. The chart allows one fresh same-direction re-entry after the first stop. The two-session chart and focus controls work as described below.

For both Bitcoin and Natural Gas, the first real signal uses the lowest low for a long or the highest high for a short from the virtual stop candle through confirmation. That level stays fixed. If a later candle touches or crosses it, both candles of a fresh reversal must form after that stop candle. No new sweep or virtual trade is required. The second signal uses the extreme from the first stop candle through the new confirmation. The scan ends after the second stop or at session close.

## Natural Gas signals

Save valid Dhan credentials under **Connection**, then open [Natural Gas](http://127.0.0.1:8010/#natural-gas) in the sidebar. This independent analysis page never sends orders. It shows up to two confirmed entries per session and their stops. The MA Gap Mix panel reports simulated fills and performance separately.

- **Live market** loads today's completed five-minute candles and checks again after each five-minute close while the page is visible. Reopening the page reconstructs the sequence from the session open.
- **Backtest** accepts up to 31 calendar days of completed sessions. Select a date in the results to inspect that session. **Previous session** shows the entire prior trading day. Shading marks the final five hours used to identify swings.
- **2 sessions** is the default for Live and Backtest. It plots the full preceding trading session alongside the selected session on the same contract. The dashed divider marks the next opening. The shaded five hours determine swing eligibility. Select the amber swing-to-sweep button to zoom to both candles. Those times are candle starts in IST.
- Select a colored event above the chart or an entry in the signal or swing table to zoom directly to its candle. Event times show when the bar closed. The crosshair shows its start time.
- Drag the price axis vertically or the time axis horizontally to stretch the chart. Use the wheel or pinch to zoom, drag the plot to pan and drag the handle below it to change the height. **Auto price** fits the visible candles. **Fit all** resets both axes. **Expand** fills the browser window and Escape restores the page.
- The chart uses a local copy of [TradingView Lightweight Charts](https://www.tradingview.com/lightweight-charts/) 5.4.0. Its license and notice are in `app/static/vendor/lightweight-charts-5.4.0`.
- Both views use the nearest unexpired standard MCX NATURALGAS future in the [Dhan instrument master](https://images.dhan.co/api-data/api-scrip-master-detailed.csv), including on expiry day. Replay uses this same contract for every selected date. It does not stitch expired futures together. Confirm the expiry and data coverage shown on the page.

The previous trading session's first five-minute open and last five-minute close determine the full-day bias. Green means long, red means short and a flat session gives no entry. The scan uses the last available session within ten calendar days. Regular [MCX energy hours](https://www.mcxindia.com/market-operations/trading-surveillance) are 09:00 to 23:30 or 23:55 IST. Missing five-minute bars and shortened sessions are flagged. The final five hours must contain the pivot and both neighbours on each side. Equal highs or lows disqualify a pivot on that side.

For a long, the first move strictly below a previous swing low starts the setup. A green close above the latest red high creates a virtual entry. The virtual stop is the lowest low from the sweep through that reversal, inclusive. A later candle must touch or cross the stop. A fresh reversal on a subsequent candle confirms the first entry. Shorts reverse those comparisons, using the highest high for the virtual stop. The **Candle** column shows the start time and **Known at** shows the close time in IST. Prices are signal references, with no assumed fills.

## Stop the app

Before stopping, exit active trading sessions and verify that Dhan positions are flat. Then press **Ctrl+C** in the PowerShell window. Stopping the server does not close broker positions.

If port 8010 is already in use, first check whether the app is already running at **http://127.0.0.1:8010**.

## Check latency in paper mode

1. Start one workbench process. Verify your Dhan connection and open **Latency**. Dashboard events use a local authenticated WebSocket and fall back to HTTP if it disconnects.
2. Arm the desired **Paper** session before the opening minute. The feed starts on demand. The live Signals view can also start it during market hours. Check the instrument count and last tick age. A connected socket alone does not establish price freshness.
3. Review **Latency** after a signal. A candle labelled 09:36 completes at 09:37 IST. With the one-second rule, the submission delay is measured from 09:37:01. A positive number means the application submitted later. The entry window, fresh quotes, quantity, margin, pending orders and position checks still apply.
4. Compare the latest and P95 values over multiple sessions. The page keeps at most 256 observations per measurement in memory and resets on restart. Order acknowledgements are separate from detected fills. An exchange timestamp appears only when the trade report supplies one. Paper fills are simulated. Slippage compares the entry fill with the decision bid or ask.

The stream subscribes to Nifty, its near future, the Nifty 50 universe, nine sector indices and nearby contracts when their instrument IDs resolve. It builds closed one-minute and aligned three-minute bars, preloads nearby Nifty premium history and uses REST for gaps and reconciliation. A partial subscription minute is ineligible. Live ticks can differ from the provider's final historical candles. Verify paper results before relying on the feed. An unavailable price or a rate limit can still delay or block entry. Never retry an uncertain order manually without checking Dhan.

Automatic live sessions refresh an advisory account snapshot. Order checks use a separate single-use snapshot tied to the confirmed signal and a margin request for the selected quantity and price. Paper trading skips account preflight and sends no orders. Historical signal scans run in a separate process when started through `run.py`. Downloads share the workbench's broker pacing, and a backtest can still compete for network and disk throughput.

### Evaluating a Mumbai VPS

Keep the current host until measured network delays justify moving. For a trial, use the same app version, clock synchronization, paper settings and comparable opening and afternoon windows on each host. Compare tick age, minute-close delay, disconnects, HTTP 429s and the P95 submission delay. A remote host cannot remove the one-second entry rule or guarantee a fill. Avoid simultaneous live executors and keep the web server bound to localhost. Check broker access and IP requirements before moving live trading. No hosted service is required for this build.

## Date-range option backtests

Under **Backtest only**, the Nifty buying range form allows a one-minute delay by default. Turn it off for strict timing. The API defaults to strict timing unless `allow_entry_delay` is true. When the first entry candle is missing, only the next minute open of the original strike and expiry is eligible. Entry spot, holding time and exits start at the delayed fill. Missing exit candles and re-entry prices still make a session incomplete.

A delayed entry still requires the original option reference candle for a swing stop. If that candle is missing, the replay reports incomplete history. The delay never changes the strike or uses the later fill candle to estimate its own stop. **Include Early Long by 09:20** adds that setup for the replay only. Neither setting changes live or paper execution.

- In **Nifty option buying**, save the entry and risk settings, select **1 month**, **3 months**, **6 months**, **1 year** or **Custom range** under **Date range**, then click **Fetch & backtest range**. **Through** defaults to yesterday in India. A 1-month test through November 30 starts November 1. Editing **From** switches to Custom. Both dates are inclusive, up to five calendar years. The app resolves the nearest expiry and units per lot for each session from the prior session's NSE file. It caches the file, parsed Nifty contracts, candles and premiums for reuse. The actual testable period depends on historical Dhan and NSE coverage. **Saved dataset** retains the original single-dataset workflow.
- Click **View result** to inspect net P&L, win rate, maximum drawdown and performance by setup. Win rate is the share of closed trades with positive net P&L after estimated costs. Re-entries count under their original setup. Each setup's drawdown uses its own trades in time order, including intraday valuations. Incomplete sessions are excluded. Review the daily reasons and coverage before comparing periods. Download **Daily P&L CSV**, **Trades CSV** or **Setups CSV** for the underlying figures.
- For missing exact Nifty option candles, click **Download missing premiums CSV** in the result. Fill in the verified one-minute open, high, low and close for each listed timestamp in IST. Keep the expiry, strike, CE/PE, lot size and exchange contract ID intact. Volume is optional. Attach the file under **Supply missing option minutes** and rerun the same date range. These user-supplied prices apply only to the current backtest. The engine records their use and rejects conflicting prices. Never use a later open or a five-minute candle as the missing minute.
- In **Nifty stock options**, choose the Nifty 50 universe, save settings, enter the two dates under **Historical data and backtests**, and click **Fetch & backtest stock options**. Each download covers up to 90 calendar days. For existing equity datasets, choose **Automatic nearest monthly expiry per session**. The range button always uses that automatic mode.
- Check whether **Backtest entry** is automatic or forced before starting. A saved forced entry time applies on each trading day. Date-range jobs do not arm an engine or submit orders.

**Expiry selection.** The app takes trading dates from Dhan daily Nifty candles. The preceding trading session's NSE contract file must have been published before 09:15 IST. It includes actual listed expiry dates, including holiday shifts and older expiry conventions. Expiry day itself is eligible. The app selects the nearest weekly or monthly Nifty expiry or the selected stock's nearest monthly expiry, using the historical lot size. See [NSE expiry revision](https://nsearchives.nseindia.com/content/circulars/FAOP68747.pdf).

Listed contracts use Dhan fixed-contract minutes. For expired contracts Dhan supplies the rolling near series and actual strike, without an absolute expiry field. The dated master supplies the expiry. Prices are joined only on the selected strike and minute. Each cached price series is reusable on later runs. Rolling coverage is limited to ATM plus or minus 10 for Nifty and 3 for stock options. A missing required contract or premium makes the session incomplete. The Nifty 50 membership and sector lists are the app's supplied snapshots.

**Results.** Choose a date to inspect the trade details. Download daily P&L or individual trades as CSV. Net profit sums closed trades after the configured costs and simulated slippage. Win rate uses profitable trades divided by completed trades. Skipped sessions have zero P&L. Incomplete sessions show blank P&L and the totals are partial. Dates absent from Dhan daily history do not create trading sessions. Backtests depend on one-minute prices and cannot reproduce exact intraminute order fills.

## Nifty Signals

**2 sessions** opens the previous complete regular trading day alongside the selected live or historical day. The shaded session ends at the dashed divider. The chart skips overnight gaps. Use **Session** for the selected day alone. When the previous session cannot be verified, the chart shows a warning and keeps the selected session visible. The extra candles provide context without adding trades to the selected day's report.

On Nifty, Bitcoin and Natural Gas, drag inside the chart in any direction. Drag the right price axis vertically to stretch prices or the bottom time axis sideways to change candle spacing. The crosshair gives the date, exact candle start in IST and price. Use **Auto price** to fit visible prices, **Fit all** to reset both axes or **Expand** to fill the screen. Press Escape to return. The MA Gap panel follows the chart as you zoom and pan.

The spot chart scans completed one-minute candles from 09:15 through the 15:30 close. Each opening rule retains its own deadline. The 10:15 breakout filter no longer redirects shared Nifty setup entries. Order windows, premium stops, position limits and the legacy spread profile remain separate.

* **SL** freezes at the day low for longs or day high for shorts on gap, retracement, PDL and PDH setups. Other signals use the extreme of the reversal swing through confirmation.
* **TG** is 60 spot points from the confirmation close. Tracking starts on the following minute. If one candle touches both initial levels, the stop takes precedence.
* **TSL** takes over when TG is reached. Three completed one-minute bars starting at 09:15, 09:18 and so on form each three-minute candle. Longs exit on a red close strictly below the latest green low. Shorts exit on a green close strictly above the latest red high. Dojis leave the reference unchanged.
* Only the first initial SL can unlock signal two. Both candles of a same-direction reversal must follow the SL candle. The opposite candle sets the level. The new close must break it. No further sweep is needed. Click a spot event to inspect its candle. Stop tracking pauses at any missing minute.
* Rerun older backtests for the new entry scan. Saved results retain their original first signal and P&L. The spot chart does not change broker positions or option exits.

The chart labels the setup and the Nifty levels it used. Purple dots show where a candle swept or touched a liquidity level. The printed prices are the levels tested, and the times are candle start times in IST. For a double sweep, both the opening and updated levels appear. Gray labels marked **Unconfirmed** show opening sweeps still awaiting a signal. Gap retracements and re-entries show their own references when recorded.

Open **Signals** in the sidebar. The page is read-only. BUY means bullish Nifty (buy CE) and SELL means bearish Nifty (buy PE). Each marker shows the Nifty spot close on the confirmation candle. Select it to see the setup, the time the close became known and any recorded entry time. Use **Go to signal** to cycle through markers, or zoom and drag the chart.

- **Backtest** loads a saved Nifty option-buying run and session. You can also open the chart from the selected day in a backtest result. Missing prices are left blank. A confirmed setup without an entry is labelled **Signal only** in its details.
- **Live market** uses completed Dhan one-minute candles and lists spot levels and strikes below the chart. The chart shows spot confirmations before option availability and risk checks. Matching paper and live orders show their execution status. Forced directions need an armed session. This page never arms trading.

## Previous Nifty session prices

Automatic stock and Nifty buying runs compare Dhan's previous daily candle with the 375 regular-session minutes from 09:15 through 15:29 IST. Discrepancies trigger a check of the dated NSE Nifty 50 index file. Only confirmed exchange values can correct the daily candle for that session. The last minute price is reported separately from the exchange close. Original history and older results are preserved.

In **Nifty option buying → Date range → Backtest only**, **Use the prior 09:15–15:30 range for gap retracements** changes the high used to qualify a gap-up retracement. The strict gap-down setup uses the previous daily low. The option defaults to off. The daily range remains in use if minutes are incomplete or duplicated, the last five or more minutes repeat identical prices and volume, or NSE cannot verify a discrepancy. Select a session or export **Daily P&L CSV** to see the actual reference, warnings and NSE source. This choice does not affect paper or live entries.

## Shared Nifty entry rules

New automatic runs in Nifty 50 cash, stock options and Nifty option buying use the following rules in paper, live and historical modes.

* The opening low and high come from the 09:15, 09:16 and 09:17 IST minutes. An extreme within 10 points of a multiple of 100 qualifies, including 25,290 and 25,310. With the corresponding sweep setup enabled, price must strictly break the actual extreme. A long needs a completed green minute closing above the latest red high. A short needs a red close below the latest green low. The sweep candle itself can confirm at its close. The first qualifying reversal skips the retest and separate stock confirmation. Ranking, direction, time and risk checks still apply. Directional gaps keep their own rules.
* **Round-number sweeps** is off by default. Turn it on in the desired stock profile. Nifty option buying uses the Nifty 50 cash profile. For a date-range test alone, select **Include round-number sweep reversals in this backtest**. Option selling has a separate control in price-action settings.
* With this setting enabled, a non-round opening level can still qualify on the first reversal before the 09:45 candle. Measure the lowest Nifty low for calls or highest high for puts through the completed reversal. It must be within 10 points of a multiple of 100, inclusive. A green close above the latest red high or a red close below the latest green low is required. Two candles of the same colour alone do not qualify. For example, a 25,151.50 opening low followed by a sweep to 25,104.80 is 4.80 points from 25,100. Nifty swing-premium stops use the option low in the spot extreme minute minus the saved buffer. The rule leaves gap setups, the 09:45 shortcut and re-entry unchanged.
* For opening levels more than 10 points from the nearest hundred without a qualifying sweep exception, the version 2 price-action engines require two sweeps and a second reversal before 09:45 IST. The first reversal on a candle starting before 09:45 stays virtual. Freeze the lowest Nifty spot low for a long or highest high for a short through that reversal. Only a later strict break of this level and a separate reversal candle permit an entry. Touching the level or hitting a virtual premium stop cannot unlock a trade. In Nifty buying, the virtual stop uses the option low at the exact spot extreme minute less the configured buffer when available. This reference never consumes a trade or changes P&L. From the candle starting at 09:45 IST, one opening-range sweep and a fresh one-minute reversal suffice only for a direction with no earlier first reversal. Each side of a mixed day is checked independently. For this shortcut, a green candle must close above the latest red high while still strictly below the 09:15?09:17 opening low. A red candle must close below the latest green low while still strictly above the opening high. Check the same opening boundary again at entry, using the Nifty minute open in replay or a fresh Nifty quote in paper and live trading. A touch fails. With an opening low of 25,250, a long needs both prices below 25,250. The filter applies only to the single-sweep shortcut. A break already confirmed before 09:45 cannot be reused. Earliest new entry is 09:46:01. Existing direction, ranking, configured stock confirmation and risk checks still apply.
* The two-candle rule gives mixed bias when two consecutive red sessions make a strictly higher high or any other pair makes a strictly lower low. An equal low does not qualify. The engine uses the two most recent completed daily sessions, including special sessions.
* Independently of the two-candle rule, a break of an untouched daily level in either Nifty spot or futures permits both directions, including after red then green or green then red. At least two completed sessions must lie between the reference day and yesterday. Use the same reference date and intervening sessions for both series. For resistance, every intervening spot high must be strictly below the reference spot high and every intervening futures high strictly below the reference futures high. For support, every intervening low must be strictly above its own market's reference low. A touch or crossing in either market disqualifies that side of the reference date. Yesterday only one market needs to break its own level. The search continues to older reference dates if necessary. Candle colours do not affect this check. The engine uses up to 15 prior calendar days of completed Nifty spot and near-month futures history. It records the nearest matching date per side and series. The futures series can include contract rollovers. Dhan daily candles are cached by trading date. If futures are missing and the result could change, the engine blocks entry. With fewer than four daily candles it reports insufficient history for this extra rule and retains the existing daily rules.
* The first allowed setup wins. A mixed bias can become frequent with these conditions. Same-day order re-entry restrictions remain in force.

## Nifty option buying

Open [Nifty option buying](http://127.0.0.1:8010/#nifty-buy). **Edit cash setups** opens the Nifty 50 leaders settings. Save the desired Nifty bias, setup toggles, scan time and timeframe there. Each buying run takes a snapshot. Automatic entry uses the confirmed index signal directly, without ranking stocks or requiring a separate stock candle. Forced direction is independent for paper/live and backtests.

Each Nifty option entry and re-entry uses the closest strike ending in 00 strictly below the completed signal close for calls or strictly above it for puts. If the close is an exact hundred, the engine skips the at-the-money strike and moves one hundred points in the trade's in-the-money direction. Live, paper and backtest runs require that exact contract. The initial stop uses the selected option premium.

| Nifty signal close | Bullish call | Bearish put |
| --- | --- | --- |
| 25,000.00 | 24,900 CE | 25,100 PE |
| 25,101.00 | 25,100 CE | 25,200 PE |
| 25,194.00 | 25,100 CE | 25,200 PE |
| 25,976.15 | 25,900 CE | 26,000 PE |

Save editable buying controls before starting. New defaults are INR 3,000 planned risk per trade, INR 26,000 maximum premium debit and INR 3,000 daily loss limit. Saved premium limits remain in force. The target remains a Nifty spot distance, independently of the initial stop mode. The cash holding limit, square-off time, trade cap and estimated costs apply. A second trade requires a stop followed by a fresh one-minute Nifty reversal in the same direction within 60 minutes of the first entry. If a re-entry fails the premium stop or sizing checks, the engine waits for a new opposite-colour one-minute candle and a new breakout. It recalculates the strike and stop at each signal. Rejections leave the trade count and the original deadline unchanged. Missing historical prices still make the replay incomplete. Targets end the day. The stock engines and Nifty buying share a session lock and daily trading lock.

### Whole-lot sizing

Choose **Risk per trade** or **Risk with a lot cap**. Previously saved fixed lots now limit the maximum quantity. Both modes divide the risk budget by premium distance times the contract lot size and rounds down. At INR 100 entry, INR 90 stop and 65 units per lot, each lot risks INR 650. INR 3,000 allows four lots (260 units), INR 2,600 planned risk and INR 26,000 premium. A smaller premium budget limits the quantity further. At most 50 lots are permitted. If even one lot is too large the trade is skipped.

Double bottoms and 50-60% gap-up retracements use the lowest Nifty one-minute low from the first qualifying retest through the confirmation candle. Double tops use the highest Nifty one-minute high in the same window. The strict gap-down and PDL breakdown rules use the session high through confirmation to locate the put premium reference. For a gap-up retracement, start with the first opposite-colour candle that touches the retracement zone. If the 09:16 gap reversal candle overlaps the 50-60% zone, it is both the retest and the confirmation. Use that minute alone for the premium reference. Without an overlap the second-candle signal still requires a confirmed pivot for swing-based premium sizing. Both endpoints count. Equal extremes use the latest minute. Use the bought call or put low at that exact minute, less the buffer (INR 2 by default). The entry minute is excluded. Round-number reversals and single-sweep entries from 09:45 use the extreme from the opening sweep through confirmation. For previous-day high (PDH) rejection, the swing-premium rule uses the highest Nifty high from the first PDH touch or break through the completed red confirmation candle, inclusive. Equal highs use the latest minute. The selected put's low in that minute minus the saved buffer (default INR 2) sets the initial stop. Risk per unit equals the entry premium minus this stop. The entry target is one second after confirmation, subject to data, risk and order checks. No later pivot candles are required. If an early low rejection lacks a confirmed pivot, the option buyer can still consider an enabled sweep setup from 09:45 under the same virtual reversal rules. Other first entries without a setup extreme use the latest confirmed swing.

For a Nifty option re-entry in swing premium mode, the spot breakout confirms the reversal. For a call, find the lowest Nifty low from the latest red candle through the green candle that closes above its high. For a put, find the highest Nifty high from the latest green candle through the red candle that closes below its low. Include both candles and use the latest minute in a tie. Take the selected option's low at that exact minute and subtract the buffer. The engine never uses the entry minute to choose the stop or falls back to an earlier pivot if the premium is missing.

For example, if the 09:47 green candle breaks the 09:45 red high and the lowest Nifty low was at 09:46, the 09:46 call low of INR 205.55 gives an initial stop of INR 203.55 with the default buffer. Entry is eligible at 09:48:01 IST, subject to risk and execution checks. This applies to backtests, paper and live sessions.

The same premium stop sets quantity and triggers exit on both initial entries and re-entries. Saved Nifty spot stops load as premium-at-sweep-or-swing stops for new sessions and backtests. Existing saved reports retain their original settings. Missing candles, an unconfirmed swing or a sizing stop outside the positive range below entry prevent risk-based entry. Live sizing uses the buy limit before fills. Paper and replay use simulated entry prices. Costs, price gaps, slippage and premium movement can cause losses beyond planned risk.

### Initial stop and trailing exits

| Initial stop | Rule |
| --- | --- |
| Premium at sweep or swing (default) | Option low at the Nifty setup extreme or confirmed swing minus the INR buffer (default 2) |
| Fixed premium | Entry premium minus the selected INR distance for both calls and puts |

When a confirmed pivot is required, the swing must be strictly lower or higher than the two completed Nifty candles on each side before the signal is known. The opening session starts at 09:15 IST. The setup extreme does not require additional candles after confirmation. Missing exact premium history makes a replay incomplete. For example, a put low of INR 196.70 at a Nifty swing high sets its premium stop at INR 194.70.

- At 40 favourable Nifty points, replace the initial stop with the entry premium. Live orders use the weighted average of actual fills. Fees, slippage and gaps can still produce a net loss.
- At 60 favourable Nifty points, keep the cost stop and add a three-minute exit. A call exits when a red Nifty candle closes below the most recent green candle's low. A put exits on a green close above the most recent red candle's high. A doji never replaces the reference. A touch alone does not count. Three completed one-minute Nifty candles form each bar starting at 09:15, 09:18 and so on.
- Set either trigger to 0 to disable it. When both are enabled the three-minute threshold must be higher. A reversal exit does not permit a second trade. A cost stop can permit a second trade within the existing 60-minute window.
- Replay checks existing stops before the target. For a newly observed intraminute threshold, the new stop first checks the closing premium to avoid applying a possibly earlier low. An active premium stop uses its price on a touch or the opening premium on a gap, adjusted for slippage. A three-minute exit uses the last constituent option close as a proxy. Inspect the OHLC, stop basis and trigger times under **Minute P&L**.
- Live and paper request one-minute spot and exact option history in the background. Fresh quotes monitor stops, with completed minutes checking for missed moves after the fill minute. History delays can delay reversal exits. The first partial minute uses quotes to avoid pre-entry extremes. Stops are local to this app.

**Backtest** uses saved Nifty index option history from Historical data. Use the appropriate expiry and historical lot size. The nearest expiry represented at entry in that dataset is used. A missing exact strike makes the session incomplete. Entry at confirmation plus one second uses minute-open prices. A spot trigger inside a minute uses the option close for that minute, with stop priority when both levels are touched. Opening gaps and timed exits use the option open. Simulated premium fills include slippage. Spot points do not determine rupee P&L. Inspect **Minute P&L** or export the trades CSV.

**Paper and live** use the nearest listed expiry and an entry-time Nifty quote before order submission. The app uses REST snapshots for option premium stops and for Nifty targets and trailing triggers. It needs to stay connected. Polling can miss short moves and a live fill can differ from the snapshot. The stop is monitored locally. Live mode requires typing LIVE. After an uncertain order, check Dhan positions and fills before resuming.

## Nifty 50 leaders engine

Open **Nifty stock engine**, then select **Nifty 50 leaders** under Stock engine. This profile has separate settings, history and results from the original stock universe.

- The supplied 50 symbols are stored in `app/universes/nifty50.json`. Use **Load / refresh supplied Nifty 50 symbols** to resolve all symbols against Dhan's NSE EQ instrument master. No stock is silently omitted.
- When Nifty confirms long, buy the highest positive percentage gainer. When it confirms short, sell the lowest negative percentage loser. Percentage change is `(completed minute close / previous trading-day close - 1) × 100`, measured at the Nifty signal for all 50 stocks. Ties sort by symbol. If no stock has the required positive/negative change, skip the setup.
- Default entry is directly after Nifty confirmation, eligible one second after the candle closes. The optional **Nifty then stock candle confirmation** setting retains the additional stock breakout rule. Actual live fills depend on data, quotes and broker execution.
- Defaults: **0.7% stop-loss**, **1.8% target**, **cost SL at 2R**, and **two filled trades per day**. At a ₹1,000 long entry: SL ₹993, target ₹1,018; after reaching ₹1,014, move SL to ₹1,000. For a short: SL ₹1,007, target ₹982; trigger ₹986. Tick rounding applies; an entry-price stop does not recover fees or slippage.
- Only one stock position is open at a time. New Nifty cash and stock-option runs allow at most two filled trades (a configured limit of one still applies). The second trade uses the same stock and direction, only after the first SL or cost-SL exit. Both the stop exit and second entry must occur within 60 minutes of the first entry. After flattening, wait for a fresh one-minute opposite-colour candle, then a green close above its high for long or red close below its low for short. The latest opposite-colour candle sets the level; pre-exit candles cannot qualify. Re-entry needs no new Nifty signal or ranking, even with direct Nifty entry selected. Target, holding-time, manual and other exits end the day. Stock options select ATM again for the same underlying and direction; underlying SL/target rules still apply. Existing saved sessions/results retain their rule version. Rearming or switching stock profiles cannot reset the same mode's daily session limit.
- **Maximum holding time (minutes)** is editable in Stock strategy settings for both stock engines, default **60** (range 1–375). Save settings before starting a new session/backtest. The timer starts at entry submission (paper: fill time); partial fills do not restart it. For a 09:41:01 entry, the default deadline is 10:41:01. SL, target, daily-loss or square-off can exit earlier. Timed exits are recorded as `max_holding_time`; live completion depends on broker reconciliation and fills. Backtests use the deadline minute's open plus slippage as a price proxy. Existing sessions retain their saved rules; sessions created before this control retain no holding-time limit beyond square-off.
- For backtesting, choose dates, **Download stock history**, select the Nifty 50 dataset and **Run stock backtest**. Existing candle chunks are reused where possible. Missing required candles make the session incomplete. Minute-open fills are a simulation proxy, not verified second-level fills. The supplied membership is fixed and is not historical index membership.
- For paper trading, select **Paper** and **Arm stock session** before signals begin. For real orders, select **Live** and use the existing LIVE confirmation. Both modes use the saved settings snapshot and Dhan market data. Stop changes in live mode require broker confirmation.
- If Dhan returns HTTP 429 during stock startup, leave the session armed while it retries market data. Check **Execution events** for delays or failures. For other startup failures, fix the reported issue and use **Resume** to restart data loading. A forced entry still expires at its original deadline.
- After closing a paper session with no trades, you can arm again before square-off if all stock paper sessions that day are flat with zero trades and zero P&L. A forced entry uses the new arming minute. The daily lock remains in place for live sessions and for paper sessions that traded.

The original stock engine and options engine remain available. Only one trading engine session can be active at a time.

### Sector eligibility for Nifty 50 entries

New Nifty 50 cash and stock-option runs default to **Supplied 9 indices only**. The engine ranks all 50 stocks, then selects the highest-ranked eligible gainer for a long or loser for a short. With synchronization enabled, it first chooses a qualifying index. A missing ranking candle blocks selection. The table below uses your fixed Nifty 50 snapshot.

| Allowed sector | Supplied weight | Eligible symbols in the existing 50-stock snapshot |
| --- | --- | --- |
| Financial Services | 39.18% | HDFCBANK, ICICIBANK, SBIN, AXISBANK, KOTAKBANK, BAJFINANCE, BSE, SHRIRAMFIN, BAJAJFINSV, SBILIFE, JIOFIN, HDFCLIFE |
| Oil, Gas & Consumable Fuels | 9.15% | RELIANCE, ONGC |
| Information Technology | 7.91% | INFY, TCS, HCLTECH, TECHM |
| Automobile and Auto Components | 6.41% | M&M, MARUTI, BAJAJ-AUTO, EICHERMOT, TMPV |
| FMCG | — | ITC, NESTLEIND, HINDUNILVR, TATACONSUM |
| MidSmall IT & Telecom | — | No members in the supplied Nifty 50 snapshot |
| Healthcare | — | SUNPHARMA, APOLLOHOSP, MAXHEALTH, CIPLA, DRREDDY |
| Metal | — | HINDALCO, TATASTEEL, ADANIENT, JSWSTEEL |
| CPSE | — | BEL, COALINDIA, NTPC, POWERGRID, ONGC |

**40 unique stocks** belong to one or more of the nine lists. ONGC can qualify through Oil & Gas or CPSE and receives one rank. The chosen index is recorded with the trade. MidSmall IT & Telecom is included in the synchronization report. If it ranks first, the engine proceeds to the next synchronized index with an eligible stock. The supplied weights are informational. The engine ignores pasted market prices and percentages. Existing four-index sessions and historical reports retain their original membership.

Example: MAXHEALTH ranks first and TCS second among gainers: MAXHEALTH is excluded and TCS is selected. For shorts, if the first eligible falling stock is third overall, select that third-ranked stock. Live/paper sessions and backtests retain the full ranking, sector and exclusion reasons. Existing sessions and saved results retain their snapshots. The UI also offers **All stocks (unfiltered)** for comparison.

### Special Nifty opening setups

**Special Nifty opening setups** defaults to enabled for new runs in both stock engines. It uses completed **one-minute Nifty candles**, even if the original pattern timeframe is different. The earliest allowed original or special signal wins; contradictory simultaneous directions are skipped. Saved sessions keep their existing rules, and the options engine retains its original entry rules.

**Scanning after a skipped setup.** Before the first trade, the Nifty stock and option buying engines continue checking other enabled setups after a rejection. A setup that started earlier may still confirm later. The engine skips stale confirmations and keeps the daily direction, time, sizing and trade limits. Forced entries and the rules for re-entry after a filled trade are unchanged. An unavailable required historical candle still makes the session incomplete.

**Gap double bottoms and double tops.** In Nifty option buying with a swing-premium stop, find the lowest Nifty low for a call or the highest high for a put from the anchor retest through the completed confirmation candle. Use the selected contract's low from that exact minute minus the configured buffer for the stop and position sizing. If the low or high repeats, use its latest minute. The engine never uses the fill candle for this calculation. A rejected first entry does not count as a trade.

**Gap retracement cancellation.** Until entry, a strict break below the 09:15 low cancels the 50–60% gap-up retracement for the rest of the day. A wick counts, including on the confirmation candle. An exact touch is allowed. The app checks completed candles while waiting for a stock signal and rechecks the Nifty entry price using the minute open in replay or a fresh quote in paper and live trading. Once entered, existing position exits and re-entry rules continue. The separately enabled second-candle colour and gap anchor setups remain independent.

1. **Gap-up long:** yesterday is green and the entire 09:15 candle is strictly above yesterday's high (its low must not touch that high). Freeze the first candle's high–low range. The retracement zone is `high − 60% × range` through `high − 50% × range`. An ensuing red candle must overlap that zone; a later green candle immediately following a red candle confirms. It need not break the red candle's high. **Exception:** if the 09:15 candle itself is red and 09:16 is green, enter after the second candle closes without requiring the retracement.
2. **Strict gap-down short** requires a red previous day and a 09:15 high strictly below yesterday's low. Either first candle colour qualifies. From 09:16, a red close must break below the latest earlier green low. No retracement is required. The separate second-minute switch uses the same price test and only considers the 09:16 bar.
3. **PDL breakdown short** requires a red previous day, a 09:15 open above yesterday's low and a strict break below it during the 09:15–09:24 candles. A subsequent red close below the latest green low can confirm through the session close.
4. **Early high rejection short** requires a red previous day. Nifty must open strictly below yesterday's high at 09:15 IST. Opening at or above that high disqualifies this setup for the day, even if Nifty later dips below and retests it. Within the 09:15–09:24 candles, Nifty must touch or exceed yesterday's high and a red candle must close strictly below the latest earlier green candle's low. Both must be known **by 09:25 IST**. A touch counts. The touch and red close can occur in the same candle if there is an earlier green reference. A 09:15 touch then qualifying 09:16 red close permits entry at **09:17:01**. Confirmation after 09:25 does not qualify for this exception.

Special entries are eligible one second after confirmation closes, subject to scan start, square-off, sector ranking, the configured stock-confirmation mode, data freshness and execution checks. Dojis do not substitute for red/green candles. Opening setups are not reused after an exit or rejected setup; later trades still require a fresh original Nifty pattern. Backtests remain minute-open fill simulations, not exact second-level fills.

## Nifty stock options engine

Select **Nifty stock options - ATM buys** in the Engine or Stock engine selector. Its initial settings inherit the saved Nifty 50 cash strategy; subsequently saved option settings are separate. It uses the same 50-stock history, Nifty confirmations, sector ranking and optional stock confirmation.

- Bullish stock signal: **BUY ATM CE**. Bearish stock signal: **BUY ATM PE**. Both are long option positions; a bearish signal does not sell an option.
- Live/paper selects the nearest listed expiry, then the closest available strike to the last completed stock confirmation candle's close. An equal-distance tie selects the lower strike. The selected contract is frozen. If the selected stock has no available option, the setup is skipped instead of trading another stock.
- Default size is **one lot**, using the contract's lot size. **Stock options: maximum premium debit + estimated costs** defaults to ₹25,000 and is also constrained by the position-value cap. Cash risk-per-trade sizing does not size option lots. The underlying stop does not guarantee a rupee option loss; the premium debit is at risk.
- **SL, target, 2R cost-SL and trailing stop are based on the underlying stock**, using its entry-time reference. Example: stock reference ₹1,000, bullish 0.7% SL / 1.8% target → sell the purchased call when the stock reaches ₹993 or ₹1,018. The option is closed at its available premium, not at those stock prices. For bearish puts, mirror the stock levels.
- Underlying-based option exits are monitored by the application and submitted as option sell orders. They cannot be stored as stock-price triggers in the option's ordinary premium bracket. **Keep the application and data connection running.** Partial entry fills are reconciled and remaining entry orders cancelled before closing owned option units; uncertain orders are never automatically resubmitted.
- The 60-minute holding default, daily loss limit, daily trade cap, manual exit and intraday square-off also apply. No session is armed merely by changing the selected engine.

### Nifty 60-point cost SL for cash and stock options

**Enable Nifty-move cost SL** is an optional toggle, off by default for new settings. Enable it and save to apply the Nifty trigger in cash/stock-option backtesting, paper and live sessions. The stock-profit 2R toggle remains independent. Active sessions keep their saved rules. **Nifty favourable points to cost SL** defaults to **60** for new runs in both cash and stock-option profiles; set 0 to disable. Nifty's entry reference is a fresh quote at entry submission in live/paper, and the entry-minute open proxy in backtesting. Long signals trigger at reference +60; short signals at reference −60. The existing 2R stock-price trigger can also activate cost-SL, whichever is observed first.

For cash, move the stock stop to its tick-rounded entry/fill price, confirming the broker amendment before showing it as active. For stock options, move the **underlying stop** to the underlying entry reference and close the option when that stock level is breached. This is **not option-premium breakeven**: time value, volatility, spread and costs can still cause a loss. A stale Nifty quote cannot activate a new trail; other exit handling continues. Existing session snapshots without this rule retain their original behaviour.

### Stock-option backtests and exact premiums

Choose an existing Nifty 50 cash dataset (or download one), enter the **actual historical near option expiry**, and run the stock-option backtest. **Load current stock-option expiries** lists today's instrument-master expiries; it does not reconstruct expired historical listings. The expiry field is not the end date. For each selected stock, the app downloads and caches the exact OPTSTK contract's one-minute history from Dhan. The report stores contract identity, expiry, strike, lot size, premium fills, underlying levels and Nifty cost-SL reference. Missing required candles produce incomplete sessions. A missing expired contract is never replaced with a later expiry or rolling strike.

Intraminute underlying SL/target touches have no known simultaneous option price in minute history. The replay explicitly uses that **option minute's close plus slippage** for those exits; timed/open-gap exits use the option minute open. This can differ materially from live execution. Initial SL is checked first; ambiguous trigger/reversal candles use trigger-then-cost-stop before target. It does not claim the exact premium at the underlying trigger second.

For expired contracts unavailable from Dhan's current master, use the expired rolling source described below or import a verified JSON archive. Supply the full relevant historical strike catalog so ATM selection is not biased by selectively supplied contracts. Include historical underlying security IDs, lot sizes and all necessary one-minute option candles. Set `catalog_complete` to true only after verifying that catalog. Format example (illustrative placeholders, **not market data**):

```json
{
  "catalog_complete": false,
  "contracts": [
    {"symbol": "INFY", "underlying_security_id": "1594", "security_id": "REPLACE_WITH_CONTRACT_ID", "expiry": "2026-12-29", "strike": 1200, "option_type": "CE", "lot_size": 1, "tick_size": 0.05}
  ],
  "candles": [
    {"security_id": "REPLACE_WITH_CONTRACT_ID", "timestamp": "2026-12-07T09:15:00+05:30", "open": 10, "high": 11, "low": 9, "close": 10.5, "volume": 100}
  ]
}
```

Select the imported archive as the option premium source. Imported data is saved separately and does not overwrite existing results or candle chunks.


## Choose Nifty entry setups

In either Nifty stock cash or stock-option settings, use **Allowed Nifty entry setups**. Each bullish and bearish pattern has its own checkbox: opening-range sweep/double bottom or top, ordinary gap/anchor retest, gap-up retracement, strict gap-down green-low break, PDL breakdown, second-candle reversal, and separate early previous-high rejection (short) by 09:25 and previous-low rejection (long) by 09:20.

Leave only one checked to enforce that setup. Multiple enabled setups compete for the earliest permitted confirmation. All off prevents new entries; it does not disable management of an existing position. Daily bias, stock confirmation, sector selection and budget checks remain in force. A toggle does not force a trade when its candle criteria fail.

Save before starting paper/live or running a backtest. Settings persist until changed; they do not reset tomorrow. Active sessions and saved results retain their settings snapshot. Older settings without individual toggles use their original normal patterns and special-opening switch. The original Nifty option-selling engine is unchanged.


### Early previous-low rejection (long)

Enable **Previous green day: low rejection by 09:20 (long)** in Allowed Nifty entry setups. It is off until explicitly selected, preserving older settings and sessions. Yesterday must be green. During 09:15?09:19, Nifty must touch or break yesterday's low; a green candle must then close strictly above the latest earlier red candle's high. Both the low touch and confirmation must be known by 09:20 (the 09:19 candle is the latest eligible confirmation). A confirming green candle may itself touch the daily low if an earlier red reference exists. Equality at the red high is not a breakout. There is no second retest requirement.

Nifty entry is permitted one second after that close; the selected stock's confirmation may add a further wait according to the saved entry rule. The same signal feeds cash and ATM stock-option paper/live execution and historical replay. Existing bias, ranking, risk, and trade-limit checks still apply.


## Download expired stock-option premiums

Select **Dhan expired stock options (rolling)**, keep **Automatic - dated NSE contract master**, choose the historical monthly series (1 near, 2 next, 3 far), and run against a completed-session stock dataset. No stock symbol, absolute expiry, lot size or tick size needs to be entered in automatic mode.

The app loads the full universe's NSE contract metadata before replaying each session. It uses the latest dated snapshot published before 09:15 IST, searching the preceding 10 days when needed. An after-close file cannot remove that morning's expiring contracts from the replay. Snapshot dates, source URL, publication time and SHA-256 are recorded; downloaded files are cached. Today?s master is never a fallback. An unavailable or invalid snapshot, missing historical underlying identity, or missing selected contract produces a specific incomplete-session explanation. Missing metadata does not cause the engine to select a different stock.

After Nifty and stock confirmation, the engine ranks and selects the stock, resolves its near/next/far historical monthly expiry and closest strike from the archived catalog, and reads that exact contract?s historical lot and tick sizes. The completed pre-entry stock candle provides the ATM reference. NSE prices stored in paise are converted to rupees; historical exchange contract IDs remain audit metadata, not live Dhan order IDs.

Dhan `/charts/rollingoption` provides one-minute premiums for OPTSTK / MONTH / ATM +/-3. The selected strike stays fixed while its premiums are joined across rolling offsets. Missing entry, holding or exit candles and conflicting observations remain incomplete; another strike or an estimated premium never fills the gap. The metadata lookup is per session, so automatic mode can cross monthly expiries. Unexpired series must use the listed fixed-contract source.

**Advanced - verified manual metadata** remains available for previously supported workflows. Only that mode requires an actual expiry, historical `SYMBOL, LOT_SIZE, TICK_SIZE` rows and confirmation. Manual mappings must represent the same expiry throughout the dataset; split at expiry changes. Do not use today?s units for old contracts without verification.

## Nifty stock opening-gap filter

New Nifty 50 cash and stock-option runs exclude any stock for which `abs((09:15 open - previous daily close) / previous daily close * 100) > 2`. Both gap-ups and gap-downs count; exactly +2% or -2% is allowed. This uses the stock?s first one-minute candle open, not its price at the later Nifty signal. A missing opening candle blocks ranking until repaired; a later candle is never substituted.

The engine still ranks the full universe by current completed-minute percentage change, then selects the first candidate passing direction, sector and opening-gap checks. Excluded stocks remain in the audit with their overall rank, opening price, gap percentage and exclusion reason. The same function serves cash/stock-option backtesting, paper and live execution. Saved results and older active sessions retain their original snapshots.

### Early long setup by 09:20 ? version 3

Enable the previous-green-day early-long toggle. Every activation requires a green previous daily candle and a net rise over the previous session from 13:30 to 15:30. When the 09:15 candle breaks below both of the latest two confirmed swing lows from that window, there is no higher-high or higher-low requirement. The other early-long triggers still require higher highs. In Nifty option buying, this sweep takes priority over a qualifying gap down or previous-day low touch. With the swing-premium stop, sizing and the active stop both use the selected call's low during the first completed green Nifty confirmation candle, minus the saved buffer (default ?2). A green 09:15 candle gives a 09:16:01 entry target. If the first green candle starts at 09:16, use its option low for a 09:17:01 entry target, even if the 09:15 Nifty low was lower. The fill minute cannot supply its own final low. Missing exact premiums block entry. Fixed premium stops retain their configured distance. Swings are strict one-minute pivots with two candles on each side, fully confirmed within that window.

One activation is sufficient: (1) touch/break yesterday's daily low by 09:20; (2) today's 09:15 open at least 100 points below yesterday's close; or (3) today's 09:15 candle low strictly below both of yesterday's latest two confirmed final-two-hour swing lows. No older swings are substituted. Entry follows the first completed green Nifty one-minute candle at or after activation, by 09:20. No earlier red candle or red-high breakout is needed. If 09:15 is green, confirmation is known at 09:16 and entry is permitted from 09:16:01; if 09:16 is the first qualifying green candle, entry is permitted from 09:17:01. For this setup only, the ranked stock enters directly even when the general stock-confirmation setting is selected. Daily direction, ranking, sector/gap and risk filters still apply. Re-entry retains its separate stock breakout rule. Saved version-1/2 runs and armed sessions retain their previous candle rules.

Backtests automatically fetch/cache the previous trading session's Nifty minute history when this setup is enabled; live/paper fetch the same reference once. Incomplete reference history blocks selection. Existing results, datasets and armed sessions retain their original snapshots. New runs show the trend checks, swing levels and activation reason.

### Forced Long / Short first entry

Nifty cash and stock-option settings have separate Live/Paper and Backtest Long/Short toggles. Only one direction can be selected in each pair. Both off keeps normal automatic Nifty setups. Save settings before arming or starting a backtest; existing sessions keep their settings snapshot.

Live/Paper: when armed, freeze the latest completed minute boundary (earliest 09:16 IST). Use its preceding candle to rank the full stock universe. Entry is allowed from that boundary plus one second, with fresh quotes and the usual maximum entry delay. Saving a toggle never submits orders; live arming still requires LIVE confirmation. Delayed warmup, no eligible candidate, or insufficient budget can prevent entry; no later ranking is substituted.

Backtest: choose a time such as 10:00. Rank from the completed 09:59 candle; simulate entry at 10:00:01 using the 10:00 minute open plus slippage. Time must be at/after 09:16 and before square-off. The live setting does not affect backtests, and the backtest setting does not affect live/paper.

Forced Long selects the highest-ranked eligible positive gainer; Forced Short selects the highest-ranked eligible negative loser. Cash buys/sells the stock; stock options buy nearest-expiry ATM CE/PE respectively. These overrides bypass Nifty daily bias, price-action toggles and separate stock confirmation. Sector/opening-gap filters, sizing, option history/metadata checks, quote checks, SL/target/cost-SL, holding time and daily limits still apply. Forced direction applies only to the first trade. A second trade retains the same-stock, same-direction, stop-exit and 60-minute re-entry rules; never overlapping positions.

## Stock candle matching with Nifty 50

Enable **Prioritize highest stock match %** in stock settings and save before a new backtest, paper session or live session. It defaults to off. The frozen ranking shows each stock’s matching candles and match percentage in either mode. Earlier saved results may have no match data.

At 09:18 IST the engine compares the 09:15, 09:16 and 09:17 one-minute candles. A green, red or unchanged stock candle matches the same Nifty 50 colour at the same minute. Two matches out of three give 66.67%. The engine compares exact counts across the same time window. Incomplete comparisons show as unavailable. With match priority enabled, missing history for a competing stock blocks selection until complete.

The highest match among eligible stocks wins. Equal matches favour the biggest positive change for longs or the most negative change for shorts versus the previous daily close. Exact ties use alphabetical order. The sector match threshold applies only to sectors. If sector synchronization is enabled, the engine first picks an eligible synchronized sector. If none qualifies, it skips the entry. Stock confirmation, risk limits and same-stock re-entry still apply.

## Sector synchronization for stock cash and stock options

In stock engine settings, enable **Sector synchronization with Nifty**, then save before starting a new paper/live session or backtest. Default is off; existing sessions and saved results retain their snapshots. Default qualification: at least **2 completed one-minute candles** and **60% matching candle colours** from 09:15 through the Nifty signal minute. Both values are editable. Green/red uses close versus open; doji matches doji. Correlation is informational only.

The engine resolves the exact Dhan index symbols NIFTYIT, NIFTY AUTO, NIFTY OIL AND GAS, NIFTY FINSRV25 50, NIFTY FMCG, NIFTY MS IT TELCM, NIFTY HEALTHCARE, NIFTY METAL and NIFTYCPSE from the instrument master. Backtests automatically download and cache one-minute history. Paper and live selection use completed stream candles with historical backfill. All nine indices require aligned candles when synchronization is on. Missing data blocks new selection. Existing position exits remain active.

- Shorts require a shared rise from the 09:15 opens at Nifty's highest completed close. Prefer the lowest sector return from open at signal time and apply the chosen stock ranking to eligible losers.
- Longs require a shared fall at Nifty's lowest completed close. Prefer the highest sector return from open and apply the chosen stock ranking to eligible gainers.
- If a preferred sector has no eligible stock, try the next synchronized sector. Existing stock percentage ranking versus previous close, direction, index membership and >2% opening-gap exclusion remain in force. No qualifying sector means no entry. Later confirmation, budget or option-history failures do not silently switch stocks.

Results and live session details show the sector match counts, percentage returns, preference order, eligible-stock counts and exclusions. Selection freezes at the Nifty signal (forced entry uses its scheduled/arming minute); the same-stock second entry retains the original selection. Stock confirmation and risk/exit rules still apply. Data after the signal is never used in selection. This filter is a testable rule, not a guarantee of profitable trades.
