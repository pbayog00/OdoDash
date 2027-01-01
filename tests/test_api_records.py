"""API v1 for maintenance schedules, reminders, parts, notes, summary and history."""
from datetime import date, timedelta

import pytest

from app.models import Expense, FuelLog, MaintenanceSchedule, Note, Reminder, Vehicle

VALID = {
    'maintenance': {'name': 'Oil change', 'maintenance_type': 'oil_change', 'interval_months': 12},
    'reminders': {'title': 'Insurance', 'reminder_type': 'insurance', 'due_date': '2030-01-31'},
    'parts': {'name': 'Oil filter', 'part_type': 'oil_filter', 'quantity': 1},
    'notes': {'content': 'Rattle when cold', 'odometer': 1200},
}
RENAME = {'maintenance': 'name', 'reminders': 'title', 'parts': 'name', 'notes': 'content'}


@pytest.fixture
def api(client, api_headers, sample_vehicle):
    def call(method, path, json=None, status=200):
        resp = getattr(client, method)(
            '/api/v1' + path.replace('{v}', f'/vehicles/{sample_vehicle.id}'), json=json, headers=api_headers)
        assert resp.status_code == status, resp.get_data(as_text=True)
        return resp.get_json()
    return call


@pytest.fixture
def other_vehicle(_db, admin_user):
    vehicle = Vehicle(name='Not yours', vehicle_type='car', owner_id=admin_user.id)
    _db.session.add(vehicle)
    _db.session.commit()
    return vehicle


@pytest.mark.parametrize('kind', VALID)
def test_create_read_update_delete(api, kind):
    created = api('post', '{v}/' + kind, VALID[kind], 201)
    path = f'/{kind}/{created["id"]}'
    assert VALID[kind].items() <= created.items()

    listed = api('get', '{v}/' + kind)
    assert [r['id'] for r in listed[kind]] == [created['id']]
    assert listed['total'] == 1

    changed = api('patch', path, {RENAME[kind]: 'Renamed'})
    assert changed[RENAME[kind]] == 'Renamed'
    assert api('get', path) == changed

    api('delete', path)
    api('get', path, status=404)


@pytest.mark.parametrize('kind', VALID)
def test_needs_a_key(client, sample_vehicle, kind):
    assert client.get(f'/api/v1/vehicles/{sample_vehicle.id}/{kind}').status_code == 401


@pytest.mark.parametrize('kind', VALID)
def test_other_peoples_records_are_not_found(_db, api, admin_user, other_vehicle, kind):
    from app.routes.api_records import RESOURCES
    values = RESOURCES[kind].read(VALID[kind], creating=True)
    record = RESOURCES[kind].model(vehicle_id=other_vehicle.id, user_id=admin_user.id, **values)
    _db.session.add(record)
    _db.session.commit()

    api('get', f'/vehicles/{other_vehicle.id}/{kind}', status=404)
    api('post', f'/vehicles/{other_vehicle.id}/{kind}', VALID[kind], 404)
    for method in ('get', 'patch', 'delete'):
        api(method, f'/{kind}/{record.id}', {} if method == 'patch' else None, 404)


@pytest.mark.parametrize('kind,bad,message', [
    ('notes', {}, 'content is required'),
    ('notes', {'content': '   '}, 'content is required'),
    ('notes', {'content': 'x', 'odometer': 'far'}, 'odometer must be a number'),
    ('notes', {'content': 'x', 'odometer': -1}, 'odometer must be a number'),
    ('notes', {'content': 'x', 'colour': 'red'}, 'Unknown field: colour'),
    ('notes', {'content': 'x', 'date': '31/01/2026'}, 'date must be a date'),
    ('parts', {'name': 'x', 'part_type': 'flux'}, 'part_type must be one of'),
    ('parts', {'name': 'x', 'part_type': 'oil', 'supplier_url': 'javascript:alert(1)'}, 'supplier_url must start'),
    ('parts', {'name': 'x' * 101, 'part_type': 'oil'}, 'at most 100'),
    ('maintenance', {**VALID['maintenance'], 'interval_km': 0}, 'interval_km must be a whole number'),
    ('maintenance', {**VALID['maintenance'], 'auto_remind': 'yes'}, 'auto_remind must be true or false'),
    ('reminders', {'title': 'x', 'reminder_type': 'custom'}, 'due_date or due_odometer is required'),
    ('reminders', {'title': 'x', 'reminder_type': 'custom', 'due_odometer': 5, 'recurrence': 'yearly'},
     'repeating reminder'),
])
def test_bad_input_is_refused_with_a_reason(api, kind, bad, message):
    assert message in api('post', '{v}/' + kind, bad, 400)['error']
    assert api('get', '{v}/' + kind)['total'] == 0


