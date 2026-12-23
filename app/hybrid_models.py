"""Research-only controls; these types cannot arm the trading executor."""
from datetime import date,time
from typing import Literal
from pydantic import Field,model_validator,field_validator
from .models import Model,Settings,HistoryRequest


class ExpiryPair(Model):
    session: date
    near: date
    far: date

    @model_validator(mode='after')
    def ordered(self):
        if not self.session<=self.near<self.far:raise ValueError('Expiry pair requires session <= near < far')
        return self


class HybridRequest(Model):
    dataset_ids: list[str] = Field(min_length=1,max_length=40)
    start_date: date
    training_end: date
    end_date: date
    mode: Literal['directional','range'] = 'directional'
    expiry_pairs: list[ExpiryPair] = Field(default_factory=list,max_length=260)
    risk_budget: float = Field(15000,gt=0,le=1000000)
    profit_target_r: float = Field(.25,gt=0,le=3)
    short_delta: float = Field(.30,ge=.10,le=.45)
    long_delta: float = Field(.60,ge=.50,le=.85)
    delta_tolerance: float = Field(.05,gt=0,le=.15)
    wing_width: int = Field(100,ge=50,le=1000,multiple_of=50)
    stress_spot_pct: float = Field(2,ge=.5,le=10)
    stress_iv_pct: float = Field(25,ge=10,le=100)
    range_entry_time: str = '10:15'
    range_max_width_pct: float = Field(.6,gt=0,le=3)
    range_max_drift_pct: float = Field(.15,gt=0,le=2)
    range_max_efficiency: float = Field(.25,gt=0,le=1)
    min_training_trades: int = Field(3,ge=1,le=100)
    settings: Settings = Field(default_factory=Settings)

    @field_validator('range_entry_time')
    @classmethod
    def clock(cls,value):
        if len(value)!=5 or not time(9,30)<=time.fromisoformat(value)<=time(14,30):
            raise ValueError('Range entry must be HH:MM between 09:30 and 14:30')
        return value

    @model_validator(mode='after')
    def valid(self):
        if not self.start_date<=self.training_end<self.end_date or (self.end_date-self.start_date).days>366:
            raise ValueError('Use start <= training end < end, within one year')
        if len(set(self.dataset_ids))!=len(self.dataset_ids):raise ValueError('Duplicate dataset selection')
        if len({p.session for p in self.expiry_pairs})!=len(self.expiry_pairs):raise ValueError('Duplicate expiry pair session')
        if any(not self.start_date<=p.session<=self.end_date for p in self.expiry_pairs):raise ValueError('Expiry pair outside selected dates')
        if self.mode=='range' and self.range_entry_time>=self.settings.exit_time:raise ValueError('Range entry must precede square-off')
        return self


class PairHistoryRequest(Model):
    near: HistoryRequest
    far: HistoryRequest

    @model_validator(mode='after')
    def valid(self):
        if self.near.session_date!=self.far.session_date or self.near.expiry_date>=self.far.expiry_date:
            raise ValueError('Use the same historical session with distinct, ordered expiries')
        if self.near.historical_lot_size!=self.far.historical_lot_size:
            raise ValueError('This research version requires matching units per lot across expiries')
        if (self.near.expiry_flag,self.near.expiry_code)==(self.far.expiry_flag,self.far.expiry_code):
            raise ValueError('Two different expiries cannot use the same rolling series mapping')
        for r in (self.near,self.far):
            if r.expiry_code!=1 and r.strike_range>3:raise ValueError('Non-near rolling series supports at most ATM +/-3')
        return self
