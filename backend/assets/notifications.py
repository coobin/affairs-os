import hashlib
import logging
from collections.abc import Iterable

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction

from .loan_policy import matching_loans
from .models import (
    Asset,
    AssetEvent,
    AssetRequest,
    LoanExtensionRequest,
    Contract,
    EmailNotification,
    InventoryTransaction,
    PurchaseRequest,
    Vehicle,
    VehicleDispatch,
)
from .permissions import HIDDEN_SYSTEM_USERNAME, user_can_manage


logger = logging.getLogger(__name__)
User = get_user_model()


def notification_manager_users(*modules):
    users = (
        User.objects.filter(is_active=True)
        .exclude(email="")
        .exclude(username__iexact=HIDDEN_SYSTEM_USERNAME)
        .select_related("asset_manager_role")
    )
    return [
        user
        for user in users
        if any(user_can_manage(user, module) for module in modules)
    ]


def _display_name(user):
    return user.get_full_name() or user.username


def _dispatch_notification(notification_id):
    try:
        from .tasks import send_email_notification

        send_email_notification.delay(notification_id)
    except Exception:
        logger.exception("Unable to enqueue email notification %s", notification_id)


def queue_email_notification(*, event_key, event_type, recipients: Iterable, subject, body):
    if not settings.EMAIL_NOTIFICATIONS_ENABLED or not settings.EMAIL_HOST:
        return []

    created_notifications = []
    seen_emails = set()
    footer = f"\n\n查看行政资产管理系统：{settings.FRONTEND_URL.rstrip('/')}"
    for recipient in recipients:
        email = str(getattr(recipient, "email", "") or "").strip().lower()
        if not email or email in seen_emails:
            continue
        seen_emails.add(email)
        email_hash = hashlib.sha256(email.encode("utf-8")).hexdigest()[:16]
        delivery_key = f"{event_key}:{email_hash}"[:255]
        notification, created = EmailNotification.objects.get_or_create(
            event_key=delivery_key,
            defaults={
                "event_type": event_type,
                "recipient_user": recipient if getattr(recipient, "pk", None) else None,
                "recipient_email": email,
                "subject": f"{settings.EMAIL_SUBJECT_PREFIX}{subject}"[:255],
                "body": f"{body.rstrip()}{footer}",
            },
        )
        if created:
            created_notifications.append(notification)
            transaction.on_commit(
                lambda notification_id=notification.pk: _dispatch_notification(notification_id)
            )
    return created_notifications


def queue_user_inactive_reminder(user, *, event_key, subject=None, require_open_items=False):
    """员工账号停用（疑似离职）时提醒管理员办理交接；未办结时可每日重复提醒。"""
    from .permissions import HIDDEN_SYSTEM_USERNAME

    if user.username and user.username.casefold() == HIDDEN_SYSTEM_USERNAME.casefold():
        return False

    display_name = _display_name(user)
    profile = getattr(user, "employee_profile", None)
    identity_parts = []
    if profile and profile.employee_no:
        identity_parts.append(f"工号：{profile.employee_no}")
    if profile and profile.department:
        identity_parts.append(f"部门：{profile.department.name}")
    identity = f"{display_name}（{' · '.join(identity_parts)}）" if identity_parts else display_name

    assets = Asset.objects.filter(assigned_to=user)
    held_assets = list(
        assets.exclude(status__in=[Asset.Status.AVAILABLE, Asset.Status.DISPOSED])
        .order_by("asset_tag")
    )
    contract_count = Contract.objects.filter(owner=user).count()
    vehicle_count = Vehicle.objects.filter(custodian=user).count()
    if require_open_items and not (held_assets or contract_count or vehicle_count):
        return False

    if held_assets:
        asset_lines = "\n".join(
            f"- {asset.asset_tag} · {asset.name}（{asset.get_status_display()}"
            + (f"，应还 {asset.expected_return_at:%Y-%m-%d}" if asset.expected_return_at else "")
            + "）"
            for asset in held_assets
        )
    else:
        asset_lines = "名下没有未归还的资产。"

    queue_email_notification(
        event_key=event_key,
        event_type="user_deactivated",
        recipients=notification_manager_users("assets", "inventory", "contracts", "vehicles"),
        subject=subject or f"员工离职提醒：{display_name}",
        body=(
            f"{identity} 的账号已停用，系统检测到该员工可能已离职，请及时办理交接。\n\n"
            f"名下资产共 {assets.count()} 件，其中未归还/未处理 {len(held_assets)} 件：\n"
            f"{asset_lines}\n\n"
            f"名下合同 {contract_count} 份，名下车辆 {vehicle_count} 辆。\n\n"
            "请检查以上事项，并在系统中完成资产归还、转交或负责人变更。"
        ),
    )
    return True


