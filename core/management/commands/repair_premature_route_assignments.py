import json

from django.core.management.base import BaseCommand
from django.db import transaction

from core.models import LabOrder
from core.views import _current_review_flags


class Command(BaseCommand):
    help = '扫描并修复商务评审未完成却已生成执行路径的 V2 订单'

    def add_arguments(self, parser):
        parser.add_argument(
            '--apply',
            action='store_true',
            help='实际修复订单；不传时只扫描，不写入数据库',
        )

    def _candidates(self):
        advanced_statuses = {
            LabOrder.Status.SCHEDULING,
            LabOrder.Status.TESTING,
            LabOrder.Status.RESULT_PENDING,
            LabOrder.Status.TEST_FINISHED,
            LabOrder.Status.REPORT_REVIEW,
            LabOrder.Status.INVOICED_CLOSED,
        }
        for order in LabOrder.objects.filter(
            workflow_version=LabOrder.WorkflowVersion.LAB_DIRECT,
        ).prefetch_related('reviews', 'schedules'):
            business_passed, technical_passed = _current_review_flags(order)
            schedules = list(order.schedules.all())
            if not technical_passed or business_passed:
                continue
            if not schedules and order.order_status not in advanced_statuses:
                continue
            active_schedules = [
                schedule for schedule in schedules
                if schedule.samples.exists() or schedule.experiments.exists()
            ]
            yield order, schedules, active_schedules

    @staticmethod
    def _row(order, schedules, active_schedules):
        return {
            'order_no': order.order_no,
            'status': order.order_status,
            'status_label': order.get_order_status_display(),
            'schedule_ids': [schedule.id for schedule in schedules],
            'active_schedule_ids': [schedule.id for schedule in active_schedules],
            'action': 'blocked_active_execution' if active_schedules else 'rollback_to_pending_review',
        }

    def handle(self, *args, **options):
        candidates = list(self._candidates())
        rows = [self._row(*candidate) for candidate in candidates]
        if not options['apply']:
            self.stdout.write(json.dumps({
                'mode': 'dry_run',
                'count': len(rows),
                'candidates': rows,
            }, ensure_ascii=False))
            return

        repaired = []
        blocked = []
        with transaction.atomic():
            for order, schedules, active_schedules in candidates:
                row = self._row(order, schedules, active_schedules)
                if active_schedules:
                    blocked.append(row)
                    continue
                deleted_count, _ = order.schedules.filter(
                    samples__isnull=True,
                    experiments__isnull=True,
                ).delete()
                order.lead_lab_manager = None
                order.execution_mode = LabOrder.ExecutionMode.MIXED
                order.save(update_fields=['lead_lab_manager', 'execution_mode', 'update_time'])
                order.mark_status(
                    LabOrder.Status.PENDING_REVIEW,
                    note='数据修复：商务评审未完成，撤销提前生成的执行路径，退回待评审。',
                )
                row['deleted_schedule_count'] = deleted_count
                repaired.append(row)

        self.stdout.write(json.dumps({
            'mode': 'apply',
            'repaired_count': len(repaired),
            'blocked_count': len(blocked),
            'repaired': repaired,
            'blocked': blocked,
        }, ensure_ascii=False))
