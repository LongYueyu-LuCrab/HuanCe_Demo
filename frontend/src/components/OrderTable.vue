<script setup lang="ts">
import { computed, ref } from 'vue'
import { ElMessage } from 'element-plus'
import OrderSnapshot from './OrderSnapshot.vue'
import InlineErrorState from './InlineErrorState.vue'
import OutsourceBadge from './OutsourceBadge.vue'
import StatusBadge from './StatusBadge.vue'
import AdvancedOrderFilter from './AdvancedOrderFilter.vue'
import { fetchOrderDetail } from '../services/api'
import { useSession } from '../stores/session'
import type { OrderItem, User } from '../types'

const props = defineProps<{
  orders: OrderItem[]
  title?: string
  subtitle?: string
  user?: User
  remote?: boolean
  total?: number
  loading?: boolean
  error?: string
  filterOptions?: any
}>()

const emit = defineEmits<{
  workflow: [action: string, order: OrderItem]
  query: [query: Record<string, unknown>]
  retry: []
}>()

const keyword = ref('')
const advancedFilters = ref<Record<string, unknown>>({})
const page = ref(1)
const pageSize = ref(10)
const selectedOrder = ref<OrderItem | null>(null)
const drawerVisible = ref(false)
const orderLoading = ref(false)

const filteredOrders = computed(() => {
  if (props.remote) return props.orders
  const filters = advancedFilters.value
  const value = keyword.value.trim().toLowerCase()
  return props.orders.filter((order) => {
    const matchesKeyword = !value || [
      order.order_no,
      order.contract_no,
      order.customer,
      order.contact,
      order.phone,
      order.project_name,
      order.industry_label,
      order.test_demand,
      order.test_method,
      order.test_standard,
      order.lead_lab_manager,
      order.status,
      order.execution_mode,
      ...(order.execution_attributes || []),
      ...(order.documents || []).map((document) => document.name),
      order.expected_delivery_date,
      order.sales_owner,
    ]
      .filter(Boolean)
      .join(' ')
      .toLowerCase()
      .includes(value)
    const matchesStatus = !filters.order_status || String(order.status_key) === String(filters.order_status)
    const matchesAttribute = !filters.execution_attribute || (filters.execution_attribute === 'autonomous' ? order.execution_attributes.includes('自主') : order.execution_attributes.includes('委外'))
    const matchesUrgent = !filters.urgent || (filters.urgent === '1' ? order.is_urgent : !order.is_urgent)
    return matchesKeyword && matchesStatus && matchesAttribute && matchesUrgent
  })
})

const effectiveFilterOptions = computed(() => {
  if (props.filterOptions) return props.filterOptions
  const statuses = Array.from(new Map(props.orders.map((item) => [item.status_key, item.status])).entries()).map(([value, label]) => ({ value, label }))
  const attributes = Array.from(new Set(props.orders.flatMap((item) => item.execution_attributes))).map((value) => ({ value: value === '自主' ? 'autonomous' : 'outsource', label: value }))
  return { statuses, execution_attributes: attributes, urgent: props.orders.some((item) => item.is_urgent) }
})

const pagedOrders = computed(() => {
  if (props.remote) return filteredOrders.value
  const start = (page.value - 1) * pageSize.value
  return filteredOrders.value.slice(start, start + pageSize.value)
})

function resetPage() {
  page.value = 1
  if (props.remote) emitQuery()
}

function emitQuery() {
  emit('query', { ...advancedFilters.value, keyword: keyword.value.trim(), page: page.value, page_size: pageSize.value })
}

function applyFilters(value: Record<string, unknown>) {
  advancedFilters.value = value
  keyword.value = String(value.keyword || '')
  page.value = 1
  if (props.remote) emitQuery()
}

function resetFilters() {
  advancedFilters.value = {}
  keyword.value = ''
  page.value = 1
  if (props.remote) emitQuery()
}

function handlePageChange() {
  if (props.remote) emitQuery()
}

