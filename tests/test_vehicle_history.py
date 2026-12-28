"""The combined chart: consumption with repairs, services and expenses on it."""
import json
import re
from datetime import date

from app.models import Expense, FuelLog, MaintenanceEvent
from app.services.vehicle_history import vehicle_history as build_history


def vehicle_history(app, vehicle, user):
    # The category labels follow the request's language.
    with app.test_request_context():
        return build_history(vehicle, user)


def _fill(_db, vehicle, user, **kwargs):
    _db.session.add(FuelLog(vehicle_id=vehicle.id, user_id=user.id, is_full_tank=True, **kwargs))


def _expense(vehicle, user, **kwargs):
    return Expense(vehicle_id=vehicle.id, user_id=user.id, **kwargs)


def _service(vehicle, user, **kwargs):
    return MaintenanceEvent(vehicle_id=vehicle.id, user_id=user.id, maintenance_type='oil_change', **kwargs)


def test_consumption_is_in_the_users_unit(app, _db, test_user, sample_vehicle):
    test_user.consumption_unit = 'L/100km'
    sample_vehicle.odometer_unit = 'km'
    _fill(_db, sample_vehicle, test_user, date=date(2026, 1, 1), odometer=1000, volume=40)
    _fill(_db, sample_vehicle, test_user, date=date(2026, 1, 20), odometer=1500, volume=30)
    _db.session.commit()

    history = vehicle_history(app, sample_vehicle, test_user)

    assert [(p['date'], p['value']) for p in history['consumption']] == [('2026-01-20', 6.0)]
    assert history['consumption_unit'] == 'L/100km'
    assert history['odometer_unit'] == 'km'


def test_events_are_sorted_and_grouped_by_kind(app, _db, test_user, sample_vehicle):
    _db.session.add_all([
        _expense(sample_vehicle, test_user, date=date(2026, 3, 1), category='insurance', description='Policy', cost=300),
        _expense(sample_vehicle, test_user, date=date(2026, 1, 5), category='repairs', description='Clutch', cost=450),
        _expense(sample_vehicle, test_user, date=date(2026, 2, 5), category='maintenance', description='Oil', cost=80),
    ])
    _db.session.commit()

    events = vehicle_history(app, sample_vehicle, test_user)['events']

    assert [(e['title'], e['kind'], e['cost']) for e in events] == [
        ('Clutch', 'repairs', 450), ('Oil', 'maintenance', 80), ('Policy', 'other', 300)]


def test_a_service_logged_with_its_expense_appears_once(app, _db, test_user, sample_vehicle):
    done = date(2026, 2, 5)
    _db.session.add_all([
        _expense(sample_vehicle, test_user, date=done, category='maintenance', description='Oil', cost=80, odometer=2000),
        _service(sample_vehicle, test_user, name='Oil', performed_date=done, odometer=2000),
        _service(sample_vehicle, test_user, name='Filter', performed_date=done, odometer=2000),
        _service(sample_vehicle, test_user, name='Undated', odometer=1),
    ])
    _db.session.commit()

    events = vehicle_history(app, sample_vehicle, test_user)['events']

    assert [(e['title'], e['cost']) for e in events] == [('Oil', 80), ('Filter', None)]


def test_timeline_page_carries_the_chart_data_escaped(_db, auth_client, test_user, sample_vehicle):
    title = '</script><script>alert(1)</script>'
    _db.session.add(_expense(sample_vehicle, test_user, date=date(2026, 1, 5),
                             category='repairs', description=title, cost=1))
    _db.session.commit()

    html = auth_client.get(f'/timeline/{sample_vehicle.id}').get_data(as_text=True)

    data = json.loads(re.search(r'<script type="application/json">(.*?)</script>', html, re.S).group(1))
    assert data['events'][0]['title'] == title
    assert title not in html


def test_a_vehicle_without_records_has_no_combined_chart(auth_client, sample_vehicle):
    html = auth_client.get(f'/timeline/{sample_vehicle.id}').get_data(as_text=True)
    assert 'data-history-chart' not in html
