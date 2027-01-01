import json
import hashlib
import hmac
import os
import uuid
from decimal import Decimal
from io import BytesIO
from io import StringIO
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from openpyxl import Workbook

from .models import ExternalOrder, OrderAlert, OrderLine, OutboundDocument, StockBalance, StockExpiryAlert, StockItem, StockMovement, StockNotificationSettings, Warehouse
from .notifications import dispatch_pending_alerts, dispatch_expiry_alerts, enqueue_expiry_alerts, expiry_send_date
from .services import StockError, adjust_stock, import_opening_stock, record_batch_order_outbound, record_inbound, record_manual_outbound, record_outbound, upsert_external_order
from .erp_callback import send_outbound_callback


class StockFlowTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="warehouse", password="test-password", is_staff=True)
        self.a = Warehouse.objects.create(owner=self.user, code="A", name="上海仓")
        self.b = Warehouse.objects.create(owner=self.user, code="B", name="义乌仓")
        record_inbound(warehouse_id=self.a.id, sku="SKU-1", quantity=3, operator=self.user)
        record_inbound(warehouse_id=self.b.id, sku="SKU-1", quantity=4, operator=self.user)
        self.payload = {
            "platform": "ozon", "store_id": "18", "store_name": "测试店铺",
            "order_id": "posting-1", "status": "open",
            "items": [{"sku": "SKU-1", "name": "测试商品", "quantity": 5}],
        }

    def test_rename_stock_item_is_account_scoped_and_preserves_balances(self):
        self.client.force_login(self.user)
        item = StockItem.objects.get(owner=self.user, sku="SKU-1")
        url = reverse("edit_inventory_sku", args=[item.pk])
        self.assertContains(self.client.get(reverse("inventory")), url, count=2)
        StockItem.objects.create(owner=self.user, sku="EXISTS")
        data = {"expected_sku": "SKU-1", "sku": "EXISTS"}
        self.assertEqual(self.client.post(url, data).status_code, 409)
        self.assertEqual(self.client.post(url, dict(data, sku=" ")).status_code, 409)
        other = get_user_model().objects.create_user(username="other-rename", is_staff=True)
        StockItem.objects.create(owner=other, sku="A 001")
        saved = self.client.post(url, dict(data, sku=" A 001 "))
        self.assertEqual(saved.json()["sku"], "A 001")
        self.assertEqual(sorted(item.balances.values_list("on_hand", flat=True)), [3, 4])
        self.assertEqual(self.client.post(url, dict(data, sku="stale")).status_code, 409)
        self.client.force_login(other)
        self.assertEqual(self.client.post(url, data).status_code, 404)

    def test_tracking_correction_keeps_operation_and_does_not_deduct_twice(self):
        order, _ = upsert_external_order(self.payload, owner_id=self.user.pk)
        line = order.lines.get()
        movement = record_outbound(line_id=line.pk, warehouse_id=self.a.pk, quantity=2,
                                   tracking_number="OLD", operator=self.user, operation_id=uuid.uuid4())
        self.client.force_login(self.user)
        url = reverse("edit_outbound_tracking", args=[movement.pk])
        for page in (reverse("movements"), reverse("order_detail", args=[order.pk])):
            self.assertContains(self.client.get(page), url)
        response = MagicMock()
        response.__enter__.return_value.status = 200
        response.__enter__.return_value.read.return_value = b'{"id":1,"created":false}'
        with patch.dict(os.environ, STOCK_ERP_CALLBACK_URL="https://erp.test/callback", STOCK_ERP_API_KEY="test"), \
                patch("stock.erp_callback.request.urlopen", return_value=response) as post:
            self.assertTrue(send_outbound_callback(movement.pk))
            data = {"tracking_number": " NEW ", "tracking_version": 0}
            self.assertTrue(self.client.post(url, data).json()["synced"])
            payload = json.loads(post.call_args.args[0].data)
            self.assertEqual(payload["operation_id"], str(movement.operation_id))
            self.assertEqual((payload["tracking_number"], payload["tracking_version"]), ("NEW", 1))
            self.assertEqual(self.client.post(url, data).status_code, 409)
            self.assertEqual(self.client.post(url, dict(data, tracking_version=1, tracking_number="")).status_code, 409)
            self.assertEqual(post.call_count, 2)
            post.side_effect = OSError("offline")
            self.assertFalse(self.client.post(url, dict(data, tracking_version=1, tracking_number="FINAL")).json()["synced"])
        movement.refresh_from_db()
        self.assertEqual(movement.tracking_number, "FINAL")
        self.assertIsNone(movement.erp_callback_sent_at)
        self.assertIsNotNone(movement.erp_callback_next_attempt_at)
        self.assertEqual(line.movements.count(), 1)
        self.assertEqual(StockBalance.objects.get(warehouse=self.a).on_hand, 1)
        self.client.force_login(get_user_model().objects.create_user(username="other-tracking", is_staff=True))
        self.assertEqual(self.client.post(url, data).status_code, 404)

    def test_cost_average_and_manual_document_snapshot(self):
        balance = StockBalance.objects.get(warehouse=self.a, item__sku="SKU-1")
        balance.avg_unit_cost = Decimal("10.0000")
        balance.save(update_fields=["avg_unit_cost"])
        record_inbound(warehouse_id=self.a.id, sku="SKU-1", quantity=2, unit_cost="15.0000", operator=self.user)
        balance.refresh_from_db()
        self.assertEqual(balance.avg_unit_cost, Decimal("12.0000"))
        request_id = uuid.uuid4()
        kwargs = dict(warehouse_id=self.a.id, rows=[{"sku": "SKU-1", "quantity": "2"}],
                      purpose="样品寄送", recipient="客户", note="测试", operator=self.user, request_id=request_id)
        document = record_manual_outbound(**kwargs)
        self.assertEqual((document.total_quantity, document.total_amount), (2, Decimal("24.00")))
        self.assertEqual(document.lines.get().unit_cost, Decimal("12.0000"))
        self.assertEqual(record_manual_outbound(**kwargs).pk, document.pk)
        self.assertEqual(OutboundDocument.objects.count(), 1)
        balance.refresh_from_db()
        self.assertEqual(balance.on_hand, 3)
        balance.avg_unit_cost = Decimal("18.0000")
        balance.save(update_fields=["avg_unit_cost"])
        document.refresh_from_db()
        self.assertEqual(document.total_amount, Decimal("24.00"))
        self.assertEqual(document.lines.get().unit_cost, Decimal("12.0000"))
        self.assertIsNone(document.lines.get().movement.order_line)
        self.assertFalse(send_outbound_callback(document.lines.get().movement_id))

    def test_manual_outbound_is_atomic_and_requires_cost(self):
        balance = StockBalance.objects.get(warehouse=self.a, item__sku="SKU-1")
        balance.avg_unit_cost = Decimal("5.0000")
        balance.save(update_fields=["avg_unit_cost"])
        with self.assertRaises(StockError):
            record_manual_outbound(warehouse_id=self.a.id, rows=[{"sku": "SKU-1", "quantity": 1},
                {"sku": "MISSING", "quantity": 1}], purpose="线下销售", recipient="", note="",
                operator=self.user, request_id=uuid.uuid4())
        balance.refresh_from_db()
        self.assertEqual(balance.on_hand, 3)
        self.assertFalse(OutboundDocument.objects.exists())
        balance.avg_unit_cost = None
        balance.save(update_fields=["avg_unit_cost"])
        with self.assertRaises(StockError):
            record_manual_outbound(warehouse_id=self.a.id, rows=[{"sku": "SKU-1", "quantity": 1}],
                purpose="线下销售", recipient="", note="", operator=self.user, request_id=uuid.uuid4())
        self.assertFalse(OutboundDocument.objects.exists())

    def test_tracking_draft_is_scoped_and_visible_in_list_and_detail_without_outbound(self):
        self.payload["items"].append({"sku": "SKU-2", "quantity": 1})
        order, _ = upsert_external_order(self.payload, owner_id=self.user.pk)
        other, _ = upsert_external_order(dict(self.payload, order_id="posting-2"), owner_id=self.user.pk)
        line = order.lines.get(sku="SKU-1")
        self.client.force_login(self.user)
        url = reverse("tracking_draft", args=[line.pk])
        before = StockMovement.objects.count()
        with patch("stock.views.send_outbound_callback") as callback:
            response = self.client.post(url, {"tracking_number": "  001234  ", "version": 0})
            self.assertEqual(response.json(), {"tracking_number": "001234", "version": 1})
            callback.assert_not_called()
        self.assertEqual(StockMovement.objects.count(), before)
        self.assertEqual(StockBalance.objects.get(warehouse=self.a, item__sku="SKU-1").on_hand, 3)
        self.assertFalse(other.lines.exclude(tracking_draft="").exists())
        self.assertFalse(order.lines.get(sku="SKU-2").tracking_draft)
        upsert_external_order(dict(self.payload, version=2), owner_id=self.user.pk)
        for page in (reverse("orders"), reverse("order_detail", args=[order.pk])):
            self.assertContains(self.client.get(page), 'value="001234"', count=1)
        self.assertEqual(self.client.post(url, {"tracking_number": "", "version": 1}).status_code, 200)
        line.refresh_from_db()
        self.assertEqual((line.tracking_draft, line.outbound_quantity), ("", 0))

    def test_tracking_draft_rejects_foreign_invalid_and_stale_writes(self):
        order, _ = upsert_external_order(self.payload, owner_id=self.user.pk)
        line = order.lines.get()
        url = reverse("tracking_draft", args=[line.pk])
        data = {"tracking_number": "YT-001", "version": 0}
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.client.force_login(get_user_model().objects.create_user(username="other", is_staff=True))
        self.assertEqual(self.client.post(url, data).status_code, 404)
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(url).status_code, 405)
        for invalid in ({"version": 0}, dict(data, version=-1), dict(data, tracking_number="x"*201),
                        dict(data, tracking_number="A\nB")):
            self.assertEqual(self.client.post(url, invalid).status_code, 400)
        self.assertEqual(self.client.post(url, data).status_code, 200)
        self.assertEqual(self.client.post(url, dict(data, tracking_number="stale")).status_code, 409)
        line.refresh_from_db()
        self.assertEqual(line.tracking_draft, "YT-001")
        upsert_external_order(dict(self.payload, status="cancelled"), owner_id=self.user.pk)
        line.refresh_from_db()
        self.assertFalse(line.tracking_draft)
        self.assertEqual(self.client.post(url, dict(data, version=line.tracking_draft_version)).status_code, 409)

    def test_partial_outbound_clears_used_draft_and_rejects_late_blur(self):
        order, _ = upsert_external_order(self.payload, owner_id=self.user.pk)
        line = order.lines.get()
        url = reverse("tracking_draft", args=[line.pk])
        self.client.force_login(self.user)
        self.client.post(url, {"tracking_number": "YT-1", "version": 0})
        row = dict(line_id=line.pk, warehouse_id=self.a.pk, quantity=1, tracking_number="YT-1",
                   operation_id=str(uuid.uuid4()))
        with self.assertRaises(OrderLine.DoesNotExist):
            record_batch_order_outbound(rows=[row, dict(row, line_id=line.pk + 100, operation_id=str(uuid.uuid4()))],
                                        operator=self.user)
        line.refresh_from_db()
        self.assertEqual(line.tracking_draft, "YT-1")
        record_batch_order_outbound(rows=[row], operator=self.user)
        line.refresh_from_db()
        self.assertEqual((line.tracking_draft, line.remaining_quantity), ("", 4))
        self.assertEqual(self.client.post(url, {"tracking_number": "YT-1", "version": 1}).status_code, 409)
        self.assertEqual(self.client.post(url, {"tracking_number": "YT-2", "version": 2}).status_code, 200)
        record_outbound(**row, operator=self.user)
        line.refresh_from_db()
        self.assertEqual(line.tracking_draft, "YT-2")

    def test_order_batch_records_movements_without_documents(self):
        for warehouse in (self.a, self.b):
            balance = StockBalance.objects.get(warehouse=warehouse, item__sku="SKU-1")
            balance.avg_unit_cost = Decimal("7.2500")
            balance.save(update_fields=["avg_unit_cost"])
        order, _ = upsert_external_order(self.payload, owner_id=self.user.pk)
        second_payload = dict(self.payload, order_id="posting-2")
        second_order, _ = upsert_external_order(second_payload, owner_id=self.user.pk)
        rows = [
            {"line_id": str(order.lines.get().pk), "warehouse_id": str(self.a.pk), "quantity": "2",
             "tracking_number": "YT-1", "operation_id": str(uuid.uuid4())},
            {"line_id": second_order.lines.get().pk, "warehouse_id": self.a.pk, "quantity": 1,
             "tracking_number": "YT-2", "operation_id": str(uuid.uuid4())},
        ]
        movements = record_batch_order_outbound(rows=rows, operator=self.user)
        self.assertEqual(len(movements), 2)
        self.assertEqual({movement.tracking_number for movement in movements}, {"YT-1", "YT-2"})
        again = record_batch_order_outbound(rows=rows, operator=self.user)
        self.assertEqual([movement.pk for movement in again], [movement.pk for movement in movements])
        self.assertFalse(OutboundDocument.objects.exists())
        self.assertEqual(StockBalance.objects.get(warehouse=self.a, item__sku="SKU-1").on_hand, 0)

    def test_order_batch_allows_missing_cost_without_documents(self):
        first = StockBalance.objects.get(warehouse=self.a, item__sku="SKU-1")
        first.avg_unit_cost = Decimal("8.0000")
        first.save(update_fields=["avg_unit_cost"])
        order, _ = upsert_external_order(self.payload, owner_id=self.user.pk)
        second_payload = dict(self.payload, order_id="posting-2")
        other_order, _ = upsert_external_order(second_payload, owner_id=self.user.pk)
        rows = [
            {"line_id": order.lines.get().pk, "warehouse_id": self.a.pk, "quantity": 1,
             "tracking_number": "YT-1", "operation_id": str(uuid.uuid4())},
            {"line_id": other_order.lines.get().pk, "warehouse_id": self.b.pk, "quantity": 1,
             "tracking_number": "YT-2", "operation_id": str(uuid.uuid4())},
        ]
        movements = record_batch_order_outbound(rows=rows, operator=self.user)
        self.assertEqual(len(movements), 2)
        self.assertFalse(OutboundDocument.objects.exists())
        first.refresh_from_db()
        self.assertEqual(first.on_hand, 2)
        self.assertEqual(order.lines.get().outbound_quantity, 1)

    def test_order_batch_still_rolls_back_if_stock_is_insufficient(self):
        first_order, _ = upsert_external_order(self.payload, owner_id=self.user.pk)
        second_payload = dict(self.payload, order_id="posting-2")
        second_order, _ = upsert_external_order(second_payload, owner_id=self.user.pk)
        rows = [
            {"line_id": first_order.lines.get().pk, "warehouse_id": self.a.pk, "quantity": 1,
             "tracking_number": "YT-1", "operation_id": str(uuid.uuid4())},
            {"line_id": second_order.lines.get().pk, "warehouse_id": self.b.pk, "quantity": 5,
             "tracking_number": "YT-2", "operation_id": str(uuid.uuid4())},
        ]
        with self.assertRaises(StockError):
            record_batch_order_outbound(rows=rows, operator=self.user)
        self.assertEqual(StockBalance.objects.get(warehouse=self.a, item__sku="SKU-1").on_hand, 3)
        self.assertFalse(OutboundDocument.objects.exists())
        self.assertEqual(first_order.lines.get().outbound_quantity, 0)

    @patch("stock.views.send_outbound_callback", return_value=True)
    def test_order_outbound_without_cost_still_calls_erp_callback(self, callback):
        order, _ = upsert_external_order(self.payload, owner_id=self.user.pk)
        self.client.force_login(self.user)
        response = self.client.post(reverse("outbound", args=[order.lines.get().pk]), {
            "warehouse_id": self.a.pk, "quantity": 1, "tracking_number": "YT-123",
            "operation_id": str(uuid.uuid4()),
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("orders"))
        callback.assert_called_once()
        self.assertFalse(OutboundDocument.objects.exists())
        self.assertEqual(order.lines.get().movements.get().tracking_number, "YT-123")

    @patch("stock.views.send_outbound_callback", return_value=True)
    def test_order_page_batch_outbound_does_not_create_document(self, callback):
        order, _ = upsert_external_order(self.payload, owner_id=self.user.pk)
        second_payload = dict(self.payload, order_id="posting-2")
        second_order, _ = upsert_external_order(second_payload, owner_id=self.user.pk)
        rows = [
            {"line_id": order.lines.get().pk, "warehouse_id": self.a.pk, "quantity": 1,
             "tracking_number": "YT-1", "operation_id": str(uuid.uuid4())},
            {"line_id": second_order.lines.get().pk, "warehouse_id": self.a.pk, "quantity": 1,
             "tracking_number": "YT-2", "operation_id": str(uuid.uuid4())},
        ]
        self.client.force_login(self.user)
        response = self.client.post(reverse("batch_order_outbound"), {"rows": json.dumps(rows)})
        self.assertRedirects(response, reverse("orders"))
        self.assertEqual(callback.call_count, 2)
        self.assertFalse(OutboundDocument.objects.exists())
        self.assertEqual(StockBalance.objects.get(warehouse=self.a, item__sku="SKU-1").on_hand, 1)

    def test_single_order_outbound_does_not_create_document(self):
        balance = StockBalance.objects.get(warehouse=self.a, item__sku="SKU-1")
        balance.avg_unit_cost = Decimal("3.3333")
        balance.save(update_fields=["avg_unit_cost"])
        order, _ = upsert_external_order(self.payload, owner_id=self.user.pk)
        operation_id = uuid.uuid4()
        movement = record_outbound(line_id=order.lines.get().pk,
            warehouse_id=self.a.pk, quantity=3, tracking_number="YT-123", operator=self.user,
            operation_id=operation_id)
        self.assertFalse(OutboundDocument.objects.exists())
        self.assertEqual(movement.tracking_number, "YT-123")
        again = record_outbound(line_id=order.lines.get().pk,
            warehouse_id=self.a.pk, quantity=3, tracking_number="YT-123", operator=self.user,
            operation_id=operation_id)
        self.assertEqual(again.pk, movement.pk)

    def test_manual_outbound_search_and_document_are_owner_scoped(self):
        self.client.force_login(self.user)
        balance = StockBalance.objects.get(warehouse=self.a, item__sku="SKU-1")
        balance.avg_unit_cost = Decimal("5.0000")
        balance.save(update_fields=["avg_unit_cost"])
        response = self.client.get(reverse("outbound_stock_search"), {"warehouse_id": self.a.id, "q": "SKU"})
        self.assertEqual(response.json()["items"][0]["unit_cost"], "5.0000")
        document = record_manual_outbound(warehouse_id=self.a.id, rows=[{"sku": "SKU-1", "quantity": 1}],
            purpose="样品", recipient="", note="", operator=self.user, request_id=uuid.uuid4())
        self.assertContains(self.client.get(reverse("outbound_document", args=[document.id])), document.document_no)
        other = get_user_model().objects.create_user(username="other-stock", password="password", is_staff=True)
        self.client.force_login(other)
        self.assertEqual(self.client.get(reverse("outbound_document", args=[document.id])).status_code, 404)
        self.assertEqual(self.client.get(reverse("outbound_stock_search"), {"warehouse_id": self.a.id, "q": "SKU"}).json()["items"], [])

    def test_cost_save_returns_inline_result_and_displays_compact_number(self):
        self.client.force_login(self.user)
        balance = StockBalance.objects.get(warehouse=self.a, item__sku="SKU-1")
        url = reverse("update_inventory_cost", args=[balance.pk])
        response = self.client.post(url, {"unit_cost": "12.5000"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["unit_cost"], "12.5")
        self.assertContains(self.client.get(reverse("inventory")), 'value="12.5"')
        response = self.client.post(url, {"unit_cost": "12.0000"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.json()["unit_cost"], "12")
        self.assertContains(self.client.get(reverse("inventory")), 'value="12"')

    def test_manual_inbound_form_adds_stock(self):
        self.client.force_login(self.user)
        response = self.client.post(reverse("inbound"), {
            "warehouse_id": self.a.id,
            "sku": "SKU-NEW-INBOUND",
            "product_name": "测试入库商品",
            "quantity": "2",
            "note": "人工入库测试",
        })
        self.assertRedirects(response, reverse("inventory"))
        self.assertEqual(
            StockBalance.objects.get(warehouse=self.a, item__sku="SKU-NEW-INBOUND").on_hand,
            2,
        )
        self.assertTrue(StockMovement.objects.filter(
            warehouse=self.a, item__sku="SKU-NEW-INBOUND",
            movement_type=StockMovement.Type.INBOUND,
            quantity_change=2,
        ).exists())
        balance = next(row for row in self.client.get(reverse("inventory")).context["balances"]
                       if row.item.sku == "SKU-NEW-INBOUND")
        self.assertEqual(balance.note, "人工入库测试")
        record_inbound(warehouse_id=self.a.id, sku="SKU-NEW-INBOUND", quantity=1,
                       note="第二次入库备注", operator=self.user)
        balance = next(row for row in self.client.get(reverse("inventory")).context["balances"]
                       if row.item.sku == "SKU-NEW-INBOUND")
        self.assertEqual(balance.note, "第二次入库备注")

    def test_inventory_note_and_expiry_can_be_saved_inline_and_cleared(self):
        self.client.force_login(self.user)
        balance = StockBalance.objects.get(warehouse=self.a, item__sku="SKU-1")
        note_url = reverse("update_inventory_note", args=[balance.pk])
        expiry_url = reverse("update_inventory_expiry", args=[balance.pk])
        response = self.client.post(note_url, {"note": "  货架 A  "}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.json()["note"], "货架 A")
        self.assertEqual(self.client.post(note_url, {"note": "x" * 501}, HTTP_X_REQUESTED_WITH="XMLHttpRequest").status_code, 400)
        self.assertEqual(self.client.post(expiry_url, {"expires_on": "invalid"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest").status_code, 400)
        response = self.client.post(expiry_url, {"expires_on": "2026-11-30"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.json()["expires_on"], "2026-11-30")
        self.assertEqual(self.client.post(note_url, {"note": "覆盖", "expected_note": "旧备注"},
                                          HTTP_X_REQUESTED_WITH="XMLHttpRequest").status_code, 409)
        self.assertEqual(self.client.post(expiry_url, {"expires_on": "2027-01-01", "expected_expiry": ""},
                                          HTTP_X_REQUESTED_WITH="XMLHttpRequest").status_code, 409)
        balance.refresh_from_db()
        self.assertEqual(balance.note, "货架 A")
        self.assertEqual(balance.expires_on.isoformat(), "2026-11-30")
        self.assertContains(self.client.get(reverse("inventory"), {"q": "货架 A"}), "SKU-1")
        self.client.post(note_url, {"note": ""})
        self.client.post(expiry_url, {"expires_on": ""})
        balance.refresh_from_db()
        self.assertEqual(balance.note, "")
        self.assertIsNone(balance.expires_on)

    def test_batch_inbound_expiry_defaults_to_none_and_accepts_date(self):
        self.client.force_login(self.user)
        response = self.client.post(reverse("batch_inbound"), {
            "warehouse_id": self.a.pk, "default_quantity": 1,
            "sku": ["DATE-1", "DATE-2"], "quantity": ["", ""],
            "unit_cost": ["", ""], "note": ["", ""], "expires_on": ["", "2026-12-31"],
        })
        self.assertRedirects(response, reverse("inventory"))
        self.assertIsNone(StockBalance.objects.get(item__sku="DATE-1").expires_on)
        self.assertEqual(StockBalance.objects.get(item__sku="DATE-2").expires_on.isoformat(), "2026-12-31")

    def test_expiry_reminders_send_each_channel_once_and_retry_failures(self):
        from datetime import timedelta
        from django.utils import timezone

        balance = StockBalance.objects.get(warehouse=self.a, item__sku="SKU-1")
        balance.expires_on = timezone.localdate() + timedelta(days=5)
        balance.save(update_fields=["expires_on"])
        StockNotificationSettings.objects.create(
            owner=self.user, expiry_reminder_days="7,3,1",
            feishu_webhook="https://open.feishu.cn/open-apis/bot/v2/hook/test",
            wecom_webhook="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test",
        )
        self.assertEqual(enqueue_expiry_alerts(), 2)
        self.assertEqual(enqueue_expiry_alerts(), 0)
        with patch("stock.notifications.expiry_send_date", return_value=timezone.localdate()), patch("stock.notifications._send_feishu") as feishu, patch("stock.notifications._send_wecom", side_effect=RuntimeError("暂时失败")) as wecom:
            self.assertEqual(dispatch_expiry_alerts(), 1)
            feishu.assert_called_once()
            wecom.assert_called_once()
        failed = StockExpiryAlert.objects.get(balance=balance, channel="wecom", reminder_days=7)
        self.assertEqual(failed.status, StockExpiryAlert.Status.PENDING)
        failed.next_attempt_at = None
        failed.save(update_fields=["next_attempt_at"])
        with patch("stock.notifications.expiry_send_date", return_value=timezone.localdate()), patch("stock.notifications._send_wecom") as wecom:
            self.assertEqual(dispatch_expiry_alerts(), 1)
            wecom.assert_called_once()
        with patch("stock.notifications.expiry_send_date", return_value=timezone.localdate()):
            self.assertEqual(dispatch_expiry_alerts(), 0)
        self.client.force_login(self.user)
        self.client.post(reverse("update_inventory_expiry", args=[balance.pk]), {"expires_on": ""})
        self.assertFalse(StockExpiryAlert.objects.filter(balance=balance).exists())

    def test_notification_settings_validate_webhooks_and_keep_secret(self):
        self.client.force_login(self.user)
        url = reverse("update_notification_settings")
        self.client.post(url, {"expiry_reminder_days": "7,3,1", "feishu_webhook": "http://localhost/bot",
                               "wecom_webhook": "", "feishu_secret": "secret"})
        self.assertFalse(StockNotificationSettings.objects.filter(owner=self.user).exists())
        self.client.post(url, {"expiry_reminder_days": "7天/3天/1天",
                               "feishu_webhook": "https://open.feishu.cn/open-apis/bot/v2/hook/test",
                               "wecom_webhook": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test",
                               "feishu_secret": "secret"})
        settings_row = StockNotificationSettings.objects.get(owner=self.user)
        self.assertEqual(settings_row.expiry_reminder_days, "7,3,1")
        self.assertEqual(settings_row.feishu_secret, "secret")
        self.client.post(url, {"expiry_reminder_days": "14,7,3,1", "feishu_webhook": settings_row.feishu_webhook,
                               "wecom_webhook": settings_row.wecom_webhook, "feishu_secret": ""})
        settings_row.refresh_from_db()
        self.assertEqual(settings_row.feishu_secret, "secret")
        self.assertContains(self.client.get(reverse("warehouses")), 'value="14,7,3,1"')
        self.client.post(url, {"expiry_reminder_days": "7,abc", "feishu_webhook": settings_row.feishu_webhook,
                               "wecom_webhook": settings_row.wecom_webhook})
        settings_row.refresh_from_db()
        self.assertEqual(settings_row.expiry_reminder_days, "14,7,3,1")

    def test_expiry_reminders_progress_through_seven_three_one_day_stages(self):
        from datetime import timedelta
        from django.utils import timezone

        today = timezone.localdate()
        balance = StockBalance.objects.get(warehouse=self.a, item__sku="SKU-1")
        balance.expires_on = today + timedelta(days=7)
        balance.save(update_fields=["expires_on"])
        StockNotificationSettings.objects.create(
            owner=self.user, expiry_reminder_days="7,3,1",
            feishu_webhook="https://open.feishu.cn/open-apis/bot/v2/hook/test",
        )
        with patch("stock.notifications._send_feishu") as send:
            for offset, expected_stage in ((0, 7), (2, 7), (4, 3), (5, 3), (6, 1)):
                check_date = today + timedelta(days=offset)
                with patch("stock.notifications.timezone.localdate", return_value=check_date), patch("stock.notifications.expiry_send_date", return_value=check_date):
                    queued = enqueue_expiry_alerts(check_date)
                    self.assertEqual(queued, 0 if offset in (2, 5) else 1)
                    self.assertEqual(dispatch_expiry_alerts(), 0 if offset in (2, 5) else 1)
                self.assertEqual(StockExpiryAlert.objects.filter(balance=balance, reminder_days=expected_stage).count(), 1)
            self.assertEqual(send.call_count, 3)
        self.assertEqual(set(StockExpiryAlert.objects.filter(balance=balance).values_list("reminder_days", flat=True)), {7, 3, 1})

    def test_missed_expiry_stage_only_sends_nearest_due_reminder(self):
        from datetime import timedelta
        from django.utils import timezone

        today = timezone.localdate()
        balance = StockBalance.objects.get(warehouse=self.a, item__sku="SKU-1")
        balance.expires_on = today + timedelta(days=2)
        balance.save(update_fields=["expires_on"])
        StockNotificationSettings.objects.create(
            owner=self.user, expiry_reminder_days="7,3,1",
            feishu_webhook="https://open.feishu.cn/open-apis/bot/v2/hook/test",
        )
        self.assertEqual(enqueue_expiry_alerts(today), 1)
        self.assertEqual(list(StockExpiryAlert.objects.values_list("reminder_days", flat=True)), [3])

    def test_expiry_reminders_wait_until_nine_pm_shanghai_time(self):
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo
        from django.utils import timezone

        local = ZoneInfo("Asia/Shanghai")
        today = timezone.localdate()
        self.assertIsNone(expiry_send_date(datetime(2026, 10, 16, 20, 59, tzinfo=local)))
        self.assertEqual(expiry_send_date(datetime(2026, 10, 16, 21, 0, tzinfo=local)).isoformat(), "2026-10-16")
        balance = StockBalance.objects.get(warehouse=self.a, item__sku="SKU-1")
        balance.expires_on = today + timedelta(days=1)
        balance.save(update_fields=["expires_on"])
        StockNotificationSettings.objects.create(
            owner=self.user, expiry_reminder_days="1",
            feishu_webhook="https://open.feishu.cn/open-apis/bot/v2/hook/test",
        )
        enqueue_expiry_alerts(today)
        with patch("stock.notifications.expiry_send_date", return_value=None), patch("stock.notifications._send_feishu") as send:
            self.assertEqual(dispatch_expiry_alerts(), 0)
            send.assert_not_called()
        self.assertEqual(StockExpiryAlert.objects.get(balance=balance).status, StockExpiryAlert.Status.PENDING)

    def test_one_day_expiry_reminder_dispatches_at_nine_pm(self):
        from datetime import date, datetime
        from zoneinfo import ZoneInfo

        balance = StockBalance.objects.get(warehouse=self.a, item__sku="SKU-1")
        balance.expires_on = date(2026, 10, 26)
        balance.save(update_fields=["expires_on"])
        StockNotificationSettings.objects.create(
            owner=self.user, expiry_reminder_days="7,3,1",
            feishu_webhook="https://open.feishu.cn/open-apis/bot/v2/hook/test",
        )
        check_date = date(2026, 10, 25)
        send_time = datetime(2026, 10, 25, 21, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
        with patch("stock.notifications.timezone.localtime", return_value=send_time), \
             patch("stock.notifications.timezone.localdate", return_value=check_date), \
             patch("stock.notifications._send_feishu") as send:
            self.assertEqual(enqueue_expiry_alerts(check_date), 1)
            self.assertEqual(dispatch_expiry_alerts(), 1)
            self.assertEqual(enqueue_expiry_alerts(check_date), 0)
            self.assertEqual(dispatch_expiry_alerts(), 0)

        alert = StockExpiryAlert.objects.get(balance=balance)
        self.assertEqual(alert.reminder_days, 1)
        self.assertEqual(alert.status, StockExpiryAlert.Status.SENT)
        self.assertEqual(alert.attempts, 1)
        send.assert_called_once()
        self.assertIn("2026-10-26", send.call_args.args[0])

    def test_worker_only_scans_expiry_after_nine_pm(self):
        from django.utils import timezone

        with patch("stock.management.commands.dispatch_alerts.expiry_send_date", return_value=None), \
             patch("stock.management.commands.dispatch_alerts.enqueue_expiry_alerts") as enqueue, \
             patch("stock.management.commands.dispatch_alerts.dispatch_expiry_alerts") as dispatch:
            call_command("dispatch_alerts", "--once")
            enqueue.assert_not_called()
            dispatch.assert_not_called()
        today = timezone.localdate()
        with patch("stock.management.commands.dispatch_alerts.expiry_send_date", return_value=today), \
             patch("stock.management.commands.dispatch_alerts.enqueue_expiry_alerts") as enqueue, \
             patch("stock.management.commands.dispatch_alerts.dispatch_expiry_alerts", return_value=0):
            call_command("dispatch_alerts", "--once")
            enqueue.assert_called_once_with(today)

    def test_worker_rescans_expiry_during_the_same_day(self):
        from django.utils import timezone

        today = timezone.localdate()
        with patch("stock.management.commands.dispatch_alerts.expiry_send_date", return_value=today), \
             patch("stock.management.commands.dispatch_alerts.time.monotonic", side_effect=[0, 30, 61]), \
             patch("stock.management.commands.dispatch_alerts.time.sleep", side_effect=[None, None, StopIteration]), \
             patch("stock.management.commands.dispatch_alerts.enqueue_expiry_alerts") as enqueue, \
             patch("stock.management.commands.dispatch_alerts.dispatch_pending_alerts", return_value=0), \
             patch("stock.management.commands.dispatch_alerts.dispatch_outbound_callbacks", return_value=0), \
             patch("stock.management.commands.dispatch_alerts.dispatch_expiry_alerts", return_value=0):
            with self.assertRaises(StopIteration):
                call_command("dispatch_alerts")
        self.assertEqual(enqueue.call_count, 2)
        enqueue.assert_any_call(today)

    def test_batch_inbound_uses_shared_defaults_and_rolls_back_invalid_rows(self):
        self.client.force_login(self.user)
        inventory_page = self.client.get(reverse("inventory"))
        self.assertContains(inventory_page, "批量入库")
        self.assertNotContains(inventory_page, "Excel 期初库存")
        self.assertNotContains(inventory_page, "盘点调整")
        response = self.client.post(reverse("batch_inbound"), {
            "warehouse_id": self.a.pk, "default_quantity": "2",
            "sku": ["BATCH-1", "BATCH-2"], "quantity": ["", "5"],
            "note": ["首批", "第二件"],
        })
        self.assertRedirects(response, reverse("inventory"))
        self.assertEqual(StockBalance.objects.get(warehouse=self.a, item__sku="BATCH-1").on_hand, 2)
        self.assertEqual(StockBalance.objects.get(warehouse=self.a, item__sku="BATCH-2").on_hand, 5)
        self.assertEqual(StockMovement.objects.get(warehouse=self.a, item__sku="BATCH-2").note, "第二件")
        self.client.post(reverse("batch_inbound"), {
            "warehouse_id": self.a.pk, "default_quantity": "1",
            "sku": ["BATCH-3", ""], "quantity": ["", ""], "note": ["", ""],
        })
        self.assertFalse(StockItem.objects.filter(owner=self.user, sku="BATCH-3").exists())

    def test_direct_inventory_edit_records_history_and_rejects_stale_value(self):
        self.client.force_login(self.user)
        balance = StockBalance.objects.get(warehouse=self.a, item__sku="SKU-1")
        url = reverse("edit_inventory_quantity", args=[balance.pk])
        self.assertRedirects(self.client.post(url, {
            "expected_quantity": "3", "new_quantity": "8",
        }), reverse("inventory"))
        balance.refresh_from_db()
        self.assertEqual(balance.on_hand, 8)
        change = StockMovement.objects.filter(warehouse=self.a, item=balance.item).latest("id")
        self.assertEqual((change.before_quantity, change.after_quantity, change.quantity_change), (3, 8, 5))
        self.assertEqual(change.operator, self.user)
        self.assertEqual(change.movement_type, StockMovement.Type.EDIT)
        self.assertEqual(change.note, "库存明细直接编辑")
        self.client.post(url, {"expected_quantity": "3", "new_quantity": "1"})
        balance.refresh_from_db()
        self.assertEqual(balance.on_hand, 8)
        self.assertEqual(StockMovement.objects.filter(warehouse=self.a, item=balance.item).count(), 2)
        self.client.post(url, {"expected_quantity": "8", "new_quantity": "0"})
        balance.refresh_from_db()
        self.assertEqual(balance.on_hand, 0)
        self.assertEqual(StockMovement.objects.filter(warehouse=self.a, item=balance.item).count(), 3)

    def test_inline_inventory_quantity_save_keeps_current_row_in_sync(self):
        self.client.force_login(self.user)
        balance = StockBalance.objects.get(warehouse=self.a, item__sku="SKU-1")
        url = reverse("edit_inventory_quantity", args=[balance.pk])
        response = self.client.post(url, {"expected_quantity": "3", "new_quantity": "8"},
                                    HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["quantity"], 8)
        self.assertIn("updated_at", response.json())
        stale = self.client.post(url, {"expected_quantity": "3", "new_quantity": "9"},
                                 HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["current_quantity"], 8)
        self.assertEqual(StockBalance.objects.get(pk=balance.pk).on_hand, 8)

    def test_pending_orders_require_available_stock(self):
        order, _ = upsert_external_order(self.payload, owner_id=self.user.pk)
        self.client.force_login(self.user)
        self.assertContains(self.client.get(reverse("orders")), "posting-1")
        StockBalance.objects.filter(item__sku="SKU-1").update(on_hand=0)
        self.assertNotContains(self.client.get(reverse("orders")), "posting-1")
        self.assertContains(self.client.get(reverse("orders"), {"status": "all"}), "posting-1")
        record_inbound(warehouse_id=self.a.pk, sku="SKU-1", quantity=1, operator=self.user)
        self.assertContains(self.client.get(reverse("orders")), "posting-1")
        self.a.is_active = False
        self.a.save(update_fields=["is_active"])
        self.assertNotContains(self.client.get(reverse("orders")), "posting-1")

    def test_orders_show_order_time_after_order_number(self):
        payload = {**self.payload, "ordered_at": "2026-11-15T02:30:00Z"}
        upsert_external_order(payload, owner_id=self.user.pk)
        self.client.force_login(self.user)
        response = self.client.get(reverse("orders"))
        self.assertContains(response, "posting-1</a> · 下单时间 2026-11-15 10:30")

    def test_order_can_resume_after_temporarily_skipping(self):
        order, _ = upsert_external_order(self.payload, owner_id=self.user.pk)
        line = order.lines.get()
        self.client.force_login(self.user)
        self.assertRedirects(self.client.post(reverse("skip_order_line", args=[line.pk])), reverse("orders") + "?status=paused")
        line.refresh_from_db()
        self.assertTrue(line.is_skipped)
        paused_page = self.client.get(reverse("orders"), {"status": "paused"})
        self.assertContains(paused_page, "暂不处理")
        self.assertContains(paused_page, "继续处理")
        self.assertNotContains(self.client.get(reverse("orders"), {"status": "closed"}), "posting-1")
        self.assertRedirects(self.client.post(reverse("resume_order_line", args=[line.pk])), reverse("orders"))
        line.refresh_from_db()
        self.assertFalse(line.is_skipped)
        self.assertContains(self.client.get(reverse("orders")), "有货")

    def test_delete_warehouse_keeps_stock_and_movement_history_safe(self):
        self.client.force_login(self.user)
        empty = Warehouse.objects.create(owner=self.user, code="EMPTY", name="空仓")
        self.assertEqual(self.client.get(reverse("delete_warehouse", args=[empty.pk])).status_code, 405)
        self.assertRedirects(self.client.post(reverse("delete_warehouse", args=[empty.pk])), reverse("warehouses"))
        self.assertFalse(Warehouse.objects.filter(pk=empty.pk).exists())

        blocked = self.client.post(reverse("delete_warehouse", args=[self.a.pk]), follow=True)
        self.assertContains(blocked, "仓库仍有库存")
        self.a.refresh_from_db()
        self.assertTrue(self.a.is_active)

        adjust_stock(warehouse_id=self.b.pk, sku="SKU-1", new_quantity="0", note="清空库存", operator=self.user)
        movement_count = StockMovement.objects.filter(warehouse=self.b).count()
        self.assertRedirects(self.client.post(reverse("delete_warehouse", args=[self.b.pk])), reverse("warehouses"))
        self.b.refresh_from_db()
        self.assertFalse(self.b.is_active)
        self.assertEqual(StockMovement.objects.filter(warehouse=self.b).count(), movement_count)
        self.assertNotContains(self.client.get(reverse("warehouses")), "义乌仓")

    @patch.dict(os.environ, {"STOCK_ERP_API_KEY": "test-key"})
    def test_catalog_api_requires_key_and_lists_zero_stock_items(self):
        StockItem.objects.create(owner=self.user, sku="ZERO-1", name="无库存商品")
        self.assertEqual(self.client.get(reverse("catalog_api")).status_code, 401)
        self.assertEqual(self.client.get(reverse("catalog_api"), HTTP_X_STOCK_KEY="test-key").status_code, 403)
        response = self.client.get(reverse("catalog_api"), HTTP_X_STOCK_KEY="test-key", HTTP_X_STOCK_USER_ID=str(self.user.pk))
        self.assertEqual(response.status_code, 200)
        items = {item["sku"]: item for item in response.json()["items"]}
        self.assertEqual(items["ZERO-1"]["warehouses"], [])
        self.assertEqual(len(items["SKU-1"]["warehouses"]), 2)

    @patch.dict(os.environ, {"STOCK_ERP_API_KEY": "test-key"})
    def test_erp_login_grant_is_signed_and_single_use(self):
        state = "erp-signed-state"
        return_url = "http://localhost:3000/inventory?tab=warehouse"
        signature = hmac.new(b"test-key", f"{state}|{return_url}".encode(), hashlib.sha256).hexdigest()
        connect_url = reverse("erp_connect")
        params = {"state": state, "return_url": return_url, "signature": signature}
        login_redirect = self.client.get(connect_url, params)
        self.assertEqual(login_redirect.status_code, 302)
        login_response = self.client.post(login_redirect["Location"], {
            "username": "warehouse", "password": "test-password",
        })
        self.assertEqual(login_response.status_code, 302)
        self.assertIn("/erp/connect/", login_response["Location"])
        bad = self.client.get(connect_url, {**params, "signature": "wrong"})
        self.assertEqual(bad.status_code, 403)
        bad_origin = "https://attacker.example/inventory?tab=warehouse"
        bad_signature = hmac.new(b"test-key", f"{state}|{bad_origin}".encode(), hashlib.sha256).hexdigest()
        self.assertEqual(self.client.get(connect_url, {**params, "return_url": bad_origin, "signature": bad_signature}).status_code, 403)
        response = self.client.get(connect_url, params)
        self.assertEqual(response.status_code, 302)
        callback = urlsplit(response["Location"])
        self.assertEqual(callback.netloc, "localhost:3000")
        code = parse_qs(callback.query)["stock_code"][0]
        payload = json.dumps({"state": state, "code": code})
        exchange_url = reverse("erp_link_exchange")
        first = self.client.post(exchange_url, payload, content_type="application/json", HTTP_X_STOCK_KEY="test-key")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()["user_id"], self.user.pk)
        self.assertEqual(self.client.post(exchange_url, payload, content_type="application/json", HTTP_X_STOCK_KEY="test-key").status_code, 400)

        settings_return_url = "http://localhost:3000/stores#stock-authorization"
        settings_signature = hmac.new(b"test-key", f"{state}|{settings_return_url}".encode(), hashlib.sha256).hexdigest()
        settings_redirect = self.client.get(connect_url, {
            "state": state, "return_url": settings_return_url, "signature": settings_signature,
        })
        self.assertEqual(settings_redirect.status_code, 302)
        settings_callback = urlsplit(settings_redirect["Location"])
        self.assertEqual(settings_callback.path, "/stores")
        self.assertEqual(settings_callback.fragment, "stock-authorization")
        self.assertIn("stock_code", parse_qs(settings_callback.query))

    def test_multiple_warehouses_can_fulfill_one_order_without_double_deducting(self):
        order, created = upsert_external_order(self.payload, owner_id=self.user.pk)
        self.assertTrue(created)
        line = order.lines.get()
        first_id = uuid.uuid4()
        first = record_outbound(line_id=line.id, warehouse_id=self.a.id, quantity=3, tracking_number='YT123', operator=self.user, operation_id=first_id)
        duplicate = record_outbound(line_id=line.id, warehouse_id=self.a.id, quantity=3, tracking_number='YT123', operator=self.user, operation_id=first_id)
        self.assertEqual(first.id, duplicate.id)
        with self.assertRaises(StockError):
            record_outbound(line_id=line.id, warehouse_id=self.b.id, quantity=1, tracking_number='YT123', operator=self.user, operation_id=first_id)
        record_outbound(line_id=line.id, warehouse_id=self.b.id, quantity=2, tracking_number='YT124', operator=self.user, operation_id=uuid.uuid4())
        line.refresh_from_db()
        self.assertEqual(line.remaining_quantity, 0)
        self.assertEqual(StockBalance.objects.get(warehouse=self.a, item__sku="SKU-1").on_hand, 0)
        self.assertEqual(StockBalance.objects.get(warehouse=self.b, item__sku="SKU-1").on_hand, 2)
        self.assertEqual(StockMovement.objects.filter(movement_type=StockMovement.Type.OUTBOUND).count(), 2)
        with self.assertRaises(StockError):
            record_outbound(line_id=line.id, warehouse_id=self.b.id, quantity=1, tracking_number='YT125', operator=self.user, operation_id=uuid.uuid4())

    def test_outbound_requires_real_tracking_and_retries_erp_callback(self):
        order, _ = upsert_external_order(self.payload, owner_id=self.user.pk)
        line = order.lines.get()
        with self.assertRaises(StockError):
            record_outbound(line_id=line.id, warehouse_id=self.a.id, quantity=1, tracking_number='', operator=self.user, operation_id=uuid.uuid4())
        movement = record_outbound(line_id=line.id, warehouse_id=self.a.id, quantity=1, tracking_number='YT123', operator=self.user, operation_id=uuid.uuid4())
        with patch.dict(os.environ, {'STOCK_ERP_CALLBACK_URL': 'http://erp.test/api/orders/stock-outbound', 'STOCK_ERP_API_KEY': 'test-key'}):
            with patch('stock.erp_callback.request.urlopen', side_effect=OSError('offline')):
                self.assertFalse(send_outbound_callback(movement.id))
            movement.refresh_from_db()
            self.assertIsNone(movement.erp_callback_sent_at)
            self.assertEqual(movement.erp_callback_attempts, 1)
            http_error = HTTPError('http://erp.test/api/orders/stock-outbound', 404, 'Not Found', {},
                                   BytesIO(b'{"detail":"ERP order missing"}'))
            with patch('stock.erp_callback.request.urlopen', side_effect=http_error):
                self.assertFalse(send_outbound_callback(movement.id))
            movement.refresh_from_db()
            self.assertIn('ERP order missing', movement.erp_callback_error)
            response = MagicMock()
            response.__enter__.return_value.status = 200
            response.__enter__.return_value.read.return_value = b'<html>proxy page</html>'
            with patch('stock.erp_callback.request.urlopen', return_value=response):
                self.assertFalse(send_outbound_callback(movement.id))
            movement.refresh_from_db()
            self.assertIsNone(movement.erp_callback_sent_at)
            self.assertIn('有效 JSON', movement.erp_callback_error)
            response.__enter__.return_value.read.return_value = b'{"id": 42, "created": true}'
            with patch('stock.erp_callback.request.urlopen', return_value=response) as outgoing:
                self.assertTrue(send_outbound_callback(movement.id))
                payload = json.loads(outgoing.call_args.args[0].data)
                self.assertEqual(payload['tracking_number'], 'YT123')
                self.assertEqual(payload['operation_id'], str(movement.operation_id))
                self.assertEqual(outgoing.call_args.args[0].get_header('X-stock-user-id'), str(self.user.pk))
            self.assertTrue(send_outbound_callback(movement.id))
            self.assertEqual(outgoing.call_count, 1)
            with patch('stock.erp_callback.request.urlopen', side_effect=OSError('retry failed')):
                self.assertFalse(send_outbound_callback(movement.id, force=True))
            movement.refresh_from_db()
            self.assertIsNone(movement.erp_callback_sent_at)
            self.assertIn('retry failed', movement.erp_callback_error)

    def test_failed_callback_has_persistent_warning_and_movement_status(self):
        order, _ = upsert_external_order(self.payload, owner_id=self.user.pk)
        self.client.force_login(self.user)
        with patch.dict(os.environ, {'STOCK_ERP_CALLBACK_URL': 'http://erp.test/api/orders/stock-outbound', 'STOCK_ERP_API_KEY': 'test-key'}):
            with patch('stock.erp_callback.request.urlopen', side_effect=OSError('offline')):
                response = self.client.post(reverse('outbound', args=[order.lines.get().pk]), {
                    'warehouse_id': self.a.pk, 'quantity': 1, 'tracking_number': 'YT123',
                    'operation_id': str(uuid.uuid4()),
                }, follow=True)
        self.assertContains(response, 'ERP 回填失败')
        self.assertContains(response, 'ERP 回填失败 <span>1</span>', html=True)
        movement = StockMovement.objects.get(movement_type=StockMovement.Type.OUTBOUND)
        self.assertIsNone(movement.erp_callback_sent_at)
        failed_page = self.client.get(reverse('movements'), {'callback': 'failed'})
        self.assertContains(failed_page, 'YT123')
        self.assertContains(failed_page, 'offline')
        self.assertContains(failed_page, '下次重试')
        response = MagicMock()
        response.__enter__.return_value.status = 200
        response.__enter__.return_value.read.return_value = b'{"id": 42, "created": false}'
        with patch.dict(os.environ, {'STOCK_ERP_CALLBACK_URL': 'http://erp.test/api/orders/stock-outbound', 'STOCK_ERP_API_KEY': 'test-key'}):
            with patch('stock.erp_callback.request.urlopen', return_value=response):
                retry = self.client.post(reverse('retry_outbound_callback', args=[movement.id]), follow=True)
        self.assertContains(retry, '已由 ERP 确认')
        self.assertNotContains(self.client.get(reverse('movements'), {'callback': 'failed'}), 'YT123')
        self.assertContains(self.client.get(reverse('movements'), {'callback': 'sent'}), '已回填')
        other = get_user_model().objects.create_user(username='other-callback', password='test-password', is_staff=True)
        self.client.force_login(other)
        self.assertEqual(self.client.post(reverse('retry_outbound_callback', args=[movement.id])).status_code, 404)

    def test_order_resync_does_not_reset_outbound_and_cancel_does_not_restore_stock(self):
        order, _ = upsert_external_order(self.payload, owner_id=self.user.pk)
        line = order.lines.get()
        record_outbound(line_id=line.id, warehouse_id=self.a.id, quantity=2, tracking_number='YT123', operator=self.user, operation_id=uuid.uuid4())
        _, created = upsert_external_order(self.payload, owner_id=self.user.pk)
        self.assertFalse(created)
        line.refresh_from_db()
        self.assertEqual(line.outbound_quantity, 2)
        self.payload["status"] = "cancelled"
        upsert_external_order(self.payload, owner_id=self.user.pk)
        with self.assertRaises(StockError):
            record_outbound(line_id=line.id, warehouse_id=self.b.id, quantity=1, tracking_number='YT124', operator=self.user, operation_id=uuid.uuid4())
        self.assertEqual(StockBalance.objects.get(warehouse=self.a, item__sku="SKU-1").on_hand, 1)

    def test_failed_outbound_rolls_back_all_changes(self):
        order, _ = upsert_external_order(self.payload, owner_id=self.user.pk)
        line = order.lines.get()
        with self.assertRaises(StockError):
            record_outbound(line_id=line.id, warehouse_id=self.a.id, quantity=4, tracking_number='YT123', operator=self.user, operation_id=uuid.uuid4())
        line.refresh_from_db()
        self.assertEqual(line.outbound_quantity, 0)
        self.assertEqual(StockBalance.objects.get(warehouse=self.a, item__sku="SKU-1").on_hand, 3)

    def test_same_order_id_from_different_stores_is_distinct(self):
        first, _ = upsert_external_order(self.payload, owner_id=self.user.pk)
        self.payload["store_id"] = "19"
        second, _ = upsert_external_order(self.payload, owner_id=self.user.pk)
        self.assertNotEqual(first.id, second.id)

    def test_order_image_is_saved_without_product_name(self):
        self.payload["items"][0]["image_url"] = "https://example.test/main.jpg"
        order, _ = upsert_external_order(self.payload, owner_id=self.user.pk)
        self.assertEqual(order.lines.get().image_url, "https://example.test/main.jpg")
        self.assertNotIn("product_name", [field.name for field in OrderLine._meta.fields])
        self.client.force_login(self.user)
        order_page = self.client.get(reverse("orders"))
        self.assertContains(order_page, 'data-order-image="https://example.test/main.jpg"')
        self.assertNotContains(order_page, "测试商品")
        dashboard = self.client.get(reverse("dashboard"))
        self.assertContains(dashboard, 'data-order-image="https://example.test/main.jpg"', count=1)
        self.assertContains(dashboard, 'id="order-image-preview"', count=1)
        html = dashboard.content.decode()
        self.assertLess(html.index('data-order-image='), html.index('<b>posting-1</b>'))
        self.payload["version"] = 1
        self.payload["items"][0]["image_url"] = "javascript:alert(1)"
        upsert_external_order(self.payload, owner_id=self.user.pk)
        self.assertEqual(order.lines.get().image_url, "")

    def test_duplicate_sku_rows_are_aggregated(self):
        self.payload["items"].append({"sku": "SKU-1", "quantity": 2})
        order, _ = upsert_external_order(self.payload, owner_id=self.user.pk)
        self.assertEqual(order.lines.get().quantity, 7)

    def test_erp_space_and_dash_skus_remain_distinct(self):
        record_inbound(warehouse_id=self.a.id, sku="品牌 型号", quantity=1, operator=self.user)
        record_inbound(warehouse_id=self.a.id, sku="品牌-型号", quantity=1, operator=self.user)
        self.assertTrue(StockItem.objects.filter(sku="品牌 型号").exists())
        self.assertTrue(StockItem.objects.filter(sku="品牌-型号").exists())

    def test_versioned_snapshot_rejects_stale_changes_and_preserves_outbound(self):
        self.payload["version"] = 1
        order, _ = upsert_external_order(self.payload, owner_id=self.user.pk)
        line = order.lines.get()
        record_outbound(line_id=line.id, warehouse_id=self.a.id, quantity=2, tracking_number='YT123', operator=self.user, operation_id=uuid.uuid4())
        self.payload["version"] = 2
        self.payload["status"] = "cancelled"
        upsert_external_order(self.payload, owner_id=self.user.pk)
        self.payload["version"] = 1
        self.payload["status"] = "open"
        with self.assertRaises(StockError):
            upsert_external_order(self.payload, owner_id=self.user.pk)
        order.refresh_from_db()
        line.refresh_from_db()
        self.assertEqual(order.status, "cancelled")
        self.assertEqual(order.snapshot_version, 2)
        self.assertEqual(line.outbound_quantity, 2)

    @patch.dict(os.environ, {"STOCK_ERP_API_KEY": "test-key"})
    def test_partial_order_label_and_replenishment_preserve_outbound(self):
        from .notifications import _message_for_order
        self.payload.update(version=1, order_sku_count=3, matched_sku_count=2)
        for _ in range(2):
            response = self.client.post(reverse("order_webhook"), data=json.dumps(self.payload),
                                        content_type="application/json", HTTP_X_STOCK_KEY="test-key",
                                        HTTP_X_STOCK_USER_ID=str(self.user.pk))
            self.assertEqual(response.status_code, 200)
        order = ExternalOrder.objects.get()
        label = "多 SKU · 部分备货（2/3）"
        self.assertIn(label, _message_for_order(order))
        self.client.force_login(self.user)
        for page in ("orders", "dashboard"):
            self.assertContains(self.client.get(reverse(page)), label)
        line = order.lines.get()
        record_outbound(line_id=line.pk, warehouse_id=self.a.pk, quantity=2, tracking_number="YT123",
                        operator=self.user, operation_id=uuid.uuid4())
        self.payload.update(version=2, matched_sku_count=3)
        self.payload["items"].append({"sku": "SKU-2", "quantity": 1})
        updated, created = upsert_external_order(self.payload, owner_id=self.user.pk)
        self.assertFalse(created)
        self.assertEqual(updated.stock_scope_label, "多 SKU")
        self.assertNotContains(self.client.get(reverse("orders")), label)
        line.refresh_from_db()
        self.assertEqual((line.outbound_quantity, line.remaining_quantity), (2, 3))

    def test_partial_order_overview_is_read_only_and_owner_scoped(self):
        self.payload.update(version=1, order_sku_count=2, matched_sku_count=1, original_items=[
            {"sku": "ERP-1", "quantity": 5, "name": "已匹配商品", "matched": True},
            {"sku": "ERP-2", "quantity": 3, "name": "外部商品", "matched": False,
             "image_url": "javascript:alert(1)", "private": "not stored"},
        ])
        order, _ = upsert_external_order(self.payload, owner_id=self.user.pk)
        self.assertEqual(order.lines.count(), 1)
        self.assertFalse(StockItem.objects.filter(sku="ERP-2").exists())
        self.assertNotIn("private", order.original_items[1])
        self.assertEqual(order.original_items[1]["image_url"], "")
        self.client.force_login(self.user)
        target = reverse("order_detail", args=[order.pk])
        for page in ("dashboard", "orders"):
            self.assertContains(self.client.get(reverse(page)), f'href="{target}"')
        detail = self.client.get(target)
        self.assertContains(detail, "外部商品")
        self.assertContains(detail, "共 8 件")
        self.assertContains(detail, "未匹配")
        self.assertContains(detail, 'class="outbound-form"', count=1)
        self.assertNotContains(detail, 'data-sku="ERP-2"')
        self.assertNotContains(detail, 'data-live-search')
        other = get_user_model().objects.create_user(username="other", is_staff=True)
        self.client.force_login(other)
        self.assertEqual(self.client.get(target).status_code, 404)

    def test_partial_summary_follows_snapshot_version_and_validates_counts(self):
        self.payload.update(version=1, order_sku_count=2, matched_sku_count=1)
        order, _ = upsert_external_order(self.payload, owner_id=self.user.pk)
        self.client.force_login(self.user)
        url = reverse("order_detail", args=[order.pk])
        self.assertContains(self.client.get(url), "尚未同步整单明细")
        rows = [{"sku": "SKU-1", "quantity": 5, "matched": True}, {"sku": "OTHER", "quantity": 1, "matched": False}]
        for invalid in [None, rows[:1], rows + [rows[0]], [rows[0], rows[0]], [rows[0], dict(rows[1], matched="false")]]:
            with self.assertRaises(StockError):
                upsert_external_order(dict(self.payload, version=2, original_items=invalid), owner_id=self.user.pk)
        upsert_external_order(dict(self.payload, original_items=rows), owner_id=self.user.pk)
        order.refresh_from_db()
        self.assertFalse(order.original_items)
        upsert_external_order(dict(self.payload, version=2, original_items=rows), owner_id=self.user.pk)
        self.assertContains(self.client.get(url), "OTHER")
        upsert_external_order(dict(self.payload, version=3, matched_sku_count=2), owner_id=self.user.pk)
        order.refresh_from_db()
        self.assertFalse(order.original_items)

    @patch("stock.views.send_outbound_callback", return_value=True)
    def test_dashboard_targets_one_order_and_actions_stay_there(self, callback):
        order, _ = upsert_external_order(self.payload, owner_id=self.user.pk)
        line = order.lines.get()
        upsert_external_order(dict(self.payload, store_id="19", store_name="另一家店"), owner_id=self.user.pk)
        upsert_external_order(dict(self.payload, order_id="posting-10"), owner_id=self.user.pk)
        self.client.force_login(self.user)
        url = reverse("order_detail", args=[order.pk])
        dashboard = self.client.get(reverse("dashboard"))
        self.assertContains(dashboard, f'href="{url}#line-{line.pk}">去出库')
        self.assertContains(dashboard, f'href="{url}"><b>posting-1</b>')
        self.assertContains(dashboard, 'class="pending-order"', count=3)
        self.assertNotContains(dashboard, 'class="pill order-scope')
        self.assertContains(self.client.get(reverse("orders")), f'href="{url}">posting-1</a>')
        response = self.client.get(url)
        self.assertNotContains(response, "另一家店")
        self.assertNotContains(response, "posting-10")
        self.assertEqual([row.pk for row in response.context["lines"]], [line.pk])
        data = {"detail_id": order.pk}
        for action in ("skip_order_line", "resume_order_line"):
            self.assertRedirects(self.client.post(reverse(action, args=[line.pk]), data), url)
        data.update(warehouse_id=self.a.pk, quantity=1, tracking_number="TEST", operation_id=uuid.uuid4())
        self.assertRedirects(self.client.post(reverse("outbound", args=[line.pk]), data), url)
        self.assertContains(self.client.get(url), "已出库 <strong>1</strong>")
        callback.assert_called_once()

    def test_dashboard_groups_all_pending_skus_and_limits_by_order(self):
        self.client.force_login(self.user)
        record_inbound(warehouse_id=self.a.pk, sku="SKU-2", quantity=4, operator=self.user)
        for index in range(9):
            payload = dict(self.payload, order_id=f"FULL-{index}", order_sku_count=2, matched_sku_count=2,
                           items=[{"sku": "SKU-1", "quantity": 1, "image_url": "https://example.test/1.jpg"},
                                  {"sku": "SKU-2", "quantity": 3}])
            latest, _ = upsert_external_order(payload, owner_id=self.user.pk)
        dashboard = self.client.get(reverse("dashboard"))
        self.assertEqual(dashboard.context["pending_order_count"], 9)
        self.assertEqual(dashboard.context["pending_count"], 18)
        self.assertContains(dashboard, "去出库", count=8)
        self.assertContains(dashboard, "多 SKU", count=8)
        self.assertContains(dashboard, "FULL-8", count=1)
        self.assertNotContains(dashboard, "FULL-0")
        self.assertContains(dashboard, 'class="pending-product"', count=16)
        self.assertContains(dashboard, 'data-order-image="https://example.test/1.jpg"', count=8)
        self.assertContains(dashboard, 'class="order-photo-empty"', count=8)
        url = reverse("order_detail", args=[latest.pk])
        self.assertContains(dashboard, f'class="pill order-scope" href="{url}"')
        for line in latest.lines.all():
            self.assertContains(dashboard, f'href="{url}#line-{line.pk}">{line.sku}</a>')
        detail = self.client.get(url)
        self.assertNotContains(detail, "FULL-7")
        self.assertContains(detail, 'class="order-row"', count=2)

    def test_coverage_requires_a_valid_pair_and_is_optional_for_legacy_orders(self):
        for counts in ({"order_sku_count": 2}, {"matched_sku_count": 1},
                       {"order_sku_count": 2, "matched_sku_count": 3},
                       {"order_sku_count": 2, "matched_sku_count": True},
                       {"order_sku_count": 2, "matched_sku_count": 0}):
            with self.assertRaises(StockError):
                upsert_external_order({**self.payload, **counts}, owner_id=self.user.pk)
        order, _ = upsert_external_order(self.payload, owner_id=self.user.pk)
        self.assertEqual(order.stock_scope_label, "")

    def test_order_keeps_component_sources_separate_from_direct_units(self):
        from .notifications import _message_for_order
        part = {"parent_sku": "KIT-1", "component_sku": "PART-A", "parent_quantity": 2,
                "units_per_bundle": 2, "quantity": 4}
        self.payload.update(version=1, items=[
            {"sku": "SKU-1", "quantity": 4, "bundle_components": [part]},
            {"sku": "SKU-1", "quantity": 1},
        ])
        with patch.dict(os.environ, {"STOCK_ERP_API_KEY": "test-key"}):
            response = self.client.post(reverse("order_webhook"), data=json.dumps(self.payload),
                                        content_type="application/json", HTTP_X_STOCK_KEY="test-key",
                                        HTTP_X_STOCK_USER_ID=str(self.user.pk))
        self.assertEqual(response.status_code, 200)
        order = ExternalOrder.objects.get(pk=response.json()["id"])
        line = order.lines.get()
        self.assertEqual((line.quantity, line.direct_quantity, line.remaining_quantity), (5, 1, 5))
        self.assertEqual(line.bundle_components, [part])
        self.assertIn("组合子件 PART-A · 来自 KIT-1", _message_for_order(order))
        self.client.force_login(self.user)
        response = self.client.get(reverse("orders"))
        self.assertContains(response, "含组合子件")
        self.assertContains(response, "组合 KIT-1 · 子件 PART-A · 2 套 × 2 件 = 4 件")
        self.assertContains(response, "另有单独下单 1 件")
        self.payload.update(version=2, items=[{"sku": "SKU-1", "quantity": 5}])
        upsert_external_order(self.payload, owner_id=self.user.pk)
        line.refresh_from_db()
        self.assertEqual(line.bundle_components, [])

    def test_invalid_component_quantity_rejected_before_order_write(self):
        part = {"parent_sku": "KIT-1", "component_sku": "A", "parent_quantity": 2, "units_per_bundle": 2, "quantity": 4}
        for parts in ([dict(part, quantity=3)], [part, part], [None], {}):
            self.payload["items"][0]["bundle_components"] = parts
            with self.assertRaises(StockError):
                upsert_external_order(self.payload, owner_id=self.user.pk)
        self.assertFalse(ExternalOrder.objects.exists())

    def test_webhook_requires_configured_key(self):
        with patch.dict(os.environ, {"STOCK_ERP_API_KEY": "test-key"}):
            response = self.client.post(reverse("order_webhook"), data=json.dumps(self.payload), content_type="application/json")
            self.assertEqual(response.status_code, 401)
            response = self.client.post(
                reverse("order_webhook"), data=json.dumps(self.payload), content_type="application/json",
                HTTP_X_STOCK_KEY="test-key",
            )
            self.assertEqual(response.status_code, 403)
            response = self.client.post(
                reverse("order_webhook"), data=json.dumps(self.payload), content_type="application/json",
                HTTP_X_STOCK_KEY="test-key", HTTP_X_STOCK_USER_ID=str(self.user.pk),
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(ExternalOrder.objects.count(), 1)

    def test_matched_order_queues_one_alert_and_repeated_sync_does_not_duplicate_it(self):
        order, _ = upsert_external_order(self.payload, owner_id=self.user.pk)
        self.assertEqual(OrderAlert.objects.filter(order=order).count(), 1)
        with patch.dict(os.environ, {"STOCK_FEISHU_WEBHOOK": "https://example.test/bot"}):
            with patch("stock.notifications._send_feishu") as send:
                self.assertEqual(dispatch_pending_alerts(), 1)
                self.assertEqual(dispatch_pending_alerts(), 0)
                self.assertEqual(send.call_count, 1)
        upsert_external_order(self.payload, owner_id=self.user.pk)
        self.assertEqual(OrderAlert.objects.filter(order=order).count(), 1)
        self.assertEqual(OrderAlert.objects.get(order=order).status, OrderAlert.Status.SENT)

    def test_opening_import_accepts_excel_and_refuses_duplicate(self):
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(["仓库编码", "货号", "数量", "商品名称"])
        sheet.append(["A", "SKU-NEW", 6, "新商品"])
        output = BytesIO()
        workbook.save(output)
        data = output.getvalue()
        upload = SimpleUploadedFile("opening.xlsx", data)
        self.assertEqual(import_opening_stock(upload, self.user), 1)
        self.assertEqual(StockBalance.objects.get(warehouse=self.a, item__sku="SKU-NEW").on_hand, 6)
        with self.assertRaises(StockError):
            import_opening_stock(SimpleUploadedFile("opening.xlsx", data), self.user)
        self.assertEqual(StockBalance.objects.get(warehouse=self.a, item__sku="SKU-NEW").on_hand, 6)

    def test_alert_failure_remains_pending_for_retry(self):
        order, _ = upsert_external_order(self.payload, owner_id=self.user.pk)
        with patch.dict(os.environ, {"STOCK_FEISHU_WEBHOOK": "https://example.test/bot"}):
            with patch("stock.notifications._send_feishu", side_effect=RuntimeError("暂时失败")):
                self.assertEqual(dispatch_pending_alerts(), 0)
        alert = OrderAlert.objects.get(order=order)
        self.assertEqual(alert.status, OrderAlert.Status.PENDING)
        self.assertEqual(alert.attempts, 1)
        self.assertIsNotNone(alert.next_attempt_at)

    def test_pages_require_staff_login(self):
        self.assertEqual(self.client.get(reverse("inventory")).status_code, 302)
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse("inventory")).status_code, 200)
        self.assertEqual(self.client.get(reverse("orders")).status_code, 200)
        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 200)

    def test_registration_requires_staff_approval_before_login(self):
        self.assertContains(self.client.get(reverse("login")), "申请注册")
        response = self.client.post(reverse("register"), {
            "username": "new-operator", "password1": "WarehousePass-2026!", "password2": "WarehousePass-2026!",
        })
        self.assertRedirects(response, reverse("login"))
        registered = get_user_model().objects.get(username="new-operator")
        self.assertFalse(registered.is_staff)
        response = self.client.post(reverse("login"), {
            "username": "new-operator", "password": "WarehousePass-2026!",
        })
        self.assertContains(response, "等待管理员审核")
        registered.is_staff = True
        registered.save(update_fields=["is_staff"])
        response = self.client.post(reverse("login"), {
            "username": "new-operator", "password": "WarehousePass-2026!",
        })
        self.assertRedirects(response, reverse("dashboard"))


class AccountIsolationTests(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.user_a = users.create_user(username="stock-a", password="test-password", is_staff=True)
        self.user_b = users.create_user(username="stock-b", password="test-password", is_staff=True)
        self.admin = users.create_superuser(username="stock-admin", password="test-password")
        self.warehouse_a = Warehouse.objects.create(owner=self.user_a, code="W", name="A 独立仓")
        self.warehouse_b = Warehouse.objects.create(owner=self.user_b, code="W", name="B 独立仓")
        record_inbound(warehouse_id=self.warehouse_a.pk, sku="ONLY-A", quantity=3, operator=self.user_a)
        record_inbound(warehouse_id=self.warehouse_b.pk, sku="ONLY-B", quantity=5, operator=self.user_b)
        self.payload = {
            "platform": "ozon", "store_id": "same-store", "store_name": "测试店铺",
            "order_id": "same-order", "status": "open",
            "items": [{"sku": "ONLY-B", "quantity": 1}],
        }
        self.order_b, _ = upsert_external_order(self.payload, owner_id=self.user_b.pk)

    def test_dashboard_stock_value_uses_current_account_balances(self):
        own_balance = StockBalance.objects.get(warehouse=self.warehouse_a)
        own_balance.avg_unit_cost = Decimal("12.3456")
        own_balance.save(update_fields=["avg_unit_cost"])
        foreign_balance = StockBalance.objects.get(warehouse=self.warehouse_b)
        foreign_balance.avg_unit_cost = Decimal("99.0000")
        foreign_balance.save(update_fields=["avg_unit_cost"])
        record_inbound(warehouse_id=self.warehouse_a.pk, sku="NO-COST", quantity=2, operator=self.user_a)

        self.client.force_login(self.user_a)
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.context["stock_value"], Decimal("37.0368"))
        self.assertContains(response, "现有库存价值")
        self.assertContains(response, "¥37.04")

    def test_staff_pages_and_writes_are_scoped_to_account(self):
        self.client.force_login(self.user_a)
        for page in ("dashboard", "warehouses", "inventory", "movements", "orders"):
            response = self.client.get(reverse(page))
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, "B 独立仓")
            self.assertNotContains(response, "ONLY-B")
        self.assertEqual(self.client.get(reverse("inventory")).context["balances"].count(), 1)
        self.assertEqual(self.client.post(reverse("inbound"), {
            "warehouse_id": self.warehouse_b.pk, "sku": "ONLY-B", "quantity": 1,
        }).status_code, 302)
        self.assertEqual(StockBalance.objects.get(warehouse=self.warehouse_b).on_hand, 5)
        foreign_balance = StockBalance.objects.get(warehouse=self.warehouse_b)
        self.assertEqual(self.client.post(reverse("edit_inventory_quantity", args=[foreign_balance.pk]), {
            "expected_quantity": "5", "new_quantity": "0",
        }).status_code, 404)
        self.assertEqual(self.client.post(reverse("update_inventory_note", args=[foreign_balance.pk]), {
            "note": "越权修改",
        }).status_code, 404)
        self.assertEqual(self.client.post(reverse("update_inventory_expiry", args=[foreign_balance.pk]), {
            "expires_on": "2026-12-31",
        }).status_code, 404)
        foreign_balance.refresh_from_db()
        self.assertEqual(foreign_balance.on_hand, 5)
        self.assertEqual(self.client.post(reverse("delete_warehouse", args=[self.warehouse_b.pk])).status_code, 404)
        self.warehouse_b.refresh_from_db()
        self.assertTrue(self.warehouse_b.is_active)
        self.assertEqual(self.client.post(reverse("skip_order_line", args=[self.order_b.lines.get().pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse("resume_order_line", args=[self.order_b.lines.get().pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse("outbound", args=[self.order_b.lines.get().pk]), {
            "warehouse_id": self.warehouse_b.pk, "quantity": 1,
            "tracking_number": "YT123", "operation_id": str(uuid.uuid4()),
        }).status_code, 302)
        self.assertEqual(StockBalance.objects.get(warehouse=self.warehouse_b).on_hand, 5)

    def test_same_sku_has_separate_names_and_balances(self):
        record_inbound(warehouse_id=self.warehouse_a.pk, sku="SHARED-SKU", quantity=2,
                       product_name="A 的商品", operator=self.user_a)
        record_inbound(warehouse_id=self.warehouse_b.pk, sku="SHARED-SKU", quantity=7,
                       product_name="B 的商品", operator=self.user_b)
        self.assertEqual(StockItem.objects.get(owner=self.user_a, sku="SHARED-SKU").name, "A 的商品")
        self.assertEqual(StockItem.objects.get(owner=self.user_b, sku="SHARED-SKU").name, "B 的商品")
        self.client.force_login(self.user_a)
        response = self.client.get(reverse("inventory"))
        self.assertContains(response, "A 的商品")
        self.assertNotContains(response, "B 的商品")

    def test_unowned_warehouse_can_be_assigned_after_review(self):
        orphan = Warehouse.objects.create(code="LEGACY", name="历史仓")
        output = StringIO()
        call_command("assign_legacy_owner", "--list", stdout=output)
        self.assertIn(f"warehouse {orphan.pk}", output.getvalue())
        call_command("assign_legacy_owner", "--user", self.user_a.username,
                     "--warehouse", str(orphan.pk), stdout=StringIO())
        orphan.refresh_from_db()
        self.assertEqual(orphan.owner_id, self.user_a.pk)

    @patch.dict(os.environ, {"STOCK_ERP_API_KEY": "test-key"})
    def test_erp_api_uses_bound_account(self):
        response = self.client.get(reverse("catalog_api"),
            HTTP_X_STOCK_KEY="test-key", HTTP_X_STOCK_USER_ID=str(self.user_a.pk))
        self.assertEqual([item["sku"] for item in response.json()["items"]], ["ONLY-A"])
        response = self.client.post(reverse("order_webhook"), json.dumps(self.payload),
            content_type="application/json", HTTP_X_STOCK_KEY="test-key",
            HTTP_X_STOCK_USER_ID=str(self.user_a.pk))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(ExternalOrder.objects.filter(external_order_id="same-order").count(), 2)
        self.assertEqual(ExternalOrder.objects.get(owner=self.user_a).owner_id, self.user_a.pk)
        admin_catalog = self.client.get(reverse("catalog_api"),
            HTTP_X_STOCK_KEY="test-key", HTTP_X_STOCK_USER_ID=str(self.admin.pk))
        self.assertEqual(admin_catalog.status_code, 200)
        self.assertEqual(admin_catalog.json()["items"], [])

    def test_administrator_sees_own_stock_and_can_manage_accounts(self):
        own_warehouse = Warehouse.objects.create(owner=self.admin, code="W", name="管理员个人仓")
        record_inbound(warehouse_id=own_warehouse.pk, sku="ADMIN-ONLY", quantity=1, operator=self.admin)
        self.client.force_login(self.admin)
        for page in ("dashboard", "warehouses", "inventory", "orders", "movements"):
            response = self.client.get(reverse(page))
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, "A 独立仓")
            self.assertNotContains(response, "B 独立仓")
        self.assertContains(self.client.get(reverse("inventory")), "ADMIN-ONLY")
        self.assertEqual(self.client.get(reverse("stock_admin_users")).status_code, 200)


class LegacyOwnerMigrationTests(TransactionTestCase):
    def test_shared_historical_sku_is_split_by_first_inbound_operator(self):
        old = [("stock", "0005_outbound_tracking_callback")]
        new = [("stock", "0006_remove_externalorder_unique_external_order_and_more")]
        executor = MigrationExecutor(connection)
        executor.migrate(old)
        try:
            apps = executor.loader.project_state(old).apps
            user_a = get_user_model().objects.create_user(username="legacy-a")
            user_b = get_user_model().objects.create_user(username="legacy-b")
            warehouse_model = apps.get_model("stock", "Warehouse")
            item_model = apps.get_model("stock", "StockItem")
            balance_model = apps.get_model("stock", "StockBalance")
            movement_model = apps.get_model("stock", "StockMovement")
            warehouse_a = warehouse_model.objects.create(code="A", name="A")
            warehouse_b = warehouse_model.objects.create(code="B", name="B")
            item = item_model.objects.create(sku="SHARED", name="旧商品")
            for warehouse, user in ((warehouse_a, user_a), (warehouse_b, user_b)):
                balance_model.objects.create(warehouse=warehouse, item=item, on_hand=2)
                movement_model.objects.create(
                    warehouse=warehouse, item=item, operator_id=user.pk,
                    movement_type="inbound", quantity_change=2,
                    before_quantity=0, after_quantity=2,
                )
            executor = MigrationExecutor(connection)
            executor.migrate(new)
            apps = executor.loader.project_state(new).apps
            warehouses = apps.get_model("stock", "Warehouse")
            items = apps.get_model("stock", "StockItem")
            balances = apps.get_model("stock", "StockBalance")
            self.assertEqual(warehouses.objects.get(pk=warehouse_a.pk).owner_id, user_a.pk)
            self.assertEqual(warehouses.objects.get(pk=warehouse_b.pk).owner_id, user_b.pk)
            self.assertEqual(items.objects.filter(sku="SHARED").count(), 2)
            for warehouse, user in ((warehouse_a, user_a), (warehouse_b, user_b)):
                self.assertEqual(balances.objects.get(warehouse_id=warehouse.pk).item.owner_id, user.pk)
        finally:
            MigrationExecutor(connection).migrate(new)


class AdminReviewTests(TestCase):
    def setUp(self):
        self.admin_user = get_user_model().objects.create_superuser(username="admin-review", password="admin-test-password")
        self.pending = get_user_model().objects.create_user(username="pending-review", password="operator-test-password")
        self.url = reverse("stock_admin_users")

    def test_review_and_user_management_page_requires_user_admin_permission(self):
        self.assertRedirects(self.client.get(self.url), f"/admin/login/?next={self.url}")
        regular_member = get_user_model().objects.create_user(username="member", password="member-test-password", is_staff=True)
        self.client.force_login(regular_member)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.client.force_login(self.admin_user)
        response = self.client.get(self.url)
        self.assertContains(response, "待审核注册")
        self.assertContains(response, "全部用户")
        self.assertContains(response, "pending-review")
        self.assertContains(response, "stock/admin_users.css")
        self.assertNotContains(response, "仓库与订单")
        self.assertEqual(self.client.get("/admin/auth/user/").status_code, 404)
        self.assertEqual(self.client.get("/admin/stock/warehouse/").status_code, 404)

    def test_approve_and_disable_user_access(self):
        self.client.force_login(self.admin_user)
        response = self.client.post(self.url, {"action": "approve", "user_id": self.pending.pk})
        self.assertRedirects(response, f"{self.url}#pending")
        self.pending.refresh_from_db()
        self.assertTrue(self.pending.is_staff)
        self.assertEqual(self.client.get(self.url).context["pending_page"].paginator.count, 0)

        self.client.post(self.url, {"action": "disable", "user_id": self.pending.pk})
        self.pending.refresh_from_db()
        self.assertFalse(self.pending.is_active)
        self.client.logout()
        self.assertContains(self.client.post(reverse("login"), {"username": "pending-review", "password": "operator-test-password"}), "账号已停用")
        self.client.force_login(self.admin_user)
        self.client.post(self.url, {"action": "enable", "user_id": self.pending.pk})
        self.pending.refresh_from_db()
        self.assertTrue(self.pending.is_active)

    def test_reject_and_reopen_registration(self):
        self.client.force_login(self.admin_user)
        self.client.post(self.url, {"action": "reject", "user_id": self.pending.pk})
        self.pending.refresh_from_db()
        self.assertFalse(self.pending.is_active)
        self.assertFalse(self.pending.is_staff)
        self.assertContains(self.client.get(self.url), "已拒绝")
        self.client.logout()
        self.assertContains(self.client.post(reverse("login"), {"username": "pending-review", "password": "operator-test-password"}), "注册申请未通过")
        self.client.force_login(self.admin_user)
        self.client.post(self.url, {"action": "reopen", "user_id": self.pending.pk})
        self.pending.refresh_from_db()
        self.assertTrue(self.pending.is_active)
        self.assertFalse(self.pending.is_staff)

    def test_cannot_change_administrator_account(self):
        self.client.force_login(self.admin_user)
        self.client.post(self.url, {"action": "disable", "user_id": self.admin_user.pk})
        self.admin_user.refresh_from_db()
        self.assertTrue(self.admin_user.is_active)
