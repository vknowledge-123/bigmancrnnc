"""Stock-engine snapshots are separate from the legacy option schemas."""
from datetime import date,time
from typing import Literal
from pydantic import Field, model_validator
from .models import Model, Settings, now_ist


ENTRY_SETUPS = {
    'sweep_bullish': 'Opening-low sweep + double bottom',
    'sweep_bearish': 'Opening-high sweep + double top',
    'gap_anchor_bullish': 'Gap-up + initial move / anchor retest / breakout',
    'gap_anchor_bearish': 'Gap-down + initial move / anchor retest / breakdown',
    'gap_retracement_bullish': 'Strict gap-up + 50-60% retracement / colour reversal',
    'gap_retracement_bearish': 'Red day, strict gap-down, red close below latest green low',
    'gap_second_bullish': 'Strict gap-up: first red, second green',
    'gap_second_bearish': 'Red day, strict gap-down, second red closes below first green low',
    'early_high_rejection': 'Previous red day: open below previous high, then reject it by 09:25 (short)',
    'early_low_rejection': 'Early long by 09:20 after a green day and a net rise in the final two hours',
    'early_low_breakdown': 'Red day, open above PDL, break by 09:25, then close below latest green low (short)',
}
SPECIAL_ENTRY_SETUPS = set(list(ENTRY_SETUPS)[4:])


class StockSettings(Model):
    engine: Literal['stocks','nifty50','stock_options'] = 'stocks'
    index_rules_version: Literal[0,1] = 1
    entry_setups: list[str] | None = None
    nifty_cost_sl_enabled: bool = False
    nifty_cost_sl_points: float = Field(0,ge=0,le=1000)
    option_lots: int = Field(1,ge=1,le=50)
    option_premium_budget: float = Field(25000,gt=0,le=10000000)
    entry_trigger: Literal['stock_confirmation','nifty_signal'] = 'stock_confirmation'
    live_direction: Literal['auto','bullish','bearish'] = 'auto'
    backtest_direction: Literal['auto','bullish','bearish'] = 'auto'
    backtest_entry_time: str = Field('10:00',pattern=r'^([01]\d|2[0-3]):[0-5]\d$')
    sector_filter_version: Literal[0,1] = 0
    sector_membership_version: Literal[1,2] = 2
    sector_sync_enabled: bool = False
    max_stock_match_enabled: bool = False
    sector_sync_min_match_pct: float = Field(60,ge=50,le=100)
    sector_sync_min_candles: int = Field(2,ge=2,le=60)
    opening_gap_filter_version: Literal[0,1] = 0
    opening_setups_version: Literal[0,1] = 0
    reentry_rule_version: Literal[0,1] = 1
    early_low_rule_version: Literal[1,2,3] = 3
    early_low_trend_rule: Literal['structure','higher_highs'] = 'higher_highs'
    nifty: Settings = Field(default_factory=lambda: Settings(entry_confirmation='price_action',entry_time='09:16',pa_pattern_version=2))
    confirmation_wait_minutes: int = Field(15,ge=1,le=60)
    risk_per_trade: float = Field(1000,gt=0,le=1000000)
    position_value_cap: float = Field(100000,gt=0,le=10000000)
    risk_mode: Literal['percentage','candle'] = 'percentage'
    stop_loss_pct: float = Field(.7,gt=0,lt=100)
    target_pct: float = Field(1.8,gt=0,lt=100)
    cost_sl_enabled: bool = True
    cost_sl_trigger_r: float = Field(2,gt=0,le=20)
    reward_multiple: float = Field(2,gt=0,le=20)
    max_trades: int = Field(3,ge=1,le=20)
    max_holding_minutes: int | None = Field(60,ge=1,le=375)
    daily_loss_limit: float = Field(3000,gt=0,le=1000000)
    slippage_bps: float = Field(5,ge=0,le=100)
    fee_per_order: float = Field(20,ge=0,le=1000)
    turnover_cost_bps: float = Field(10,ge=0,le=100)
    quote_age_seconds: int = Field(5,ge=1,le=30)
    max_spread_bps: float = Field(30,gt=0,le=500)
    entry_window_seconds: int = Field(60,ge=1,le=300)
    order_timeout_seconds: int = Field(15,ge=5,le=60)
    limit_buffer_ticks: int = Field(2,ge=0,le=20)

    @classmethod
    def from_snapshot(cls, value):
        # Sessions created before the holding-time control retain their rules.
        value=dict(value)
        value.setdefault('index_rules_version',0)
        value.setdefault('sector_membership_version',1)
        value.setdefault('reentry_rule_version',0)
        value.setdefault('early_low_rule_version',1)
        value.setdefault('early_low_trend_rule','structure')
        value.setdefault('nifty_cost_sl_enabled',bool(value.get('nifty_cost_sl_points',0)))
        value.setdefault('max_holding_minutes',None)
        # Existing sessions must retain their candle stop and no cost-SL.
        if 'risk_mode' not in value:
            value=dict(value,risk_mode='candle',cost_sl_enabled=False)
        return cls.model_validate(value)

    def enabled_entry_setups(self):
        if self.entry_setups is not None:return list(self.entry_setups)
        return [key for key in ENTRY_SETUPS if key!='early_low_rejection' and (self.opening_setups_version or key not in SPECIAL_ENTRY_SETUPS)]

    def same_stock_reentry(self):
        return self.engine in ('nifty50','stock_options') and self.reentry_rule_version==1

    def use_index_rules(self):
        return self.engine in ('nifty50','stock_options','nifty_buy') and self.index_rules_version==1 and self.nifty.bias_rule_version==2

    def needs_previous_nifty_minutes(self):
        return self.early_low_rule_version>=2 and 'early_low_rejection' in self.enabled_entry_setups()

    def trade_limit(self):
        return min(2,self.max_trades) if self.same_stock_reentry() else self.max_trades

    @model_validator(mode='after')
    def rules(self):
        if self.engine=='stocks' and (self.live_direction!='auto' or self.backtest_direction!='auto'):
            raise ValueError('Forced direction is available only for Nifty cash and stock-option engines')
        if self.live_direction!='auto' or self.backtest_direction!='auto':self.reentry_rule_version=1
        if self.backtest_direction!='auto' and not time(9,16)<=time.fromisoformat(self.backtest_entry_time)<time.fromisoformat(self.nifty.exit_time):
            raise ValueError('Forced backtest time must be at/after 09:16 and before square-off')
        if self.same_stock_reentry():self.max_trades=min(2,self.max_trades)
        if self.entry_setups is not None and (set(self.entry_setups)-ENTRY_SETUPS.keys() or len(self.entry_setups)!=len(set(self.entry_setups))):
            raise ValueError('Unknown or duplicate Nifty entry setup')
        if self.nifty.entry_confirmation!='price_action' or self.nifty.pa_pattern_version!=2:
            raise ValueError('Stock engine requires Nifty price action version 2')
        return self


