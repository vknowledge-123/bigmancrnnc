from datetime import date, datetime, time
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator, model_serializer

IST = ZoneInfo('Asia/Kolkata')


def now_ist():
    return datetime.now(IST)


class Model(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)


class Settings(Model):
    management_mode: Literal['legacy','adaptive_v1','adaptive_oi'] = 'legacy'
    auto_strike_mode: Literal['otm','atm','itm','atm_itm'] = 'otm'
    auto_risk: float = Field(3000, gt=0, le=1000000)
    auto_max_trades: int = Field(1, ge=0, le=1)
    auto_max_adjustments: int = Field(1, ge=0, le=1)
    auto_setups: list[str] | None = None
    auto_max_slippage: float = Field(1,ge=0,le=50)
    auto_gamma_loss_pct: float = Field(25, gt=0, le=100)
    auto_vega_loss_pct: float = Field(25, gt=0, le=100)
    entry_confirmation: Literal['none','price_action'] = 'none'
    pa_timeframe_minutes: Literal[1,3,5,15] = 1
    pa_breakout_reference: Literal['opposite_candle','previous_day','previous_candle'] = 'opposite_candle'
    pa_initial_rule: Literal['breakout','two_or_breakout'] = 'two_or_breakout'
    pa_anchor: Literal['first','extreme'] = 'first'
    pa_pattern_version: Literal[1,2] = 1
    round_sweep_enabled: bool = False
    bias_rule_version: Literal[1,2] = 1
    directional_adjustment: bool = False
    adjustment_time: str = '10:15'
    strategy: Literal['iron_condor','credit_spread'] = 'iron_condor'
    selection_mode: Literal['points','delta'] = 'points'
    near_delta: float = Field(0.30, gt=0, le=0.5)
    far_delta: float = Field(0.15, gt=0, le=0.5)
    delta_tolerance: float = Field(0.05, gt=0, le=0.15)
    delta_scan_distance: int = Field(1500, ge=500, le=3000, multiple_of=50)
    structure_filter: bool = False
    structure_buffer: float = Field(0, ge=0, le=500)
    historical_rate_pct: float = Field(6, ge=-5, le=25)
    historical_yield_pct: float = Field(0, ge=0, le=15)
    entry_time: str = '09:25'
    exit_time: str = '15:15'
    near_distance: int = Field(150, ge=50, le=3000, multiple_of=50)
    far_distance: int = Field(400, ge=50, le=5000, multiple_of=50)
    wing_width: int = Field(100, ge=50, le=2000, multiple_of=50)
    lots: int = Field(1, ge=1, le=50)
    profit_target_pct: float = Field(50, gt=0, le=100)
    stop_loss_pct: float = Field(100, gt=0, le=1000)
    max_daily_loss: float = Field(5000, gt=0, le=1000000)
    min_credit: float = Field(5, gt=0, le=1000)
    max_spread_pct: float = Field(15, gt=0, le=100)
    slippage_points: float = Field(0.5, ge=0, le=50)
    fee_per_order: float = Field(20, ge=0, le=1000)
    turnover_cost_bps: float = Field(10, ge=0, le=100)
    quote_age_seconds: int = Field(5, ge=1, le=30)
    order_timeout_seconds: int = Field(15, ge=5, le=60)
    limit_buffer_ticks: int = Field(2, ge=0, le=20)
    entry_window_seconds: int = Field(60, ge=10, le=300)
    capital_limit: float = Field(200000, gt=0, le=100000000)

    @field_validator('entry_time', 'exit_time', 'adjustment_time')
    @classmethod
    def clock(cls, value):
        parsed = time.fromisoformat(value)
        if len(value) != 5 or parsed.second or not time(9, 15) <= parsed <= time(15, 20):
            raise ValueError('Use HH:MM between 09:15 and 15:20 IST')
        return value

    @model_validator(mode='after')
    def ranges(self):
        if self.auto_setups is not None:
            from .stock_models import ENTRY_SETUPS
            if set(self.auto_setups)-ENTRY_SETUPS.keys() or len(set(self.auto_setups))!=len(self.auto_setups):
                raise ValueError('Unknown or duplicate Nifty setup')
        if self.management_mode=='adaptive_oi':
            if self.slippage_points>self.auto_max_slippage:
                raise ValueError('Simulated slippage exceeds automatic entry limit')
            if self.entry_time<'09:16':
                raise ValueError('Automatic selection requires at least one completed minute')
        if self.structure_filter and self.selection_mode!='delta':
            raise ValueError('Support/resistance filtering requires delta selection')
        if self.strategy=='iron_condor' and self.near_delta<self.far_delta:
            raise ValueError('Bias-side delta must be at least the opposite-side delta')
        if self.selection_mode=='delta' and self.entry_time=='09:15':
            raise ValueError('Delta backtests need a completed same-day minute; use entry at 09:16 or later')
        if self.entry_time >= self.exit_time:
            raise ValueError('Entry must precede square-off')
        if self.strategy=='iron_condor' and self.far_distance < self.near_distance:
            raise ValueError('Far distance must be at least the near distance')
        return self


