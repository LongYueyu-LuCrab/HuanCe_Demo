from datetime import datetime, timedelta
from decimal import Decimal
from io import BytesIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db.models import Sum
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from .models import (
    BusinessReview,
    ChangeRequest,
    Experiment,
    Invoice,
    LabDevice,
    LabOrder,
    LabStaffProfile,
    OrderDocument,
    OrderPayment,
    OutsourceRequirement,
    ReportAudit,
    Sample,
    SchedulePlan,
    TestReport,
    WorkflowEvent,
)
from .report_pdf import build_test_report_pdf
from .views import _next_order_no, _order_payload


class SalesOrderMetadataActionTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.sales = user_model.objects.create_user(
            username='metadata-sales', password='password123', first_name='资料销售',
        )
        self.other_sales = user_model.objects.create_user(
            username='metadata-other-sales', password='password123', first_name='其他销售',
        )
        sales_group = Group.objects.get_or_create(name='销售')[0]
        self.sales.groups.add(sales_group)
        self.other_sales.groups.add(sales_group)
        self.order = LabOrder.objects.create(
            order_no='METADATA-001',
            customer_name='资料维护客户',
            project_name='资料维护项目',
            test_demand='验证合同编号和预计日期独立维护。',
            expect_sample_arrive=timezone.make_aware(datetime(2026, 11, 30)),
            expect_delivery_time=timezone.make_aware(datetime(2026, 12, 10)),
            order_status=LabOrder.Status.TESTING,
            total_quote=Decimal('1000.00'),
            sale_user=self.sales,
        )

    def action(self, user, action, **payload):
        self.client.force_login(user)
        return self.client.post(
            reverse('lims_action'),
            {'action': action, 'order_no': self.order.order_no, **payload},
            content_type='application/json',
        )

    def test_sales_can_supplement_contract_once_and_it_is_audited(self):
        response = self.action(self.sales, 'contract_supplement', contract_no='HT-METADATA-001')

        self.assertEqual(response.status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.contract_no, 'HT-METADATA-001')
        self.assertEqual(self.order.order_status, LabOrder.Status.TESTING)
        event = WorkflowEvent.objects.get(order=self.order, action_code='contract_supplement')
        self.assertEqual(event.event_type, WorkflowEvent.EventType.CHANGE)
        self.assertEqual(event.change_data['contract_no']['after'], 'HT-METADATA-001')

        locked = self.action(self.sales, 'contract_supplement', contract_no='HT-METADATA-002')
        self.assertEqual(locked.status_code, 400)
        self.assertIn('更改单', locked.json()['error'])

    def test_sales_can_update_dates_without_resetting_workflow(self):
        response = self.action(
            self.sales,
            'order_dates_update',
            expected_sample_arrival='2026-12-02',
            expected_delivery_date='2026-12-20',
        )

        self.assertEqual(response.status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.order_status, LabOrder.Status.TESTING)
        self.assertEqual(timezone.localtime(self.order.expect_sample_arrive).date().isoformat(), '2026-12-02')
        self.assertEqual(timezone.localtime(self.order.expect_delivery_time).date().isoformat(), '2026-12-20')
        self.assertTrue(WorkflowEvent.objects.filter(order=self.order, action_code='order_dates_update').exists())

    def test_date_update_validates_order_and_owner(self):
        invalid_range = self.action(
            self.sales,
            'order_dates_update',
            expected_sample_arrival='2026-12-21',
            expected_delivery_date='2026-12-20',
        )
        self.assertEqual(invalid_range.status_code, 400)
        self.assertIn('不能早于', invalid_range.json()['error'])

        forbidden = self.action(self.other_sales, 'order_dates_update', expected_delivery_date='2026-12-20')
        self.assertEqual(forbidden.status_code, 403)

        self.order.order_status = LabOrder.Status.INVOICED_CLOSED
        self.order.save(update_fields=['order_status', 'update_time'])
        closed = self.action(self.sales, 'order_dates_update', expected_delivery_date='2026-12-21')
        self.assertEqual(closed.status_code, 400)
        self.assertIn('办结', closed.json()['error'])

    def test_change_can_replace_contract_and_keep_only_audit_event(self):
        schedule = SchedulePlan.objects.create(
            order=self.order,
            test_type=SchedulePlan.TestType.LAB,
            schedule_status=SchedulePlan.Status.RUNNING,
        )
        OrderDocument.objects.create(
            order=self.order,
            document_type=OrderDocument.DocumentType.CONTRACT,
            file=SimpleUploadedFile('旧合同.pdf', b'%PDF-1.4 old contract'),
            original_name='旧合同.pdf',
            file_size=20,
            uploaded_by=self.sales,
        )

        self.client.force_login(self.sales)
        response = self.client.post(
            reverse('lims_action'),
            data={
                'action': 'create_change',
                'order_no': self.order.order_no,
                'schedule_id': schedule.id,
                'change_scene': str(ChangeRequest.Scene.BEFORE_SAMPLE),
                'new_test_demand': '更新后的试验需求',
                'change_content': '客户补充并更新合同',
                'contract_files': SimpleUploadedFile(
                    '新合同.pdf', b'%PDF-1.4 new contract', content_type='application/pdf'
                ),
            },
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            list(self.order.documents.filter(document_type=OrderDocument.DocumentType.CONTRACT).values_list('original_name', flat=True)),
            ['新合同.pdf'],
        )
        self.assertEqual(self.order.change_requests.count(), 1)
        event = WorkflowEvent.objects.get(order=self.order, action_code='change_contract_update')
        self.assertEqual(event.event_type, WorkflowEvent.EventType.CHANGE)
        self.assertEqual(event.change_data['contract_file']['before'], '旧合同.pdf')
        self.assertEqual(event.change_data['contract_file']['after'], '新合同.pdf')
        self.assertEqual(event.actor, self.sales)

    def test_change_can_update_quote_and_keep_audit_event(self):
        schedule = SchedulePlan.objects.create(
            order=self.order,
            test_type=SchedulePlan.TestType.LAB,
            schedule_status=SchedulePlan.Status.RUNNING,
        )

        response = self.action(
            self.sales,
            'create_change',
            schedule_id=schedule.id,
            change_scene=ChangeRequest.Scene.BEFORE_SAMPLE,
            new_test_demand='变更报价后的试验需求',
            change_content='客户确认调整报价',
            new_quoted_amount='2500.50',
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.order.refresh_from_db()
        self.assertEqual(self.order.total_quote, Decimal('2500.50'))
        event = WorkflowEvent.objects.get(order=self.order, action_code='change_quote_update')
        self.assertEqual(event.event_type, WorkflowEvent.EventType.CHANGE)
        self.assertEqual(event.change_data['total_quote']['before'], '1000.00')
        self.assertEqual(event.change_data['total_quote']['after'], '2500.50')
        self.assertEqual(event.actor, self.sales)

    def test_change_quote_rejects_non_positive_amount_without_mutation(self):
        schedule = SchedulePlan.objects.create(
            order=self.order,
            test_type=SchedulePlan.TestType.LAB,
            schedule_status=SchedulePlan.Status.RUNNING,
        )

        response = self.action(
            self.sales,
            'create_change',
            schedule_id=schedule.id,
            change_scene=ChangeRequest.Scene.BEFORE_SAMPLE,
            change_content='报价校验',
            new_quoted_amount='0',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('必须大于 0', response.json()['error'])
        self.order.refresh_from_db()
        self.assertEqual(self.order.total_quote, Decimal('1000.00'))
        self.assertEqual(self.order.change_requests.count(), 0)
        self.assertFalse(WorkflowEvent.objects.filter(order=self.order, action_code='change_quote_update').exists())

    def test_change_contract_storage_failure_rolls_back_change_and_keeps_old_contract(self):
        schedule = SchedulePlan.objects.create(
            order=self.order,
            test_type=SchedulePlan.TestType.LAB,
            schedule_status=SchedulePlan.Status.RUNNING,
        )
        old_contract = OrderDocument.objects.create(
            order=self.order,
            document_type=OrderDocument.DocumentType.CONTRACT,
            file=SimpleUploadedFile('原合同.pdf', b'%PDF-1.4 original contract'),
            original_name='原合同.pdf',
            file_size=25,
            uploaded_by=self.sales,
        )

        self.client.force_login(self.sales)
        with patch('core.views.OrderDocument.objects.create', side_effect=PermissionError('media is not writable')):
            response = self.client.post(
                reverse('lims_action'),
                data={
                    'action': 'create_change',
                    'order_no': self.order.order_no,
                    'schedule_id': schedule.id,
                    'change_scene': str(ChangeRequest.Scene.BEFORE_SAMPLE),
                    'new_test_demand': '不应保存',
                    'change_content': '合同存储失败回滚测试',
                    'new_quoted_amount': '2500.00',
                    'contract_files': SimpleUploadedFile(
                        '新合同.pdf', b'%PDF-1.4 new contract', content_type='application/pdf'
                    ),
                },
            )

        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.order.change_requests.count(), 0)
        self.order.refresh_from_db()
        self.assertEqual(self.order.total_quote, Decimal('1000.00'))
        schedule.refresh_from_db()
        self.assertEqual(schedule.schedule_status, SchedulePlan.Status.RUNNING)
        self.assertTrue(OrderDocument.objects.filter(pk=old_contract.pk).exists())
        self.assertFalse(WorkflowEvent.objects.filter(order=self.order, action_code='change_contract_update').exists())


class OrderNumberGenerationTests(TestCase):
    def test_order_number_uses_actual_day_and_daily_sequence(self):
        order_day = timezone.localdate()
        prefix = f'{order_day:%Y%m%d}'
        LabOrder.objects.create(
            order_no=f'{prefix}001',
            customer_name='编号测试客户',
            test_demand='验证订单编号规则',
        )
        LabOrder.objects.create(
            order_no=f'HCT-{order_day:%Y%m%d}-999',
            customer_name='历史编号客户',
            test_demand='确认旧编号不参与新规则序号',
        )

        self.assertEqual(_next_order_no(), f'{prefix}002')

    def test_new_order_number_is_numeric_and_legacy_numbers_are_unchanged(self):
        legacy = LabOrder.objects.create(
            order_no='HCT-20261123-002',
            customer_name='历史订单',
            test_demand='历史编号保持不变',
        )
        self.assertEqual(legacy.order_no, 'HCT-20261123-002')
        order_day = timezone.localdate()
        generated = _next_order_no()
        self.assertRegex(generated, rf'^{order_day:%Y%m%d}\d{{3}}$')


class LimsDashboardTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='tester',
            password='password123',
        )
        sales_group = Group.objects.get_or_create(name='销售')[0]
        self.user.groups.add(sales_group)
        self.order = LabOrder.objects.create(
            order_no='TEST-001',
            customer_name='江苏澄信洹测检测技术有限公司',
            customer_contact='王五',
            customer_phone='13800000000',
            project_name='测试订单',
            test_demand='测试需求',
            test_method='振动扫频后进行定频耐久试验',
            test_standard='GB/T 2423.10-2019',
            sale_user=self.user,
            order_status=LabOrder.Status.TESTING,
        )

    def test_dashboard_api_returns_lims_summary(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse('lims_dashboard'))

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['company'], '江苏澄信洹测检测技术有限公司')
        self.assertEqual(data['metrics']['orders'], 1)
        self.assertEqual(data['metrics']['active_orders'], 1)
        self.assertEqual(len(data['recent_orders']), 1)
        self.assertEqual(data['recent_orders'][0]['order_no'], 'TEST-001')

    def test_sales_order_requires_positive_quote(self):
        self.client.force_login(self.user)
        payload = {
            'customer_name': '报价校验客户',
            'project_name': '报价校验项目',
            'test_requirements': '验证报价必须填写且大于零。',
            'expected_sample_arrival': '2026-12-01',
            'industry_category': 'other',
            'execution_attributes': ['autonomous'],
        }

        missing = self.client.post(reverse('create_order'), payload, content_type='application/json')
        self.assertEqual(missing.status_code, 400)
        self.assertIn('报价金额', missing.json()['error'])

        zero = self.client.post(
            reverse('create_order'),
            {**payload, 'quoted_amount': '0.00'},
            content_type='application/json',
        )
        self.assertEqual(zero.status_code, 400)
        self.assertIn('大于 0', zero.json()['error'])

        negative = self.client.post(
            reverse('create_order'),
            {**payload, 'quoted_amount': '-1'},
            content_type='application/json',
        )
        self.assertEqual(negative.status_code, 400)
        self.assertIn('大于 0', negative.json()['error'])

        valid = self.client.post(
            reverse('create_order'),
            {**payload, 'quoted_amount': '0.01'},
            content_type='application/json',
        )
        self.assertEqual(valid.status_code, 200)

    def test_all_three_report_versions_generate_valid_pdf(self):
        experiment = Experiment.objects.create(
            order=self.order,
            test_item_list='振动耐久试验',
            test_standard='GB/T 2423.10-2019',
            test_raw_data='频率 10-500Hz；加速度 5g；持续 8h',
            test_conclusion_temp='试验数据完整',
            test_status=Experiment.Status.FINISHED,
            test_start_time=timezone.now(),
            test_end_time=timezone.now(),
            test_operator=self.user,
        )
        for report_type in TestReport.ReportType.values:
            with self.subTest(report_type=report_type):
                report = TestReport(
                    order=self.order,
                    test_record=experiment,
                    report_no=f'PDF-{report_type}',
                    report_type=report_type,
                    generated_at=timezone.now(),
                    final_conclusion='试验结果符合要求',
                    create_quality_user=self.user,
                )
                pdf = build_test_report_pdf(report, [experiment])
                self.assertTrue(pdf.startswith(b'%PDF'))
                self.assertGreater(len(pdf), 1000)

    def test_order_detail_returns_complete_visible_context(self):
        self.order.industry_category = LabOrder.IndustryCategory.MILITARY
        self.order.autonomous_execution = True
        self.order.outsourced_execution = True
        self.order.remark = '加急；完整信息测试'
        self.order.save()
        self.client.force_login(self.user)

        response = self.client.get(
            reverse('order_detail', kwargs={'order_no': self.order.order_no})
        )

        self.assertEqual(response.status_code, 200)
        order = response.json()['order']
        self.assertEqual(order['industry_label'], '军工')
        self.assertEqual(order['execution_attributes'], ['自主', '委外'])
        self.assertTrue(order['is_outsource'])
        self.assertEqual(order['contact'], self.order.customer_contact)
        self.assertEqual(order['test_method'], '振动扫频后进行定频耐久试验')
        self.assertEqual(order['test_standard'], 'GB/T 2423.10-2019')
        self.assertEqual(order['remark'], '加急；完整信息测试')
        self.assertIn('documents', order)
        progress = order['workflow_progress']
        self.assertEqual(progress['total_steps'], 12)
        self.assertEqual(len(progress['steps']), 12)
        self.assertEqual(progress['current_step'], '实验执行')
        self.assertEqual(
            next(step for step in progress['steps'] if step['key'] == 'experiment')['state'],
            'current',
        )

    def test_contract_documents_are_visible_to_business_management_and_accounting(self):
        document = OrderDocument.objects.create(
            order=self.order,
            document_type=OrderDocument.DocumentType.CONTRACT,
            file=SimpleUploadedFile('保密合同.pdf', b'%PDF-1.4 private contract'),
            original_name='保密合同.pdf',
            file_size=24,
            uploaded_by=self.user,
        )

        for role in ('销售经理',):
            with self.subTest(role=role):
                viewer = get_user_model().objects.create_user(username=f'contract-{role}', password='password123')
                viewer.groups.add(Group.objects.get_or_create(name=role)[0])
                self.client.force_login(viewer)
                response = self.client.get(reverse('order_detail', kwargs={'order_no': self.order.order_no}))
                self.assertEqual(response.status_code, 200)
                self.assertFalse(response.json()['order']['can_view_contracts'])
                self.assertEqual(response.json()['order']['documents'], [])
                self.assertEqual(
                    self.client.get(reverse('download_order_document', kwargs={'document_id': document.id})).status_code,
                    403,
                )

        BusinessReview.objects.create(
            order=self.order,
            biz_review_user=self.user,
            tech_review_user=self.user,
            review_result=True,
            review_time=timezone.now(),
        )
        for role in ('总经理', '常务副总经理', '副总经理', '总经办', '市场部部长', '商务部', '会计'):
            with self.subTest(role=role):
                viewer = get_user_model().objects.create_user(username=f'contract-{role}', password='password123')
                viewer.groups.add(Group.objects.get_or_create(name=role)[0])
                self.client.force_login(viewer)
                response = self.client.get(reverse('order_detail', kwargs={'order_no': self.order.order_no}))
                self.assertTrue(response.json()['order']['can_view_contracts'])
                self.assertEqual(response.json()['order']['documents'][0]['name'], '保密合同.pdf')
                self.assertEqual(
                    self.client.get(reverse('download_order_document', kwargs={'document_id': document.id})).status_code,
                    200,
                )

        self.client.force_login(self.user)
        own_detail = self.client.get(reverse('order_detail', kwargs={'order_no': self.order.order_no})).json()['order']
        self.assertTrue(own_detail['can_view_contracts'])
        self.assertEqual(own_detail['documents'][0]['name'], '保密合同.pdf')

    def test_order_detail_respects_sales_row_permission(self):
        other_user = get_user_model().objects.create_user(
            username='other-sales',
            password='password123',
        )
        other_user.groups.add(Group.objects.get(name='销售'))
        self.client.force_login(other_user)

        response = self.client.get(
            reverse('order_detail', kwargs={'order_no': self.order.order_no})
        )

        self.assertEqual(response.status_code, 404)

    def test_lab_roles_do_not_receive_order_amounts(self):
        lab_user = get_user_model().objects.create_user(
            username='suzhou-amount-hidden',
            password='password123',
        )
        lab_user.groups.add(Group.objects.get_or_create(name='实验室负责人')[0])
        LabStaffProfile.objects.create(
            user=lab_user,
            lab_type=LabDevice.LabType.LAB,
            position=LabStaffProfile.Position.MANAGER,
        )

        lab_payload = _order_payload(self.order, viewer=lab_user)
        sales_payload = _order_payload(self.order, viewer=self.user)

        self.assertFalse(lab_payload['can_view_amounts'])
        self.assertEqual(lab_payload['total_quote'], '')
        self.assertTrue(sales_payload['can_view_amounts'])
        self.assertEqual(sales_payload['total_quote'], str(self.order.total_quote))

    def test_order_workflow_progress_marks_rejected_review_nodes(self):
        self.order.order_status = LabOrder.Status.REVIEW_REJECTED
        self.order.save(update_fields=['order_status', 'update_time'])
        BusinessReview.objects.create(
            order=self.order,
            biz_review_user=None,
            tech_review_user=None,
            review_result=False,
            reject_reason='资料不完整',
            review_time=timezone.now(),
        )
        self.client.force_login(self.user)

        response = self.client.get(reverse('order_detail', kwargs={'order_no': self.order.order_no}))

        self.assertEqual(response.status_code, 200)
        progress = response.json()['order']['workflow_progress']
        states = {step['key']: step['state'] for step in progress['steps']}
        self.assertEqual(states['sales_order'], 'completed')
        self.assertEqual(states['business_review'], 'rejected')
        self.assertEqual(states['technical_review'], 'rejected')
        self.assertIn('评审驳回', progress['summary'])

    def test_standing_manager_sees_methods_and_contract_documents(self):
        technical_user = get_user_model().objects.create_user(
            username='technical-reviewer',
            password='password123',
        )
        technical_user.groups.add(Group.objects.get_or_create(name='常务副总经理')[0])
        self.order.order_status = LabOrder.Status.PENDING_REVIEW
        self.order.autonomous_execution = True
        self.order.outsourced_execution = True
        self.order.save()
        OutsourceRequirement.objects.create(
            order=self.order,
            outsource_company='上海委外检测有限公司',
            outsource_amount=Decimal('3200.00'),
            entrust_order_no='WW-TECH-001',
            undertaking_amount=Decimal('5200.00'),
            experiment_start_time=timezone.now(),
            experiment_end_time=timezone.now() + timedelta(days=2),
            created_by=self.user,
            updated_by=self.user,
        )
        OrderDocument.objects.create(
            order=self.order,
            document_type=OrderDocument.DocumentType.OUTSOURCE_CONTRACT,
            file=SimpleUploadedFile('委外合同.pdf', b'%PDF-1.4 outsource'),
            original_name='委外合同.pdf',
            file_size=20,
            uploaded_by=self.user,
        )
        OrderDocument.objects.create(
            order=self.order,
            document_type=OrderDocument.DocumentType.ATTACHMENT,
            file=SimpleUploadedFile('技术要求.pdf', b'%PDF-1.4 technical'),
            original_name='技术要求.pdf',
            file_size=18,
            uploaded_by=self.user,
        )
        self.client.force_login(technical_user)

        response = self.client.get(
            reverse('order_detail', kwargs={'order_no': self.order.order_no})
        )

        self.assertEqual(response.status_code, 200)
        order = response.json()['order']
        self.assertEqual(order['test_method'], self.order.test_method)
        self.assertEqual(order['test_standard'], self.order.test_standard)
        self.assertEqual(order['execution_attributes'], ['自主', '委外'])
        self.assertEqual(order['outsource_info']['outsource_company'], '上海委外检测有限公司')
        self.assertEqual(order['outsource_info']['entrust_order_no'], 'WW-TECH-001')
        self.assertTrue(order['can_view_contracts'])
        self.assertEqual(
            {document['name'] for document in order['documents']},
            {'委外合同.pdf', '技术要求.pdf'},
        )

    def test_mark_status_writes_workflow_event(self):
        self.order.mark_status(LabOrder.Status.REPORT_REVIEW, note='测试流转')

        self.order.refresh_from_db()
        self.assertEqual(self.order.order_status, LabOrder.Status.REPORT_REVIEW)
        self.assertTrue(
            WorkflowEvent.objects.filter(
                order=self.order,
                from_status=str(LabOrder.Status.TESTING),
                to_status=str(LabOrder.Status.REPORT_REVIEW),
            ).exists()
        )

    def test_sales_can_create_order(self):
        self.client.force_login(self.user)
        outsource_contract = SimpleUploadedFile(
            '委外合同.pdf', b'%PDF-1.4 outsource contract', content_type='application/pdf'
        )

        response = self.client.post(
            reverse('create_order'),
            data={
                'customer_name': '新客户',
                'contract_no': 'HT-2026-001',
                'contact_name': '王五',
                'phone': '13800000000',
                'project_name': '新项目',
                'test_requirements': '完成可靠性检测。',
                'test_method': '按规定载荷完成振动耐久试验。',
                'test_standard': 'GB/T 2423.10-2019',
                'expected_sample_arrival': '2026-07-01',
                'expected_delivery_date': '2026-07-15',
                'quoted_amount': '12000.50',
                'is_urgent': True,
                'industry_category': 'automotive',
                'execution_attributes': ['autonomous', 'outsource'],
                'outsource_company': '昆山可靠性检测有限公司',
                'outsource_amount': '4500.00',
                'entrust_order_no': 'WT-2026-001',
                'undertaking_amount': '6800.00',
                'outsource_experiment_start_time': '2026-07-03 08:30',
                'outsource_experiment_end_time': '2026-07-05 17:30',
                'outsource_contract_files': outsource_contract,
            },
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload['ok'])
        created = LabOrder.objects.get(order_no=payload['order']['order_no'])
        self.assertEqual(created.sale_user, self.user)
        self.assertRegex(created.order_no, rf'^{timezone.localdate():%Y%m%d}\d{{3}}$')
        self.assertEqual(created.order_status, LabOrder.Status.PENDING_REVIEW)
        self.assertEqual(created.customer_name, '新客户')
        self.assertEqual(created.contract_no, 'HT-2026-001')
        self.assertEqual(created.industry_category, LabOrder.IndustryCategory.AUTOMOTIVE)
        self.assertEqual(created.test_method, '按规定载荷完成振动耐久试验。')
        self.assertEqual(created.test_standard, 'GB/T 2423.10-2019')
        self.assertTrue(created.autonomous_execution)
        self.assertTrue(created.outsourced_execution)
        requirement = created.outsource_requirement
        self.assertEqual(requirement.outsource_company, '昆山可靠性检测有限公司')
        self.assertEqual(requirement.outsource_amount, Decimal('4500.00'))
        self.assertEqual(requirement.entrust_order_no, 'WT-2026-001')
        self.assertEqual(requirement.undertaking_amount, Decimal('6800.00'))
        self.assertTrue(
            created.documents.filter(document_type=OrderDocument.DocumentType.OUTSOURCE_CONTRACT).exists()
        )
        self.assertEqual(payload['order']['outsource_info']['entrust_order_no'], 'WT-2026-001')
        self.assertEqual(payload['order']['contract_no'], 'HT-2026-001')

    def test_marketing_manager_can_create_and_export_all_orders(self):
        market_user = get_user_model().objects.create_user(
            username='marketing-manager',
            password='password123',
            first_name='黄俊杰',
        )
        market_user.groups.add(Group.objects.get_or_create(name='市场部部长')[0])
        self.client.force_login(market_user)

        response = self.client.post(
            reverse('create_order'),
            data={
                'customer_name': '市场部下单客户',
                'project_name': '市场部下单项目',
                'test_requirements': '验证市场部部长下单权限。',
                'expected_sample_arrival': '2026-07-01',
                'quoted_amount': '1000',
                'industry_category': 'other',
                'execution_attributes': ['autonomous'],
            },
        )

        self.assertEqual(response.status_code, 200)
        created = LabOrder.objects.get(order_no=response.json()['order']['order_no'])
        self.assertEqual(created.sale_user, market_user)

        listing = self.client.get(reverse('sales_manager_orders'), {'page': 1, 'page_size': 10})
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(listing.json()['total'], 2)
        self.assertEqual(
            {item['order_no'] for item in listing.json()['items']},
            {self.order.order_no, created.order_no},
        )

        exported = self.client.get(reverse('sales_manager_orders_export'))
        self.assertEqual(exported.status_code, 200)
        workbook = load_workbook(BytesIO(exported.content), read_only=True)
        rows = list(workbook.active.iter_rows(values_only=True))
        self.assertEqual(workbook.active.title, '全部销售订单')
        self.assertEqual({rows[1][1], rows[2][1]}, {self.order.order_no, created.order_no})

    def test_outsource_order_allows_deferred_outsource_information(self):
        self.client.force_login(self.user)

        response = self.client.post(
            reverse('create_order'),
            data={
                'customer_name': '缺少委外资料客户',
                'project_name': '委外必填校验',
                'test_requirements': '验证委外资料缺失时禁止创建。',
                'expected_sample_arrival': '2026-07-01',
                'quoted_amount': '1000',
                'industry_category': 'other',
                'execution_attributes': ['outsource'],
            },
        )

        self.assertEqual(response.status_code, 200)
        order = LabOrder.objects.get(customer_name='缺少委外资料客户')
        self.assertTrue(order.outsourced_execution)
        self.assertEqual(order.outsource_requirement.outsource_company, '')
        self.assertIsNone(order.outsource_requirement.outsource_amount)
        self.assertEqual(order.outsource_requirement.entrust_order_no, '')

        exported = self.client.get(reverse('sales_manager_orders_export'))
        self.assertEqual(exported.status_code, 200)

    def test_sales_can_upload_contract_and_attachment(self):
        self.client.force_login(self.user)
        contract = SimpleUploadedFile('合同.pdf', b'%PDF-1.4 demo', content_type='application/pdf')
        attachment = SimpleUploadedFile('需求说明.docx', b'word-demo', content_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document')

        response = self.client.post(
            reverse('create_order'),
            data={
                'customer_name': '附件测试客户',
                'project_name': '文件上传测试',
                'test_requirements': '验证合同与附件上传。',
                'expected_sample_arrival': '2026-07-01',
                'quoted_amount': '1000',
                'industry_category': 'military',
                'execution_attributes': ['autonomous'],
                'contract_files': contract,
                'attachment_files': attachment,
            },
        )

        self.assertEqual(response.status_code, 200)
        order = LabOrder.objects.get(order_no=response.json()['order']['order_no'])
        self.assertEqual(order.documents.count(), 2)
        contract_record = order.documents.get(document_type=OrderDocument.DocumentType.CONTRACT)
        self.assertEqual(contract_record.original_name, '合同.pdf')

        download = self.client.get(
            reverse('download_order_document', kwargs={'document_id': contract_record.id})
        )
        self.assertEqual(download.status_code, 200)
        self.assertEqual(download['Content-Disposition'], "attachment; filename*=utf-8''%E5%90%88%E5%90%8C.pdf")

    def test_order_document_storage_failure_returns_json_and_rolls_back_order(self):
        self.client.force_login(self.user)
        contract = SimpleUploadedFile('合同.pdf', b'%PDF-1.4 demo', content_type='application/pdf')

        with patch('core.views.OrderDocument.objects.create', side_effect=PermissionError('media is not writable')):
            response = self.client.post(
                reverse('create_order'),
                data={
                    'customer_name': '文件存储异常客户',
                    'project_name': '文件存储异常测试',
                    'test_requirements': '验证文件存储异常不会生成半成品订单。',
                    'expected_sample_arrival': '2026-07-01',
                    'quoted_amount': '1000',
                    'industry_category': 'other',
                    'execution_attributes': ['autonomous'],
                    'contract_files': contract,
                },
            )

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response['Content-Type'].split(';')[0], 'application/json')
        self.assertEqual(response.json()['code'], 'ORDER_DOCUMENT_STORAGE_UNAVAILABLE')
        self.assertFalse(LabOrder.objects.filter(customer_name='文件存储异常客户').exists())

    def test_sales_order_requires_expected_sample_arrival(self):
        self.client.force_login(self.user)
        response = self.client.post(
            reverse('create_order'),
            data={
                'customer_name': '缺少到样时间客户',
                'project_name': '必填校验',
                'test_requirements': '验证预计到样时间必填。',
                'industry_category': 'other',
                'execution_attributes': ['autonomous'],
            },
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn('预计样品到达时间必填', response.json()['error'])

    def test_sales_order_rejects_corrupted_question_mark_text(self):
        self.client.force_login(self.user)
        response = self.client.post(
            reverse('create_order'),
            data={
                'customer_name': 'QA????客户',
                'project_name': '异常编码测试',
                'test_requirements': '验证异常编码不会写入数据库。',
                'expected_sample_arrival': '2026-07-01',
                'industry_category': 'other',
                'execution_attributes': ['autonomous'],
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('异常编码', response.json()['error'])
        self.assertFalse(LabOrder.objects.filter(customer_name='QA????客户').exists())

    def test_order_upload_rejects_unsupported_file_type(self):
        self.client.force_login(self.user)
        unsafe_file = SimpleUploadedFile('程序.exe', b'not-allowed')

        response = self.client.post(
            reverse('create_order'),
            data={
                'customer_name': '非法文件客户',
                'project_name': '非法文件测试',
                'test_requirements': '验证上传格式限制。',
                'expected_sample_arrival': '2026-07-01',
                'industry_category': 'other',
                'execution_attributes': ['outsource'],
                'attachment_files': unsafe_file,
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('格式不支持', response.json()['error'])


class SalesManagerTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        sales_group = Group.objects.get_or_create(name='销售')[0]
        manager_group = Group.objects.get(name='销售经理')
        self.sales_a = user_model.objects.create_user(
            username='sales-a', password='password123', first_name='销售甲',
        )
        self.sales_b = user_model.objects.create_user(
            username='sales-b', password='password123', first_name='销售乙',
        )
        self.manager = user_model.objects.create_user(
            username='sales-manager', password='password123', first_name='销售经理',
        )
        self.sales_a.groups.add(sales_group)
        self.sales_b.groups.add(sales_group)
        self.manager.groups.add(manager_group)
        self.order_a = LabOrder.objects.create(
            order_no='SALES-MANAGER-001',
            contract_no='HT-SALES-001',
            customer_name='销售经理测试客户甲',
            project_name='汽车振动测试',
            test_demand='验证销售经理跨销售查看能力',
            total_quote=Decimal('12000.00'),
            sale_user=self.sales_a,
            create_by=self.sales_a.username,
        )
        self.order_b = LabOrder.objects.create(
            order_no='SALES-MANAGER-002',
            customer_name='销售经理测试客户乙',
            project_name='军工环境测试',
            test_demand='验证销售经理导出能力',
            total_quote=Decimal('18000.00'),
            sale_user=self.sales_b,
            create_by=self.sales_b.username,
        )

    def test_sales_manager_sees_all_sales_orders_with_server_pagination(self):
        self.client.force_login(self.manager)
        dashboard = self.client.get(reverse('lims_dashboard'))
        self.assertEqual(dashboard.status_code, 200)
        self.assertEqual(dashboard.json()['metrics']['orders'], 2)

        response = self.client.get(reverse('sales_manager_orders'), {
            'keyword': '销售乙', 'page': 1, 'page_size': 10,
        })
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['total'], 1)
        self.assertEqual(data['items'][0]['order_no'], self.order_b.order_no)
        self.assertEqual(data['items'][0]['sales_owner_username'], self.sales_b.username)

        detail = self.client.get(reverse('order_detail', args=[self.order_a.order_no]))
        self.assertEqual(detail.status_code, 200)

    def test_sales_manager_exports_all_orders_and_regular_sales_exports_only_own_orders(self):
        self.client.force_login(self.manager)
        exported = self.client.get(reverse('sales_manager_orders_export'))
        self.assertEqual(exported.status_code, 200)
        self.assertIn('spreadsheetml', exported['Content-Type'])
        workbook = load_workbook(BytesIO(exported.content), read_only=True)
        rows = list(workbook.active.iter_rows(values_only=True))
        self.assertEqual(rows[0][1], '订单号')
        self.assertEqual(rows[0][2], '合同编号')
        self.assertEqual({rows[1][1], rows[2][1]}, {self.order_a.order_no, self.order_b.order_no})
        exported_rows = {row[1]: row for row in rows[1:]}
        self.assertEqual(exported_rows[self.order_a.order_no][2], 'HT-SALES-001')
        self.assertEqual({rows[1][3], rows[2][3]}, {self.sales_a.username, self.sales_b.username})

        self.client.force_login(self.sales_a)
        own_list = self.client.get(reverse('sales_manager_orders'), {
            'page': 1, 'page_size': 10,
        })
        self.assertEqual(own_list.status_code, 200)
        self.assertEqual(own_list.json()['total'], 1)
        self.assertEqual(own_list.json()['items'][0]['order_no'], self.order_a.order_no)

        own_export = self.client.get(reverse('sales_manager_orders_export'))
        self.assertEqual(own_export.status_code, 200)
        own_workbook = load_workbook(BytesIO(own_export.content), read_only=True)
        own_rows = list(own_workbook.active.iter_rows(values_only=True))
        self.assertEqual(len(own_rows), 2)
        self.assertEqual(own_rows[1][1], self.order_a.order_no)
        self.assertEqual(own_rows[1][3], self.sales_a.username)


class LimsFullRoleWorkflowTests(TestCase):
    roles = {
        'sales': '销售',
        'business': '总经理',
        'tech': '常务副总经理',
        'quality': '质量部',
        'suzhou_lab': '实验室负责人',
        'jiangyin_lab': '实验室负责人',
        'general_manager': '常务副总经理',
        'accountant': '会计',
    }

    def setUp(self):
        user_model = get_user_model()
        self.users = {}
        for username, role_name in self.roles.items():
            group = Group.objects.get_or_create(name=role_name)[0]
            user = user_model.objects.create_user(
                username=username,
                password='password123',
                first_name=role_name,
            )
            user.groups.add(group)
            self.users[username] = user

    def test_all_roles_can_complete_one_lims_order_flow(self):
        now = timezone.now()

        order = LabOrder.objects.create(
            order_no='FLOW-001',
            customer_name='流程测试客户',
            customer_contact='赵六',
            customer_phone='13900000000',
            project_name='全角色流程测试',
            test_demand='覆盖销售、商务、技术、质量、双实验室、总经理、会计的完整流程。',
            total_quote='50000.00',
            expect_sample_arrive=now + timezone.timedelta(days=1),
            sale_user=self.users['sales'],
            create_by=self.users['sales'].username,
            update_by=self.users['sales'].username,
            order_status=LabOrder.Status.PENDING_REVIEW,
            workflow_version=LabOrder.WorkflowVersion.LEGACY_QUALITY,
        )
        WorkflowEvent.objects.create(
            order=order,
            actor=self.users['sales'],
            event_type=WorkflowEvent.EventType.STATUS,
            to_status=str(LabOrder.Status.PENDING_REVIEW),
            note='销售下单',
        )

        review = BusinessReview.objects.create(
            order=order,
            biz_review_user=self.users['business'],
            tech_review_user=self.users['tech'],
            biz_quote_detail='商务报价通过',
            tech_feasible=True,
            review_result=True,
            review_time=now,
        )
        order.mark_status(LabOrder.Status.SCHEDULING, self.users['business'], '商务技术评审通过')

        suzhou_schedule = SchedulePlan.objects.create(
            order=order,
            test_type=SchedulePlan.TestType.LAB,
            lab_manager=self.users['suzhou_lab'],
            plan_start_time=now + timezone.timedelta(days=2),
            plan_end_time=now + timezone.timedelta(days=5),
            schedule_status=SchedulePlan.Status.RUNNING,
            quality_user=self.users['quality'],
            remark='苏州实验室排期',
        )
        jiangyin_schedule = SchedulePlan.objects.create(
            order=order,
            test_type=SchedulePlan.TestType.LAB,
            lab_manager=self.users['jiangyin_lab'],
            plan_start_time=now + timezone.timedelta(days=3),
            plan_end_time=now + timezone.timedelta(days=6),
            schedule_status=SchedulePlan.Status.RUNNING,
            quality_user=self.users['quality'],
            remark='江阴实验室排期',
        )

        change = ChangeRequest.objects.create(
            order=order,
            schedule=suzhou_schedule,
            change_scene=ChangeRequest.Scene.BEFORE_SAMPLE,
            old_test_demand=order.test_demand,
            new_test_demand=f'{order.test_demand} 增加温湿度循环。',
            change_content='样品到货前客户调整检测条件',
            change_user=self.users['sales'],
            change_status=ChangeRequest.Status.APPLIED,
        )
        suzhou_schedule.plan_end_time = suzhou_schedule.plan_end_time + timezone.timedelta(days=1)
        suzhou_schedule.save(update_fields=['plan_end_time', 'update_time'])

        suzhou_sample = Sample.objects.create(
            order=order,
            schedule=suzhou_schedule,
            sample_no='SAMPLE-SZ-001',
            sample_name='苏州试验样品',
            sample_spec='A 型',
            sample_count=2,
            storage_condition='常温',
            actual_arrive_time=now,
            sample_status=Sample.Status.TESTING,
            quality_user=self.users['quality'],
        )
        jiangyin_sample = Sample.objects.create(
            order=order,
            schedule=jiangyin_schedule,
            sample_no='SAMPLE-JY-001',
            sample_name='江阴试验样品',
            sample_spec='B 型',
            sample_count=1,
            storage_condition='避光',
            actual_arrive_time=now,
            sample_status=Sample.Status.TESTING,
            quality_user=self.users['quality'],
        )
        order.mark_status(LabOrder.Status.TESTING, self.users['quality'], '样品登记完成，开始试验')

        suzhou_test = Experiment.objects.create(
            order=order,
            schedule=suzhou_schedule,
            sample=suzhou_sample,
            test_item_list='高低温循环试验',
            test_standard='GB/T 2423',
            test_start_time=now + timezone.timedelta(days=2),
            test_end_time=now + timezone.timedelta(days=5),
            test_operator=self.users['suzhou_lab'],
            test_raw_data='苏州实验室原始数据',
            test_conclusion_temp='苏州项目合格',
            test_status=Experiment.Status.FINISHED,
            test_type=SchedulePlan.TestType.LAB,
        )
        jiangyin_test = Experiment.objects.create(
            order=order,
            schedule=jiangyin_schedule,
            sample=jiangyin_sample,
            test_item_list='振动耐久试验',
            test_standard='GB/T 2423',
            test_start_time=now + timezone.timedelta(days=3),
            test_end_time=now + timezone.timedelta(days=6),
            test_operator=self.users['jiangyin_lab'],
            test_raw_data='江阴实验室原始数据',
            test_conclusion_temp='江阴项目合格',
            test_status=Experiment.Status.FINISHED,
            test_type=SchedulePlan.TestType.LAB,
        )
        self.assertNotEqual(suzhou_test.test_operator, jiangyin_test.test_operator)

        report = TestReport.objects.create(
            order=order,
            test_record=suzhou_test,
            report_no='RPT-FLOW-001',
            report_file_url='/media/reports/RPT-FLOW-001.pdf',
            final_conclusion='全部检测项目符合要求。',
            report_status=TestReport.Status.SALES_REVIEW,
            create_quality_user=self.users['quality'],
        )
        order.mark_status(LabOrder.Status.REPORT_REVIEW, self.users['quality'], '质量部出具报告')

        sales_audit = ReportAudit.objects.create(
            report=report,
            audit_level=ReportAudit.Level.SALES,
            audit_user=self.users['sales'],
            audit_result=ReportAudit.Result.APPROVED,
            audit_opinion='销售初审通过',
            audit_time=now,
        )
        report.report_status = TestReport.Status.GM_REVIEW
        report.save(update_fields=['report_status', 'update_time'])

        gm_audit = ReportAudit.objects.create(
            report=report,
            audit_level=ReportAudit.Level.GENERAL_MANAGER,
            audit_user=self.users['general_manager'],
            audit_result=ReportAudit.Result.APPROVED,
            audit_opinion='总经理终审通过',
            audit_time=now,
        )
        report.report_status = TestReport.Status.APPROVED
        report.save(update_fields=['report_status', 'update_time'])

        invoice = Invoice.objects.create(
            order=order,
            report=report,
            invoice_no='INV-FLOW-001',
            invoice_amount=order.total_quote,
            invoice_type='增值税专票',
            invoice_date=now,
            pay_status=Invoice.PayStatus.PAID,
            finance_user=self.users['accountant'],
            order_finish_flag=Invoice.FinishFlag.FINISHED,
        )
        order.mark_status(LabOrder.Status.INVOICED_CLOSED, self.users['accountant'], '会计开票办结')

        order.refresh_from_db()
        report.refresh_from_db()

        self.assertTrue(review.review_result)
        self.assertEqual(change.change_status, ChangeRequest.Status.APPLIED)
        self.assertEqual(order.schedules.count(), 2)
        self.assertEqual(order.samples.count(), 2)
        self.assertEqual(order.experiments.count(), 2)
        self.assertEqual(report.audits.count(), 2)
        self.assertEqual(sales_audit.audit_user, self.users['sales'])
        self.assertEqual(gm_audit.audit_user, self.users['general_manager'])
        self.assertEqual(invoice.finance_user, self.users['accountant'])
        self.assertEqual(invoice.order_finish_flag, Invoice.FinishFlag.FINISHED)
        self.assertEqual(report.report_status, TestReport.Status.APPROVED)
        self.assertEqual(order.order_status, LabOrder.Status.INVOICED_CLOSED)
        self.client.force_login(self.users['sales'])
        detail = self.client.get(reverse('order_detail', kwargs={'order_no': order.order_no}))
        self.assertEqual(detail.status_code, 200)
        progress = detail.json()['order']['workflow_progress']
        self.assertEqual(progress['completed_steps'], progress['total_steps'])
        self.assertEqual(progress['current_step'], '流程已完成')
        self.assertEqual(progress['steps'][-1]['key'], 'final_invoice')
        self.assertEqual(progress['steps'][-1]['state'], 'completed')
        self.assertEqual(
            set(Group.objects.values_list('name', flat=True)),
            set(self.roles.values()) | {'实验室负责人', '实验室操作员', '销售经理', '商务部'},
        )


class InvoiceWorkflowTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.business = user_model.objects.create_user(
            username='invoice_business', password='password123', first_name='商务评审员',
        )
        self.technical = user_model.objects.create_user(
            username='invoice_technical', password='password123', first_name='技术评审员',
        )
        self.accountant = user_model.objects.create_user(
            username='invoice_accountant', password='password123', first_name='会计',
        )
        self.business.groups.add(Group.objects.get_or_create(name='总经理')[0])
        self.technical.groups.add(Group.objects.get_or_create(name='常务副总经理')[0])
        self.accountant.groups.add(Group.objects.get_or_create(name='会计')[0])
        self.order = LabOrder.objects.create(
            order_no='INVOICE-FLOW-001',
            customer_name='预开票流程测试客户',
            project_name='预开票与最终总开票验证',
            test_demand='验证双评审、实验结果状态、累计金额和最终办结。',
            total_quote=Decimal('1000.00'),
            order_status=LabOrder.Status.SCHEDULING,
        )
        BusinessReview.objects.create(
            order=self.order,
            biz_review_user=self.business,
            tech_review_user=self.technical,
            biz_quote_detail='商务与技术均通过',
            tech_feasible=True,
            review_result=True,
            review_time=timezone.now(),
        )

    def action(self, action, **payload):
        self.client.force_login(self.accountant)
        return self.client.post(
            reverse('lims_action'),
            data={'action': action, 'order_no': self.order.order_no, **payload},
            content_type='application/json',
        )

    def dashboard(self):
        self.client.force_login(self.accountant)
        response = self.client.get(reverse('lims_dashboard'))
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_order_payments_support_multiple_records_and_accounting_only(self):
        missing_remark = self.action(
            'payment_create',
            payment_amount='50.00',
            payment_date='2026-11-03 09:00:00',
        )
        self.assertEqual(missing_remark.status_code, 400)

        first = self.action(
            'payment_create',
            payment_amount='200.00',
            payment_date='2026-11-04 10:00:00',
            payment_remark='预付款',
        )
        self.assertEqual(first.status_code, 200)
        second = self.action(
            'payment_create',
            payment_amount='300.00',
            payment_date='2026-11-05 11:30:00',
            payment_remark='阶段回款',
        )
        self.assertEqual(second.status_code, 200)
        self.assertEqual(OrderPayment.objects.filter(order=self.order).count(), 2)

        summary = next(
            item for item in self.dashboard()['finance']['payment_orders']
            if item['order_no'] == self.order.order_no
        )
        self.assertEqual(summary['paid_total'], '500.00')
        self.assertEqual(summary['remaining_total'], '500.00')
        self.assertEqual(summary['payment_status'], '部分回款')
        self.assertEqual(summary['payment_count'], 2)
        self.assertEqual(summary['payments'][0]['remark'], '阶段回款')

        exported = self.client.get(reverse('finance_orders_export'))
        self.assertEqual(exported.status_code, 200)
        workbook = load_workbook(BytesIO(exported.content), read_only=True)
        rows = list(workbook.active.iter_rows(values_only=True))
        self.assertEqual(rows[0][7:13], ('累计回款', '待回款', '回款状态', '回款笔数', '回款明细', '回款登记人'))
        self.assertEqual(rows[0][13:18], ('累计已开票', '待开票', '开票状态', '开票笔数', '开票明细'))
        self.assertEqual(rows[1][7:11], (500.0, 500.0, '部分回款', 2))
        self.assertIn('2026-11-05 11:30', rows[1][11])
        self.assertIn('300.00 元', rows[1][11])
        self.assertIn('会计', rows[1][12])
        self.assertEqual(rows[1][13:17], (0.0, 1000.0, '未开票', 0))

        over_limit = self.action(
            'payment_create',
            payment_amount='500.01',
            payment_date='2026-11-06 12:00:00',
        )
        self.assertEqual(over_limit.status_code, 400)
        self.assertEqual(OrderPayment.objects.filter(order=self.order).count(), 2)

        self.client.force_login(self.business)
        denied = self.client.post(
            reverse('lims_action'),
            data={
                'action': 'payment_create',
                'order_no': self.order.order_no,
                'payment_amount': '1.00',
                'payment_date': '2026-11-07 12:00:00',
            },
            content_type='application/json',
        )
        self.assertEqual(denied.status_code, 403)

    def test_finance_export_collapses_multiple_invoices_into_one_order_row(self):
        self.client.force_login(self.accountant)
        Invoice.objects.create(
            order=self.order,
            invoice_no='EXPORT-PRE-001',
            invoice_stage=Invoice.Stage.PRE_REVIEW,
            invoice_amount=Decimal('200.00'),
            finance_user=self.accountant,
        )
        Invoice.objects.create(
            order=self.order,
            invoice_no='EXPORT-PRE-002',
            invoice_stage=Invoice.Stage.PRE_EXPERIMENT,
            invoice_amount=Decimal('300.00'),
            finance_user=self.accountant,
        )

        exported = self.client.get(reverse('finance_orders_export'))
        self.assertEqual(exported.status_code, 200)
        workbook = load_workbook(BytesIO(exported.content), read_only=True)
        rows = list(workbook.active.iter_rows(values_only=True))
        row = next(item for item in rows[1:] if item[1] == self.order.order_no)
        self.assertEqual(row[13:17], (500.0, 500.0, '部分开票', 2))
        self.assertIn('EXPORT-PRE-001', row[17])
        self.assertIn('EXPORT-PRE-002', row[17])
        self.assertIn('会计', row[17])

    def test_preinvoices_do_not_close_order_and_final_invoice_closes_it(self):
        initial = self.dashboard()['finance']['preinvoice_candidates']
        candidate = next(item for item in initial if item['order_no'] == self.order.order_no)
        self.assertEqual(candidate['invoice_stage'], Invoice.Stage.PRE_REVIEW)
        self.assertEqual(candidate['remaining_amount'], '1000.00')

        first = self.action(
            'preinvoice_create',
            invoice_no='PRE-REVIEW-001',
            invoice_amount='400.00',
            pay_status=Invoice.PayStatus.UNPAID,
        )
        self.assertEqual(first.status_code, 200)
        self.order.refresh_from_db()
        first_invoice = Invoice.objects.get(invoice_no='PRE-REVIEW-001')
        self.assertEqual(first_invoice.invoice_stage, Invoice.Stage.PRE_REVIEW)
        self.assertEqual(first_invoice.order_finish_flag, Invoice.FinishFlag.UNFINISHED)
        self.assertEqual(self.order.order_status, LabOrder.Status.SCHEDULING)

        draft_report = TestReport.objects.create(
            order=self.order,
            report_no='INVOICE-DRAFT-REPORT-001',
            final_conclusion='报告尚未终审。',
            report_status=TestReport.Status.DRAFT,
        )
        final_too_early = self.action(
            'invoice_create',
            report_no=draft_report.report_no,
            invoice_no='FINAL-TOO-EARLY',
            invoice_amount='600.00',
        )
        self.assertEqual(final_too_early.status_code, 400)
        self.assertFalse(Invoice.objects.filter(invoice_no='FINAL-TOO-EARLY').exists())

        consume_all = self.action(
            'preinvoice_create', invoice_no='PRE-TOO-MUCH', invoice_amount='600.00',
        )
        self.assertEqual(consume_all.status_code, 400)
        self.assertFalse(Invoice.objects.filter(invoice_no='PRE-TOO-MUCH').exists())

        self.order.order_status = LabOrder.Status.RESULT_PENDING
        self.order.save(update_fields=['order_status', 'update_time'])
        after_experiment = self.dashboard()['finance']['preinvoice_candidates']
        candidate = next(item for item in after_experiment if item['order_no'] == self.order.order_no)
        self.assertEqual(candidate['invoice_stage'], Invoice.Stage.PRE_EXPERIMENT)
        self.assertEqual(candidate['experiment_result_status'], '实验已结束，结果待提交')

        second = self.action(
            'preinvoice_create',
            invoice_no='PRE-EXPERIMENT-001',
            invoice_amount='300.00',
            pay_status=Invoice.PayStatus.PAID,
        )
        self.assertEqual(second.status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.order_status, LabOrder.Status.RESULT_PENDING)

        self.order.order_status = LabOrder.Status.REPORT_REVIEW
        self.order.save(update_fields=['order_status', 'update_time'])
        report = TestReport.objects.create(
            order=self.order,
            report_no='INVOICE-REPORT-001',
            final_conclusion='检测结论符合要求。',
            report_status=TestReport.Status.APPROVED,
        )
        finance = self.dashboard()['finance']
        self.assertFalse(any(item['order_no'] == self.order.order_no for item in finance['preinvoice_candidates']))
        final_candidate = next(item for item in finance['pending_invoices'] if item['report_no'] == report.report_no)
        self.assertEqual(final_candidate['invoice_stage'], Invoice.Stage.FINAL)
        self.assertEqual(final_candidate['finish_status'], '待最终总开票')
        self.assertEqual(final_candidate['remaining_amount'], '300.00')
        self.assertEqual(final_candidate['experiment_result_status'], '实验结果已提交')
        order_row = next(
            item for item in self.dashboard()['order_groups']['orders']
            if item['order_no'] == self.order.order_no
        )
        self.assertEqual(order_row['status'], '待最终开票')
        self.assertIn('invoice_create', order_row['workflow_action_keys'])

        over_limit = self.action(
            'invoice_create',
            report_no=report.report_no,
            invoice_no='FINAL-TOO-MUCH',
            invoice_amount='300.01',
        )
        self.assertEqual(over_limit.status_code, 400)

        under_limit = self.action(
            'invoice_create',
            report_no=report.report_no,
            invoice_no='FINAL-NOT-ENOUGH',
            invoice_amount='299.99',
        )
        self.assertEqual(under_limit.status_code, 400)
        self.assertFalse(Invoice.objects.filter(invoice_no='FINAL-NOT-ENOUGH').exists())

        final = self.action(
            'invoice_create',
            report_no=report.report_no,
            invoice_no='FINAL-001',
            invoice_amount='300.00',
        )
        self.assertEqual(final.status_code, 200)
        self.order.refresh_from_db()
        final_invoice = Invoice.objects.get(invoice_no='FINAL-001')
        self.assertEqual(final_invoice.invoice_stage, Invoice.Stage.FINAL)
        self.assertEqual(final_invoice.order_finish_flag, Invoice.FinishFlag.FINISHED)
        self.assertEqual(self.order.order_status, LabOrder.Status.INVOICED_CLOSED)
        self.assertEqual(
            self.order.invoices.aggregate(total=Sum('invoice_amount'))['total'],
            Decimal('1000.00'),
        )

    def test_preinvoice_is_available_before_dual_review_and_payment_can_return_to_unpaid(self):
        for index, status in enumerate([LabOrder.Status.PENDING_REVIEW, LabOrder.Status.REVIEW_REJECTED], start=1):
            early_order = LabOrder.objects.create(
                order_no=f'INVOICE-EARLY-{index:03d}',
                customer_name='任意阶段开票客户',
                test_demand='验证订单早期阶段可预开票。',
                total_quote=Decimal('300.00'),
                order_status=status,
            )
            self.client.force_login(self.accountant)
            early_response = self.client.post(
                reverse('lims_action'),
                data={
                    'action': 'preinvoice_create',
                    'order_no': early_order.order_no,
                    'invoice_no': f'PRE-EARLY-{index:03d}',
                    'invoice_amount': '100.00',
                },
                content_type='application/json',
            )
            self.assertEqual(early_response.status_code, 200)
            self.assertEqual(
                Invoice.objects.get(invoice_no=f'PRE-EARLY-{index:03d}').invoice_stage,
                Invoice.Stage.PRE_ORDER,
            )

        order_without_dual_review = LabOrder.objects.create(
            order_no='INVOICE-NO-DUAL-001',
            customer_name='未双评审客户',
            test_demand='缺少技术评审。',
            total_quote=Decimal('500.00'),
            order_status=LabOrder.Status.SCHEDULING,
        )
        BusinessReview.objects.create(
            order=order_without_dual_review,
            biz_review_user=self.business,
            biz_quote_detail='仅商务通过',
            review_result=True,
            review_time=timezone.now(),
        )
        self.client.force_login(self.accountant)
        created_early = self.client.post(
            reverse('lims_action'),
            data={
                'action': 'preinvoice_create',
                'order_no': order_without_dual_review.order_no,
                'invoice_no': 'PRE-DENIED-001',
                'invoice_amount': '100.00',
            },
            content_type='application/json',
        )
        self.assertEqual(created_early.status_code, 200)
        early_invoice = Invoice.objects.get(invoice_no='PRE-DENIED-001')
        self.assertEqual(early_invoice.invoice_stage, Invoice.Stage.PRE_REVIEW)

        created = self.action(
            'preinvoice_create', invoice_no='PRE-PAY-001', invoice_amount='100.00', pay_status=0,
        )
        self.assertEqual(created.status_code, 200)
        paid = self.action('invoice_pay', invoice_no='PRE-PAY-001', pay_status=1)
        self.assertEqual(paid.status_code, 200)
        unpaid = self.action('invoice_pay', invoice_no='PRE-PAY-001', pay_status=0)
        self.assertEqual(unpaid.status_code, 200)
        self.assertEqual(Invoice.objects.get(invoice_no='PRE-PAY-001').pay_status, Invoice.PayStatus.UNPAID)

    def test_preinvoice_void_returns_amount_and_only_issuer_can_void(self):
        created = self.action(
            'preinvoice_create', invoice_no='PRE-VOID-001', invoice_amount='250.00', pay_status=0,
        )
        self.assertEqual(created.status_code, 200)

        other_accountant = get_user_model().objects.create_user(
            username='other_invoice_accountant', password='password123', first_name='其他会计',
        )
        other_accountant.groups.add(self.accountant.groups.get())
        self.client.force_login(other_accountant)
        denied = self.client.post(
            reverse('lims_action'),
            data={
                'action': 'invoice_void',
                'invoice_no': 'PRE-VOID-001',
                'void_reason': '非原开票人尝试作废',
            },
            content_type='application/json',
        )
        self.assertEqual(denied.status_code, 403)

        voided = self.action(
            'invoice_void', invoice_no='PRE-VOID-001', void_reason='发票信息填写错误',
        )
        self.assertEqual(voided.status_code, 200)
        invoice = Invoice.objects.get(invoice_no='PRE-VOID-001')
        self.assertEqual(invoice.record_status, Invoice.RecordStatus.VOIDED)
        self.assertEqual(invoice.voided_by, self.accountant)
        self.assertEqual(invoice.void_reason, '发票信息填写错误')

        candidate = next(
            item for item in self.dashboard()['finance']['preinvoice_candidates']
            if item['order_no'] == self.order.order_no
        )
        self.assertEqual(candidate['invoiced_total'], '0.00')
        self.assertEqual(candidate['remaining_amount'], '1000.00')
        payment_update = self.action('invoice_pay', invoice_no='PRE-VOID-001', pay_status=1)
        self.assertEqual(payment_update.status_code, 400)

    def test_final_invoice_void_reopens_order_and_allows_replacement(self):
        preinvoice = self.action(
            'preinvoice_create', invoice_no='PRE-BEFORE-FINAL-VOID', invoice_amount='400.00',
        )
        self.assertEqual(preinvoice.status_code, 200)
        self.order.order_status = LabOrder.Status.REPORT_REVIEW
        self.order.save(update_fields=['order_status', 'update_time'])
        report = TestReport.objects.create(
            order=self.order,
            report_no='FINAL-VOID-REPORT-001',
            final_conclusion='报告终审通过',
            report_status=TestReport.Status.APPROVED,
        )
        final = self.action(
            'invoice_create',
            report_no=report.report_no,
            invoice_no='FINAL-VOID-001',
            invoice_amount='600.00',
        )
        self.assertEqual(final.status_code, 200)
        paid = self.action('invoice_pay', invoice_no='FINAL-VOID-001', pay_status=1)
        self.assertEqual(paid.status_code, 200)

        preinvoice_void_while_final_active = self.action(
            'invoice_void',
            invoice_no='PRE-BEFORE-FINAL-VOID',
            void_reason='最终票仍有效时尝试作废预开票',
        )
        self.assertEqual(preinvoice_void_while_final_active.status_code, 400)
        self.assertEqual(
            Invoice.objects.get(invoice_no='PRE-BEFORE-FINAL-VOID').record_status,
            Invoice.RecordStatus.VALID,
        )

        voided = self.action(
            'invoice_void', invoice_no='FINAL-VOID-001', void_reason='最终发票抬头错误',
        )
        self.assertEqual(voided.status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.order_status, LabOrder.Status.REPORT_REVIEW)
        self.assertEqual(
            Invoice.objects.get(invoice_no='FINAL-VOID-001').record_status,
            Invoice.RecordStatus.VOIDED,
        )
        pending = next(
            item for item in self.dashboard()['finance']['pending_invoices']
            if item['report_no'] == report.report_no
        )
        self.assertEqual(pending['invoiced_total'], '400.00')
        self.assertEqual(pending['remaining_amount'], '600.00')

        replacement = self.action(
            'invoice_create',
            report_no=report.report_no,
            invoice_no='FINAL-REPLACEMENT-001',
            invoice_amount='600.00',
        )
        self.assertEqual(replacement.status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.order_status, LabOrder.Status.INVOICED_CLOSED)
        self.assertEqual(
            self.order.invoices.filter(record_status=Invoice.RecordStatus.VALID).aggregate(
                total=Sum('invoice_amount'),
            )['total'],
            Decimal('1000.00'),
        )


class LimsV2DirectLabWorkflowTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.users = {}
        for username, role in {
            'sales_v2': '销售',
            'business_v2': '总经理',
            'tech_v2': '常务副总经理',
            'quality_v1': '质量部',
            'suzhou_v2': '实验室负责人',
            'jiangyin_v2': '实验室负责人',
        }.items():
            group, _ = Group.objects.get_or_create(name=role)
            user = user_model.objects.create_user(username=username, password='password123', first_name=role)
            user.groups.add(group)
            self.users[username] = user
        self.order = LabOrder.objects.create(
            order_no='FLOW-V2-001',
            customer_name='V2 流程客户',
            project_name='多路径直达实验室验证',
            test_demand='苏州环境试验、江阴振动试验及委外盐雾试验',
            test_standard='GB/T 2423',
            total_quote='68000.00',
            autonomous_execution=True,
            outsourced_execution=True,
            sale_user=self.users['sales_v2'],
            workflow_version=LabOrder.WorkflowVersion.LAB_DIRECT,
        )
        self.suzhou_device = LabDevice.objects.create(
            device_code='TEST-SZ-001', device_name='实验室测试台一号', lab_type=LabDevice.LabType.LAB,
        )
        self.jiangyin_device = LabDevice.objects.create(
            device_code='TEST-JY-001', device_name='实验室测试台二号', lab_type=LabDevice.LabType.LAB,
        )

    def action(self, user_key, action, **payload):
        self.client.force_login(self.users[user_key])
        data = {'action': action, 'order_no': self.order.order_no, **payload}
        if 'sample_photos' in payload or 'report_files' in payload:
            data = {key: value for key, value in data.items() if value is not None}
            return self.client.post(reverse('lims_action'), data=data)
        return self.client.post(
            reverse('lims_action'),
            data=data,
            content_type='application/json',
        )

    def test_outsource_contract_dates_do_not_count_as_lab_scheduling(self):
        OutsourceRequirement.objects.create(
            order=self.order,
            outsource_company='澄信委外实验室',
            outsource_amount=Decimal('12000.00'),
            entrust_order_no='OUT-SCHEDULE-001',
            undertaking_amount=Decimal('18000.00'),
            experiment_start_time=timezone.now() + timedelta(days=2),
            experiment_end_time=timezone.now() + timedelta(days=8),
            created_by=self.users['sales_v2'],
            updated_by=self.users['sales_v2'],
        )
        self.assertEqual(self.action('business_v2', 'review_pass').status_code, 200)
        self.assertEqual(
            self.action(
                'tech_v2',
                'review_pass',
                execution_routes=['outsource'],
                outsource_owner_id=self.users['suzhou_v2'].id,
                lead_lab_manager_id=self.users['suzhou_v2'].id,
                outsource_task='快速温变',
            ).status_code,
            200,
        )

        schedule = self.order.schedules.get(test_type=SchedulePlan.TestType.OUTSOURCE)
        self.assertIsNotNone(schedule.plan_start_time)
        self.assertIsNotNone(schedule.plan_end_time)
        self.assertIsNone(schedule.scheduled_at)

        self.client.force_login(self.users['suzhou_v2'])
        detail = self.client.get(reverse('order_detail', kwargs={'order_no': self.order.order_no}))
        self.assertEqual(detail.status_code, 200)
        scheduling_step = next(
            step for step in detail.json()['order']['workflow_progress']['steps']
            if step['key'] == 'scheduling'
        )
        self.assertEqual(scheduling_step['state'], 'current')

    def test_all_outsource_order_can_be_split_into_mixed_routes(self):
        self.order.autonomous_execution = False
        self.order.outsourced_execution = True
        self.order.save(update_fields=['autonomous_execution', 'outsourced_execution', 'update_time'])
        self.assertEqual(self.action('business_v2', 'review_pass').status_code, 200)
        response = self.action(
            'tech_v2',
            'review_pass',
            execution_routes=['laboratory', 'outsource'],
            laboratory_manager_id=self.users['suzhou_v2'].id,
            outsource_owner_id=self.users['suzhou_v2'].id,
            lead_lab_manager_id=self.users['suzhou_v2'].id,
            laboratory_task='自主环境试验',
            outsource_task='委外盐雾试验',
        )
        self.assertEqual(response.status_code, 200)
        self.order.refresh_from_db()
        self.assertTrue(self.order.autonomous_execution)
        self.assertEqual(self.order.execution_mode, LabOrder.ExecutionMode.MIXED)
        self.assertEqual(self.order.schedules.count(), 2)

        schedule = self.order.schedules.get(test_type=SchedulePlan.TestType.OUTSOURCE)
        detail = self.client.get(reverse('order_detail', kwargs={'order_no': self.order.order_no}))
        self.assertEqual(detail.status_code, 200)
        scheduling_step = next(
            step for step in detail.json()['order']['workflow_progress']['steps']
            if step['key'] == 'scheduling'
        )
        self.assertIn('0/2', scheduling_step['detail'])
        self.assertEqual(scheduling_step['time'], '')

        schedules = self.client.get(reverse('laboratory_orders'), {'lab_type': 1})
        self.assertEqual(schedules.status_code, 200)
        self.assertIsInstance(schedules.json()['items'], list)

        scoped_orders = self.client.get(
            reverse('sales_manager_orders'),
            {'keyword': self.order.order_no, 'page': 1, 'page_size': 10},
        )
        self.assertEqual(scoped_orders.status_code, 200)
        self.assertEqual(scoped_orders.json()['total'], 1)

        detail_payload = detail.json()['order']
        self.assertFalse(detail_payload['all_routes_scheduled'])
        premature_confirmation = self.action('sales_v2', 'sales_confirm', note='不应提前确认')
        self.assertEqual(premature_confirmation.status_code, 410)

        arrived = self.action(
            'suzhou_v2',
            'sample_arrival',
            schedule_id=schedule.id,
            sample_photos=SimpleUploadedFile(
                'outsource-sample.jpg', b'fake-jpeg-content', content_type='image/jpeg'
            ),
        )
        self.assertEqual(arrived.status_code, 200)
        schedule.refresh_from_db()
        self.assertTrue(schedule.sample_arrived)
        self.assertEqual(schedule.sample_photos.count(), 1)
        self.assertTrue(
            self.order.events.filter(action_code='lab_sample_arrival', schedule=schedule).exists()
        )

        scheduled = self.action(
            'suzhou_v2',
            'schedule_assign',
            schedule_id=schedule.id,
            plan_start_time='2026-09-03',
            plan_end_time='2026-09-09',
            outsource_factory='澄信委外实验室',
        )
        self.assertEqual(scheduled.status_code, 200)
        schedule.refresh_from_db()
        self.assertIsNotNone(schedule.scheduled_at)
        self.assertEqual(schedule.scheduled_by, self.users['suzhou_v2'])
        self.client.force_login(self.users['sales_v2'])
        scheduled_detail = self.client.get(reverse('order_detail', kwargs={'order_no': self.order.order_no}))
        # Mixed execution is not complete until the internal route is scheduled as well.
        self.assertFalse(scheduled_detail.json()['order']['all_routes_scheduled'])

    def test_sample_arrival_storage_failure_returns_json_and_keeps_state(self):
        self.order.order_status = LabOrder.Status.SCHEDULING
        self.order.lead_lab_manager = self.users['suzhou_v2']
        self.order.save(update_fields=['order_status', 'lead_lab_manager', 'update_time'])
        schedule = SchedulePlan.objects.create(
            order=self.order,
            test_type=SchedulePlan.TestType.LAB,
            lab_manager=self.users['suzhou_v2'],
        )

        with patch('core.views.SamplePhoto.objects.create', side_effect=PermissionError('media is not writable')):
            response = self.action(
                'suzhou_v2',
                'sample_arrival',
                schedule_id=schedule.id,
                sample_photos=SimpleUploadedFile(
                    'sample.png', b'fake-png-content', content_type='image/png'
                ),
            )

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()['code'], 'SAMPLE_PHOTO_STORAGE_UNAVAILABLE')
        schedule.refresh_from_db()
        self.assertFalse(schedule.sample_arrived)
        self.assertEqual(schedule.sample_photos.count(), 0)
        self.assertEqual(Sample.objects.filter(order=self.order).count(), 0)

    def test_v2_routes_directly_to_labs_and_lead_manager_issues_report(self):
        business = self.action('business_v2', 'review_pass', biz_quote_detail='商务评审通过')
        self.assertEqual(business.status_code, 200)

        technical = self.action(
            'tech_v2',
            'review_pass',
            biz_quote_detail='技术可行，多路径执行',
            execution_routes=['laboratory', 'outsource'],
            laboratory_manager_id=self.users['suzhou_v2'].id,
            outsource_owner_id=self.users['suzhou_v2'].id,
            lead_lab_manager_id=self.users['suzhou_v2'].id,
            laboratory_task='高低温循环',
            outsource_task='盐雾腐蚀',
        )
        self.assertEqual(technical.status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.order_status, LabOrder.Status.SCHEDULING)
        self.assertEqual(self.order.lead_lab_manager, self.users['suzhou_v2'])
        self.assertEqual(self.order.schedules.count(), 2)
        self.assertEqual(self.order.schedules.filter(assigned_by=self.users['tech_v2']).count(), 2)

        suzhou_schedule = self.order.schedules.filter(test_type=SchedulePlan.TestType.LAB).first()
        outsource_schedule = self.order.schedules.get(test_type=SchedulePlan.TestType.OUTSOURCE)

        changed = self.action(
            'sales_v2', 'create_change', change_scene=1,
            new_test_demand='三条路径均增加复测要求', change_content='客户统一调整试验要求',
        )
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(self.order.change_requests.filter(change_status=ChangeRequest.Status.PENDING).count(), 2)
        for user_key, schedule in (
            ('suzhou_v2', suzhou_schedule),
            ('suzhou_v2', outsource_schedule),
        ):
            self.assertEqual(
                self.action(
                    user_key, 'process_change', schedule_id=schedule.id,
                    plan_start_time='2026-08-29', plan_end_time='2026-08-31',
                    device_id=(
                        self.suzhou_device.id if schedule.test_type == SchedulePlan.TestType.LAB
                        else None
                    ),
                ).status_code,
                200,
            )

        quality_denied = self.action(
            'quality_v1', 'schedule_assign', schedule_id=suzhou_schedule.id,
            plan_start_time='2026-09-01', plan_end_time='2026-09-05',
        )
        self.assertEqual(quality_denied.status_code, 403)

        confirmed = self.action('sales_v2', 'sales_confirm', note='销售确认无变更')
        self.assertEqual(confirmed.status_code, 410)

        for user_key, schedule in (
            ('suzhou_v2', suzhou_schedule),
            ('suzhou_v2', outsource_schedule),
        ):
            schedule_response = self.action(
                user_key, 'schedule_assign', schedule_id=schedule.id,
                plan_start_time='2026-09-01', plan_end_time='2026-09-05',
                device_id=(
                    self.suzhou_device.id if schedule.test_type == SchedulePlan.TestType.LAB
                    else None
                ),
                outsource_factory='委外测试机构' if schedule.test_type == SchedulePlan.TestType.OUTSOURCE else '',
                sample_arrived='true',
                sample_photos=SimpleUploadedFile(
                    f'{schedule.id}.jpg', b'fake-jpeg-content', content_type='image/jpeg'
                ),
            )
            self.assertEqual(schedule_response.status_code, 200)
            schedule.refresh_from_db()
            self.assertTrue(schedule.sample_arrived)
            self.assertEqual(schedule.sample_photos.count(), 1)

        self.assertEqual(self.action('sales_v2', 'sales_confirm').status_code, 410)

        for user_key, schedule in (('suzhou_v2', suzhou_schedule),):
            self.assertEqual(
                self.action(user_key, 'start_test', schedule_id=schedule.id, test_standard='此值应被后端忽略').status_code,
                200,
            )
            self.assertEqual(schedule.experiments.get().test_standard, 'GB/T 2423')
            self.assertEqual(
                self.action(
                    user_key,
                    'end_test',
                    result_status=Experiment.Result.PASS,
                    test_raw_data='原始数据完整',
                    test_conclusion_temp='合格',
                ).status_code,
                200,
            )
            schedule.refresh_from_db()
            self.assertEqual(schedule.schedule_status, SchedulePlan.Status.ENDED)
            self.order.refresh_from_db()
            self.assertEqual(self.order.order_status, LabOrder.Status.TESTING)
            self.assertEqual(
                self.action(user_key, 'submit_test', schedule_id=schedule.id).status_code,
                200,
            )

        self.order.refresh_from_db()
        self.assertEqual(self.order.order_status, LabOrder.Status.TESTING)

        self.assertEqual(
            self.action(
                'suzhou_v2', 'outsource_result', schedule_id=outsource_schedule.id,
                result_status=Experiment.Result.PASS,
                test_raw_data='委外报告数据', test_conclusion_temp='合格',
            ).status_code,
            200,
        )
        self.order.refresh_from_db()
        self.assertEqual(self.order.order_status, LabOrder.Status.RESULT_PENDING)
        outsource_schedule.refresh_from_db()
        self.assertEqual(outsource_schedule.schedule_status, SchedulePlan.Status.ENDED)
        self.assertEqual(
            self.action('suzhou_v2', 'submit_test', schedule_id=outsource_schedule.id).status_code,
            200,
        )
        self.order.refresh_from_db()
        self.assertEqual(self.order.order_status, LabOrder.Status.TEST_FINISHED)
        issued_report = self.action(
            'suzhou_v2',
            'issue_report',
            report_no='RPT-V2-001',
            final_conclusion='三条路径全部完成，结论合格',
            report_files=SimpleUploadedFile('RPT-V2-001.docx', b'uploaded-report', content_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document'),
        )
        self.assertEqual(issued_report.status_code, 200)
        self.assertTrue(issued_report.json()['report']['has_file'])
        self.assertRegex(issued_report.json()['report']['download_url'], r'^/api/reports/\d+/download/$')
        self.order.refresh_from_db()
        self.assertEqual(self.order.order_status, LabOrder.Status.REPORT_REVIEW)
        report = self.order.reports.get()
        self.assertEqual(report.create_quality_user, self.users['suzhou_v2'])
        self.assertEqual(report.report_type, TestReport.ReportType.FORMAL)
        self.assertTrue(report.report_file.name.endswith('.docx'))
        self.assertEqual(report.report_file.size, len(b'uploaded-report'))
        detail = self.client.get(reverse('order_detail', args=[self.order.order_no]))
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.json()['order']['report_records'][0]['report_no'], report.report_no)
        self.assertTrue(detail.json()['order']['report_records'][0]['has_file'])
        download = self.client.get(reverse('download_test_report', args=[report.id]))
        self.assertEqual(download.status_code, 200)
        self.assertEqual(download['Content-Type'], 'application/vnd.openxmlformats-officedocument.wordprocessingml.document')
        self.assertEqual(b''.join(download.streaming_content), b'uploaded-report')
        self.client.force_login(self.users['quality_v1'])
        self.assertEqual(self.client.get(reverse('download_test_report', args=[report.id])).status_code, 403)


class LabDeviceSchedulingTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        group = Group.objects.get_or_create(name='实验室负责人')[0]
        self.manager = user_model.objects.create_user(username='device_manager', password='password123')
        self.manager.groups.add(group)
        self.device = LabDevice.objects.create(
            device_code='DEVICE-SZ-001', device_name='冲突验证台', lab_type=LabDevice.LabType.LAB,
        )
        self.order = LabOrder.objects.create(
            order_no='DEVICE-ORDER-001', customer_name='设备排期客户', project_name='设备排期验证',
            test_demand='振动耐久试验', test_standard='GB/T 2423.10', total_quote='10000.00',
            order_status=LabOrder.Status.SCHEDULING, workflow_version=LabOrder.WorkflowVersion.LAB_DIRECT,
            lead_lab_manager=self.manager, sales_confirmed_at=timezone.now(),
        )
        self.schedule = SchedulePlan.objects.create(
            order=self.order, test_type=SchedulePlan.TestType.LAB, lab_manager=self.manager,
            quality_user=self.manager, remark='振动耐久试验',
        )

    def action(self, action, **payload):
        self.client.force_login(self.manager)
        return self.client.post(
            reverse('lims_action'),
            data={'action': action, 'order_no': self.order.order_no, 'schedule_id': self.schedule.id, **payload},
            content_type='application/json',
        )

    def test_device_availability_and_conflict_are_enforced(self):
        self.client.force_login(self.manager)
        available = self.client.get(reverse('lab_device_availability'), {
            'schedule_id': self.schedule.id, 'start_date': '2026-09-01', 'end_date': '2026-09-05',
        })
        self.assertEqual(available.status_code, 200)
        selected = next(item for item in available.json()['devices'] if item['id'] == self.device.id)
        self.assertTrue(selected['available'])

        first = self.action(
            'schedule_assign', device_id=self.device.id,
            plan_start_time='2026-09-01', plan_end_time='2026-09-05',
        )
        self.assertEqual(first.status_code, 200)

        other_order = LabOrder.objects.create(
            order_no='DEVICE-ORDER-002', customer_name='冲突客户', project_name='冲突订单',
            test_demand='同台试验', total_quote='8000.00', order_status=LabOrder.Status.SCHEDULING,
            workflow_version=LabOrder.WorkflowVersion.LAB_DIRECT, lead_lab_manager=self.manager,
        )
        other_schedule = SchedulePlan.objects.create(
            order=other_order, test_type=SchedulePlan.TestType.LAB, lab_manager=self.manager,
            quality_user=self.manager, remark='同台试验',
        )
        conflict = self.client.post(
            reverse('lims_action'),
            data={
                'action': 'schedule_assign', 'order_no': other_order.order_no, 'schedule_id': other_schedule.id,
                'device_id': self.device.id, 'plan_start_time': '2026-09-04', 'plan_end_time': '2026-09-08',
            },
            content_type='application/json',
        )
        self.assertEqual(conflict.status_code, 400)
        self.assertIn('排期冲突', conflict.json()['error'])

    def test_rescheduling_preserves_history_without_returning_to_sales_confirmation(self):
        payload = dict(device_id=self.device.id, plan_start_time='2026-09-22', plan_end_time='2026-09-22')
        self.assertEqual(self.action('schedule_assign', **payload).status_code, 200)
        confirmed = timezone.now()
        self.order.sales_confirmed_at = confirmed
        self.order.order_status = LabOrder.Status.TESTING
        self.order.save()
        self.assertEqual(self.action('schedule_assign', **payload).status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.sales_confirmed_at, confirmed)
        payload['plan_end_time'] = '2026-09-23'
        self.assertEqual(self.action('schedule_assign', **payload).status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.sales_confirmed_at, confirmed)
        self.assertEqual(self.order.order_status, LabOrder.Status.TESTING)

    def test_new_unscheduled_task_precedes_legacy_change_backlog(self):
        old_order = LabOrder.objects.create(order_no='LEGACY-BACKLOG', workflow_version=1, order_status=3)
        SchedulePlan.objects.create(order=old_order, test_type=1, lab_manager=self.manager, schedule_status=2)
        self.client.force_login(self.manager)
        response = self.client.get(reverse('laboratory_orders'), {'scope': 'assigned', 'page_size': 10})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['items'][0]['id'], self.schedule.id)

    def test_failed_schedule_preserves_confirmation_and_does_not_allocate_device(self):
        confirmed = self.order.sales_confirmed_at
        response = self.action('schedule_assign', device_id=self.device.id, plan_start_time='2026-09-23', plan_end_time='2026-09-22')
        self.assertEqual(response.status_code, 400)
        self.order.refresh_from_db()
        self.schedule.refresh_from_db()
        self.assertEqual(self.order.sales_confirmed_at, confirmed)
        self.assertIsNone(self.schedule.scheduled_at)
        self.assertIsNone(self.schedule.device_id)

    def test_device_crud_and_historical_delete_protection(self):
        self.client.force_login(self.manager)
        created = self.client.post(
            reverse('lab_devices'),
            data={'device_code': 'DEVICE-SZ-NEW', 'device_name': '新设备', 'model_spec': 'TEST'},
            content_type='application/json',
        )
        self.assertEqual(created.status_code, 201)
        device_id = created.json()['device']['id']
        updated = self.client.patch(
            reverse('lab_device_detail', args=[device_id]),
            data={'device_code': 'DEVICE-UPDATED-001', 'device_name': '新设备（已维护）', 'device_status': LabDevice.Status.MAINTENANCE},
            content_type='application/json',
        )
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json()['device']['device_code'], 'DEVICE-UPDATED-001')
        self.assertEqual(updated.json()['device']['status'], '维修中')

        duplicate = self.client.patch(
            reverse('lab_device_detail', args=[device_id]),
            data={'device_code': self.device.device_code},
            content_type='application/json',
        )
        self.assertEqual(duplicate.status_code, 400)
        self.assertIn('设备编号已存在', duplicate.json()['error'])
        self.assertEqual(self.client.delete(reverse('lab_device_detail', args=[device_id])).status_code, 200)

        self.schedule.device = self.device
        self.schedule.save(update_fields=['device', 'update_time'])
        protected = self.client.delete(reverse('lab_device_detail', args=[self.device.id]))
        self.assertEqual(protected.status_code, 400)
        self.assertIn('不能删除', protected.json()['error'])


class LaboratoryOperatorTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        manager_group, _ = Group.objects.get_or_create(name='实验室负责人')
        operator_group, _ = Group.objects.get_or_create(name='实验室操作员')
        self.manager = user_model.objects.create_user(username='operator_manager', password='password123')
        self.manager.groups.add(manager_group)
        LabStaffProfile.objects.update_or_create(
            user=self.manager,
            defaults={'lab_type': LabDevice.LabType.LAB, 'position': LabStaffProfile.Position.MANAGER},
        )
        self.operator = user_model.objects.create_user(username='lab_operator', password='password123')
        self.operator.groups.add(operator_group)
        LabStaffProfile.objects.create(
            user=self.operator,
            lab_type=LabDevice.LabType.LAB,
            position=LabStaffProfile.Position.OPERATOR,
        )
        self.device = LabDevice.objects.create(
            device_code='OP-SZ-001', device_name='操作员测试台', lab_type=LabDevice.LabType.LAB,
        )
        self.order = LabOrder.objects.create(
            order_no='OPERATOR-FLOW-001', customer_name='操作员流程客户', project_name='操作员权限验证',
            test_demand='振动耐久试验', test_standard='GB/T 2423.10', total_quote='12000.00',
            order_status=LabOrder.Status.SCHEDULING, workflow_version=LabOrder.WorkflowVersion.LAB_DIRECT,
            lead_lab_manager=self.manager, sales_confirmed_at=timezone.now(),
        )
        self.schedule = SchedulePlan.objects.create(
            order=self.order, test_type=SchedulePlan.TestType.LAB, lab_manager=self.manager,
            quality_user=self.manager, remark='振动耐久试验',
        )

    def action(self, action, **payload):
        self.client.force_login(self.operator)
        data = {'action': action, 'order_no': self.order.order_no, 'schedule_id': self.schedule.id, **payload}
        if 'sample_photos' in payload or 'report_files' in payload:
            return self.client.post(reverse('lims_action'), data=data)
        return self.client.post(
            reverse('lims_action'),
            data=data,
            content_type='application/json',
        )

    def test_operator_runs_assigned_lab_flow_and_writes_structured_history(self):
        self.assertEqual(self.action(
            'schedule_assign', device_id=self.device.id,
            plan_start_time='2026-10-01', plan_end_time='2026-10-03',
            sample_arrived='true',
            sample_photos=SimpleUploadedFile('operator-sample.png', b'fake-png-content', content_type='image/png'),
        ).status_code, 200)
        self.assertEqual(self.action('start_test').status_code, 200)
        missing_result = self.action(
            'end_test', test_raw_data='缺少结构化结果', test_conclusion_temp='不应结束',
        )
        self.assertEqual(missing_result.status_code, 400)
        self.assertIn('请选择实验结果', missing_result.json()['error'])
        self.assertEqual(self.action(
            'end_test', result_status=Experiment.Result.PASS,
            test_raw_data='振动数据记录完整', test_conclusion_temp='试验合格',
        ).status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.order_status, LabOrder.Status.RESULT_PENDING)
        self.schedule.refresh_from_db()
        self.assertEqual(self.schedule.schedule_status, SchedulePlan.Status.ENDED)
        dashboard = self.client.get(reverse('lims_dashboard'))
        self.assertEqual(dashboard.status_code, 200)
        dashboard_order = dashboard.json()['order_groups']['orders'][0]
        self.assertEqual(dashboard_order['status_key'], LabOrder.Status.RESULT_PENDING)
        self.assertEqual(dashboard_order['status'], '实验已结束待提交结果')
        self.client.force_login(self.manager)
        report_before_submit = self.client.post(
            reverse('lims_action'),
            data={
                'action': 'issue_report',
                'order_no': self.order.order_no,
                'report_no': 'RPT-RESULT-PENDING-001',
                'report_type': TestReport.ReportType.DATA_ONLY,
                'final_conclusion': '尚未提交结果',
            },
            content_type='application/json',
        )
        self.assertEqual(report_before_submit.status_code, 400)
        self.assertIn('未提交', report_before_submit.json()['error'])
        self.client.force_login(self.operator)
        self.assertEqual(self.action('submit_test').status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.order_status, LabOrder.Status.TEST_FINISHED)
        issued_report = self.action(
            'issue_report',
            report_no='RPT-RESULT-PENDING-001',
            final_conclusion='检测项目全部合格',
        )
        self.assertEqual(issued_report.status_code, 200)

        action_codes = set(
            WorkflowEvent.objects.filter(order=self.order, actor=self.operator).exclude(action_code='')
            .values_list('action_code', flat=True)
        )
        self.assertTrue({
            'lab_schedule_assign', 'lab_test_start', 'lab_test_end', 'lab_test_result_submit',
        }.issubset(action_codes))
        self.assertIn('lab_report_issue', action_codes)
        self.assertFalse(WorkflowEvent.objects.filter(
            order=self.order, actor=self.manager, action_code='lab_report_issue',
        ).exists())
        report = self.order.reports.get()
        self.assertEqual(report.report_type, TestReport.ReportType.FORMAL)
        self.assertFalse(report.report_file)
        schedule_event = WorkflowEvent.objects.get(order=self.order, action_code='lab_schedule_assign')
        self.assertEqual(schedule_event.schedule, self.schedule)
        self.assertIn('device', schedule_event.change_data)
        self.assertIn('sample_arrived', schedule_event.change_data)
        self.assertEqual(self.order.experiments.get().test_operator, self.operator)

    def test_operator_cannot_start_test_before_sample_arrives(self):
        self.assertEqual(self.action(
            'schedule_assign', device_id=self.device.id,
            plan_start_time='2026-10-01', plan_end_time='2026-10-03', sample_arrived='false',
        ).status_code, 200)
        response = self.action('start_test')
        self.assertEqual(response.status_code, 400)
        self.assertIn('样品尚未到达', response.json()['error'])

    def test_operator_records_sample_outbound_and_lifecycle_details(self):
        self.order.expect_sample_arrive = timezone.make_aware(timezone.datetime(2026, 10, 1, 9, 0))
        self.order.save(update_fields=['expect_sample_arrive', 'update_time'])
        self.assertEqual(self.action(
            'schedule_assign', device_id=self.device.id,
            plan_start_time='2026-10-01', plan_end_time='2026-10-03', sample_arrived='true',
            sample_photos=SimpleUploadedFile('outbound-sample.png', b'fake-png-content', content_type='image/png'),
        ).status_code, 200)

        too_early = self.action('sample_outbound')
        self.assertEqual(too_early.status_code, 400)
        self.assertIn('试验尚未完成', too_early.json()['error'])

        self.assertEqual(self.action('start_test').status_code, 200)
        self.assertEqual(self.action(
            'end_test', result_status=Experiment.Result.PASS,
            test_raw_data='出库流程试验数据', test_conclusion_temp='试验完成',
        ).status_code, 200)
        outbound = self.action('sample_outbound')
        self.assertEqual(outbound.status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.order_status, LabOrder.Status.RESULT_PENDING)
        self.assertEqual(self.action('submit_test').status_code, 200)

        sample = self.schedule.samples.get()
        self.assertEqual(sample.sample_status, Sample.Status.RETURNED)
        self.assertEqual(sample.outbound_by, self.operator)
        self.assertIsNotNone(sample.outbound_time)
        self.assertTrue(WorkflowEvent.objects.filter(
            order=self.order,
            schedule=self.schedule,
            actor=self.operator,
            action_code='lab_sample_outbound',
        ).exists())

        detail = self.client.get(reverse('order_detail', args=[self.order.order_no]))
        self.assertEqual(detail.status_code, 200)
        records = detail.json()['order']['sample_records']
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['sample_no'], sample.sample_no)
        self.assertEqual(records[0]['expected_arrive_time'], '2026-10-01 09:00')
        self.assertTrue(records[0]['actual_arrive_time'])
        self.assertTrue(records[0]['outbound_time'])
        self.assertEqual(records[0]['outbound_by'], self.operator.username)
        self.assertEqual(records[0]['photos'][0]['name'], 'outbound-sample.png')
        experiment_records = detail.json()['order']['experiment_records']
        self.assertEqual(len(experiment_records), 1)
        self.assertEqual(experiment_records[0]['result'], '合格')
        self.assertEqual(experiment_records[0]['operator'], self.operator.username)
        self.assertTrue(experiment_records[0]['ended_at'])

    def test_arrived_status_requires_sample_photo(self):
        response = self.action(
            'schedule_assign', device_id=self.device.id,
            plan_start_time='2026-10-01', plan_end_time='2026-10-03', sample_arrived='true',
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn('必须上传至少一张样品照片', response.json()['error'])
        self.schedule.refresh_from_db()
        self.assertFalse(self.schedule.sample_arrived)

    def test_operator_can_query_and_export_only_own_laboratory(self):
        unassigned_order = LabOrder.objects.create(
            order_no='LAB-UNASSIGNED-001',
            customer_name='待指定负责人客户',
            project_name='待指定负责人试验',
            test_demand='验证历史空负责人排期兼容性',
            workflow_version=LabOrder.WorkflowVersion.LAB_DIRECT,
        )
        unassigned_schedule = SchedulePlan.objects.create(
            order=unassigned_order,
            test_type=SchedulePlan.TestType.LAB,
            schedule_status=SchedulePlan.Status.NEW,
        )
        self.client.force_login(self.operator)
        all_response = self.client.get(reverse('laboratory_orders'), {'lab_type': 1, 'page_size': 500})
        self.assertEqual(all_response.status_code, 200)
        unassigned_item = next(
            item for item in all_response.json()['items'] if item['id'] == unassigned_schedule.id
        )
        self.assertEqual(unassigned_item['lab_type'], 1)
        self.assertEqual(unassigned_item['lab_manager_username'], '')

        unified_response = self.client.get(reverse('laboratory_orders'), {'lab_type': 0, 'page_size': 500})
        self.assertEqual(unified_response.status_code, 200)
        self.assertEqual(unified_response.json()['lab_type'], 1)
        unified_ids = {item['id'] for item in unified_response.json()['items']}
        self.assertIn(self.schedule.id, unified_ids)
        self.assertIn(unassigned_schedule.id, unified_ids)

        response = self.client.get(reverse('laboratory_orders'), {'lab_type': 1, 'keyword': '操作员'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['total'], 1)
        self.assertEqual(response.json()['items'][0]['order_no'], self.order.order_no)

        denied = self.client.get(reverse('laboratory_orders'), {'lab_type': 2})
        self.assertEqual(denied.status_code, 200)
        self.assertEqual(denied.json()['lab_type'], 1)
        exported = self.client.get(reverse('laboratory_orders_export'), {
            'lab_type': 1, 'schedule_ids': str(self.schedule.id),
        })
        self.assertEqual(exported.status_code, 200)
        self.assertIn('spreadsheetml', exported['Content-Type'])
        workbook = load_workbook(BytesIO(exported.content), read_only=True)
        rows = list(workbook.active.iter_rows(values_only=True))
        self.assertEqual(rows[1][1], self.order.order_no)

    def test_laboratory_orders_use_operation_priority_and_keep_filters(self):
        def create_schedule(suffix, status, arrived, start_day):
            order = LabOrder.objects.create(
                order_no=f'LAB-SORT-{suffix}',
                customer_name=f'排序客户-{suffix}',
                project_name=f'排序验证-{suffix}',
                test_demand='实验室列表排序验证',
                total_quote='1000.00',
                order_status=(
                    LabOrder.Status.TESTING
                    if status == SchedulePlan.Status.RUNNING
                    else LabOrder.Status.SCHEDULING
                ),
                workflow_version=LabOrder.WorkflowVersion.LAB_DIRECT,
                lead_lab_manager=self.manager,
            )
            return SchedulePlan.objects.create(
                order=order,
                test_type=SchedulePlan.TestType.LAB,
                lab_manager=self.manager,
                quality_user=self.manager,
                plan_start_time=timezone.make_aware(timezone.datetime(2026, 10, start_day)),
                plan_end_time=timezone.make_aware(timezone.datetime(2026, 10, start_day + 1)),
                sample_arrived=arrived,
                schedule_status=status,
                remark=f'排序验证-{suffix}',
                scheduled_at=timezone.now(),
            )

        change_pending = create_schedule('CHANGE', SchedulePlan.Status.CHANGE_PENDING, False, 5)
        ready_later = create_schedule('READY-LATER', SchedulePlan.Status.NEW, True, 8)
        ready_earlier = create_schedule('READY-EARLIER', SchedulePlan.Status.NEW, True, 3)
        running = create_schedule('RUNNING', SchedulePlan.Status.RUNNING, True, 2)
        ended = create_schedule('ENDED', SchedulePlan.Status.ENDED, True, 4)
        waiting_sample = create_schedule('WAITING-SAMPLE', SchedulePlan.Status.NEW, False, 1)
        finished = create_schedule('FINISHED', SchedulePlan.Status.FINISHED, True, 1)

        self.client.force_login(self.operator)
        response = self.client.get(reverse('laboratory_orders'), {
            'lab_type': 1,
            'keyword': '排序验证',
            'page_size': 100,
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [item['id'] for item in response.json()['items']],
            [
                change_pending.id,
                ready_earlier.id,
                ready_later.id,
                running.id,
                ended.id,
                waiting_sample.id,
                finished.id,
            ],
        )

        filtered = self.client.get(reverse('laboratory_orders'), {
            'lab_type': 1,
            'keyword': '排序验证',
            'schedule_status': SchedulePlan.Status.NEW,
            'page_size': 100,
        })
        self.assertEqual(filtered.status_code, 200)
        self.assertEqual(
            [item['id'] for item in filtered.json()['items']],
            [ready_earlier.id, ready_later.id, waiting_sample.id],
        )

    def test_laboratory_orders_exclude_closed_and_cancelled_history(self):
        closed_order = LabOrder.objects.create(
            order_no='LAB-CLOSED-001', customer_name='已办结客户', project_name='历史办结订单',
            test_demand='不应进入实验操作队列', order_status=LabOrder.Status.INVOICED_CLOSED,
            workflow_version=LabOrder.WorkflowVersion.LAB_DIRECT, lead_lab_manager=self.manager,
        )
        cancelled_order = LabOrder.objects.create(
            order_no='LAB-CANCELLED-001', customer_name='已退单客户', project_name='历史退单订单',
            test_demand='不应进入实验操作队列', order_status=LabOrder.Status.CANCELLED,
            workflow_version=LabOrder.WorkflowVersion.LAB_DIRECT, lead_lab_manager=self.manager,
        )
        closed_schedule = SchedulePlan.objects.create(
            order=closed_order, test_type=SchedulePlan.TestType.LAB,
            lab_manager=self.manager, schedule_status=SchedulePlan.Status.FINISHED,
        )
        cancelled_schedule = SchedulePlan.objects.create(
            order=cancelled_order, test_type=SchedulePlan.TestType.LAB,
            lab_manager=self.manager, schedule_status=SchedulePlan.Status.NEW,
        )

        self.client.force_login(self.manager)
        response = self.client.get(reverse('laboratory_orders'), {'lab_type': 1, 'page_size': 500})
        self.assertEqual(response.status_code, 200)
        returned_ids = {item['id'] for item in response.json()['items']}
        self.assertNotIn(closed_schedule.id, returned_ids)
        self.assertNotIn(cancelled_schedule.id, returned_ids)

    def test_operator_cannot_manage_devices(self):
        self.client.force_login(self.operator)
        response = self.client.post(
            reverse('lab_devices'),
            data={'device_code': 'DENIED-001', 'device_name': '不应创建'},
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 403)
