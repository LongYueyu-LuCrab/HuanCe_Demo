<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import type { UploadUserFile } from 'element-plus'
import { useRoute, useRouter } from 'vue-router'
import ScheduleTable from '../components/ScheduleTable.vue'
import OrderSnapshot from '../components/OrderSnapshot.vue'
import OutsourceBadge from '../components/OutsourceBadge.vue'
import { fetchAvailableDevices, fetchLaboratoryOrders, fetchOrderDetail, workflowAction } from '../services/api'
import { useSession } from '../stores/session'
import type { LabDevice, OrderItem, ScheduleItem } from '../types'

const route = useRoute()
const router = useRouter()
const session = useSession()
const isBusinessDept = computed(() => (session.state.user.roles || []).includes('商务部'))
const labKey = computed(() => 'laboratory')
const lab = computed(() => session.state.dashboard?.labs?.[labKey.value])
const labOrders = ref<ScheduleItem[]>([])
const labOrdersError = ref('')
const dialogVisible = ref(false)
const submitting = ref(false)
const activeAction = ref('')
const activeOrderNo = ref('')
const activeSchedule = ref<ScheduleItem | null>(null)
const activeOrder = ref<OrderItem | null>(null)
const orderLoading = ref(false)
const detailDrawerVisible = ref(false)
const activeScheduleChangePending = computed(() => activeSchedule.value?.schedule_status_key === 2)
const availabilityLoading = ref(false)
const availableDevices = ref<LabDevice[]>([])
const samplePhotoFiles = ref<UploadUserFile[]>([])
const reportFiles = ref<UploadUserFile[]>([])
const changeContractFiles = ref<UploadUserFile[]>([])
const availabilityMessage = ref('')
let availabilityRequest = 0
let preferredDeviceId: number | undefined
const handledActionKey = ref('')
const form = reactive({
  change_scene: 2,
  change_content: '',
  new_test_demand: '',
  test_item_list: '',
  device_id: undefined as number | undefined,
  test_raw_data: '',
  test_conclusion_temp: '',
  result_status: '',
  plan_start_time: '',
  plan_end_time: '',
  outsource_factory: '',
  outsource_price: '',
  outsource_cycle: '',
  sample_arrived: false,
  test_start_time: '',
  test_end_time: '',
  report_no: '',
  final_conclusion: '',
})

const actionMeta = computed(() => {
  const map: Record<string, { title: string; stage: string; impact: string; button: string }> = {
    schedule_assign: { title: '确认排期 / 排台', stage: '路径准备 → 排期确认', impact: '提交后会记录计划日期、设备和样品状态。', button: '确认排期' },
    process_change: { title: '处理执行变更', stage: '执行中 → 变更待调整', impact: '提交后会记录变更内容，原排期需要重新确认。', button: '提交变更' },
    sample_arrival: { title: '办理样品入库', stage: '样品准备 → 样品已到', impact: '提交后记录实际入库时间和样品照片。', button: '确认入库' },
    start_test: { title: '开始试验', stage: '排期确认 → 实验执行', impact: '确认后进入实验执行节点。', button: '开始试验' },
    end_test: { title: '保存实验结果', stage: '实验执行 → 实验已结束', impact: '只保存本次结果，不会推进到报告流程。', button: '保存实验结果' },
    submit_test: { title: '提交实验结果', stage: '实验已结束 → 结果已提交', impact: '确认提交后，该执行路径才会计入订单完成判断。', button: '提交结果' },
    sample_outbound: { title: '办理样品出库', stage: '样品流转 → 样品出库', impact: '提交后使用服务器当前时间记录出库。', button: '确认出库' },
    outsource_result: { title: '回传委外结果', stage: '委外执行 → 实验已结束', impact: '保存委外结果后，仍需继续提交结果。', button: '保存委外结果' },
    issue_report: { title: '提交检测报告', stage: '结果已提交 → 报告审核', impact: '提交后报告信息进入后续审核节点，检测报告文件可选上传。', button: '提交报告' },
    create_change: { title: '发起试验中变更', stage: '实验执行 → 变更申请', impact: '提交后等待实验室重新确认执行安排。', button: '提交变更申请' },
  }
  return map[activeAction.value] || { title: '实验室任务操作', stage: '当前订单流程', impact: '请确认本次操作内容后提交。', button: '确认提交' }
})