class Bar(Model):
    timestamp: datetime
    open: float = Field(gt=0)
    high: float = Field(gt=0)
    low: float = Field(gt=0)
    close: float = Field(gt=0)
    volume: float = Field(0, ge=0)

    @model_validator(mode='after')
    def valid(self):
        if self.timestamp.tzinfo is None:
            raise ValueError('Timestamps must include timezone')
        self.timestamp = self.timestamp.astimezone(IST)
        if not self.low <= min(self.open, self.close) <= max(self.open, self.close) <= self.high:
            raise ValueError('Invalid OHLC ordering')
        return self


class OptionBar(Bar):
    oi: float | None = Field(None,ge=0)
    iv: float | None = Field(None,ge=0)
    spot: float | None = Field(None,ge=0)
    expiry: date
    strike: int = Field(gt=0)
    option_type: Literal['CE', 'PE']
    lot_size: int = Field(gt=0, le=10000)

    @model_serializer(mode='wrap')
    def omit_unknown_fields(self,handler):
        result=handler(self)
        for k in ('oi','iv','spot'):
            if result.get(k) is None:result.pop(k,None)
        return result


class Dataset(Model):
    name: str = Field(min_length=1, max_length=100)
    source: Literal['csv', 'dhan_rolling', 'dhan_fixed', 'demo'] = 'csv'
    daily: list[Bar] = Field(max_length=3000)
    spot: list[Bar] = Field(max_length=150000)
    options: list[OptionBar] = Field(max_length=250000)
    metadata: dict = Field(default_factory=dict)


class BacktestRequest(Model):
    dataset_id: str
    use_nearest_oi: bool = False
    test_flexible_entry: bool = False
    start_date: date
    end_date: date
    settings: Settings = Field(default_factory=Settings)
    research_risk_budget: float = Field(0, ge=0, le=1000000)

    @model_validator(mode='after')
    def dates(self):
        if self.test_flexible_entry and self.settings.management_mode!='adaptive_oi':
            raise ValueError('Flexible entry research requires Automatic Greeks + OI')
        if self.use_nearest_oi and self.settings.management_mode!='adaptive_oi':
            raise ValueError('Nearest-expiry OI history is for Automatic Greeks + OI only')
        if self.end_date < self.start_date or (self.end_date - self.start_date).days > 366:
            raise ValueError('Choose an ordered date range up to one year')
        return self


class CompleteHistoryRequest(BacktestRequest):
    historical_lot_size: int = Field(gt=1, le=10000)


class SpreadComparisonRequest(Model):
    dataset_ids: list[str] = Field(min_length=1,max_length=40)
    start_date: date
    training_end: date
    end_date: date
    risk_budget: float = Field(15000,gt=0,le=1000000)
    settings: Settings = Field(default_factory=Settings)

    @model_validator(mode='after')
    def dates(self):
        if not self.start_date<=self.training_end<self.end_date or (self.end_date-self.start_date).days>366:
            raise ValueError('Use start <= training end < validation end, within one year')
        if len(set(self.dataset_ids))!=len(self.dataset_ids):raise ValueError('Choose each dataset only once')
        return self


class FixedHistoryRequest(Model):
    session_date: date
    expiry_date: date
    historical_lot_size: int = Field(gt=1, le=10000)
    settings: Settings = Field(default_factory=Settings)

    @model_validator(mode='after')
    def completed_session(self):
        validate_history_dates(self.session_date,self.expiry_date)
        return self


class HistoryRequest(Model):
    session_date: date
    expiry_date: date
    expiry_flag: Literal['WEEK', 'MONTH'] = 'WEEK'
    expiry_code: int = Field(1, ge=1, le=3)
    historical_lot_size: int = Field(gt=1, le=10000)
    mapping_confirmed: bool = False
    strike_range: int = Field(10, ge=1, le=10)

    @model_validator(mode='after')
    def validate_mapping(self):
        if not self.mapping_confirmed:
            raise ValueError('Confirm the actual historical expiry and lot size for the selected rolling series')
        validate_history_dates(self.session_date,self.expiry_date)
        return self


def validate_history_dates(session,expiry):
    today=now_ist().date()
    if session>=today:
        raise ValueError(f'Historical session {session} must be before today ({today} IST). This download accepts prior sessions only. Option expiry entered: {expiry}.')
    if expiry<session:
        raise ValueError(f'Option expiry {expiry} is before historical session {session}. Choose a session on/before that expiry; for example, session 2026-11-30 with expiry 2026-12-01. Expired contracts are allowed in rolling history.')


class StartRequest(Model):
    validation_id: str = ''
    mode: Literal['paper', 'live'] = 'paper'
    expiry: date
    settings: Settings = Field(default_factory=Settings)
    live_confirmation: str = ''


class Credentials(Model):
    client_id: str = Field(min_length=1, max_length=100, pattern=r'^\d+$')
    access_token: str = Field(min_length=10, max_length=5000)


class Login(Model):
    password: str = Field(min_length=1, max_length=200)
