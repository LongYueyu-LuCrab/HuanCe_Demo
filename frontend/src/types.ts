export type User = {
  authenticated: boolean
  id?: number
  username?: string
  display_name?: string
  email?: string
  roles?: string[]
  is_chairman?: boolean
  is_staff?: boolean
  is_superuser?: boolean
  lab_name?: string
  lab_position?: string
}

export type OrderItem = {
  order_no: string
  contract_no?: string
  is_outsource: boolean
  customer: string
  contact?: string
  phone?: string
  project_name: string
  industry_category: 'automotive' | 'military' | 'other'
  industry_label: string
  test_demand?: string
  test_method?: string
  test_standard?: string
  status: string
  status_key: number
  execution_mode: string
  execution_attributes: string[]
  outsource_info: OutsourceRequirementItem | null
  workflow_version: number
  workflow_label: string
  lead_lab_manager: string
  lead_lab_manager_username: string
  all_routes_scheduled: boolean
  expected_sample_arrival: string
  expected_delivery_date: string
  total_quote?: string
  is_urgent: boolean
  finance_risk_type?: 'invoice_overdue' | 'payment_overdue'
  finance_risk_anchor_date?: string
  finance_risk_due_date?: string
  finance_risk_days_overdue?: number
  sales_owner?: string
  sales_owner_username?: string
  created_at?: string
  updated_at?: string
  remark?: string
  can_view_contracts: boolean
  can_view_amounts: boolean
  documents: OrderDocumentItem[]
  latest_report_no?: string
  latest_report_status?: string
  latest_report_status_key?: number | null
  business_review_passed?: boolean
  technical_review_passed?: boolean
  workflow_action_keys?: string[]
  sample_records?: SampleLifecycleItem[]
  experiment_records?: ExperimentLifecycleItem[]
  report_records?: ReportItem[]
  schedule_records?: ScheduleItem[]
  workflow_progress?: WorkflowProgress
}

export type OutsourceRequirementItem = {
  outsource_company: string
  outsource_amount: string
  entrust_order_no: string
  undertaking_amount: string
  experiment_start_time: string
  experiment_end_time: string
  created_by: string
  created_at: string
}

export type WorkflowStepState = 'completed' | 'current' | 'pending' | 'rejected' | 'terminated'

export type WorkflowStepItem = {
  key: string
  sequence: number
  phase: 'intake' | 'preparation' | 'execution' | 'approval'
  phase_title: string
  title: string
  owner: string
  state: WorkflowStepState
  state_label: string
  detail: string
  time: string
}

export type WorkflowProgress = {
  summary: string
  current_step: string
  completed_steps: number
  total_steps: number
  preinvoice_count: number
  preinvoice_total: string
  steps: WorkflowStepItem[]
}

export type OrderDocumentItem = {
  id: number
  type: 'contract' | 'outsource_contract' | 'attachment'
  type_label: string
  name: string
  size: number
  sha256?: string
  download_url: string
}

export type ScheduleItem = {
  id: number
  order_no: string
  is_outsource: boolean
  customer: string
  project_name: string
  status: string
  status_key: number
  order_status?: string
  order_status_key?: number
  order_is_closed?: boolean
  test_type: string
  start_time: string
  end_time: string
  is_scheduled: boolean
  scheduled_at: string
  scheduled_by: string
  schedule_status: string
  schedule_status_key: number
  lab_manager: string
  lab_manager_username: string
  device_id: number | null
  device_code: string
  device_name: string
  is_lead: boolean
  sample_arrived: boolean
  sample_arrival_status: string
  sample_arrived_at: string
  expected_sample_arrival: string
  sample_outbound_at: string
  sample_status: string
  sample_photos: SamplePhotoItem[]
  experiment_status: string
  execution_state: 'schedule' | 'sample' | 'running' | 'result_pending' | 'completed' | 'outsource' | 'ready'
  experiment_result_key: string
  experiment_result: string
  experiment_conclusion: string
  experiment_raw_data: string
  latest_report_no?: string
  latest_report_status?: string
  latest_report_status_key?: number | null
  experiment_started_at: string
  experiment_ended_at: string
  experiment_operator: string
  workflow_version: number
  remark: string
}

export type SamplePhotoItem = {
  id: number
  name: string
  size: number
  url: string
}

export type SampleLifecycleItem = {
  schedule_id: number
  sample_no: string
  test_type: string
  task_name: string
  expected_arrive_time: string
  actual_arrive_time: string
  outbound_time: string
  sample_status: string
  registered_by: string
  outbound_by: string
  photos: SamplePhotoItem[]
}

export type ExperimentLifecycleItem = {
  schedule_id: number
  test_type: string
  task_name: string
  status: string
  result_key: string
  result: string
  started_at: string
  ended_at: string
  operator: string
  raw_data: string
  conclusion: string
}

