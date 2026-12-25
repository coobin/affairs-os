import logging
from collections import defaultdict
from datetime import timedelta

from celery import shared_task
from django.contrib.auth import get_user_model
from django.conf import settings
from django.core.cache import cache
from django.core.mail import send_mail
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.html import escape, format_html, format_html_join

from .loan_policy import MAX_LOAN_EXTENSIONS, current_loan_extension_count, one_month_after
from .models import Asset, AssetImage, Contract, EmailNotification, LoanExtensionRequest, PendingAssetImageDelete, Vehicle
from .nextcloud import NextcloudStorageError, storage as nextcloud_storage
from .permissions import HIDDEN_SYSTEM_USERNAME, is_hidden_superuser
from .contract_reminders import contracts_for_expiry, expiry_reminder_stage


User = get_user_model()


logger = logging.getLogger(__name__)


@shared_task(ignore_result=True)
def mark_background_activity():
    cache.set("affairs-os:worker-active", True, timeout=180)


@shared_task
def cleanup_asset_images():
    # 先认领单个任务再访问存储，避免长时间持有数据库锁。中断后可重试，远端 404 视为成功。
    now = timezone.now()
    pending = PendingAssetImageDelete.objects.filter(retry_at__lte=now)
    for item in pending.order_by("retry_at")[:50]:
        if not pending.filter(pk=item.pk).update(retry_at=now + timedelta(minutes=15)):
            continue
        if not AssetImage.objects.filter(remote_path=item.remote_path).exists():
            try:
                nextcloud_storage.delete(item.remote_path)
            except NextcloudStorageError:
                logger.warning("资产图片清理失败，稍后重试，任务 %s", item.pk)
                continue
        item.delete()


def loan_reminder_html(body):
    # 仅将系统生成的本站延期链接渲染为按钮，资产名称等内容一律转义。
    prefix = f"{settings.FRONTEND_URL.rstrip('/')}/requests?extend="
    def render(line):
        label, _, url = line.partition(" ")
        if label in {"申请延期", "查看延期进度"} and url.startswith(prefix) and url[len(prefix):].isdecimal():
            return format_html(
                '<a href="{}" style="display:inline-block;padding:9px 16px;background:#195fa4;'
                'color:white;border-radius:6px;text-decoration:none">{}</a>', url, label,
            )
        return escape(line)
    return format_html_join("", "{}<br>", ((render(line),) for line in body.splitlines()))


def loan_reminder_line(asset, today, pending_ids):
    line = f"- {asset.asset_tag} · {asset.name}，应于 {asset.expected_return_at:%Y-%m-%d} 归还"
    if asset.pk in pending_ids:
        label = "查看延期进度"
    elif current_loan_extension_count(asset) >= MAX_LOAN_EXTENSIONS or one_month_after(asset.expected_return_at) < today:
        return f"{line}\n已无法在线延期，请归还或联系管理员。"
    else:
        label = "申请延期"
    return f"{line}\n{label} {settings.FRONTEND_URL.rstrip('/')}/requests?extend={asset.pk}"


@shared_task(bind=True, max_retries=4)
def send_email_notification(self, notification_id):
    stale_before = timezone.now() - timedelta(minutes=15)
    with transaction.atomic():
        notification = EmailNotification.objects.select_for_update().get(pk=notification_id)
        if notification.status == EmailNotification.Status.SENT:
            return "already-sent"
        if (
            notification.status == EmailNotification.Status.PROCESSING
            and notification.updated_at >= stale_before
        ):
            return "already-processing"
        notification.status = EmailNotification.Status.PROCESSING
        notification.attempts += 1
        notification.last_error = ""
        notification.save(update_fields=["status", "attempts", "last_error", "updated_at"])

    try:
        send_mail(
            notification.subject,
            notification.body,
            settings.DEFAULT_FROM_EMAIL,
            [notification.recipient_email],
            fail_silently=False,
            html_message=loan_reminder_html(notification.body) if notification.event_type in {
                "loan_due_tomorrow", "loan_due_today", "loan_overdue",
            } else None,
        )
    except Exception as exc:
        EmailNotification.objects.filter(pk=notification_id).update(
            status=EmailNotification.Status.FAILED,
            last_error=str(exc)[:2000],
            updated_at=timezone.now(),
        )
        logger.exception("Email notification %s failed", notification_id)
        raise self.retry(exc=exc, countdown=min(60 * (2 ** self.request.retries), 900))

    EmailNotification.objects.filter(pk=notification_id).update(
        status=EmailNotification.Status.SENT,
        sent_at=timezone.now(),
        last_error="",
        updated_at=timezone.now(),
    )
    return "sent"


