"""`flask import-may`: what a May backup leaves out."""
import sqlite3
from datetime import date, time

import pytest

from app.models import (
    ChargingSession, FuelLog, MaintenanceSchedule, MileageAllowance, Note, TireSet,
    TripTemplate, Vehicle,
)

# The columns of May 0.54's tables that the import reads, plus a few it ignores.
SCHEMA = """
CREATE TABLE users (id INTEGER PRIMARY KEY, username, tread_unit);
CREATE TABLE vehicles (id INTEGER PRIMARY KEY, owner_id, name, vehicle_type, make, model, year,
    vin, registration, notes, garage_id, custodian);
CREATE TABLE garages (id INTEGER PRIMARY KEY, identity, owner_id, name);
CREATE TABLE notes (id INTEGER PRIMARY KEY, vehicle_id, user_id, date, title, content, odometer);
CREATE TABLE odometer_readings (id INTEGER PRIMARY KEY, vehicle_id, user_id, date, reading, notes);
CREATE TABLE mileage_allowances (id INTEGER PRIMARY KEY, vehicle_id, user_id, date, description,
    distance, rate_per_unit, amount);
CREATE TABLE trip_templates (id INTEGER PRIMARY KEY, user_id, vehicle_id, name, purpose,
    start_location, end_location, description, notes);
CREATE TABLE maintenance_schedules (id INTEGER PRIMARY KEY, vehicle_id, name, maintenance_type, interval_hours);
CREATE TABLE fuel_logs (id INTEGER PRIMARY KEY, vehicle_id, date, odometer, volume, notes, fuel_grade,
    discount_amount, original_currency, exchange_rate, original_total_cost);
CREATE TABLE charging_sessions (id INTEGER PRIMARY KEY, vehicle_id, date, start_time, end_date, odometer,
    kwh_added, is_partial, is_missed);
CREATE TABLE tire_sets (id INTEGER PRIMARY KEY, vehicle_id, name, tire_type, size, tread_warning_mm, tread_replace_mm);
CREATE TABLE tires (id INTEGER PRIMARY KEY, tire_set_id, identity, label);
CREATE TABLE tire_measurements (id INTEGER PRIMARY KEY, tire_id, measured_date, depth_mm, odometer, position);

INSERT INTO users VALUES (1, 'may-user', 'mm');
INSERT INTO vehicles VALUES (7, 1, 'Golf', 'car', 'VW', 'Golf', 2015, NULL, '1234 BCD', NULL, 3, 'Ana');
INSERT INTO garages VALUES (3, 'x', 1, 'Casa');
INSERT INTO notes VALUES (1, 7, 1, '2026-01-02', NULL, 'Ruido', 1000);
INSERT INTO odometer_readings VALUES (1, 7, 1, '2026-01-03', 1100.5, NULL), (2, 7, NULL, '2026-02-03', 1200, 'Taller');
INSERT INTO mileage_allowances VALUES (1, 7, 1, '2026-01-04', 'Obra', 20, 0.26, 5.2), (2, 7, 1, '2026-01-04', 'Obra', 20, 0.26, 5.2);
INSERT INTO trip_templates VALUES (1, 1, 7, 'Trabajo', 'commute', 'A', 'B', NULL, NULL), (2, 1, NULL, 'Otro', 'other', NULL, NULL, NULL, NULL);
INSERT INTO maintenance_schedules VALUES (1, 7, 'Aceite', 'oil_change', 250);
INSERT INTO fuel_logs VALUES (1, 7, '2026-01-05', 1150.0, 40.0, 'Mine', 'E10', 2.5, 'USD', 0.92, 50),
    (2, 7, '2026-01-09', 1300.0, 30.0, NULL, NULL, NULL, NULL, NULL, NULL);
INSERT INTO charging_sessions VALUES (1, 7, '2026-01-06', '23:00:00.000000', '2026-01-07', 1160.0, 12.0, 1, 0);
INSERT INTO tire_sets VALUES (1, 7, 'Winter', 'winter', '205/55 R16', 4, 1.6);
INSERT INTO tires VALUES (1, 1, 'y', 'Tire 1');
INSERT INTO tire_measurements VALUES (1, 1, '2026-01-08', 6.5, 1170, 'FL');
"""


@pytest.fixture
def may_folder(tmp_path):
    with sqlite3.connect(tmp_path / 'may.db') as connection:
        connection.executescript(SCHEMA)
    connection.close()
    return tmp_path


@pytest.fixture
def restored(_db, test_user):
    """The vehicle as restoring May's ZIP leaves it."""
    vehicle = Vehicle(name='Golf', vehicle_type='car', make='VW', model='Golf', year=2015,
                      registration='1234 bcd', owner_id=test_user.id)
    _db.session.add(vehicle)
    _db.session.flush()
    own = {'vehicle_id': vehicle.id, 'user_id': test_user.id}
    _db.session.add_all([
        FuelLog(**own, date=date(2026, 1, 5), odometer=1150, volume=40, notes='Mine'),
        FuelLog(**own, date=date(2026, 1, 9), odometer=1300, volume=30),
        ChargingSession(**own, date=date(2026, 1, 6), start_time=time(23), odometer=1160, kwh_added=12),
        MaintenanceSchedule(**own, name='Aceite', maintenance_type='oil_change'),
        TireSet(**own, name='Winter', tire_type='winter', size='205/55 R16'),
    ])
    _db.session.commit()
    return vehicle


