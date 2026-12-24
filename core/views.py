import json
import hashlib
import calendar
import mimetypes
import re
import time as time_module
from io import BytesIO
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import quote

from django.conf import settings
from django.contrib.auth import authenticate, get_user_model, login, logout
from django.contrib.auth.models import Group
from django.core.files.storage import default_storage
from django.db import IntegrityError, connection, transaction
from django.db.models import Case, Count, F, IntegerField, Prefetch, Q, Sum, Value, When
from django.http import FileResponse, HttpResponse, HttpResponseNotAllowed, HttpResponseNotFound, JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .models import BusinessReview, ChangeRequest, Experiment, Invoice, LabDevice, LabOrder, LabStaffProfile, OrderDocument, OrderPayment, OutsourceRequirement, ReportAudit, Sample, SamplePhoto, SchedulePlan, TestReport, TestStandard, WorkflowEvent
from .branding import COMPANY_NAME, SYSTEM_NAME


ROLE_SALES = '销售'
ROLE_SALES_MANAGER = '销售经理'
ROLE_BUSINESS = '商务'  # Retired role; retained only for historical references.
ROLE_BUSINESS_DEPT = '商务部'
ROLE_TECH = '技术'
ROLE_QUALITY = '质量部'
# 统一后的实验室岗位；数据库中的历史岗位会在迁移时归并。
ROLE_LAB_MANAGER = '实验室负责人'
ROLE_LAB_OPERATOR = '实验室操作员'
ROLE_LEGACY_LAB_OPERATOR = '实验操作员'
ROLE_OUTSOURCE = '委外供应商'
ROLE_GENERAL_MANAGER = '常务副总经理'
ROLE_ACCOUNTING = '会计'
ROLE_CHAIRMAN = '总经理'
ROLE_DEPUTY_MANAGER = '副总经理'
ROLE_GENERAL_OFFICE = '总经办'
ROLE_BUSINESS_STAFF = '商务部员工'
ROLE_MARKETING_MANAGER = '市场部部长'
GLOBAL_READ_ONLY_ROLES = {
    ROLE_DEPUTY_MANAGER,
    ROLE_GENERAL_OFFICE,
    ROLE_MARKETING_MANAGER,
}
INTERNAL_LAB_TYPES = (LabDevice.LabType.LAB,)
VALID_ROLES = [
    ROLE_SALES,
    ROLE_SALES_MANAGER,
    ROLE_BUSINESS_DEPT,
    ROLE_QUALITY,
    ROLE_LAB_MANAGER,
    ROLE_LAB_OPERATOR,
    ROLE_LEGACY_LAB_OPERATOR,
    ROLE_OUTSOURCE,
    ROLE_GENERAL_MANAGER,
    ROLE_ACCOUNTING,
    ROLE_CHAIRMAN,
    ROLE_DEPUTY_MANAGER,
    ROLE_GENERAL_OFFICE,
    ROLE_BUSINESS_STAFF,
    ROLE_MARKETING_MANAGER,
]

CORRUPTED_TEXT_PATTERN = re.compile(r'\?{3,}')


def _display_test_type(test_type):
    """Expose one unified laboratory label while retaining internal routing IDs."""
    if test_type in INTERNAL_LAB_TYPES:
        return '实验室'
    return dict(SchedulePlan.TestType.choices).get(test_type, '')


def frontend(request):
    index_path = settings.BASE_DIR / 'static' / 'frontend' / 'index.html'
    if not index_path.exists():
        return HttpResponseNotFound(
            'Vue frontend has not been built. Run: cd frontend && pnpm build'
        )
    return HttpResponse(index_path.read_text(encoding='utf-8'))


def health_check(request):
    """Expose a minimal production health signal without exposing business data."""
    checked_at = timezone.now().isoformat()
    started = time_module.perf_counter()
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1')
            cursor.fetchone()
        return JsonResponse({'ok': True, 'service': 'ok', 'database': 'ok', 'db_ms': round((time_module.perf_counter() - started) * 1000, 2), 'checked_at': checked_at})
    except Exception:
        return JsonResponse({'ok': False, 'service': 'ok', 'database': 'error', 'checked_at': checked_at}, status=503)


def _is_chairman(user):
    return bool(
        user
        and user.is_authenticated
        and (user.is_superuser or user.groups.filter(name=ROLE_CHAIRMAN).exists())
    )


def _roles(user):
    if not user.is_authenticated:
        return []
    valid_role_set = set(VALID_ROLES)
    roles = [
        name
        for name in user.groups.values_list('name', flat=True)
        if name in valid_role_set
    ]
    if _is_chairman(user) and ROLE_CHAIRMAN not in roles:
        roles.insert(0, ROLE_CHAIRMAN)
    return roles


def _display_user(user):
    if not user:
        return ''
    return user.first_name or user.username


def _display_datetime(value):
    if not value:
        return ''
    if timezone.is_aware(value):
        value = timezone.localtime(value)
    return value.strftime('%Y-%m-%d %H:%M')


def _display_date(value):
    if not value:
        return ''
    if timezone.is_aware(value):
        value = timezone.localtime(value)
    return value.date().isoformat()


def _lab_profile(user):
    if not user or not user.is_authenticated:
        return None
    try:
        profile = user.lims_lab_profile
    except LabStaffProfile.DoesNotExist:
        return None
    return profile if profile.is_active else None


def _user_lab_type(user):
    profile = _lab_profile(user)
    if profile:
        return LabDevice.LabType.LAB
    return None


def _is_lab_manager(user):
    roles = set(_roles(user))
    profile = _lab_profile(user)
    return bool(
        ROLE_LAB_MANAGER in roles
        or (profile and profile.position == LabStaffProfile.Position.MANAGER)
    )


def _is_lab_operator(user):
    profile = _lab_profile(user)
    return bool(
        {ROLE_LAB_OPERATOR, ROLE_LEGACY_LAB_OPERATOR}.intersection(_roles(user))
        and profile
        and profile.position == LabStaffProfile.Position.OPERATOR
    )


def _lab_schedule_query(_lab_type=None):
    """Return the unified laboratory task scope.

    The optional argument is retained for compatibility with older callers;
    it is intentionally ignored because the system now has one laboratory.
    """
    return (
        Q(test_type=SchedulePlan.TestType.LAB)
        | Q(test_type=SchedulePlan.TestType.OUTSOURCE)
    )


def _can_schedule_task(user, schedule):
    return ROLE_BUSINESS_DEPT in _roles(user) or _can_operate_schedule(user, schedule)


def _can_operate_schedule(user, schedule):
    if _is_chairman(user):
        return True
    if _is_lab_operator(user):
        if schedule.test_type == SchedulePlan.TestType.LAB:
            return True
        return schedule.test_type == SchedulePlan.TestType.OUTSOURCE
    return schedule.lab_manager_id == user.id


def _can_view_finance(user):
    roles = set(_roles(user))
    return bool(_is_chairman(user) or ROLE_GENERAL_MANAGER in roles or ROLE_ACCOUNTING in roles)


def _can_view_order_contracts(user, order):
    """订单合同对业务管理、管理层、会计和订单创建销售开放。"""
    if not user or not user.is_authenticated:
        return False
    roles = set(_roles(user))
    return bool(
        _is_chairman(user)
        or ROLE_GENERAL_MANAGER in roles
        or ROLE_ACCOUNTING in roles
        or ROLE_BUSINESS_DEPT in roles
        or GLOBAL_READ_ONLY_ROLES.intersection(roles)
        or order.sale_user_id == user.id
    )


def _can_view_order_amounts(user):
    """实验室负责人和实验操作员不接触报价及委外金额。"""
    roles = set(_roles(user)) if user and user.is_authenticated else set()
    return not bool({ROLE_LAB_MANAGER, ROLE_LAB_OPERATOR, ROLE_LEGACY_LAB_OPERATOR, ROLE_BUSINESS_STAFF}.intersection(roles))


def _user_payload(user):
    if not user.is_authenticated:
        return {'authenticated': False}
    roles = _roles(user)
    profile = _lab_profile(user)
    lab_roles = {ROLE_LAB_MANAGER, ROLE_LAB_OPERATOR, ROLE_LEGACY_LAB_OPERATOR}
    lab_name = '实验室' if lab_roles.intersection(roles) else ''
    return {
        'authenticated': True,
        'id': user.id,
        'username': user.username,
        'email': user.email,
        'display_name': user.first_name or user.username,
        'roles': roles,
        'is_chairman': _is_chairman(user),
        'is_staff': user.is_staff,
        'is_superuser': user.is_superuser,
        'lab_type': LabDevice.LabType.LAB if profile else _user_lab_type(user),
        'lab_name': lab_name,
        'lab_position': profile.get_position_display() if profile else '',
    }


def _orders_for_user(user):
    orders = LabOrder.objects.select_related(
        'sale_user', 'lead_lab_manager', 'outsource_requirement'
    ).prefetch_related(
        'documents',
        Prefetch(
            'reviews',
            queryset=BusinessReview.objects.only(
                'id', 'order_id', 'review_result', 'biz_review_user_id',
                'tech_review_user_id', 'create_time',
            ).order_by('id'),
            to_attr='payload_reviews',
        ),
        Prefetch(
            'reports',
            queryset=TestReport.objects.order_by('-update_time', '-create_time', '-id'),
            to_attr='payload_reports',
        ),
        Prefetch('schedules', queryset=SchedulePlan.objects.only('id', 'order_id', 'scheduled_at', 'schedule_status'), to_attr='payload_schedules'),
    )
    if _is_chairman(user):
        return orders

    roles = set(_roles(user))
    if ROLE_SALES_MANAGER in roles or ROLE_BUSINESS_DEPT in roles or ROLE_BUSINESS_STAFF in roles or GLOBAL_READ_ONLY_ROLES.intersection(roles):
        return orders
    query = Q()
    if (ROLE_SALES in roles or ROLE_BUSINESS_DEPT in roles):
        query |= Q(sale_user=user)
    if ROLE_QUALITY in roles:
        query |= Q(order_status__in=[
            LabOrder.Status.SCHEDULING,
            LabOrder.Status.TESTING,
            LabOrder.Status.RESULT_PENDING,
            LabOrder.Status.TEST_FINISHED,
            LabOrder.Status.REPORT_REVIEW,
        ], workflow_version=LabOrder.WorkflowVersion.LEGACY_QUALITY)
    if _is_lab_manager(user):
        query |= Q(
            schedules__lab_manager=user,
            order_status__in=[
                LabOrder.Status.SCHEDULING,
                LabOrder.Status.TESTING,
                LabOrder.Status.RESULT_PENDING,
                LabOrder.Status.TEST_FINISHED,
                LabOrder.Status.REPORT_REVIEW,
            ],
        ) | Q(lead_lab_manager=user)
    if _is_lab_operator(user):
        lab_type = _user_lab_type(user)
        if lab_type:
            query |= Q(
                schedules__in=SchedulePlan.objects.filter(_lab_schedule_query(lab_type)),
                order_status__in=[
                    LabOrder.Status.SCHEDULING,
                    LabOrder.Status.TESTING,
                    LabOrder.Status.RESULT_PENDING,
                    LabOrder.Status.TEST_FINISHED,
                    LabOrder.Status.REPORT_REVIEW,
                ],
            )
    if ROLE_OUTSOURCE in roles:
        query |= Q(execution_mode__in=[LabOrder.ExecutionMode.OUTSOURCE, LabOrder.ExecutionMode.MIXED])
    if ROLE_GENERAL_MANAGER in roles:
        query |= Q()
        return orders
    if ROLE_ACCOUNTING in roles:
        # 会计需要在订单任意节点登记阶段开票和回款，因此可查看全部订单；
        # 具体写入动作仍由各自的会计角色校验保护。
        return orders

    if not query:
        return orders.none()
    return orders.filter(query).distinct()


def _schedule_samples(schedule):
    prefetched = getattr(schedule, 'ordered_samples', None)
    if prefetched is not None:
        return prefetched
    return list(schedule.samples.select_related('quality_user', 'outbound_by').order_by('id'))


def _schedule_experiment(schedule):
    experiments = getattr(schedule, 'ordered_experiments', None)
    if experiments is not None:
        return experiments[0] if experiments else None
    return schedule.experiments.select_related('test_operator').order_by('-create_time').first()


def _sample_photo_payloads(schedule):
    photos = getattr(schedule, 'ordered_sample_photos', None)
    if photos is None:
        photos = schedule.sample_photos.all()
    return [
        {
            'id': photo.id,
            'name': photo.original_name,
            'size': photo.file_size,
            'url': f'/api/samples/photos/{photo.id}/',
        }
        for photo in photos
    ]


def _sample_lifecycle_payload(order):
    records = []
    for schedule in order.schedules.all():
        samples = _schedule_samples(schedule)
        photos = _sample_photo_payloads(schedule)
        if not samples:
            samples = [None]
        for sample in samples:
            actual_arrive_time = sample.actual_arrive_time if sample else schedule.sample_arrived_at
            records.append({
                'schedule_id': schedule.id,
                'sample_no': sample.sample_no if sample else '',
                'test_type': _display_test_type(schedule.test_type),
                'task_name': schedule.remark,
                'expected_arrive_time': _display_datetime(order.expect_sample_arrive),
                'actual_arrive_time': _display_datetime(actual_arrive_time),
                'outbound_time': _display_datetime(sample.outbound_time) if sample else '',
                'sample_status': sample.get_sample_status_display() if sample else ('样品已到' if schedule.sample_arrived else '样品未到'),
                'registered_by': _display_user(sample.quality_user) if sample else _display_user(schedule.sample_confirmed_by),
                'outbound_by': _display_user(sample.outbound_by) if sample else '',
                'photos': photos,
            })
    return records


def _experiment_lifecycle_payload(order):
    records = []
    for schedule in order.schedules.all():
        experiments = getattr(schedule, 'ordered_experiments', None)
        if experiments is None:
            experiments = schedule.experiments.select_related('test_operator').order_by('-create_time')
        for experiment in experiments:
            records.append({
                'schedule_id': schedule.id,
                'test_type': _display_test_type(schedule.test_type),
                'task_name': experiment.test_item_list or schedule.remark,
                'status': experiment.get_test_status_display(),
                'result_key': experiment.result_status,
                'result': experiment.get_result_status_display() if experiment.result_status else '',
                'started_at': _display_datetime(experiment.test_start_time),
                'ended_at': _display_datetime(experiment.test_end_time),
                'operator': _display_user(experiment.test_operator),
                'raw_data': experiment.test_raw_data,
                'conclusion': experiment.test_conclusion_temp,
            })
    return records


def _workflow_progress_payload(order, include_amounts=True):
    reviews = list(_current_reviews(order))
    schedules = list(order.schedules.all())
    reports = list(order.reports.all())
    invoices = list(order.invoices.all())

    business_passes = [review for review in reviews if review.review_result and review.biz_review_user_id]
    technical_passes = [review for review in reviews if review.review_result and review.tech_review_user_id]
    latest_business = max(
        business_passes,
        key=lambda review: review.review_time or review.create_time,
        default=None,
    )
    latest_technical = max(
        technical_passes,
        key=lambda review: review.review_time or review.create_time,
        default=None,
    )
    latest_report = max(reports, key=lambda report: report.update_time or report.create_time, default=None)
    report_audits = list(latest_report.audits.all()) if latest_report else []
    # A remade report starts a new review round; retain older audits only in history.
    if latest_report and latest_report.generated_at:
        report_audits = [
            audit for audit in report_audits
            if audit.audit_time >= latest_report.generated_at
        ]
    sales_audits = [audit for audit in report_audits if audit.audit_level == ReportAudit.Level.SALES]
    gm_audits = [audit for audit in report_audits if audit.audit_level == ReportAudit.Level.GENERAL_MANAGER]
    latest_sales_audit = max(sales_audits, key=lambda audit: audit.audit_time, default=None)
    latest_gm_audit = max(gm_audits, key=lambda audit: audit.audit_time, default=None)
    final_invoice = max(
        (
            invoice for invoice in invoices
            if invoice.invoice_stage == Invoice.Stage.FINAL
            and invoice.record_status == Invoice.RecordStatus.VALID
        ),
        key=lambda invoice: invoice.invoice_date or invoice.create_time,
        default=None,
    )
    preinvoices = [invoice for invoice in invoices if invoice.invoice_stage != Invoice.Stage.FINAL]
    is_v2 = order.workflow_version == LabOrder.WorkflowVersion.LAB_DIRECT

    schedule_count = len(schedules)
    planned_count = sum(
        bool(schedule.scheduled_at) and schedule.schedule_status != SchedulePlan.Status.CHANGE_PENDING
        if is_v2
        else bool(schedule.plan_start_time and schedule.plan_end_time)
        for schedule in schedules
    )
    latest_scheduling_time = max(
        (
            schedule.scheduled_at if is_v2 else schedule.update_time
            for schedule in schedules
            if (schedule.scheduled_at if is_v2 else schedule.update_time)
        ),
        default=None,
    )
    arrived_count = 0
    ended_count = 0
    submitted_count = 0
    for schedule in schedules:
        samples = _schedule_samples(schedule)
        experiments = getattr(schedule, 'ordered_experiments', None)
        if experiments is None:
            experiments = list(schedule.experiments.all())
        arrived = schedule.sample_arrived or any(sample.actual_arrive_time for sample in samples)
        if arrived:
            arrived_count += 1
        if schedule.schedule_status in [SchedulePlan.Status.ENDED, SchedulePlan.Status.FINISHED] or any(
            experiment.test_status in [Experiment.Status.ENDED, Experiment.Status.FINISHED]
            for experiment in experiments
        ):
            ended_count += 1
        if schedule.schedule_status == SchedulePlan.Status.FINISHED or any(
            experiment.test_status == Experiment.Status.FINISHED for experiment in experiments
        ):
            submitted_count += 1

    advanced_to_scheduling = order.order_status in [
        LabOrder.Status.SCHEDULING,
        LabOrder.Status.TESTING,
        LabOrder.Status.RESULT_PENDING,
        LabOrder.Status.TEST_FINISHED,
        LabOrder.Status.REPORT_REVIEW,
        LabOrder.Status.INVOICED_CLOSED,
    ]
    advanced_to_testing = order.order_status in [
        LabOrder.Status.TESTING,
        LabOrder.Status.RESULT_PENDING,
        LabOrder.Status.TEST_FINISHED,
        LabOrder.Status.REPORT_REVIEW,
        LabOrder.Status.INVOICED_CLOSED,
    ]
    experiments_ended = order.order_status in [
        LabOrder.Status.RESULT_PENDING,
        LabOrder.Status.TEST_FINISHED,
        LabOrder.Status.REPORT_REVIEW,
        LabOrder.Status.INVOICED_CLOSED,
    ] or bool(schedule_count and ended_count == schedule_count)
    results_submitted = order.order_status in [
        LabOrder.Status.TEST_FINISHED,
        LabOrder.Status.REPORT_REVIEW,
        LabOrder.Status.INVOICED_CLOSED,
    ] or bool(schedule_count and submitted_count == schedule_count)

    steps = [
        {
            'key': 'sales_order', 'sequence': 1, 'phase': 'intake', 'phase_title': '业务准入',
            'title': '销售下单', 'owner': '销售', 'state': 'completed',
            'detail': f'{_display_user(order.sale_user) or "销售"}创建订单',
            'time': _display_datetime(order.create_time),
        },
        {
            'key': 'business_review', 'sequence': 2, 'phase': 'intake', 'phase_title': '业务准入',
            'title': '商务评审', 'owner': '总经理', 'state': 'pending',
            'detail': _display_user(latest_business.biz_review_user) if latest_business else '核对报价、成本与交付条件',
            'time': _display_datetime(latest_business.review_time) if latest_business else '',
        },
        {
            'key': 'technical_review', 'sequence': 3, 'phase': 'intake', 'phase_title': '业务准入',
            'title': '技术评审', 'owner': '常务副总经理', 'state': 'pending',
            'detail': _display_user(latest_technical.tech_review_user) if latest_technical else '核对方法、标准与技术可行性',
            'time': _display_datetime(latest_technical.review_time) if latest_technical else '',
        },
        {
            'key': 'route_assignment', 'sequence': 4, 'phase': 'preparation', 'phase_title': '实施准备',
            'title': '路径与主责分配', 'owner': '常务副总经理' if is_v2 else '商务/质量部', 'state': 'pending',
            'detail': f'已分配{schedule_count}条执行路径' if schedule_count else '选择苏州、江阴、委外路径及主责负责人',
            'time': _display_datetime(min((schedule.create_time for schedule in schedules), default=None)),
        },
        {
            'key': 'scheduling', 'sequence': 5, 'phase': 'preparation', 'phase_title': '实施准备',
            'title': '排期排台', 'owner': '实验室/商务部' if is_v2 else '质量部', 'state': 'pending',
            'detail': f'{planned_count}/{schedule_count}条路径完成排期' if schedule_count else '等待执行路径分配',
            'time': _display_datetime(latest_scheduling_time),
        },
        {
            'key': 'sample_arrival', 'sequence': 7, 'phase': 'preparation', 'phase_title': '实施准备',
            'title': '样品到达确认', 'owner': '实验室' if is_v2 else '质量部', 'state': 'pending',
            'detail': f'{arrived_count}/{schedule_count}条路径已确认到样' if schedule_count else '等待排期后确认到样',
            'time': _display_datetime(max((schedule.sample_arrived_at for schedule in schedules if schedule.sample_arrived_at), default=None)),
        },
        {
            'key': 'experiment', 'sequence': 8, 'phase': 'execution', 'phase_title': '实验交付',
            'title': '实验执行', 'owner': '实验室/委外', 'state': 'pending',
            'detail': f'{ended_count}/{schedule_count}条路径实验已结束' if schedule_count else '等待样品与排期就绪',
            'time': _display_datetime(max((
                experiment.test_end_time
                for schedule in schedules
                for experiment in (getattr(schedule, 'ordered_experiments', None) or schedule.experiments.all())
                if experiment.test_end_time
            ), default=None)),
        },
        {
            'key': 'result_submission', 'sequence': 9, 'phase': 'execution', 'phase_title': '实验交付',
            'title': '提交实验结果', 'owner': '实验室/委外', 'state': 'pending',
            'detail': f'{submitted_count}/{schedule_count}条路径已提交结果' if schedule_count else '等待实验结束',
            'time': _display_datetime(max((
                schedule.update_time for schedule in schedules
                if schedule.schedule_status == SchedulePlan.Status.FINISHED
            ), default=None)),
        },
        {
            'key': 'report', 'sequence': 10, 'phase': 'execution', 'phase_title': '实验交付',
            'title': '出具检测报告', 'owner': '主责实验室' if is_v2 else '质量部', 'state': 'pending',
            'detail': f'{latest_report.report_no} · {latest_report.get_report_status_display()}' if latest_report else '等待全部结果提交',
            'time': _display_datetime(latest_report.update_time) if latest_report else '',
        },
        {
            'key': 'sales_audit', 'sequence': 11, 'phase': 'approval', 'phase_title': '审核结算',
            'title': '销售初审', 'owner': '销售', 'state': 'pending',
            'detail': latest_sales_audit.get_audit_result_display() if latest_sales_audit else '等待销售初审',
            'time': _display_datetime(latest_sales_audit.audit_time) if latest_sales_audit else '',
        },
        {
            'key': 'gm_audit', 'sequence': 12, 'phase': 'approval', 'phase_title': '审核结算',
            'title': '常务副总经理终审', 'owner': '常务副总经理', 'state': 'pending',
            'detail': latest_gm_audit.get_audit_result_display() if latest_gm_audit else (
                '等待常务副总经理终审' if latest_sales_audit and latest_sales_audit.audit_result == ReportAudit.Result.APPROVED
                else '等待销售初审通过'
            ),
            'time': _display_datetime(latest_gm_audit.audit_time) if latest_gm_audit else '',
        },
        {
            'key': 'final_invoice', 'sequence': 13, 'phase': 'approval', 'phase_title': '审核结算',
            'title': '最终总开票', 'owner': '会计', 'state': 'pending',
            'detail': (
                f'{final_invoice.invoice_no} · {final_invoice.invoice_amount:.2f}元'
                if final_invoice and include_amounts
                else ('已生成最终发票' if final_invoice else '终审通过后开票并办结')
            ),
            'time': _display_datetime(final_invoice.invoice_date) if final_invoice else '',
        },
    ]
    for sequence, step in enumerate(steps, start=1):
        step['sequence'] = sequence
    step_map = {step['key']: step for step in steps}

    completed = {
        'sales_order': True,
        'business_review': bool(latest_business or advanced_to_scheduling),
        'technical_review': bool(latest_technical or advanced_to_scheduling),
        # An execution path is only a completed preparation step when both
        # parallel reviews have passed.  This also keeps any legacy/invalid
        # schedule rows from making the workflow look legally advanced.
        'route_assignment': bool(
            (schedule_count and latest_business and latest_technical)
            or advanced_to_testing
        ),
        'scheduling': bool((schedule_count and planned_count == schedule_count) or advanced_to_testing),
        'sample_arrival': bool((schedule_count and arrived_count == schedule_count) or advanced_to_testing),
        'experiment': experiments_ended,
        'result_submission': results_submitted,
        'report': bool(latest_report and latest_report.report_status != TestReport.Status.DRAFT),
        'sales_audit': bool(latest_sales_audit and latest_sales_audit.audit_result == ReportAudit.Result.APPROVED),
        'gm_audit': bool(latest_gm_audit and latest_gm_audit.audit_result == ReportAudit.Result.APPROVED),
        'final_invoice': bool(final_invoice or order.order_status == LabOrder.Status.INVOICED_CLOSED),
    }
    for key, is_complete in completed.items():
        if is_complete:
            step_map[key]['state'] = 'completed'

    summary = order.get_order_status_display()
    current_keys = []
    if order.order_status == LabOrder.Status.CANCELLED:
        for step in steps[1:]:
            if step['state'] != 'completed':
                step['state'] = 'terminated'
        summary = '订单已退单，流程终止'
    elif order.order_status == LabOrder.Status.REVIEW_REJECTED:
        for key in ['business_review', 'technical_review']:
            if step_map[key]['state'] != 'completed':
                step_map[key]['state'] = 'rejected'
        summary = '评审驳回，等待销售修改或退单'
    elif latest_report and latest_report.report_status == TestReport.Status.REJECTED:
        if latest_gm_audit and latest_gm_audit.audit_result == ReportAudit.Result.REJECTED:
            step_map['gm_audit']['state'] = 'rejected'
        elif latest_sales_audit and latest_sales_audit.audit_result == ReportAudit.Result.REJECTED:
            step_map['sales_audit']['state'] = 'rejected'
        step_map['report']['state'] = 'current'
        current_keys = ['report']
        summary = '报告审核驳回，等待主责实验室重制'
    elif order.order_status == LabOrder.Status.PENDING_REVIEW:
        current_keys = [
            key for key in ['business_review', 'technical_review']
            if step_map[key]['state'] != 'completed'
        ] or ['route_assignment']
        summary = '商务与技术并行评审'
    elif order.order_status == LabOrder.Status.SCHEDULING:
        current_keys = [next(
            (key for key in ['route_assignment', 'scheduling', 'sample_arrival'] if step_map[key]['state'] != 'completed'),
            'experiment',
        )]
    elif order.order_status == LabOrder.Status.TESTING:
        current_keys = ['result_submission' if experiments_ended else 'experiment']
    elif order.order_status == LabOrder.Status.RESULT_PENDING:
        current_keys = ['result_submission']
        summary = '全部实验已结束，等待提交结果'
    elif order.order_status == LabOrder.Status.TEST_FINISHED:
        current_keys = ['report']
        summary = '实验结果已提交，等待实验室员工上传报告'
    elif order.order_status == LabOrder.Status.REPORT_REVIEW:
        if not latest_report or latest_report.report_status == TestReport.Status.DRAFT:
            current_keys = ['report']
            summary = '等待实验室员工上传报告'
        elif latest_report.report_status == TestReport.Status.SALES_REVIEW:
            current_keys = ['sales_audit']
            summary = '等待销售初审'
        elif latest_report.report_status == TestReport.Status.GM_REVIEW:
            current_keys = ['gm_audit']
            summary = '等待常务副总经理终审'
        elif latest_report.report_status == TestReport.Status.APPROVED:
            current_keys = ['final_invoice']
            summary = '待最终开票'
    for key in current_keys:
        if step_map[key]['state'] != 'completed':
            step_map[key]['state'] = 'current'

    state_labels = {
        'completed': '已完成',
        'current': '当前处理',
        'pending': '待处理',
        'rejected': '已驳回',
        'terminated': '已终止',
    }
    for step in steps:
        step['state_label'] = state_labels[step['state']]

    current_titles = [step_map[key]['title'] for key in current_keys]
    return {
        'summary': summary,
        'current_step': '、'.join(current_titles) if current_titles else ('流程已完成' if completed['final_invoice'] else summary),
        'completed_steps': sum(step['state'] == 'completed' for step in steps),
        'total_steps': len(steps),
        'preinvoice_count': len(preinvoices),
        'preinvoice_total': str(sum((invoice.invoice_amount for invoice in preinvoices), Decimal('0.00'))) if include_amounts else '',
        'steps': steps,
    }