class UniverseImport(Model):
    name: str = Field(default='Uploaded stock universe',min_length=1,max_length=100)
    text: str = Field(min_length=1,max_length=2_000_000)


class StockHistoryRequest(Model):
    universe_id: str
    start_date: date
    end_date: date

    @model_validator(mode='after')
    def dates(self):
        if self.end_date<self.start_date or (self.end_date-self.start_date).days>89:
            raise ValueError('Choose an ordered range of up to 90 days')
        if self.end_date>=now_ist().date():raise ValueError('History requires completed trading days')
        return self


class HistoricalStockOptionUnits(Model):
    symbol: str = Field(min_length=1,max_length=40,pattern=r'^[A-Z0-9&.\-]+$')
    lot_size: int = Field(gt=0,le=1000000)
    tick_size: float = Field(gt=0,le=100)


class StockBacktestRequest(Model):
    dataset_id: str | None = None
    history: StockHistoryRequest | None = None
    settings: StockSettings = Field(default_factory=StockSettings)
    option_expiry: date | None = None
    option_archive_id: str | None = None
    option_history_source: Literal['fixed','rolling','auto'] = 'fixed'
    option_expiry_code: int = Field(1,ge=1,le=3)
    option_historical_units: list[HistoricalStockOptionUnits] = Field(default_factory=list,max_length=1000)
    option_rolling_confirmed: bool = False
    option_metadata_source: Literal['automatic','manual'] = 'automatic'

    @model_validator(mode='after')
    def rolling_metadata(self):
        if bool(self.history)==bool(self.dataset_id):
            raise ValueError('Select either a saved stock dataset or a date range')
        if self.history and self.option_history_source!='auto':
            raise ValueError('Stock option ranges require automatic expiry selection')
        if self.option_history_source=='auto':
            if (self.settings.engine!='stock_options' or self.option_expiry or self.option_archive_id
                    or self.option_expiry_code!=1 or self.option_metadata_source!='automatic'
                    or self.option_historical_units or self.option_rolling_confirmed):
                raise ValueError('Automatic stock options require the nearest monthly contract without overrides')
        if self.option_history_source=='rolling':
            if self.settings.engine!='stock_options' or self.option_archive_id:
                raise ValueError('Rolling premiums require the stock-option engine and no archive')
            if self.option_metadata_source=='automatic':
                if self.option_historical_units or self.option_rolling_confirmed:
                    raise ValueError('Automatic historical metadata cannot be mixed with manual lot-size overrides')
                return self
            if not self.option_expiry or self.option_expiry>=now_ist().date():
                raise ValueError('Expired rolling history requires an actual past option expiry')
            if not self.option_rolling_confirmed or not self.option_historical_units:
                raise ValueError('Verify the historical monthly expiry/series and provide stock lot sizes and tick sizes')
            symbols=[r.symbol for r in self.option_historical_units]
            if len(symbols)!=len(set(symbols)):raise ValueError('Duplicate historical stock-option symbol')
        return self


class StockOptionArchiveImport(Model):
    name: str = Field(min_length=1,max_length=100)
    text: str = Field(min_length=1,max_length=25_000_000)


class StockStartRequest(Model):
    universe_id: str
    mode: Literal['paper','live']='paper'
    settings: StockSettings = Field(default_factory=StockSettings)
    live_confirmation: str=''


class EngineChoice(Model):
    engine: Literal['stocks','nifty50','stock_options','options','nifty_buy']


def stock_defaults(engine='stocks'):
    nifty=Settings(entry_confirmation='price_action',entry_time='09:16',pa_pattern_version=2,bias_rule_version=2)
    if engine in ('nifty50','stock_options'):
        return StockSettings(engine=engine,entry_trigger='nifty_signal',sector_filter_version=1,opening_gap_filter_version=1,opening_setups_version=1,max_trades=2,nifty=nifty,nifty_cost_sl_points=60)
    return StockSettings(nifty=nifty,opening_setups_version=1,nifty_cost_sl_points=60)