@pytest.fixture
def run(runner, may_folder, test_user):
    def invoke(*options, path=may_folder, code=0):
        result = runner.invoke(args=['import-may', str(path), '--user', test_user.username, *options])
        assert result.exit_code == code, result.output
        return result.output
    return invoke


def everything():
    return {
        'notes': sorted((n.date, n.title, n.content, n.odometer) for n in Note.query),
        'allowances': [(a.date, a.description, a.distance, a.rate_per_unit, a.amount) for a in MileageAllowance.query],
        'templates': [(t.name, t.purpose, t.vehicle_id, t.start_location) for t in TripTemplate.query.order_by('id')],
        'texts': [r.notes for r in (*FuelLog.query.order_by('id'), *ChargingSession.query, *TireSet.query, *Vehicle.query)],
        'hours': [m.interval_hours for m in MaintenanceSchedule.query],
    }


def test_brings_over_what_the_restore_leaves_out(run, restored):
    run()
    data = everything()
    assert data['notes'] == [
        (date(2026, 1, 2), None, 'Ruido', 1000), (date(2026, 1, 3), 'Odometer reading', 'Odometer reading', 1100.5),
        (date(2026, 2, 3), 'Odometer reading', 'Taller', 1200)]
    assert data['allowances'] == [(date(2026, 1, 4), 'Obra', 20, 0.26, 5.2)] * 2
    assert data['templates'] == [('Trabajo', 'commute', restored.id, 'A'), ('Otro', 'other', None, None)]
    assert data['hours'] == [250]
    assert data['texts'] == [
        'Mine\nFuel grade: E10\nDiscount: 2.5\nPaid: 50 USD (rate 0.92)', None,
        'Ended on 2026-01-07\nPartial charge',
        'Tread warning at 4 mm\nReplace at 1.6 mm\n2026-01-08: Tire 1 (FL) 6.5 mm at 1170',
        'Garage: Casa\nCustodian: Ana']


def test_a_second_run_adds_nothing(run, restored):
    run()
    before = everything()
    assert ' 0 added' in run() and everything() == before


def test_dry_run_and_the_original_are_left_alone(run, restored, may_folder):
    before, original = everything(), (may_folder / 'may.db').read_bytes()
    assert 'Notes: 1 added' in run('--dry-run')
    assert everything() == before
    run()
    assert (may_folder / 'may.db').read_bytes() == original
    assert [p.name for p in may_folder.iterdir()] == ['may.db']


def test_says_what_is_missing_when_the_backup_was_not_restored(run):
    assert 'Restore May\'s backup first' in run(code=1)
    assert Note.query.count() == 0


def test_a_missing_record_is_named_and_the_rest_still_comes(run, restored, _db):
    FuelLog.query.delete()
    _db.session.commit()
    output = run(code=1)
    assert '2026-01-05' in output and 'Fuel grade: E10' in output
    assert Note.query.count() == 3


def test_only_your_vehicles_are_touched(run, restored, _db, admin_user):
    restored.owner_id = admin_user.id
    _db.session.commit()
    run(code=1)
    assert Note.query.count() == 0


def test_several_may_users(run, restored, may_folder):
    with sqlite3.connect(may_folder / 'may.db') as connection:
        connection.execute("INSERT INTO users VALUES (2, 'other', 'mm')")
    connection.close()
    assert '--may-user' in run(code=1)
    assert 'no user "x"' in run('--may-user', 'x', code=1)
    run('--may-user', 'may-user')
    assert Note.query.count() == 3


def test_an_older_may_without_the_newer_tables(run, restored, may_folder):
    with sqlite3.connect(may_folder / 'may.db') as connection:
        for table in ('odometer_readings', 'garages', 'tires', 'tire_measurements', 'trip_templates'):
            connection.execute(f'DROP TABLE {table}')
    connection.close()
    run()
    assert Note.query.count() == 1


def test_changes_still_in_the_write_ahead_log_are_read(run, restored, may_folder):
    connection = sqlite3.connect(may_folder / 'may.db')
    connection.execute('PRAGMA journal_mode = WAL')
    connection.execute("INSERT INTO notes VALUES (9, 7, 1, '2026-03-01', 'Late', 'x', NULL)")
    connection.commit()
    run()
    connection.close()
    assert Note.query.filter_by(title='Late').count() == 1


@pytest.mark.parametrize('content', [b'not a database at all, just text', None])
def test_a_wrong_path_is_explained(run, tmp_path, content):
    path = tmp_path / 'other.db'
    if content:
        path.write_bytes(content)
    assert ('not a SQLite database' if content else 'does not exist') in run(path=path, code=1)