async function loadLaboratoryOrders() {
  try {
    const data = await fetchLaboratoryOrders({ page: 1, page_size: 500 })
    labOrders.value = data.items
    labOrdersError.value = ''
    openRequestedAction()
  } catch (error) {
    labOrdersError.value = error instanceof Error ? error.message : '实验室订单读取失败'
  }
}

function openActionFromDetail(action: string, schedule: ScheduleItem) {
  detailDrawerVisible.value = false
  openWorkflow(action, schedule)
}

async function openRequestedAction() {
  const action = String(route.query.action || '')
  const scheduleId = Number(route.query.schedule || 0)
  const allowedActions = new Set(['schedule_assign', 'sample_arrival', 'process_change', 'start_test', 'end_test', 'submit_test'])
  const key = `${route.fullPath}:${scheduleId}:${action}`
  if (!scheduleId || !allowedActions.has(action) || handledActionKey.value === key) return
  handledActionKey.value = key
  try {
    // Resolve the requested order directly; it may be outside the loaded page.
    const order = await fetchOrderDetail(String(route.query.order || ''))
    if (route.fullPath + `:${scheduleId}:${action}` !== key) return
    const schedule = order.schedule_records?.find((item) => item.id === scheduleId)
    if (!schedule) throw new Error('未找到指定实验室任务，请刷新订单后重试')
    detailDrawerVisible.value = false
    openWorkflow(action, schedule)
    const { action: ignoredAction, schedule: ignoredSchedule, ...query } = route.query
    await router.replace({ query })
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '任务读取失败')
  } finally {
    handledActionKey.value = ''
  }
}

void loadLaboratoryOrders()
watch(() => route.fullPath, () => openRequestedAction())
async function loadOrderContext(orderNo: string) {
  activeOrder.value = null
  orderLoading.value = true
  try {
    activeOrder.value = await fetchOrderDetail(orderNo)
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '订单详情读取失败')
  } finally {
    orderLoading.value = false
  }
}

function openOrderDetail(schedule: ScheduleItem) {
  activeSchedule.value = schedule
  detailDrawerVisible.value = true
  void loadOrderContext(schedule.order_no)
}

function scheduleFromDetail() {
  if (!activeSchedule.value) return
  openActionFromDetail(activeScheduleChangePending.value ? 'process_change' : 'schedule_assign', activeSchedule.value)
}

function sampleArrivalFromDetail() {
  if (!activeSchedule.value) return
  openActionFromDetail('sample_arrival', activeSchedule.value)
}

function openWorkflow(action: string, schedule: ScheduleItem) {
  resetDeviceSelection()
  activeAction.value = action
  activeSchedule.value = schedule
  activeOrderNo.value = schedule.order_no
  availableDevices.value = []
  Object.assign(form, {
    change_scene: 2,
    change_content: '',
    new_test_demand: '',
    test_item_list: schedule.remark || schedule.project_name,
    device_id: schedule.device_id || undefined,
    test_raw_data: '',
    test_conclusion_temp: '',
    result_status: '',
    plan_start_time: schedule.start_time || '',
    plan_end_time: schedule.end_time || '',
    outsource_factory: '',
    outsource_price: '',
    outsource_cycle: '',
    sample_arrived: action === 'sample_arrival' ? true : schedule.sample_arrived,
    test_start_time: '',
    test_end_time: '',
    report_no: '',
    final_conclusion: '',
  })
  preferredDeviceId = form.device_id
  dialogVisible.value = true
  samplePhotoFiles.value = []
  reportFiles.value = []
  changeContractFiles.value = []
  void loadOrderContext(schedule.order_no)
  if ((action === 'schedule_assign' || action === 'process_change') && schedule.start_time && schedule.end_time && !schedule.test_type.includes('委外')) {
    void queryAvailableDevices()
  }
}

