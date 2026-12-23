import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.store import Store


@pytest.mark.parametrize('payload_id', [None, 'saved-id', 'different-payload-id'])
@pytest.mark.parametrize('kind', ['job', 'session'])
def test_list_saved_records_uses_database_id(tmp_path, payload_id, kind):
    store = Store(tmp_path)
    payload = {'status': 'complete', 'result': {'preserved': True}}
    if payload_id is not None:
        payload['id'] = payload_id
    store.put(kind, 'saved-id', payload)

    reopened = Store(tmp_path)
    assert reopened.list(kind) == [{**payload, 'id': 'saved-id'}]
    # Reading does not rewrite the persisted payload or lose its other fields.
    assert reopened.get(kind, 'saved-id') == payload


def test_startup_and_state_with_existing_jobs_and_sessions(tmp_path):
    store = Store(tmp_path)
    store.put('job', 'finished-job', {
        'id': 'finished-job', 'status': 'complete', 'result': {'backtest_id': 'result-1'},
    })
    store.put('job', 'interrupted-job', {
        'id': 'interrupted-job', 'status': 'running', 'processed': 3,
    })
    store.put('session', 'closed-session', {
        'id': 'closed-session', 'status': 'closed', 'pnl': 123.45,
    })

    def no_broker(*args, **kwargs):
        pytest.fail('Loading completed records must not contact Dhan')

    app = create_app(tmp_path, broker_factory=no_broker)
    with TestClient(app) as client:
        assert client.get('/health').status_code == 200
        password = (tmp_path / 'admin-password.txt').read_text()
        response = client.post('/api/login', json={'password': password},
                               headers={'X-Condor-Request': '1'})
        assert response.status_code == 200
        response = client.get('/api/state')
        assert response.status_code == 200
        state = response.json()
        jobs = {job['id']: job for job in state['jobs']}
        assert jobs['finished-job']['result'] == {'backtest_id': 'result-1'}
        assert jobs['interrupted-job']['status'] == 'interrupted'
        assert jobs['interrupted-job']['processed'] == 3
        assert state['sessions'] == [
            {'id': 'closed-session', 'status': 'closed', 'pnl': 123.45},
        ]
    assert store.get('session', 'closed-session')['pnl'] == 123.45