def _outsource_requirement_payload(order, include_amounts=True):
    if not order.outsourced_execution:
        return None
    try:
        requirement = order.outsource_requirement
    except OutsourceRequirement.DoesNotExist:
        return None
    return {
        'outsource_company': requirement.outsource_company,
        'outsource_amount': str(requirement.outsource_amount) if include_amounts and requirement.outsource_amount is not None else '',
        'entrust_order_no': requirement.entrust_order_no,
        'undertaking_amount': str(requirement.undertaking_amount) if include_amounts and requirement.undertaking_amount is not None else '',
        'experiment_start_time': _display_datetime(requirement.experiment_start_time),
        'experiment_end_time': _display_datetime(requirement.experiment_end_time),
        'created_by': _display_user(requirement.created_by),
        'created_at': _display_datetime(requirement.create_time),
    }


def _execution_mode_label(order, schedules):
    if order.workflow_version == 2 and not schedules:
        return '待分配'
    schedule_types = [getattr(schedule, 'test_type', None) for schedule in schedules]
    if any(test_type is not None for test_type in schedule_types):
        labels = []
        if any(test_type in INTERNAL_LAB_TYPES for test_type in schedule_types):
            labels.append('实验室')
        if any(test_type == SchedulePlan.TestType.OUTSOURCE for test_type in schedule_types):
            labels.append('委外')
        if labels:
            return ' + '.join(labels)
    execution_mode = getattr(order, 'execution_mode', None)
    if execution_mode in INTERNAL_LAB_TYPES:
        return '实验室'
    return order.get_execution_mode_display()


def _order_payload(order, include_sample_records=False, viewer=None):
    sample_arrival = order.expect_sample_arrive
    sample_arrival_value = _display_date(sample_arrival)
    delivery = order.expect_delivery_time
    if delivery:
        delivery_value = _display_date(delivery)
    else:
        delivery_value = ''

    execution_attributes = []
    if order.autonomous_execution:
        execution_attributes.append('自主')
    if order.outsourced_execution:
        execution_attributes.append('委外')
    schedules = (
        order.payload_schedules
        if hasattr(order, 'payload_schedules')
        else list(order.schedules.all())
    )
    payload_reports = getattr(order, 'payload_reports', None)
    if payload_reports is None:
        payload_reports = list(order.reports.order_by('-update_time', '-create_time', '-id')[:1]) if order.pk and not order._state.adding else []
    latest_report = payload_reports[0] if payload_reports else None

    status_label = order.get_order_status_display()
    if order.order_status == LabOrder.Status.REPORT_REVIEW and latest_report:
        status_label = {
            TestReport.Status.SALES_REVIEW: '待销售初审',
        TestReport.Status.GM_REVIEW: '待常务副总经理终审',
            TestReport.Status.REJECTED: '审核驳回重制',
            TestReport.Status.APPROVED: '待最终开票',
        }.get(latest_report.report_status, status_label)

    can_view_contracts = _can_view_order_contracts(viewer, order)
    # 未明确传入查看者时默认不返回金额，避免动作响应或内部调用意外泄露报价。
    can_view_amounts = _can_view_order_amounts(viewer) if viewer is not None else False
    business_review_passed, technical_review_passed = _current_review_flags(order)
    workflow_action_keys = set()
    if order.order_status not in [LabOrder.Status.INVOICED_CLOSED, LabOrder.Status.CANCELLED]:
        for schedule in schedules:
            schedule_payload = _schedule_payload(schedule)
            execution_state = schedule_payload['execution_state']
            if schedule.schedule_status == SchedulePlan.Status.CHANGE_PENDING:
                workflow_action_keys.add('process_change')
                continue
            if schedule.test_type == SchedulePlan.TestType.OUTSOURCE:
                if execution_state in {'outsource', 'running'}:
                    workflow_action_keys.add('outsource_result')
                elif execution_state == 'result_pending':
                    workflow_action_keys.add('submit_test')
                continue
            if execution_state == 'ready':
                workflow_action_keys.add('start_test')
            elif execution_state == 'running':
                workflow_action_keys.add('end_test')
                workflow_action_keys.add('create_change')
            elif execution_state == 'result_pending':
                workflow_action_keys.add('submit_test')
    # 会计在订单列表中也必须能直接进入最终开票，避免订单已经完成终审、
    # 但订单列表仍只显示“无可操作”，把财务误导到错误的流程节点。
    if (
        viewer
        and ROLE_ACCOUNTING in set(_roles(viewer))
        and order.order_status not in [LabOrder.Status.INVOICED_CLOSED, LabOrder.Status.CANCELLED]
        and latest_report
        and latest_report.report_status == TestReport.Status.APPROVED
        and not order.invoices.filter(
            invoice_stage=Invoice.Stage.FINAL,
            record_status=Invoice.RecordStatus.VALID,
        ).exists()
    ):
        workflow_action_keys.add('invoice_create')
    # V2 技术评审可以先于商务评审完成，但路径与主责分配必须等两项
    # 评审都通过后才能真正执行。保留按钮是为了让技术评审人点击后
    # 得到明确的“商务评审未完成”提示，后端也会再次校验。
    if (
        viewer
        and ROLE_GENERAL_MANAGER in set(_roles(viewer))
        and order.workflow_version == LabOrder.WorkflowVersion.LAB_DIRECT
        and order.order_status == LabOrder.Status.PENDING_REVIEW
        and technical_review_passed
        and not order.schedules.exists()
    ):
        workflow_action_keys.add('route_assignment')
    payload = {
        'order_no': order.order_no,
        'contract_no': order.contract_no,
        'is_outsource': order.outsourced_execution,
        'customer': order.customer_name,
        'contact': order.customer_contact,
        'phone': order.customer_phone,
        'project_name': order.project_name,
        'industry_category': order.industry_category,
        'industry_label': order.get_industry_category_display(),
        'test_demand': order.test_demand,
        'test_method': order.test_method,
        'test_standard': order.test_standard,
        'status': status_label,
        'status_key': order.order_status,
        'execution_mode': _execution_mode_label(order, schedules),
        'execution_attributes': execution_attributes,
        'outsource_info': _outsource_requirement_payload(order, include_amounts=can_view_amounts),
        'workflow_version': order.workflow_version,
        'workflow_label': order.get_workflow_version_display(),
        'lead_lab_manager': _display_user(order.lead_lab_manager),
        'lead_lab_manager_username': order.lead_lab_manager.username if order.lead_lab_manager else '',
        'sales_confirmed': bool(order.sales_confirmed_at) and all(
            schedule.schedule_status != SchedulePlan.Status.CHANGE_PENDING for schedule in schedules
        ),
        'all_routes_scheduled': bool(schedules) and all(
            schedule.scheduled_at and schedule.schedule_status != SchedulePlan.Status.CHANGE_PENDING
            for schedule in schedules
        ),
        'expected_sample_arrival': sample_arrival_value,
        'expected_delivery_date': delivery_value,
        'total_quote': str(order.total_quote) if can_view_amounts else '',
        'can_view_amounts': can_view_amounts,
        'is_urgent': order.is_urgent,
        'sales_owner': order.sale_user.first_name or order.sale_user.username
        if order.sale_user
        else '',
        'sales_owner_username': order.sale_user.username if order.sale_user else '',
        'created_at': _display_datetime(order.create_time),
        'updated_at': order.update_time.isoformat() if order.update_time else '',
        'remark': order.remark,
        'can_view_contracts': can_view_contracts,
        'documents': [
            {
                'id': document.id,
                'type': document.document_type,
                'type_label': document.get_document_type_display(),
                'name': document.original_name,
                'size': document.file_size,
                'sha256': document.sha256,
                'download_url': f'/api/orders/documents/{document.id}/download/',
            }
            for document in order.documents.all()
            if can_view_contracts or document.document_type not in {
                OrderDocument.DocumentType.CONTRACT,
                OrderDocument.DocumentType.OUTSOURCE_CONTRACT,
            }
        ],
        'latest_report_no': latest_report.report_no if latest_report else '',
        'latest_report_status': latest_report.get_report_status_display() if latest_report else '',
        'latest_report_status_key': latest_report.report_status if latest_report else None,
        'business_review_passed': business_review_passed,
        'technical_review_passed': technical_review_passed,
        # Dashboard rows need path-level state instead of aggregate order status.
        'workflow_action_keys': sorted(workflow_action_keys),
    }
    if include_sample_records:
        payload['schedule_records'] = [_schedule_payload(schedule) for schedule in schedules]
        payload['sample_records'] = _sample_lifecycle_payload(order)
        payload['experiment_records'] = _experiment_lifecycle_payload(order)
        payload['report_records'] = [_report_payload(report) for report in order.reports.all()]
        payload['workflow_progress'] = _workflow_progress_payload(order, include_amounts=can_view_amounts)
    if viewer and _can_view_finance(viewer):
        payment_summary = _order_payment_payload(order)
        payload['payment_total'] = payment_summary['paid_total']
        payload['payment_records'] = payment_summary['payments']
    return payload


def _redact_order_experiment_data(payload, roles):
    raw_data_roles = {
        ROLE_CHAIRMAN, ROLE_GENERAL_MANAGER, ROLE_QUALITY,
        ROLE_LAB_MANAGER, ROLE_LAB_OPERATOR, ROLE_LEGACY_LAB_OPERATOR, ROLE_OUTSOURCE,
    }
    if raw_data_roles.intersection(roles):
        return payload
    # Protect the JSON response as well as the visible experiment section.
    result = dict(payload)
    result.pop('experiment_records', None)
    if 'schedule_records' in result:
        result['schedule_records'] = [
            {key: value for key, value in record.items()
             if key not in {'experiment_raw_data', 'experiment_conclusion'}}
            for record in result['schedule_records']
        ]
    return result


def order_detail(request, order_no):
    if request.method != 'GET':
        return HttpResponseNotAllowed(['GET'])
    if not request.user.is_authenticated:
        return JsonResponse({'ok': False, 'error': '请先登录'}, status=401, json_dumps_params={'ensure_ascii': False})

    try:
        schedule_queryset = SchedulePlan.objects.select_related(
            'lab_manager', 'scheduled_by', 'sample_confirmed_by'
        ).prefetch_related(
            Prefetch('sample_photos', queryset=SamplePhoto.objects.order_by('create_time', 'id'), to_attr='ordered_sample_photos'),
            Prefetch(
                'samples',
                queryset=Sample.objects.select_related('quality_user', 'outbound_by').order_by('id'),
                to_attr='ordered_samples',
            ),
            Prefetch(
                'experiments',
                queryset=Experiment.objects.select_related('test_operator').order_by('-create_time'),
                to_attr='ordered_experiments',
            ),
        )
        report_queryset = TestReport.objects.prefetch_related(
            Prefetch('audits', queryset=ReportAudit.objects.select_related('audit_user').order_by('audit_time', 'id')),
            'invoices',
        )
        order = _orders_for_user(request.user).prefetch_related(
            Prefetch('reviews', queryset=BusinessReview.objects.select_related('biz_review_user', 'tech_review_user')),
            Prefetch('schedules', queryset=schedule_queryset),
            Prefetch('reports', queryset=report_queryset),
            Prefetch('invoices', queryset=Invoice.objects.select_related('finance_user', 'report')),
            Prefetch(
                'payments',
                queryset=OrderPayment.objects.select_related('order', 'accounting_user').order_by('-payment_date', '-create_time', '-id'),
                to_attr='ordered_payments',
            ),
        ).get(order_no=order_no)
    except LabOrder.DoesNotExist:
        return JsonResponse(
            {'ok': False, 'error': '订单不存在或当前岗位无权查看'},
            status=404,
            json_dumps_params={'ensure_ascii': False},
        )
    payload = _redact_order_experiment_data(
        _order_payload(order, include_sample_records=True, viewer=request.user), _roles(request.user)
    )
    return JsonResponse({'ok': True, 'order': payload}, json_dumps_params={'ensure_ascii': False})


def _report_payload(report):
    order_is_closed = report.order.order_status == LabOrder.Status.INVOICED_CLOSED
    return {
        'id': report.id,
        'report_no': report.report_no,
        'order_no': report.order.order_no,
        'is_outsource': report.order.outsourced_execution,
        'customer': report.order.customer_name,
        'project_name': report.order.project_name,
        'status': report.order.get_order_status_display() if order_is_closed else report.get_report_status_display(),
        'status_key': report.report_status,
        'order_status': report.order.get_order_status_display(),
        'order_status_key': report.order.order_status,
        'order_is_closed': order_is_closed,
        'conclusion': report.final_conclusion,
        'remake_count': report.remake_count,
        'quality_user': report.create_quality_user.first_name or report.create_quality_user.username
        if report.create_quality_user
        else '',
        'report_type': report.report_type,
        'report_type_label': report.get_report_type_display(),
        'generated_at': _display_datetime(report.generated_at),
        'has_file': bool(report.report_file),
        'download_url': f'/api/reports/{report.id}/download/' if report.report_file else '',
    }


def _invoice_amounts(order):
    prefetched_invoices = getattr(order, '_prefetched_objects_cache', {}).get('invoices')
    if prefetched_invoices is not None:
        invoiced_total = sum(
            (
                invoice.invoice_amount for invoice in prefetched_invoices
                if invoice.record_status == Invoice.RecordStatus.VALID
            ),
            Decimal('0.00'),
        )
    else:
        invoiced_total = order.invoices.filter(
            record_status=Invoice.RecordStatus.VALID,
        ).aggregate(total=Sum('invoice_amount'))['total'] or Decimal('0.00')
    remaining_amount = max(Decimal('0.00'), order.total_quote - invoiced_total)
    return invoiced_total, remaining_amount


def _current_reviews(order):
    reviews = order.reviews.all()
    latest_rejection_id = order.reviews.filter(review_result=False).order_by('-id').values_list('id', flat=True).first()
    if latest_rejection_id:
        reviews = reviews.filter(id__gt=latest_rejection_id)
    elif order.review_reset_at:
        reviews = reviews.filter(create_time__gt=order.review_reset_at)
    return reviews


def _current_review_flags(order):
    """Return the current round's independent business/technical approvals.

    List endpoints may prefetch reviews into ``payload_reviews`` while the
    detail endpoint uses the normal related manager.  Keeping the round
    filtering in one place prevents an old approval from unlocking routing.
    """
    if not order.pk or order._state.adding:
        return False, False
    prefetched_reviews = getattr(order, 'payload_reviews', None)
    if prefetched_reviews is None:
        reviews = list(_current_reviews(order))
    else:
        latest_rejection_id = max(
            (review.id for review in prefetched_reviews if not review.review_result),
            default=0,
        )
        reviews = [
            review for review in prefetched_reviews
            if review.review_result
            and (
                review.id > latest_rejection_id
                if latest_rejection_id
                else (not order.review_reset_at or review.create_time > order.review_reset_at)
            )
        ]
    return (
        any(review.biz_review_user_id for review in reviews),
        any(review.tech_review_user_id for review in reviews),
    )


def _has_dual_review_pass(order):
    prefetched_reviews = getattr(order, '_prefetched_objects_cache', {}).get('reviews')
    if prefetched_reviews is not None:
        latest_rejection_id = max((review.id for review in prefetched_reviews if not review.review_result), default=0)
        approved_reviews = [review for review in prefetched_reviews if review.review_result and (review.id > latest_rejection_id if latest_rejection_id else (not order.review_reset_at or review.create_time > order.review_reset_at))]
        return (
            any(review.biz_review_user_id for review in approved_reviews)
            and any(review.tech_review_user_id for review in approved_reviews)
        )
    reviews = _current_reviews(order).filter(review_result=True)
    return reviews.filter(biz_review_user__isnull=False).exists() and reviews.filter(tech_review_user__isnull=False).exists()


def _preinvoice_stage(order):
    if order.order_status in [LabOrder.Status.INVOICED_CLOSED, LabOrder.Status.CANCELLED]:
        return None
    prefetched_reports = getattr(order, '_prefetched_objects_cache', {}).get('reports')
    has_approved_report = (
        any(report.report_status == TestReport.Status.APPROVED for report in prefetched_reports)
        if prefetched_reports is not None
        else order.reports.filter(report_status=TestReport.Status.APPROVED).exists()
    )
    if has_approved_report:
        return None
    if order.order_status in [LabOrder.Status.PENDING_REVIEW, LabOrder.Status.REVIEW_REJECTED]:
        return Invoice.Stage.PRE_ORDER
    if order.order_status in [
        LabOrder.Status.RESULT_PENDING,
        LabOrder.Status.TEST_FINISHED,
        LabOrder.Status.REPORT_REVIEW,
    ]:
        return Invoice.Stage.PRE_EXPERIMENT
    if order.order_status in [LabOrder.Status.SCHEDULING, LabOrder.Status.TESTING]:
        return Invoice.Stage.PRE_REVIEW
    return None


def _experiment_finance_status(order):
    if order.order_status == LabOrder.Status.RESULT_PENDING:
        return '实验已结束，结果待提交'
    if order.order_status in [LabOrder.Status.TEST_FINISHED, LabOrder.Status.REPORT_REVIEW, LabOrder.Status.INVOICED_CLOSED]:
        return '实验结果已提交'
    prefetched_experiments = getattr(order, '_prefetched_objects_cache', {}).get('experiments')
    has_running_experiment = (
        any(experiment.test_status == Experiment.Status.RUNNING for experiment in prefetched_experiments)
        if prefetched_experiments is not None
        else order.experiments.filter(test_status=Experiment.Status.RUNNING).exists()
    )
    if has_running_experiment:
        return '实验进行中'
    return '实验未结束'


def _invoice_payload(invoice, current_user=None):
    order = invoice.order
    report = invoice.report
    invoiced_total, remaining_amount = _invoice_amounts(order)
    # 历史列表会预取订单回款；不要在单条序列化时偷偷触发 N+1 查询。
    # 未预取（例如轻量单元测试或动作响应）时使用空摘要，真正的财务列表会带完整累计数据。
    payment_summary = _order_payment_payload(order) if hasattr(order, 'ordered_payments') else {
        'paid_total': '0.00',
        'remaining_total': str(order.total_quote),
        'payment_status': '未回款',
        'payment_count': 0,
        'payments': [],
    }
    has_valid_final = any(
        record.invoice_stage == Invoice.Stage.FINAL
        and record.record_status == Invoice.RecordStatus.VALID
        for record in order.invoices.all()
    ) if invoice.invoice_stage != Invoice.Stage.FINAL else False
    return {
        'invoice_no': invoice.invoice_no,
        'order_no': order.order_no,
        'is_outsource': order.outsourced_execution,
        'report_no': report.report_no if report else '',
        'customer': order.customer_name,
        'project_name': order.project_name,
        'invoice_amount': str(invoice.invoice_amount),
        'invoice_stage': invoice.invoice_stage,
        'invoice_stage_label': invoice.get_invoice_stage_display(),
        'order_total': str(order.total_quote),
        'invoiced_total': str(invoiced_total),
        'remaining_amount': str(remaining_amount),
        'invoice_type': invoice.invoice_type,
        'invoice_date': _display_date(invoice.invoice_date),
        'pay_status': invoice.get_pay_status_display(),
        # 发票历史页也必须展示订单级累计回款，不能退回到单张发票的二值状态。
        'paid_total': payment_summary['paid_total'],
        'payment_remaining_total': payment_summary['remaining_total'],
        'payment_status': payment_summary['payment_status'],
        'payment_count': payment_summary['payment_count'],
        'payments': payment_summary['payments'],
        'finish_status': invoice.get_order_finish_flag_display(),
        'record_status': invoice.record_status,
        'record_status_label': invoice.get_record_status_display(),
        'finance_user': invoice.finance_user.first_name or invoice.finance_user.username
        if invoice.finance_user
        else '',
        'can_void': bool(
            current_user
            and invoice.record_status == Invoice.RecordStatus.VALID
            and invoice.finance_user_id == current_user.id
            and not has_valid_final
        ),
        'voided_by': invoice.voided_by.first_name or invoice.voided_by.username
        if invoice.voided_by
        else '',
        'voided_at': _display_datetime(invoice.voided_at),
        'void_reason': invoice.void_reason,
        'experiment_result_status': _experiment_finance_status(order),
    }


def _payment_payload(payment):
    return {
        'id': payment.id,
        'order_no': payment.order.order_no,
        'amount': str(payment.amount),
        'payment_date': _display_datetime(payment.payment_date),
        'accounting_user': _display_user(payment.accounting_user),
        'remark': payment.remark,
        'created_at': _display_datetime(payment.create_time),
    }


def _order_payment_payload(order):
    payments = getattr(order, 'ordered_payments', None)
    if payments is None:
        payments = list(order.payments.select_related('accounting_user').all())
    total_paid = sum((payment.amount for payment in payments), Decimal('0.00'))
    remaining = max(Decimal('0.00'), order.total_quote - total_paid)
    if total_paid <= 0:
        payment_status = '未回款'
    elif remaining <= 0:
        payment_status = '已回款'
    else:
        payment_status = '部分回款'
    return {
        'order_no': order.order_no,
        'customer': order.customer_name,
        'project_name': order.project_name,
        'order_status': order.get_order_status_display(),
        'order_status_key': order.order_status,
        'order_total': str(order.total_quote),
        'paid_total': str(total_paid),
        'remaining_total': str(remaining),
        'payment_status': payment_status,
        'payment_count': len(payments),
        'payments': [_payment_payload(payment) for payment in payments],
    }


def _add_calendar_months(value, months):
    """Add calendar months without relying on a third-party date library."""
    if not value:
        return None
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


def _accounting_finance_risks(related_orders, viewer, now=None):
    """Return accounting-only overdue risks and their full counts.

    The invoice clock starts at the latest report's GM approval audit. The
    payment clock starts at the valid final invoice date. Stage invoices do
    not satisfy the final-invoice clock, and partial payment remains a risk.
    """
    now = now or timezone.now()
    # A final invoice marks the workflow as "已开票办结", but the customer
    # may still owe money. Keep those orders in the accounting risk scope;
    # only cancelled orders are ineligible for the reminder.
    orders = list(related_orders.exclude(
        order_status=LabOrder.Status.CANCELLED
    ).values('id', 'order_no'))
    order_ids = [item['id'] for item in orders]
    if not order_ids:
        return [], {'invoice_overdue': 0, 'payment_overdue': 0}

    order_map = {item.id: item for item in related_orders if item.id in order_ids}
    reports = list(TestReport.objects.filter(order_id__in=order_ids).order_by(
        'order_id', '-update_time', '-create_time', '-id'
    ))
    latest_reports = {}
    for report in reports:
        latest_reports.setdefault(report.order_id, report)
    report_ids = [report.id for report in latest_reports.values()]
    approvals = ReportAudit.objects.filter(
        report_id__in=report_ids,
        audit_level=ReportAudit.Level.GENERAL_MANAGER,
        audit_result=ReportAudit.Result.APPROVED,
    ).order_by('audit_time', 'id')
    latest_approvals = {}
    for audit in approvals:
        latest_approvals[audit.report_id] = audit.audit_time

    invoices = list(Invoice.objects.filter(
        order_id__in=order_ids,
        invoice_stage=Invoice.Stage.FINAL,
        record_status=Invoice.RecordStatus.VALID,
    ).order_by('invoice_date', 'create_time', 'id'))
    final_invoices = {}
    for invoice in invoices:
        final_invoices[invoice.order_id] = invoice
    paid_totals = {
        item['order_id']: item['total'] or Decimal('0.00')
        for item in OrderPayment.objects.filter(order_id__in=order_ids)
        .values('order_id').annotate(total=Sum('amount'))
    }

    risk_rows = []
    for order_id, order in order_map.items():
        latest_report = latest_reports.get(order_id)
        final_invoice = final_invoices.get(order_id)
        risk_type = ''
        anchor = None
        due = None
        if latest_report and latest_report.report_status == TestReport.Status.APPROVED and not final_invoice:
            # All normal approval actions create this audit. The update_time
            # fallback keeps legacy approved reports observable if their old
            # audit row was not retained.
            anchor = latest_approvals.get(latest_report.id) or latest_report.update_time
            due = anchor + timezone.timedelta(days=15) if anchor else None
            if due and due < now:
                risk_type = 'invoice_overdue'
        elif final_invoice:
            paid_total = paid_totals.get(order_id, Decimal('0.00'))
            remaining = max(Decimal('0.00'), order.total_quote - paid_total)
            anchor = final_invoice.invoice_date or final_invoice.create_time
            due = _add_calendar_months(anchor, 3)
            if remaining > Decimal('0.00') and due and due < now:
                risk_type = 'payment_overdue'
        if not risk_type:
            continue

        days_overdue = max(1, (now.date() - due.date()).days) if due else 0
        payload = _order_payload(order, viewer=viewer)
        payload.update({
            'finance_risk_type': risk_type,
            'finance_risk_anchor_date': _display_date(anchor),
            'finance_risk_due_date': _display_date(due),
            'finance_risk_days_overdue': days_overdue,
        })
        risk_rows.append((due, payload))

    risk_rows.sort(key=lambda item: (item[0], item[1]['order_no']))
    payloads = [payload for _, payload in risk_rows]
    return payloads, {
        'invoice_overdue': sum(item['finance_risk_type'] == 'invoice_overdue' for item in payloads),
        'payment_overdue': sum(item['finance_risk_type'] == 'payment_overdue' for item in payloads),
    }


def _pending_final_invoice_payload(report):
    order = report.order
    invoiced_total, remaining_amount = _invoice_amounts(order)
    return {
        'invoice_no': '',
        'report_no': report.report_no,
        'order_no': order.order_no,
        'is_outsource': order.outsourced_execution,
        'customer': order.customer_name,
        'project_name': order.project_name,
        'invoice_amount': str(remaining_amount),
        'invoice_stage': Invoice.Stage.FINAL,
        'invoice_stage_label': Invoice.Stage.FINAL.label,
        'order_total': str(order.total_quote),
        'invoiced_total': str(invoiced_total),
        'remaining_amount': str(remaining_amount),
        'invoice_type': '待确认',
        'invoice_date': '',
        'pay_status': '待开票',
        'finish_status': '待最终总开票',
        'record_status': Invoice.RecordStatus.VALID,
        'record_status_label': Invoice.RecordStatus.VALID.label,
        'finance_user': '',
        'can_void': False,
        'voided_by': '',
        'voided_at': '',
        'void_reason': '',
        'experiment_result_status': _experiment_finance_status(order),
    }


def _pending_preinvoice_payload(order):
    stage = _preinvoice_stage(order)
    invoiced_total, remaining_amount = _invoice_amounts(order)
    return {
        'invoice_no': '',
        'report_no': '',
        'order_no': order.order_no,
        'is_outsource': order.outsourced_execution,
        'customer': order.customer_name,
        'project_name': order.project_name,
        'invoice_amount': '',
        'invoice_stage': stage,
        'invoice_stage_label': Invoice.Stage(stage).label if stage else '',
        'order_total': str(order.total_quote),
        'invoiced_total': str(invoiced_total),
        'remaining_amount': str(remaining_amount),
        'invoice_type': '待确认',
        'invoice_date': '',
        'pay_status': '待预开票',
        'finish_status': order.get_order_status_display(),
        'record_status': Invoice.RecordStatus.VALID,
        'record_status_label': Invoice.RecordStatus.VALID.label,
        'finance_user': '',
        'can_void': False,
        'voided_by': '',
        'voided_at': '',
        'void_reason': '',
        'experiment_result_status': _experiment_finance_status(order),
    }


def _schedule_payload(schedule):
    order = schedule.order
    payload_reports = getattr(order, 'payload_reports', None)
    if payload_reports is None:
        payload_reports = list(order.reports.order_by('-update_time', '-create_time', '-id')[:1]) if order.pk and not order._state.adding else []
    latest_report = payload_reports[0] if payload_reports else None
    samples = _schedule_samples(schedule)
    sample = samples[0] if samples else None
    experiment = _schedule_experiment(schedule)
    if schedule.schedule_status == SchedulePlan.Status.FINISHED or (
        experiment and experiment.test_status == Experiment.Status.FINISHED
    ):
        execution_state = 'completed'
    elif schedule.schedule_status == SchedulePlan.Status.ENDED or (
        experiment and experiment.test_status == Experiment.Status.ENDED
    ):
        execution_state = 'result_pending'
    elif experiment and experiment.test_status == Experiment.Status.RUNNING:
        execution_state = 'running'
    elif not schedule.scheduled_at or schedule.schedule_status == SchedulePlan.Status.CHANGE_PENDING:
        execution_state = 'schedule'
    elif not schedule.sample_arrived:
        execution_state = 'sample'
    elif schedule.test_type == SchedulePlan.TestType.OUTSOURCE:
        execution_state = 'outsource'
    else:
        execution_state = 'ready'
    return {
        'id': schedule.id,
        'order_no': order.order_no,
        'is_outsource': order.outsourced_execution,
        'customer': order.customer_name,
        'project_name': order.project_name,
        'status': order.get_order_status_display(),
        'status_key': order.order_status,
        'test_type': _display_test_type(schedule.test_type),
        'start_time': _display_date(schedule.plan_start_time),
        'end_time': _display_date(schedule.plan_end_time),
        'is_scheduled': bool(schedule.scheduled_at) and schedule.schedule_status != SchedulePlan.Status.CHANGE_PENDING,
        'sales_confirmed': bool(order.sales_confirmed_at) and schedule.schedule_status != SchedulePlan.Status.CHANGE_PENDING,
        'scheduled_at': _display_datetime(schedule.scheduled_at),
        'scheduled_by': _display_user(schedule.scheduled_by),
        'schedule_status': schedule.get_schedule_status_display(),
        'schedule_status_key': schedule.schedule_status,
        'lab_manager': _display_user(schedule.lab_manager),
        'lab_manager_username': schedule.lab_manager.username if schedule.lab_manager else '',
        'lab_type': LabDevice.LabType.LAB if schedule.test_type == SchedulePlan.TestType.LAB else None,
        'device_id': schedule.device_id,
        'device_code': schedule.device.device_code if schedule.device else '',
        'device_name': schedule.device.device_name if schedule.device else '',
        'is_lead': bool(order.lead_lab_manager_id and order.lead_lab_manager_id == schedule.lab_manager_id),
        'sample_arrived': schedule.sample_arrived,
        'sample_arrival_status': '样品已到' if schedule.sample_arrived else '样品未到',
        'sample_arrived_at': _display_datetime(schedule.sample_arrived_at),
        'expected_sample_arrival': _display_datetime(order.expect_sample_arrive),
        'sample_outbound_at': _display_datetime(sample.outbound_time) if sample else '',
        'sample_status': sample.get_sample_status_display() if sample else ('样品已到' if schedule.sample_arrived else '样品未到'),
        'sample_photos': _sample_photo_payloads(schedule),
        'experiment_status': experiment.get_test_status_display() if experiment else '',
        'execution_state': execution_state,
        'experiment_result_key': experiment.result_status if experiment else '',
        'experiment_result': experiment.get_result_status_display() if experiment and experiment.result_status else '',
        'experiment_conclusion': experiment.test_conclusion_temp if experiment else '',
        'experiment_raw_data': experiment.test_raw_data if experiment else '',
        'experiment_started_at': _display_datetime(experiment.test_start_time) if experiment else '',
        'experiment_ended_at': _display_datetime(experiment.test_end_time) if experiment else '',
        'experiment_operator': _display_user(experiment.test_operator) if experiment else '',
        'workflow_version': order.workflow_version,
        'latest_report_no': latest_report.report_no if latest_report else '',
        'latest_report_status': latest_report.get_report_status_display() if latest_report else '',
        'latest_report_status_key': latest_report.report_status if latest_report else None,
        'remark': schedule.remark,
    }


