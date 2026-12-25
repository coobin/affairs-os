<script setup lang="ts">
import { computed, nextTick, onMounted, reactive, ref } from "vue";

import { api, ApiError } from "../api";
import AppIcon from "../components/AppIcon.vue";
import StatusPill from "../components/StatusPill.vue";
import { localDate, MAX_LOAN_EXTENSIONS, nextExtensionDate, oneMonthAfter } from "../loanPolicy";
import type { Asset, AssetRequest, DeviceOption, LoanExtensionRequest } from "../types";

const props = defineProps<{ canManage: boolean; canReviewExtensions: boolean }>();
const requests = ref<AssetRequest[]>([]);
const myLoanedAssets = ref<Asset[]>([]);
const extensions = ref<LoanExtensionRequest[]>([]);
const extensionDates = reactive<Record<number, string>>({});
const extensionReasons = reactive<Record<number, string>>({});
const extensionBusy = ref<number | null>(null);
const extensionMessage = ref("");
const extensionError = ref("");
const devices = ref<DeviceOption[]>([]);
const candidates = reactive<Record<number, Asset[]>>({});
const selection = reactive<Record<number, number | "">>({});
const today = localDate();
const form = reactive({ needed_at: today, expected_return_at: "", reason: "" });
const itemSearch = ref("");
const selectedOption = ref<DeviceOption | null>(null);
const searchFocused = ref(false);
const loading = ref(true);
const saving = ref(false);
const error = ref("");
const notice = ref("");
const query = new URLSearchParams(window.location.search);
const targetId = Number(query.get("extend"));
const managerMode = ref<"manage" | "apply">(targetId ? "apply" : "manage");
const queue = ref(query.get("queue") || "");
const expanded = ref<number | null>(null);
const showNew = ref(false);
const choice = ref<HTMLDialogElement>();
const search = ref<HTMLInputElement>();
const additionalReason = ref("");
const confirmedExtra = ref(false);
const sameLoans = computed(() => myLoanedAssets.value.filter(a => a.category === selectedOption.value?.item_id));
const capped = computed(() => sameLoans.value.some(a => a.loan_extension_count >= MAX_LOAN_EXTENSIONS));
const duplicate = computed(() => pending.value.some(r => r.request_type === "loan" && r.requested_name === selectedOption.value?.name));
const requiresChoice = computed(() => sameLoans.value.length > 0 && (!confirmedExtra.value || capped.value));

function isExtra(item: AssetRequest) {
  return Boolean(item.additional_reason || item.current_loans?.length);
}

function allocationBlock(item: AssetRequest) {
  if (item.current_loans?.some(a => a.loan_extension_count >= MAX_LOAN_EXTENSIONS)) return "已达延期上限，请先核实归还情况。";
  if (item.current_loans?.length && !item.additional_reason) return "未说明额外借用原因，请核实并引导申请人办理延期或重新申请。";
  return "";
}

function unavailable(asset: Asset) {
  if (!asset.expected_return_at) return "缺少归还日期，请联系管理员补录。";
  if (asset.loan_extension_count >= MAX_LOAN_EXTENSIONS) return "已达到三次延期上限，请归还或联系管理员。";
  if (oneMonthAfter(asset.expected_return_at) < today) return "已超出可延期范围，请联系管理员办理归还。";
  return "";
}

function dueLabel(asset: Asset) {
  const due = asset.expected_return_at;
  if (!due) return "待补日期";
  if (due < today) return "已逾期";
  if (due === today) return "今天到期";
  if (Date.parse(due) - Date.parse(today) <= 3 * 86400000) return "即将到期";
  return "借用中";
}

async function openExtension(asset: Asset) {
  choice.value?.close();
  clearOption();
  showNew.value = false;
  expanded.value = asset.id;
  await nextTick();
  const row = document.getElementById(`loan-${asset.id}`);
  row?.scrollIntoView({ block: "center" });
  row?.querySelector("input")?.focus({ preventScroll: true });
}