@shared_task
def retry_pending_email_notifications():
    stale_before = timezone.now() - timedelta(minutes=15)
    notification_ids = list(
        EmailNotification.objects.filter(attempts__lt=5)
        .filter(
            Q(status__in=[EmailNotification.Status.PENDING, EmailNotification.Status.FAILED])
            | Q(status=EmailNotification.Status.PROCESSING, updated_at__lt=stale_before)
        )
        .order_by("created_at")
        .values_list("id", flat=True)[:100]
    )
    for notification_id in notification_ids:
        send_email_notification.delay(notification_id)
    return len(notification_ids)


@shared_task
def sync_ldap_directory():
    """按配置把 xrxs2ldap 写入的 LDAP 目录同步到本地人员和部门。"""
    if not settings.LDAP_SYNC_ENABLED:
        return {"status": "disabled"}

    from .ldap_directory import LdapDirectorySyncService

    result = LdapDirectorySyncService().sync()
    logger.info("LDAP directory sync finished: %s", result.as_dict())
    return result.as_dict()


@shared_task
def send_daily_operational_notifications():
    today = timezone.localdate()
    contracts_for_expiry().filter(
        status=Contract.Status.ACTIVE,
        end_date__lt=today,
    ).update(status=Contract.Status.EXPIRED, updated_at=timezone.now())
    if not settings.EMAIL_NOTIFICATIONS_ENABLED or not settings.EMAIL_HOST:
        return {"overdue": 0, "low_stock": 0, "vehicle_due": 0, "contract_due": 0, "user_inactive": 0}

    from .notifications import notification_manager_users, queue_email_notification, queue_user_inactive_reminder

    inactive_users = User.objects.filter(is_active=False).exclude(
        username__iexact=HIDDEN_SYSTEM_USERNAME,
    )
    user_inactive_count = 0
    for user in inactive_users:
        display_name = user.get_full_name() or user.username
        if queue_user_inactive_reminder(
            user,
            event_key=f"daily-user-inactive:{today}:{user.pk}",
            subject=f"离职交接提醒：{display_name}（未完成）",
            require_open_items=True,
        ):
            user_inactive_count += 1

    tomorrow = today + timedelta(days=1)
    due_assets = list(
        Asset.objects.filter(
            status=Asset.Status.LOANED, expected_return_at__lte=tomorrow, assigned_to__isnull=False,
        ).select_related("assigned_to", "category").prefetch_related("events")
    )
    pending_ids = set(LoanExtensionRequest.objects.filter(
        status=LoanExtensionRequest.Status.PENDING, asset_id__in=[a.pk for a in due_assets],
    ).values_list("asset_id", flat=True))
    groups = defaultdict(list)
    for asset in due_assets:
        stage = "overdue" if asset.expected_return_at < today else (
            "due_today" if asset.expected_return_at == today else "due_tomorrow"
        )
        groups[stage, asset.assigned_to].append(asset)
    due_today_assets = [a for a in due_assets if a.expected_return_at == today]
    overdue_assets = [a for a in due_assets if a.expected_return_at < today]
    for (stage, user), assets in groups.items():
        timing = {"due_today": "今天到期", "due_tomorrow": "明天到期", "overdue": "已经超期"}[stage]
        lines = "\n\n".join(loan_reminder_line(a, today, pending_ids) for a in assets)
        queue_email_notification(
            event_key=f"daily-{stage.replace('_', '-')}:{today}:user:{user.pk}",
            event_type=f"loan_{stage}",
            recipients=[user],
            subject=f"你有 {len(assets)} 件借用资产{timing}",
            body=(
                f"{user.get_full_name() or user.username}，以下借用资产{timing}：\n\n{lines}\n\n"
                "继续使用原设备无需重新借用。延期获批前，原归还日期仍然有效。"
                "如已超期，请尽快归还或联系管理员。"
            ),
        )

    if due_today_assets:
        manager_lines = "\n".join(
            f"- {asset.asset_tag} · {asset.name} · "
            f"{asset.assigned_to.get_full_name() or asset.assigned_to.username} · "
            f"应还 {asset.expected_return_at:%Y-%m-%d}"
            for asset in due_today_assets
        )
        queue_email_notification(
            event_key=f"daily-due-today:{today}:managers",
            event_type="loan_due_today_summary",
            recipients=notification_manager_users("assets", "inventory"),
            subject=f"借用到期提醒：今天共 {len(due_today_assets)} 件到期",
            body=f"当前有以下借用资产今天到期：\n\n{manager_lines}\n\n请提醒相关责任人按时归还或办理续借。",
        )

    if overdue_assets:
        manager_lines = "\n".join(
            f"- {asset.asset_tag} · {asset.name} · "
            f"{asset.assigned_to.get_full_name() or asset.assigned_to.username} · "
            f"应还 {asset.expected_return_at:%Y-%m-%d}"
            for asset in overdue_assets
        )
        queue_email_notification(
            event_key=f"daily-overdue:{today}:managers",
            event_type="loan_overdue_summary",
            recipients=notification_manager_users("assets", "inventory"),
            subject=f"借用超期提醒：共 {len(overdue_assets)} 件",
            body=f"当前有以下借用资产超期：\n\n{manager_lines}\n\n请联系相关责任人处理。",
        )

    vehicle_due = []
    for vehicle in Vehicle.objects.filter(
        Q(insurance_expires_at__isnull=False) | Q(inspection_expires_at__isnull=False)
    ).exclude(status=Vehicle.Status.RETIRED).select_related("custodian"):
        reminder_groups = defaultdict(list)
        for label, expires_at in (
            ("保险到期", vehicle.insurance_expires_at),
            ("年检到期", vehicle.inspection_expires_at),
        ):
            if not expires_at:
                continue
            reminder_stage = expiry_reminder_stage(expires_at, today)
            if reminder_stage:
                reminder_groups[reminder_stage].append((label, expires_at))
        if not reminder_groups:
            continue
        vehicle_due.append(vehicle)
        recipients = notification_manager_users("vehicles")
        if vehicle.custodian:
            recipients = [*recipients, vehicle.custodian]
        for reminder_stage, due_parts in reminder_groups.items():
            expiry_signature = "|".join(
                f"{label}:{expires_at:%Y-%m-%d}" for label, expires_at in due_parts
            )
            queue_email_notification(
                event_key=f"vehicle-due:{vehicle.pk}:{reminder_stage}:{expiry_signature}",
                event_type="vehicle_document_due",
                recipients=recipients,
                subject=f"车辆证照到期提醒：{vehicle.plate_number}",
                body=(
                    f"{vehicle.plate_number} · {vehicle.name}\n\n"
                    + "\n".join(f"{label}：{expires_at:%Y-%m-%d}" for label, expires_at in due_parts)
                    + "\n\n请及时办理续保或年检。"
                ),
            )

    contract_due = []
    for contract in contracts_for_expiry().select_related("owner", "supplier"):
        reminder_stage = expiry_reminder_stage(contract.end_date, today)
        if not reminder_stage:
            continue
        contract_due.append(contract)
        recipients = [
            user
            for user in notification_manager_users("contracts")
            if is_hidden_superuser(user)
        ]
        if contract.owner:
            recipients = [*recipients, contract.owner]
        queue_email_notification(
            event_key=(
                f"contract-due:{contract.pk}:{contract.end_date:%Y-%m-%d}:"
                f"{reminder_stage}"
            ),
            event_type="contract_expiry",
            recipients=recipients,
            subject=f"合同到期提醒：{contract.name}",
            body=(
                f"合同编号：{contract.contract_no}\n合同名称：{contract.name}\n"
                f"供应商：{contract.supplier.name if contract.supplier else '未设置'}\n"
                f"到期日期：{contract.end_date:%Y-%m-%d}\n\n请确认续签、结束或终止处理。"
            ),
        )

    return {
        "overdue": len(overdue_assets),
        "low_stock": 0,
        "vehicle_due": len(vehicle_due),
        "contract_due": len(contract_due),
        "user_inactive": user_inactive_count,
    }
