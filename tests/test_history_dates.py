from datetime import datetime
import pytest
from app.models import HistoryRequest,FixedHistoryRequest,IST


@pytest.fixture(autouse=True)
def date_context(monkeypatch):
    monkeypatch.setattr('app.models.now_ist',lambda:datetime(2026,12,5,16,0,tzinfo=IST))


@pytest.mark.parametrize('model',[HistoryRequest,FixedHistoryRequest])
def test_expired_contract_is_valid_for_earlier_session(model):
    args=dict(session_date='2026-11-30',expiry_date='2026-12-01',historical_lot_size=65)
    if model is HistoryRequest:args['mapping_confirmed']=True
    assert model(**args).expiry_date.isoformat()=='2026-12-01'


@pytest.mark.parametrize('model',[HistoryRequest,FixedHistoryRequest])
def test_reversed_dates_explain_actual_values(model):
    args=dict(session_date='2026-12-04',expiry_date='2026-12-01',historical_lot_size=65)
    if model is HistoryRequest:args['mapping_confirmed']=True
    with pytest.raises(ValueError,match='Option expiry 2026-12-01 is before historical session 2026-12-04'):model(**args)


@pytest.mark.parametrize('session',['2026-12-05','2026-12-06'])
def test_current_and_future_sessions_explain_server_date(session):
    with pytest.raises(ValueError,match=r'must be before today \(2026-12-05 IST\)'):
        HistoryRequest(session_date=session,expiry_date='2026-12-08',historical_lot_size=65,mapping_confirmed=True)