async function newLoan() {
  showNew.value = true;
  await nextTick();
  search.value?.focus();
}

function confirmExtra() {
  confirmedExtra.value = true;
  choice.value?.close();
}


const loanPeriodTooLong = computed(() => !!form.needed_at && !!form.expected_return_at && form.expected_return_at > oneMonthAfter(form.needed_at));
const isManaging = computed(() => props.canManage && managerMode.value === "manage");
const pending = computed(() => requests.value.filter((item) => item.status === "pending"));
const visiblePending = computed(() => {
  if (!isManaging.value || !["loan", "extra"].includes(queue.value)) return pending.value;
  return pending.value.filter(r => r.request_type === "loan" && isExtra(r) === (queue.value === "extra"));
});
const history = computed(() => requests.value.filter((item) => item.status !== "pending"));
const pendingExtensions = computed(() => extensions.value.filter((item) => item.status === "pending"));
const extensionHistory = computed(() => extensions.value.filter((item) => item.status !== "pending"));
const searchableOptions = computed(() => {
  const query = itemSearch.value.trim().toLowerCase();
  return devices.value
    .filter((item) => !query || `${item.name} ${item.description}`.toLowerCase().includes(query))
    .slice(0, 10);
});

function formatDate(value: string | null, withTime = false) {
  if (!value) return "—";
  return new Intl.DateTimeFormat("zh-CN", withTime ? { dateStyle: "medium", timeStyle: "short" } : { dateStyle: "medium" }).format(new Date(value.length === 10 ? `${value}T00:00:00` : value));
}

async function load() {
  loading.value = true;
  try {
    const [loadedRequests, loadedDevices, loadedLoans, loadedExtensions] = await Promise.all([
      api<AssetRequest[]>(props.canManage && managerMode.value === "apply" ? "/requests/?mine=1" : "/requests/"),
      api<DeviceOption[]>("/requests/device-options/"),
      api<Asset[]>("/requests/my-loaned-assets/"),
      api<LoanExtensionRequest[]>(props.canManage && managerMode.value === "manage" ? "/loan-extensions/" : "/loan-extensions/?mine=1"),
    ]);
    requests.value = loadedRequests;
    devices.value = loadedDevices.filter((item) => item.item_type === "asset");
    myLoanedAssets.value = loadedLoans.sort((a, b) =>
      (a.expected_return_at || "9999").localeCompare(b.expected_return_at || "9999"));
    extensions.value = isManaging.value && !props.canReviewExtensions ? [] : loadedExtensions;
  } catch (err) {
    error.value = err instanceof Error ? err.message : "借用信息读取失败，请刷新重试。";
    extensionError.value = error.value;
  } finally { loading.value = false; }
}

async function switchMode(mode: "manage" | "apply") {
  if (managerMode.value === mode) return;
  clearOption();
  queue.value = "";
  expanded.value = null;
  managerMode.value = mode;
  error.value = "";
  notice.value = "";
  await load();
}

function chooseOption(option: DeviceOption) {
  clearOption();
  selectedOption.value = option;
  itemSearch.value = option.name;
  searchFocused.value = false;
  if (sameLoans.value.length) choice.value?.showModal();
}

function clearOption() {
  additionalReason.value = "";
  confirmedExtra.value = false;
  error.value = "";
  notice.value = "";
  selectedOption.value = null;
  itemSearch.value = "";
}

