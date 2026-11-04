from datetime import date, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from .loan_policy import current_loan_extension_count, one_month_after
from .models import Asset, AssetCategory, AssetEvent, AssetRequest, LoanExtensionRequest
from .services import perform_asset_action

User = get_user_model()


class CalendarMonthTests(SimpleTestCase):
    def test_month_end_leap_year_and_year_rollover(self):
        cases = [
            (date(2026, 1, 31), date(2026, 2, 28)),
            (date(2028, 1, 31), date(2028, 2, 29)),
            (date(2026, 3, 31), date(2026, 4, 30)),
            (date(2026, 12, 31), date(2027, 1, 31)),
            (date(2026, 10, 15), date(2026, 11, 15)),
        ]
        for start, expected in cases:
            with self.subTest(start=start):
                self.assertEqual(one_month_after(start), expected)


class LoanPolicyTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("loan-admin", password="pass")
        self.employee = User.objects.create_user("borrower", password="pass")
        self.category = AssetCategory.objects.create(name="笔记本电脑", code="LT")
        self.asset = Asset.objects.create(
            asset_tag="IT-POLICY-001", category=self.category, name="测试电脑",
        )
        self.client = APIClient()
        self.today = timezone.localdate()

    def action(self, action, **kwargs):
        self.client.force_authenticate(self.admin)
        return self.client.post(
            f"/api/v1/assets/{self.asset.pk}/actions/",
            {"action": action, **kwargs}, format="json",
        )

    def loan(self, due=None):
        response = self.action(
            "loan", target_user_id=self.employee.pk,
            expected_return_at=due or self.today + timedelta(days=3), notes="临时使用",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.asset.refresh_from_db()
        return response

    def request_extension(self, due=None):
        self.asset.refresh_from_db()
        self.client.force_authenticate(self.employee)
        return self.client.post(
            "/api/v1/loan-extensions/",
            {
                "asset": self.asset.pk,
                "requested_return_at": due or self.asset.expected_return_at + timedelta(days=1),
                "reason": "继续使用",
            }, format="json",
        )

    def test_direct_loan_accepts_one_month_and_rejects_one_day_more(self):
        limit = one_month_after(self.today)
        rejected = self.action(
            "loan", target_user_id=self.employee.pk,
            expected_return_at=limit + timedelta(days=1), notes="使用",
        )
        self.assertEqual(rejected.status_code, 400)
        self.assertIn("单次借用时间不允许超过一个月", str(rejected.data))
        self.asset.refresh_from_db()
        self.assertEqual(self.asset.status, Asset.Status.AVAILABLE)
        self.assertFalse(self.asset.events.exists())
        self.loan(limit)

    def test_request_limit_uses_requested_start_date(self):
        start = self.today + timedelta(days=10)
        limit = one_month_after(start)
        self.client.force_authenticate(self.employee)
        payload = {
            "request_type": "loan", "requested_name": self.category.name,
            "needed_at": start, "expected_return_at": limit + timedelta(days=1),
            "reason": "出差",
        }
        rejected = self.client.post("/api/v1/requests/", payload, format="json")
        self.assertEqual(rejected.status_code, 400)
        self.assertIn("单次借用时间不允许超过一个月", str(rejected.data))
        created = self.client.post(
            "/api/v1/requests/", {**payload, "expected_return_at": limit}, format="json",
        )
        self.assertEqual(created.status_code, 201, created.data)

    def test_fulfillment_rechecks_legacy_overlong_request(self):
        request = AssetRequest.objects.create(
            requester=self.employee, request_type="loan", requested_name=self.category.name,
            needed_at=self.today, expected_return_at=one_month_after(self.today) + timedelta(days=1),
            reason="旧申请",
        )
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            f"/api/v1/requests/{request.pk}/fulfill/",
            {"asset_id": self.asset.pk}, format="json",
        )
        self.assertEqual(response.status_code, 400)
        request.refresh_from_db()
        self.assertEqual(request.status, AssetRequest.Status.PENDING)

    def test_extension_must_increase_due_and_stay_within_one_month(self):
        self.loan()
        original = self.asset.expected_return_at
        for due in [original - timedelta(days=1), original, one_month_after(original) + timedelta(days=1)]:
            with self.subTest(due=due):
                response = self.action("extend", expected_return_at=due)
                self.assertEqual(response.status_code, 400)
        self.asset.refresh_from_db()
        self.assertEqual(self.asset.expected_return_at, original)
        response = self.action("extend", expected_return_at=one_month_after(original))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["asset"]["loan_extension_count"], 1)

    def test_fourth_extension_is_blocked_and_reborrowing_resets_count(self):
        self.loan()
        for count in range(1, 4):
            self.asset.refresh_from_db()
            response = self.action("extend", expected_return_at=one_month_after(self.asset.expected_return_at))
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data["asset"]["loan_extension_count"], count)
        self.asset.refresh_from_db()
        original = self.asset.expected_return_at
        blocked = self.action("extend", expected_return_at=original + timedelta(days=1))
        self.assertEqual(blocked.status_code, 400)
        self.assertIn("最多延期三次", str(blocked.data))
        blocked_request = self.request_extension()
        self.assertEqual(blocked_request.status_code, 400)
        self.assertIn("最多延期三次", str(blocked_request.data))
        self.assertEqual(self.action("return").status_code, 200)
        self.loan()
        self.assertEqual(current_loan_extension_count(self.asset), 0)
        extended = self.action("extend", expected_return_at=self.asset.expected_return_at + timedelta(days=1))
        self.assertEqual(extended.status_code, 200)
        self.assertEqual(extended.data["asset"]["loan_extension_count"], 1)
        self.assertEqual(self.asset.events.filter(action=AssetEvent.Action.EXTENDED).count(), 4)

    def test_mixed_approval_and_direct_extensions_share_the_limit(self):
        self.loan()
        for count in range(1, 4):
            if count == 2:
                self.asset.refresh_from_db()
                result = self.action("extend", expected_return_at=self.asset.expected_return_at + timedelta(days=1))
            else:
                created = self.request_extension()
                self.assertEqual(created.status_code, 201, created.data)
                self.client.force_authenticate(self.admin)
                result = self.client.post(f"/api/v1/loan-extensions/{created.data['id']}/approve/")
            self.assertEqual(result.status_code, 200, result.data)
        self.client.force_authenticate(self.employee)
        loans = self.client.get("/api/v1/requests/my-loaned-assets/")
        self.assertEqual(loans.data[0]["loan_extension_count"], 3)
        self.assertEqual(self.request_extension().status_code, 400)

    def test_employee_extension_rejects_overlong_dates(self):
        self.loan()
        limit = one_month_after(self.asset.expected_return_at)
        rejected = self.request_extension(limit + timedelta(days=1))
        self.assertEqual(rejected.status_code, 400)
        self.assertIn("每次延期最多一个月", str(rejected.data))
        self.assertFalse(LoanExtensionRequest.objects.exists())
        self.assertEqual(self.request_extension(limit).status_code, 201)

    def test_approval_rechecks_old_requests_and_extension_limit(self):
        self.loan()
        for _ in range(3):
            self.asset.refresh_from_db()
            self.assertEqual(self.action("extend", expected_return_at=self.asset.expected_return_at + timedelta(days=1)).status_code, 200)
        self.asset.refresh_from_db()
        original = self.asset.expected_return_at
        extension = LoanExtensionRequest.objects.create(
            asset=self.asset, requester=self.employee, original_return_at=original,
            requested_return_at=one_month_after(original) + timedelta(days=1), reason="旧申请",
        )
        self.client.force_authenticate(self.admin)
        endpoint = f"/api/v1/loan-extensions/{extension.pk}/approve/"
        self.assertEqual(self.client.post(endpoint).status_code, 400)
        extension.requested_return_at = original + timedelta(days=1)
        extension.save()
        response = self.client.post(endpoint)
        self.assertEqual(response.status_code, 400)
        self.assertIn("最多延期三次", str(response.data))
        extension.refresh_from_db()
        self.assertEqual(extension.status, LoanExtensionRequest.Status.PENDING)
        self.asset.refresh_from_db()
        self.assertEqual(self.asset.expected_return_at, original)

    def test_rejected_and_cancelled_requests_do_not_consume_extensions(self):
        self.loan()
        for action in ["cancel", "reject"]:
            created = self.request_extension()
            self.assertEqual(created.status_code, 201)
            if action == "reject":
                self.client.force_authenticate(self.admin)
            self.assertEqual(self.client.post(f"/api/v1/loan-extensions/{created.data['id']}/{action}/").status_code, 200)
        self.asset.refresh_from_db()
        self.assertEqual(current_loan_extension_count(self.asset), 0)
        self.assertEqual(self.request_extension().status_code, 201)

    def test_return_cancels_pending_extension_before_same_borrower_reborrows(self):
        self.loan()
        created = self.request_extension()
        self.assertEqual(created.status_code, 201)
        self.assertEqual(self.action("return").status_code, 200)
        extension = LoanExtensionRequest.objects.get(pk=created.data["id"])
        self.assertEqual(extension.status, LoanExtensionRequest.Status.CANCELLED)
        self.loan()
        self.assertEqual(self.request_extension().status_code, 201)
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.post(f"/api/v1/loan-extensions/{extension.pk}/approve/").status_code, 400)

    def test_existing_loan_history_counts_but_previous_loan_does_not(self):
        self.loan()
        perform_asset_action(
            asset=self.asset, action="extend", actor=self.admin,
            expected_return_at=self.asset.expected_return_at + timedelta(days=1),
        )
        AssetEvent.objects.create(
            asset=self.asset, action=AssetEvent.Action.UPDATED,
            from_status=Asset.Status.LOANED, to_status=Asset.Status.LOANED, notes="更新备注",
        )
        self.assertEqual(current_loan_extension_count(self.asset), 1)
        self.assertEqual(self.action("return").status_code, 200)
        self.loan()
        self.assertEqual(current_loan_extension_count(self.asset), 0)

    def test_overdue_extension_is_based_on_original_due_date(self):
        self.loan()
        self.asset.expected_return_at = self.today - timedelta(days=40)
        self.asset.save()
        self.assertEqual(self.request_extension(self.today).status_code, 400)
        self.asset.expected_return_at = self.today - timedelta(days=1)
        self.asset.save()
        created = self.request_extension(self.today)
        self.assertEqual(created.status_code, 201, created.data)

    def test_month_end_policy_is_enforced_at_api(self):
        with patch("assets.loan_policy.timezone.localdate", return_value=date(2028, 1, 31)):
            rejected = self.action(
                "loan", target_user_id=self.employee.pk,
                expected_return_at=date(2028, 3, 1), notes="使用",
            )
            self.assertEqual(rejected.status_code, 400)
            self.loan(date(2028, 2, 29))
