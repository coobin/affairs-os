from calendar import monthrange
from datetime import date

from django.utils import timezone
from rest_framework.exceptions import ValidationError

from .models import Asset, AssetEvent

MAX_LOAN_EXTENSIONS = 3


def one_month_after(value: date) -> date:
    year = value.year + value.month // 12
    month = value.month % 12 + 1
    return date(year, month, min(value.day, monthrange(year, month)[1]))


def current_loan_extension_count(asset: Asset) -> int:
    if asset.status != Asset.Status.LOANED:
        return 0
    count = 0
    # Events are newest first; stop at the start of the current loan.
    for event in asset.events.all():
        if (
            event.action == AssetEvent.Action.LOANED
            or event.from_status != Asset.Status.LOANED
            or event.to_status != Asset.Status.LOANED
        ):
            break
        if event.action == AssetEvent.Action.EXTENDED:
            count += 1
    return count


def validate_loan_period(start: date, due: date, field="expected_return_at"):
    if due > one_month_after(start):
        raise ValidationError({field: "单次借用时间不允许超过一个月"})


def validate_loan_extension(asset: Asset, due: date, field="expected_return_at"):
    if not asset.expected_return_at:
        raise ValidationError({field: "当前借用没有预计归还日期，请联系管理员。"})
    if due <= asset.expected_return_at or due < timezone.localdate():
        raise ValidationError({field: "新归还日期必须晚于当前预计归还日期，且不能早于今天。"})
    if due > one_month_after(asset.expected_return_at):
        raise ValidationError({field: "每次延期最多一个月，从当前预计归还日期起计算。"})
    if current_loan_extension_count(asset) >= MAX_LOAN_EXTENSIONS:
        raise ValidationError({field: "同一次借用最多延期三次，已达上限，请先归还资产。"})


def matching_loans(user, category_name):
    # 列表页批量预取，提交和分配时则直接读取当前持有状态。
    if hasattr(user, "active_loans"):
        return [asset for asset in user.active_loans if asset.category.name == category_name]
    return list(Asset.objects.filter(
        assigned_to=user, status=Asset.Status.LOANED, category__name=category_name,
    ).prefetch_related("events").order_by("asset_tag"))


def validate_additional_loan(loans, reason):
    if not loans:
        return
    if any(current_loan_extension_count(asset) >= MAX_LOAN_EXTENSIONS for asset in loans):
        raise ValidationError({"additional_reason": "同类设备已达到三次延期上限，请先归还或联系管理员。"})
    if not reason:
        raise ValidationError({"additional_reason": "已借用同类设备，继续使用请申请延期。另借一台须填写额外借用原因。"})
