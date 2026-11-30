<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { getMetricCards, getRoleDisplayText } from '../permissions'
import OrderTable from '../components/OrderTable.vue'
import { useSession } from '../stores/session'

const session = useSession()
const router = useRouter()
const activeMetric = ref('')

const cards = computed(() => getMetricCards(session.state.user, session.state.dashboard))
const selectedKey = computed(() => activeMetric.value || cards.value[0]?.key || 'orders')
const orders = computed(() => session.state.dashboard?.order_groups?.[selectedKey.value] ?? [])
const selectedLabel = computed(() => cards.value.find((card) => card.key === selectedKey.value)?.label || '相关订单')
const roleText = computed(() => getRoleDisplayText(session.state.user))
const isAccounting = computed(() => (session.state.user.roles || []).includes('会计'))
const priorityOrders = computed(() => {
  if (isAccounting.value) return riskOrders.value.slice(0, 5)
  const source = session.state.dashboard?.recent_orders ?? orders.value
  const unique = new Map(source.map((order) => [order.order_no, order]))
  return [...unique.values()]
    .sort((left, right) => {
      if (left.is_urgent !== right.is_urgent) return left.is_urgent ? -1 : 1
      return String(left.expected_delivery_date || '').localeCompare(String(right.expected_delivery_date || ''))
    })
    .slice(0, 5)
})

const riskOrders = computed(() => session.state.dashboard?.risk_orders ?? [])
const riskMode = computed(() => session.state.dashboard?.risk_mode || (isAccounting.value ? 'accounting' : 'delivery'))
const riskCounts = computed(() => session.state.dashboard?.risk_counts ?? {
  urgent: 0,
  overdue: 0,
  rejected: 0,
  invoice_overdue: 0,
  payment_overdue: 0,
})
const riskTotal = computed(() => session.state.dashboard?.risk_total ?? riskOrders.value.length)
type RiskFilter = 'all' | 'urgent' | 'overdue' | 'rejected' | 'invoice_overdue' | 'payment_overdue'
const riskFilter = ref<RiskFilter>('all')
const riskPage = ref(1)
const riskPageSize = 6
const filteredRiskOrders = computed(() => {
  if (riskFilter.value === 'all') return riskOrders.value
  return riskOrders.value.filter((order) => {
    if (riskMode.value === 'accounting') return order.finance_risk_type === riskFilter.value
    if (riskFilter.value === 'urgent') return order.is_urgent
    if (riskFilter.value === 'overdue') return Boolean(order.expected_delivery_date && new Date(`${order.expected_delivery_date}T23:59:59`).getTime() < Date.now())
    return order.status === '评审驳回'
  })
})
const riskPageCount = computed(() => Math.max(1, Math.ceil(filteredRiskOrders.value.length / riskPageSize)))
const pagedRiskOrders = computed(() => {
  const start = (riskPage.value - 1) * riskPageSize
  return filteredRiskOrders.value.slice(start, start + riskPageSize)
})
const roleFocus = computed(() => {
  const roles = session.state.user.roles || []
  if (roles.includes('会计')) return { title: '财务工作台', subtitle: '先核对待开票、回款和异常金额，减少结算滞留。' }
  if (roles.includes('实验室负责人') || roles.includes('实验室操作员') || roles.includes('实验操作员')) return { title: '实验执行工作台', subtitle: '先处理排期、样品和待提交结果，保持实验路径连续。' }
  if (roles.includes('常务副总经理') || session.state.user.is_chairman) return { title: '经营风险工作台', subtitle: '先关注交付风险、审核瓶颈和跨实验室未完成路径。' }
  if (roles.includes('报告审核') || roles.includes('质量部')) return { title: '质量交付工作台', subtitle: '先处理报告、变更和可能影响交付的订单。' }
  if (roles.includes('商务部')) return { title: '商务协同工作台', subtitle: '先处理评审、路径分配、排期和即将交付订单。' }
  if (roles.includes('商务部员工')) return { title: '订单查看工作台', subtitle: '查看订单状态和基础信息，跟进订单流转。' }
  if (roles.some((role) => ['副总经理', '总经办', '市场部部长'].includes(role))) return { title: '经营查看工作台', subtitle: '查看全量订单、合同和业务数据。' }
  return { title: '业务协同工作台', subtitle: '从待处理订单到报告交付，先处理当前岗位最紧急的任务。' }
})