async function submit() {
  error.value = "";
  notice.value = "";
  if (saving.value || duplicate.value) return;
  if (requiresChoice.value) {
    choice.value?.showModal();
    return;
  }
  if (sameLoans.value.length && !additionalReason.value.trim()) {
    error.value = "请说明为什么需要额外借用同类设备。";
    return;
  }
  if (loanPeriodTooLong.value) {
    error.value = "单次借用时间不允许超过一个月";
    return;
  }
  if (!selectedOption.value) {
    error.value = "请搜索并选择需要借用的资产。";
    return;
  }
  saving.value = true;
  try {
    await api("/requests/", {
      method: "POST",
      body: JSON.stringify({
        request_type: "loan",
        requested_item_type: "asset",
        requested_name: selectedOption.value.name,
        inventory_item: null,
        requested_quantity: 1,
        needed_at: form.needed_at,
        expected_return_at: form.expected_return_at,
        reason: form.reason,
        additional_reason: sameLoans.value.length ? additionalReason.value.trim() : null,
      }),
    });
    form.reason = "";
    form.needed_at = today;
    form.expected_return_at = "";
    clearOption();
    notice.value = "申请已提交，管理员处理后会通知你。";
    await load();
  } catch (err) {
    if (err instanceof ApiError && err.status === 400) await load();
    error.value = err instanceof ApiError ? Object.values(err.errors).flat().join(" ") || err.message : "申请未提交。";
  } finally { saving.value = false; }
}

async function loadCandidates(item: AssetRequest) {
  if (candidates[item.id]) return;
  candidates[item.id] = await api<Asset[]>(`/requests/${item.id}/candidates/`);
  if (candidates[item.id].length) selection[item.id] = candidates[item.id][0].id;
}

async function fulfill(item: AssetRequest) {
  if (item.requested_item_type === "asset" && !selection[item.id]) return;
  error.value = "";
  try {
    await api(`/requests/${item.id}/fulfill/`, {
      method: "POST",
      body: JSON.stringify(item.requested_item_type === "asset" ? { asset_id: selection[item.id] } : {}),
    });
  } catch (err) {
    error.value = err instanceof ApiError ? Object.values(err.errors).flat().join(" ") || err.message : "未能完成分配。";
  }
  delete candidates[item.id];
  await load();
}

async function reject(item: AssetRequest) { await api(`/requests/${item.id}/reject/`, { method: "POST", body: JSON.stringify({}) }); await load(); }
async function cancel(item: AssetRequest) { await api(`/requests/${item.id}/cancel/`, { method: "POST", body: JSON.stringify({}) }); await load(); }

function pendingExtensionFor(assetId: number) {
  return pendingExtensions.value.find((item) => item.asset === assetId);
}

async function submitExtension(asset: Asset) {
  extensionError.value = "";
  extensionMessage.value = "";
  if (extensionBusy.value !== null) return;
  extensionBusy.value = asset.id;
  try {
    await api("/loan-extensions/", {
      method: "POST",
      body: JSON.stringify({ asset: asset.id, requested_return_at: extensionDates[asset.id], reason: extensionReasons[asset.id] }),
    });
    delete extensionDates[asset.id];
    delete extensionReasons[asset.id];
    await load();
    extensionMessage.value = "延期申请已提交。管理员审核通过前，原归还日期仍然有效。";
  } catch (err) {
    extensionError.value = err instanceof ApiError ? Object.values(err.errors).flat().join(" ") || err.message : "延期申请未提交。";
  } finally { extensionBusy.value = null; }
}

async function handleExtension(item: LoanExtensionRequest, action: "approve" | "reject" | "cancel") {
  extensionError.value = "";
  extensionMessage.value = "";
  extensionBusy.value = item.id;
  try {
    await api(`/loan-extensions/${item.id}/${action}/`, { method: "POST", body: JSON.stringify({}) });
    await load();
    extensionMessage.value = action === "approve" ? "延期审核已通过，新归还日期已生效。" : action === "reject" ? "延期申请已驳回。" : "延期申请已取消。";
  } catch (err) {
    extensionError.value = err instanceof ApiError ? Object.values(err.errors).flat().join(" ") || err.message : "操作未完成。";
  } finally { extensionBusy.value = null; }
}

onMounted(async () => {
  await load();
  if (isManaging.value && queue.value === "extension") {
    await nextTick();
    document.querySelector(".extension-review")?.scrollIntoView({ block: "start" });
  }
  if (targetId) {
    const asset = myLoanedAssets.value.find(a => a.id === targetId);
    if (asset) await openExtension(asset);
    else if (!extensionError.value) extensionError.value = "当前账号没有这件借用中的资产，请确认设备已归还或切换账号。";
  }
});
</script>

