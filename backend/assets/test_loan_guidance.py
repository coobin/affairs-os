from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core import mail
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from .models import Asset, AssetCategory, AssetEvent, AssetRequest, EmailNotification, LoanExtensionRequest
from .tasks import send_daily_operational_notifications, send_email_notification


@override_settings(EMAIL_NOTIFICATIONS_ENABLED=True, EMAIL_HOST="smtp.test",
                   EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
                   FRONTEND_URL="https://assets.example.com/")
class LoanGuidanceTests(TestCase):
    def setUp(self):
        self.today = timezone.localdate()
        self.user = get_user_model().objects.create_user("employee", email="borrower@example.com", first_name="小李")
        self.admin = get_user_model().objects.create_superuser("manager", email="manager@example.com")
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.category = AssetCategory.objects.create(name="笔记本电脑", code="NB")
        self.free = Asset.objects.create(asset_tag="NB-02", category=self.category, name="第二台")
        self.held = Asset.objects.create(
            asset_tag="NB-01", category=self.category, model_name="测试设备 <A>", status="loaned",
            assigned_to=self.user, expected_return_at=self.today,
        )
        self.payload = dict(request_type="loan", requested_name=self.category.name, reason="办公",
                            needed_at=self.today, expected_return_at=self.today + timedelta(days=7))

    def submit(self, **kwargs):
        return self.client.post("/api/v1/requests/", {**self.payload, **kwargs}, format="json")

    def test_extra_requires_separate_reason_and_is_visible_to_approver(self):
        for value in [None, "   "]:
            r = self.submit(additional_reason=value)
            self.assertEqual(r.status_code, 400, r.data)
            self.assertIn("申请延期", str(r.data))
        self.assertFalse(EmailNotification.objects.exists())
        r = self.submit(additional_reason="  双机测试  ")
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data["additional_reason"], "双机测试")
        notice = EmailNotification.objects.get(event_type="request_pending")
        self.assertIn("【额外借用】小李", notice.subject)
        for text in ["双机测试", "NB-01", self.today.isoformat()]:
            self.assertIn(text, notice.body)
        self.client.force_authenticate(self.admin)
        counts = self.client.get("/api/v1/dashboard/").data["admin_tasks"]
        self.assertEqual((counts["pending_loans"], counts["pending_additional_loans"]), (0, 1))
        row = self.client.get("/api/v1/requests/").data[0]
        self.assertEqual(row["current_loans"][0]["asset_tag"], "NB-01")
        self.assertEqual(self.client.get("/api/v1/requests/?mine=1").data, [])
        result = self.client.post(f"/api/v1/requests/{r.data['id']}/fulfill/", {"asset_id": self.free.pk})
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(Asset.objects.filter(assigned_to=self.user, status="loaned").count(), 2)

    def test_duplicate_blocked_until_cancelled_and_database_guards_concurrent_writes(self):
        created = self.submit(additional_reason="双机测试")
        self.assertEqual(created.status_code, 201)
        self.assertIn("待分配", str(self.submit(additional_reason="双机测试").data))
        with self.assertRaises(IntegrityError), transaction.atomic():
            AssetRequest.objects.create(requester=self.user, **self.payload)
        self.assertEqual(EmailNotification.objects.filter(event_type="request_pending").count(), 1)
        self.client.post(f"/api/v1/requests/{created.data['id']}/cancel/")
        self.assertEqual(self.submit(additional_reason="测试").status_code, 201)

    def test_assignment_and_other_categories_do_not_trigger_extra_flow(self):
        other = AssetCategory.objects.create(name="显示器", code="MN")
        Asset.objects.create(asset_tag="MN-01", category=other)
        self.assertEqual(self.submit(requested_name=other.name).status_code, 201)
        self.held.status = "assigned"
        self.held.save()
        r = self.submit(additional_reason="不适用")
        self.assertEqual(r.status_code, 201)
        self.assertIsNone(r.data["additional_reason"])
        self.assertIn("【借用申请】", EmailNotification.objects.first().subject)
        self.client.force_authenticate(self.admin)
        counts = self.client.get("/api/v1/dashboard/").data["admin_tasks"]
        self.assertEqual((counts["pending_loans"], counts["pending_additional_loans"]), (2, 0))

    def test_recheck_legacy_request_before_fulfillment(self):
        old = AssetRequest.objects.create(requester=self.user, **self.payload)
        self.client.force_authenticate(self.admin)
        r = self.client.post(f"/api/v1/requests/{old.pk}/fulfill/", {"asset_id": self.free.pk})
        self.assertEqual(r.status_code, 400)
        self.free.refresh_from_db()
        self.assertEqual(self.free.status, "available")

    def test_extension_limit_cannot_be_bypassed(self):
        for _ in range(3):
            AssetEvent.objects.create(asset=self.held, action="extended", from_status="loaned", to_status="loaned")
        self.assertIn("三次延期上限", str(self.submit(additional_reason="再借").data))
        send_daily_operational_notifications()
        body = EmailNotification.objects.get(event_type="loan_due_today").body
        self.assertNotIn("?extend=", body)
        self.assertIn("无法在线延期", body)

    def test_reminder_links_and_pending_status_are_per_device_and_idempotent(self):
        r = self.client.post("/api/v1/loan-extensions/", {
            "asset": self.held.pk, "requested_return_at": self.today + timedelta(days=4), "reason": "继续测试",
        })
        self.assertEqual(r.status_code, 201, r.data)
        self.assertIn("【延期申请】小李", EmailNotification.objects.get(event_type="loan_extension_pending").subject)
        self.assertEqual(LoanExtensionRequest.objects.count(), 1)
        self.free.status, self.free.assigned_to, self.free.expected_return_at = "loaned", self.user, self.today
        self.free.save()
        tomorrow = Asset.objects.create(
            asset_tag="NB-03", category=self.category, status="loaned", assigned_to=self.user,
            expected_return_at=self.today + timedelta(days=1),
        )
        send_daily_operational_notifications()
        send_daily_operational_notifications()
        notice = EmailNotification.objects.get(event_type="loan_due_today")
        prefix = "https://assets.example.com/requests?extend="
        self.assertIn(f"查看延期进度 {prefix}{self.held.pk}", notice.body)
        self.assertIn(f"申请延期 {prefix}{self.free.pk}", notice.body)
        self.assertIn(f"申请延期 {prefix}{tomorrow.pk}", EmailNotification.objects.get(event_type="loan_due_tomorrow").body)
        self.assertNotIn("?extend=", EmailNotification.objects.get(event_type="loan_due_today_summary").body)
        send_email_notification(notice.pk)
        html = mail.outbox[0].alternatives[0].content
        self.assertIn(f'href="{prefix}{self.free.pk}"', html)
        self.assertIn("&lt;A&gt;", html)
        self.assertNotIn("<A>", html)