@pytest.mark.parametrize('body', ['not json', '[]', '"text"', 'NaN'])
def test_a_body_that_is_not_an_object_is_refused(client, api_headers, sample_vehicle, body):
    resp = client.post(f'/api/v1/vehicles/{sample_vehicle.id}/notes', data=body,
                       content_type='application/json', headers=api_headers)
    assert resp.status_code == 400
    assert resp.get_json()['code'] == 'invalid_request'


def test_a_refused_edit_changes_nothing(_db, api):
    note = api('post', '{v}/notes', VALID['notes'], 201)
    api('patch', f'/notes/{note["id"]}', {'title': 'New', 'odometer': 'x'}, 400)
    api('patch', f'/notes/{note["id"]}', {'date': None}, 400)
    reminder = api('post', '{v}/reminders', VALID['reminders'], 201)
    api('patch', f'/reminders/{reminder["id"]}', {'title': 'New', 'due_date': None}, 400)

    assert db_get(_db, Note, note['id']).title is None
    assert db_get(_db, Reminder, reminder['id']).title == 'Insurance'


def db_get(_db, model, record_id):
    _db.session.expire_all()
    return _db.session.get(model, record_id)


def test_null_clears_an_optional_field(api):
    note = api('post', '{v}/notes', VALID['notes'], 201)
    assert api('patch', f'/notes/{note["id"]}', {'odometer': None})['odometer'] is None


def test_maintenance_due_point_follows_its_interval(_db, api, sample_vehicle):
    sample_vehicle.odometer_unit = 'km'
    _db.session.commit()
    schedule = api('post', '{v}/maintenance', {
        'name': 'Oil', 'maintenance_type': 'oil_change', 'interval_km': 10000, 'interval_months': 12,
        'last_performed_date': '2026-01-10', 'last_performed_odometer': 50000}, 201)
    assert (schedule['next_due_date'], schedule['next_due_odometer']) == ('2027-01-10', 60000)

    schedule = api('patch', f'/maintenance/{schedule["id"]}', {'interval_km': None})
    assert (schedule['next_due_date'], schedule['next_due_odometer']) == ('2027-01-10', None)


def test_completing_maintenance_moves_the_cycle_and_records_the_expense(_db, api, sample_vehicle):
    sample_vehicle.odometer_unit = 'km'
    _db.session.commit()
    schedule = api('post', '{v}/maintenance', {
        'name': 'Oil', 'maintenance_type': 'oil_change', 'interval_km': 10000}, 201)

    done = api('post', f'/maintenance/{schedule["id"]}/complete', {
        'performed_date': '2026-02-01', 'odometer': 61000, 'cost': 85.5, 'vendor': 'Garage'})

    assert done['maintenance']['next_due_odometer'] == 71000
    assert (done['expense']['cost'], done['expense']['vendor']) == (85.5, 'Garage')
    events = api('get', '{v}/history')['events']
    assert [(e['title'], e['cost']) for e in events] == [('Oil', 85.5)]


def test_completing_maintenance_needs_no_body_and_no_expense(_db, api):
    schedule = api('post', '{v}/maintenance', VALID['maintenance'], 201)
    done = api('post', f'/maintenance/{schedule["id"]}/complete')
    assert done['maintenance']['last_performed_date'] == date.today().isoformat()
    assert done['expense'] is None
    assert Expense.query.count() == 0


def test_a_reminder_can_be_due_at_a_reading(_db, api, sample_vehicle, test_user):
    _db.session.add(FuelLog(vehicle_id=sample_vehicle.id, user_id=test_user.id,
                            date=date(2026, 1, 1), odometer=9000))
    _db.session.commit()
    reminder = api('post', '{v}/reminders', {
        'title': 'Rotate tyres', 'reminder_type': 'custom', 'due_odometer': 10000}, 201)
    assert (reminder['due_date'], reminder['is_overdue']) == (None, False)

    # The next fill-up passes the reading.
    _db.session.add(FuelLog(vehicle_id=sample_vehicle.id, user_id=test_user.id,
                            date=date(2026, 2, 1), odometer=10050))
    _db.session.commit()
    assert api('get', f'/reminders/{reminder["id"]}')['is_overdue'] is True


