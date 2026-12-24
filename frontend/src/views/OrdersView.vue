<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Download, UploadFilled } from '@element-plus/icons-vue'
import type { UploadFile, UploadFiles, UploadRawFile, UploadUserFile } from 'element-plus'
import OrderTable from '../components/OrderTable.vue'
import OrderSnapshot from '../components/OrderSnapshot.vue'
import { createOrder, exportSalesManagerOrders, fetchOrderDetail, fetchSalesManagerOrders, workflowAction, type SalesOrderQuery } from '../services/api'
import { useSession } from '../stores/session'
import type { OrderItem, ReportItem } from '../types'

const session = useSession()
const route = useRoute()
const router = useRouter()
const dialogVisible = ref(false)
const submitting = ref(false)
const actionDialogVisible = ref(false)
const actionSubmitting = ref(false)
const activeAction = ref('')
const activeOrder = ref<OrderItem | null>(null)
const actionOrderLoading = ref(false)
const reportResultVisible = ref(false)
const generatedReport = ref<ReportItem | null>(null)
const actionForm = reactive<Record<string, unknown>>({})
const contractFileList = ref<UploadUserFile[]>([])
const outsourceContractFileList = ref<UploadUserFile[]>([])
const attachmentFileList = ref<UploadUserFile[]>([])
const reportFileList = ref<UploadUserFile[]>([])
const changeContractFileList = ref<UploadUserFile[]>([])
const form = reactive({
  contract_no: '',
  customer_name: '',
  contact_name: '',
  phone: '',
  project_name: '',
  test_requirements: '',
  test_method: '',
  test_standard: '',
  expected_sample_arrival: '',
  expected_delivery_date: '',
  quoted_amount: '',
  is_urgent: false,
  industry_category: 'other' as 'automotive' | 'military' | 'other',
  execution_attributes: ['autonomous'] as Array<'autonomous' | 'outsource'>,
  outsource_company: '',
  outsource_amount: '',
  entrust_order_no: '',
  undertaking_amount: '',
  outsource_experiment_start_time: '',
  outsource_experiment_end_time: '',
})

const isOutsourceSelected = computed(() => form.execution_attributes.includes('outsource'))

const acceptedFilePattern = /\.(doc|docx|pdf|jpe?g|png)$/i
const maxFileSize = 20 * 1024 * 1024
const maxTotalFileSize = 40 * 1024 * 1024

function validateSelectedFile(file: UploadFile) {
  const raw = file.raw
  if (!raw || !acceptedFilePattern.test(file.name)) {
    ElMessage.error(`${file.name} 格式不支持，仅允许 Word、PDF、JPG、PNG`)
    return false
  }
  if (raw.size > maxFileSize) {
    ElMessage.error(`${file.name} 超过 20MB，请压缩后重新上传`)
    return false
  }
  return true
}

function handleContractChange(file: UploadFile, files: UploadFiles) {
  contractFileList.value = validateSelectedFile(file) ? files : files.filter((item) => item.uid !== file.uid)
}

function handleAttachmentChange(file: UploadFile, files: UploadFiles) {
  attachmentFileList.value = validateSelectedFile(file) ? files : files.filter((item) => item.uid !== file.uid)
}

function handleOutsourceContractChange(file: UploadFile, files: UploadFiles) {
  outsourceContractFileList.value = validateSelectedFile(file) ? files : files.filter((item) => item.uid !== file.uid)
}

function rawFiles(files: UploadUserFile[]) {
  return files.map((file) => file.raw).filter((file): file is UploadRawFile => Boolean(file))
}

const isSalesManager = computed(() => ['销售经理', '商务部', '市场部部长'].some(role => (session.state.user.roles || []).includes(role)))
const isSales = computed(() => ['销售', '商务部'].some(role => (session.state.user.roles || []).includes(role)))
const canExportOrders = computed(() => isSalesManager.value || isSales.value || ['副总经理', '总经办', '市场部部长', '商务部员工'].some(role => (session.state.user.roles || []).includes(role)))
const canChangeOrderAmount = computed(() => !['实验室负责人', '实验室操作员', '实验操作员', '商务部员工'].some(role => (session.state.user.roles || []).includes(role)))
const managerOrders = ref<OrderItem[]>([])
const managerOrderTotal = ref(0)
const managerOrdersLoading = ref(false)
const managerOrdersError = ref('')
const managerOrderQuery = reactive<SalesOrderQuery>({ keyword: '', page: 1, page_size: 10 })
const managerFilterOptions = ref<Record<string, unknown>>({})
const orders = computed(() => managerOrders.value)
const isTechnicalReviewer = computed(() => !session.state.user.is_chairman && (session.state.user.roles || []).includes('常务副总经理'))
const routingOptions = computed(() => session.state.dashboard?.routing_options)
const allLabManagers = computed(() => routingOptions.value?.laboratory_managers || [])
const leadManagerOptions = computed(() => {
  const selectedIds = new Set([
    Number(actionForm.laboratory_manager_id || 0),
    Number(actionForm.outsource_owner_id || 0),
  ])
  return allLabManagers.value.filter((manager) => selectedIds.has(manager.id))
})

