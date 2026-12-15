from datetime import date, timedelta

from django.db.models import F
from django.utils import timezone

from .models import Contract


EXPIRY_REMINDER_DAYS = (45, 30, 15, 7)
OPEN_STATUSES = (Contract.Status.ACTIVE, Contract.Status.EXPIRED)
CLOSED_STATUSES = (Contract.Status.COMPLETED, Contract.Status.TERMINATED)


def supplements_ending_with_parent():
    """仅处理期限明确且不晚于母合同结束的协议，保留独立的后续期限。"""
    return Contract.objects.filter(
        status__in=OPEN_STATUSES,
        supplement_of__status__in=CLOSED_STATUSES,
        end_date__lte=F("supplement_of__end_date"),
    )


def close_supplements(parent):
    if parent.status not in CLOSED_STATUSES or not parent.end_date:
        return 0
    return supplements_ending_with_parent().filter(supplement_of=parent).update(
        status=parent.status, updated_at=timezone.now(),
    )


def contracts_for_expiry():
    # 历史数据可能只关闭了母合同，不能继续向这些补充协议发送提醒。
    return Contract.objects.filter(
        status__in=OPEN_STATUSES, end_date__isnull=False, renewal_contracts__isnull=True,
    ).exclude(pk__in=supplements_ending_with_parent())


def expiry_reminder_stage(end_date: date, today: date) -> str | None:
    """Return the one-day reminder stage for an expiring item, if applicable."""
    days_to_expiry = (end_date - today).days
    if days_to_expiry in EXPIRY_REMINDER_DAYS:
        return f"before-{days_to_expiry}"
    if days_to_expiry == 0:
        return "due-today"
    if days_to_expiry < 0:
        return f"overdue-{today:%Y-%m-%d}"
    return None


def expiry_reminder_dates(today: date):
    return [today + timedelta(days=days) for days in EXPIRY_REMINDER_DAYS]