function priorityReason(order: (typeof priorityOrders.value)[number]) {
  if (isAccounting.value) return riskReason(order)
  if (order.is_urgent) return '加急订单，需要优先推进'
  if (order.expected_delivery_date) return `交付日期 ${order.expected_delivery_date}`
  return '等待当前流程节点处理'
}

function riskReason(order: (typeof riskOrders.value)[number]) {
  if (riskMode.value === 'accounting') {
    if (order.finance_risk_type === 'invoice_overdue') return `报告终审 ${order.finance_risk_anchor_date}，超过15天未开票`
    return `最终开票 ${order.finance_risk_anchor_date}，超过3个月未回款`
  }
  if (order.is_urgent) return '加急订单'
  if (order.status === '评审驳回') return '评审驳回，等待修改或退单'
  return `已超过预计交付 ${order.expected_delivery_date}`
}

function riskAge(order: (typeof riskOrders.value)[number]) {
  if (riskMode.value === 'accounting') return `已逾期 ${order.finance_risk_days_overdue || 1} 天`
  if (order.status === '评审驳回') return '等待业务修改或退单'
  if (!order.expected_delivery_date) return '需要优先推进'
  const due = new Date(`${order.expected_delivery_date}T00:00:00`).getTime()
  const days = Math.max(1, Math.ceil((Date.now() - due) / 86400000))
  return due < Date.now() ? `已逾期 ${days} 天` : '交付节点临近'
}

function changeRiskPage(offset: number) {
  riskPage.value = Math.min(riskPageCount.value, Math.max(1, riskPage.value + offset))
}

function setRiskFilter(filter: RiskFilter) {
  riskFilter.value = filter
  riskPage.value = 1
}

function selectMetric(key: string) {
  if (['preinvoice_orders', 'pending_invoice_orders', 'issued_invoice_orders'].includes(key)) {
    void router.push({ name: 'finance' })
    return
  }
  activeMetric.value = key
}

// Dashboard actions share the same workflow forms as the order management page.
// Route the selected action there so every visible action button has a real handler.
function openWorkflow(action: string, order: (typeof orders.value)[number]) {
  if (action === 'start_report_review' || action.startsWith('report_')) {
    void router.push({ name: 'reports', query: { order: order.order_no, action } })
    return
  }
  if (action === 'invoice_create') {
    void router.push({ name: 'finance', query: { order: order.order_no, action } })
    return
  }
  void router.push({ name: 'orders', query: { order: order.order_no, action } })
}

watch(riskOrders, () => {
  if (riskPage.value > riskPageCount.value) riskPage.value = riskPageCount.value
})
</script>