def notify_request_submitted(asset_request: AssetRequest):
    requester_name = _display_name(asset_request.requester)
    request_label = asset_request.get_request_type_display()
    is_loan = asset_request.request_type == AssetRequest.RequestType.LOAN
    subject = f"待处理{request_label}申请：{asset_request.requested_name}"
    warning = ""
    if is_loan:
        subject = f"【借用申请】{requester_name}申请借用{asset_request.requested_name}"
        if asset_request.additional_reason:
            subject = f"【额外借用】{requester_name}申请再借用一台{asset_request.requested_name}"
            loans = matching_loans(asset_request.requester, asset_request.requested_name)
            warning = f"申请人当前已借用同类设备 {len(loans)} 件\n" + "".join(
                f"- {a.asset_tag} · {a.name}，预计归还 {a.expected_return_at or '未设置'}\n" for a in loans
            ) + f"额外借用原因：{asset_request.additional_reason}\n\n"
    return_date = (
        f"\n预计归还：{asset_request.expected_return_at:%Y-%m-%d}"
        if asset_request.expected_return_at
        else ""
    )
    needed_date = (
        f"\n{request_label}时间：{asset_request.needed_at:%Y-%m-%d}"
        if asset_request.needed_at
        else ""
    )
    quantity = (
        f"\n申请数量：{asset_request.requested_quantity} {asset_request.inventory_item.unit}"
        if asset_request.requested_item_type == AssetRequest.ItemType.INVENTORY and asset_request.inventory_item
        else ""
    )
    item_label = "库存物品" if asset_request.requested_item_type == AssetRequest.ItemType.INVENTORY else "资产类型"
    queue_email_notification(
        event_key=f"asset-request:{asset_request.pk}:submitted:managers",
        event_type="request_pending",
        recipients=notification_manager_users("assets", "inventory"),
        subject=subject,
        body=(
            f"{requester_name} 提交了一条设备{request_label}申请。\n\n{warning}"
            f"{item_label}：{asset_request.requested_name}{quantity}{needed_date}{return_date}\n"
            f"用途说明：{asset_request.reason or '未填写'}\n"
            "请进入“借用”查看并处理申请。"
        ),
    )


def notify_request_processed(asset_request: AssetRequest):
    # 领用不发送确认邮件；借用办结后通知申请人，驳回等其他处理结果不发送。
    if (
        asset_request.status != AssetRequest.Status.FULFILLED
        or asset_request.request_type != AssetRequest.RequestType.LOAN
        or not asset_request.assigned_asset
    ):
        return []

    requester = asset_request.requester
    if not requester or not requester.email:
        return []

    return _queue_loan_completed_notification(
        event_key=f"asset-request:{asset_request.pk}:fulfilled:borrower",
        recipient=requester,
        asset=asset_request.assigned_asset,
        handled_by=asset_request.handled_by,
        needed_at=asset_request.needed_at,
        reason=asset_request.reason,
        intro="你的借用申请已处理完成，以下设备已分配给你。",
    )


def _queue_loan_completed_notification(
    *,
    event_key,
    recipient,
    asset,
    handled_by,
    needed_at=None,
    reason="",
    intro="你的借用已办理完成。",
):
    if not recipient or not recipient.email or not asset:
        return []
    needed_date = needed_at.strftime("%Y-%m-%d") if needed_at else "未设置"
    return_date = (
        asset.expected_return_at.strftime("%Y-%m-%d")
        if asset.expected_return_at
        else "未设置"
    )
    handler_name = _display_name(handled_by) if handled_by else "未记录"
    return queue_email_notification(
        event_key=event_key,
        event_type="loan_fulfilled",
        recipients=[recipient],
        subject=f"借用已办理：{asset.asset_tag} · {asset.name}",
        body=(
            f"{_display_name(recipient)}，{intro}\n\n"
            f"设备：{asset.asset_tag} · {asset.name}\n"
            f"用途说明：{reason or '未填写'}\n"
            f"借用日期：{needed_date}\n"
            f"预计归还：{return_date}\n"
            f"处理人：{handler_name}\n"
            "\n"
            "请妥善保管设备，并在预计归还日期前归还。如需延期，请在“借用服务台”提交申请。"
        ),
    )


def notify_request_cancelled(asset_request: AssetRequest):
    queue_email_notification(
        event_key=f"asset-request:{asset_request.pk}:cancelled:managers",
        event_type="request_cancelled",
        recipients=notification_manager_users("assets", "inventory"),
        subject=f"申请已取消：{asset_request.requested_name}",
        body=(
            f"{_display_name(asset_request.requester)} 已取消设备"
            f"{asset_request.get_request_type_display()}申请。\n\n"
            f"设备类型：{asset_request.requested_name}"
        ),
    )


def notify_loan_extension_submitted(extension: LoanExtensionRequest):
    queue_email_notification(
        event_key=f"loan-extension:{extension.pk}:submitted:managers",
        event_type="loan_extension_pending",
        recipients=notification_manager_users("assets"),
        subject=(
            f"【延期申请】{_display_name(extension.requester)}申请将"
            f"{extension.asset.category.name}延期至{extension.requested_return_at:%Y-%m-%d}"
        ),
        body=(
            f"{_display_name(extension.requester)} 申请延长设备借用。\n\n"
            f"设备：{extension.asset.asset_tag} · {extension.asset.name}\n"
            f"当前预计归还：{extension.original_return_at:%Y-%m-%d}\n"
            f"申请延期至：{extension.requested_return_at:%Y-%m-%d}\n"
            f"原因：{extension.reason}\n"
            "请进入“借用服务台”审核。审核通过前，原归还日期继续有效。"
        ),
    )


