"""Consumption and events on one time axis, for the timeline chart and the API.

The chart draws consumption as a line and places every repair, service and
other expense on it, so a change in consumption can be read against the work
done around that date.
"""
from app.models import (
    EXPENSE_CATEGORIES, Expense, FuelLog, MaintenanceEvent, fuel_type_label,
)

# The expense categories that get their own series; the rest are 'other'.
EVENT_KINDS = ('repairs', 'maintenance', 'other')


def consumption_points(vehicle, user):
    """Every full-tank fill-up with a usable consumption figure, oldest first."""
    points = []
    logs = vehicle.fuel_logs.filter_by(is_full_tank=True).order_by(FuelLog.date, FuelLog.odometer)
    for log in logs:
        value = log.get_consumption(user.consumption_unit, user.volume_unit)
        if value and log.date:
            points.append({
                'date': log.date.isoformat(),
                'value': round(value, 2),
                'odometer': log.odometer,
                'fuel_type': log.effective_fuel_type,
                'fuel_type_label': str(fuel_type_label(log.effective_fuel_type)),
            })
    return points


def history_events(vehicle):
    """Expenses plus the services recorded without one, oldest first.

    Completing a schedule can record both a MaintenanceEvent and an expense
    for the same job. They share name, date and reading, which is how the
    Maintenance History page pairs them too, so the job appears once.
    """
    labels = dict(EXPENSE_CATEGORIES)
    events = []
    seen = set()
    for expense in vehicle.expenses.order_by(Expense.date, Expense.id):
        seen.add((expense.description, expense.date, expense.odometer))
        events.append({
            'date': expense.date.isoformat(),
            'kind': expense.category if expense.category in EVENT_KINDS else 'other',
            'title': expense.description,
            'category': str(labels.get(expense.category, expense.category)),
            'cost': expense.cost,
            'odometer': expense.odometer,
            'vendor': expense.vendor,
            'notes': expense.notes,
        })
    for service in vehicle.maintenance_events.filter(MaintenanceEvent.performed_date.isnot(None)):
        if (service.name, service.performed_date, service.odometer) in seen:
            continue
        events.append({
            'date': service.performed_date.isoformat(),
            'kind': 'maintenance',
            'title': service.name,
            'category': str(labels['maintenance']),
            'cost': None,
            'odometer': service.odometer,
            'vendor': None,
            'notes': service.notes,
        })
    events.sort(key=lambda event: event['date'])
    return events


def vehicle_history(vehicle, user):
    """The combined chart's data for one vehicle, in the user's units."""
    return {
        'consumption': consumption_points(vehicle, user),
        'consumption_unit': vehicle.get_consumption_unit() or user.consumption_unit,
        'events': history_events(vehicle),
        'odometer_unit': vehicle.get_reading_unit(),
        'currency': user.currency,
    }