<template>
  <div class="page-stack">
    <section class="command-panel">
      <div>
        <p class="dashboard-context">{{ roleText }} · 今日工作台</p>
        <h2>{{ roleFocus.title }}</h2>
        <p>{{ roleFocus.subtitle }}</p>
      </div>
    </section>

    <section class="risk-workbench" aria-labelledby="risk-title">
      <div class="risk-workbench-heading">
        <div><span>{{ isAccounting ? '财务风险提醒' : '交付风险' }}</span><h3 id="risk-title">{{ isAccounting ? '先处理逾期开票和回款' : '先处理可能影响交付的订单' }}</h3></div>
        <button class="risk-total-button" :class="{ 'is-active': riskFilter === 'all' }" type="button" :aria-pressed="riskFilter === 'all'" @click="setRiskFilter('all')">
          <strong>{{ riskTotal }}</strong>
          <span>{{ isAccounting ? '条财务风险' : '条需要关注' }}</span>
        </button>
      </div>
      <div class="risk-counts">
        <template v-if="isAccounting">
          <button class="risk-filter-card" :class="{ 'is-active': riskFilter === 'invoice_overdue' }" type="button" :aria-pressed="riskFilter === 'invoice_overdue'" @click="setRiskFilter('invoice_overdue')"><strong>{{ riskCounts.invoice_overdue || 0 }}</strong><span>开票逾期</span></button>
          <button class="risk-filter-card" :class="{ 'is-active': riskFilter === 'payment_overdue' }" type="button" :aria-pressed="riskFilter === 'payment_overdue'" @click="setRiskFilter('payment_overdue')"><strong>{{ riskCounts.payment_overdue || 0 }}</strong><span>回款逾期</span></button>
        </template>
        <template v-else>
          <button class="risk-filter-card" :class="{ 'is-active': riskFilter === 'urgent' }" type="button" :aria-pressed="riskFilter === 'urgent'" @click="setRiskFilter('urgent')"><strong>{{ riskCounts.urgent }}</strong><span>加急订单</span></button>
          <button class="risk-filter-card" :class="{ 'is-active': riskFilter === 'overdue' }" type="button" :aria-pressed="riskFilter === 'overdue'" @click="setRiskFilter('overdue')"><strong>{{ riskCounts.overdue }}</strong><span>超过预计交付</span></button>
          <button class="risk-filter-card" :class="{ 'is-active': riskFilter === 'rejected' }" type="button" :aria-pressed="riskFilter === 'rejected'" @click="setRiskFilter('rejected')"><strong>{{ riskCounts.rejected }}</strong><span>评审驳回</span></button>
        </template>
      </div>
      <div v-if="filteredRiskOrders.length" class="risk-list-wrap">
        <div class="risk-list">
          <article v-for="order in pagedRiskOrders" :key="order.order_no">
            <div><strong>{{ order.order_no }}</strong><span>{{ order.customer }} · {{ order.status }}</span></div>
            <small>{{ riskReason(order) }} · {{ riskAge(order) }}</small>
            <router-link :to="{ name: 'orders', query: { order: order.order_no } }" class="risk-order-link">查看并处理</router-link>
          </article>
        </div>
        <div v-if="riskPageCount > 1" class="risk-pagination" aria-label="交付风险分页">
          <span>第 {{ riskPage }} / {{ riskPageCount }} 页</span>
          <el-button size="small" plain :disabled="riskPage === 1" @click="changeRiskPage(-1)">上一页</el-button>
          <el-button size="small" plain :disabled="riskPage === riskPageCount" @click="changeRiskPage(1)">下一页</el-button>
        </div>
      </div>
      <div v-else class="risk-empty">当前筛选条件下没有风险订单。</div>
    </section>

    <div class="metric-grid">
      <el-card
        v-for="card in cards"
        :key="`${card.key}-${card.label}`"
        shadow="never"
        :class="['metric-card', { active: selectedKey === card.key }]"
        role="button"
        tabindex="0"
        :aria-pressed="selectedKey === card.key"
        @click="selectMetric(card.key)"
        @keydown.enter.prevent="selectMetric(card.key)"
        @keydown.space.prevent="selectMetric(card.key)"
      >
        <span>{{ card.label }}</span>
          <strong :key="`${card.key}-${card.value}`" class="metric-value">{{ card.value }}</strong>
      </el-card>
    </div>

    <div class="workbench-grid">
      <OrderTable :orders="orders" :title="`${selectedLabel}明细`" subtitle="点击订单行查看客户、报价、交付、试验需求和当前流程状态。" @workflow="openWorkflow" />

      <aside class="priority-panel" aria-labelledby="priority-title">
        <div class="priority-panel-heading">
          <div>
            <p class="priority-label">优先关注</p>
            <h3 id="priority-title">{{ isAccounting ? '先处理这些财务事项' : '先处理这些订单' }}</h3>
          </div>
          <span>{{ priorityOrders.length }} 条</span>
        </div>
        <div v-if="priorityOrders.length" class="priority-list">
          <article v-for="order in priorityOrders" :key="order.order_no" class="priority-item">
            <div class="priority-item-topline">
              <strong>{{ order.order_no }}</strong>
              <span v-if="isAccounting" class="priority-urgent">{{ order.finance_risk_type === 'invoice_overdue' ? '开票逾期' : '回款逾期' }}</span>
              <span v-else-if="order.is_urgent" class="priority-urgent">加急</span>
            </div>
            <p>{{ order.customer }} · {{ order.status }}</p>
            <small>{{ priorityReason(order) }}</small>
            <router-link :to="{ name: 'orders', query: { order: order.order_no } }" class="priority-order-link">查看订单</router-link>
          </article>
        </div>
        <div v-else class="priority-empty">
          <strong>暂无优先订单</strong>
          <span>当前岗位没有需要额外关注的订单。</span>
        </div>
      </aside>
    </div>
  </div>
</template>