def _sample_payload(sample):
    order = sample.order
    schedule = sample.schedule
    return {
        'sample_no': sample.sample_no,
        'order_no': order.order_no,
        'is_outsource': order.outsourced_execution,
        'customer': order.customer_name,
        'project_name': order.project_name,
        'sample_name': sample.sample_name,
        'sample_spec': sample.sample_spec,
        'sample_count': sample.sample_count,
        'storage_condition': sample.storage_condition,
        'expected_arrive_time': _display_datetime(order.expect_sample_arrive),
        'actual_arrive_time': _display_datetime(sample.actual_arrive_time),
        'outbound_time': _display_datetime(sample.outbound_time),
        'sample_status': sample.get_sample_status_display(),
        'test_type': _display_test_type(schedule.test_type) if schedule else '',
        'quality_user': _display_user(sample.quality_user),
        'outbound_by': _display_user(sample.outbound_by),
        'photos': _sample_photo_payloads(schedule) if schedule else [],
    }


def _change_payload(change):
    order = change.order
    return {
        'order_no': order.order_no,
        'is_outsource': order.outsourced_execution,
        'customer': order.customer_name,
        'project_name': order.project_name,
        'scene': change.get_change_scene_display(),
        'status': change.get_change_status_display(),
        'content': change.change_content,
        'change_user': _display_user(change.change_user),
        'change_time': _display_datetime(change.change_time),
    }


def _review_payload(review):
    order = review.order
    return {
        'order_no': order.order_no,
        'is_outsource': order.outsourced_execution,
        'customer': order.customer_name,
        'project_name': order.project_name,
        'biz_user': _display_user(review.biz_review_user),
        'tech_user': _display_user(review.tech_review_user),
        'result': '通过' if review.review_result else '驳回',
        'tech_feasible': '可行' if review.tech_feasible else '不可行',
        'reject_reason': review.reject_reason,
        'review_time': _display_datetime(review.review_time),
    }


def _workflow_payload(event):
    order = event.order
    return {
        'order_no': order.order_no,
        'is_outsource': order.outsourced_execution,
        'customer': order.customer_name,
        'project_name': order.project_name,
        'actor': _display_user(event.actor),
        'event_type': event.get_event_type_display(),
        'from_status': event.from_status,
        'to_status': event.to_status,
        'note': event.note,
        'action_code': event.action_code,
        'schedule_id': event.schedule_id,
        'change_data': event.change_data,
        'change_summary': '；'.join(
            f"{item.get('label') or field}：{item.get('before', '')} → {item.get('after', '')}"
            for field, item in (event.change_data or {}).items()
            if isinstance(item, dict)
        ),
        'create_time': _display_datetime(event.create_time),
    }


def _standard_payload(standard):
    return {
        'id': standard.id,
        'industry': standard.industry,
        'standard_code': standard.standard_code,
        'standard_name': standard.standard_name,
        'description': standard.description,
        'is_active': standard.is_active,
    }


def _role_user_options(role_name):
    return [
        {'id': user.id, 'username': user.username, 'name': _display_user(user)}
        for user in get_user_model().objects.filter(
            groups__name=role_name, is_active=True
        ).order_by('first_name', 'username')
    ]


def _lab_manager_options(_lab_type=None):
    return [
        {'id': user.id, 'username': user.username, 'name': _display_user(user)}
        for user in get_user_model().objects.filter(
            is_active=True,
        ).filter(
            Q(groups__name=ROLE_LAB_MANAGER)
            | Q(lims_lab_profile__position=LabStaffProfile.Position.MANAGER, lims_lab_profile__is_active=True)
        ).distinct().order_by('first_name', 'username')
    ]


def _all_lab_manager_options():
    return _lab_manager_options()


def _limit_queryset(queryset, limit=50):
    try:
        limit_value = int(limit)
    except (TypeError, ValueError):
        limit_value = 50
    limit_value = max(1, min(limit_value, 200))
    return queryset[:limit_value]


def _device_booking_queryset(device, exclude_schedule_id=None):
    bookings = device.schedules.select_related('order', 'lab_manager', 'device').exclude(
        schedule_status=SchedulePlan.Status.FINISHED,
    ).exclude(
        order__order_status__in=[LabOrder.Status.INVOICED_CLOSED, LabOrder.Status.CANCELLED],
    )
    if exclude_schedule_id:
        bookings = bookings.exclude(id=exclude_schedule_id)
    return bookings


def _device_conflict(device, start_time, end_time, exclude_schedule_id=None):
    return _device_booking_queryset(device, exclude_schedule_id).filter(
        plan_start_time__lt=end_time,
        plan_end_time__gt=start_time,
    ).order_by('plan_start_time').first()


def _device_payload(device, start_time=None, end_time=None, exclude_schedule_id=None):
    now = timezone.now()
    bookings = _device_booking_queryset(device).order_by('plan_start_time', 'id')
    running = bookings.filter(schedule_status=SchedulePlan.Status.RUNNING).first()
    future = bookings.filter(plan_end_time__gte=now)
    if running:
        future = future.exclude(id=running.id)
    future = future[:8]
    conflict = None
    available = device.device_status == LabDevice.Status.NORMAL
    reason = ''
    if not available:
        reason = device.get_device_status_display()
    elif start_time and end_time:
        conflict = _device_conflict(device, start_time, end_time, exclude_schedule_id)
        if conflict:
            available = False
            reason = f'与 {conflict.order.order_no} 排期冲突'
    return {
        'id': device.id,
        'device_code': device.device_code,
        'name': device.device_name,
        'lab_type': LabDevice.LabType.LAB,
        'lab_name': '实验室',
        'model_spec': device.model_spec,
        'capability': device.capability,
        'status_key': device.device_status,
        'status': '实验中' if running else device.get_device_status_display(),
        'configured_status': device.get_device_status_display(),
        'remark': device.remark,
        'available': available,
        'unavailable_reason': reason,
        'order_no': running.order.order_no if running else '',
        'is_outsource': running.order.outsourced_execution if running else False,
        'project_name': running.order.project_name if running else '',
        'end_time': _display_date(running.plan_end_time) if running else '',
        'future_orders': [_schedule_payload(item) for item in future],
    }


def _lab_payload(test_type, name, related_orders=None, user=None):
    schedules = SchedulePlan.objects.select_related('order', 'device').prefetch_related(
        Prefetch('sample_photos', queryset=SamplePhoto.objects.order_by('create_time', 'id'), to_attr='ordered_sample_photos'),
        Prefetch(
            'samples',
            queryset=Sample.objects.select_related('quality_user', 'outbound_by').order_by('id'),
            to_attr='ordered_samples',
        ),
        Prefetch(
            'experiments',
            queryset=Experiment.objects.select_related('test_operator').order_by('-create_time'),
            to_attr='ordered_experiments',
        ),
    ).filter(test_type=test_type).order_by('plan_start_time')
    if related_orders is not None:
        schedules = schedules.filter(order__in=related_orders)
    if user is not None and not _is_chairman(user):
        roles = set(_roles(user))
        can_view_lab = ROLE_QUALITY in roles or ROLE_GENERAL_MANAGER in roles or ROLE_BUSINESS_DEPT in roles
        if _is_lab_manager(user) and test_type == SchedulePlan.TestType.LAB:
            can_view_lab = True
            schedules = schedules.filter(lab_manager=user)
        elif _is_lab_operator(user) and test_type == SchedulePlan.TestType.LAB:
            can_view_lab = True
        if not can_view_lab:
            schedules = schedules.none()
    devices = LabDevice.objects.order_by('device_code')

    return {
        'name': name,
        'devices': [_device_payload(device) for device in devices],
        'orders': [_schedule_payload(item) for item in _limit_queryset(schedules, 80)],
    }


def _laboratory_payload(related_orders=None, user=None):
    """Return the unified laboratory view while preserving staff task scope."""
    schedules = SchedulePlan.objects.select_related('order', 'device').prefetch_related(
        Prefetch('sample_photos', queryset=SamplePhoto.objects.order_by('create_time', 'id'), to_attr='ordered_sample_photos'),
        Prefetch(
            'samples',
            queryset=Sample.objects.select_related('quality_user', 'outbound_by').order_by('id'),
            to_attr='ordered_samples',
        ),
        Prefetch(
            'experiments',
            queryset=Experiment.objects.select_related('test_operator').order_by('-create_time'),
            to_attr='ordered_experiments',
        ),
    ).filter(test_type=SchedulePlan.TestType.LAB).order_by('plan_start_time')
    if related_orders is not None:
        schedules = schedules.filter(order__in=related_orders)
    devices = LabDevice.objects.order_by('device_code')
    if user is not None and not _is_chairman(user):
        roles = set(_roles(user))
        can_view_all = bool({ROLE_GENERAL_MANAGER, ROLE_BUSINESS_DEPT, ROLE_QUALITY}.intersection(roles))
        if _is_lab_manager(user):
            schedules = schedules.filter(lab_manager=user)
        elif _is_lab_operator(user):
            schedules = schedules.filter(_lab_schedule_query())
        elif not can_view_all:
            schedules = schedules.none()
            devices = devices.none()
    return {
        'name': '实验室',
        'devices': [_device_payload(device) for device in devices],
        'orders': [_schedule_payload(item) for item in _limit_queryset(schedules, 80)],
    }


def _pending_reports_for_user(user, related_orders):
    reports = TestReport.objects.select_related('order', 'create_quality_user').filter(order__in=related_orders)
    if _is_chairman(user):
        return reports
    roles = set(_roles(user))
    query = Q()
    if (ROLE_SALES in roles or ROLE_BUSINESS_DEPT in roles):
        # 销售工作台的“待我初审报告”必须只返回销售初审节点。
        # 之前仅按订单归属过滤，导致已完成初审、终审甚至已开票的历史报告
        # 混入待办列表，计数和可操作按钮也随之不一致。
        query |= Q(order__sale_user=user, report_status=TestReport.Status.SALES_REVIEW)
    if ROLE_GENERAL_MANAGER in roles:
        return reports.filter(report_status=TestReport.Status.GM_REVIEW)
    if ROLE_ACCOUNTING in roles:
        query |= Q(report_status=TestReport.Status.APPROVED)
    if ROLE_QUALITY in roles:
        query |= Q(
            order__workflow_version=LabOrder.WorkflowVersion.LEGACY_QUALITY,
            report_status__in=[TestReport.Status.DRAFT, TestReport.Status.REJECTED],
        )
    lab_type = _user_lab_type(user)
    if (_is_lab_manager(user) or _is_lab_operator(user)) and lab_type:
        query |= Q(
            order__schedules__in=SchedulePlan.objects.filter(_lab_schedule_query(lab_type)),
            report_status__in=[TestReport.Status.DRAFT, TestReport.Status.REJECTED],
        )
    if not query:
        return reports.none()
    return reports.filter(query)


def _next_order_no():
    order_day = timezone.localdate()
    prefix = f'{order_day:%Y%m%d}'
    last_order = LabOrder.objects.filter(order_no__startswith=prefix).order_by('-order_no').first()
    if not last_order:
        return f'{prefix}001'
    try:
        next_number = int(last_order.order_no[len(prefix):]) + 1
    except (IndexError, ValueError):
        next_number = LabOrder.objects.filter(order_no__startswith=prefix).count() + 1
    return f'{prefix}{next_number:03d}'


def _parse_datetime(value):
    if not value:
        return None
    try:
        parsed_date = date.fromisoformat(value)
        parsed = datetime.combine(parsed_date, time.min)
    except ValueError:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
    if timezone.is_naive(parsed):
        return timezone.make_aware(parsed)
    return parsed


def _parse_plan_range(start_value, end_value):
    start_time = _parse_datetime(start_value)
    end_time = _parse_datetime(end_value)
    if end_time and isinstance(end_value, str) and len(end_value.strip()) == 10:
        end_date = date.fromisoformat(end_value.strip())
        end_time = timezone.make_aware(datetime.combine(end_date, time.max))
    if not start_time or not end_time:
        return None, None, '计划开始和结束日期必填'
    if end_time <= start_time:
        return None, None, '计划结束日期必须晚于或等于开始日期'
    return start_time, end_time, ''


def _assign_schedule_device(schedule, payload, start_time, end_time):
    if schedule.test_type == SchedulePlan.TestType.OUTSOURCE:
        schedule.device = None
        return ''
    try:
        device_id = int(payload.get('device_id') or schedule.device_id or 0)
    except (TypeError, ValueError):
        device_id = 0
    if not device_id:
        return '内部实验室排期必须选择试验设备'
    device = LabDevice.objects.select_for_update().filter(id=device_id).first()
    if not device:
        return '选择的试验设备不存在'
    if device.lab_type != LabDevice.LabType.LAB or schedule.test_type != SchedulePlan.TestType.LAB:
        return '试验设备不属于当前实验室'
    if device.device_status != LabDevice.Status.NORMAL:
        return f'设备当前为“{device.get_device_status_display()}”，不可排期'
    conflict = _device_conflict(device, start_time, end_time, schedule.id)
    if conflict:
        conflict_end = _display_date(conflict.plan_end_time) or '待定'
        return f'设备与订单 {conflict.order.order_no} 的排期冲突（至 {conflict_end}）'
    schedule.device = device
    return ''


def _json_payload(request):
    if request.content_type and request.content_type.startswith('multipart/form-data'):
        return request.POST.dict(), None
    try:
        return json.loads(request.body.decode('utf-8') or '{}'), None
    except json.JSONDecodeError:
        return {}, JsonResponse({'ok': False, 'error': '请求格式错误'}, status=400, json_dumps_params={'ensure_ascii': False})


def _has_any_role(user, *roles):
    user_roles = set(_roles(user))
    if ROLE_LAB_OPERATOR in user_roles:
        user_roles.add(ROLE_LEGACY_LAB_OPERATOR)
    elif ROLE_LEGACY_LAB_OPERATOR in user_roles:
        user_roles.add(ROLE_LAB_OPERATOR)
    return _is_chairman(user) or any(role in user_roles for role in roles)


def _require_auth(request):
    if not request.user.is_authenticated:
        return JsonResponse({'ok': False, 'error': '请先登录'}, status=401, json_dumps_params={'ensure_ascii': False})
    return None


def _require_role(user, *roles):
    if not _has_any_role(user, *roles):
        return JsonResponse({'ok': False, 'error': '当前岗位无权执行此操作'}, status=403, json_dumps_params={'ensure_ascii': False})
    return None


def _require_accounting(user):
    """财务写操作只允许明确的会计岗位，不沿用管理岗位越权。"""
    if ROLE_ACCOUNTING not in set(_roles(user)):
        return JsonResponse({'ok': False, 'error': '只有会计岗位可以执行财务操作'}, status=403, json_dumps_params={'ensure_ascii': False})
    return None


def _get_order(payload):
    order_no = (payload.get('order_no') or '').strip()
    if not order_no:
        return None, JsonResponse({'ok': False, 'error': '缺少订单号'}, status=400, json_dumps_params={'ensure_ascii': False})
    try:
        return LabOrder.objects.select_related('sale_user').prefetch_related('documents').get(order_no=order_no), None
    except LabOrder.DoesNotExist:
        return None, JsonResponse({'ok': False, 'error': '订单不存在'}, status=404, json_dumps_params={'ensure_ascii': False})


def _get_report(payload):
    report_no = (payload.get('report_no') or '').strip()
    if not report_no:
        return None, JsonResponse({'ok': False, 'error': '缺少报告号'}, status=400, json_dumps_params={'ensure_ascii': False})
    try:
        return TestReport.objects.select_related('order').get(report_no=report_no), None
    except TestReport.DoesNotExist:
        return None, JsonResponse({'ok': False, 'error': '报告不存在'}, status=404, json_dumps_params={'ensure_ascii': False})


def _status_response(message, order=None):
    payload = {'ok': True, 'message': message}
    if order:
        payload['order'] = _order_payload(order)
    return JsonResponse(payload, json_dumps_params={'ensure_ascii': False})


def _event(
    order,
    actor,
    note,
    from_status=None,
    to_status=None,
    event_type=WorkflowEvent.EventType.STATUS,
    action_code='',
    changes=None,
    schedule=None,
):
    WorkflowEvent.objects.create(
        order=order,
        actor=actor,
        event_type=event_type,
        from_status=str(from_status or ''),
        to_status=str(to_status or order.order_status or ''),
        note=note,
        action_code=action_code,
        change_data=changes or {},
        schedule=schedule,
    )


def _audit_change(label, before, after):
    def normalize(value):
        if value is None:
            return ''
        if isinstance(value, (datetime, date)):
            return value.isoformat()
        return str(value)
    return {'label': label, 'before': normalize(before), 'after': normalize(after)}


def _next_sample_no(order):
    return f'SMP-{order.order_no}-{order.samples.count() + 1:02d}'


def _next_report_no(order):
    return f'RPT-{order.order_no}-{order.reports.count() + 1:02d}'


def _next_invoice_no(order):
    return f'INV-{order.order_no}-{order.invoices.count() + 1:02d}'


def _first_user_in_group(role_name):
    return get_user_model().objects.filter(groups__name=role_name, is_active=True).first()


def _user_in_role(user_id, role_name):
    if not user_id:
        return None
    return get_user_model().objects.filter(
        id=user_id, groups__name=role_name, is_active=True
    ).first()


def _user_in_lab_manager(user_id, lab_type=None):
    if not user_id:
        return None
    manager_roles = [ROLE_LAB_MANAGER]
    queryset = get_user_model().objects.filter(
        id=user_id,
        is_active=True,
    ).filter(
        Q(groups__name__in=manager_roles) | Q(lims_lab_profile__position=LabStaffProfile.Position.MANAGER)
    )
    return queryset.first()


def _configure_v2_routes(order, actor, payload):
    routes = payload.get('execution_routes') or []
    if isinstance(routes, str):
        routes = [routes]
    routes = list(dict.fromkeys(routes))
    valid_routes = {'laboratory', 'outsource'}
    if not routes or not set(routes).issubset(valid_routes):
        return '技术评审必须选择至少一条有效执行路径'
    has_internal_route = 'laboratory' in routes
    # 全部委外的订单可以在技术评审时重新拆分为“自主 + 委外”。
    # 只有既未选择自主、也未选择委外的非法旧数据才继续拦截。
    if has_internal_route and not order.autonomous_execution and not order.outsourced_execution:
        return '销售订单未选择“自主”或“委外”，不能分配执行路径'
    if 'outsource' in routes and not order.outsourced_execution:
        return '销售订单未选择“委外”，不能分配委外路径'

    route_specs = []
    if 'laboratory' in routes:
        manager = _user_in_lab_manager(payload.get('laboratory_manager_id'))
        if not manager:
            return '请选择有效的实验室负责人'
        route_specs.append((SchedulePlan.TestType.LAB, manager, payload.get('laboratory_task') or order.test_demand))
    if 'outsource' in routes:
        owner_id = payload.get('outsource_owner_id')
        manager = _user_in_lab_manager(owner_id)
        if not manager:
            return '请选择负责委外管理的内部实验室负责人'
        route_specs.append((SchedulePlan.TestType.OUTSOURCE, manager, payload.get('outsource_task') or order.test_demand))

    manager_ids = {manager.id for _, manager, _ in route_specs}
    try:
        lead_id = int(payload.get('lead_lab_manager_id') or 0)
    except (TypeError, ValueError):
        lead_id = 0
    if lead_id not in manager_ids:
        return '主责实验室负责人必须是本订单已分配的负责人之一'

    order.schedules.filter(samples__isnull=True, experiments__isnull=True).delete()
    for test_type, manager, task in route_specs:
        outsource_defaults = {}
        if test_type == SchedulePlan.TestType.OUTSOURCE:
            try:
                requirement = order.outsource_requirement
            except OutsourceRequirement.DoesNotExist:
                requirement = None
            if requirement:
                outsource_defaults = {
                    # 委外资料允许下单后补录；金额为空时，排期记录使用
                    # 0 作为“尚未补录”的安全默认值，不能把 None 写入
                    # SchedulePlan.outsource_price（该字段不允许为空）。
                    'outsource_factory': requirement.outsource_company or '',
                    'outsource_price': requirement.outsource_amount or Decimal('0.00'),
                    'plan_start_time': requirement.experiment_start_time,
                    'plan_end_time': requirement.experiment_end_time,
                }
        SchedulePlan.objects.create(
            order=order,
            test_type=test_type,
            lab_manager=manager,
            schedule_status=SchedulePlan.Status.NEW,
            quality_user=manager,
            assigned_by=actor,
            remark=task,
            **outsource_defaults,
        )
    order.lead_lab_manager_id = lead_id
    order.execution_mode = (
        route_specs[0][0] if len(route_specs) == 1 else LabOrder.ExecutionMode.MIXED
    )
    if has_internal_route and order.outsourced_execution:
        order.autonomous_execution = True
    order.save(update_fields=['lead_lab_manager', 'execution_mode', 'autonomous_execution', 'update_time'])
    return ''


def _schedule_for_actor(order, payload, user):
    schedule_id = payload.get('schedule_id')
    schedules = order.schedules.all()
    if schedule_id:
        schedules = schedules.filter(id=schedule_id)
    if order.workflow_version == LabOrder.WorkflowVersion.LAB_DIRECT and not _is_chairman(user):
        if _is_lab_operator(user):
            lab_type = _user_lab_type(user)
            schedules = schedules.filter(_lab_schedule_query(lab_type)) if lab_type else schedules.none()
        else:
            schedules = schedules.filter(lab_manager=user)
    return schedules.order_by('id').first()


def current_user(request):
    return JsonResponse(_user_payload(request.user), json_dumps_params={'ensure_ascii': False})


@csrf_exempt
def lims_login(request):
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except json.JSONDecodeError:
        return JsonResponse({'ok': False, 'error': '请求格式错误'}, status=400, json_dumps_params={'ensure_ascii': False})

    username = payload.get('username', '').strip()
    password = payload.get('password', '')
    remember_me = bool(payload.get('remember_me'))
    user = authenticate(request, username=username, password=password)
    if user is None:
        return JsonResponse({'ok': False, 'error': '用户名或密码错误'}, status=400, json_dumps_params={'ensure_ascii': False})
    if not user.is_active:
        return JsonResponse({'ok': False, 'error': '账号已停用'}, status=403, json_dumps_params={'ensure_ascii': False})

    login(request, user)
    # 只延长服务端会话 Cookie 的有效期，不保存或回传用户密码。
    request.session.set_expiry(60 * 60 * 24 * 14 if remember_me else 0)
    return JsonResponse({'ok': True, 'user': _user_payload(user)}, json_dumps_params={'ensure_ascii': False})


@csrf_exempt
def lims_logout(request):
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    logout(request)
    return JsonResponse({'ok': True})


@csrf_exempt
def change_password(request):
    """Allow an authenticated employee to replace the initial password safely."""
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    if not request.user.is_authenticated:
        return JsonResponse({'ok': False, 'error': '请先登录'}, status=401, json_dumps_params={'ensure_ascii': False})
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except json.JSONDecodeError:
        return JsonResponse({'ok': False, 'error': '请求格式错误'}, status=400, json_dumps_params={'ensure_ascii': False})

    current_password = payload.get('current_password', '')
    new_password = payload.get('new_password', '')
    confirm_password = payload.get('confirm_password', '')
    if not current_password or not new_password or not confirm_password:
        return JsonResponse({'ok': False, 'error': '请完整填写当前密码、新密码和确认密码'}, status=400, json_dumps_params={'ensure_ascii': False})
    if authenticate(request, username=request.user.username, password=current_password) is None:
        return JsonResponse({'ok': False, 'error': '当前密码不正确'}, status=400, json_dumps_params={'ensure_ascii': False})
    if len(new_password) < 8 or not re.search(r'[A-Za-z]', new_password) or not re.search(r'\d', new_password) or not re.search(r'[^A-Za-z0-9]', new_password):
        return JsonResponse({'ok': False, 'error': '新密码至少 8 位，且必须包含字母、数字和符号'}, status=400, json_dumps_params={'ensure_ascii': False})
    if new_password != confirm_password:
        return JsonResponse({'ok': False, 'error': '两次输入的新密码不一致'}, status=400, json_dumps_params={'ensure_ascii': False})
    if new_password == current_password:
        return JsonResponse({'ok': False, 'error': '新密码不能与当前密码相同'}, status=400, json_dumps_params={'ensure_ascii': False})

    request.user.set_password(new_password)
    request.user.save(update_fields=['password'])
    logout(request)
    return JsonResponse({'ok': True, 'message': '密码修改成功，请使用新密码重新登录'}, json_dumps_params={'ensure_ascii': False})


@csrf_exempt
@transaction.atomic
def add_employee(request):
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    if not _is_chairman(request.user):
        return JsonResponse({'ok': False, 'error': '仅总经理可以添加员工'}, status=403, json_dumps_params={'ensure_ascii': False})

    try:
        payload = json.loads(request.body.decode('utf-8'))
    except json.JSONDecodeError:
        return JsonResponse({'ok': False, 'error': '请求格式错误'}, status=400, json_dumps_params={'ensure_ascii': False})

    username = payload.get('username', '').strip()
    password = payload.get('password', '').strip()
    email = payload.get('email', '').strip()
    display_name = payload.get('display_name', '').strip()
    role = payload.get('role', '').strip()
    # Lab staff are no longer assigned to separate physical labs.
    lab_type = LabDevice.LabType.LAB

    if not username or not password:
        return JsonResponse({'ok': False, 'error': '用户名和密码必填'}, status=400, json_dumps_params={'ensure_ascii': False})
    if role not in VALID_ROLES:
        return JsonResponse({'ok': False, 'error': '请选择有效岗位；商务评审由总经理负责，技术评审由常务副总经理负责'}, status=400)
    if role == ROLE_QUALITY:
        return JsonResponse({'ok': False, 'error': 'V2 工作流已取消质量部岗位，请选择实验室负责人'}, status=400, json_dumps_params={'ensure_ascii': False})
    user_model = get_user_model()
    if user_model.objects.filter(username=username).exists():
        return JsonResponse({'ok': False, 'error': '用户名已存在'}, status=400, json_dumps_params={'ensure_ascii': False})

    employee = user_model.objects.create_user(
        username=username,
        password=password,
        email=email,
        first_name=display_name,
        is_staff=role not in {ROLE_LAB_OPERATOR, ROLE_LEGACY_LAB_OPERATOR},
    )
    if role:
        group, _ = Group.objects.get_or_create(name=role)
        employee.groups.add(group)
    profile_position = None
    if role == ROLE_LAB_OPERATOR:
        profile_position = LabStaffProfile.Position.OPERATOR
    elif role == ROLE_LAB_MANAGER:
        profile_position = LabStaffProfile.Position.MANAGER
    if profile_position:
        LabStaffProfile.objects.update_or_create(
            user=employee,
            defaults={'lab_type': lab_type, 'position': profile_position, 'is_active': True},
        )

    return JsonResponse(
        {
            'ok': True,
            'employee': {
                'id': employee.id,
                'username': employee.username,
                'display_name': employee.first_name or employee.username,
                'email': employee.email,
                'role': role,
                'lab_type': lab_type or None,
            },
        },
        json_dumps_params={'ensure_ascii': False},
    )


def _device_lab_types_for_user(user, include_read_only=False):
    if _is_chairman(user) or (include_read_only and ROLE_GENERAL_MANAGER in _roles(user)):
        return [LabDevice.LabType.LAB]
    roles = set(_roles(user))
    if _is_lab_manager(user):
        return [LabDevice.LabType.LAB]
    return []