def test_moving_a_reminder_lets_it_notify_again(_db, api):
    reminder = api('post', '{v}/reminders', VALID['reminders'], 201)
    db_get(_db, Reminder, reminder['id']).notification_sent = True
    _db.session.commit()
    api('patch', f'/reminders/{reminder["id"]}', {'title': 'Policy'})
    assert db_get(_db, Reminder, reminder['id']).notification_sent is True
    api('patch', f'/reminders/{reminder["id"]}', {'due_date': '2030-03-01'})
    assert db_get(_db, Reminder, reminder['id']).notification_sent is False


def test_completing_a_repeating_reminder_creates_the_next(api):
    reminder = api('post', '{v}/reminders', {**VALID['reminders'], 'recurrence': 'yearly'}, 201)
    assert api('post', f'/reminders/{reminder["id"]}/complete')['is_completed'] is True
    api('post', f'/reminders/{reminder["id"]}/complete', status=409)

    assert [r['due_date'] for r in api('get', '{v}/reminders')['reminders']] == ['2031-01-31']
    assert api('get', '{v}/reminders?completed=true')['total'] == 2
    assert api('post', f'/reminders/{reminder["id"]}/uncomplete')['is_completed'] is False


def test_deleting_a_schedule_closes_its_reminder(_db, api):
    schedule = api('post', '{v}/maintenance', {
        **VALID['maintenance'], 'last_performed_date': (date.today() - timedelta(days=400)).isoformat()}, 201)
    assert Reminder.query.filter_by(is_completed=False).count() == 1
    api('delete', f'/maintenance/{schedule["id"]}')
    assert MaintenanceSchedule.query.count() == 0
    assert Reminder.query.filter_by(is_completed=False).count() == 0


def test_history_can_be_limited_to_a_period(_db, api, sample_vehicle, test_user):
    for day in (1, 15, 28):
        _db.session.add(Expense(vehicle_id=sample_vehicle.id, user_id=test_user.id, category='repairs',
                                date=date(2026, 1, day), description=str(day), cost=1))
    _db.session.commit()
    events = api('get', '{v}/history?start=2026-01-02&end=2026-01-15')['events']
    assert [e['title'] for e in events] == ['15']
    api('get', '{v}/history?start=yesterday', status=400)


def test_summary_of_a_new_and_a_used_vehicle(_db, api, sample_vehicle, test_user):
    empty = api('get', '{v}/summary')
    assert empty['last_fill_up'] is None and empty['consumption'] == {'average': None, 'recent': None}

    sample_vehicle.odometer_unit = 'km'
    test_user.consumption_unit = 'L/100km'
    for i in range(6):
        _db.session.add(FuelLog(vehicle_id=sample_vehicle.id, user_id=test_user.id, is_full_tank=True,
                                date=date(2026, 1, 1 + i), odometer=1000 + 500 * i, volume=30, total_cost=50))
    _db.session.commit()
    api('post', '{v}/maintenance', VALID['maintenance'], 201)
    api('post', '{v}/reminders', VALID['reminders'], 201)

    summary = api('get', '{v}/summary')

    assert summary['odometer'] == 3500
    assert summary['consumption'] == {'average': 6.0, 'recent': 6.0}
    assert summary['costs']['fuel'] == 300
    assert summary['last_fill_up']['date'] == '2026-01-06'
    assert [m['name'] for m in summary['maintenance']] == ['Oil change']
    assert [r['title'] for r in summary['reminders']] == ['Insurance']


def test_a_viewer_can_read_but_not_write(_db, api, test_user):
    note = api('post', '{v}/notes', VALID['notes'], 201)
    test_user.role = 'viewer'
    _db.session.commit()
    for kind in VALID:
        api('get', '{v}/' + kind)
        api('post', '{v}/' + kind, VALID[kind], 403)
    api('delete', f'/notes/{note["id"]}', status=403)
    api('get', '{v}/summary')