def notify_loan_extension_rejected(extension: LoanExtensionRequest):
    current_return = (
        extension.asset.expected_return_at.isoformat() if extension.asset.expected_return_at else "未设置"
    )
    queue_email_notification(
        event_key=f"loan-extension:{extension.pk}:rejected:borrower",
        event_type="loan_extension_rejected",
        recipients=[extension.requester],
        subject=f"借用延期未通过：{extension.asset.asset_tag} · {extension.asset.name}",
        body=(
            f"{_display_name(extension.requester)}，你的借用延期申请未通过。\n\n"
            f"设备：{extension.asset.asset_tag} · {extension.asset.name}\n"
            f"申请延期至：{extension.requested_return_at:%Y-%m-%d}\n"
            f"审核说明：{extension.manager_notes or '未填写'}\n"
            f"当前预计归还：{current_return}"
        ),
    )


def notify_asset_action(event: AssetEvent):
    # 资产领用不向普通用户发送邮件；借用、归还和延期向相关用户发送确认邮件。
    if event.action == AssetEvent.Action.LOANED:
        borrower = event.to_user
        if borrower and borrower.email:
            return _queue_loan_completed_notification(
                event_key=f"asset-loaned:{event.pk}",
                recipient=borrower,
                asset=event.asset,
                handled_by=event.actor,
                needed_at=event.happened_at.date(),
                reason=event.notes,
                intro="你的借用已处理完成，以下设备已交由你使用。",
            )
    if event.action == AssetEvent.Action.RETURNED:
        previous_user = event.from_user
        if previous_user and previous_user.email:
            asset = event.asset
            return queue_email_notification(
                event_key=f"asset-returned:{event.pk}",
                event_type="asset_returned",
                recipients=[previous_user],
                subject=f"资产归还通知：{asset.asset_tag} · {asset.name}",
                body=(
                    f"{_display_name(previous_user)}，你之前使用的资产已办理归还。\n\n"
                    f"资产：{asset.asset_tag} · {asset.name}\n"
                    f"归还时间：{event.happened_at:%Y-%m-%d %H:%M}\n"
                    f"经办人：{_display_name(event.actor)}\n"
                    f"当前状态：{asset.get_status_display()}\n\n"
                    "如有疑问，请联系资产管理员。"
                ),
            )
    if event.action == AssetEvent.Action.EXTENDED:
        asset = event.asset
        borrower = asset.assigned_to
        if borrower and borrower.email:
            metadata = event.metadata or {}
            from_date = metadata.get("from_return_at") or "未设置"
            to_date = metadata.get("to_return_at")
            if not to_date and asset.expected_return_at:
                to_date = asset.expected_return_at.isoformat()
            return queue_email_notification(
                event_key=f"loan-extended:{event.pk}",
                event_type="loan_extended",
                recipients=[borrower],
                subject=f"借用延期提醒：{asset.asset_tag} · {asset.name}",
                body=(
                    f"{borrower.get_full_name() or borrower.username}，你借用的资产已办理延期。\n\n"
                    f"资产：{asset.asset_tag} · {asset.name}\n"
                    f"原预计归还：{from_date}\n"
                    f"新的预计归还：{to_date or '未设置'}"
                ),
            )
    return []


def notify_inventory_transaction(inventory_transaction: InventoryTransaction):
    # 库存领用和其他库存事务不向普通用户发送邮件。
    return []


def notify_vehicle_dispatch_submitted(dispatch: VehicleDispatch):
    queue_email_notification(
        event_key=f"vehicle-dispatch:{dispatch.pk}:submitted:managers",
        event_type="vehicle_dispatch_pending",
        recipients=notification_manager_users("vehicles"),
        subject=f"待处理用车申请：{dispatch.destination}",
        body=(
            f"{_display_name(dispatch.requester)} 提交了一条用车申请。\n\n"
            f"目的地：{dispatch.destination}\n"
            f"计划时间：{dispatch.planned_departure_at:%Y-%m-%d %H:%M} 至 {dispatch.planned_return_at:%Y-%m-%d %H:%M}\n"
            f"乘车人数：{dispatch.passenger_count}\n用车事由：{dispatch.purpose}\n"
            "请进入“车辆”处理审批和派车。"
        ),
    )


def notify_purchase_request_submitted(purchase_request: PurchaseRequest):
    queue_email_notification(
        event_key=f"purchase-request:{purchase_request.pk}:submitted:managers",
        event_type="purchase_request_pending",
        recipients=notification_manager_users("procurement"),
        subject=f"待审批采购申请：{purchase_request.request_no}",
        body=(
            f"{_display_name(purchase_request.requester)} 提交了一条采购申请。\n\n"
            f"采购用途：{purchase_request.reason}\n预计金额：¥{purchase_request.estimated_amount:.2f}\n"
            f"期望到货：{purchase_request.needed_on or '未指定'}\n"
            "请进入“采购”完成审批。"
        ),
    )