<template>
  <div class="page request-page">
    <header class="page-intro request-intro">
      <div><p class="eyebrow">借用服务台</p><h1>{{ isManaging ? "借用审批" : "借用资产" }}</h1></div>
      <span class="request-counter"><strong>{{ pending.length + pendingExtensions.length }}</strong><small>{{ isManaging ? "待处理" : "进行中" }}</small></span>
    </header>

    <nav v-if="canManage" class="request-mode-tabs" aria-label="申请与处理切换">
      <button :class="{ active: managerMode === 'manage' }" @click="switchMode('manage')"><AppIcon name="request" :size="18" />处理申请</button>
      <button :class="{ active: managerMode === 'apply' }" @click="switchMode('apply')"><AppIcon name="plus" :size="18" />我要借用</button>
    </nav>

    <template v-if="!loading && !isManaging">
      <p v-if="extensionError" role="alert" class="form-error extension-feedback">{{ extensionError }}</p>
      <p v-if="extensionMessage" role="status" class="form-success extension-feedback">{{ extensionMessage }}</p>
      <section v-if="myLoanedAssets.length" class="my-loaned-assets held-loans">
        <header class="request-ledger-head">
          <h2>我的借用资产</h2><span>{{ myLoanedAssets.length }} 件</span>
        </header>
        <article v-for="asset in myLoanedAssets" :id="'loan-' + asset.id" :key="asset.id" class="held-item">
          <div class="held-heading">
            <div>
              <strong>{{ asset.category_name }}{{ asset.category_name === asset.name ? "" : " · " + asset.name }}</strong>
              <small>{{ asset.asset_tag }}</small>
            </div>
            <div>
              <span class="ticket-type" :class="{ urgent: dueLabel(asset) !== '借用中' }">{{ dueLabel(asset) }}</span>
              <small>预计归还 {{ formatDate(asset.expected_return_at) }}</small>
            </div>
            <div>
              <span>已延期 {{ asset.loan_extension_count }} / {{ MAX_LOAN_EXTENSIONS }} 次</span>
              <small>借用日期 {{ formatDate(asset.loaned_at || null) }}</small>
            </div>
            <strong v-if="pendingExtensionFor(asset.id)">延期待审核</strong>
            <button v-else-if="!unavailable(asset)" class="primary-button" :aria-expanded="expanded === asset.id"
              @click="expanded === asset.id ? expanded = null : openExtension(asset)">
              {{ expanded === asset.id ? '收起延期表单' : '申请延期' }}
            </button>
          </div>
          <details class="held-details">
            <summary>查看详情</summary>
            <p>品牌型号　{{ [asset.brand, asset.model_name].filter(Boolean).join(' ') || '未设置' }}</p>
            <p>序列号　{{ asset.serial_number || '未设置' }}　当前位置　{{ asset.location_name || '未设置' }}</p>
          </details>
          <div v-if="pendingExtensionFor(asset.id)" class="extension-pending">
            <small>申请延期至 {{ formatDate(pendingExtensionFor(asset.id)!.requested_return_at) }}，审核通过前仍按原日期归还。</small>
            <button class="text-button" :disabled="extensionBusy !== null" @click="handleExtension(pendingExtensionFor(asset.id)!, 'cancel')">取消延期申请</button>
          </div>
          <p v-else-if="unavailable(asset)" class="form-error">{{ unavailable(asset) }}</p>
          <form v-else-if="expanded === asset.id && asset.expected_return_at" class="extension-form" @submit.prevent="submitExtension(asset)">
            <label>新的预计归还日期
              <input v-model="extensionDates[asset.id]" type="date" :min="nextExtensionDate(asset.expected_return_at, today)" :max="oneMonthAfter(asset.expected_return_at)" required />
              <small>本次最晚可延期至 {{ formatDate(oneMonthAfter(asset.expected_return_at)) }}，审核通过后生效。</small>
            </label>
            <label>延期原因<textarea v-model="extensionReasons[asset.id]" rows="2" maxlength="500" required placeholder="请说明延期原因"></textarea></label>
            <button class="primary-button" :disabled="extensionBusy !== null">{{ extensionBusy === asset.id ? '正在提交…' : '提交延期申请' }}</button>
          </form>
        </article>
      </section>
      <button v-if="myLoanedAssets.length && !showNew" class="secondary-button new-loan" @click="newLoan">
        <AppIcon name="plus" :size="18" />申请借用其他设备
      </button>
      <dialog ref="choice" class="loan-choice" aria-labelledby="choice-title" @cancel="clearOption">
        <h2 id="choice-title">你已借用{{ selectedOption?.name }}（{{ sameLoans.length }} 件）</h2>
        <p>继续使用原设备，请在下方办理延期。</p>
        <div v-for="asset in sameLoans" :key="asset.id" class="choice-item">
          <strong>{{ asset.asset_tag }} · {{ asset.name }}</strong>
          <span>预计归还 {{ formatDate(asset.expected_return_at) }} · {{ dueLabel(asset) }}</span>
          <button v-if="pendingExtensionFor(asset.id)" type="button" class="primary-button" @click="openExtension(asset)">查看延期进度</button>
          <span v-else-if="unavailable(asset)" class="form-error">{{ unavailable(asset) }}</span>
          <button v-else type="button" class="primary-button" @click="openExtension(asset)">延期使用此设备</button>
        </div>
        <p v-if="duplicate" role="alert">已有同类申请待分配，请查看我的申请。</p>
        <div class="choice-actions">
          <button v-if="!duplicate && !capped" type="button" class="secondary-button" @click="confirmExtra">我确实需要额外借用一台</button>
          <button class="text-button" type="button" @click="choice?.close(); clearOption()">取消</button>
        </div>
      </dialog>
    </template>

    <div v-if="loading" class="loading-block">正在读取申请…</div>
    <div v-else class="request-workspace" :class="{ managerial: isManaging || (myLoanedAssets.length && !showNew) }">
      <form v-if="!isManaging && (!myLoanedAssets.length || showNew)" class="request-form" @submit.prevent="submit">
        <header><p class="eyebrow">新申请</p><h2>你需要什么？</h2></header>
        <label class="request-item-search">
          <span>搜索资产</span>
          <div class="request-search-input"><AppIcon name="search" :size="18" /><input ref="search" v-model="itemSearch" autocomplete="off" placeholder="输入笔记本、显示器等" required @focus="searchFocused = true" @input="selectedOption = null; confirmedExtra = false" /><button v-if="itemSearch" type="button" aria-label="清空选择" @click="clearOption"><AppIcon name="close" :size="16" /></button></div>
          <div v-if="searchFocused && !selectedOption" class="request-search-results"><button v-for="option in searchableOptions" :key="option.key" type="button" @click="chooseOption(option)"><span><strong>{{ option.name }}</strong><small>{{ option.description }}</small></span><b>{{ option.available_count }} {{ option.unit }}</b></button><p v-if="!searchableOptions.length">没有找到当前可借用的资产</p></div>
          <small v-if="selectedOption" class="selected-request-item"><b>{{ selectedOption.name }}</b> 可借用 {{ selectedOption.available_count }} {{ selectedOption.unit }}</small>
        </label>
        <p v-if="duplicate" class="form-error">已有同类申请待分配，请在「我的申请」查看进度。</p>
        <button v-if="requiresChoice" type="button" class="secondary-button" @click="choice?.showModal()">查看已借设备或申请延期</button>
        <div v-else-if="sameLoans.length && confirmedExtra" class="extra-warning">
          <strong>已借用 {{ sameLoans.length }} 件同类设备</strong>
          <label for="additional-reason">额外借用原因 *</label>
          <textarea id="additional-reason" v-model.trim="additionalReason" rows="2" maxlength="500" required placeholder="请说明需要同时使用多台设备的原因"></textarea>
          <button type="button" class="text-button" @click="choice?.showModal()">查看已借设备</button>
        </div>
        <label><span>借用日期</span><input v-model="form.needed_at" type="date" :min="today" required /></label>
        <label><span>预计归还 <b>*</b></span><input v-model="form.expected_return_at" type="date" :min="form.needed_at || today" required /><small v-if="loanPeriodTooLong" class="form-error">单次借用时间不允许超过一个月</small></label>
        <label><span>用途说明 <b>*</b></span><textarea v-model="form.reason" rows="3" required placeholder="请说明借用用途"></textarea></label>
        <p v-if="!devices.length" class="form-error">当前没有可借用的资产。</p>
        <p v-if="error" class="form-error">{{ error }}</p><p v-if="notice" class="form-success">{{ notice }}</p>
        <button class="primary-button full" :disabled="saving || !devices.length || !selectedOption || duplicate || requiresChoice">{{ saving ? "正在提交…" : confirmedExtra ? "提交额外借用申请" : "提交申请" }}</button>
      </form>

      <section class="request-ledger">
        <p v-if="isManaging && error" class="form-error extension-feedback">{{ error }}</p>
        <header class="request-ledger-head"><div><p class="eyebrow">{{ isManaging ? "处理队列" : "我的申请" }}</p><h2>{{ !isManaging ? "进度" : queue === "extra" ? "额外借用待核实" : queue === "loan" ? "借用待分配" : "待处理" }}</h2></div>
          <button v-if="isManaging && ['loan', 'extra'].includes(queue)" class="text-button" @click="queue = ''">全部申请</button>
          <span>{{ visiblePending.length }} 项</span></header>
        <div v-if="!visiblePending.length" class="empty-state">暂无待处理申请。</div>
        <article v-for="item in visiblePending" :key="item.id" class="request-ticket">
          <span class="ticket-type" :class="{ urgent: isExtra(item) }">{{ isExtra(item) ? "额外借用" : item.request_type === "loan" ? "借用申请" : item.request_type_label }}</span>
          <div class="ticket-main">
            <strong>{{ item.requested_name }}<template v-if="item.requested_item_type === 'inventory'"> × {{ item.requested_quantity }}</template></strong>
            <p v-if="isManaging">{{ item.requester_name }}<span v-if="item.department_name"> · {{ item.department_name }}</span><span v-if="item.reason"> · {{ item.reason }}</span></p>
            <p v-else-if="item.reason">{{ item.reason }}</p>
            <small>{{ item.request_type === 'loan' ? '借用' : '领用' }} {{ formatDate(item.needed_at) }}<template v-if="item.expected_return_at"> · 预计 {{ formatDate(item.expected_return_at) }} 归还</template></small>
            <div v-if="isExtra(item)" class="extra-warning">
              <strong>当前已借用 {{ item.current_loans.length }} 件同类设备</strong>
              <p v-for="a in item.current_loans" :key="a.asset_tag">{{ a.asset_tag }} · {{ a.name }} · 预计归还 {{ formatDate(a.expected_return_at) }}</p>
              <p v-if="item.additional_reason">额外借用原因：{{ item.additional_reason }}</p>
              <p v-if="allocationBlock(item)">{{ allocationBlock(item) }}</p>
            </div>
          </div>
          <time>{{ formatDate(item.created_at, true) }}</time>
          <div v-if="isManaging" class="allocation-panel">
            <button v-if="item.requested_item_type === 'inventory'" class="primary-button" @click="fulfill(item)">确认发放 {{ item.requested_quantity }} 件</button>
            <span v-else-if="allocationBlock(item)">暂不可分配</span>
            <button v-else-if="!candidates[item.id]" class="secondary-button" @click="loadCandidates(item)">选择具体资产</button>
            <template v-else-if="candidates[item.id].length"><select v-model="selection[item.id]"><option v-for="asset in candidates[item.id]" :key="asset.id" :value="asset.id">{{ asset.asset_tag }} · {{ asset.brand }} {{ asset.model_name }} · {{ asset.location_name || '未设地点' }}</option></select><button class="primary-button" @click="fulfill(item)">{{ item.request_type === 'loan' ? '确认借用' : '确认分配' }}</button></template>
            <span v-else class="form-error">当前已无可分配资产。</span>
            <button class="text-button reject-link" @click="reject(item)">驳回</button>
          </div>
          <button v-else class="text-button cancel-link" @click="cancel(item)">取消申请</button>
        </article>
        <details v-if="history.length" class="request-history"><summary>查看已处理申请（{{ history.length }}）</summary><article v-for="item in history" :key="item.id" class="request-ticket history"><StatusPill :status="item.status" :label="item.status_label" /><div class="ticket-main"><strong>{{ item.requested_name }}<template v-if="item.requested_item_type === 'inventory'"> × {{ item.requested_quantity }}</template></strong><p>{{ isManaging ? item.requester_name : item.request_type_label }}</p><small v-if="item.assigned_asset_tag">已分配 {{ item.assigned_asset_tag }}</small><small v-else-if="item.issued_inventory_transaction">库存物品已发放</small></div><time>{{ formatDate(item.handled_at || item.updated_at, true) }}</time></article></details>
      </section>
    </div>

    <section v-if="isManaging && canReviewExtensions && !loading" class="my-loaned-assets extension-review">
      <header class="request-ledger-head"><div><p class="eyebrow">延期审核</p><h2>待审核的借用延期</h2></div><span>{{ pendingExtensions.length }} 项</span></header>
      <p v-if="extensionError" class="form-error extension-feedback">{{ extensionError }}</p>
      <p v-if="extensionMessage" class="form-success extension-feedback">{{ extensionMessage }}</p>
      <div v-if="!pendingExtensions.length" class="empty-state">暂无待审核的延期申请。</div>
      <article v-for="item in pendingExtensions" :key="item.id" class="request-ticket extension-ticket">
        <span class="ticket-type">延期申请</span>
        <div class="ticket-main"><strong>{{ item.asset_tag }} · {{ item.asset_name }}</strong><p>{{ item.requester_name }} · {{ item.reason }}</p><small>原归还 {{ formatDate(item.original_return_at) }} → 申请延期至 {{ formatDate(item.requested_return_at) }}</small></div>
        <time>{{ formatDate(item.created_at, true) }}</time>
        <div class="extension-actions"><button class="primary-button" :disabled="extensionBusy !== null" @click="handleExtension(item, 'approve')">通过延期</button><button class="secondary-button" :disabled="extensionBusy !== null" @click="handleExtension(item, 'reject')">驳回</button></div>
      </article>
      <details v-if="extensionHistory.length" class="request-history"><summary>查看已处理延期（{{ extensionHistory.length }}）</summary><article v-for="item in extensionHistory" :key="item.id" class="request-ticket history"><StatusPill :status="item.status" :label="item.status_label" /><div class="ticket-main"><strong>{{ item.asset_tag }} · {{ item.asset_name }}</strong><p>{{ item.requester_name }} · {{ formatDate(item.original_return_at) }} → {{ formatDate(item.requested_return_at) }}</p><small v-if="item.manager_notes">审核说明：{{ item.manager_notes }}</small></div><time>{{ formatDate(item.handled_at || item.updated_at, true) }}</time></article></details>
    </section>

    <section v-if="!isManaging && !loading && extensionHistory.length" class="my-loaned-assets">
      <details v-if="extensionHistory.length" class="request-history"><summary>查看我的延期记录（{{ extensionHistory.length }}）</summary><article v-for="item in extensionHistory" :key="item.id" class="request-ticket history"><StatusPill :status="item.status" :label="item.status_label" /><div class="ticket-main"><strong>{{ item.asset_tag }} · {{ item.asset_name }}</strong><p>{{ formatDate(item.original_return_at) }} → {{ formatDate(item.requested_return_at) }}</p><small v-if="item.manager_notes">审核说明：{{ item.manager_notes }}</small></div><time>{{ formatDate(item.handled_at || item.updated_at, true) }}</time></article></details>
    </section>
  </div>
</template>
