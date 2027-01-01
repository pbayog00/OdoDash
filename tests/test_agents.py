"""Keys for AI agents, the MCP server and the list of what agents changed."""
import base64
import json
from datetime import date

import pytest

from app.models import AgentChange, AgentKey, Expense, FuelLog, Note, User, Vehicle

V = 'io.modelcontextprotocol/'
MODERN = '2026-07-28'


@pytest.fixture
def make_key(_db, test_user):
    def make(can_write=True, user=test_user, name='Claude'):
        record, key = AgentKey.create(user, name, can_write)
        _db.session.add(record)
        _db.session.commit()
        return key
    return make


@pytest.fixture
def rpc(client, make_key):
    """Send one message the way a client of the handshake revisions does."""
    default = make_key()

    def send(method, params=None, key=default, status=200, **headers):
        resp = client.post('/mcp', json={'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params or {}},
                           headers={'Authorization': f'Bearer {key}', **headers})
        assert resp.status_code == status, resp.get_data(as_text=True)
        return resp.get_json()
    return send


@pytest.fixture
def tool(rpc):
    def call(name, /, ok=True, key=None, **arguments):
        extra = {'key': key} if key else {}
        result = rpc('tools/call', {'name': name, 'arguments': arguments}, **extra)['result']
        assert result['isError'] is not ok, result
        assert json.loads(result['content'][0]['text']) == result['structuredContent']
        return result['structuredContent']
    return call


def modern(method, params=None, version=MODERN, meta=None, headers=None):
    params = {**(params or {}), '_meta': {
        f'{V}protocolVersion': version, f'{V}clientCapabilities': {}, **(meta or {})}}
    all_headers = {'MCP-Protocol-Version': version, 'Mcp-Method': method, **(headers or {})}
    if method == 'tools/call':
        all_headers.setdefault('Mcp-Name', params['name'])
    return {'json': {'jsonrpc': '2.0', 'id': 'a', 'method': method, 'params': params},
            'headers': {k: v for k, v in all_headers.items() if v is not None}}


# --- Keys ------------------------------------------------------------------

def test_key_is_shown_once_and_only_its_hash_is_kept(auth_client, _db):
    resp = auth_client.post('/agents/create', data={'name': 'Claude', 'access': 'read'})
    page = resp.get_data(as_text=True)
    key = page.split('id="agent-key" class="settings-code">')[1].split('<')[0]
    record = AgentKey.query.one()

    assert resp.headers['Cache-Control'] == 'no-store'
    assert AgentKey.find(key) == record and record.can_write is False
    assert key not in (record.key_hash, record.hint)
    assert key not in auth_client.get('/agents/').get_data(as_text=True)


def test_a_revoked_key_stops_working(auth_client, make_key):
    key = make_key()
    headers = {'Authorization': f'Bearer {key}'}
    assert auth_client.get('/api/v1/vehicles', headers=headers).status_code == 200
    auth_client.post(f'/agents/{AgentKey.query.one().id}/revoke')
    assert auth_client.get('/api/v1/vehicles', headers=headers).status_code == 401


def test_only_the_owner_can_revoke_a_key(auth_client, make_key, admin_user):
    make_key(user=admin_user)
    assert auth_client.post(f'/agents/{AgentKey.query.one().id}/revoke').status_code == 404
    assert AgentKey.query.count() == 1


def test_a_viewer_can_manage_their_own_keys(auth_client, _db, test_user):
    test_user.role = 'viewer'
    _db.session.commit()
    auth_client.post('/agents/create', data={'name': 'Mine', 'access': 'write'})
    assert AgentKey.query.count() == 1


def test_a_read_only_key_cannot_write_through_the_api(client, make_key, sample_vehicle):
    headers = {'Authorization': f'Bearer {make_key(can_write=False)}'}
    path = f'/api/v1/vehicles/{sample_vehicle.id}/notes'
    assert client.get(path, headers=headers).status_code == 200
    resp = client.post(path, json={'content': 'x'}, headers=headers)
    assert (resp.status_code, resp.get_json()['code']) == (403, 'read_only_key')
    assert Note.query.count() == 0


def test_an_agent_cannot_delete_a_vehicle(client, make_key, sample_vehicle):
    resp = client.delete(f'/api/v1/vehicles/{sample_vehicle.id}',
                         headers={'Authorization': f'Bearer {make_key()}'})
    assert resp.status_code == 403
    assert Vehicle.query.count() == 1


@pytest.mark.parametrize('path', ['/api/ha/vehicles', '/api/backup/export'])
def test_an_agent_key_opens_nothing_but_v1(client, make_key, path):
    resp = client.get(path, headers={'Authorization': f'Bearer {make_key()}'})
    assert resp.status_code in (302, 401, 404)


def test_keys_and_log_go_with_the_account(admin_client, _db, make_key, test_user, admin_user, sample_vehicle, tool):
    tool('add_note', vehicle_id=sample_vehicle.id, content='x')
    Note.query.delete()
    sample_vehicle.owner_id = admin_user.id
    _db.session.commit()
    user_id = test_user.id
    admin_client.post(f'/auth/users/{user_id}/delete')
    assert _db.session.get(User, user_id) is None
    assert AgentKey.query.count() == AgentChange.query.count() == 0


# --- Protocol --------------------------------------------------------------

def test_handshake(rpc, client, make_key):
    result = rpc('initialize', {'protocolVersion': '2025-06-18', 'capabilities': {}, 'clientInfo': {}})['result']
    assert result['protocolVersion'] == '2025-06-18'
    assert result['serverInfo']['name'] == 'ododash' and 'tools' in result['capabilities']
    assert rpc('initialize', {'protocolVersion': '1999-01-01'})['result']['protocolVersion'] == '2025-11-25'
    assert rpc('ping')['result'] == {}
    resp = client.post('/mcp', json={'jsonrpc': '2.0', 'method': 'notifications/initialized'},
                       headers={'Authorization': f'Bearer {make_key()}'})
    assert (resp.status_code, resp.data) == (202, b'')


def test_modern_requests_describe_themselves(client, make_key):
    auth = {'Authorization': f'Bearer {make_key()}'}

    def send(*args, **kwargs):
        message = modern(*args, **kwargs)
        resp = client.post('/mcp', json=message['json'], headers={**auth, **message['headers']})
        return resp.status_code, resp.get_json()

    status, body = send('server/discover')
    assert status == 200 and body['result']['supportedVersions'] == [MODERN]
    assert body['result']['resultType'] == 'complete'
    assert body['result']['_meta'][f'{V}serverInfo']['name'] == 'ododash'

    status, body = send('tools/list')
    assert status == 200 and body['result']['cacheScope'] == 'private' and body['result']['ttlMs'] > 0

    call = {'name': 'list_vehicles', 'arguments': {}}
    assert send('tools/call', call)[1]['result']['isError'] is False
    wrapped = '=?base64?' + base64.b64encode(b'list_vehicles').decode() + '?='
    assert send('tools/call', call, headers={'Mcp-Name': wrapped})[0] == 200

    for refused, code, http in (
            (send('tools/call', call, headers={'Mcp-Name': 'delete_record'}), -32020, 400),
            (send('tools/call', call, headers={'Mcp-Method': None}), -32020, 400),
            (send('tools/list', headers={'MCP-Protocol-Version': '2025-11-25'}), -32020, 400),
            (send('tools/list', version='2099-01-01'), -32022, 400),
            (send('tools/list', meta={f'{V}clientCapabilities': None}), -32602, 400),
            (send('resources/list'), -32601, 404),
            (send('initialize', headers={'MCP-Protocol-Version': None}), None, 200)):
        assert refused[0] == http
        assert refused[1].get('error', {}).get('code') == code


@pytest.mark.parametrize('body,code', [
    ('{', -32700), ('[]', -32600), ('{"jsonrpc": "2.0", "id": 1}', -32600),
    ('{"jsonrpc": "2.0", "id": null, "method": "ping"}', -32600),
    ('{"jsonrpc": "2.0", "id": 1, "method": "ping", "params": [1]}', -32602),
])
def test_malformed_messages(client, make_key, body, code):
    resp = client.post('/mcp', data=body, headers={'Authorization': f'Bearer {make_key()}'})
    assert (resp.status_code, resp.get_json()['error']['code']) == (400, code)


def test_who_may_connect(client, api_headers, make_key):
    ping = {'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}
    assert client.post('/mcp', json=ping).status_code == 401
    # The account's own key has no name to write changes down under.
    assert client.post('/mcp', json=ping, headers=api_headers).status_code == 401
    auth = {'Authorization': f'Bearer {make_key()}'}
    assert client.post('/mcp', json=ping, headers={**auth, 'Origin': 'https://evil.example'}).status_code == 403
    assert client.post('/mcp', json=ping, headers={**auth, 'Origin': 'http://localhost'}).status_code == 200
    assert client.get('/mcp', headers=auth).status_code == 405


# --- Tools -----------------------------------------------------------------

def test_a_read_only_key_gets_only_tools_that_read(rpc, tool, make_key, sample_vehicle):
    key = make_key(can_write=False)
    full = rpc('tools/list')['result']['tools']
    reading = rpc('tools/list', key=key)['result']['tools']
    assert len(full) == 19
    assert [t['name'] for t in reading] == [
        'list_vehicles', 'get_vehicle_summary', 'get_vehicle_history', 'list_records',
        'list_attachments']
    assert all(t['annotations']['readOnlyHint'] for t in reading)
    # Calling one anyway is refused too.
    assert tool('add_note', ok=False, key=key, vehicle_id=sample_vehicle.id, content='x')['code'] == 'read_only_key'


ADD = {
    'fuel': ('add_fuel_log', {'date': '2026-01-05', 'odometer': 12000, 'volume': 40, 'price_per_unit': 1.5,
                              'fuel_type': 'petrol', 'station': 'Repsol'}),
    'expenses': ('add_expense', {'date': '2026-01-05', 'category': 'repairs', 'description': 'Clutch', 'cost': 640}),
    'trips': ('add_trip', {'date': '2026-01-05', 'purpose': 'business', 'start_odometer': 1, 'end_odometer': 9}),
    'charging': ('add_charging_session', {'date': '2026-01-05', 'kwh_added': 30, 'start_time': '10:00'}),
    'maintenance': ('add_maintenance_schedule', {'name': 'Oil', 'maintenance_type': 'oil_change', 'interval_km': 10000}),
    'reminders': ('add_reminder', {'title': 'ITV', 'reminder_type': 'mot', 'due_date': '2030-01-01'}),
    'parts': ('add_part', {'name': 'Filter', 'part_type': 'oil_filter'}),
    'notes': ('add_note', {'content': 'Rattle'}),
}


@pytest.mark.parametrize('kind', ADD)
def test_add_list_edit_and_delete(tool, sample_vehicle, kind):
    name, values = ADD[kind]
    added = tool(name, vehicle_id=sample_vehicle.id, **values)
    listed = tool('list_records', vehicle_id=sample_vehicle.id, record_type=kind)
    assert listed['total'] == 1
    field = 'content' if kind == 'notes' else 'notes' if kind not in ('maintenance', 'reminders') else 'description'
    edited = tool('update_record', record_type=kind, record_id=added['id'], changes={field: 'Changed'})
    assert edited[field] == 'Changed'
    tool('delete_record', record_type=kind, record_id=added['id'])
    assert tool('list_records', vehicle_id=sample_vehicle.id, record_type=kind)['total'] == 0

    log = AgentChange.query.order_by(AgentChange.id).all()
    assert [c.action for c in log if c.record_id == added['id'] and c.vehicle_id == sample_vehicle.id][:3] == [
        'create', 'update', 'delete']
    assert {c.key_name for c in log} == {'Claude'}


@pytest.mark.parametrize('name,arguments,message', [
    ('add_fuel_log', {'date': '2026-01-05'}, 'odometer is required'),
    ('add_fuel_log', {'date': 'today', 'odometer': 5}, 'date must be a date'),
    ('add_fuel_log', {'date': '2026-01-05', 'odometer': 5, 'volume': 'forty'}, 'volume must be a number'),
    ('add_expense', {'date': '2026-01-05', 'category': 'x', 'description': 'x', 'cost': 1}, 'category must be one of'),
    ('add_trip', {'date': '2026-01-05', 'purpose': 'business'}, 'start_odometer is required'),
    ('add_charging_session', {'date': '2026-01-05', 'end_soc': 120}, 'end_soc must be a percentage'),
    ('add_note', {'content': 'x', 'colour': 'red'}, 'Unknown'),
    ('list_records', {'record_type': 'users'}, 'record_type must be one of'),
])
def test_mistakes_come_back_as_advice(tool, sample_vehicle, name, arguments, message):
    assert message in tool(name, ok=False, vehicle_id=sample_vehicle.id, **arguments)['error']
    assert AgentChange.query.count() == 0


def test_edits_are_checked_too(tool, sample_expense):
    edit = {'record_type': 'expenses', 'record_id': sample_expense.id}
    for changes in ({'cost': 'x'}, {'user_id': 1}, {'date': None}, {}):
        tool('update_record', ok=False, changes=changes, **edit)
    assert tool('update_record', ok=False, record_type='expenses', record_id='1/../2',
                changes={'cost': 1})['error'] == 'record_id must be a whole number'


def test_other_peoples_vehicles_stay_hidden(tool, _db, admin_user):
    vehicle = Vehicle(name='Private', vehicle_type='car', owner_id=admin_user.id)
    _db.session.add(vehicle)
    _db.session.commit()
    assert tool('list_vehicles')['count'] == 0
    assert tool('get_vehicle_summary', ok=False, vehicle_id=vehicle.id)['code'] == 'not_found'
    tool('add_expense', ok=False, vehicle_id=vehicle.id, **ADD['expenses'][1])
    tool('get_vehicle_summary', ok=False, vehicle_id=99999)
    tool('list_records', ok=False, vehicle_id=99999, record_type='fuel')
    assert Expense.query.count() == 0


def test_a_crash_is_reported_without_details(tool, app, monkeypatch, sample_vehicle):
    monkeypatch.setattr('app.routes.api_records.vehicle_history', lambda *a: 1 / 0)
    answer = tool('get_vehicle_history', ok=False, vehicle_id=sample_vehicle.id)
    assert answer == {'error': 'The server could not do this', 'code': 'server_error'}


def test_completing_work_and_reading_it_back(tool, sample_vehicle):
    schedule = tool('add_maintenance_schedule', vehicle_id=sample_vehicle.id, **ADD['maintenance'][1])
    tool('complete_maintenance', record_id=schedule['id'], performed_date='2026-02-01', odometer=15000, cost=80)
    reminder = tool('add_reminder', vehicle_id=sample_vehicle.id, **ADD['reminders'][1])
    tool('complete_reminder', record_id=reminder['id'])
    events = tool('get_vehicle_history', vehicle_id=sample_vehicle.id, start='2026-01-01')['events']
    assert [(e['title'], e['cost']) for e in events] == [('Oil', 80)]


# --- Change log ------------------------------------------------------------

def test_log_has_the_values_before_and_after(tool, sample_expense):
    before = sample_expense.cost
    tool('update_record', record_type='expenses', record_id=sample_expense.id, changes={'cost': 12.5})
    change = AgentChange.query.one()
    assert change.fields == [('cost', before, 12.5)]
    tool('delete_record', record_type='expenses', record_id=sample_expense.id)
    deleted = AgentChange.query.order_by(AgentChange.id.desc()).first()
    assert deleted.action == 'delete' and ('cost', 12.5, None) in deleted.fields


def test_only_agents_are_logged(tool, client, api_headers, sample_vehicle, make_key):
    tool('list_vehicles')
    client.post(f'/api/v1/vehicles/{sample_vehicle.id}/notes', json={'content': 'mine'}, headers=api_headers)
    assert AgentChange.query.count() == 0
    client.post(f'/api/v1/vehicles/{sample_vehicle.id}/notes', json={'content': 'agent'},
                headers={'Authorization': f'Bearer {make_key(name="Script")}'})
    assert AgentChange.query.one().key_name == 'Script'


def test_page_shows_your_own_log_escaped(auth_client, _db, test_user, admin_user):
    for user, label in ((test_user, '<b>Mine</b>'), (admin_user, 'Theirs')):
        _db.session.add(AgentChange(
            user_id=user.id, key_name='Claude', action='update', record_type='expenses', record_id=1,
            label=label, changes=json.dumps({'cost': [1, 2]})))
    _db.session.commit()
    page = auth_client.get('/agents/').get_data(as_text=True)
    assert '&lt;b&gt;Mine&lt;/b&gt;' in page and 'Theirs' not in page
