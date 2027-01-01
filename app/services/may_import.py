"""Bring over what a May backup leaves behind.

Restoring May's ZIP covers most records, but May's export leaves some out and
OdoDash has no place for others. This reads May's own database and adds them to
the vehicles that the restore created:

* notes, mileage allowances, trip templates and engine-hour intervals become
  the same kind of record here;
* odometer readings become notes, and details without a field of their own
  (tread depths, fuel grade, foreign currency and so on) go into the notes of
  the record they belong to, so nothing is lost.

It only adds. Run twice, it changes nothing the second time. May's database is
copied and only the copy is opened.
"""
import os
import shutil
import sqlite3
import tempfile
from collections import Counter

import click
from flask.cli import with_appcontext

from app import db
from app.models import (
    MaintenanceSchedule, MileageAllowance, Note, TripTemplate, User, Vehicle,
)
from app.services.backup_restore import (
    PARSERS, VEHICLE_SECTION, VEHICLE_SECTIONS, _normalise, _vehicle_match,
)

SECTIONS = {section.name: section for section in VEHICLE_SECTIONS}

READING_TITLE = 'Odometer reading'


class MayImportError(Exception):
    """May's data cannot be read, or does not say whose it is."""


class MayDatabase:
    """Read-only view of a May database, of any version."""

    def __init__(self, path):
        if os.path.isdir(path):
            path = os.path.join(path, 'may.db')
        if not os.path.isfile(path):
            raise MayImportError(f'{path} does not exist')
        self._folder = tempfile.TemporaryDirectory()
        copy = os.path.join(self._folder.name, 'may.db')
        shutil.copyfile(path, copy)
        if os.path.exists(path + '-wal'):
            # Changes that May has not merged into the main file yet.
            shutil.copyfile(path + '-wal', copy + '-wal')
        self._connection = sqlite3.connect(copy)
        self._connection.row_factory = sqlite3.Row
        try:
            self._tables = {row[0] for row in self._connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'")}
        except sqlite3.DatabaseError:
            self.close()
            raise MayImportError(f'{path} is not a SQLite database') from None
        if not {'users', 'vehicles'} <= self._tables:
            self.close()
            raise MayImportError(f'{path} is not a May database')

    def close(self):
        self._connection.close()
        self._folder.cleanup()

    def rows(self, table, **where):
        """Rows as dicts. A table this version of May does not have is empty."""
        if table not in self._tables:
            return []
        # Table and column names come from this module, never from the data.
        condition = ' AND '.join(f'{column} = ?' for column in where) or '1'
        return [dict(row) for row in self._connection.execute(
            f'SELECT * FROM {table} WHERE {condition} ORDER BY rowid', tuple(where.values()))]


def _number(value):
    return f'{value:g}' if abs(value) < 1e6 else f'{value:.2f}'


def _add_text(record, lines):
    """Append the lines that ``record.notes`` lacks. True if there were any."""
    present = (record.notes or '').splitlines()
    missing = [line for line in lines if line not in present]
    if missing:
        record.notes = '\n'.join(present + missing)
    return bool(missing)


def _parse(row, **parsers):
    return {column: PARSERS[parser](row.get(column)) for column, parser in parsers.items()}


def _match(section, row, records):
    """The restored record that a May row became, or None."""
    key = section.key_of_record(section.parse(row))
    return next((record for record in records if section.key_of_row(record) == key), None)


def _fuel_details(row):
    lines = []
    if row.get('fuel_grade'):
        lines.append(f'Fuel grade: {row["fuel_grade"]}')
    if row.get('discount_amount'):
        lines.append(f'Discount: {_number(row["discount_amount"])}')
    if row.get('original_currency') and row.get('original_total_cost') is not None:
        rate = f' (rate {_number(row["exchange_rate"])})' if row.get('exchange_rate') else ''
        lines.append(f'Paid: {_number(row["original_total_cost"])} {row["original_currency"]}{rate}')
    return lines


def _charging_details(row):
    lines = []
    if row.get('end_date') and row['end_date'] != row.get('date'):
        lines.append(f'Ended on {row["end_date"]}')
    if row.get('is_partial'):
        lines.append('Partial charge')
    if row.get('is_missed'):
        lines.append('An earlier charge was not logged')
    return lines


class _Import:
    def __init__(self, may, user):
        self.may = may
        self.user = user
        self.counts = {}
        self.problems = []
        self.seen = Counter()

    def _count(self, what, added):
        counts = self.counts.setdefault(what, {'added': 0, 'present': 0})
        counts['added' if added else 'present'] += 1

    def _add(self, what, model, key_fields, values):
        """Add a record unless it is there. May can hold several alike, such as
        two equal allowances on one day, so here there must be as many."""
        key = (model, *(values[field] for field in key_fields))
        self.seen[key] += 1
        new = model.query.filter_by(user_id=self.user.id, **{
            field: values[field] for field in key_fields}).count() < self.seen[key]
        if new:
            db.session.add(model(user_id=self.user.id, **values))
            db.session.flush()
        self._count(what, new)

    def _add_details(self, what, record, lines):
        if lines:
            self._count(what, _add_text(record, lines))

    def run(self, may_user):
        existing = Vehicle.query.filter_by(owner_id=self.user.id).all()
        vehicle_ids = {}
        # A May backup also holds vehicles that others share with the account,
        # so all are looked for, but only the account's own are missed.
        for row in self.may.rows('vehicles'):
            vehicle = _vehicle_match(VEHICLE_SECTION.parse(row), existing)
            if vehicle is None:
                if row['owner_id'] != may_user['id']:
                    continue
                self.problems.append(f'Vehicle "{row["name"]}" is not here yet. '
                                     "Restore May's backup first, then run this again")
                continue
            vehicle_ids[row['id']] = vehicle.id
            self._vehicle(row, vehicle)
        for row in self.may.rows('trip_templates', user_id=may_user['id']):
            values = _parse(row, name='str', purpose='str', start_location='str', end_location='str',
                            description='str', notes='str')
            if row.get('vehicle_id') and row['vehicle_id'] not in vehicle_ids:
                self.problems.append(f'Trip template "{row["name"]}" belongs to a vehicle that is not here')
                continue
            values['vehicle_id'] = vehicle_ids.get(row.get('vehicle_id'))
            self._add('Trip templates', TripTemplate, ('name', 'purpose', 'vehicle_id'), values)

    def _vehicle(self, row, vehicle):
        self._garage(row, vehicle)
        for note in self.may.rows('notes', vehicle_id=row['id']):
            self._add('Notes', Note, ('vehicle_id', 'date', 'title', 'content'), {
                'vehicle_id': vehicle.id,
                **_parse(note, date='date', title='str', content='str', odometer='float')})
        for reading in self.may.rows('odometer_readings', vehicle_id=row['id']):
            self._add('Odometer readings (as notes)', Note, ('vehicle_id', 'date', 'title', 'odometer'), {
                'vehicle_id': vehicle.id, 'date': PARSERS['date'](reading['date']),
                'title': READING_TITLE, 'odometer': reading['reading'],
                'content': PARSERS['str'](reading.get('notes')) or READING_TITLE})
        for allowance in self.may.rows('mileage_allowances', vehicle_id=row['id']):
            self._add('Mileage allowances', MileageAllowance,
                      ('vehicle_id', 'date', 'description', 'distance', 'amount'), {
                          'vehicle_id': vehicle.id,
                          **_parse(allowance, date='date', description='str', distance='float',
                                   rate_per_unit='float', amount='float')})
        self._details('fuel_logs', 'Fill-up details', vehicle, row['id'], _fuel_details)
        self._details('charging_sessions', 'Charging details', vehicle, row['id'], _charging_details)
        self._details('tire_sets', 'Tread depths', vehicle, row['id'], self._tread_details)
        self._engine_hours(row, vehicle)

    def _garage(self, row, vehicle):
        lines = []
        for garage in self.may.rows('garages', id=row.get('garage_id')):
            lines.append(f'Garage: {garage["name"]}')
        if row.get('custodian'):
            lines.append(f'Custodian: {row["custodian"]}')
        self._add_details('Garages and custodians', vehicle, lines)

    def _details(self, table, what, vehicle, may_vehicle_id, describe):
        """Put what has no field here into the notes of the restored record."""
        section = SECTIONS[table]
        records = section.model.query.filter_by(vehicle_id=vehicle.id).all()
        for row in self.may.rows(table, vehicle_id=may_vehicle_id):
            lines = describe(row)
            if not lines:
                continue
            record = _match(section, row, records)
            if record is None:
                self.problems.append(f'{vehicle.name}: a record of {row.get("date") or row.get("name")} '
                                     f'is not here, so these were not added: {"; ".join(lines)}')
                continue
            self._add_details(what, record, lines)

    def _tread_details(self, row):
        lines = []
        for column, label in (('tread_warning_mm', 'Tread warning at'), ('tread_replace_mm', 'Replace at')):
            if row.get(column):
                lines.append(f'{label} {_number(row[column])} mm')
        for tire in self.may.rows('tires', tire_set_id=row['id']):
            for m in self.may.rows('tire_measurements', tire_id=tire['id']):
                where = f' ({m["position"]})' if m.get('position') else ''
                reading = f' at {_number(m["odometer"])}' if m.get('odometer') is not None else ''
                lines.append(f'{m["measured_date"]}: {tire["label"]}{where} {_number(m["depth_mm"])} mm{reading}')
        return lines

    def _engine_hours(self, row, vehicle):
        section = SECTIONS['maintenance_schedules']
        records = MaintenanceSchedule.query.filter_by(vehicle_id=vehicle.id).all()
        for schedule in self.may.rows('maintenance_schedules', vehicle_id=row['id']):
            if not schedule.get('interval_hours'):
                continue
            record = _match(section, schedule, records)
            if record is None:
                self.problems.append(f'{vehicle.name}: maintenance "{schedule["name"]}" is not here')
                continue
            missing = record.interval_hours is None
            if missing:
                record.interval_hours = schedule['interval_hours']
            self._count('Engine-hour intervals', missing)


def _choose_may_user(may, wanted, fallback):
    users = {_normalise(row['username']): row for row in may.rows('users')}
    if wanted:
        if _normalise(wanted) not in users:
            raise MayImportError(f'May has no user "{wanted}"')
        return users[_normalise(wanted)]
    if len(users) == 1:
        return next(iter(users.values()))
    if _normalise(fallback) in users:
        return users[_normalise(fallback)]
    raise MayImportError('May has several users. Name one with --may-user')


def import_may(path, user, may_username=None, dry_run=False):
    """``(counts, problems)``. With ``dry_run`` everything is undone at the end."""
    may = MayDatabase(path)
    try:
        run = _Import(may, user)
        run.run(_choose_may_user(may, may_username, user.username))
        if dry_run:
            db.session.rollback()
        else:
            db.session.commit()
        return run.counts, run.problems
    except Exception:
        db.session.rollback()
        raise
    finally:
        may.close()


@click.command('import-may')
@click.argument('path')
@click.option('--user', 'username', required=True, help='The account here that gets the data.')
@click.option('--may-user', help='The account in May, if it has several and the name differs.')
@click.option('--dry-run', is_flag=True, help='Show what would be added and change nothing.')
@with_appcontext
def import_may_command(path, username, may_user, dry_run):
    """Add what May's backup leaves out. PATH is May's data folder or its may.db.

    Restore May's ZIP backup in Settings first.
    """
    user = User.query.filter_by(username=username).first()
    if user is None:
        raise click.ClickException(f'There is no user "{username}" here')
    try:
        counts, problems = import_may(path, user, may_user, dry_run)
    except MayImportError as error:
        raise click.ClickException(str(error)) from None
    for what, count in counts.items():
        click.echo(f'{what}: {count["added"]} added, {count["present"]} already here')
    if not counts:
        click.echo('Nothing to add')
    for problem in problems:
        click.echo(f'! {problem}', err=True)
    if dry_run:
        click.echo('Dry run: nothing was changed')
    if problems:
        raise SystemExit(1)