async function queryAvailableDevices() {
  if (!activeSchedule.value || !form.plan_start_time || !form.plan_end_time) {
    ElMessage.warning('请先选择计划开始和结束日期')
    return
  }
  if (form.plan_end_time < form.plan_start_time) return false
  const request = ++availabilityRequest
  preferredDeviceId = form.device_id ?? preferredDeviceId
  const candidateId = preferredDeviceId
  availabilityLoading.value = true
  availabilityMessage.value = ''
  try {
    const devices = await fetchAvailableDevices(activeSchedule.value.id, form.plan_start_time, form.plan_end_time)
    if (request !== availabilityRequest) return false
    availableDevices.value = devices
    availabilityMessage.value = devices.length ? `共 ${devices.length} 台设备，${devices.filter((item) => item.available).length} 台可用；不可用原因见设备选项。` : '当前实验室尚未配置设备，请先到设备管理添加设备。'
    const selected = devices.find((item) => item.id === candidateId)
    form.device_id = selected?.available ? selected.id : undefined
    if (candidateId && !selected?.available) {
      availabilityMessage.value += ` 原选设备${selected?.unavailable_reason ? '：' + selected.unavailable_reason : '当前不可用'}，请选择其他可用设备。`
    }
    return true
  } catch (error) {
    if (request !== availabilityRequest) return false
    availableDevices.value = []
    form.device_id = undefined
    availabilityMessage.value = error instanceof Error ? error.message : '设备可用性查询失败'
    ElMessage.error(availabilityMessage.value)
    return false
  } finally {
    if (request === availabilityRequest) availabilityLoading.value = false
  }
}

function resetDeviceSelection() {
  preferredDeviceId = undefined
  availabilityRequest++
  availabilityLoading.value = false
  availabilityMessage.value = ''
  availableDevices.value = []
  form.device_id = undefined
}

async function onPlanDatesChange() {
  const candidateId = form.device_id ?? preferredDeviceId
  resetDeviceSelection()
  preferredDeviceId = candidateId
  if (!activeSchedule.value?.test_type.includes('委外') && form.plan_start_time && form.plan_end_time
    && form.plan_end_time >= form.plan_start_time) {
    await queryAvailableDevices()
  }
}