async function loadManagerOrders(query = managerOrderQuery) {
  Object.assign(managerOrderQuery, query)
  managerOrdersLoading.value = true
  try {
    const result = await fetchSalesManagerOrders(managerOrderQuery)
    managerOrders.value = result.items
    managerOrderTotal.value = result.total
    managerFilterOptions.value = result.filter_options || {}
    managerOrdersError.value = ''
  } catch (error) {
    managerOrdersError.value = error instanceof Error ? error.message : '销售订单加载失败'
    ElMessage.error(managerOrdersError.value)
  } finally {
    managerOrdersLoading.value = false
  }
}

async function exportSalesOrders() {
  try {
    await exportSalesManagerOrders(managerOrderQuery)
    ElMessage.success(isSalesManager.value ? '全部销售订单 Excel 已生成' : '我的全部订单 Excel 已生成')
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '导出失败')
  }
}

onMounted(async () => {
  const order = String(route.query.order || '')
  await loadManagerOrders(order ? { ...managerOrderQuery, keyword: order, page: 1 } : managerOrderQuery)
  const action = String(route.query.action || '')
  if (order && action) {
    const target = managerOrders.value.find((item) => item.order_no === order)
    if (target) openWorkflow(action, target)
  }
})

function hasExecutionRoute(route: string) {
  return Array.isArray(actionForm.execution_routes) && actionForm.execution_routes.includes(route)
}

const actionTitleMap: Record<string, string> = {
  review_pass: '评审通过',
  route_assignment: '路径与主责分配',
  review_reject: '评审驳回',
  order_update: '修改订单并重新提交',
  contract_supplement: '补填合同编号',
  order_dates_update: '修改预计日期',
  order_cancel: '退单',
  create_change: '填写更改单',
  schedule_assign: '排期分配',
  process_change: '处理变更',
  start_test: '开始试验',
  end_test: '实验结束',
  submit_test: '提交实验结果',
  outsource_result: '委外试验结果回传',
  issue_report: '上传检测报告',
}

function openWorkflow(action: string, order: OrderItem) {
  if (action === 'route_assignment' && !order.business_review_passed) {
    void ElMessageBox.alert('商务评审未完成，无法进行路径与主责分配', '无法进行路径与主责分配', {
      type: 'warning',
      confirmButtonText: '知道了',
    })
    return
  }
  if (action === 'start_report_review' || action.startsWith('report_')) {
    void router.push({ name: 'reports', query: { order: order.order_no, action } })
    return
  }
  if (action === 'invoice_create') {
    void router.push({ name: 'finance', query: { order: order.order_no, action } })
    return
  }
  activeAction.value = action
  activeOrder.value = order
  Object.keys(actionForm).forEach((key) => delete actionForm[key])
  Object.assign(actionForm, {
    customer_name: order.customer,
    contract_no: order.contract_no || '',
    contact_name: order.contact || '',
    phone: order.phone || '',
    project_name: order.project_name,
    test_demand: order.test_demand || '',
    test_method: order.test_method || '',
    test_standard: order.test_standard || '',
    quoted_amount: order.total_quote || '',
    reason: '',
    reject_reason: '',
    biz_quote_detail: '',
    execution_routes: [] as string[],
    laboratory_manager_id: undefined,
    outsource_owner_id: undefined,
    lead_lab_manager_id: undefined,
    laboratory_task: order.test_demand || '',
    outsource_task: order.test_demand || '',
    note: '',
    change_scene: action === 'create_change' && order.status_key === 4 ? 2 : 1,
    change_content: '',
    new_test_demand: order.test_demand || '',
    new_quoted_amount: order.total_quote || '',
    test_type: 1,
    plan_start_time: '',
    plan_end_time: '',
    outsource_factory: '',
    outsource_price: '',
    outsource_cycle: '',
    test_item_list: order.test_demand || '',
    test_standard: order.test_standard || '',
    test_raw_data: '',
    test_conclusion_temp: '',
    result_status: '',
    test_start_time: '',
    test_end_time: '',
    report_no: '',
    final_conclusion: '',
  })
  reportFileList.value = []
  changeContractFileList.value = []
  actionDialogVisible.value = true
  void loadWorkflowOrder(order.order_no)
}