@csrf_exempt
@transaction.atomic
def lab_devices(request):
    auth_error = _require_auth(request)
    if auth_error:
        return auth_error
    allowed_types = _device_lab_types_for_user(request.user, include_read_only=request.method == 'GET')
    if not allowed_types:
        return JsonResponse({'ok': False, 'error': '当前岗位无权访问设备管理'}, status=403, json_dumps_params={'ensure_ascii': False})
    if request.method == 'GET':
        devices = LabDevice.objects.filter(lab_type__in=allowed_types).order_by('lab_type', 'device_code')
        return JsonResponse(
            {'ok': True, 'devices': [_device_payload(device) for device in devices]},
            json_dumps_params={'ensure_ascii': False},
        )
    if request.method != 'POST':
        return HttpResponseNotAllowed(['GET', 'POST'])
    payload, parse_error = _json_payload(request)
    if parse_error:
        return parse_error
    # There is one laboratory now. Ignore legacy client values and always
    # persist the canonical laboratory value.
    lab_type = LabDevice.LabType.LAB
    device_code = str(payload.get('device_code') or '').strip()
    device_name = str(payload.get('device_name') or '').strip()
    if not device_code or not device_name:
        return JsonResponse({'ok': False, 'error': '设备编号和设备名称必填'}, status=400, json_dumps_params={'ensure_ascii': False})
    if LabDevice.objects.filter(device_code=device_code).exists():
        return JsonResponse({'ok': False, 'error': '设备编号已存在'}, status=400, json_dumps_params={'ensure_ascii': False})
    device = LabDevice.objects.create(
        device_code=device_code,
        device_name=device_name,
        lab_type=lab_type,
        model_spec=str(payload.get('model_spec') or '').strip(),
        capability=str(payload.get('capability') or '').strip(),
        device_status=LabDevice.Status.NORMAL,
        remark=str(payload.get('remark') or '').strip(),
        created_by=request.user,
    )
    return JsonResponse(
        {'ok': True, 'message': '设备已新增', 'device': _device_payload(device)},
        status=201,
        json_dumps_params={'ensure_ascii': False},
    )


@csrf_exempt
@transaction.atomic
def lab_device_detail(request, device_id):
    auth_error = _require_auth(request)
    if auth_error:
        return auth_error
    allowed_types = _device_lab_types_for_user(request.user)
    device = get_object_or_404(LabDevice.objects.select_for_update(), id=device_id)
    if device.lab_type not in allowed_types:
        return JsonResponse({'ok': False, 'error': '无权管理该实验室设备'}, status=403, json_dumps_params={'ensure_ascii': False})
    if request.method == 'DELETE':
        if device.schedules.exists():
            return JsonResponse(
                {'ok': False, 'error': '设备已有排期或历史记录，不能删除；请改为“设备停用”'},
                status=400,
                json_dumps_params={'ensure_ascii': False},
            )
        device.delete()
        return JsonResponse({'ok': True, 'message': '设备已删除'}, json_dumps_params={'ensure_ascii': False})
    if request.method != 'PATCH':
        return HttpResponseNotAllowed(['PATCH', 'DELETE'])
    payload, parse_error = _json_payload(request)
    if parse_error:
        return parse_error
    if 'device_code' in payload:
        device_code = str(payload.get('device_code') or '').strip()
        if not device_code:
            return JsonResponse({'ok': False, 'error': '设备编号不能为空'}, status=400, json_dumps_params={'ensure_ascii': False})
        if LabDevice.objects.exclude(pk=device.id).filter(device_code=device_code).exists():
            return JsonResponse({'ok': False, 'error': '设备编号已存在'}, status=400, json_dumps_params={'ensure_ascii': False})
        device.device_code = device_code
    try:
        status_value = int(payload.get('device_status') or device.device_status)
    except (TypeError, ValueError):
        status_value = 0
    if status_value not in LabDevice.Status.values:
        return JsonResponse({'ok': False, 'error': '设备状态无效'}, status=400, json_dumps_params={'ensure_ascii': False})
    if status_value != LabDevice.Status.NORMAL and device.schedules.filter(
        schedule_status=SchedulePlan.Status.RUNNING
    ).exists():
        return JsonResponse({'ok': False, 'error': '设备正在执行试验，不能直接维修或停用'}, status=400, json_dumps_params={'ensure_ascii': False})
    device.device_name = str(payload.get('device_name') or device.device_name).strip()
    device.model_spec = str(payload.get('model_spec') if payload.get('model_spec') is not None else device.model_spec).strip()
    device.capability = str(payload.get('capability') if payload.get('capability') is not None else device.capability).strip()
    device.remark = str(payload.get('remark') if payload.get('remark') is not None else device.remark).strip()
    device.device_status = status_value
    device.save()
    return JsonResponse(
        {'ok': True, 'message': '设备信息已更新', 'device': _device_payload(device)},
        json_dumps_params={'ensure_ascii': False},
    )


def lab_device_availability(request):
    auth_error = _require_auth(request)
    if auth_error:
        return auth_error
    role_error = _require_role(request.user, ROLE_LAB_MANAGER, ROLE_LAB_OPERATOR, ROLE_BUSINESS_DEPT)
    if role_error:
        return role_error
    try:
        schedule_id = int(request.GET.get('schedule_id') or 0)
    except (TypeError, ValueError):
        schedule_id = 0
    schedule = SchedulePlan.objects.select_related('order').filter(id=schedule_id).first()
    if not schedule or schedule.test_type == SchedulePlan.TestType.OUTSOURCE:
        return JsonResponse({'ok': False, 'error': '内部实验室排期不存在'}, status=404, json_dumps_params={'ensure_ascii': False})
    if not _can_schedule_task(request.user, schedule):
        return JsonResponse({'ok': False, 'error': '无权查询该排期设备'}, status=403, json_dumps_params={'ensure_ascii': False})
    start_time, end_time, range_error = _parse_plan_range(
        request.GET.get('start_date'), request.GET.get('end_date')
    )
    if range_error:
        return JsonResponse({'ok': False, 'error': range_error}, status=400, json_dumps_params={'ensure_ascii': False})
    devices = LabDevice.objects.order_by('device_code')
    return JsonResponse(
        {
            'ok': True,
            'schedule_id': schedule.id,
            'devices': [_device_payload(device, start_time, end_time, schedule.id) for device in devices],
        },
        json_dumps_params={'ensure_ascii': False},
    )


def _laboratory_schedule_queryset(request):
    assigned_scope = request.GET.get('scope') == 'assigned'
    # The laboratory is unified. Legacy lab/lab_type query parameters are
    # accepted for old clients but never influence the result.
    global_reader = _is_chairman(request.user) or bool({ROLE_GENERAL_MANAGER, ROLE_BUSINESS_DEPT, ROLE_QUALITY}.intersection(_roles(request.user)))
    lab_type = LabDevice.LabType.LAB
    if not _has_any_role(request.user, ROLE_LAB_MANAGER, ROLE_LAB_OPERATOR, ROLE_GENERAL_MANAGER, ROLE_BUSINESS_DEPT, ROLE_QUALITY):
        return None, None, JsonResponse({'ok': False, 'error': '当前岗位无权查询实验室订单'}, status=403, json_dumps_params={'ensure_ascii': False})

    schedules = SchedulePlan.objects.select_related(
        'order', 'order__sale_user', 'lab_manager', 'device'
    ).prefetch_related(
        Prefetch('sample_photos', queryset=SamplePhoto.objects.order_by('create_time', 'id'), to_attr='ordered_sample_photos'),
        Prefetch(
            'samples',
            queryset=Sample.objects.select_related('quality_user', 'outbound_by').order_by('id'),
            to_attr='ordered_samples',
        ),
        Prefetch(
            'experiments',
            queryset=Experiment.objects.select_related('test_operator').order_by('-create_time'),
            to_attr='ordered_experiments',
        ),
    ).exclude(
        # 已开票办结和退单仍可能存在历史排期记录，但不应再次进入
        # 实验操作队列；其余历史状态继续保留，避免丢失待评审/待分配
        # 的实验室可见任务。
        order__order_status__in=[LabOrder.Status.INVOICED_CLOSED, LabOrder.Status.CANCELLED]
    ).distinct()
    if assigned_scope and not global_reader:
        schedules = schedules.filter(
            _lab_schedule_query() if _is_lab_operator(request.user) else Q(lab_manager=request.user)
        )
    elif not global_reader and _is_lab_manager(request.user):
        schedules = schedules.filter(lab_manager=request.user)
    elif not global_reader and _is_lab_operator(request.user):
        schedules = schedules.filter(_lab_schedule_query())
    else:
        schedules = schedules.filter(test_type=SchedulePlan.TestType.LAB)
    if request.GET.get('test_type') in {'1', '2', '3'}:
        requested_type = int(request.GET['test_type'])
        schedules = schedules.filter(test_type=SchedulePlan.TestType.LAB if requested_type == 2 else requested_type)
    keyword = (request.GET.get('keyword') or '').strip()
    if keyword:
        schedules = schedules.filter(
            Q(order__order_no__icontains=keyword)
            | Q(order__contract_no__icontains=keyword)
            | Q(order__customer_name__icontains=keyword)
            | Q(order__project_name__icontains=keyword)
            | Q(remark__icontains=keyword)
            | Q(device__device_name__icontains=keyword)
        )
    if request.GET.get('order_status'):
        schedules = schedules.filter(order__order_status=request.GET['order_status'])
    if request.GET.get('schedule_status'):
        schedules = schedules.filter(schedule_status=request.GET['schedule_status'])
    if request.GET.get('device_id'):
        schedules = schedules.filter(device_id=request.GET['device_id'])
    start_time = _parse_datetime(request.GET.get('start_date'))
    end_time = _parse_datetime(request.GET.get('end_date'))
    if end_time:
        end_time += timezone.timedelta(days=1)
    if start_time:
        schedules = schedules.filter(plan_end_time__gte=start_time)
    if end_time:
        schedules = schedules.filter(plan_start_time__lt=end_time)
    selected_ids = [value for value in (request.GET.get('schedule_ids') or '').split(',') if value.isdigit()]
    if selected_ids:
        schedules = schedules.filter(id__in=selected_ids)
    schedules = schedules.annotate(
        operation_priority=Case(
            When(
                order__workflow_version=LabOrder.WorkflowVersion.LAB_DIRECT,
                order__order_status__in=[LabOrder.Status.SCHEDULING, LabOrder.Status.TESTING],
                schedule_status=SchedulePlan.Status.NEW,
                scheduled_at__isnull=True,
                then=Value(-1),
            ),
            When(schedule_status=SchedulePlan.Status.CHANGE_PENDING, then=Value(0)),
            When(schedule_status=SchedulePlan.Status.NEW, sample_arrived=True, then=Value(1)),
            When(schedule_status=SchedulePlan.Status.RUNNING, then=Value(2)),
            When(schedule_status=SchedulePlan.Status.ENDED, then=Value(3)),
            When(schedule_status=SchedulePlan.Status.NEW, sample_arrived=False, then=Value(4)),
            When(schedule_status=SchedulePlan.Status.FINISHED, then=Value(5)),
            default=Value(6),
            output_field=IntegerField(),
        )
    )
    return schedules.order_by(
        'operation_priority',
        F('plan_start_time').asc(nulls_last=True),
        '-create_time',
        '-id',
    ), lab_type, None


def laboratory_orders(request):
    if request.method != 'GET':
        return HttpResponseNotAllowed(['GET'])
    auth_error = _require_auth(request)
    if auth_error:
        return auth_error
    schedules, lab_type, error = _laboratory_schedule_queryset(request)
    if error:
        return error
    metadata_query = request.GET.copy()
    for key in ('keyword', 'order_status', 'schedule_status', 'device_id', 'start_date', 'end_date', 'schedule_ids'):
        metadata_query.pop(key, None)
    current_query = request.GET
    request.GET = metadata_query
    metadata_schedules, _, metadata_error = _laboratory_schedule_queryset(request)
    request.GET = current_query
    if metadata_error:
        metadata_schedules = schedules
    try:
        page = max(1, int(request.GET.get('page') or 1))
        page_size = max(10, min(500, int(request.GET.get('page_size') or 100)))
    except (TypeError, ValueError):
        page, page_size = 1, 100
    total = schedules.count()
    start = (page - 1) * page_size
    items = schedules[start:start + page_size]
    return JsonResponse(
        {
            'ok': True,
            'lab_type': lab_type,
            'total': total,
            'page': page,
            'page_size': page_size,
            'filter_options': _laboratory_filter_options(metadata_schedules),
            'items': [_schedule_payload(schedule) for schedule in items],
        },
        json_dumps_params={'ensure_ascii': False},
    )


