from datetime import timedelta
from io import BytesIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from openpyxl import load_workbook
from rest_framework.test import APIClient

from .models import (
    AdministrativeExpense, Asset, AssetCategory, AssetEvent, AssetImage, AssetManagerRole,
    AssetRequest, AssetStatus, ExpenseCategory, ModuleToggle, PurchaseRequest,
)

User = get_user_model()


class RepairsTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("test-manager")
        self.employee = User.objects.create_user("person")
        self.category = AssetCategory.objects.create(code="LT", name="笔记本电脑")
        self.asset = Asset.objects.create(category=self.category, asset_tag="IT-LT-001")
        self.url = f"/api/v1/assets/{self.asset.pk}/"
        self.client = APIClient()
        self.client.force_authenticate(self.admin)

    def add_image_and_history(self):
        AssetEvent.objects.create(asset=self.asset, action="created", to_status="available")
        AssetImage.objects.create(
            asset=self.asset, remote_path="/test/photo.jpg", original_name="photo.jpg",
            size_bytes=1, sha256="a" * 64,
        )

    @patch("assets.views.nextcloud_storage.delete")
    def test_blocked_delete_preserves_history_and_files(self, remove):
        self.add_image_and_history()
        AssetRequest.objects.create(
            assigned_asset=self.asset, requester=self.employee, request_type="assign",
            requested_name="电脑", status="fulfilled",
        )
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            self.assertEqual(self.client.delete(self.url).status_code, 400)
        detail = self.client.get(self.url).data
        self.assertEqual(len(detail["events"]), 1)
        self.assertEqual(len(detail["images"]), 1)
        remove.assert_not_called()
        self.assertFalse(callbacks)

    @patch("assets.views.nextcloud_storage.delete")
    def test_committed_delete_can_retry_storage_cleanup(self, remove):
        from .nextcloud import NextcloudStorageError
        from .tasks import cleanup_asset_images

        self.add_image_and_history()
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.client.delete(self.url).status_code, 204)
            remove.assert_not_called()
        remove.side_effect = NextcloudStorageError("storage offline")
        with self.assertLogs("assets.tasks", level="WARNING"):
            cleanup_asset_images()
        remove.side_effect = None
        with patch("django.utils.timezone.now", return_value=timezone.now() + timedelta(minutes=16)):
            cleanup_asset_images()
        cleanup_asset_images()
        self.assertEqual(remove.call_count, 2)
        remove.assert_called_with("/test/photo.jpg")

    def create_purchase(self):
        return PurchaseRequest.objects.create(
            requester=self.employee, request_no="CG-TEST", reason="办公", estimated_amount=15,
        )

    def test_ledger_failure_does_not_approve_purchase(self):
        order = self.create_purchase()
        url = f"/api/v1/purchase-requests/{order.pk}/"

        def fail_on_insert(execute, sql, params, many, context):
            if sql.startswith('INSERT INTO "assets_administrativeexpense"'):
                raise DatabaseError("simulated ledger write failure")
            return execute(sql, params, many, context)

        with self.assertLogs("assets.views", level="ERROR"), connection.execute_wrapper(fail_on_insert):
            self.assertEqual(self.client.post(url + "approve/").status_code, 503)
        self.assertEqual(self.client.get(url).data["status"], "pending")
        self.assertEqual(self.client.post(url + "approve/").status_code, 200)
        self.assertEqual(self.client.post(url + "approve/").status_code, 400)
        self.assertEqual(self.client.get("/api/v1/administrative-expenses/").data["count"], 1)

    def test_one_ledger_row_per_approved_request(self):
        category = ExpenseCategory.objects.create(code="PT", name="采购")
        row = dict(category=category, occurred_on=timezone.localdate(), amount=5,
                   source_type="purchase_request", source_id=3, title="采购申请")
        AdministrativeExpense.objects.create(**row)
        with self.assertRaises(IntegrityError), transaction.atomic():
            AdministrativeExpense.objects.create(**row)

    def test_dashboard_groups_match_list_and_are_manager_only(self):
        former = User.objects.create_user("departed", is_active=False)
        Asset.objects.create(category=self.category, asset_tag="LT-2", status="assigned",
                             assigned_to=former, specification="16G")
        Asset.objects.create(category=self.category, asset_tag="LT-3", status="loaned",
                             assigned_to=self.employee, specification="32G")
        overview = self.client.get("/api/v1/dashboard/").data
        self.assertEqual(overview["summary"]["assigned"], 2)
        for name, tags in [("responsible", ["LT-2", "LT-3"]), ("handover", ["LT-2"]),
                           ("missing_return", ["LT-3"]), ("missing_specification", ["IT-LT-001"])]:
            response = self.client.get("/api/v1/assets/", {"group": name})
            self.assertCountEqual([row["asset_tag"] for row in response.data["results"]], tags)
            if name != "responsible":
                self.assertEqual(overview["tasks"][name], len(tags))
        self.client.force_authenticate(self.employee)
        self.assertEqual(self.client.get("/api/v1/assets/?group=handover").status_code, 403)
        self.assertFalse(any(self.client.get("/api/v1/dashboard/").data["tasks"].values()))

    def test_specification_search_export_and_lookup_queries(self):
        ModuleToggle.objects.filter(code="contracts").update(is_enabled=False)
        AssetStatus.objects.filter(code="available").update(name="库内")
        for i in range(10):
            person = User.objects.create_user(f"mgr{i}")
            AssetManagerRole.objects.create(user=person, scopes=["assets", "contracts"])
            Asset.objects.create(asset_tag=f"LT-{i}", category=self.category, specification="=16GB+512GB")
        with CaptureQueriesContext(connection) as lookup_queries:
            people = self.client.get("/api/v1/lookups/").data["users"]
        self.assertLessEqual(len(lookup_queries), 9)
        self.assertTrue(all(p["management_scopes"] == ["assets"] for p in people if p["username"].startswith("mgr")))
        self.assertEqual(self.client.get("/api/v1/assets/?q=16gb").data["count"], 10)
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get("/api/v1/assets/export/?q=16gb")
        self.assertLessEqual(len(queries), 5)
        sheet = load_workbook(BytesIO(response.content)).active
        self.assertEqual(sheet.max_row, 11)
        keys = [cell.value for cell in sheet[1]]
        cell = sheet[2][keys.index("主要配置")]
        self.assertEqual((cell.value, cell.data_type), ("=16GB+512GB", "s"))
        self.assertEqual(sheet[2][keys.index("状态")].value, "库内")

    def action(self, action, **data):
        return self.client.post(self.url + "actions/", {"action": action, **data}, format="json")

    def test_loan_needs_date_and_missing_date_can_be_recorded_once(self):
        today = timezone.localdate()
        self.assertEqual(self.client.patch(self.url, {
            "status": "loaned", "assigned_to": None, "expected_return_at": today,
        }, format="json").status_code, 400)
        patch_data = {"status": "loaned", "assigned_to": self.employee.pk}
        self.assertEqual(self.client.patch(self.url, patch_data, format="json").status_code, 400)
        self.assertEqual(self.client.patch(self.url, {
            **patch_data, "expected_return_at": today + timedelta(days=3),
        }, format="json").status_code, 200)
        self.assertEqual(self.client.patch(self.url, {
            "expected_return_at": today + timedelta(days=6),
        }, format="json").status_code, 400)
        Asset.objects.filter(pk=self.asset.pk).update(expected_return_at=None)
        self.assertEqual(self.action("record_due", expected_return_at=today + timedelta(days=45)).status_code, 400)
        response = self.action("record_due", expected_return_at=today - timedelta(days=1))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["asset"]["loan_extension_count"], 0)
        self.assertEqual(self.action("record_due", expected_return_at=today).status_code, 400)
        tasks = self.client.get("/api/v1/dashboard/").data["tasks"]
        self.assertEqual((tasks["missing_return"], tasks["overdue_loans"]), (0, 1))

    def test_handover_requires_inactive_owner_and_retains_history(self):
        Asset.objects.filter(pk=self.asset.pk).update(status="loaned", assigned_to=self.employee)
        self.assertEqual(self.action("handover", target_user_id=self.admin.pk).status_code, 400)
        self.assertEqual(self.action("convert_to_assignment").status_code, 200)
        self.assertEqual(self.action("convert_to_assignment").status_code, 400)
        User.objects.filter(pk=self.employee.pk).update(is_active=False)
        self.assertEqual(self.action("handover", target_user_id=self.employee.pk).status_code, 400)
        result = self.action("handover", target_user_id=self.admin.pk)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.data["asset"]["assigned_to"], self.admin.pk)
        self.assertEqual(result.data["event"]["from_user_name"], "person")
        self.assertEqual(self.client.get("/api/v1/dashboard/").data["tasks"]["handover"], 0)
        self.assertEqual(self.action("handover", target_user_id=self.employee.pk).status_code, 400)

    def test_readiness_checks_recent_background_activity(self):
        from .tasks import mark_background_activity
        with self.settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}):
            self.assertEqual(self.client.get("/api/v1/health/").status_code, 200)
            self.assertEqual(self.client.get("/api/v1/ready/").status_code, 503)
            mark_background_activity()
            self.assertEqual(self.client.get("/api/v1/ready/").status_code, 200)
            with patch("django.core.cache.cache.get", side_effect=ConnectionError("offline")):
                self.assertEqual(self.client.get("/api/v1/ready/").status_code, 503)