function handleSizeChange() {
  page.value = 1
  if (props.remote) emitQuery()
}

async function openOrder(order: OrderItem) {
  selectedOrder.value = order
  drawerVisible.value = true
  orderLoading.value = true
  try {
    selectedOrder.value = await fetchOrderDetail(order.order_no)
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '订单详情读取失败')
  } finally {
    orderLoading.value = false
  }
}

async function navigateOrder(orderNo: string) {
  const order = props.orders.find((item) => item.order_no === orderNo)
  if (order) await openOrder(order)
}

async function refreshSelectedOrder() {
  if (!selectedOrder.value) return
  await openOrder(selectedOrder.value)
}

const session = useSession()
const effectiveUser = computed(() => props.user || session.state.user)
const roleSet = computed(() => new Set(effectiveUser.value.roles || []))
const isChairman = computed(() => Boolean(effectiveUser.value.is_chairman))
const effectiveRoles = computed(() => new Set(effectiveUser.value.roles || []))
const isLabAccount = computed(() => ['实验室负责人', '实验室操作员', '实验操作员', '商务部'].some((role) => effectiveRoles.value.has(role)))
const isSalesRole = computed(() => ['销售', '销售经理', '商务部'].some((role) => effectiveRoles.value.has(role)))
const isFinanceRole = computed(() => effectiveRoles.value.has('会计'))
const isManagementRole = computed(() => Boolean(
  effectiveUser.value.is_chairman
  || ['常务副总经理', '副总经理', '总经办', '市场部部长', '商务部员工'].some((role) => effectiveRoles.value.has(role)),
))

function hasRole(role: string) {
  return isChairman.value || roleSet.value.has(role) || (role === '销售' && roleSet.value.has('商务部'))
}