def laboratory_orders_export(request):
    if request.method != 'GET':
        return HttpResponseNotAllowed(['GET'])
    auth_error = _require_auth(request)
    if auth_error:
        return auth_error
    schedules, lab_type, error = _laboratory_schedule_queryset(request)
    if error:
        return error

    workbook = Workbook()
    sheet = workbook.active
    lab_name = '实验室' if lab_type == 0 else dict(LabDevice.LabType.choices)[lab_type]
    can_view_amounts = _can_view_order_amounts(request.user)
    sheet.title = '实验室订单'
    headers = [
        '序号', '订单号', '合同编号', '客户名称', '项目名称', '试验任务', '执行路径', '设备编号', '设备名称',
        '计划开始', '计划结束', '预入库时间', '实际入库时间', '入库照片', '出库时间', '出库操作人',
        '样品状态', '排期状态', '订单状态', '负责人', '试验状态', '实验结果',
        '实际开始', '实际结束', '实验操作人', '实验结论', '销售',
    ]
    if can_view_amounts:
        headers.append('报价')
    headers.append('预计交付')
    sheet.append(headers)
    header_fill = PatternFill('solid', fgColor='1F4E78')
    for cell in sheet[1]:
        cell.fill = header_fill
        cell.font = Font(color='FFFFFF', bold=True)
        cell.alignment = Alignment(horizontal='center', vertical='center')
    for index, schedule in enumerate(schedules[:5000], start=1):
        order = schedule.order
        experiment = schedule.ordered_experiments[0] if schedule.ordered_experiments else None
        samples = _schedule_samples(schedule)
        sample = samples[0] if samples else None
        photos = getattr(schedule, 'ordered_sample_photos', [])
        row = [
            index,
            order.order_no,
            order.contract_no,
            order.customer_name,
            order.project_name,
            schedule.remark,
            _display_test_type(schedule.test_type),
            schedule.device.device_code if schedule.device else '',
            schedule.device.device_name if schedule.device else '',
            _display_date(schedule.plan_start_time),
            _display_date(schedule.plan_end_time),
            _display_datetime(order.expect_sample_arrive),
            _display_datetime(sample.actual_arrive_time if sample else schedule.sample_arrived_at),
            '、'.join(photo.original_name for photo in photos),
            _display_datetime(sample.outbound_time) if sample else '',
            _display_user(sample.outbound_by) if sample else '',
            sample.get_sample_status_display() if sample else ('样品已到' if schedule.sample_arrived else '样品未到'),
            schedule.get_schedule_status_display(),
            order.get_order_status_display(),
            _display_user(schedule.lab_manager),
            experiment.get_test_status_display() if experiment else '',
            experiment.get_result_status_display() if experiment and experiment.result_status else '',
            _display_datetime(experiment.test_start_time) if experiment else '',
            _display_datetime(experiment.test_end_time) if experiment else '',
            _display_user(experiment.test_operator) if experiment else '',
            experiment.test_conclusion_temp if experiment else '',
            _display_user(order.sale_user),
        ]
        if can_view_amounts:
            row.append(float(order.total_quote))
        row.append(_display_date(order.expect_delivery_time))
        sheet.append(row)
    widths = [8, 20, 20, 24, 30, 34, 18, 18, 22, 14, 14, 18, 18, 28, 18, 16, 14, 16, 16, 16, 16, 14, 18, 18, 16, 28, 14]
    if can_view_amounts:
        widths.append(14)
    widths.append(14)
    for column, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(column)].width = width
    sheet.freeze_panes = 'A2'
    sheet.auto_filter.ref = sheet.dimensions
    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    filename = f'{lab_name}订单台账_{date.today().isoformat()}.xlsx'
    response = HttpResponse(
        output.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = f"attachment; filename*=UTF-8''{quote(filename)}"
    return response


def _sales_order_queryset(request, require_sales_role=True):
    roles = set(_roles(request.user))
    can_view_all_sales_orders = (
        _is_chairman(request.user)
        or ROLE_SALES_MANAGER in roles
        or ROLE_BUSINESS_DEPT in roles
        or ROLE_BUSINESS_STAFF in roles
        or GLOBAL_READ_ONLY_ROLES.intersection(roles)
    )
    if require_sales_role and not can_view_all_sales_orders and ROLE_SALES not in roles:
        return None, JsonResponse(
            {'ok': False, 'error': '仅销售或销售经理可以查询销售订单'},
            status=403,
            json_dumps_params={'ensure_ascii': False},
        )
    if require_sales_role:
        orders = LabOrder.objects.select_related(
            'sale_user', 'lead_lab_manager', 'outsource_requirement',
        ).prefetch_related(
            'documents',
            Prefetch(
                'reports',
                queryset=TestReport.objects.order_by('-update_time', '-create_time', '-id'),
                to_attr='payload_reports',
            ),
            Prefetch('schedules', queryset=SchedulePlan.objects.only('id', 'order_id', 'scheduled_at', 'schedule_status'), to_attr='payload_schedules'),
        )
        if not can_view_all_sales_orders:
            orders = orders.filter(sale_user=request.user)
    else:
        orders = _orders_for_user(request.user)
    orders = orders.order_by('-create_time', '-id')
    keyword = (request.GET.get('keyword') or '').strip()
    if keyword:
        orders = orders.filter(
            Q(order_no__icontains=keyword)
            | Q(contract_no__icontains=keyword)
            | Q(customer_name__icontains=keyword)
            | Q(project_name__icontains=keyword)
            | Q(sale_user__username__icontains=keyword)
            | Q(sale_user__first_name__icontains=keyword)
        )
    status = (request.GET.get('order_status') or '').strip()
    if status:
        try:
            status_value = int(status)
        except (TypeError, ValueError):
            return None, JsonResponse(
                {'ok': False, 'error': '订单状态筛选值不正确'},
                status=400,
                json_dumps_params={'ensure_ascii': False},
            )
        if status_value not in LabOrder.Status.values:
            return None, JsonResponse(
                {'ok': False, 'error': '订单状态筛选值不正确'},
                status=400,
                json_dumps_params={'ensure_ascii': False},
            )
        orders = orders.filter(order_status=status_value)
    attribute = (request.GET.get('execution_attribute') or '').strip()
    if attribute == 'autonomous':
        orders = orders.filter(autonomous_execution=True)
    elif attribute == 'outsource':
        orders = orders.filter(outsourced_execution=True)
    sales_user = (request.GET.get('sales_user') or '').strip()
    if sales_user.isdigit():
        orders = orders.filter(sale_user_id=int(sales_user))
    urgent = (request.GET.get('urgent') or '').strip()
    if urgent in {'1', 'true'}:
        orders = orders.filter(remark__icontains='加急')
    elif urgent in {'0', 'false'}:
        orders = orders.exclude(remark__icontains='加急')
    for field, lookup in [('create_from', 'create_time__date__gte'), ('create_to', 'create_time__date__lte'), ('delivery_from', 'expect_delivery_time__date__gte'), ('delivery_to', 'expect_delivery_time__date__lte')]:
        value = (request.GET.get(field) or '').strip()
        if value:
            orders = orders.filter(**{lookup: value})
    sort = (request.GET.get('sort') or '').strip()
    if sort == 'delivery_asc':
        orders = orders.order_by('expect_delivery_time', '-create_time', '-id')
    elif sort == 'delivery_desc':
        orders = orders.order_by('-expect_delivery_time', '-create_time', '-id')
    elif sort == 'amount_desc':
        orders = orders.order_by('-total_quote', '-create_time', '-id')
    return orders, None


def _sales_filter_options(orders):
    status_map = dict(LabOrder.Status.choices)
    status_values = list(orders.values_list('order_status', flat=True).distinct())
    sales = orders.select_related('sale_user').values('sale_user__id', 'sale_user__username', 'sale_user__first_name', 'sale_user__last_name').distinct()
    sales_options = []
    for item in sales:
        name = ' '.join(filter(None, [item['sale_user__first_name'], item['sale_user__last_name']])).strip() or item['sale_user__username'] or '未分配'
        sales_options.append({'value': item['sale_user__id'], 'label': name})
    attributes = []
    if orders.filter(autonomous_execution=True).exists():
        attributes.append({'value': 'autonomous', 'label': '自主'})
    if orders.filter(outsourced_execution=True).exists():
        attributes.append({'value': 'outsource', 'label': '委外'})
    return {
        'statuses': [{'value': value, 'label': status_map.get(value, str(value))} for value in status_values],
        'execution_attributes': attributes,
        'urgent': orders.filter(remark__icontains='加急').exists(),
        'sales': sales_options,
    }


def _laboratory_filter_options(schedules):
    order_status_map = dict(LabOrder.Status.choices)
    schedule_status_map = dict(SchedulePlan.Status.choices)
    status_values = list(schedules.values_list('order__order_status', flat=True).distinct())
    schedule_values = list(schedules.values_list('schedule_status', flat=True).distinct())
    devices = schedules.filter(device_id__isnull=False).values('device_id', 'device__device_code', 'device__device_name').distinct()
    return {
        'statuses': [{'value': value, 'label': order_status_map.get(value, str(value))} for value in status_values],
        'schedule_statuses': [{'value': value, 'label': schedule_status_map.get(value, str(value))} for value in schedule_values],
        'devices': [{'value': item['device_id'], 'label': ' · '.join(filter(None, [item['device__device_code'], item['device__device_name']]))} for item in devices],
        'test_types': [{'value': value, 'label': dict(SchedulePlan.TestType.choices).get(value, str(value))} for value in schedules.values_list('test_type', flat=True).distinct()],
    }


def sales_manager_orders(request):
    if request.method != 'GET':
        return HttpResponseNotAllowed(['GET'])
    auth_error = _require_auth(request)
    if auth_error:
        return auth_error
    orders, error = _sales_order_queryset(request, require_sales_role=False)
    if error:
        return error
    metadata_query = request.GET.copy()
    for key in ('keyword', 'order_status', 'execution_attribute', 'sales_user', 'urgent', 'create_from', 'create_to', 'delivery_from', 'delivery_to', 'sort'):
        metadata_query.pop(key, None)
    current_query = request.GET
    request.GET = metadata_query
    metadata_orders, metadata_error = _sales_order_queryset(request, require_sales_role=False)
    request.GET = current_query
    if metadata_error:
        metadata_orders = orders
    try:
        page = max(1, int(request.GET.get('page') or 1))
        page_size = max(10, min(100, int(request.GET.get('page_size') or 10)))
    except (TypeError, ValueError):
        page, page_size = 1, 10
    total = orders.count()
    start = (page - 1) * page_size
    return JsonResponse(
        {
            'ok': True,
            'total': total,
            'page': page,
            'page_size': page_size,
            'filter_options': _sales_filter_options(metadata_orders),
            'items': [_order_payload(order, viewer=request.user) for order in orders[start:start + page_size]],
        },
        json_dumps_params={'ensure_ascii': False},
    )


def sales_manager_orders_export(request):
    if request.method != 'GET':
        return HttpResponseNotAllowed(['GET'])
    auth_error = _require_auth(request)
    if auth_error:
        return auth_error
    orders, error = _sales_order_queryset(request)
    if error:
        return error

    workbook = Workbook()
    sheet = workbook.active
    roles = set(_roles(request.user))
    can_view_all_sales_orders = (
        _is_chairman(request.user)
        or ROLE_SALES_MANAGER in roles
        or ROLE_BUSINESS_DEPT in roles
        or ROLE_BUSINESS_STAFF in roles
        or GLOBAL_READ_ONLY_ROLES.intersection(roles)
    )
    can_view_amounts = _can_view_order_amounts(request.user)
    sheet.title = '全部销售订单' if can_view_all_sales_orders else '我的全部订单'
    headers = [
        '序号', '订单号', '合同编号', '销售账号', '销售姓名', '客户名称', '项目名称', '行业', '执行属性',
        '订单状态', '报价金额', '预计样品到达', '预计交付', '创建时间', '委外公司', '委外金额',
        '委托单号', '承接金额',
    ]
    sheet.append(headers)
    header_fill = PatternFill('solid', fgColor='1F4E78')
    for cell in sheet[1]:
        cell.fill = header_fill
        cell.font = Font(color='FFFFFF', bold=True)
        cell.alignment = Alignment(horizontal='center', vertical='center')
    for index, order in enumerate(orders.iterator(chunk_size=500), start=1):
        outsource = getattr(order, 'outsource_requirement', None)
        attributes = []
        if order.autonomous_execution:
            attributes.append('自主')
        if order.outsourced_execution:
            attributes.append('委外')
        sheet.append([
            index,
            order.order_no,
            order.contract_no,
            order.sale_user.username if order.sale_user else '',
            _display_user(order.sale_user),
            order.customer_name,
            order.project_name,
            order.get_industry_category_display(),
            '、'.join(attributes),
            order.get_order_status_display(),
            float(order.total_quote) if can_view_amounts else '',
            _display_datetime(order.expect_sample_arrive),
            _display_datetime(order.expect_delivery_time),
            _display_datetime(order.create_time),
            outsource.outsource_company if outsource else '',
            float(outsource.outsource_amount) if outsource and can_view_amounts and outsource.outsource_amount is not None else '',
            outsource.entrust_order_no if outsource else '',
            float(outsource.undertaking_amount) if outsource and can_view_amounts and outsource.undertaking_amount is not None else '',
        ])
    widths = [8, 22, 20, 18, 16, 28, 32, 12, 16, 16, 14, 18, 18, 18, 28, 14, 20, 14]
    for column, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(column)].width = width
    sheet.freeze_panes = 'A2'
    sheet.auto_filter.ref = sheet.dimensions
    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    export_scope = '全部销售订单' if can_view_all_sales_orders else '我的全部订单'
    filename = f'{export_scope}_{date.today().isoformat()}.xlsx'
    response = HttpResponse(
        output.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = f"attachment; filename*=UTF-8''{quote(filename)}"
    return response


def finance_orders_export(request):
    """导出财务订单总表：一笔订单一行，回款明细在单元格内换行展示。"""
    if request.method != 'GET':
        return HttpResponseNotAllowed(['GET'])
    auth_error = _require_auth(request)
    if auth_error:
        return auth_error
    if not _can_view_finance(request.user) or ROLE_ACCOUNTING not in set(_roles(request.user)):
        return JsonResponse({'ok': False, 'error': '仅会计可以导出包含回款信息的订单表'}, status=403, json_dumps_params={'ensure_ascii': False})

    orders = _orders_for_user(request.user).exclude(
        order_status=LabOrder.Status.CANCELLED,
    ).prefetch_related(
        Prefetch(
            'invoices',
            queryset=Invoice.objects.select_related('finance_user').order_by('-invoice_date', '-create_time', '-id'),
        ),
        Prefetch(
            'payments',
            queryset=OrderPayment.objects.select_related('accounting_user').order_by('-payment_date', '-create_time', '-id'),
            to_attr='ordered_payments',
        ),
    ).order_by('-create_time', '-id')
    keyword = (request.GET.get('keyword') or '').strip()
    if keyword:
        orders = orders.filter(
            Q(order_no__icontains=keyword)
            | Q(contract_no__icontains=keyword)
            | Q(customer_name__icontains=keyword)
            | Q(project_name__icontains=keyword)
        )
    try:
        status = request.GET.get('order_status')
        if status not in (None, ''):
            orders = orders.filter(order_status=int(status))
    except (TypeError, ValueError):
        return JsonResponse({'ok': False, 'error': '订单状态筛选值不正确'}, status=400, json_dumps_params={'ensure_ascii': False})

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = '财务订单回款'
    headers = [
        '序号', '订单号', '合同编号', '客户名称', '项目名称', '订单状态', '订单报价',
        '累计回款', '待回款', '回款状态', '回款笔数', '回款明细', '回款登记人',
        '累计已开票', '待开票', '开票状态', '开票笔数', '开票明细',
    ]
    sheet.append(headers)
    header_fill = PatternFill('solid', fgColor='1F4E78')
    for cell in sheet[1]:
        cell.fill = header_fill
        cell.font = Font(color='FFFFFF', bold=True)
        cell.alignment = Alignment(horizontal='center', vertical='center')
    for index, order in enumerate(orders.iterator(chunk_size=500), start=1):
        payment_summary = _order_payment_payload(order)
        payment_lines = [
            f"{payment['payment_date']}｜{payment['amount']} 元｜{payment['remark'] or '无备注'}"
            for payment in payment_summary['payments']
        ]
        payment_accountants = [payment['accounting_user'] or '未记录' for payment in payment_summary['payments']]
        invoices = list(order.invoices.all())
        valid_invoices = [invoice for invoice in invoices if invoice.record_status == Invoice.RecordStatus.VALID]
        invoiced_total, remaining_invoice = _invoice_amounts(order)
        invoice_lines = [
            f"{invoice.invoice_no}｜{_display_date(invoice.invoice_date)}｜{invoice.invoice_amount:.2f} 元｜"
            f"{invoice.get_invoice_stage_display()}｜{_display_user(invoice.finance_user) or '未记录'}｜"
            f"{invoice.get_record_status_display()}"
            for invoice in invoices
        ]
        invoice_status = '未开票' if not valid_invoices else ('已全部开票' if remaining_invoice <= Decimal('0.01') else '部分开票')
        sheet.append([
            index,
            order.order_no,
            order.contract_no,
            order.customer_name,
            order.project_name,
            order.get_order_status_display(),
            float(order.total_quote),
            float(payment_summary['paid_total']),
            float(payment_summary['remaining_total']),
            payment_summary['payment_status'],
            payment_summary['payment_count'],
            '\n'.join(payment_lines),
            '\n'.join(payment_accountants),
            float(invoiced_total),
            float(remaining_invoice),
            invoice_status,
            len(valid_invoices),
            '\n'.join(invoice_lines),
        ])
    widths = [8, 22, 20, 28, 32, 18, 16, 16, 16, 14, 12, 64, 18, 16, 16, 14, 12, 80]
    for column, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(column)].width = width
    for row in sheet.iter_rows(min_row=2, min_col=12, max_col=13):
        row[0].alignment = Alignment(wrap_text=True, vertical='top')
    for row in sheet.iter_rows(min_row=2, min_col=18, max_col=18):
        row[0].alignment = Alignment(wrap_text=True, vertical='top')
    sheet.freeze_panes = 'A2'
    sheet.auto_filter.ref = sheet.dimensions
    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    filename = f'财务订单回款_{date.today().isoformat()}.xlsx'
    response = HttpResponse(
        output.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = f"attachment; filename*=UTF-8''{quote(filename)}"
    return response


ORDER_DOCUMENT_EXTENSIONS = {'.doc', '.docx', '.pdf', '.jpg', '.jpeg', '.png'}
ORDER_DOCUMENT_MAX_SIZE = 20 * 1024 * 1024
ORDER_DOCUMENT_TOTAL_MAX_SIZE = 40 * 1024 * 1024


def _validate_order_documents(files, label, max_count):
    if len(files) > max_count:
        return f'{label}最多上传 {max_count} 个文件'
    for uploaded_file in files:
        extension = Path(uploaded_file.name).suffix.lower()
        if extension not in ORDER_DOCUMENT_EXTENSIONS:
            return f'{uploaded_file.name} 格式不支持，仅允许 Word、PDF、JPG、PNG'
        if uploaded_file.size > ORDER_DOCUMENT_MAX_SIZE:
            return f'{uploaded_file.name} 超过 20MB，请压缩后重新上传'
    return ''


def _request_order_payload(request):
    if request.content_type and request.content_type.startswith('multipart/form-data'):
        return request.POST, None
    try:
        return json.loads(request.body.decode('utf-8')), None
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None, JsonResponse(
            {'ok': False, 'error': '请求格式错误'},
            status=400,
            json_dumps_params={'ensure_ascii': False},
        )


def _truthy(value):
    return str(value).strip().lower() in {'1', 'true', 'yes', 'on'}


def _contains_corrupted_text(value):
    if isinstance(value, str):
        return bool(CORRUPTED_TEXT_PATTERN.search(value))
    if hasattr(value, 'lists'):
        return any(
            _contains_corrupted_text(item)
            for _, values in value.lists()
            for item in values
        )
    if isinstance(value, dict):
        return any(_contains_corrupted_text(item) for item in value.values())
    if isinstance(value, (list, tuple, set)):
        return any(_contains_corrupted_text(item) for item in value)
    return False


def _corrupted_text_response():
    return JsonResponse(
        {'ok': False, 'error': '提交内容存在异常编码（连续问号），请重新输入后再提交'},
        status=400,
        json_dumps_params={'ensure_ascii': False},
    )


@csrf_exempt
@transaction.atomic
def create_order(request):
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    if not request.user.is_authenticated:
        return JsonResponse({'ok': False, 'error': '请先登录'}, status=401, json_dumps_params={'ensure_ascii': False})

    roles = set(_roles(request.user))
    if not (_is_chairman(request.user) or ROLE_SALES in roles or ROLE_BUSINESS_DEPT in roles or ROLE_MARKETING_MANAGER in roles):
        return JsonResponse({'ok': False, 'error': '仅销售、商务部、市场部部长或总经理可以下单'}, status=403, json_dumps_params={'ensure_ascii': False})

    payload, parse_error = _request_order_payload(request)
    if parse_error:
        return parse_error
    if _contains_corrupted_text(payload):
        return _corrupted_text_response()

    contract_no = payload.get('contract_no', '').strip()
    customer_name = payload.get('customer_name', '').strip()
    project_name = payload.get('project_name', '').strip()
    test_demand = payload.get('test_requirements', '').strip()
    test_method = payload.get('test_method', '').strip()
    test_standard = payload.get('test_standard', '').strip()
    customer_contact = payload.get('contact_name', '').strip()
    customer_phone = payload.get('phone', '').strip()
    expect_sample_arrive = _parse_datetime(payload.get('expected_sample_arrival'))
    expect_delivery_time = _parse_datetime(payload.get('expected_delivery_date'))
    industry_category = (payload.get('industry_category') or '').strip()

    if hasattr(payload, 'getlist'):
        execution_attributes = payload.getlist('execution_attributes')
    else:
        execution_attributes = payload.get('execution_attributes') or ['autonomous']
    if isinstance(execution_attributes, str):
        execution_attributes = [execution_attributes]
    execution_attributes = set(execution_attributes)

    valid_attributes = {'autonomous', 'outsource'}
    if not execution_attributes or not execution_attributes.issubset(valid_attributes):
        return JsonResponse(
            {'ok': False, 'error': '订单执行属性至少选择“自主”或“委外”之一'},
            status=400,
            json_dumps_params={'ensure_ascii': False},
        )

    valid_industries = {choice.value for choice in LabOrder.IndustryCategory}
    if industry_category not in valid_industries:
        return JsonResponse(
            {'ok': False, 'error': '请选择行业属性：汽车、军工或其他'},
            status=400,
            json_dumps_params={'ensure_ascii': False},
        )

    contract_files = request.FILES.getlist('contract_files')
    outsource_contract_files = request.FILES.getlist('outsource_contract_files')
    attachment_files = request.FILES.getlist('attachment_files')
    file_error = _validate_order_documents(contract_files, '合同', 1)
    file_error = file_error or _validate_order_documents(outsource_contract_files, '委外合同', 1)
    file_error = file_error or _validate_order_documents(attachment_files, '附件', 10)
    all_order_files = contract_files + outsource_contract_files + attachment_files
    if not file_error and sum(item.size for item in all_order_files) > ORDER_DOCUMENT_TOTAL_MAX_SIZE:
        file_error = '合同、委外合同与附件总大小不能超过 40MB'
    if file_error:
        return JsonResponse(
            {'ok': False, 'error': file_error},
            status=400,
            json_dumps_params={'ensure_ascii': False},
        )

    if not customer_name or not project_name or not test_demand or not expect_sample_arrive:
        return JsonResponse({'ok': False, 'error': '客户名称、项目名称、试验需求、预计样品到达时间必填'}, status=400, json_dumps_params={'ensure_ascii': False})

    raw_quoted_amount = payload.get('quoted_amount')
    if raw_quoted_amount in [None, '']:
        return JsonResponse(
            {'ok': False, 'error': '报价金额必填且必须大于 0'},
            status=400,
            json_dumps_params={'ensure_ascii': False},
        )
    try:
        total_quote = Decimal(str(raw_quoted_amount))
    except InvalidOperation:
        return JsonResponse({'ok': False, 'error': '报价金额格式错误'}, status=400, json_dumps_params={'ensure_ascii': False})
    if not total_quote.is_finite() or total_quote <= 0:
        return JsonResponse({'ok': False, 'code': 'INVALID_AMOUNT', 'error': '报价金额必须大于 0'}, status=400, json_dumps_params={'ensure_ascii': False})

    outsource_requirement_data = None
    if 'outsource' in execution_attributes:
        outsource_company = (payload.get('outsource_company') or '').strip()
        entrust_order_no = (payload.get('entrust_order_no') or '').strip()
        experiment_start_time = _parse_datetime(payload.get('outsource_experiment_start_time'))
        experiment_end_time = _parse_datetime(payload.get('outsource_experiment_end_time'))
        raw_outsource_amount = payload.get('outsource_amount')
        raw_undertaking_amount = payload.get('undertaking_amount')
        outsource_amount = None
        undertaking_amount = None
        if raw_outsource_amount not in [None, '']:
            try:
                outsource_amount = Decimal(str(raw_outsource_amount))
            except InvalidOperation:
                return JsonResponse({'ok': False, 'error': '委外金额格式错误'}, status=400, json_dumps_params={'ensure_ascii': False})
            if not outsource_amount.is_finite() or outsource_amount <= 0:
                return JsonResponse({'ok': False, 'error': '委外金额必须大于 0'}, status=400, json_dumps_params={'ensure_ascii': False})
        if raw_undertaking_amount not in [None, '']:
            try:
                undertaking_amount = Decimal(str(raw_undertaking_amount))
            except InvalidOperation:
                return JsonResponse({'ok': False, 'error': '承接金额格式错误'}, status=400, json_dumps_params={'ensure_ascii': False})
            if not undertaking_amount.is_finite() or undertaking_amount <= 0:
                return JsonResponse({'ok': False, 'error': '承接金额必须大于 0'}, status=400, json_dumps_params={'ensure_ascii': False})
        if (experiment_start_time and not experiment_end_time) or (experiment_end_time and not experiment_start_time):
            return JsonResponse({'ok': False, 'error': '委外实验起止时间需要同时填写'}, status=400, json_dumps_params={'ensure_ascii': False})
        if experiment_start_time and experiment_end_time and experiment_end_time <= experiment_start_time:
            return JsonResponse({'ok': False, 'error': '委外实验结束时间必须晚于开始时间'}, status=400, json_dumps_params={'ensure_ascii': False})
        outsource_requirement_data = {
            'outsource_company': outsource_company,
            'outsource_amount': outsource_amount,
            'entrust_order_no': entrust_order_no,
            'undertaking_amount': undertaking_amount,
            'experiment_start_time': experiment_start_time,
            'experiment_end_time': experiment_end_time,
        }
    elif outsource_contract_files:
        return JsonResponse({'ok': False, 'error': '只有选择“委外”属性的订单可以上传委外合同'}, status=400, json_dumps_params={'ensure_ascii': False})

    remark = '销售前台下单，等待商务技术评审。'
    if _truthy(payload.get('is_urgent')):
        remark = f'加急；{remark}'

    order_fields = {
        'contract_no': contract_no,
        'customer_name': customer_name,
        'customer_contact': customer_contact,
        'customer_phone': customer_phone,
        'project_name': project_name,
        'industry_category': industry_category,
        'test_demand': test_demand,
        'test_method': test_method,
        'test_standard': test_standard,
        'sale_user': request.user,
        'order_status': LabOrder.Status.PENDING_REVIEW,
        'expect_sample_arrive': expect_sample_arrive,
        'expect_delivery_time': expect_delivery_time,
        'total_quote': total_quote,
        'autonomous_execution': 'autonomous' in execution_attributes,
        'outsourced_execution': 'outsource' in execution_attributes,
        'create_by': request.user.username,
        'update_by': request.user.username,
        'remark': remark,
    }
    order = None
    for attempt in range(3):
        try:
            # The unique order number is the final guard for two sales requests
            # arriving at the same time; a savepoint lets the loser retry with
            # the next daily sequence without breaking the outer transaction.
            with transaction.atomic():
                order = LabOrder.objects.create(order_no=_next_order_no(), **order_fields)
            break
        except IntegrityError:
            if attempt == 2:
                return JsonResponse(
                    {'ok': False, 'error': '订单编号生成冲突，请稍后重试'},
                    status=503,
                    json_dumps_params={'ensure_ascii': False},
                )
    assert order is not None
    if outsource_requirement_data:
        OutsourceRequirement.objects.create(
            order=order,
            created_by=request.user,
            updated_by=request.user,
            **outsource_requirement_data,
        )
    try:
        for document_type, files in (
            (OrderDocument.DocumentType.CONTRACT, contract_files),
            (OrderDocument.DocumentType.OUTSOURCE_CONTRACT, outsource_contract_files),
            (OrderDocument.DocumentType.ATTACHMENT, attachment_files),
        ):
            for uploaded_file in files:
                uploaded_file.seek(0)
                file_sha256 = hashlib.sha256(uploaded_file.read()).hexdigest()
                uploaded_file.seek(0)
                OrderDocument.objects.create(
                    order=order,
                    document_type=document_type,
                    file=uploaded_file,
                    original_name=uploaded_file.name,
                    file_size=uploaded_file.size,
                    sha256=file_sha256,
                    uploaded_by=request.user,
                )
    except OSError:
        # File-system failures must not leak Django's HTML 500 page to the SPA,
        # and the order created above must roll back with the document write.
        transaction.set_rollback(True)
        return JsonResponse(
            {'ok': False, 'code': 'ORDER_DOCUMENT_STORAGE_UNAVAILABLE', 'error': '订单文件暂时无法保存，订单未提交，请稍后重试或联系管理员。'},
            status=503,
            json_dumps_params={'ensure_ascii': False},
        )
    WorkflowEvent.objects.create(
        order=order,
        actor=request.user,
        event_type=WorkflowEvent.EventType.STATUS,
        to_status=str(order.order_status),
        note='销售下单，进入商务技术评审。',
    )
    return JsonResponse({'ok': True, 'order': _order_payload(order, viewer=request.user)}, json_dumps_params={'ensure_ascii': False})


def download_order_document(request, document_id):
    if not request.user.is_authenticated:
        return JsonResponse({'ok': False, 'error': '请先登录'}, status=401, json_dumps_params={'ensure_ascii': False})

    document = get_object_or_404(OrderDocument.objects.select_related('order'), pk=document_id)
    if not _orders_for_user(request.user).filter(pk=document.order_id).exists():
        return JsonResponse({'ok': False, 'error': '无权下载该订单文件'}, status=403, json_dumps_params={'ensure_ascii': False})
    if (
        document.document_type in {
            OrderDocument.DocumentType.CONTRACT,
            OrderDocument.DocumentType.OUTSOURCE_CONTRACT,
        }
        and not _can_view_order_contracts(request.user, document.order)
    ):
        return JsonResponse({'ok': False, 'error': '当前岗位无权查看订单合同'}, status=403, json_dumps_params={'ensure_ascii': False})
    if not document.file or not document.file.storage.exists(document.file.name):
        return JsonResponse({'ok': False, 'error': '文件不存在或已被移除'}, status=404, json_dumps_params={'ensure_ascii': False})

    return FileResponse(
        document.file.open('rb'),
        as_attachment=True,
        filename=document.original_name,
    )


def view_sample_photo(request, photo_id):
    if not request.user.is_authenticated:
        return JsonResponse({'ok': False, 'error': '请先登录'}, status=401, json_dumps_params={'ensure_ascii': False})
    photo = get_object_or_404(SamplePhoto.objects.select_related('order'), pk=photo_id)
    can_view = _orders_for_user(request.user).filter(pk=photo.order_id).exists()
    lab_type = _user_lab_type(request.user)
    if not can_view and lab_type:
        can_view = SchedulePlan.objects.filter(pk=photo.schedule_id).filter(_lab_schedule_query(lab_type)).exists()
    if not can_view:
        return JsonResponse({'ok': False, 'error': '无权查看该样品照片'}, status=403, json_dumps_params={'ensure_ascii': False})
    if not photo.file or not photo.file.storage.exists(photo.file.name):
        return JsonResponse({'ok': False, 'error': '样品照片不存在或已被移除'}, status=404, json_dumps_params={'ensure_ascii': False})
    content_type = mimetypes.guess_type(photo.original_name)[0] or 'application/octet-stream'
    return FileResponse(photo.file.open('rb'), content_type=content_type, filename=photo.original_name)


def download_test_report(request, report_id):
    if not request.user.is_authenticated:
        return JsonResponse({'ok': False, 'error': '请先登录'}, status=401, json_dumps_params={'ensure_ascii': False})
    report = get_object_or_404(TestReport.objects.select_related('order'), pk=report_id)
    can_view = _orders_for_user(request.user).filter(pk=report.order_id).exists()
    lab_type = _user_lab_type(request.user)
    if not can_view and lab_type:
        can_view = report.order.schedules.filter(_lab_schedule_query(lab_type)).exists()
    if not can_view:
        return JsonResponse({'ok': False, 'error': '无权下载该检测报告'}, status=403, json_dumps_params={'ensure_ascii': False})
    if not report.report_file or not report.report_file.storage.exists(report.report_file.name):
        return JsonResponse({'ok': False, 'error': '检测报告文件尚未上传或已被移除'}, status=404, json_dumps_params={'ensure_ascii': False})
    extension = Path(report.report_file.name).suffix.lower() or '.bin'
    filename = f'{report.report_no}{extension}'
    response = FileResponse(
        report.report_file.open('rb'),
        content_type=mimetypes.guess_type(filename)[0] or 'application/octet-stream',
        as_attachment=request.GET.get('preview') not in {'1', 'true', 'yes'},
        filename=filename,
    )
    return response


PENDING_CHANGE_BLOCKED_ACTIONS = frozenset({
    'schedule_assign', 'start_test', 'outsource_result',
    'submit_test', 'issue_report',
})


def _pending_change_error(order, action):
    if (
        order.workflow_version == LabOrder.WorkflowVersion.LAB_DIRECT
        and action in PENDING_CHANGE_BLOCKED_ACTIONS
        and order.change_requests.exclude(change_status=ChangeRequest.Status.APPLIED).exists()
    ):
        return JsonResponse(
            {'ok': False, 'error': '订单存在待处理更改单，请先由实验室处理变更并重新排期。'},
            status=400, json_dumps_params={'ensure_ascii': False},
        )
    return None


@csrf_exempt
@transaction.atomic
def lims_action(request):
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    auth_error = _require_auth(request)
    if auth_error:
        return auth_error

    payload, parse_error = _json_payload(request)
    if parse_error:
        return parse_error
    if _contains_corrupted_text(payload):
        return _corrupted_text_response()

    expected_update_time = payload.get('expected_update_time')
    order_no = payload.get('order_no')
    if expected_update_time and order_no:
        order = LabOrder.objects.filter(order_no=order_no).only('update_time').first()
        if order:
            try:
                expected = datetime.fromisoformat(str(expected_update_time).replace('Z', '+00:00'))
                if timezone.is_naive(expected):
                    expected = timezone.make_aware(expected)
                if order.update_time and abs((order.update_time - expected).total_seconds()) > 0.001:
                    return JsonResponse({'ok': False, 'code': 'STALE_ORDER', 'error': '订单已被其他人更新，请刷新后再操作。'}, status=409, json_dumps_params={'ensure_ascii': False})
            except (TypeError, ValueError):
                return JsonResponse({'ok': False, 'code': 'INVALID_VERSION', 'error': '订单版本信息无效，请刷新后再操作。'}, status=400, json_dumps_params={'ensure_ascii': False})

    action = (payload.get('action') or '').strip()
    handlers = {
        'review_pass': _action_review_pass,
        'route_assignment': _action_route_assignment,
        'review_reject': _action_review_reject,
        'order_update': _action_order_update,
        'contract_supplement': _action_contract_supplement,
        'order_dates_update': _action_order_dates_update,
        'order_cancel': _action_order_cancel,
        'sales_confirm': _action_sales_confirm,
        'create_change': _action_create_change,
        'sample_arrival': _action_sample_arrival,
        'schedule_assign': _action_schedule_assign,
        'process_change': _action_process_change,
        'start_test': _action_start_test,
        'end_test': _action_end_test,
        'outsource_result': _action_outsource_result,
        'outsource_update': _action_outsource_update,
        'submit_test': _action_submit_test,
        'sample_outbound': _action_sample_outbound,
        'issue_report': _action_issue_report,
        'report_sales_pass': _action_report_sales_pass,
        'report_sales_reject': _action_report_sales_reject,
        'report_gm_pass': _action_report_gm_pass,
        'report_gm_reject': _action_report_gm_reject,
        'preinvoice_create': _action_preinvoice_create,
        'payment_create': _action_payment_create,
        'invoice_create': _action_invoice_create,
        'invoice_pay': _action_invoice_pay,
        'invoice_void': _action_invoice_void,
        'standard_create': _action_standard_create,
    }
    handler = handlers.get(action)
    if not handler:
        return JsonResponse({'ok': False, 'error': '未知流程动作'}, status=400, json_dumps_params={'ensure_ascii': False})
    if action in PENDING_CHANGE_BLOCKED_ACTIONS:
        order, error = _get_order(payload)
        if error:
            return error
        change_error = _pending_change_error(order, action)
        if change_error:
            return change_error
    response = handler(request, payload)
    if response.status_code < 400 and order_no:
        order = LabOrder.objects.filter(order_no=order_no).only('id').first()
        event = WorkflowEvent.objects.filter(order=order, actor=request.user).order_by('-create_time', '-id').first() if order else None
        if event:
            changes = dict(event.change_data or {})
            changes.setdefault('_request', {
                'ip': request.META.get('REMOTE_ADDR', ''),
                'user_agent': request.META.get('HTTP_USER_AGENT', '')[:240],
            })
            event.change_data = changes
            event.save(update_fields=['change_data', 'update_time'])
    return response


def _action_review_pass(request, payload):
    role_error = _require_role(request.user, ROLE_CHAIRMAN, ROLE_GENERAL_MANAGER)
    if role_error:
        return role_error
    order, error = _get_order(payload)
    if error:
        return error
    order = LabOrder.objects.select_for_update().get(pk=order.pk)
    if order.order_status != LabOrder.Status.PENDING_REVIEW:
        return JsonResponse({'ok': False, 'error': '只有待评审订单可以评审通过'}, status=400, json_dumps_params={'ensure_ascii': False})
    roles = set(_roles(request.user))
    is_business = _is_chairman(request.user)
    is_tech = not is_business and ROLE_GENERAL_MANAGER in roles
    field = 'biz_review_user' if is_business else 'tech_review_user'
    if _current_reviews(order).filter(review_result=True, **{field + '__isnull': False}).exists():
        return _status_response('当前岗位已评审通过，等待另一岗位评审', order)
    BusinessReview.objects.create(
        order=order,
        biz_review_user=request.user if is_business else None,
        tech_review_user=request.user if is_tech else None,
        biz_quote_detail=payload.get('biz_quote_detail') or '商务技术联合评审通过。',
        tech_feasible=True,
        review_result=True,
        review_time=timezone.now(),
    )
    has_business_pass = _current_reviews(order).filter(review_result=True, biz_review_user__isnull=False).exists()
    has_tech_pass = _current_reviews(order).filter(review_result=True, tech_review_user__isnull=False).exists()
    if has_business_pass and has_tech_pass:
        if order.workflow_version == LabOrder.WorkflowVersion.LAB_DIRECT:
            # 评审与路径分配是两个动作。技术评审先完成时，不能因
            # 请求中携带了路径参数就提前创建排期；商务评审后完成时，
            # 则由技术评审人员单独点击“路径与主责分配”。
            if is_tech and payload.get('execution_routes'):
                routing_error = _configure_v2_routes(order, request.user, payload)
                if routing_error:
                    return JsonResponse({'ok': False, 'error': routing_error}, status=400, json_dumps_params={'ensure_ascii': False})
                order.mark_status(LabOrder.Status.SCHEDULING, request.user, '商务与技术双评审通过，已完成路径与主责分配')
                return _status_response('双评审已通过，路径与主责分配完成，订单进入实施准备', order)
            _event(order, request.user, '商务与技术双评审均已通过，等待路径与主责分配', event_type=WorkflowEvent.EventType.REVIEW)
            return _status_response('双评审已通过，请由技术评审人员进行路径与主责分配', order)
        order.mark_status(LabOrder.Status.SCHEDULING, request.user, '商务与技术评审均已通过，进入质量部排期')
        return _status_response('商务与技术均已评审通过，订单已进入质量部排期', order)
    waiting_for = '技术评审' if has_business_pass else '商务评审'
    _event(order, request.user, f'当前评审通过，等待{waiting_for}完成后进入排期', event_type=WorkflowEvent.EventType.REVIEW)
    return _status_response(f'当前评审已通过，订单仍在待评审，等待{waiting_for}', order)


def _action_route_assignment(request, payload):
    """Create V2 execution routes only after both parallel reviews pass."""
    role_error = _require_role(request.user, ROLE_GENERAL_MANAGER)
    if role_error:
        return role_error
    order, error = _get_order(payload)
    if error:
        return error
    order = LabOrder.objects.select_for_update().get(pk=order.pk)
    if order.workflow_version != LabOrder.WorkflowVersion.LAB_DIRECT:
        return JsonResponse({'ok': False, 'error': '当前流程不使用路径与主责分配'}, status=400, json_dumps_params={'ensure_ascii': False})
    if order.order_status != LabOrder.Status.PENDING_REVIEW:
        return JsonResponse({'ok': False, 'error': '当前订单不在路径与主责分配阶段'}, status=400, json_dumps_params={'ensure_ascii': False})
    has_business_pass, has_tech_pass = _current_review_flags(order)
    if not has_business_pass:
        return JsonResponse({'ok': False, 'code': 'BUSINESS_REVIEW_REQUIRED', 'error': '商务评审未完成，无法进行路径与主责分配'}, status=400, json_dumps_params={'ensure_ascii': False})
    if not has_tech_pass:
        return JsonResponse({'ok': False, 'error': '请先完成技术评审'}, status=400, json_dumps_params={'ensure_ascii': False})
    routing_error = _configure_v2_routes(order, request.user, payload)
    if routing_error:
        return JsonResponse({'ok': False, 'error': routing_error}, status=400, json_dumps_params={'ensure_ascii': False})
    order.mark_status(LabOrder.Status.SCHEDULING, request.user, '商务与技术双评审通过，已完成路径与主责分配')
    return _status_response('路径与主责分配完成，订单进入实施准备', order)


def _action_review_reject(request, payload):
    role_error = _require_role(request.user, ROLE_CHAIRMAN, ROLE_GENERAL_MANAGER)
    if role_error:
        return role_error
    order, error = _get_order(payload)
    if error:
        return error
    order = LabOrder.objects.select_for_update().get(pk=order.pk)
    if order.order_status != LabOrder.Status.PENDING_REVIEW:
        return JsonResponse({'ok': False, 'error': '只有待评审订单可以驳回'}, status=400, json_dumps_params={'ensure_ascii': False})
    reason = payload.get('reject_reason') or '评审不通过，退回销售补充信息。'
    BusinessReview.objects.create(
        order=order,
        biz_review_user=request.user if _is_chairman(request.user) else None,
        tech_review_user=request.user if not _is_chairman(request.user) and ROLE_GENERAL_MANAGER in _roles(request.user) else None,
        biz_quote_detail=payload.get('biz_quote_detail') or '',
        tech_feasible=bool(payload.get('tech_feasible', False)),
        review_result=False,
        reject_reason=reason,
        review_time=timezone.now(),
    )
    if order.workflow_version == LabOrder.WorkflowVersion.LAB_DIRECT:
        order.schedules.filter(samples__isnull=True, experiments__isnull=True).delete()
        order.lead_lab_manager = None
        order.save(update_fields=['lead_lab_manager', 'update_time'])
    order.mark_status(LabOrder.Status.REVIEW_REJECTED, request.user, f'商务技术评审驳回：{reason}')
    return _status_response('评审已驳回，订单回到销售', order)


def _action_order_update(request, payload):
    role_error = _require_role(request.user, ROLE_SALES, ROLE_BUSINESS_DEPT)
    if role_error:
        return role_error
    order, error = _get_order(payload)
    if error:
        return error
    if not _is_chairman(request.user) and order.sale_user_id != request.user.id:
        return JsonResponse({'ok': False, 'error': '销售只能修改自己的订单'}, status=403, json_dumps_params={'ensure_ascii': False})
    order = LabOrder.objects.select_for_update().get(pk=order.pk)
    if order.order_status not in [LabOrder.Status.PENDING_REVIEW, LabOrder.Status.REVIEW_REJECTED]:
        return JsonResponse({'ok': False, 'error': '当前订单状态不可修改'}, status=400, json_dumps_params={'ensure_ascii': False})
    order.customer_name = payload.get('customer_name') or order.customer_name
    order.customer_contact = payload.get('contact_name') or order.customer_contact
    order.customer_phone = payload.get('phone') or order.customer_phone
    order.project_name = payload.get('project_name') or order.project_name
    order.test_demand = payload.get('test_demand') or payload.get('test_requirements') or order.test_demand
    if payload.get('test_method') is not None:
        order.test_method = str(payload.get('test_method')).strip()
    if payload.get('test_standard') is not None:
        order.test_standard = str(payload.get('test_standard')).strip()
    if payload.get('quoted_amount') not in [None, '']:
        order.total_quote = Decimal(str(payload.get('quoted_amount')))
    order.expect_sample_arrive = _parse_datetime(payload.get('expected_sample_arrival')) or order.expect_sample_arrive
    order.expect_delivery_time = _parse_datetime(payload.get('expected_delivery_date')) or order.expect_delivery_time
    order.review_reset_at = timezone.now()
    if order.workflow_version == LabOrder.WorkflowVersion.LAB_DIRECT:
        order.lead_lab_manager = None
        order.schedules.filter(samples__isnull=True, experiments__isnull=True).delete()
    order.order_status = LabOrder.Status.PENDING_REVIEW
    order.update_by = request.user.username
    order.save()
    _event(order, request.user, '销售修改订单后重新提交商务技术评审')
    return _status_response('订单已修改并重新提交评审', order)


def _sales_metadata_order(request, payload):
    """Load an active order that the current sales user may maintain."""
    role_error = _require_role(request.user, ROLE_SALES, ROLE_BUSINESS_DEPT)
    if role_error:
        return None, role_error
    order, error = _get_order(payload)
    if error:
        return None, error
    if not _is_chairman(request.user) and order.sale_user_id != request.user.id:
        return None, JsonResponse(
            {'ok': False, 'error': '销售只能维护自己的订单'},
            status=403,
            json_dumps_params={'ensure_ascii': False},
        )
    order = LabOrder.objects.select_for_update().get(pk=order.pk)
    if order.order_status in [LabOrder.Status.INVOICED_CLOSED, LabOrder.Status.CANCELLED]:
        return None, JsonResponse(
            {'ok': False, 'error': '已办结或已退单的订单不能修改订单资料'},
            status=400,
            json_dumps_params={'ensure_ascii': False},
        )
    return order, None


def _action_contract_supplement(request, payload):
    order, error = _sales_metadata_order(request, payload)
    if error:
        return error
    contract_no = str(payload.get('contract_no') or '').strip()
    if not contract_no:
        return JsonResponse(
            {'ok': False, 'error': '合同编号不能为空'},
            status=400,
            json_dumps_params={'ensure_ascii': False},
        )
    if order.contract_no:
        return JsonResponse(
            {'ok': False, 'error': '合同编号已填写，如需修改请提交更改单'},
            status=400,
            json_dumps_params={'ensure_ascii': False},
        )
    order.contract_no = contract_no
    order.update_by = request.user.username
    order.save(update_fields=['contract_no', 'update_by', 'update_time'])
    _event(
        order,
        request.user,
        '销售补充合同编号，合同编号已锁定；如需修改请提交更改单',
        event_type=WorkflowEvent.EventType.CHANGE,
        action_code='contract_supplement',
        changes={'contract_no': _audit_change('合同编号', '', contract_no)},
    )
    return _status_response('合同编号已补充并锁定', order)


def _action_order_dates_update(request, payload):
    order, error = _sales_metadata_order(request, payload)
    if error:
        return error
    if 'expected_sample_arrival' not in payload and 'expected_delivery_date' not in payload:
        return JsonResponse(
            {'ok': False, 'error': '请至少修改一个预计日期'},
            status=400,
            json_dumps_params={'ensure_ascii': False},
        )

    sample_arrival = order.expect_sample_arrive
    delivery_time = order.expect_delivery_time
    changes = {}
    if 'expected_sample_arrival' in payload:
        raw_sample_arrival = str(payload.get('expected_sample_arrival') or '').strip()
        if not raw_sample_arrival:
            return JsonResponse(
                {'ok': False, 'error': '预计样品到达时间不能为空'},
                status=400,
                json_dumps_params={'ensure_ascii': False},
            )
        parsed_sample_arrival = _parse_datetime(raw_sample_arrival)
        if not parsed_sample_arrival:
            return JsonResponse(
                {'ok': False, 'error': '预计样品到达时间格式无效'},
                status=400,
                json_dumps_params={'ensure_ascii': False},
            )
        sample_arrival = parsed_sample_arrival

    if 'expected_delivery_date' in payload:
        raw_delivery = str(payload.get('expected_delivery_date') or '').strip()
        if raw_delivery:
            delivery_time = _parse_datetime(raw_delivery)
            if not delivery_time:
                return JsonResponse(
                    {'ok': False, 'error': '预计交付时间格式无效'},
                    status=400,
                    json_dumps_params={'ensure_ascii': False},
                )
        else:
            delivery_time = None

    if sample_arrival and delivery_time and delivery_time < sample_arrival:
        return JsonResponse(
            {'ok': False, 'error': '预计交付时间不能早于预计样品到达时间'},
            status=400,
            json_dumps_params={'ensure_ascii': False},
        )

    if 'expected_sample_arrival' in payload:
        changes['expected_sample_arrival'] = _audit_change(
            '预计样品到达时间', order.expect_sample_arrive, sample_arrival,
        )
    if 'expected_delivery_date' in payload:
        changes['expected_delivery_date'] = _audit_change(
            '预计交付时间', order.expect_delivery_time, delivery_time,
        )
    if not any(item['before'] != item['after'] for item in changes.values()):
        return _status_response('预计日期未发生变化', order)

    order.expect_sample_arrive = sample_arrival
    order.expect_delivery_time = delivery_time
    order.update_by = request.user.username
    order.save(update_fields=['expect_sample_arrive', 'expect_delivery_time', 'update_by', 'update_time'])
    _event(
        order,
        request.user,
        '销售更新预计样品到达时间/预计交付时间，不触发重新评审',
        event_type=WorkflowEvent.EventType.CHANGE,
        action_code='order_dates_update',
        changes=changes,
    )
    return _status_response('预计日期已更新，订单流程保持不变', order)


def _action_order_cancel(request, payload):
    role_error = _require_role(request.user, ROLE_SALES, ROLE_BUSINESS_DEPT)
    if role_error:
        return role_error
    order, error = _get_order(payload)
    if error:
        return error
    if not _is_chairman(request.user) and order.sale_user_id != request.user.id:
        return JsonResponse({'ok': False, 'error': '销售只能退自己的订单'}, status=403, json_dumps_params={'ensure_ascii': False})
    if order.order_status not in [LabOrder.Status.PENDING_REVIEW, LabOrder.Status.REVIEW_REJECTED]:
        return JsonResponse({'ok': False, 'error': '当前订单状态不可退单'}, status=400, json_dumps_params={'ensure_ascii': False})
    order.mark_status(LabOrder.Status.CANCELLED, request.user, payload.get('reason') or '销售退单，流程终止')
    return _status_response('订单已退单', order)


def _action_sales_confirm(request, payload):
    # Retired action: stale clients must refresh instead of recording a fake confirmation.
    return JsonResponse(
        {'ok': False, 'error': '销售确认环节已取消，排期后按样品和设备状态继续，请刷新页面。'},
        status=410, json_dumps_params={'ensure_ascii': False},
    )


def _action_create_change(request, payload):
    role_error = _require_role(request.user, ROLE_SALES, ROLE_BUSINESS_DEPT, ROLE_QUALITY, ROLE_LAB_MANAGER, ROLE_LAB_OPERATOR)
    if role_error:
        return role_error
    order, error = _get_order(payload)
    if error:
        return error
    roles = set(_roles(request.user))
    if (
        order.workflow_version == LabOrder.WorkflowVersion.LAB_DIRECT
        and ROLE_QUALITY in roles
        and not ({ROLE_SALES, ROLE_BUSINESS_DEPT, ROLE_LAB_MANAGER, ROLE_LAB_OPERATOR} & roles)
        and not _is_chairman(request.user)
    ):
        return JsonResponse({'ok': False, 'error': 'V2 订单已取消质量部操作权限'}, status=403, json_dumps_params={'ensure_ascii': False})
    if ROLE_BUSINESS_DEPT in roles and not _is_chairman(request.user) and order.sale_user_id != request.user.id:
        return JsonResponse({'ok': False, 'error': '只能变更自己下单的试验需求'}, status=403)
    scene = int(payload.get('change_scene') or ChangeRequest.Scene.BEFORE_SAMPLE)
    if order.workflow_version == LabOrder.WorkflowVersion.LAB_DIRECT:
        if ROLE_SALES in roles or ROLE_BUSINESS_DEPT in roles or _is_chairman(request.user):
            target_schedules = list(order.schedules.all())
        else:
            assigned_schedule = _schedule_for_actor(order, payload, request.user)
            target_schedules = [assigned_schedule] if assigned_schedule else []
    else:
        target_schedules = [order.schedules.first()] if order.schedules.exists() else []
    if not target_schedules:
        return JsonResponse({'ok': False, 'error': '没有可回流的排期任务'}, status=400, json_dumps_params={'ensure_ascii': False})

    change_content = payload.get('change_content') or '订单需求发生变更，回流负责人重新调整排期。'
    raw_new_quoted_amount = payload.get('new_quoted_amount')
    new_quoted_amount = None
    if raw_new_quoted_amount not in [None, '']:
        if not _can_view_order_amounts(request.user):
            return JsonResponse(
                {'ok': False, 'error': '当前岗位无权修改订单报价金额'},
                status=403,
                json_dumps_params={'ensure_ascii': False},
            )
        try:
            new_quoted_amount = Decimal(str(raw_new_quoted_amount)).quantize(Decimal('0.01'))
        except (InvalidOperation, TypeError, ValueError):
            return JsonResponse(
                {'ok': False, 'error': '变更后报价金额格式错误'},
                status=400,
                json_dumps_params={'ensure_ascii': False},
            )
        if not new_quoted_amount.is_finite() or new_quoted_amount <= 0:
            return JsonResponse(
                {'ok': False, 'error': '变更后报价金额必须大于 0'},
                status=400,
                json_dumps_params={'ensure_ascii': False},
            )
        if new_quoted_amount > Decimal('9999999999.99'):
            return JsonResponse(
                {'ok': False, 'error': '变更后报价金额不能超过 9999999999.99 元'},
                status=400,
                json_dumps_params={'ensure_ascii': False},
            )
        invoiced_total, _ = _invoice_amounts(order)
        paid_total = order.payments.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
        minimum_quote = max(invoiced_total, paid_total)
        if new_quoted_amount < minimum_quote:
            return JsonResponse(
                {
                    'ok': False,
                    'error': f'变更后报价不能低于已开票或已回款金额 {minimum_quote:.2f} 元',
                },
                status=400,
                json_dumps_params={'ensure_ascii': False},
            )
    if new_quoted_amount is not None and new_quoted_amount != order.total_quote:
        old_quoted_amount = order.total_quote
        order.total_quote = new_quoted_amount
        order.update_by = request.user.username
        order.save(update_fields=['total_quote', 'update_by', 'update_time'])
        _event(
            order,
            request.user,
            '更改单时更新订单报价金额',
            event_type=WorkflowEvent.EventType.CHANGE,
            action_code='change_quote_update',
            changes={
                'total_quote': _audit_change('订单报价金额', old_quoted_amount, new_quoted_amount),
            },
        )
    contract_files = request.FILES.getlist('contract_files')
    file_error = _validate_order_documents(contract_files, '合同', 1)
    if file_error:
        return JsonResponse(
            {'ok': False, 'error': file_error},
            status=400,
            json_dumps_params={'ensure_ascii': False},
        )

    # The change request and contract replacement are one atomic operation.
    # A new contract is written first; only after that succeeds are the old
    # contract row and file removed.  We keep the audit event, not old files.
    if contract_files:
        uploaded_contract = contract_files[0]
        uploaded_contract.seek(0)
        contract_sha256 = hashlib.sha256(uploaded_contract.read()).hexdigest()
        uploaded_contract.seek(0)
        current_contracts = list(
            order.documents.filter(document_type=OrderDocument.DocumentType.CONTRACT)
        )
        old_contract_names = [document.original_name for document in current_contracts]
        new_contract = None
        try:
            new_contract = OrderDocument.objects.create(
                order=order,
                document_type=OrderDocument.DocumentType.CONTRACT,
                file=uploaded_contract,
                original_name=uploaded_contract.name,
                file_size=uploaded_contract.size,
                sha256=contract_sha256,
                uploaded_by=request.user,
            )
            for old_contract in current_contracts:
                old_contract.file.delete(save=False)
                old_contract.delete()
        except OSError:
            if new_contract and new_contract.file.name:
                try:
                    new_contract.file.delete(save=False)
                except OSError:
                    pass
            transaction.set_rollback(True)
            return JsonResponse(
                {
                    'ok': False,
                    'code': 'CONTRACT_STORAGE_UNAVAILABLE',
                    'error': '合同文件暂时无法保存，更改单未提交，请稍后重试或联系管理员。',
                },
                status=503,
                json_dumps_params={'ensure_ascii': False},
            )
        _event(
            order,
            request.user,
            '更改单时上传/更新合同，仅保留当前合同文件',
            event_type=WorkflowEvent.EventType.CHANGE,
            action_code='change_contract_update',
            changes={
                'contract_file': _audit_change(
                    '合同文件',
                    '、'.join(old_contract_names) or '未上传',
                    uploaded_contract.name,
                ),
            },
        )
    for schedule in target_schedules:
        schedule.schedule_status = SchedulePlan.Status.CHANGE_PENDING
        schedule.scheduled_at = None
        schedule.save(update_fields=['schedule_status', 'scheduled_at', 'update_time'])
        ChangeRequest.objects.create(
            order=order,
            schedule=schedule,
            change_scene=scene,
            old_test_demand=order.test_demand,
            new_test_demand=payload.get('new_test_demand') or order.test_demand,
            change_content=change_content,
            change_user=request.user,
            change_time=timezone.now(),
            change_status=ChangeRequest.Status.PENDING,
        )
        if _is_lab_manager(request.user) or _is_lab_operator(request.user):
            _event(
                order,
                request.user,
                '实验室人员发起试验变更',
                event_type=WorkflowEvent.EventType.CHANGE,
                action_code='lab_change_create',
                changes={
                    'test_demand': _audit_change('试验需求', order.test_demand, payload.get('new_test_demand') or order.test_demand),
                    'change_content': _audit_change('变更说明', '', change_content),
                },
                schedule=schedule,
            )
    order.mark_status(LabOrder.Status.SCHEDULING, request.user, f'创建变更单：{change_content}')
    return _status_response('变更单已创建，回流排期负责人', order)


SAMPLE_PHOTO_EXTENSIONS = {'.jpg', '.jpeg', '.png'}
SAMPLE_PHOTO_MAX_SIZE = 10 * 1024 * 1024
SAMPLE_PHOTO_TOTAL_MAX_SIZE = 30 * 1024 * 1024


def _update_sample_arrival(request, payload, order, schedule):
    before_arrived = schedule.sample_arrived
    arrived = _truthy(payload.get('sample_arrived'))
    photos = request.FILES.getlist('sample_photos')
    existing_photo_count = schedule.sample_photos.count()

    if arrived and not photos and not existing_photo_count:
        return JsonResponse(
            {'ok': False, 'error': '选择“样品已到”时必须上传至少一张样品照片'},
            status=400,
            json_dumps_params={'ensure_ascii': False},
        ), None
    if not arrived and schedule.experiments.exists():
        return JsonResponse(
            {'ok': False, 'error': '当前任务已经产生试验记录，不能改为“样品未到”'},
            status=400,
            json_dumps_params={'ensure_ascii': False},
        ), None
    if sum(photo.size for photo in photos) > SAMPLE_PHOTO_TOTAL_MAX_SIZE:
        return JsonResponse(
            {'ok': False, 'error': '本次上传的样品照片合计不能超过 30MB'},
            status=400,
            json_dumps_params={'ensure_ascii': False},
        ), None
    for photo in photos:
        if Path(photo.name).suffix.lower() not in SAMPLE_PHOTO_EXTENSIONS:
            return JsonResponse(
                {'ok': False, 'error': f'{photo.name} 格式不支持，仅允许 JPG、PNG'},
                status=400,
                json_dumps_params={'ensure_ascii': False},
            ), None
        if photo.content_type not in {'image/jpeg', 'image/png'}:
            return JsonResponse(
                {'ok': False, 'error': f'{photo.name} 不是有效的 JPG 或 PNG 图片类型'},
                status=400,
                json_dumps_params={'ensure_ascii': False},
            ), None
        if photo.size > SAMPLE_PHOTO_MAX_SIZE:
            return JsonResponse(
                {'ok': False, 'error': f'{photo.name} 超过 10MB'},
                status=400,
                json_dumps_params={'ensure_ascii': False},
            ), None

    schedule.sample_arrived = arrived
    schedule.sample_arrived_at = schedule.sample_arrived_at or timezone.now() if arrived else None
    schedule.sample_confirmed_by = request.user
    schedule.save(update_fields=['sample_arrived', 'sample_arrived_at', 'sample_confirmed_by', 'update_time'])
    created_photo_names = []
    try:
        for photo in photos:
            sample_photo = SamplePhoto.objects.create(
                order=order,
                schedule=schedule,
                file=photo,
                original_name=photo.name,
                file_size=photo.size,
                uploaded_by=request.user,
            )
            created_photo_names.append(sample_photo.file.name)
    except OSError:
        for file_name in created_photo_names:
            try:
                default_storage.delete(file_name)
            except OSError:
                pass
        return JsonResponse(
            {
                'ok': False,
                'code': 'SAMPLE_PHOTO_STORAGE_UNAVAILABLE',
                'error': '样品照片暂时无法保存，入库未完成，请稍后重试或联系管理员。',
            },
            status=503,
            json_dumps_params={'ensure_ascii': False},
        ), None
    if arrived:
        sample, _ = Sample.objects.get_or_create(
            order=order,
            schedule=schedule,
            defaults={
                'sample_no': _next_sample_no(order),
                'sample_name': f'{order.project_name} 样品',
                'sample_spec': '客户送检样品',
                'sample_count': 1,
                'storage_condition': '按试验要求存放',
                'actual_arrive_time': schedule.sample_arrived_at,
                'sample_status': Sample.Status.REGISTERED,
                'quality_user': request.user,
            },
        )
        changed_fields = []
        if not sample.actual_arrive_time:
            sample.actual_arrive_time = schedule.sample_arrived_at
            changed_fields.append('actual_arrive_time')
        if not sample.quality_user_id:
            sample.quality_user = request.user
            changed_fields.append('quality_user')
        if changed_fields:
            sample.save(update_fields=[*changed_fields, 'update_time'])
    return None, {
        'sample_arrived': _audit_change('到样状态', '样品已到' if before_arrived else '样品未到', '样品已到' if arrived else '样品未到'),
        'sample_photos': _audit_change('新增样品照片', 0, len(photos)),
    }


def _action_sample_arrival(request, payload):
    role_error = _require_role(request.user, ROLE_LAB_MANAGER, ROLE_LAB_OPERATOR)
    if role_error:
        return role_error
    order, error = _get_order(payload)
    if error:
        return error
    if order.workflow_version != LabOrder.WorkflowVersion.LAB_DIRECT:
        return JsonResponse(
            {'ok': False, 'error': '仅实验室直达流程支持实验室样品入库'},
            status=400,
            json_dumps_params={'ensure_ascii': False},
        )
    if order.order_status not in [LabOrder.Status.SCHEDULING, LabOrder.Status.TESTING]:
        return JsonResponse(
            {'ok': False, 'error': '当前订单状态不能办理样品入库'},
            status=400,
            json_dumps_params={'ensure_ascii': False},
        )
    schedule = _schedule_for_actor(order, payload, request.user)
    if not schedule:
        return JsonResponse(
            {'ok': False, 'error': '没有分配给当前实验室账号的执行路径'},
            status=403,
            json_dumps_params={'ensure_ascii': False},
        )

    payload['sample_arrived'] = True
    sample_error, sample_changes = _update_sample_arrival(request, payload, order, schedule)
    if sample_error:
        transaction.set_rollback(True)
        return sample_error
    _event(
        order,
        request.user,
        f'{_display_test_type(schedule.test_type)}确认样品入库',
        action_code='lab_sample_arrival',
        changes=sample_changes,
        schedule=schedule,
    )
    return _status_response('样品入库完成', order)


def _action_schedule_assign(request, payload):
    order, error = _get_order(payload)
    if error:
        return error
    if order.workflow_version == LabOrder.WorkflowVersion.LAB_DIRECT:
        role_error = _require_role(request.user, ROLE_LAB_MANAGER, ROLE_LAB_OPERATOR, ROLE_BUSINESS_DEPT)
    else:
        role_error = _require_role(request.user, ROLE_QUALITY)
    if role_error:
        return role_error
    if order.order_status not in [LabOrder.Status.SCHEDULING, LabOrder.Status.TESTING]:
        return JsonResponse({'ok': False, 'error': '当前订单不可排期'}, status=400, json_dumps_params={'ensure_ascii': False})
    if order.workflow_version == LabOrder.WorkflowVersion.LAB_DIRECT:
        if ROLE_BUSINESS_DEPT in _roles(request.user):
            schedule = order.schedules.filter(pk=payload.get('schedule_id')).first()
            # Scheduling must not mutate sample arrival or upload photos.
            payload.pop('sample_arrived', None)
        else:
            schedule = _schedule_for_actor(order, payload, request.user)
        if not schedule:
            return JsonResponse({'ok': False, 'error': '没有分配给当前负责人的任务'}, status=403, json_dumps_params={'ensure_ascii': False})
        if schedule.schedule_status in [SchedulePlan.Status.ENDED, SchedulePlan.Status.FINISHED]:
            return JsonResponse(
                {'ok': False, 'error': '实验已结束，不能重新排期或更换设备'},
                status=400,
                json_dumps_params={'ensure_ascii': False},
            )
        before_start = schedule.plan_start_time
        before_end = schedule.plan_end_time
        before_device = schedule.device.device_name if schedule.device else ''
        before_device_id = schedule.device_id
        start_time, end_time, range_error = _parse_plan_range(
            payload.get('plan_start_time'), payload.get('plan_end_time')
        )
        if range_error:
            return JsonResponse({'ok': False, 'error': range_error}, status=400, json_dumps_params={'ensure_ascii': False})
        device_error = _assign_schedule_device(schedule, payload, start_time, end_time)
        if device_error:
            return JsonResponse({'ok': False, 'error': device_error}, status=400, json_dumps_params={'ensure_ascii': False})
        schedule.plan_start_time = start_time
        schedule.plan_end_time = end_time
        if schedule.test_type == SchedulePlan.TestType.OUTSOURCE:
            schedule.outsource_factory = payload.get('outsource_factory') or schedule.outsource_factory
            schedule.outsource_price = Decimal(str(payload.get('outsource_price') or schedule.outsource_price or '0'))
            schedule.outsource_cycle = int(payload.get('outsource_cycle') or schedule.outsource_cycle or 0) or None
            if not schedule.outsource_factory:
                return JsonResponse({'ok': False, 'error': '委外任务必须填写委外厂家'}, status=400, json_dumps_params={'ensure_ascii': False})
        schedule.quality_user = request.user
        schedule.scheduled_at = timezone.now()
        schedule.scheduled_by = request.user
        schedule.remark = payload.get('remark') or schedule.remark or order.test_demand
        schedule.save()
        sample_error, sample_changes = (None, {}) if ROLE_BUSINESS_DEPT in _roles(request.user) else _update_sample_arrival(request, payload, order, schedule)
        if sample_error:
            transaction.set_rollback(True)
            return sample_error
        _event(
            order,
            request.user,
            f'{_display_test_type(schedule.test_type)}完成任务排期与排台',
            action_code='lab_schedule_assign',
            changes={
                'plan_start_time': _audit_change('计划开始', before_start, schedule.plan_start_time),
                'plan_end_time': _audit_change('计划结束', before_end, schedule.plan_end_time),
                'device': _audit_change('试验设备', before_device, schedule.device.device_name if schedule.device else ''),
                'outsource_factory': _audit_change('委外厂家', '', schedule.outsource_factory),
                **sample_changes,
            },
            schedule=schedule,
        )
        return _status_response('当前实验室任务排期已更新', order)

    test_type = int(payload.get('test_type') or SchedulePlan.TestType.LAB)
    if test_type == 2:
        test_type = SchedulePlan.TestType.LAB
    manager = _first_user_in_group(ROLE_LAB_MANAGER)
    SchedulePlan.objects.create(
        order=order,
        test_type=test_type,
        lab_manager=manager,
        outsource_factory=payload.get('outsource_factory') or '',
        outsource_price=Decimal(str(payload.get('outsource_price') or '0')),
        outsource_cycle=int(payload.get('outsource_cycle') or 0) or None,
        plan_start_time=_parse_datetime(payload.get('plan_start_time')) or timezone.now(),
        plan_end_time=_parse_datetime(payload.get('plan_end_time')) or (timezone.now() + timezone.timedelta(days=7)),
        schedule_status=SchedulePlan.Status.NEW,
        quality_user=request.user,
        remark=payload.get('remark') or '质量部排期分配',
    )
    order.order_status = LabOrder.Status.SCHEDULING
    order.execution_mode = test_type if test_type in [1, 2, 3] else order.execution_mode
    order.update_by = request.user.username
    order.save()
    _event(order, request.user, '质量部完成试验排期分配，生成项目周期表')
    return _status_response('排期已创建', order)


def _action_process_change(request, payload):
    order, error = _get_order(payload)
    if error:
        return error
    if order.workflow_version == LabOrder.WorkflowVersion.LAB_DIRECT:
        role_error = _require_role(request.user, ROLE_LAB_MANAGER, ROLE_LAB_OPERATOR)
    else:
        role_error = _require_role(request.user, ROLE_QUALITY)
    if role_error:
        return role_error
    pending_changes = order.change_requests.exclude(change_status=ChangeRequest.Status.APPLIED)
    if payload.get('schedule_id'):
        pending_changes = pending_changes.filter(schedule_id=payload.get('schedule_id'))
    if order.workflow_version == LabOrder.WorkflowVersion.LAB_DIRECT and not _is_chairman(request.user):
        if _is_lab_operator(request.user):
            lab_type = _user_lab_type(request.user)
            pending_changes = pending_changes.filter(schedule__in=order.schedules.filter(_lab_schedule_query(lab_type)))
        else:
            pending_changes = pending_changes.filter(schedule__lab_manager=request.user)
    change = pending_changes.first()
    if not change:
        return JsonResponse({'ok': False, 'error': '没有待处理变更单'}, status=400, json_dumps_params={'ensure_ascii': False})
    before_demand = order.test_demand
    before_start = change.schedule.plan_start_time if change.schedule else None
    before_end = change.schedule.plan_end_time if change.schedule else None
    before_device = change.schedule.device.device_name if change.schedule and change.schedule.device else ''
    if change.schedule:
        start_time, end_time, range_error = _parse_plan_range(
            payload.get('plan_start_time'), payload.get('plan_end_time')
        )
        if range_error:
            return JsonResponse({'ok': False, 'error': range_error}, status=400, json_dumps_params={'ensure_ascii': False})
        device_error = _assign_schedule_device(change.schedule, payload, start_time, end_time)
        if device_error:
            return JsonResponse({'ok': False, 'error': device_error}, status=400, json_dumps_params={'ensure_ascii': False})
        change.schedule.plan_start_time = start_time
        change.schedule.plan_end_time = end_time
        change.schedule.schedule_status = SchedulePlan.Status.NEW
        change.schedule.scheduled_at = timezone.now()
        change.schedule.scheduled_by = request.user
        change.schedule.save()
        sample_error, sample_changes = _update_sample_arrival(request, payload, order, change.schedule)
        if sample_error:
            transaction.set_rollback(True)
            return sample_error
    change.change_status = ChangeRequest.Status.APPLIED
    change.save(update_fields=['change_status', 'update_time'])
    order.test_demand = change.new_test_demand
    order.save(update_fields=['test_demand', 'update_time'])
    if change.schedule:
        change.schedule.remark = change.new_test_demand
        change.schedule.save(update_fields=['remark', 'update_time'])
        change.schedule.experiments.filter(
            test_status__in=[Experiment.Status.WAITING, Experiment.Status.RUNNING],
        ).update(test_item_list=change.new_test_demand, update_time=timezone.now())
    _event(
        order,
        request.user,
        '实验室人员已处理变更单并更新项目周期表',
        event_type=WorkflowEvent.EventType.CHANGE,
        action_code='lab_change_process',
        changes={
            'test_demand': _audit_change('试验需求', before_demand, order.test_demand),
            'plan_start_time': _audit_change('计划开始', before_start, change.schedule.plan_start_time if change.schedule else None),
            'plan_end_time': _audit_change('计划结束', before_end, change.schedule.plan_end_time if change.schedule else None),
            'device': _audit_change('试验设备', before_device, change.schedule.device.device_name if change.schedule and change.schedule.device else ''),
            'change_status': _audit_change('变更状态', '待调整', '已闭环'),
            **(sample_changes or {}),
        },
        schedule=change.schedule,
    )
    return _status_response('变更已闭环', order)


def _action_start_test(request, payload):
    role_error = _require_role(request.user, ROLE_LAB_MANAGER, ROLE_LAB_OPERATOR)
    if role_error:
        return role_error
    order, error = _get_order(payload)
    if error:
        return error
    schedule = _schedule_for_actor(order, payload, request.user)
    if not schedule:
        return JsonResponse({'ok': False, 'error': '没有分配给当前实验室负责人的排期'}, status=403, json_dumps_params={'ensure_ascii': False})
    if schedule.schedule_status in [SchedulePlan.Status.ENDED, SchedulePlan.Status.FINISHED]:
        return JsonResponse({'ok': False, 'error': '该试验任务已经结束，不能重复开始'}, status=400, json_dumps_params={'ensure_ascii': False})
    if order.workflow_version == LabOrder.WorkflowVersion.LAB_DIRECT and not schedule.scheduled_at:
        return JsonResponse(
            {'ok': False, 'error': '请先由实验室完成排期/排台，再开始试验'},
            status=400,
            json_dumps_params={'ensure_ascii': False},
        )
    if order.workflow_version == LabOrder.WorkflowVersion.LAB_DIRECT:
        if not schedule.device:
            return JsonResponse({'ok': False, 'error': '请先完成设备排台'}, status=400, json_dumps_params={'ensure_ascii': False})
        if schedule.device.device_status != LabDevice.Status.NORMAL:
            return JsonResponse(
                {'ok': False, 'error': f'设备当前为“{schedule.device.get_device_status_display()}”，不能开始试验'},
                status=400,
                json_dumps_params={'ensure_ascii': False},
            )
    if not schedule.sample_arrived:
        return JsonResponse({'ok': False, 'error': '样品尚未到达，不能开始试验'}, status=400, json_dumps_params={'ensure_ascii': False})
    existing_experiment = order.experiments.filter(schedule=schedule).order_by('-create_time').first()
    if existing_experiment and existing_experiment.test_status in [Experiment.Status.ENDED, Experiment.Status.FINISHED]:
        return JsonResponse(
            {'ok': False, 'error': '该实验已结束，不能重复开始'},
            status=400,
            json_dumps_params={'ensure_ascii': False},
        )
    sample = order.samples.filter(schedule=schedule).first()
    if sample:
        sample.sample_status = Sample.Status.TESTING
        sample.save(update_fields=['sample_status', 'update_time'])
    schedule.schedule_status = SchedulePlan.Status.RUNNING
    schedule.save(update_fields=['schedule_status', 'update_time'])
    experiment, _ = Experiment.objects.get_or_create(
        order=order,
        schedule=schedule,
        sample=sample,
        defaults={
            'test_item_list': schedule.remark or payload.get('test_item_list') or order.test_demand,
            'test_standard': order.test_standard or '订单未指定',
            'test_start_time': timezone.now(),
            'test_operator': request.user,
            'test_status': Experiment.Status.RUNNING,
            'test_type': schedule.test_type,
        },
    )
    experiment.test_item_list = schedule.remark or payload.get('test_item_list') or order.test_demand
    experiment.test_standard = order.test_standard or '订单未指定'
    experiment.test_start_time = experiment.test_start_time or timezone.now()
    experiment.test_operator = request.user
    experiment.test_status = Experiment.Status.RUNNING
    experiment.test_type = schedule.test_type
    experiment.save()
    order.mark_status(LabOrder.Status.TESTING, request.user, '实验室开始试验')
    _event(
        order,
        request.user,
        '实验室人员开始试验',
        action_code='lab_test_start',
        changes={
            'test_item_list': _audit_change('试验项目', '', experiment.test_item_list),
            'test_standard': _audit_change('执行标准', '', experiment.test_standard),
            'test_status': _audit_change('试验状态', '待开展', experiment.get_test_status_display()),
            'test_operator': _audit_change('操作人员', '', _display_user(request.user)),
        },
        schedule=schedule,
    )
    return _status_response('试验已开始', order)


def _action_standard_create(request, payload):
    role_error = _require_role(request.user, ROLE_LAB_MANAGER, ROLE_LAB_OPERATOR, ROLE_QUALITY)
    if role_error:
        return role_error
    industry = (payload.get('industry') or '').strip()
    standard_code = (payload.get('standard_code') or '').strip()
    standard_name = (payload.get('standard_name') or '').strip()
    description = (payload.get('description') or '').strip()
    if not industry or not standard_code or not standard_name:
        return JsonResponse({'ok': False, 'error': '行业、标准编号、标准名称必填'}, status=400, json_dumps_params={'ensure_ascii': False})
    standard, created = TestStandard.objects.update_or_create(
        industry=industry,
        standard_code=standard_code,
        defaults={
            'standard_name': standard_name,
            'description': description,
            'is_active': True,
        },
    )
    return JsonResponse(
        {
            'ok': True,
            'message': '试验标准已添加' if created else '试验标准已更新',
            'standard': _standard_payload(standard),
        },
        json_dumps_params={'ensure_ascii': False},
    )


def _experiment_result_from_payload(payload):
    result_status = str(payload.get('result_status') or '').strip()
    if result_status not in Experiment.Result.values:
        return None
    return result_status


def _all_test_paths_finished(order):
    schedules = order.schedules.all()
    if not schedules.exists() or schedules.exclude(schedule_status=SchedulePlan.Status.FINISHED).exists():
        return False
    if order.experiments.exclude(test_status=Experiment.Status.FINISHED).exists():
        return False
    return not schedules.exclude(experiments__test_status=Experiment.Status.FINISHED).exists()


def _sync_order_test_completion(order, actor):
    # 报告已经进入审核流程后，实验完成同步不能把订单回退到“待出报告”。
    # 否则用户重复打开/点击出报告入口时，会产生 5 -> 8 的错误状态回退。
    if order.order_status == LabOrder.Status.REPORT_REVIEW:
        return True
    if _all_test_paths_finished(order):
        if order.order_status != LabOrder.Status.TEST_FINISHED:
            order.mark_status(
                LabOrder.Status.TEST_FINISHED,
                actor,
                '全部执行路径的实验结果均已提交，等待实验室员工上传报告',
            )
        return True

    schedules = order.schedules.all()
    all_paths_ended = (
        schedules.exists()
        and not schedules.exclude(
            schedule_status__in=[SchedulePlan.Status.ENDED, SchedulePlan.Status.FINISHED]
        ).exists()
    )
    has_unsubmitted_result = schedules.filter(schedule_status=SchedulePlan.Status.ENDED).exists()
    if all_paths_ended and has_unsubmitted_result:
        if order.order_status != LabOrder.Status.RESULT_PENDING:
            order.mark_status(
                LabOrder.Status.RESULT_PENDING,
                actor,
                '全部实验已结束，尚有实验结果待提交',
            )
        return False

    if order.order_status != LabOrder.Status.TESTING:
        order.mark_status(LabOrder.Status.TESTING, actor, '部分执行路径已结束，其他试验任务继续执行')
    return False


def _action_outsource_result(request, payload):
    order, error = _get_order(payload)
    if error:
        return error
    if order.workflow_version == LabOrder.WorkflowVersion.LAB_DIRECT:
        role_error = _require_role(request.user, ROLE_LAB_MANAGER, ROLE_LAB_OPERATOR)
    else:
        role_error = _require_role(request.user, ROLE_QUALITY)
    if role_error:
        return role_error
    schedules = order.schedules.filter(test_type=SchedulePlan.TestType.OUTSOURCE)
    if payload.get('schedule_id'):
        schedules = schedules.filter(id=payload.get('schedule_id'))
    if order.workflow_version == LabOrder.WorkflowVersion.LAB_DIRECT and not _is_chairman(request.user):
        schedule = next((item for item in schedules if _can_operate_schedule(request.user, item)), None)
    else:
        schedule = schedules.order_by('-create_time').first()
    if not schedule:
        return JsonResponse({'ok': False, 'error': '该订单没有委外排期'}, status=400, json_dumps_params={'ensure_ascii': False})
    if order.workflow_version == LabOrder.WorkflowVersion.LAB_DIRECT and not schedule.scheduled_at:
        return JsonResponse(
            {'ok': False, 'error': '请先由实验室确认委外排期，再回传试验结果'},
            status=400,
            json_dumps_params={'ensure_ascii': False},
        )
    if not schedule.sample_arrived:
        return JsonResponse({'ok': False, 'error': '委外样品尚未到达，不能回传试验结果'}, status=400, json_dumps_params={'ensure_ascii': False})
    existing_experiment = order.experiments.filter(schedule=schedule).order_by('-create_time').first()
    if existing_experiment and existing_experiment.test_status == Experiment.Status.ENDED:
        return JsonResponse(
            {'ok': False, 'error': '委外实验已结束并保存结果，请直接点击“提交结果”'},
            status=400,
            json_dumps_params={'ensure_ascii': False},
        )
    if existing_experiment and existing_experiment.test_status == Experiment.Status.FINISHED:
        return JsonResponse(
            {'ok': False, 'error': '委外实验结果已经提交，不能重复回传'},
            status=400,
            json_dumps_params={'ensure_ascii': False},
        )
    result_status = _experiment_result_from_payload(payload)
    if not result_status:
        return JsonResponse({'ok': False, 'error': '请选择实验结果'}, status=400, json_dumps_params={'ensure_ascii': False})
    sample = order.samples.filter(schedule=schedule).first() or order.samples.first()
    experiment, _ = Experiment.objects.get_or_create(
        order=order,
        schedule=schedule,
        sample=sample,
        defaults={
            'test_item_list': payload.get('test_item_list') or schedule.remark or order.test_demand,
            'test_standard': payload.get('test_standard') or '委外厂家回传标准',
            'test_start_time': _parse_datetime(payload.get('test_start_time')) or schedule.plan_start_time or timezone.now(),
            'test_type': SchedulePlan.TestType.OUTSOURCE,
        },
    )
    experiment.test_item_list = payload.get('test_item_list') or experiment.test_item_list or schedule.remark or order.test_demand
    experiment.test_standard = payload.get('test_standard') or experiment.test_standard or '委外厂家回传标准'
    experiment.test_raw_data = payload.get('test_raw_data') or experiment.test_raw_data or '委外厂家已回传原始试验数据'
    experiment.test_conclusion_temp = payload.get('test_conclusion_temp') or experiment.test_conclusion_temp or '委外试验完成，等待实验室员工上传报告'
    experiment.result_status = result_status
    experiment.test_start_time = experiment.test_start_time or schedule.plan_start_time or timezone.now()
    experiment.test_end_time = _parse_datetime(payload.get('test_end_time')) or timezone.now()
    experiment.test_operator = request.user
    experiment.test_status = Experiment.Status.ENDED
    experiment.test_type = SchedulePlan.TestType.OUTSOURCE
    experiment.save()
    if sample:
        sample.sample_status = Sample.Status.FINISHED
        sample.save(update_fields=['sample_status', 'update_time'])
    schedule.schedule_status = SchedulePlan.Status.ENDED
    schedule.save(update_fields=['schedule_status', 'update_time'])
    _event(
        order,
        request.user,
        '实验室人员录入委外试验结果，等待正式提交',
        action_code='lab_outsource_result_recorded',
        changes={
            'test_status': _audit_change('委外试验状态', '待回传', experiment.get_test_status_display()),
            'test_end_time': _audit_change('委外完成时间', '', experiment.test_end_time),
            'test_raw_data': _audit_change('回传数据摘要', '', experiment.test_raw_data[:500]),
            'test_conclusion': _audit_change('委外结论', '', experiment.test_conclusion_temp),
            'result_status': _audit_change('实验结果', '', experiment.get_result_status_display()),
        },
        schedule=schedule,
    )
    _sync_order_test_completion(order, request.user)
    return _status_response('委外实验已结束并记录结果，请确认后点击“提交结果”', order)


def _outsource_schedule_for_actor(order, payload, user):
    schedules = order.schedules.filter(test_type=SchedulePlan.TestType.OUTSOURCE)
    if payload.get('schedule_id'):
        schedules = schedules.filter(id=payload.get('schedule_id'))
    if _is_chairman(user) or ROLE_OUTSOURCE in _roles(user):
        return schedules.order_by('-create_time').first()
    for schedule in schedules.select_related('lab_manager').order_by('-create_time'):
        if _can_operate_schedule(user, schedule):
            return schedule
    return None


def _action_outsource_update(request, payload):
    """由已分配的委外负责人补录订单级委外资料和委外合同。"""
    order, error = _get_order(payload)
    if error:
        return error
    if order.order_status in [LabOrder.Status.INVOICED_CLOSED, LabOrder.Status.CANCELLED]:
        return JsonResponse({'ok': False, 'error': '已办结或已退单的订单不能补录委外资料'}, status=400, json_dumps_params={'ensure_ascii': False})
    schedule = _outsource_schedule_for_actor(order, payload, request.user)
    if not schedule:
        return JsonResponse({'ok': False, 'error': '只有本订单委外负责人可以补录委外资料'}, status=403, json_dumps_params={'ensure_ascii': False})

    try:
        requirement = order.outsource_requirement
    except OutsourceRequirement.DoesNotExist:
        requirement = None

    company = str(payload.get('outsource_company') or (requirement.outsource_company if requirement else '')).strip()
    entrust_order_no = str(payload.get('entrust_order_no') or (requirement.entrust_order_no if requirement else '')).strip()
    raw_outsource_amount = payload.get('outsource_amount')
    raw_undertaking_amount = payload.get('undertaking_amount')
    if raw_outsource_amount in [None, ''] and requirement:
        raw_outsource_amount = requirement.outsource_amount
    if raw_undertaking_amount in [None, ''] and requirement:
        raw_undertaking_amount = requirement.undertaking_amount
    try:
        outsource_amount = Decimal(str(raw_outsource_amount)) if raw_outsource_amount not in [None, ''] else None
        undertaking_amount = Decimal(str(raw_undertaking_amount)) if raw_undertaking_amount not in [None, ''] else None
    except (InvalidOperation, TypeError, ValueError):
        return JsonResponse({'ok': False, 'error': '委外金额或承接金额格式错误'}, status=400, json_dumps_params={'ensure_ascii': False})

    start_time = _parse_datetime(payload.get('outsource_experiment_start_time'))
    end_time = _parse_datetime(payload.get('outsource_experiment_end_time'))
    if start_time is None and requirement:
        start_time = requirement.experiment_start_time
    if end_time is None and requirement:
        end_time = requirement.experiment_end_time
    if not company or not entrust_order_no or outsource_amount is None or undertaking_amount is None or not start_time or not end_time:
        return JsonResponse({'ok': False, 'error': '请补全委外公司、委外金额、委托单号、承接金额和实验起止时间'}, status=400, json_dumps_params={'ensure_ascii': False})
    if outsource_amount <= 0 or undertaking_amount <= 0:
        return JsonResponse({'ok': False, 'error': '委外金额和承接金额必须大于 0'}, status=400, json_dumps_params={'ensure_ascii': False})
    if end_time <= start_time:
        return JsonResponse({'ok': False, 'error': '委外实验结束时间必须晚于开始时间'}, status=400, json_dumps_params={'ensure_ascii': False})

    contract_files = request.FILES.getlist('outsource_contract_files')
    file_error = _validate_order_documents(contract_files, '委外合同', 1)
    if file_error:
        return JsonResponse({'ok': False, 'error': file_error}, status=400, json_dumps_params={'ensure_ascii': False})
    existing_contract = order.documents.filter(document_type=OrderDocument.DocumentType.OUTSOURCE_CONTRACT).first()
    if not existing_contract and not contract_files:
        return JsonResponse({'ok': False, 'error': '请上传委外合同'}, status=400, json_dumps_params={'ensure_ascii': False})

    with transaction.atomic():
        order = LabOrder.objects.select_for_update().get(pk=order.pk)
        if requirement is None:
            requirement = OutsourceRequirement.objects.create(
                order=order,
                created_by=request.user,
                updated_by=request.user,
                outsource_company=company,
                outsource_amount=outsource_amount,
                entrust_order_no=entrust_order_no,
                undertaking_amount=undertaking_amount,
                experiment_start_time=start_time,
                experiment_end_time=end_time,
            )
        else:
            requirement.outsource_company = company
            requirement.outsource_amount = outsource_amount
            requirement.entrust_order_no = entrust_order_no
            requirement.undertaking_amount = undertaking_amount
            requirement.experiment_start_time = start_time
            requirement.experiment_end_time = end_time
            requirement.updated_by = request.user
            requirement.save()

        if contract_files:
            if existing_contract:
                existing_contract.file.delete(save=False)
                existing_contract.delete()
            uploaded_file = contract_files[0]
            uploaded_file.seek(0)
            digest = hashlib.sha256(uploaded_file.read()).hexdigest()
            uploaded_file.seek(0)
            OrderDocument.objects.create(
                order=order,
                document_type=OrderDocument.DocumentType.OUTSOURCE_CONTRACT,
                file=uploaded_file,
                original_name=uploaded_file.name,
                file_size=uploaded_file.size,
                sha256=digest,
                uploaded_by=request.user,
            )

        schedule.outsource_factory = company
        schedule.outsource_price = outsource_amount
        schedule.plan_start_time = start_time
        schedule.plan_end_time = end_time
        schedule.save(update_fields=['outsource_factory', 'outsource_price', 'plan_start_time', 'plan_end_time', 'update_time'])
        _event(
            order,
            request.user,
            '委外负责人补充委外订单资料',
            action_code='outsource_requirement_update',
            changes={
                'outsource_company': _audit_change('委外公司', '', company),
                'outsource_amount': _audit_change('委外金额', '', outsource_amount),
                'entrust_order_no': _audit_change('委托单号', '', entrust_order_no),
                'undertaking_amount': _audit_change('承接金额', '', undertaking_amount),
                'outsource_contract': _audit_change('委外合同', '', contract_files[0].name if contract_files else '已保留原合同'),
            },
            schedule=schedule,
        )
    return _status_response('委外资料已补充', order)


def _action_end_test(request, payload):
    role_error = _require_role(request.user, ROLE_LAB_MANAGER, ROLE_LAB_OPERATOR)
    if role_error:
        return role_error
    order, error = _get_order(payload)
    if error:
        return error
    schedule = _schedule_for_actor(order, payload, request.user)
    experiment = order.experiments.filter(schedule=schedule, test_status=Experiment.Status.RUNNING).first() if schedule else None
    if not experiment:
        return JsonResponse({'ok': False, 'error': '没有正在进行的实验记录'}, status=400, json_dumps_params={'ensure_ascii': False})
    result_status = _experiment_result_from_payload(payload)
    if not result_status:
        return JsonResponse({'ok': False, 'error': '请选择实验结果'}, status=400, json_dumps_params={'ensure_ascii': False})
    experiment.test_raw_data = payload.get('test_raw_data') or experiment.test_raw_data or '试验数据已录入。'
    experiment.test_conclusion_temp = payload.get('test_conclusion_temp') or '试验完成，等待主责实验室出报告。'
    experiment.result_status = result_status
    experiment.test_end_time = timezone.now()
    experiment.test_status = Experiment.Status.ENDED
    experiment.save()
    if experiment.sample:
        experiment.sample.sample_status = Sample.Status.FINISHED
        experiment.sample.save(update_fields=['sample_status', 'update_time'])
    if experiment.schedule:
        experiment.schedule.schedule_status = SchedulePlan.Status.ENDED
        experiment.schedule.save(update_fields=['schedule_status', 'update_time'])
    _event(
        order,
        request.user,
        '实验室人员结束实验并记录结果',
        action_code='lab_test_end',
        changes={
            'test_raw_data': _audit_change('原始数据摘要', '', experiment.test_raw_data[:500]),
            'test_conclusion': _audit_change('试验结论', '', experiment.test_conclusion_temp),
            'result_status': _audit_change('实验结果', '', experiment.get_result_status_display()),
            'test_status': _audit_change('试验状态', '试验中', experiment.get_test_status_display()),
            'test_end_time': _audit_change('实际结束时间', '', experiment.test_end_time),
        },
        schedule=experiment.schedule,
    )
    _event(order, request.user, '实验已结束并保存结果，尚未触发后续报告流程')
    _sync_order_test_completion(order, request.user)
    return _status_response('实验已结束，结果已保存；请确认后点击“提交结果”', order)


def _action_submit_test(request, payload):
    role_error = _require_role(request.user, ROLE_LAB_MANAGER, ROLE_LAB_OPERATOR, ROLE_QUALITY)
    if role_error:
        return role_error
    order, error = _get_order(payload)
    if error:
        return error
    schedule = _schedule_for_actor(order, payload, request.user)
    if not schedule:
        return JsonResponse({'ok': False, 'error': '没有分配给当前人员的实验任务'}, status=403, json_dumps_params={'ensure_ascii': False})
    experiment = order.experiments.filter(schedule=schedule).order_by('-create_time').first()
    if not experiment:
        return JsonResponse({'ok': False, 'error': '请先开始并结束实验'}, status=400, json_dumps_params={'ensure_ascii': False})
    if experiment.test_status == Experiment.Status.FINISHED:
        return JsonResponse({'ok': False, 'error': '该实验结果已经提交'}, status=400, json_dumps_params={'ensure_ascii': False})
    if experiment.test_status != Experiment.Status.ENDED:
        return JsonResponse({'ok': False, 'error': '实验尚未结束，不能提交结果'}, status=400, json_dumps_params={'ensure_ascii': False})
    if not experiment.result_status:
        return JsonResponse({'ok': False, 'error': '实验结果不完整，请先执行“实验结束”并填写结果'}, status=400, json_dumps_params={'ensure_ascii': False})

    experiment.test_status = Experiment.Status.FINISHED
    experiment.save(update_fields=['test_status', 'update_time'])
    schedule.schedule_status = SchedulePlan.Status.FINISHED
    schedule.save(update_fields=['schedule_status', 'update_time'])
    _event(
        order,
        request.user,
        '实验室人员正式提交实验结果',
        action_code='lab_test_result_submit',
        changes={
            'test_status': _audit_change('实验状态', '实验已结束待提交结果', experiment.get_test_status_display()),
            'result_status': _audit_change('实验结果', '', experiment.get_result_status_display()),
            'test_conclusion': _audit_change('实验结论', '', experiment.test_conclusion_temp),
        },
        schedule=schedule,
    )
    all_finished = _sync_order_test_completion(order, request.user)
    message = '结果已提交；全部执行路径均已提交，可上传检测报告' if all_finished else '本任务结果已提交，等待其他执行路径提交结果'
    return _status_response(message, order)


def _action_sample_outbound(request, payload):
    role_error = _require_role(request.user, ROLE_LAB_MANAGER, ROLE_LAB_OPERATOR)
    if role_error:
        return role_error
    order, error = _get_order(payload)
    if error:
        return error
    schedule = _schedule_for_actor(order, payload, request.user)
    if not schedule or not _can_operate_schedule(request.user, schedule):
        return JsonResponse(
            {'ok': False, 'error': '没有分配给当前实验室人员的样品任务'},
            status=403,
            json_dumps_params={'ensure_ascii': False},
        )
    if not schedule.sample_arrived:
        return JsonResponse({'ok': False, 'error': '样品尚未入库，不能办理出库'}, status=400, json_dumps_params={'ensure_ascii': False})
    if schedule.schedule_status not in [SchedulePlan.Status.ENDED, SchedulePlan.Status.FINISHED]:
        return JsonResponse({'ok': False, 'error': '试验尚未完成，不能办理样品出库'}, status=400, json_dumps_params={'ensure_ascii': False})
    samples = list(schedule.samples.select_for_update().order_by('id'))
    if not samples:
        return JsonResponse({'ok': False, 'error': '当前任务没有可出库的样品记录'}, status=400, json_dumps_params={'ensure_ascii': False})
    if all(sample.outbound_time for sample in samples):
        return JsonResponse({'ok': False, 'error': '当前任务样品已经出库'}, status=400, json_dumps_params={'ensure_ascii': False})

    outbound_time = timezone.now()
    for sample in samples:
        sample.outbound_time = outbound_time
        sample.outbound_by = request.user
        sample.sample_status = Sample.Status.RETURNED
        sample.save(update_fields=['outbound_time', 'outbound_by', 'sample_status', 'update_time'])
    _event(
        order,
        request.user,
        '实验室人员办理样品出库',
        action_code='lab_sample_outbound',
        changes={
            'sample_status': _audit_change('样品状态', '试验完成', '已出库'),
            'outbound_time': _audit_change('样品出库时间', '', outbound_time),
            'outbound_by': _audit_change('出库操作人', '', _display_user(request.user)),
        },
        schedule=schedule,
    )
    return _status_response('样品出库已登记', order)


def _action_issue_report(request, payload):
    order, error = _get_order(payload)
    if error:
        return error
    if order.workflow_version == LabOrder.WorkflowVersion.LAB_DIRECT:
        role_error = _require_role(request.user, ROLE_LAB_MANAGER, ROLE_LAB_OPERATOR)
        if role_error:
            return role_error
        if order.schedules.exclude(schedule_status=SchedulePlan.Status.FINISHED).exists():
            return JsonResponse({'ok': False, 'error': '仍有执行路径未提交实验结果，暂不能出具总报告'}, status=400, json_dumps_params={'ensure_ascii': False})
        if order.experiments.exclude(test_status=Experiment.Status.FINISHED).exists() or not order.experiments.exists():
            return JsonResponse({'ok': False, 'error': '请先提交全部实验结果'}, status=400, json_dumps_params={'ensure_ascii': False})
        _sync_order_test_completion(order, request.user)
    else:
        role_error = _require_role(request.user, ROLE_QUALITY)
        if role_error:
            return role_error
        if order.order_status not in [LabOrder.Status.TEST_FINISHED, LabOrder.Status.REPORT_REVIEW]:
            return JsonResponse({'ok': False, 'error': '当前订单尚未进入出具报告节点'}, status=400, json_dumps_params={'ensure_ascii': False})
    experiment = order.experiments.order_by('-create_time').first()
    if not experiment:
        return JsonResponse({'ok': False, 'error': '请先完成试验记录'}, status=400, json_dumps_params={'ensure_ascii': False})
    report_no = str(payload.get('report_no') or '').strip()
    if not report_no:
        return JsonResponse({'ok': False, 'error': '请填写报告编号'}, status=400, json_dumps_params={'ensure_ascii': False})
    latest_report = order.reports.order_by('-update_time', '-create_time', '-id').first()
    if latest_report and latest_report.report_status != TestReport.Status.REJECTED:
        return JsonResponse({'ok': False, 'error': '当前报告已进入审核或开票流程，不能重复出具'}, status=400, json_dumps_params={'ensure_ascii': False})
    report = latest_report if latest_report and latest_report.report_status == TestReport.Status.REJECTED else None
    if TestReport.objects.filter(report_no=report_no).exclude(pk=report.pk if report else None).exists():
        return JsonResponse({'ok': False, 'error': '报告编号已存在，请更换编号'}, status=400, json_dumps_params={'ensure_ascii': False})
    report_files = request.FILES.getlist('report_files')
    if report_files:
        file_error = _validate_order_documents(report_files, '检测报告', 1)
        if file_error:
            return JsonResponse({'ok': False, 'error': file_error}, status=400, json_dumps_params={'ensure_ascii': False})
    if report:
        report.test_record = experiment
        report.report_no = report_no
        report.report_type = TestReport.ReportType.FORMAL
        report.final_conclusion = payload.get('final_conclusion') or report.final_conclusion or '检测完成，形成正式检测报告。'
        report.report_status = TestReport.Status.SALES_REVIEW
        report.create_quality_user = request.user
    else:
        report = TestReport(
            order=order,
            test_record=experiment,
            report_no=report_no,
            report_type=TestReport.ReportType.FORMAL,
            final_conclusion=payload.get('final_conclusion') or '检测完成，形成正式检测报告。',
            report_status=TestReport.Status.SALES_REVIEW,
            create_quality_user=request.user,
        )
    report.generated_at = timezone.now()
    report.save()
    old_file_name = report.report_file.name if report.report_file else ''
    update_fields = [
        'report_no', 'test_record', 'report_type', 'final_conclusion', 'report_status', 'create_quality_user',
        'generated_at', 'update_time',
    ]
    if report_files:
        uploaded_report = report_files[0]
        report_filename = f'{report.report_no}{Path(uploaded_report.name).suffix.lower()}'
        report.report_file.save(report_filename, uploaded_report, save=False)
        report.report_file_url = f'/api/reports/{report.id}/download/'
        update_fields.extend(['report_file', 'report_file_url'])
        report.save(update_fields=update_fields)
        if old_file_name and old_file_name != report.report_file.name:
            report.report_file.storage.delete(old_file_name)
    else:
        report.save(update_fields=update_fields)
    report_note = '实验室员工上传并提交检测报告' if report_files else '实验室员工提交检测报告信息'
    order_note = f'实验室员工上传报告 {report.report_no}，提交销售初审' if report_files else f'实验室员工提交报告 {report.report_no}，提交销售初审'
    event_changes = {
        'report_no': _audit_change('报告编号', '', report.report_no),
        'report_status': _audit_change('报告状态', '草稿/驳回', report.get_report_status_display()),
        'final_conclusion': _audit_change('最终结论', '', report.final_conclusion[:500]),
        'report_creator': _audit_change('报告提交人', '', _display_user(request.user)),
    }
    if report_files:
        event_changes['report_file'] = _audit_change('报告文件', '', report.report_file.name)
    _event(
        order,
        request.user,
        report_note,
        action_code='lab_report_issue',
        changes=event_changes,
        schedule=experiment.schedule,
    )
    order.mark_status(LabOrder.Status.REPORT_REVIEW, request.user, order_note)
    return JsonResponse(
        {
            'ok': True,
            'message': '检测报告已上传并提交销售初审' if report_files else '检测报告信息已提交销售初审',
            'order': _order_payload(order, viewer=request.user),
            'report': _report_payload(report),
        },
        json_dumps_params={'ensure_ascii': False},
    )


def _audit_report(request, payload, expected_status, level, result, next_status, note):
    report, error = _get_report(payload)
    if error:
        return error
    if level == ReportAudit.Level.SALES and ROLE_BUSINESS_DEPT in _roles(request.user) and not _is_chairman(request.user) and report.order.sale_user_id != request.user.id:
        return JsonResponse({'ok': False, 'error': '只能初审自己订单的报告'}, status=403)
    if report.report_status != expected_status:
        return JsonResponse({'ok': False, 'error': '报告当前状态不可执行此审核'}, status=400, json_dumps_params={'ensure_ascii': False})
    ReportAudit.objects.create(
        report=report,
        audit_level=level,
        audit_user=request.user,
        audit_result=result,
        audit_opinion=payload.get('audit_opinion') or note,
        audit_time=timezone.now(),
    )
    report.report_status = next_status
    if result == ReportAudit.Result.REJECTED:
        report.remake_count += 1
    report.save()
    _event(report.order, request.user, note, event_type=WorkflowEvent.EventType.REVIEW)
    return JsonResponse({'ok': True, 'message': note, 'report': _report_payload(report)}, json_dumps_params={'ensure_ascii': False})


def _action_report_sales_pass(request, payload):
    role_error = _require_role(request.user, ROLE_SALES, ROLE_BUSINESS_DEPT)
    if role_error:
        return role_error
    return _audit_report(request, payload, TestReport.Status.SALES_REVIEW, ReportAudit.Level.SALES, ReportAudit.Result.APPROVED, TestReport.Status.GM_REVIEW, '销售初审通过，提交常务副总经理终审')


def _action_report_sales_reject(request, payload):
    role_error = _require_role(request.user, ROLE_SALES, ROLE_BUSINESS_DEPT)
    if role_error:
        return role_error
    return _audit_report(request, payload, TestReport.Status.SALES_REVIEW, ReportAudit.Level.SALES, ReportAudit.Result.REJECTED, TestReport.Status.REJECTED, '销售初审驳回，退回质量部重制')


def _action_report_gm_pass(request, payload):
    role_error = _require_role(request.user, ROLE_GENERAL_MANAGER)
    if role_error:
        return role_error
    return _audit_report(request, payload, TestReport.Status.GM_REVIEW, ReportAudit.Level.GENERAL_MANAGER, ReportAudit.Result.APPROVED, TestReport.Status.APPROVED, '常务副总经理终审通过，推送会计开票')


def _action_report_gm_reject(request, payload):
    role_error = _require_role(request.user, ROLE_GENERAL_MANAGER)
    if role_error:
        return role_error
    return _audit_report(request, payload, TestReport.Status.GM_REVIEW, ReportAudit.Level.GENERAL_MANAGER, ReportAudit.Result.REJECTED, TestReport.Status.REJECTED, '常务副总经理终审驳回，退回质量部重制')


def _invoice_amount_from_payload(payload, default_amount=None):
    raw_amount = payload.get('invoice_amount')
    if raw_amount in [None, '']:
        if default_amount is None:
            return None, '请填写开票金额'
        amount = Decimal(str(default_amount)).quantize(Decimal('0.01'))
        if amount <= 0:
            return None, '订单已无剩余可开票金额'
        return amount, None
    try:
        amount = Decimal(str(raw_amount)).quantize(Decimal('0.01'))
    except (InvalidOperation, TypeError, ValueError):
        return None, '开票金额格式不正确'
    if amount <= 0:
        return None, '开票金额必须大于 0'
    return amount, None


def _invoice_payment_status(payload):
    raw_status = payload.get('pay_status')
    if raw_status in [None, '']:
        return Invoice.PayStatus.UNPAID, None
    try:
        status = int(raw_status)
    except (TypeError, ValueError):
        return None, '回款状态不正确'
    if status not in Invoice.PayStatus.values:
        return None, '回款状态不正确'
    return status, None


def _action_preinvoice_create(request, payload):
    role_error = _require_accounting(request.user)
    if role_error:
        return role_error
    order, error = _get_order(payload)
    if error:
        return error

    with transaction.atomic():
        order = LabOrder.objects.select_for_update().get(pk=order.pk)
        stage = _preinvoice_stage(order)
        if not stage:
            return JsonResponse(
                {'ok': False, 'error': '该订单当前不允许预开票，请确认订单未退单、未办结且尚未完成最终报告审核'},
                status=400,
                json_dumps_params={'ensure_ascii': False},
            )
        invoiced_total, remaining_amount = _invoice_amounts(order)
        amount, amount_error = _invoice_amount_from_payload(payload)
        if amount_error:
            return JsonResponse({'ok': False, 'error': amount_error}, status=400, json_dumps_params={'ensure_ascii': False})
        if amount >= remaining_amount:
            return JsonResponse(
                {
                    'ok': False,
                    'error': f'预开票后必须为最终总开票保留余额；当前可用余额为 {remaining_amount:.2f} 元',
                },
                status=400,
                json_dumps_params={'ensure_ascii': False},
            )
        pay_status, pay_error = _invoice_payment_status(payload)
        if pay_error:
            return JsonResponse({'ok': False, 'error': pay_error}, status=400, json_dumps_params={'ensure_ascii': False})
        invoice_no = (payload.get('invoice_no') or _next_invoice_no(order)).strip()
        if Invoice.objects.filter(invoice_no=invoice_no).exists():
            return JsonResponse({'ok': False, 'error': '发票号码已存在'}, status=400, json_dumps_params={'ensure_ascii': False})
        invoice = Invoice.objects.create(
            order=order,
            report=None,
            invoice_stage=stage,
            invoice_no=invoice_no,
            invoice_amount=amount,
            invoice_type=payload.get('invoice_type') or '增值税专票',
            invoice_date=_parse_datetime(payload.get('invoice_date')) or timezone.now(),
            pay_status=pay_status,
            finance_user=request.user,
            order_finish_flag=Invoice.FinishFlag.UNFINISHED,
        )
        _event(
            order,
            request.user,
            f'{invoice.get_invoice_stage_display()}：{invoice.invoice_no}，金额 {invoice.invoice_amount:.2f} 元；订单继续流转',
            action_code='finance_preinvoice_create',
            changes={
                'invoice_stage': _audit_change('开票阶段', '', invoice.get_invoice_stage_display()),
                'invoice_no': _audit_change('发票号', '', invoice.invoice_no),
                'invoice_amount': _audit_change('开票金额', invoiced_total, invoiced_total + invoice.invoice_amount),
                'remaining_amount': _audit_change('剩余可开', remaining_amount, remaining_amount - invoice.invoice_amount),
            },
        )
    return JsonResponse({'ok': True, 'message': '预开票已记录，订单继续原流程', 'invoice': _invoice_payload(invoice)}, json_dumps_params={'ensure_ascii': False})


def _action_payment_create(request, payload):
    role_error = _require_accounting(request.user)
    if role_error:
        return role_error
    order, error = _get_order(payload)
    if error:
        return error
    if order.order_status == LabOrder.Status.CANCELLED:
        return JsonResponse({'ok': False, 'error': '退单不能登记回款'}, status=400, json_dumps_params={'ensure_ascii': False})
    raw_amount = payload.get('payment_amount')
    try:
        amount = Decimal(str(raw_amount)).quantize(Decimal('0.01'))
    except (InvalidOperation, TypeError, ValueError):
        return JsonResponse({'ok': False, 'error': '回款金额格式不正确'}, status=400, json_dumps_params={'ensure_ascii': False})
    if amount <= 0:
        return JsonResponse({'ok': False, 'error': '回款金额必须大于 0'}, status=400, json_dumps_params={'ensure_ascii': False})
    payment_date = _parse_datetime(payload.get('payment_date')) or timezone.now()
    remark = str(payload.get('payment_remark') or '').strip()
    if not remark:
        return JsonResponse({'ok': False, 'error': '请填写回款备注'}, status=400, json_dumps_params={'ensure_ascii': False})
    with transaction.atomic():
        order = LabOrder.objects.select_for_update().get(pk=order.pk)
        paid_total = order.payments.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
        remaining = order.total_quote - paid_total
        if amount > remaining:
            return JsonResponse(
                {'ok': False, 'error': f'累计回款不能超过订单总金额，当前可回款余额为 {max(remaining, Decimal("0.00")):.2f} 元'},
                status=400,
                json_dumps_params={'ensure_ascii': False},
            )
        payment = OrderPayment.objects.create(
            order=order,
            amount=amount,
            payment_date=payment_date,
            accounting_user=request.user,
            remark=remark,
        )
        _event(
            order,
            request.user,
            f'登记订单回款：{amount:.2f} 元，回款时间 {_display_datetime(payment_date)}',
            action_code='finance_order_payment_create',
            changes={
                'payment_amount': _audit_change('本次回款', '0.00', amount),
                'paid_total': _audit_change('累计回款', paid_total, paid_total + amount),
                'remaining_payment': _audit_change('待回款余额', remaining, remaining - amount),
                'payment_date': _audit_change('回款时间', '', _display_datetime(payment_date)),
            },
        )
    payment.order = order
    return JsonResponse(
        {'ok': True, 'message': '回款已登记', 'payment': _payment_payload(payment), 'payment_summary': _order_payment_payload(order)},
        json_dumps_params={'ensure_ascii': False},
    )


def _action_invoice_create(request, payload):
    role_error = _require_accounting(request.user)
    if role_error:
        return role_error
    report, error = _get_report(payload)
    if error:
        return error
    if report.report_status != TestReport.Status.APPROVED:
        return JsonResponse({'ok': False, 'error': '只有终审通过的报告可以开票'}, status=400, json_dumps_params={'ensure_ascii': False})
    if report.invoices.filter(
        invoice_stage=Invoice.Stage.FINAL,
        record_status=Invoice.RecordStatus.VALID,
    ).exists():
        return JsonResponse({'ok': False, 'error': '该报告已开票'}, status=400, json_dumps_params={'ensure_ascii': False})
    with transaction.atomic():
        order = LabOrder.objects.select_for_update().get(pk=report.order_id)
        if Invoice.objects.filter(
            report=report,
            invoice_stage=Invoice.Stage.FINAL,
            record_status=Invoice.RecordStatus.VALID,
        ).exists():
            return JsonResponse({'ok': False, 'error': '该报告已完成最终总开票'}, status=400, json_dumps_params={'ensure_ascii': False})
        invoiced_total, remaining_amount = _invoice_amounts(order)
        amount, amount_error = _invoice_amount_from_payload(payload, default_amount=remaining_amount)
        if amount_error:
            return JsonResponse({'ok': False, 'error': amount_error}, status=400, json_dumps_params={'ensure_ascii': False})
        if amount != remaining_amount:
            return JsonResponse(
                {'ok': False, 'error': f'最终总开票必须一次性开完订单剩余金额；本次应开 {remaining_amount:.2f} 元'},
                status=400,
                json_dumps_params={'ensure_ascii': False},
            )
        pay_status, pay_error = _invoice_payment_status(payload)
        if pay_error:
            return JsonResponse({'ok': False, 'error': pay_error}, status=400, json_dumps_params={'ensure_ascii': False})
        invoice_no = (payload.get('invoice_no') or _next_invoice_no(order)).strip()
        if Invoice.objects.filter(invoice_no=invoice_no).exists():
            return JsonResponse({'ok': False, 'error': '发票号码已存在'}, status=400, json_dumps_params={'ensure_ascii': False})
        invoice = Invoice.objects.create(
            order=order,
            report=report,
            invoice_stage=Invoice.Stage.FINAL,
            invoice_no=invoice_no,
            invoice_amount=amount,
            invoice_type=payload.get('invoice_type') or '增值税专票',
            invoice_date=_parse_datetime(payload.get('invoice_date')) or timezone.now(),
            pay_status=pay_status,
            finance_user=request.user,
            order_finish_flag=Invoice.FinishFlag.FINISHED,
        )
        _event(
            order,
            request.user,
            f'最终总开票：{invoice.invoice_no}，金额 {invoice.invoice_amount:.2f} 元',
            action_code='finance_final_invoice',
            changes={
                'invoice_no': _audit_change('发票号', '', invoice.invoice_no),
                'invoice_amount': _audit_change('累计已开', invoiced_total, invoiced_total + invoice.invoice_amount),
                'remaining_amount': _audit_change('剩余可开', remaining_amount, remaining_amount - invoice.invoice_amount),
            },
        )
        order.mark_status(LabOrder.Status.INVOICED_CLOSED, request.user, f'会计最终总开票办结：{invoice.invoice_no}')
    return JsonResponse({'ok': True, 'message': '开票办结完成', 'invoice': _invoice_payload(invoice, request.user)}, json_dumps_params={'ensure_ascii': False})


def _action_invoice_pay(request, payload):
    role_error = _require_accounting(request.user)
    if role_error:
        return role_error
    invoice_no = (payload.get('invoice_no') or '').strip()
    try:
        invoice = Invoice.objects.select_related('order', 'report', 'finance_user').get(invoice_no=invoice_no)
    except Invoice.DoesNotExist:
        return JsonResponse({'ok': False, 'error': '发票不存在'}, status=404, json_dumps_params={'ensure_ascii': False})
    if invoice.record_status == Invoice.RecordStatus.VOIDED:
        return JsonResponse({'ok': False, 'error': '已作废发票不能更新回款状态'}, status=400, json_dumps_params={'ensure_ascii': False})
    pay_status, pay_error = _invoice_payment_status(payload)
    if pay_error:
        return JsonResponse({'ok': False, 'error': pay_error}, status=400, json_dumps_params={'ensure_ascii': False})
    before_status = invoice.get_pay_status_display()
    invoice.pay_status = pay_status
    invoice.save(update_fields=['pay_status', 'update_time'])
    _event(
        invoice.order,
        request.user,
        f'会计更新回款状态：{invoice.invoice_no}',
        action_code='finance_payment_update',
        changes={
            'pay_status': _audit_change('回款状态', before_status, invoice.get_pay_status_display()),
        },
    )
    return JsonResponse({'ok': True, 'message': '回款状态已更新', 'invoice': _invoice_payload(invoice, request.user)}, json_dumps_params={'ensure_ascii': False})


def _action_invoice_void(request, payload):
    role_error = _require_accounting(request.user)
    if role_error:
        return role_error
    invoice_no = (payload.get('invoice_no') or '').strip()
    void_reason = (payload.get('void_reason') or '').strip()
    if not void_reason:
        return JsonResponse({'ok': False, 'error': '请填写作废原因'}, status=400, json_dumps_params={'ensure_ascii': False})

    with transaction.atomic():
        try:
            # Lock only the invoice row. Joining nullable relations here makes
            # PostgreSQL reject FOR UPDATE on the nullable side of an outer join.
            invoice = Invoice.objects.select_for_update().get(invoice_no=invoice_no)
        except Invoice.DoesNotExist:
            return JsonResponse({'ok': False, 'error': '发票不存在'}, status=404, json_dumps_params={'ensure_ascii': False})
        order = LabOrder.objects.select_for_update().get(pk=invoice.order_id)
        if invoice.record_status == Invoice.RecordStatus.VOIDED:
            return JsonResponse({'ok': False, 'error': '该发票已经作废'}, status=400, json_dumps_params={'ensure_ascii': False})
        if invoice.finance_user_id != request.user.id:
            return JsonResponse({'ok': False, 'error': '只有该发票的原开票人可以作废'}, status=403, json_dumps_params={'ensure_ascii': False})
        if (
            invoice.invoice_stage != Invoice.Stage.FINAL
            and order.invoices.filter(
                invoice_stage=Invoice.Stage.FINAL,
                record_status=Invoice.RecordStatus.VALID,
            ).exists()
        ):
            return JsonResponse(
                {'ok': False, 'error': '订单已有有效的最终总票，请先由最终票开票人作废最终总票'},
                status=400,
                json_dumps_params={'ensure_ascii': False},
            )

        invoiced_total_before, remaining_before = _invoice_amounts(order)
        invoice.record_status = Invoice.RecordStatus.VOIDED
        invoice.voided_by = request.user
        invoice.voided_at = timezone.now()
        invoice.void_reason = void_reason
        invoice.order_finish_flag = Invoice.FinishFlag.UNFINISHED
        invoice.save(update_fields=[
            'record_status', 'voided_by', 'voided_at', 'void_reason', 'order_finish_flag', 'update_time',
        ])
        invoiced_total_after, remaining_after = _invoice_amounts(order)

        _event(
            order,
            request.user,
            f'发票作废：{invoice.invoice_no}，金额 {invoice.invoice_amount:.2f} 元已退回待开票余额',
            action_code='finance_invoice_void',
            changes={
                'record_status': _audit_change('发票状态', '有效', '已作废'),
                'void_reason': _audit_change('作废原因', '', void_reason),
                'invoice_amount': _audit_change('累计已开', invoiced_total_before, invoiced_total_after),
                'remaining_amount': _audit_change('剩余可开', remaining_before, remaining_after),
            },
        )
        if invoice.invoice_stage == Invoice.Stage.FINAL:
            order.mark_status(
                LabOrder.Status.REPORT_REVIEW,
                request.user,
                f'最终总开票 {invoice.invoice_no} 已作废，订单退回待最终总开票',
            )
        invoice.order = order

    return JsonResponse(
        {'ok': True, 'message': '发票已作废，金额已退回待开票余额', 'invoice': _invoice_payload(invoice, request.user)},
        json_dumps_params={'ensure_ascii': False},
    )


def lims_dashboard(request):
    if not request.user.is_authenticated:
        return JsonResponse({'ok': False, 'error': '请先登录'}, status=401, json_dumps_params={'ensure_ascii': False})

    related_orders = _orders_for_user(request.user)
    active_related_orders = related_orders.exclude(
        order_status__in=[LabOrder.Status.INVOICED_CLOSED, LabOrder.Status.CANCELLED]
    )
    try:
        list_limit = int(request.GET.get('limit', 50))
    except (TypeError, ValueError):
        list_limit = 50
    list_limit = max(10, min(list_limit, 100))
    recent_orders = [
        _order_payload(order, viewer=request.user)
        for order in related_orders.order_by('-create_time')[:10]
    ]
    all_orders = [_order_payload(order, viewer=request.user) for order in related_orders.order_by('-create_time')]
    active_orders = [
        _order_payload(order, viewer=request.user)
        for order in active_related_orders.order_by('-create_time')
    ]
    report_orders = [
        _order_payload(order, viewer=request.user)
        for order in related_orders.filter(order_status=LabOrder.Status.REPORT_REVIEW).order_by('-create_time')
    ]
    running_order_ids = Experiment.objects.filter(
        order__in=related_orders,
        test_status=Experiment.Status.RUNNING,
    ).values_list('order_id', flat=True)
    running_orders = [
        _order_payload(order, viewer=request.user)
        for order in related_orders.filter(id__in=running_order_ids).order_by('-create_time')
    ]
    change_order_ids = ChangeRequest.objects.filter(
        order__in=related_orders,
    ).exclude(change_status=ChangeRequest.Status.APPLIED).values_list('order_id', flat=True)
    change_orders = [
        _order_payload(order, viewer=request.user)
        for order in related_orders.filter(id__in=change_order_ids).order_by('-create_time')
    ]
    can_view_finance = _can_view_finance(request.user)
    finance_order_ids = []
    preinvoice_candidate_orders = []
    payment_orders = []
    if can_view_finance:
        preinvoice_scope = related_orders.filter(order_status__in=[
            LabOrder.Status.SCHEDULING,
            LabOrder.Status.TESTING,
            LabOrder.Status.RESULT_PENDING,
            LabOrder.Status.TEST_FINISHED,
            LabOrder.Status.REPORT_REVIEW,
        ]).prefetch_related('reviews', 'reports', 'invoices', 'experiments').order_by('-create_time')
        for order in preinvoice_scope:
            if _preinvoice_stage(order):
                _, remaining_amount = _invoice_amounts(order)
                if remaining_amount > Decimal('0.01'):
                    preinvoice_candidate_orders.append(order)
        finance_order_ids = list(
            TestReport.objects.filter(
                order__in=related_orders,
                report_status=TestReport.Status.APPROVED,
            ).exclude(
                invoices__invoice_stage=Invoice.Stage.FINAL,
                invoices__record_status=Invoice.RecordStatus.VALID,
            ).values_list('order_id', flat=True)
        ) + list(
            Invoice.objects.filter(order__in=related_orders).values_list('order_id', flat=True)
        ) + [order.id for order in preinvoice_candidate_orders]
        payment_scope = related_orders.exclude(
            order_status=LabOrder.Status.CANCELLED,
        ).prefetch_related(
            Prefetch(
                'payments',
                queryset=OrderPayment.objects.select_related('accounting_user').order_by('-payment_date', '-create_time', '-id'),
                to_attr='ordered_payments',
            ),
        ).order_by('-update_time', '-create_time')
        payment_orders = [_order_payment_payload(order) for order in payment_scope[:list_limit]]
    finance_orders = [
        _order_payload(order, viewer=request.user)
        for order in related_orders.filter(id__in=finance_order_ids).distinct().order_by('-create_time')
    ]
    pending_reports = _pending_reports_for_user(request.user, related_orders)
    pending_report_order_ids = pending_reports.values_list('order_id', flat=True)
    pending_report_orders = [
        _order_payload(order, viewer=request.user)
        for order in related_orders.filter(id__in=pending_report_order_ids).distinct().order_by('-create_time')
    ]
    outsource_orders = [
        _order_payload(order, viewer=request.user)
        for order in related_orders.filter(
            Q(execution_mode=LabOrder.ExecutionMode.OUTSOURCE)
            | Q(schedules__test_type=SchedulePlan.TestType.OUTSOURCE)
        ).distinct().order_by('-create_time')
    ]
    schedules = SchedulePlan.objects.select_related('order', 'lab_manager', 'quality_user', 'device').prefetch_related(
        Prefetch('sample_photos', queryset=SamplePhoto.objects.order_by('create_time', 'id'), to_attr='ordered_sample_photos'),
        Prefetch(
            'samples',
            queryset=Sample.objects.select_related('quality_user', 'outbound_by').order_by('id'),
            to_attr='ordered_samples',
        ),
        Prefetch(
            'experiments',
            queryset=Experiment.objects.select_related('test_operator').order_by('-create_time'),
            to_attr='ordered_experiments',
        ),
    ).filter(
        order__in=related_orders
    ).order_by('-plan_start_time', '-create_time')
    samples = Sample.objects.select_related('order', 'schedule', 'quality_user', 'outbound_by').prefetch_related(
        'schedule__sample_photos'
    ).filter(
        order__in=related_orders
    ).order_by('-actual_arrive_time', '-create_time')
    changes = ChangeRequest.objects.select_related('order', 'schedule', 'change_user').filter(
        order__in=related_orders
    ).order_by('-change_time', '-create_time')
    dashboard_roles = set(_roles(request.user))
    if not _is_chairman(request.user) and _is_lab_manager(request.user):
        schedules = schedules.filter(lab_manager=request.user)
        samples = samples.filter(schedule__lab_manager=request.user)
        changes = changes.filter(schedule__lab_manager=request.user)
    elif not _is_chairman(request.user) and _is_lab_operator(request.user):
        lab_type = _user_lab_type(request.user)
        schedule_scope = _lab_schedule_query(lab_type) if lab_type else Q(pk__in=[])
        schedules = schedules.filter(schedule_scope)
        samples = samples.filter(schedule__in=SchedulePlan.objects.filter(schedule_scope))
        changes = changes.filter(schedule__in=SchedulePlan.objects.filter(schedule_scope))
    reviews = BusinessReview.objects.select_related('order', 'biz_review_user', 'tech_review_user').filter(
        order__in=related_orders
    ).order_by('-review_time', '-create_time')
    workflow_events = WorkflowEvent.objects.select_related('order', 'actor', 'schedule').filter(
        order__in=related_orders
    ).order_by('-create_time')[:120]
    test_standards = TestStandard.objects.filter(is_active=True).order_by('industry', 'standard_code')
    pending_invoice_reports = TestReport.objects.none()
    invoices = Invoice.objects.none()
    if can_view_finance:
        pending_invoice_reports = TestReport.objects.select_related('order').prefetch_related(
            'order__invoices', 'order__experiments',
        ).filter(
            order__in=related_orders,
            report_status=TestReport.Status.APPROVED,
        ).exclude(
            invoices__invoice_stage=Invoice.Stage.FINAL,
            invoices__record_status=Invoice.RecordStatus.VALID,
        ).order_by('-create_time')
        invoices = Invoice.objects.select_related('order', 'report', 'finance_user', 'voided_by').prefetch_related(
            'order__invoices', 'order__experiments',
            Prefetch(
                'order__payments',
                queryset=OrderPayment.objects.select_related('accounting_user').order_by('-payment_date', '-create_time', '-id'),
                to_attr='ordered_payments',
            ),
        ).filter(
            order__in=related_orders,
        ).order_by('-invoice_date', '-create_time')

    preinvoice_orders = [
        _order_payload(order, viewer=request.user)
        for order in preinvoice_candidate_orders[:list_limit]
    ]
    pending_invoice_order_ids = pending_invoice_reports.values_list('order_id', flat=True)
    pending_invoice_orders = [
        _order_payload(order, viewer=request.user)
        for order in related_orders.filter(id__in=pending_invoice_order_ids).distinct().order_by('-create_time')[:list_limit]
    ]
    issued_invoice_order_ids = invoices.values_list('order_id', flat=True)
    issued_invoice_orders = [
        _order_payload(order, viewer=request.user)
        for order in related_orders.filter(id__in=issued_invoice_order_ids).distinct().order_by('-create_time')[:list_limit]
    ]

    is_accounting = ROLE_ACCOUNTING in set(_roles(request.user))
    accounting_risk_orders = []
    accounting_risk_counts = {'invoice_overdue': 0, 'payment_overdue': 0}
    if is_accounting:
        accounting_risk_orders, accounting_risk_counts = _accounting_finance_risks(
            related_orders,
            request.user,
        )
        risk_orders = accounting_risk_orders
        risk_counts = {
            'urgent': 0,
            'overdue': 0,
            'rejected': 0,
            **accounting_risk_counts,
        }
        risk_total = len(accounting_risk_orders)
    else:
        risk_orders_scope = related_orders.exclude(
            order_status__in=[LabOrder.Status.INVOICED_CLOSED, LabOrder.Status.CANCELLED]
        ).filter(
            Q(remark__icontains='加急')
            | Q(expect_delivery_time__lt=timezone.now())
            | Q(order_status=LabOrder.Status.REVIEW_REJECTED)
        ).order_by('expect_delivery_time', '-create_time')
        risk_orders = [_order_payload(order, viewer=request.user) for order in risk_orders_scope[:list_limit]]
        risk_counts = {
            'urgent': related_orders.filter(remark__icontains='加急').exclude(
                order_status__in=[LabOrder.Status.INVOICED_CLOSED, LabOrder.Status.CANCELLED]
            ).count(),
            'overdue': related_orders.filter(
                expect_delivery_time__lt=timezone.now()
            ).exclude(
                order_status__in=[LabOrder.Status.INVOICED_CLOSED, LabOrder.Status.CANCELLED]
            ).count(),
            'rejected': related_orders.filter(order_status=LabOrder.Status.REVIEW_REJECTED).count(),
        }
        risk_total = len(risk_orders)

    data = {
        'company': COMPANY_NAME,
        'system': SYSTEM_NAME,
        'metrics': {
            'orders': related_orders.count(),
            'active_orders': active_related_orders.count(),
            # The dashboard table is order-based, so count distinct orders,
            # not parallel experiment records.
            'running_experiments': Experiment.objects.filter(
                order__in=related_orders,
                test_status=Experiment.Status.RUNNING,
            ).values('order_id').distinct().count(),
            'pending_reports': pending_reports.count(),
            'change_requests': ChangeRequest.objects.filter(order__in=related_orders).exclude(
                change_status=ChangeRequest.Status.APPLIED
            ).values('order_id').distinct().count(),
        },
        'risk_mode': 'accounting' if is_accounting else 'delivery',
        'risk_counts': risk_counts,
        'risk_total': risk_total,
        'payload_limits': {
            'list_limit': list_limit,
            'workflow_events': 120,
            'note': 'Dashboard returns limited recent rows; use dedicated paginated APIs for full history in future iterations.',
        },
        'status_counts': {
            item['order_status']: item['count']
            for item in related_orders.values('order_status').annotate(count=Count('id'))
        },
        'mode_counts': {
            item['execution_mode']: item['count']
            for item in related_orders.values('execution_mode').annotate(count=Count('id'))
        },
        'recent_orders': recent_orders,
        'risk_orders': accounting_risk_orders[:list_limit] if is_accounting else risk_orders,
        'order_groups': {
            'orders': all_orders[:list_limit],
            'active_orders': active_orders[:list_limit],
            'running_experiments': running_orders[:list_limit],
            'pending_reports': pending_report_orders[:list_limit],
            'change_requests': change_orders[:list_limit],
            'finance_orders': finance_orders[:list_limit],
            'preinvoice_orders': preinvoice_orders,
            'pending_invoice_orders': pending_invoice_orders,
            'issued_invoice_orders': issued_invoice_orders,
        },
        'labs': {
            'laboratory': _laboratory_payload(related_orders, request.user),
        },
        'outsource_orders': outsource_orders[:list_limit],
        'schedules': [_schedule_payload(schedule) for schedule in _limit_queryset(schedules, list_limit)],
        'samples': [_sample_payload(sample) for sample in _limit_queryset(samples, list_limit)],
        'changes': [_change_payload(change) for change in _limit_queryset(changes, list_limit)],
        'reviews': [_review_payload(review) for review in _limit_queryset(reviews, list_limit)],
        'workflow_events': [_workflow_payload(event) for event in workflow_events],
        'test_standards': [_standard_payload(standard) for standard in test_standards],
        'routing_options': {
            'laboratory_managers': _all_lab_manager_options(),
        } if _has_any_role(request.user, ROLE_GENERAL_MANAGER) else {
            'laboratory_managers': [],
        },
        'pending_reports': [_report_payload(report) for report in _limit_queryset(pending_reports.order_by('-create_time'), list_limit)],
        'finance': {
            'preinvoice_candidates': [
                _pending_preinvoice_payload(order)
                for order in preinvoice_candidate_orders[:list_limit]
            ],
            'pending_invoices': [_pending_final_invoice_payload(report) for report in _limit_queryset(pending_invoice_reports, list_limit)],
            'issued_invoices': [_invoice_payload(invoice, request.user) for invoice in _limit_queryset(invoices, list_limit)],
            'payment_orders': payment_orders,
        },
        'roles': _roles(request.user),
    }
    return JsonResponse(data, json_dumps_params={'ensure_ascii': False})