async function loadWorkflowOrder(orderNo: string) {
  actionOrderLoading.value = true
  try {
    activeOrder.value = await fetchOrderDetail(orderNo)
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '订单详情读取失败')
  } finally {
    actionOrderLoading.value = false
  }
}

async function submitWorkflow() {
  if (!activeOrder.value || !activeAction.value) return
  if ((activeAction.value === 'end_test' || activeAction.value === 'outsource_result') && !actionForm.result_status) {
    ElMessage.warning('请选择实验结果')
    return
  }
  if (activeAction.value === 'issue_report') {
    if (!String(actionForm.report_no || '').trim()) {
      ElMessage.warning('请填写报告编号')
      return
    }
  }
  if (activeAction.value === 'contract_supplement' && !String(actionForm.contract_no || '').trim()) {
    ElMessage.warning('请填写合同编号')
    return
  }
  if (activeAction.value === 'order_dates_update' && !String(actionForm.expected_sample_arrival || '').trim()) {
    ElMessage.warning('预计样品到达时间不能为空')
    return
  }
  actionSubmitting.value = true
  try {
    const result = await workflowAction({
      action: activeAction.value,
      order_no: activeOrder.value.order_no,
      expected_update_time: activeOrder.value.updated_at,
      ...actionForm,
      report_files: reportFileList.value.map((item) => item.raw).filter((file): file is File => Boolean(file)),
      contract_files: changeContractFileList.value.map((item) => item.raw).filter((file): file is File => Boolean(file)),
    })
    if (activeAction.value === 'issue_report' && result.report) {
      generatedReport.value = result.report
      reportResultVisible.value = true
      ElMessage.success(result.report.has_file ? '检测报告已上传并提交销售初审' : '检测报告信息已提交销售初审')
    } else {
      ElMessage.success(result.message || '流程操作已完成')
    }
    actionDialogVisible.value = false
    await session.refreshDashboard()
    await loadManagerOrders()
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '流程操作失败')
  } finally {
    actionSubmitting.value = false
  }
}

function downloadGeneratedReport() {
  if (generatedReport.value?.download_url) window.location.assign(generatedReport.value.download_url)
}

function openReportCenter() {
  reportResultVisible.value = false
  void router.push('/reports')
}

