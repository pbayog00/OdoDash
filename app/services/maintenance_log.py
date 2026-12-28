"""Recording that scheduled work was done, for the web pages and the API."""
from datetime import date

from app import db
from app.models import Expense, MaintenanceEvent, maintenance_group_for_type
from app.services.maintenance_reminders import sync_schedule


def record_completion(schedule, user_id):
    """Preserve a known last-performed snapshot without duplicating a repeated save."""
    if schedule.last_performed_date is None and schedule.last_performed_odometer is None:
        return
    db.session.flush()
    existing = schedule.events.filter_by(
        performed_date=schedule.last_performed_date,
        odometer=schedule.last_performed_odometer,
    ).first()
    if existing is None:
        db.session.add(MaintenanceEvent(
            vehicle_id=schedule.vehicle_id, user_id=user_id,
            schedule_id=schedule.id, name=schedule.name,
            maintenance_type=schedule.maintenance_type,
            performed_date=schedule.last_performed_date,
            odometer=schedule.last_performed_odometer,
            notes=schedule.description,
        ))


def complete_schedule(schedule, user_id, performed_date=None, odometer=None,
                      create_expense=False, cost=None, vendor=None):
    """Mark a schedule's work as done and start its next cycle. The caller commits.

    Without a reading, the vehicle's latest one is used. A zero-cost job still
    gets its expense when one is asked for, so it shows in the history (#271).
    """
    record_completion(schedule, user_id)
    schedule.last_performed_date = performed_date or date.today()
    schedule.last_performed_odometer = (
        schedule.vehicle.get_last_odometer() if odometer is None else odometer)
    schedule.calculate_next_due()
    record_completion(schedule, user_id)

    expense = None
    if create_expense:
        group = maintenance_group_for_type(schedule.maintenance_type)
        expense = Expense(
            vehicle_id=schedule.vehicle_id,
            user_id=user_id,
            date=schedule.last_performed_date,
            category='maintenance',
            maintenance_group=group,
            maintenance_part=schedule.name if group == 'parts' else None,
            description=schedule.name,
            cost=cost or 0,
            odometer=schedule.last_performed_odometer,
            vendor=vendor,
            notes=f'From maintenance schedule: {schedule.name}',
        )
        db.session.add(expense)

    sync_schedule(schedule)
    return expense