function actionsFor(order: OrderItem) {
  const actions: Array<{ key: string; label: string; type?: 'primary' | 'danger' | 'warning' | 'success' }> = []
  const canSalesOperate = hasRole('销售') && (!roleSet.value.has('商务部') || isChairman.value || order.sales_owner_username === effectiveUser.value.username)
  if (order.status_key === 1 && isChairman.value && !order.business_review_passed) {
    actions.push({ key: 'review_pass', label: '评审通过', type: 'success' })
    actions.push({ key: 'review_reject', label: '评审驳回', type: 'danger' })
  }
  if (order.status_key === 1 && roleSet.value.has('常务副总经理')) {
    if (!order.technical_review_passed) {
      actions.push({ key: 'review_pass', label: '评审通过', type: 'success' })
      actions.push({ key: 'review_reject', label: '评审驳回', type: 'danger' })
    }
    if (order.workflow_action_keys?.includes('route_assignment')) {
      actions.push({ key: 'route_assignment', label: '路径与主责分配', type: 'primary' })
    }
  }
  if ([1, 2].includes(order.status_key) && canSalesOperate) {
    actions.push({ key: 'order_update', label: '修改重提', type: 'primary' })
    actions.push({ key: 'order_cancel', label: '退单', type: 'danger' })
  }
  const canMaintainOrderMetadata = canSalesOperate && ![6, 7].includes(order.status_key)
  if (canMaintainOrderMetadata && !order.contract_no) {
    actions.push({ key: 'contract_supplement', label: '补填合同编号', type: 'primary' })
  }
  if (canMaintainOrderMetadata) {
    actions.push({ key: 'order_dates_update', label: '修改预计日期', type: 'primary' })
  }
  if (order.status_key === 3 && canSalesOperate) {
    actions.push({ key: 'create_change', label: '填写更改单', type: 'warning' })
  }
  if (order.workflow_version === 1 && [3, 4].includes(order.status_key) && hasRole('质量部')) {
    actions.push({ key: 'schedule_assign', label: '排期分配', type: 'primary' })
    actions.push({ key: 'process_change', label: '处理变更', type: 'warning' })
    if (order.execution_mode.includes('委外')) {
      actions.push({ key: 'outsource_result', label: '委外结果回传', type: 'success' })
      actions.push({ key: 'submit_test', label: '提交结果', type: 'success' })
    }
  }
  const canIssueLegacyReport = [5, 8].includes(order.status_key)
    && (order.latest_report_status_key == null || order.latest_report_status_key === 4)
  // V1 的历史流程仍由质量部提交，但统一使用“上传检测报告”入口，
  // 不再暗示系统会生成或套用报告模板。
  if (order.workflow_version === 1 && canIssueLegacyReport && roleSet.value.has('质量部')) {
    actions.push({ key: 'issue_report', label: '上传检测报告', type: 'primary' })
  }
  // 报告已进入审核节点时，订单列表也必须暴露对应角色的审核入口。
  // 报告工作台已有相同动作，这里只提供导航，不复制审核逻辑。
  if (order.status_key === 5 && order.latest_report_status_key === 2 && hasRole('销售')) {
    actions.push({ key: 'start_report_review', label: '开始初审', type: 'primary' })
  }
  if (order.status_key === 5 && order.latest_report_status_key === 3 && hasRole('常务副总经理')) {
    actions.push({ key: 'start_report_review', label: '开始终审', type: 'primary' })
  }
  const labActionKeys = Array.isArray(order.workflow_action_keys)
    ? new Set(order.workflow_action_keys)
    : null
  if (
    isFinanceRole.value
    && order.status_key === 5
    && order.latest_report_status_key === 5
    && labActionKeys?.has('invoice_create')
  ) {
    actions.push({ key: 'invoice_create', label: '最终总开票', type: 'primary' })
  }
  const canOperateLabTask = hasRole('实验室负责人') || roleSet.value.has('实验室操作员') || roleSet.value.has('实验操作员')
  if (order.workflow_version === 1 && [3, 4].includes(order.status_key) && canOperateLabTask) {
    if (!labActionKeys || labActionKeys.has('start_test')) actions.push({ key: 'start_test', label: '开始试验', type: 'primary' })
    if (!labActionKeys || labActionKeys.has('end_test')) actions.push({ key: 'end_test', label: '实验结束', type: 'warning' })
    if (!labActionKeys || labActionKeys.has('submit_test')) actions.push({ key: 'submit_test', label: '提交结果', type: 'success' })
    if (!labActionKeys || labActionKeys.has('create_change')) actions.push({ key: 'create_change', label: '试验中变更', type: 'warning' })
  }
  if (
    order.workflow_version === 2
    && order.execution_mode.includes('委外')
    && [3, 4, 9].includes(order.status_key)
    && canOperateLabTask
  ) {
    if (!labActionKeys || labActionKeys.has('outsource_result')) actions.push({ key: 'outsource_result', label: '委外结果回传', type: 'success' })
    if (!labActionKeys || labActionKeys.has('submit_test')) actions.push({ key: 'submit_test', label: '提交结果', type: 'success' })
  }
  if (
    order.workflow_version === 2
    && order.status_key === 9
    && !order.execution_mode.includes('委外')
    && canOperateLabTask
    && labActionKeys?.has('submit_test')
  ) {
    actions.push({ key: 'submit_test', label: '提交结果', type: 'success' })
  }
  if (
    order.workflow_version === 2
    && [5, 8].includes(order.status_key)
    && canOperateLabTask
    && (order.latest_report_status_key == null || order.latest_report_status_key === 4)
  ) {
    actions.push({ key: 'issue_report', label: '上传检测报告', type: 'primary' })
  }
  return actions
}
</script>