async function submit() {
  if (!form.customer_name.trim() || !form.project_name.trim() || !form.test_requirements.trim() || !form.expected_sample_arrival) {
    ElMessage.warning('下单信息有缺失，请补全')
    return
  }
  const quotedAmount = Number(form.quoted_amount)
  if (!form.quoted_amount.trim() || !Number.isFinite(quotedAmount) || quotedAmount <= 0) {
    ElMessage.warning('报价金额必须大于 0')
    return
  }
  if (form.execution_attributes.length === 0) {
    ElMessage.warning('下单信息有缺失，请补全')
    return
  }
  if (isOutsourceSelected.value) {
    if (form.outsource_amount && Number(form.outsource_amount) <= 0) {
      ElMessage.warning('委外金额必须大于 0')
      return
    }
    if (form.undertaking_amount && Number(form.undertaking_amount) <= 0) {
      ElMessage.warning('承接金额必须大于 0')
      return
    }
    if ((form.outsource_experiment_start_time && !form.outsource_experiment_end_time)
      || (!form.outsource_experiment_start_time && form.outsource_experiment_end_time)) {
      ElMessage.warning('委外实验起止时间需要同时填写')
      return
    }
    if (form.outsource_experiment_start_time && form.outsource_experiment_end_time
      && new Date(form.outsource_experiment_end_time) <= new Date(form.outsource_experiment_start_time)) {
      ElMessage.warning('委外实验结束时间必须晚于开始时间')
      return
    }
    if (rawFiles(outsourceContractFileList.value).length > 1) {
      ElMessage.warning('下单信息有缺失，请补全')
      return
    }
  }
  const selectedFiles = [
    ...rawFiles(contractFileList.value),
    ...(isOutsourceSelected.value ? rawFiles(outsourceContractFileList.value) : []),
    ...rawFiles(attachmentFileList.value),
  ]
  if (selectedFiles.reduce((total, file) => total + file.size, 0) > maxTotalFileSize) {
    ElMessage.warning('下单信息有缺失，请补全')
    return
  }
  submitting.value = true
  try {
    await createOrder({
      ...form,
      contract_files: rawFiles(contractFileList.value),
      outsource_contract_files: isOutsourceSelected.value ? rawFiles(outsourceContractFileList.value) : [],
      attachment_files: rawFiles(attachmentFileList.value),
    })
    ElMessage.success('订单已提交，等待商务技术评审')
    dialogVisible.value = false
    Object.assign(form, {
      contract_no: '',
      customer_name: '',
      contact_name: '',
      phone: '',
      project_name: '',
      test_requirements: '',
      test_method: '',
      test_standard: '',
      expected_sample_arrival: '',
      expected_delivery_date: '',
      quoted_amount: '',
      is_urgent: false,
      industry_category: 'other',
      execution_attributes: ['autonomous'],
      outsource_company: '',
      outsource_amount: '',
      entrust_order_no: '',
      undertaking_amount: '',
      outsource_experiment_start_time: '',
      outsource_experiment_end_time: '',
    })
    contractFileList.value = []
    outsourceContractFileList.value = []
    attachmentFileList.value = []
    await session.refreshDashboard()
    await loadManagerOrders()
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '提交失败')
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <div class="page-stack">
    <div class="page-toolbar">
      <div>
        <h2>订单管理</h2>
        <p>按当前角色显示可查看订单；销售可从这里发起新订单。</p>
      </div>
      <div class="toolbar-actions">
        <el-button v-if="managerOrdersError" type="warning" plain @click="loadManagerOrders()">重新加载</el-button>
        <el-button v-if="canExportOrders" type="primary" plain :icon="Download" @click="exportSalesOrders">
          {{ isSalesManager ? '导出全部销售订单' : '导出我的全部订单' }}
        </el-button>
        <el-button v-if="session.canCreateOrder.value" type="primary" @click="dialogVisible = true">销售下单</el-button>
      </div>
    </div>

    <OrderTable
      :orders="orders"
      :user="session.state.user"
      remote
      :total="managerOrderTotal"
      :loading="managerOrdersLoading"
      :error="managerOrdersError"
      :filter-options="managerFilterOptions"
      @query="loadManagerOrders"
      @workflow="openWorkflow"
      @retry="loadManagerOrders()"
    />

    <el-dialog v-model="dialogVisible" title="销售下单" width="min(960px, 94vw)">
      <el-form label-position="top" class="form-grid">
        <el-form-item label="客户名称" required><el-input v-model="form.customer_name" /></el-form-item>
        <el-form-item label="合同编号"><el-input v-model="form.contract_no" placeholder="选填，填写销售合同编号" /></el-form-item>
        <el-form-item label="联系人"><el-input v-model="form.contact_name" /></el-form-item>
        <el-form-item label="联系电话"><el-input v-model="form.phone" /></el-form-item>
        <el-form-item label="项目名称" required><el-input v-model="form.project_name" /></el-form-item>
        <el-form-item label="预计样品到达" required><el-date-picker v-model="form.expected_sample_arrival" value-format="YYYY-MM-DD" type="date" /></el-form-item>
        <el-form-item label="预计交付日期"><el-date-picker v-model="form.expected_delivery_date" value-format="YYYY-MM-DD" type="date" /></el-form-item>
        <el-form-item label="报价金额" required><el-input v-model="form.quoted_amount" type="number" min="0.01" step="0.01" placeholder="请输入大于 0 的报价金额" /></el-form-item>
        <el-form-item label="行业属性" required>
          <el-select v-model="form.industry_category" placeholder="请选择行业属性">
            <el-option label="汽车" value="automotive" />
            <el-option label="军工" value="military" />
            <el-option label="其他" value="other" />
          </el-select>
        </el-form-item>
        <el-form-item label="加急"><el-switch v-model="form.is_urgent" /></el-form-item>
        <el-form-item label="订单执行属性" required>
          <el-checkbox-group v-model="form.execution_attributes">
            <el-checkbox value="autonomous">自主</el-checkbox>
            <el-checkbox value="outsource">委外</el-checkbox>
          </el-checkbox-group>
          <div class="field-help">可单选，也可同时选择自主与委外。</div>
        </el-form-item>
        <section v-if="isOutsourceSelected" class="form-wide outsource-intake-section" aria-labelledby="outsource-intake-title">
          <div class="outsource-intake-heading">
            <div>
              <span>OUTSOURCE INTAKE</span>
              <h3 id="outsource-intake-title">委外订单资料</h3>
            </div>
            <el-tag type="info" effect="plain">可由委外负责人后补</el-tag>
          </div>
          <div class="field-help form-wide">委外公司、金额、委托单号、承接金额、实验时间和委外合同均可在订单创建后由委外负责人补充。</div>
          <div class="form-grid">
            <el-form-item label="委外公司">
              <el-input v-model="form.outsource_company" placeholder="填写实际承接试验的委外公司" />
            </el-form-item>
            <el-form-item label="委托单号">
              <el-input v-model="form.entrust_order_no" placeholder="填写对外委托业务单号" />
            </el-form-item>
            <el-form-item label="委外金额">
              <el-input v-model="form.outsource_amount" type="number" min="0" placeholder="支付给委外公司的成本" />
            </el-form-item>
            <el-form-item label="承接金额">
              <el-input v-model="form.undertaking_amount" type="number" min="0" placeholder="向客户承接的项目金额" />
            </el-form-item>
            <el-form-item label="实验开始时间">
              <el-date-picker
                v-model="form.outsource_experiment_start_time"
                type="datetime"
                value-format="YYYY-MM-DD HH:mm"
                placeholder="选择计划开始时间"
              />
            </el-form-item>
            <el-form-item label="实验结束时间">
              <el-date-picker
                v-model="form.outsource_experiment_end_time"
                type="datetime"
                value-format="YYYY-MM-DD HH:mm"
                placeholder="选择计划结束时间"
              />
            </el-form-item>
            <div class="form-wide order-upload-panel outsource-contract-upload">
              <div class="upload-panel-heading">
                <strong>委外合同</strong>
                <span>可后补，最多 1 份</span>
              </div>
              <el-upload
                v-model:file-list="outsourceContractFileList"
                :auto-upload="false"
                :limit="1"
                accept=".doc,.docx,.pdf,.jpg,.jpeg,.png"
                :on-change="handleOutsourceContractChange"
              >
                <el-button :icon="UploadFilled" type="danger" plain>上传委外合同</el-button>
                <template #tip><div class="el-upload__tip">支持 Word、PDF、JPG、PNG，单文件不超过 20MB</div></template>
              </el-upload>
            </div>
          </div>
        </section>
        <el-form-item label="试验需求" class="form-wide" required><el-input v-model="form.test_requirements" type="textarea" :rows="4" /></el-form-item>
        <el-form-item label="测试方法" class="form-wide">
          <el-input v-model="form.test_method" type="textarea" :rows="3" placeholder="填写客户指定的试验方法、实施步骤或方法文件编号" />
        </el-form-item>
        <el-form-item label="测试标准" class="form-wide">
          <el-input v-model="form.test_standard" type="textarea" :rows="3" placeholder="填写适用的国标、行标、企标或客户标准编号" />
        </el-form-item>
        <div class="form-wide order-upload-grid">
          <div class="order-upload-panel">
            <div class="upload-panel-heading">
              <strong>合同文件</strong>
              <span>最多 1 份</span>
            </div>
            <el-upload
              v-model:file-list="contractFileList"
              :auto-upload="false"
              :limit="1"
              accept=".doc,.docx,.pdf,.jpg,.jpeg,.png"
              :on-change="handleContractChange"
            >
              <el-button :icon="UploadFilled">上传合同</el-button>
              <template #tip><div class="el-upload__tip">支持 Word、PDF、JPG、PNG，单文件不超过 20MB</div></template>
            </el-upload>
          </div>
          <div class="order-upload-panel">
            <div class="upload-panel-heading">
              <strong>业务附件</strong>
              <span>最多 10 份</span>
            </div>
            <el-upload
              v-model:file-list="attachmentFileList"
              :auto-upload="false"
              :limit="10"
              multiple
              accept=".doc,.docx,.pdf,.jpg,.jpeg,.png"
              :on-change="handleAttachmentChange"
            >
              <el-button :icon="UploadFilled">上传附件</el-button>
              <template #tip><div class="el-upload__tip">支持 Word、PDF、JPG、PNG；单文件 20MB，全部文件合计 40MB</div></template>
            </el-upload>
          </div>
        </div>
      </el-form>
      <template #footer>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="submitting" @click="submit">提交订单</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="actionDialogVisible" :title="actionTitleMap[activeAction] || '流程操作'" width="min(960px, 94vw)">
      <OrderSnapshot
        :order="activeOrder"
        :loading="actionOrderLoading"
        :title="activeAction === 'review_pass' || activeAction === 'review_reject' ? '待评审订单信息' : '流程订单信息'"
      />
      <el-form label-position="top" class="form-grid action-form">
        <template v-if="activeAction === 'review_pass' || activeAction === 'review_reject'">
          <el-form-item :label="isTechnicalReviewer ? '技术评审说明' : '商务报价/评审说明'" class="form-wide"><el-input v-model="actionForm.biz_quote_detail" type="textarea" :rows="3" /></el-form-item>
          <template v-if="activeAction === 'review_pass' && isTechnicalReviewer && activeOrder?.workflow_version === 2">
            <el-form-item label="执行路径" class="form-wide">
              <el-checkbox-group v-model="actionForm.execution_routes">
                <el-checkbox value="laboratory">实验室</el-checkbox>
                <el-checkbox value="outsource">外部委外</el-checkbox>
              </el-checkbox-group>
              <div class="field-help">可多选；全部委外订单也可以在技术评审时拆分为“自主 + 委外”混合路径。</div>
            </el-form-item>
            <template v-if="hasExecutionRoute('laboratory')">
              <el-form-item label="实验室负责人">
                <el-select v-model="actionForm.laboratory_manager_id" placeholder="选择负责人">
                  <el-option v-for="manager in allLabManagers" :key="manager.id" :label="manager.name" :value="manager.id" />
                </el-select>
              </el-form-item>
              <el-form-item label="实验室任务"><el-input v-model="actionForm.laboratory_task" /></el-form-item>
            </template>
            <template v-if="hasExecutionRoute('outsource')">
              <el-form-item label="委外管理负责人">
                <el-select v-model="actionForm.outsource_owner_id" placeholder="选择内部负责人">
                  <el-option v-for="manager in allLabManagers" :key="manager.id" :label="manager.name" :value="manager.id" />
                </el-select>
              </el-form-item>
              <el-form-item label="委外任务"><el-input v-model="actionForm.outsource_task" /></el-form-item>
            </template>
            <el-form-item label="主责实验室负责人" class="form-wide">
              <el-select v-model="actionForm.lead_lab_manager_id" placeholder="从上述已分配负责人中选择">
                <el-option v-for="manager in leadManagerOptions" :key="manager.id" :label="manager.name" :value="manager.id" />
              </el-select>
              <div class="field-help">全部执行路径完成后，实验室员工可提交报告信息；检测报告文件可选择上传。</div>
            </el-form-item>
          </template>
          <el-form-item v-if="activeAction === 'review_reject'" label="驳回原因" class="form-wide"><el-input v-model="actionForm.reject_reason" type="textarea" :rows="3" /></el-form-item>
        </template>

        <template v-else-if="activeAction === 'route_assignment'">
          <el-alert
            class="form-wide"
            title="商务与技术评审均已通过后，才能生成执行路径并进入实施准备。"
            type="info"
            :closable="false"
            show-icon
          />
          <el-form-item label="执行路径" class="form-wide">
            <el-checkbox-group v-model="actionForm.execution_routes">
              <el-checkbox value="laboratory">实验室</el-checkbox>
              <el-checkbox value="outsource">外部委外</el-checkbox>
            </el-checkbox-group>
          </el-form-item>
          <template v-if="hasExecutionRoute('laboratory')">
            <el-form-item label="实验室负责人">
              <el-select v-model="actionForm.laboratory_manager_id" placeholder="选择负责人">
                <el-option v-for="manager in allLabManagers" :key="manager.id" :label="manager.name" :value="manager.id" />
              </el-select>
            </el-form-item>
            <el-form-item label="实验室任务"><el-input v-model="actionForm.laboratory_task" /></el-form-item>
          </template>
          <template v-if="hasExecutionRoute('outsource')">
            <el-form-item label="委外管理负责人">
              <el-select v-model="actionForm.outsource_owner_id" placeholder="选择内部负责人">
                <el-option v-for="manager in allLabManagers" :key="manager.id" :label="manager.name" :value="manager.id" />
              </el-select>
            </el-form-item>
            <el-form-item label="委外任务"><el-input v-model="actionForm.outsource_task" /></el-form-item>
          </template>
          <el-form-item label="主责实验室负责人" class="form-wide">
            <el-select v-model="actionForm.lead_lab_manager_id" placeholder="从上述已分配负责人中选择">
              <el-option v-for="manager in leadManagerOptions" :key="manager.id" :label="manager.name" :value="manager.id" />
            </el-select>
          </el-form-item>
        </template>

        <template v-else-if="activeAction === 'order_update'">
          <el-form-item label="客户名称"><el-input v-model="actionForm.customer_name" /></el-form-item>
          <el-form-item label="联系人"><el-input v-model="actionForm.contact_name" /></el-form-item>
          <el-form-item label="电话"><el-input v-model="actionForm.phone" /></el-form-item>
          <el-form-item label="项目名称"><el-input v-model="actionForm.project_name" /></el-form-item>
          <el-form-item label="报价"><el-input v-model="actionForm.quoted_amount" type="number" /></el-form-item>
          <el-form-item label="试验需求" class="form-wide"><el-input v-model="actionForm.test_demand" type="textarea" :rows="4" /></el-form-item>
          <el-form-item label="测试方法" class="form-wide"><el-input v-model="actionForm.test_method" type="textarea" :rows="3" /></el-form-item>
          <el-form-item label="测试标准" class="form-wide"><el-input v-model="actionForm.test_standard" type="textarea" :rows="3" /></el-form-item>
        </template>

        <template v-else-if="activeAction === 'contract_supplement'">
          <el-form-item label="合同编号" required class="form-wide">
            <el-input v-model="actionForm.contract_no" placeholder="请输入合同编号；保存后将锁定，如需修改请提交更改单" />
          </el-form-item>
          <div class="field-help form-wide">合同编号只允许补填一次，不会触发重新评审。</div>
        </template>

        <template v-else-if="activeAction === 'order_dates_update'">
          <el-form-item label="预计样品到达" required>
            <el-date-picker v-model="actionForm.expected_sample_arrival" value-format="YYYY-MM-DD" type="date" />
          </el-form-item>
          <el-form-item label="预计交付日期">
            <el-date-picker v-model="actionForm.expected_delivery_date" value-format="YYYY-MM-DD" type="date" />
          </el-form-item>
          <div class="field-help form-wide">仅更新预计日期，不改变实际到样、排期或实验记录，也不会重新触发评审。</div>
        </template>

        <template v-else-if="activeAction === 'order_cancel'">
          <el-form-item label="退单原因" class="form-wide"><el-input v-model="actionForm.reason" type="textarea" :rows="3" /></el-form-item>
        </template>

        <template v-else-if="activeAction === 'create_change'">
          <el-form-item label="变更场景">
            <el-select v-model="actionForm.change_scene">
              <el-option label="样品到货前变更" :value="1" />
              <el-option label="试验过程中变更" :value="2" />
            </el-select>
          </el-form-item>
          <el-form-item label="变更后需求" class="form-wide"><el-input v-model="actionForm.new_test_demand" type="textarea" :rows="3" /></el-form-item>
          <el-form-item label="变更说明" class="form-wide"><el-input v-model="actionForm.change_content" type="textarea" :rows="3" /></el-form-item>
          <el-form-item v-if="canChangeOrderAmount" label="变更后报价金额" required>
            <el-input v-model="actionForm.new_quoted_amount" type="number" min="0.01" step="0.01" placeholder="请输入大于 0 的报价金额" />
            <div class="field-help">修改金额会记录原金额、新金额、操作人和时间；不能低于已开票或已回款金额。</div>
          </el-form-item>
          <el-form-item label="上传/更新合同" class="form-wide">
            <el-upload v-model:file-list="changeContractFileList" :auto-upload="false" :limit="1" accept=".doc,.docx,.pdf,.jpg,.jpeg,.png">
              <el-button type="primary" plain>选择合同文件</el-button>
              <template #tip><div class="el-upload__tip">可补上传或替换当前合同；只保留最新合同文件，历史操作会记录在订单流程日志中。支持 Word、PDF、JPG、PNG，单文件不超过 20MB。</div></template>
            </el-upload>
          </el-form-item>
        </template>

        <template v-else-if="activeAction === 'schedule_assign'">
          <el-form-item label="执行路径">
            <el-select v-model="actionForm.test_type">
              <el-option label="实验室" :value="1" />
              <el-option label="外部委外" :value="3" />
            </el-select>
          </el-form-item>
          <el-form-item label="计划开始"><el-date-picker v-model="actionForm.plan_start_time" value-format="YYYY-MM-DD" type="date" /></el-form-item>
          <el-form-item label="计划结束"><el-date-picker v-model="actionForm.plan_end_time" value-format="YYYY-MM-DD" type="date" /></el-form-item>
          <el-form-item label="委外厂家"><el-input v-model="actionForm.outsource_factory" /></el-form-item>
          <el-form-item label="委外价格"><el-input v-model="actionForm.outsource_price" type="number" /></el-form-item>
          <el-form-item label="委外周期/天"><el-input v-model="actionForm.outsource_cycle" type="number" /></el-form-item>
        </template>

        <template v-else-if="activeAction === 'process_change'">
          <el-form-item label="调整后开始"><el-date-picker v-model="actionForm.plan_start_time" value-format="YYYY-MM-DD" type="date" /></el-form-item>
          <el-form-item label="调整后结束"><el-date-picker v-model="actionForm.plan_end_time" value-format="YYYY-MM-DD" type="date" /></el-form-item>
        </template>

        <template v-else-if="activeAction === 'start_test'">
          <el-form-item label="试验项目" class="form-wide"><el-input v-model="actionForm.test_item_list" disabled type="textarea" :rows="3" /></el-form-item>
        </template>

        <template v-else-if="activeAction === 'end_test'">
          <el-form-item label="实验结果" class="form-wide" required>
            <el-radio-group v-model="actionForm.result_status">
              <el-radio-button value="pass">合格</el-radio-button>
              <el-radio-button value="fail">不合格</el-radio-button>
              <el-radio-button value="abnormal">异常</el-radio-button>
              <el-radio-button value="retest">待复测</el-radio-button>
            </el-radio-group>
          </el-form-item>
          <el-form-item label="原始检测数据" class="form-wide"><el-input v-model="actionForm.test_raw_data" type="textarea" :rows="4" /></el-form-item>
          <el-form-item label="实验结论" class="form-wide"><el-input v-model="actionForm.test_conclusion_temp" type="textarea" :rows="3" /></el-form-item>
          <el-alert class="form-wide" title="本操作只结束实验并保存结果，之后仍需点击“提交结果”" type="info" :closable="false" show-icon />
        </template>

        <template v-else-if="activeAction === 'submit_test'">
          <el-alert
            class="form-wide"
            title="确认正式提交实验结果"
            type="warning"
            :closable="false"
            description="全部执行路径都提交结果后，订单才会进入待出报告。"
            show-icon
          />
        </template>

        <template v-else-if="activeAction === 'outsource_result'">
          <el-form-item label="委外试验项目" class="form-wide"><el-input v-model="actionForm.test_item_list" type="textarea" :rows="3" /></el-form-item>
          <el-form-item label="执行标准"><el-input v-model="actionForm.test_standard" placeholder="例如：委外厂家报告编号 / 执行标准" /></el-form-item>
          <el-form-item label="委外开始时间"><el-date-picker v-model="actionForm.test_start_time" value-format="YYYY-MM-DD" type="date" /></el-form-item>
          <el-form-item label="委外完成时间"><el-date-picker v-model="actionForm.test_end_time" value-format="YYYY-MM-DD" type="date" /></el-form-item>
          <el-form-item label="实验结果" class="form-wide" required>
            <el-radio-group v-model="actionForm.result_status">
              <el-radio-button value="pass">合格</el-radio-button>
              <el-radio-button value="fail">不合格</el-radio-button>
              <el-radio-button value="abnormal">异常</el-radio-button>
              <el-radio-button value="retest">待复测</el-radio-button>
            </el-radio-group>
          </el-form-item>
          <el-form-item label="委外原始数据 / 回传摘要" class="form-wide"><el-input v-model="actionForm.test_raw_data" type="textarea" :rows="4" /></el-form-item>
          <el-form-item label="委外实验结论" class="form-wide"><el-input v-model="actionForm.test_conclusion_temp" type="textarea" :rows="3" /></el-form-item>
          <el-alert class="form-wide" title="回传并结束委外实验后，仍需点击“提交结果”" type="info" :closable="false" show-icon />
        </template>

        <template v-else-if="activeAction === 'issue_report'">
          <el-form-item label="报告编号" required>
            <el-input v-model="actionForm.report_no" placeholder="请填写报告编号" />
            <div class="field-help">报告编号由实验室员工填写，必须唯一。</div>
          </el-form-item>
          <el-form-item label="检测报告文件（可选）" class="form-wide">
            <el-upload v-model:file-list="reportFileList" :auto-upload="false" :limit="1" accept=".pdf,.doc,.docx">
              <el-button type="primary" plain>上传检测报告</el-button>
              <template #tip><div class="el-upload__tip">支持 PDF、Word，单文件不超过 20MB。</div></template>
            </el-upload>
          </el-form-item>
          <el-form-item label="最终结论" class="form-wide"><el-input v-model="actionForm.final_conclusion" type="textarea" :rows="4" /></el-form-item>
        </template>
      </el-form>
      <template #footer>
        <el-button @click="actionDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="actionSubmitting" @click="submitWorkflow">确认执行</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="reportResultVisible" title="检测报告已提交" width="min(520px, 92vw)">
      <el-result icon="success" :title="generatedReport?.has_file ? '检测报告上传成功' : '检测报告信息提交成功'" sub-title="报告信息已保存，并已提交销售初审。">
        <template #extra>
          <div v-if="generatedReport" class="generated-report-summary">
            <el-descriptions :column="1" border>
              <el-descriptions-item label="报告编号">{{ generatedReport.report_no }}</el-descriptions-item>
              <el-descriptions-item label="当前状态">{{ generatedReport.status }}</el-descriptions-item>
              <el-descriptions-item label="提交时间">{{ generatedReport.generated_at }}</el-descriptions-item>
            </el-descriptions>
            <div class="dialog-result-actions">
              <el-button type="primary" :icon="Download" @click="downloadGeneratedReport">下载报告</el-button>
              <el-button @click="openReportCenter">查看报告任务</el-button>
            </div>
          </div>
        </template>
      </el-result>
    </el-dialog>
  </div>
</template>