async function submitWorkflow() {
  if (activeAction.value === 'schedule_assign' || activeAction.value === 'process_change') {
    if (!form.plan_start_time || !form.plan_end_time || form.plan_end_time < form.plan_start_time) {
      ElMessage.warning('请填写完整排期，结束日期不能早于开始日期')
      return
    }
    if (!activeSchedule.value?.test_type.includes('委外')) {
      // Revalidate the current dates, including edits committed by this click.
      if (!await queryAvailableDevices()) return
      if (!form.device_id) {
        ElMessage.warning('请选择一台当前日期可用的试验设备')
        return
      }
    }
  }
  if ((activeAction.value === 'end_test' || activeAction.value === 'outsource_result') && !form.result_status) {
    ElMessage.warning('请选择实验结果')
    return
  }
  if ((activeAction.value === 'schedule_assign' || activeAction.value === 'process_change')
    && !isBusinessDept.value && form.sample_arrived && (activeSchedule.value?.sample_photos.length || 0) === 0 && samplePhotoFiles.value.length === 0) {
    ElMessage.warning('选择“样品已到”时必须上传至少一张样品照片')
    return
  }
  if (activeAction.value === 'sample_arrival' && samplePhotoFiles.value.length === 0) {
    ElMessage.warning(activeSchedule.value?.sample_arrived ? '请至少上传一张补充样品图片' : '样品入库必须上传至少一张样品图片')
    return
  }
  if (activeAction.value === 'issue_report') {
    if (!String(form.report_no || '').trim()) {
      ElMessage.warning('请填写报告编号')
      return
    }
  }
  submitting.value = true
  try {
    await workflowAction({
      action: activeAction.value,
      order_no: activeOrderNo.value,
      expected_update_time: activeOrder.value?.updated_at,
      schedule_id: activeSchedule.value?.id,
      ...form,
      test_item_list: activeSchedule.value?.remark || form.test_item_list,
      sample_photos: samplePhotoFiles.value.map((item) => item.raw).filter((file): file is File => Boolean(file)),
      report_files: reportFiles.value.map((item) => item.raw).filter((file): file is File => Boolean(file)),
      contract_files: changeContractFiles.value.map((item) => item.raw).filter((file): file is File => Boolean(file)),
    })
    ElMessage.success('试验节点操作已完成')
    dialogVisible.value = false
    await session.refreshDashboard()
    await loadLaboratoryOrders()
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '操作失败')
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <div class="page-stack">
    <div class="page-toolbar">
      <div>
        <h2>{{ lab?.name }}</h2>
        <p>上半部分显示设备状态和未来排期，下半部分筛选实验室订单。</p>
      </div>
    </div>

    <div class="device-grid">
      <el-card v-for="device in lab?.devices ?? []" :key="device.name" shadow="never" class="device-card">
        <div class="device-head">
          <h3>{{ device.name }}</h3>
          <el-tag :type="device.status === '实验中' || device.status === '设备正常' ? 'success' : device.status === '维修中' ? 'warning' : 'danger'" effect="plain">{{ device.status }}</el-tag>
        </div>
        <p v-if="device.order_no" class="device-current order-reference">
          <span>{{ device.order_no }} / {{ device.project_name }}</span>
          <OutsourceBadge :visible="device.is_outsource" />
        </p>
        <p v-else class="device-current muted">当前无执行订单</p>
        <p class="cell-sub">预计结束：{{ device.end_time || '暂无' }}</p>
        <el-divider />
        <ul class="future-list">
          <li v-for="future in device.future_orders" :key="future.order_no">
            <span class="order-reference">
              <span>{{ future.order_no }}</span>
              <OutsourceBadge :visible="future.is_outsource" />
            </span>
            <small>{{ future.start_time || '待排' }} - {{ future.end_time || '待定' }}</small>
          </li>
          <li v-if="device.future_orders.length === 0" class="muted">暂无未来排期</li>
        </ul>
      </el-card>
    </div>

    <ScheduleTable
      :orders="labOrders"
      :user="session.state.user"
      exportable
      :error="labOrdersError"
      @workflow="openWorkflow"
      @detail="openOrderDetail"
      @retry="loadLaboratoryOrders"
    />

    <el-dialog v-model="dialogVisible" class="action-dialog" :title="actionMeta.title" width="min(960px, 94vw)">
      <div class="action-dialog-context">
        <div><strong>{{ activeSchedule?.order_no }}</strong><span>{{ activeSchedule?.project_name }} · {{ activeSchedule?.remark }}</span></div>
        <div class="action-dialog-step"><span>流程影响</span><strong>{{ actionMeta.stage }}</strong><small>{{ actionMeta.impact }}</small></div>
      </div>
      <el-divider content-position="left">本次操作</el-divider>
      <el-form label-position="top" class="form-grid mt-16">
        <template v-if="activeAction === 'schedule_assign' || activeAction === 'process_change'">
          <el-form-item :label="activeAction === 'process_change' ? '调整后开始' : '计划开始'">
            <el-date-picker v-model="form.plan_start_time" value-format="YYYY-MM-DD" type="date" @change="onPlanDatesChange" />
          </el-form-item>
          <el-form-item :label="activeAction === 'process_change' ? '调整后结束' : '计划结束'">
            <el-date-picker v-model="form.plan_end_time" value-format="YYYY-MM-DD" type="date" @change="onPlanDatesChange" />
          </el-form-item>
          <template v-if="activeSchedule?.test_type.includes('委外') && activeAction === 'schedule_assign'">
            <el-form-item label="委外厂家"><el-input v-model="form.outsource_factory" /></el-form-item>
            <el-form-item label="委外价格"><el-input v-model="form.outsource_price" type="number" /></el-form-item>
            <el-form-item label="委外周期/天"><el-input v-model="form.outsource_cycle" type="number" /></el-form-item>
          </template>
          <template v-else-if="!activeSchedule?.test_type.includes('委外')">
            <el-form-item label="查询设备可用性">
              <el-button :loading="availabilityLoading" plain @click="queryAvailableDevices">查询所选日期的可用设备</el-button>
            </el-form-item>
            <el-form-item label="试验设备">
              <el-select v-model="form.device_id" filterable :loading="availabilityLoading" :disabled="availabilityLoading" placeholder="查询后选择可用设备">
                <el-option
                  v-for="device in availableDevices"
                  :key="device.id"
                  :label="`${device.device_code} · ${device.name}${device.available ? '' : `（${device.unavailable_reason}）`}`"
                  :value="device.id"
                  :disabled="!device.available"
                />
              </el-select>
            </el-form-item>
          </template>
          <el-alert v-if="availabilityMessage" class="form-wide" :title="availabilityMessage" :closable="false" type="info" />
          <el-form-item v-if="!isBusinessDept" label="样品到样状态">
            <el-radio-group v-model="form.sample_arrived">
              <el-radio-button :value="false">样品未到</el-radio-button>
              <el-radio-button :value="true">样品已到</el-radio-button>
            </el-radio-group>
          </el-form-item>
          <el-form-item v-if="!isBusinessDept && form.sample_arrived" label="样品照片" class="form-wide">
            <el-upload v-model:file-list="samplePhotoFiles" :auto-upload="false" multiple accept=".jpg,.jpeg,.png">
              <el-button plain>上传样品图片</el-button>
              <template #tip><div class="el-upload__tip">支持 JPG、PNG，单张不超过 10MB，本次合计不超过 30MB。</div></template>
            </el-upload>
            <div v-if="activeSchedule?.sample_photos.length" class="document-list mt-8">
              <a v-for="photo in activeSchedule.sample_photos" :key="photo.id" :href="photo.url" target="_blank" class="document-link">{{ photo.name }}</a>
            </div>
          </el-form-item>
        </template>
        <template v-else-if="activeAction === 'sample_arrival'">
          <el-alert
            class="form-wide"
            title="确认样品入库"
            type="success"
            :closable="false"
            description="系统将记录实际入库时间、当前操作账号和上传的现场照片；该操作不依赖排期，可先入库后排期。"
            show-icon
          />
          <el-form-item label="样品入库照片" class="form-wide" required>
            <el-upload v-model:file-list="samplePhotoFiles" :auto-upload="false" multiple accept=".jpg,.jpeg,.png">
              <el-button type="primary" plain>上传样品图片</el-button>
              <template #tip><div class="el-upload__tip">支持 JPG、PNG；单张不超过 10MB，本次合计不超过 30MB。</div></template>
            </el-upload>
            <div v-if="activeSchedule?.sample_photos.length" class="document-list mt-8">
              <a v-for="photo in activeSchedule.sample_photos" :key="photo.id" :href="photo.url" target="_blank" class="document-link">{{ photo.name }}</a>
            </div>
          </el-form-item>
        </template>
        <template v-else-if="activeAction === 'start_test'">
          <el-form-item label="试验项目" class="form-wide">
            <el-input v-model="form.test_item_list" disabled type="textarea" :rows="3" />
          </el-form-item>
        </template>
        <template v-else-if="activeAction === 'end_test'">
          <el-form-item label="实验结果" class="form-wide" required>
            <el-radio-group v-model="form.result_status">
              <el-radio-button value="pass">合格</el-radio-button>
              <el-radio-button value="fail">不合格</el-radio-button>
              <el-radio-button value="abnormal">异常</el-radio-button>
              <el-radio-button value="retest">待复测</el-radio-button>
            </el-radio-group>
          </el-form-item>
          <el-form-item label="原始检测数据" class="form-wide"><el-input v-model="form.test_raw_data" type="textarea" :rows="4" /></el-form-item>
          <el-form-item label="实验结论" class="form-wide"><el-input v-model="form.test_conclusion_temp" type="textarea" :rows="3" /></el-form-item>
          <el-alert class="form-wide" title="本操作只结束实验并保存结果，不会进入报告流程" type="info" :closable="false" description="实验结束后，请复核数据并再次点击“提交结果”。" show-icon />
        </template>
        <template v-else-if="activeAction === 'submit_test'">
          <el-alert
            class="form-wide"
            title="确认正式提交实验结果"
            type="warning"
            :closable="false"
            description="提交后结果将计入订单完成判断；全部执行路径都提交后，订单才进入待出报告。"
            show-icon
          />
        </template>
        <template v-else-if="activeAction === 'sample_outbound'">
          <el-alert
            class="form-wide"
            title="确认办理样品出库"
            type="warning"
            :closable="false"
            description="提交后将使用服务器当前时间作为出库时间，并记录当前操作账号。"
            show-icon
          />
        </template>
        <template v-else-if="activeAction === 'outsource_result'">
          <el-form-item label="委外开始"><el-date-picker v-model="form.test_start_time" value-format="YYYY-MM-DD" type="date" /></el-form-item>
          <el-form-item label="委外完成"><el-date-picker v-model="form.test_end_time" value-format="YYYY-MM-DD" type="date" /></el-form-item>
          <el-form-item label="实验结果" class="form-wide" required>
            <el-radio-group v-model="form.result_status">
              <el-radio-button value="pass">合格</el-radio-button>
              <el-radio-button value="fail">不合格</el-radio-button>
              <el-radio-button value="abnormal">异常</el-radio-button>
              <el-radio-button value="retest">待复测</el-radio-button>
            </el-radio-group>
          </el-form-item>
          <el-form-item label="回传原始数据" class="form-wide"><el-input v-model="form.test_raw_data" type="textarea" :rows="4" /></el-form-item>
          <el-form-item label="委外结论" class="form-wide"><el-input v-model="form.test_conclusion_temp" type="textarea" :rows="3" /></el-form-item>
          <el-alert class="form-wide" title="回传后仍需点击“提交结果”" type="info" :closable="false" show-icon />
        </template>
        <template v-else-if="activeAction === 'issue_report'">
          <el-form-item label="报告编号" required>
            <el-input v-model="form.report_no" placeholder="请填写报告编号" />
            <div class="field-help">报告编号由实验室员工填写，必须唯一。</div>
          </el-form-item>
          <el-form-item label="检测报告文件（可选）" class="form-wide">
            <el-upload v-model:file-list="reportFiles" :auto-upload="false" :limit="1" accept=".pdf,.doc,.docx">
              <el-button type="primary" plain>上传检测报告</el-button>
              <template #tip><div class="el-upload__tip">可上传实验室员工整理好的检测报告，支持 PDF、Word，单文件不超过 20MB；不上传也可以提交。</div></template>
            </el-upload>
          </el-form-item>
          <el-form-item label="最终结论" class="form-wide"><el-input v-model="form.final_conclusion" type="textarea" :rows="4" /></el-form-item>
        </template>
        <template v-else-if="activeAction === 'create_change'">
          <el-form-item label="变更后需求" class="form-wide"><el-input v-model="form.new_test_demand" type="textarea" :rows="3" /></el-form-item>
          <el-form-item label="变更说明" class="form-wide"><el-input v-model="form.change_content" type="textarea" :rows="3" /></el-form-item>
          <el-form-item label="上传/更新合同" class="form-wide">
            <el-upload v-model:file-list="changeContractFiles" :auto-upload="false" :limit="1" accept=".doc,.docx,.pdf,.jpg,.jpeg,.png">
              <el-button type="primary" plain>选择合同文件</el-button>
              <template #tip><div class="el-upload__tip">可补上传或替换当前合同；只保留最新合同文件，历史操作会记录在订单流程日志中。支持 Word、PDF、JPG、PNG，单文件不超过 20MB。</div></template>
            </el-upload>
          </el-form-item>
        </template>
      </el-form>
      <el-collapse class="mt-16"><el-collapse-item title="查看订单详情与流程" name="context"><OrderSnapshot :order="activeOrder" :loading="orderLoading" :show-actions="false" title="试验任务订单信息" /></el-collapse-item></el-collapse>
      <template #footer>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="submitting" :disabled="availabilityLoading" @click="submitWorkflow">{{ actionMeta.button }}</el-button>
      </template>
    </el-dialog>

    <el-drawer v-model="detailDrawerVisible" title="订单详情" size="min(720px, 94vw)">
      <el-alert
        v-if="activeSchedule && !activeSchedule.is_scheduled && activeSchedule.schedule_status_key !== 2 && [3, 4].includes(activeSchedule.status_key)"
        class="mb-16"
        title="该执行路径尚未由实验室确认排期"
        type="warning"
        :closable="false"
        description="委外合同中的实验起止时间仅供参考；实验室负责人或操作员确认日期后，才计为完成排期。"
        show-icon
      >
        <template #default>
          <el-button class="mt-8" type="primary" @click="scheduleFromDetail">排期 / 排台</el-button>
        </template>
      </el-alert>
      <el-alert
        v-if="activeSchedule && activeSchedule.schedule_status_key === 2 && [3, 4].includes(activeSchedule.status_key)"
        class="mb-16"
        title="该执行路径存在待处理变更"
        type="warning"
        :closable="false"
        description="请先处理变更并重新确认排期，确认后再继续实验执行。"
        show-icon
      >
        <template #default>
          <el-button class="mt-8" type="primary" @click="scheduleFromDetail">处理变更并排期</el-button>
        </template>
      </el-alert>
      <div v-if="activeSchedule && ![6, 7].includes(activeSchedule.status_key) && [3, 4].includes(activeSchedule.status_key) && ![4, 5].includes(activeSchedule.schedule_status_key)" class="row-actions mb-16">
        <el-button type="primary" @click="scheduleFromDetail">{{ activeSchedule.schedule_status_key === 2 ? '处理变更并排期' : activeSchedule.is_scheduled ? '重新排期' : '排期 / 排台' }}</el-button>
        <el-button v-if="!isBusinessDept" type="success" @click="sampleArrivalFromDetail">{{ activeSchedule.sample_arrived ? '补充样品图片' : '样品入库' }}</el-button>
      </div>
      <OrderSnapshot :order="activeOrder" :loading="orderLoading" title="实验室订单信息" />
    </el-drawer>

  </div>
</template>