<template>
  <el-card shadow="never" class="hc-card order-table-card">
    <template #header>
      <div class="card-heading">
        <div>
          <h2>{{ title || '订单列表' }}</h2>
          <p>{{ subtitle || '按订单号、客户、项目、状态检索，并查看订单详情。' }}</p>
        </div>
        <AdvancedOrderFilter kind="orders" :model-value="advancedFilters" :options="effectiveFilterOptions" @apply="applyFilters" @reset="resetFilters" />
      </div>
    </template>

    <InlineErrorState v-if="error" :message="error" @retry="emit('retry')" />
    <el-skeleton v-else-if="loading && !pagedOrders.length" :rows="6" animated class="table-skeleton" />
    <el-table v-else v-loading="loading" :data="pagedOrders" max-height="min(540px, calc(100vh - 300px))" empty-text="暂无匹配订单" @row-click="openOrder">
      <el-table-column prop="order_no" label="订单号" min-width="135">
        <template #default="{ row }">
          <span class="order-reference">
            <strong>{{ row.order_no }}</strong>
            <OutsourceBadge :visible="row.is_outsource" />
            <el-tag v-if="row.is_urgent" size="small" type="warning">加急</el-tag>
          </span>
        </template>
      </el-table-column>
      <el-table-column label="客户 / 项目" min-width="200">
        <template #default="{ row }">
          <div class="cell-main">{{ row.customer }}</div>
          <div class="cell-sub">{{ row.project_name }}</div>
        </template>
      </el-table-column>
      <el-table-column v-if="isSalesRole || isManagementRole" label="订单属性" min-width="110">
        <template #default="{ row }">
          <el-space wrap :size="6">
            <el-tag v-for="attribute in row.execution_attributes" :key="attribute" size="small" effect="plain">
              {{ attribute }}
            </el-tag>
          </el-space>
        </template>
      </el-table-column>
      <el-table-column v-if="!isFinanceRole" prop="execution_mode" label="路径" min-width="90" />
      <el-table-column prop="status" label="状态" min-width="180" class-name="order-status-column">
        <template #default="{ row }">
          <StatusBadge :label="row.status" />
        </template>
      </el-table-column>
      <el-table-column v-if="isSalesRole || isManagementRole" prop="expected_delivery_date" label="交付" min-width="100" />
      <el-table-column v-if="isSalesRole || isManagementRole" prop="sales_owner" label="销售" min-width="80" />
      <el-table-column label="流程操作" fixed="right" min-width="190">
        <template #default="{ row }">
          <div class="row-actions">
            <el-button size="small" plain @click.stop="openOrder(row)">订单详情</el-button>
            <el-button v-if="isLabAccount && row.workflow_version === 2 && [3, 4, 9].includes(row.status_key)" size="small" type="primary" plain @click.stop="openOrder(row)">排期 / 查看任务</el-button>
            <el-button
              v-for="action in actionsFor(row)"
              :key="action.key"
              size="small"
              :type="action.type || 'primary'"
              plain
              @click.stop="emit('workflow', action.key, row)"
            >
              {{ action.label }}
            </el-button>
            <span v-if="actionsFor(row).length === 0 && !(isLabAccount && row.workflow_version === 2 && [3, 4, 9].includes(row.status_key))" class="cell-sub">无可操作</span>
          </div>
        </template>
      </el-table-column>
    </el-table>

    <div class="table-footer">
      <span>共 {{ remote ? (total ?? 0) : filteredOrders.length }} 条</span>
      <el-pagination
        v-model:current-page="page"
        v-model:page-size="pageSize"
        :page-sizes="[10, 15, 20]"
        :total="remote ? (total ?? 0) : filteredOrders.length"
        layout="sizes, prev, pager, next"
        @current-change="handlePageChange"
        @size-change="handleSizeChange"
      />
    </div>
  </el-card>

  <el-drawer v-model="drawerVisible" title="订单详情" size="min(960px, 94vw)">
    <OrderSnapshot :order="selectedOrder" :order-sequence="pagedOrders.map((order) => order.order_no)" :loading="orderLoading" title="完整订单信息" @navigate-order="navigateOrder" @workflow-completed="refreshSelectedOrder" />
  </el-drawer>
</template>
