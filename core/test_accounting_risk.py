from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import Invoice, LabOrder, OrderPayment, ReportAudit, TestReport


class AccountingDashboardRiskTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.sales = user_model.objects.create_user(username='risk-sales', password='password123')
        self.accounting = user_model.objects.create_user(username='risk-accounting', password='password123')
        self.sales.groups.add(Group.objects.get_or_create(name='销售')[0])
        self.accounting.groups.add(Group.objects.get_or_create(name='会计')[0])

    def order(self, order_no, *, total='1000.00', status=LabOrder.Status.REPORT_REVIEW, remark=''):
        return LabOrder.objects.create(
            order_no=order_no,
            customer_name='财务风险测试客户',
            project_name=order_no,
            test_demand='验证会计风险提醒',
            total_quote=Decimal(total),
            sale_user=self.sales,
            order_status=status,
            remark=remark,
        )

    def approved_report(self, order, *, approved_at):
        report = TestReport.objects.create(
            order=order,
            report_no=f'{order.order_no}-RPT',
            report_status=TestReport.Status.APPROVED,
        )
        ReportAudit.objects.create(
            report=report,
            audit_level=ReportAudit.Level.GENERAL_MANAGER,
            audit_user=self.sales,
            audit_result=ReportAudit.Result.APPROVED,
            audit_time=approved_at,
        )
        return report

    def dashboard(self, user):
        self.client.force_login(user)
        response = self.client.get(reverse('lims_dashboard'))
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_accounting_dashboard_only_shows_invoice_and_payment_overdue(self):
        now = timezone.now()
        invoice_overdue = self.order('RISK-INVOICE-OVERDUE', remark='加急')
        self.approved_report(invoice_overdue, approved_at=now - timedelta(days=16))

        payment_overdue = self.order('RISK-PAYMENT-OVERDUE', status=LabOrder.Status.INVOICED_CLOSED)
        payment_report = self.approved_report(payment_overdue, approved_at=now - timedelta(days=120))
        Invoice.objects.create(
            order=payment_overdue,
            report=payment_report,
            invoice_stage=Invoice.Stage.FINAL,
            invoice_no='RISK-PAYMENT-OVERDUE-INV',
            invoice_amount=payment_overdue.total_quote,
            invoice_date=now - timedelta(days=100),
        )
        OrderPayment.objects.create(order=payment_overdue, amount=Decimal('200.00'))

        generic_delivery_risk = self.order(
            'RISK-GENERIC-DELIVERY',
            status=LabOrder.Status.REVIEW_REJECTED,
            remark='加急',
        )
        generic_delivery_risk.expect_delivery_time = now - timedelta(days=3)
        generic_delivery_risk.save(update_fields=['expect_delivery_time'])

        data = self.dashboard(self.accounting)

        self.assertEqual(data['risk_mode'], 'accounting')
        self.assertEqual(data['risk_counts']['invoice_overdue'], 1)
        self.assertEqual(data['risk_counts']['payment_overdue'], 1)
        self.assertEqual(data['risk_counts']['urgent'], 0)
        self.assertEqual(data['risk_counts']['overdue'], 0)
        self.assertEqual(data['risk_counts']['rejected'], 0)
        self.assertEqual(
            {item['order_no'] for item in data['risk_orders']},
            {'RISK-INVOICE-OVERDUE', 'RISK-PAYMENT-OVERDUE'},
        )
        risk_by_order = {item['order_no']: item for item in data['risk_orders']}
        self.assertEqual(risk_by_order['RISK-INVOICE-OVERDUE']['finance_risk_type'], 'invoice_overdue')
        self.assertEqual(risk_by_order['RISK-PAYMENT-OVERDUE']['finance_risk_type'], 'payment_overdue')
        self.assertGreater(risk_by_order['RISK-PAYMENT-OVERDUE']['finance_risk_days_overdue'], 0)

    def test_accounting_risk_stops_after_full_payment_and_final_invoice(self):
        now = timezone.now()
        order = self.order('RISK-PAID')
        report = self.approved_report(order, approved_at=now - timedelta(days=120))
        Invoice.objects.create(
            order=order,
            report=report,
            invoice_stage=Invoice.Stage.FINAL,
            invoice_no='RISK-PAID-INV',
            invoice_amount=order.total_quote,
            invoice_date=now - timedelta(days=100),
        )
        OrderPayment.objects.create(order=order, amount=order.total_quote)

        data = self.dashboard(self.accounting)

        self.assertEqual(data['risk_counts']['invoice_overdue'], 0)
        self.assertEqual(data['risk_counts']['payment_overdue'], 0)
        self.assertNotIn('RISK-PAID', {item['order_no'] for item in data['risk_orders']})

    def test_non_accounting_dashboard_keeps_delivery_risk_categories(self):
        order = self.order('RISK-DELIVERY', status=LabOrder.Status.REVIEW_REJECTED, remark='加急')
        order.expect_delivery_time = timezone.now() - timedelta(days=1)
        order.save(update_fields=['expect_delivery_time'])

        data = self.dashboard(self.sales)

        self.assertEqual(data['risk_mode'], 'delivery')
        self.assertEqual(data['risk_counts']['urgent'], 1)
        self.assertEqual(data['risk_counts']['overdue'], 1)
        self.assertEqual(data['risk_counts']['rejected'], 1)
        self.assertEqual(data['risk_orders'][0]['order_no'], 'RISK-DELIVERY')