export type TestStandardItem = {
  id: number
  industry: string
  standard_code: string
  standard_name: string
  description: string
  is_active: boolean
}

export type SampleItem = {
  sample_no: string
  order_no: string
  is_outsource: boolean
  customer: string
  project_name: string
  sample_name: string
  sample_spec: string
  sample_count: number
  storage_condition: string
  expected_arrive_time: string
  actual_arrive_time: string
  outbound_time: string
  sample_status: string
  test_type: string
  quality_user: string
  outbound_by: string
  photos: SamplePhotoItem[]
}

export type ChangeItem = {
  order_no: string
  is_outsource: boolean
  customer: string
  project_name: string
  scene: string
  status: string
  content: string
  change_user: string
  change_time: string
}

export type ReviewItem = {
  order_no: string
  is_outsource: boolean
  customer: string
  project_name: string
  biz_user: string
  tech_user: string
  result: string
  tech_feasible: string
  reject_reason: string
  review_time: string
}

export type WorkflowEventItem = {
  order_no: string
  is_outsource: boolean
  customer: string
  project_name: string
  actor: string
  event_type: string
  from_status: string
  to_status: string
  note: string
  action_code: string
  schedule_id: number | null
  change_data: Record<string, { label: string; before: string; after: string }>
  change_summary: string
  create_time: string
}

export type LabDevice = {
  id: number
  device_code: string
  name: string
  lab_name: string
  model_spec: string
  capability: string
  status_key: number
  status: string
  configured_status: string
  remark: string
  available: boolean
  unavailable_reason: string
  order_no: string
  is_outsource: boolean
  project_name: string
  end_time: string
  future_orders: ScheduleItem[]
}

export type LabView = {
  name: string
  devices: LabDevice[]
  orders: ScheduleItem[]
}

export type ReportItem = {
  id: number
  report_no: string
  order_no: string
  is_outsource: boolean
  customer: string
  project_name: string
  status: string
  status_key: number
  conclusion: string
  remake_count: number
  quality_user: string
  report_type: 'formal' | 'draft' | 'data_only'
  report_type_label: string
  generated_at: string
  has_file: boolean
  download_url: string
}

export type InvoiceItem = {
  invoice_no?: string
  order_no: string
  is_outsource: boolean
  report_no: string
  customer: string
  project_name: string
  invoice_amount: string
  invoice_stage: 'pre_order' | 'pre_review' | 'pre_experiment' | 'final'
  invoice_stage_label: string
  order_total: string
  invoiced_total: string
  remaining_amount: string
  invoice_type: string
  invoice_date: string
  pay_status: string
  paid_total: string
  payment_remaining_total: string
  payment_status: string
  payment_count: number
  payments: PaymentRecord[]
  finish_status: string
  record_status: 'valid' | 'voided'
  record_status_label: string
  finance_user: string
  can_void: boolean
  voided_by: string
  voided_at: string
  void_reason: string
  experiment_result_status: string
}

export type PaymentRecord = {
  id: number
  order_no: string
  amount: string
  payment_date: string
  accounting_user: string
  remark: string
  created_at: string
}

export type PaymentOrderItem = {
  order_no: string
  customer: string
  project_name: string
  order_status: string
  order_status_key: number
  order_total: string
  paid_total: string
  remaining_total: string
  payment_status: string
  payment_count: number
  payments: PaymentRecord[]
}

export type Dashboard = {
  company: string
  system: string
  metrics: Record<string, number>
  payload_limits?: {
    list_limit: number
    workflow_events: number
    note: string
  }
  roles: string[]
  risk_counts?: {
    urgent: number
    overdue: number
    rejected: number
    invoice_overdue?: number
    payment_overdue?: number
  }
  risk_mode?: 'delivery' | 'accounting'
  risk_total?: number
  risk_orders?: OrderItem[]
  recent_orders: OrderItem[]
  order_groups: Record<string, OrderItem[]>
  labs: {
    laboratory: LabView
  }
  outsource_orders: OrderItem[]
  schedules: ScheduleItem[]
  samples: SampleItem[]
  changes: ChangeItem[]
  reviews: ReviewItem[]
  workflow_events: WorkflowEventItem[]
  test_standards: TestStandardItem[]
  routing_options: {
    laboratory_managers: UserOption[]
  }
  pending_reports: ReportItem[]
  finance: {
    preinvoice_candidates: InvoiceItem[]
    pending_invoices: InvoiceItem[]
    issued_invoices: InvoiceItem[]
    payment_orders: PaymentOrderItem[]
  }
}

export type UserOption = {
  id: number
  username: string
  name: string
}

export type MenuItem = {
  key: string
  label: string
  path: string
  icon?: string
}

export type MenuGroup = {
  title: string
  items: MenuItem[]
}
