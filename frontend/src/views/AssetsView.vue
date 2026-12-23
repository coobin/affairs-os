<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";

import { api, ApiError, download } from "../api";
import AppIcon from "../components/AppIcon.vue";
import AppModal from "../components/AppModal.vue";
import StatusPill from "../components/StatusPill.vue";
import type { Asset, Lookups, Paginated } from "../types";

const props = defineProps<{ userId: number; lookups: Lookups | null; canManage: boolean }>();
const emit = defineEmits<{ navigate: [path: string] }>();

const columnLabels = {
  specification: "主要配置", status: "状态", owner: "责任人 / 部门", location: "当前地点",
  kingdee_code: "金蝶编码", serial_number: "序列号", purchase_date: "购买日期",
  purchase_cost: "采购金额", warranty_expires_at: "保修到期",
};
type Column = keyof typeof columnLabels;
const columnKeys = Object.keys(columnLabels) as Column[];
const defaults: Column[] = ["specification", "status", "owner", "location", "kingdee_code"];
const columnKey = "asset-columns-" + props.userId;
function readColumns() {
  try {
    const saved: unknown = JSON.parse(localStorage.getItem(columnKey) || "null");
    if (Array.isArray(saved)) return columnKeys.filter(key => saved.includes(key));
  } catch { /* 无法读取浏览器偏好时使用默认列。 */ }
  return defaults;
}
const columns = ref(readColumns());
const draftColumns = ref<Column[]>([]);
const editingColumns = ref(false);

function editColumns() {
  draftColumns.value = [...columns.value];
  editingColumns.value = true;
}

function saveColumns() {
  columns.value = columnKeys.filter(key => draftColumns.value.includes(key));
  localStorage.setItem(columnKey, JSON.stringify(columns.value));
  editingColumns.value = false;
}

const groupLabels: Record<string, string> = {
  responsible: "已分配责任人",
  handover: "停用账号待交接",
  missing_return: "借用缺少归还日期",
  missing_specification: "主要配置待补充",
};
type AssetListState = {
  query?: string;
  status?: string;
  classType?: string;
  category?: string;
  location?: string;
  group?: string;
  overdue?: boolean;
  page?: number;
};

const listKey = "asset-list-state-" + props.userId;
function readListState(): AssetListState {
  const params = new URLSearchParams(window.location.search);
  // 首页快捷入口有独立的筛选条件。从详情返回时恢复刚才浏览的列表。
  if (params.size) return {
    query: params.get("q") || "",
    status: params.get("status") || "",
    group: params.get("group") || "",
    overdue: params.get("overdue") === "1",
  };
  try { return JSON.parse(sessionStorage.getItem(listKey) || "{}") || {}; }
  catch { return {}; }
}

const savedState = readListState();
const assets = ref<Asset[]>([]);
const total = ref(0);
const loading = ref(true);
const error = ref("");
const query = ref(savedState.query || "");
const status = ref(savedState.status || "");
const classType = ref(savedState.classType || "");
const category = ref(savedState.category || "");
const location = ref(savedState.location || "");
const group = ref(savedState.group || "");
const overdue = ref(savedState.overdue === true);
const page = ref(Number.isInteger(savedState.page) && Number(savedState.page) > 0 ? Number(savedState.page) : 1);
const savedPageSize = Number(localStorage.getItem("asset-page-size"));
const pageSize = ref([20, 50, 100].includes(savedPageSize) ? savedPageSize : 20);
const totalPages = computed(() => Math.max(1, Math.ceil(total.value / pageSize.value)));
const firstVisible = computed(() => (page.value - 1) * pageSize.value + 1);
const lastVisible = computed(() => Math.min(page.value * pageSize.value, total.value));
let debounceTimer = 0;
let controller: AbortController | undefined;

const filters = computed(() => ({
  q: query.value.trim(),
  status: status.value,
  class_type: classType.value,
  category: String(category.value || ""),
  location: String(location.value || ""),
  group: group.value,
  overdue: overdue.value ? "1" : "",
}));
const hasFilters = computed(() => Object.values(filters.value).some(Boolean));
function filterParams() {
  return new URLSearchParams(Object.entries(filters.value).filter(([, value]) => value));
}

function saveListState() {
  sessionStorage.setItem(listKey, JSON.stringify({
    query: query.value, status: status.value, classType: classType.value,
    category: filters.value.category, location: filters.value.location,
    group: group.value, overdue: overdue.value, page: page.value,
  } satisfies AssetListState));
}

async function loadAssets(): Promise<void> {
  controller?.abort();
  controller = new AbortController();
  const { signal } = controller;
  loading.value = true;
  error.value = "";
  saveListState();
  const params = filterParams();
  if (page.value > 1) params.set("page", String(page.value));
  params.set("page_size", String(pageSize.value));
  try {
    const result = await api<Paginated<Asset>>("/assets/?" + params, { signal });
    if (signal.aborted) return;
    assets.value = result.results;
    total.value = result.count;
  } catch (err) {
    if (signal.aborted) return;
    if (err instanceof ApiError && err.status === 404 && page.value > 1) {
      page.value = 1;
      return loadAssets();
    }
    error.value = "资产列表暂时无法加载，请刷新重试。";
  } finally {
    if (!signal.aborted) loading.value = false;
  }
}

function changePage(next: number) {
  window.clearTimeout(debounceTimer);
  page.value = next;
  loadAssets();
}

function clearFilters() {
  query.value = "";
  status.value = "";
  classType.value = "";
  category.value = "";
  location.value = "";
  group.value = "";
  overdue.value = false;
}

function formatDate(value: string | null) {
  if (!value) return "—";
  return new Intl.DateTimeFormat("zh-CN").format(new Date(value + "T00:00:00"));
}

const amountFormat = new Intl.NumberFormat("zh-CN", { style: "currency", currency: "CNY" });

function openAssetDetail(assetId: number) {
  const selection = window.getSelection();
  if (selection && !selection.isCollapsed && selection.toString().trim()) return;
  emit("navigate", "/assets/" + assetId);
}

async function exportAssets() {
  try {
    await download("/assets/export/?" + filterParams());
  } catch {
    alert("导出失败，请重试");
  }
}

watch(classType, () => { category.value = ""; }, { flush: "sync" });
watch(status, () => { if (status.value !== "loaned") overdue.value = false; }, { flush: "sync" });
watch([filters, pageSize], ([newFilters, size], [oldFilters, oldSize]) => {
  if (size !== oldSize) localStorage.setItem("asset-page-size", String(size));
  page.value = 1;
  controller?.abort();
  window.clearTimeout(debounceTimer);
  if (newFilters.q !== oldFilters.q && newFilters.q) {
    saveListState();
    debounceTimer = window.setTimeout(loadAssets, 260);
  } else {
    loadAssets();
  }
});
onMounted(loadAssets);
onBeforeUnmount(() => {
  controller?.abort();
  window.clearTimeout(debounceTimer);
});
</script>

<template>
  <div class="page asset-register">
    <header class="page-intro">
      <div>
        <p class="eyebrow">资产台账 · {{ total }} 件</p>
        <h1>每件资产，都能找到</h1>
      </div>
      <div class="page-actions">
        <button class="secondary-button" @click="editColumns">
          <AppIcon name="settings" :size="17" />显示列
        </button>
        <button class="secondary-button" @click="exportAssets">
          <AppIcon name="download" :size="18" />
          <span>导出资产</span>
        </button>
        <button v-if="props.canManage" class="secondary-button" @click="emit('navigate', '/assets/import')">
          <AppIcon name="upload" :size="18" />
          <span>Excel 导入</span>
        </button>
        <button v-if="props.canManage" class="primary-button" @click="emit('navigate', '/assets/new')">
          <AppIcon name="plus" :size="18" />
          <span>登记资产</span>
        </button>
      </div>
    </header>

    <AppModal :open="editingColumns" title="设置显示列" description="资产标签和资产名称始终显示。仅在此浏览器记住当前账号的选择。" @close="editingColumns = false">
      <div class="column-choices">
        <label v-for="key in columnKeys" :key="key">
          <input v-model="draftColumns" type="checkbox" :value="key" />{{ columnLabels[key] }}
        </label>
      </div>
      <div class="modal-actions">
        <button class="text-button" @click="draftColumns = [...defaults]">恢复默认</button>
        <button class="secondary-button" @click="editingColumns = false">取消</button>
        <button class="primary-button" @click="saveColumns">应用</button>
      </div>
    </AppModal>

    <section class="filter-bar">
      <label class="search-field">
        <AppIcon name="search" :size="19" />
        <input v-model="query" placeholder="搜索编号、型号、配置或责任人等" aria-label="搜索编号、金蝶编码、序列号、型号、配置或责任人" />
      </label>
      <select v-model="status" aria-label="按状态筛选">
        <option value="">全部状态</option>
        <option v-for="item in lookups?.statuses || []" :key="item.value" :value="item.value">
          {{ item.label }}
        </option>
      </select>
      <select v-model="classType" aria-label="按资产分类筛选">
        <option value="">全部资产分类</option>
        <option value="IT">IT资产</option>
        <option value="ADMIN">行政资产</option>
      </select>
      <select v-model="category" aria-label="按资产类型筛选">
        <option value="">全部资产类型</option>
        <option v-for="item in (lookups?.categories || []).filter((item) => !classType || item.class_type === classType)" :key="item.id" :value="item.id">
          {{ item.name }}
        </option>
      </select>
      <select v-model="location" aria-label="按地点筛选">
        <option value="">全部地点</option>
        <option v-for="item in lookups?.locations || []" :key="item.id" :value="item.id">
          {{ item.name }}
        </option>
      </select>
      <button v-if="group" class="text-button" @click="group = ''">{{ groupLabels[group] }} ×</button>
      <button v-if="overdue" class="text-button" @click="overdue = false">仅显示借用已超期 ×</button>
      <button v-if="hasFilters" class="text-button" @click="clearFilters">清除筛选</button>
    </section>

    <section class="asset-table-panel">
      <div v-if="!loading && !error && assets.length" class="asset-list-pagination top">
        <span class="asset-range">显示 {{ firstVisible }}–{{ lastVisible }}，共 {{ total }} 件</span>
        <div class="pagination-nav" aria-label="资产列表上方分页">
          <button class="secondary-button" :disabled="page <= 1" @click="changePage(page - 1)">
            <AppIcon name="chevron-left" :size="15" />上一页
          </button>
          <strong>第 {{ page }} / {{ totalPages }} 页</strong>
          <button class="secondary-button" :disabled="page >= totalPages" @click="changePage(page + 1)">
            下一页<AppIcon name="chevron-right" :size="15" />
          </button>
        </div>
        <label class="page-size-control">
          <span>每页</span>
          <select v-model.number="pageSize" aria-label="每页显示数量">
            <option :value="20">20 件</option>
            <option :value="50">50 件</option>
            <option :value="100">100 件</option>
          </select>
        </label>
      </div>
      <div v-if="loading" class="loading-block">正在查找资产…</div>
      <div v-else-if="error" class="error-block">{{ error }}</div>
      <div v-else-if="!assets.length" class="empty-state large">
        <strong>没有找到符合条件的资产</strong>
        <p>调整筛选条件，或登记一件新资产。</p>
        <button v-if="hasFilters" class="secondary-button" @click="clearFilters">清除筛选</button>
      </div>

      <div v-else class="asset-table-wrap">
        <table class="asset-table compact">
          <thead>
            <tr>
              <th>资产标签</th>
              <th>资产</th>
              <th v-for="key in columns" :key="key">{{ columnLabels[key] }}</th>
              <th><span class="sr-only">打开</span></th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="asset in assets" :key="asset.id" @click="openAssetDetail(asset.id)">
              <td>
                <span class="table-tag">
                  <i></i><strong>{{ asset.asset_tag }}</strong><small>{{ asset.category_code }}</small>
                </span>
              </td>
              <td><strong>{{ asset.name }}</strong><small>{{ asset.category_class_type_label }} · {{ asset.category_name }}</small></td>
              <template v-for="key in columns" :key="key">
                <td v-if="key === 'specification'">
                  <span class="asset-specification" :title="asset.specification">{{ asset.specification || "—" }}</span>
                </td>
                <td v-else-if="key === 'status'">
                  <StatusPill :status="asset.status" :label="asset.status_label" />
                  <small v-if="asset.status === 'loaned'" class="loan-date">
                    {{ asset.expected_return_at ? '应还 ' + formatDate(asset.expected_return_at) : '归还日期待补录' }}
                  </small>
                </td>
                <td v-else-if="key === 'owner'">
                  <strong>{{ asset.assignee_name || "—" }}</strong>
                  <small v-if="asset.assignee_active === false" class="loan-date">账号已停用</small>
                  <small>{{ asset.department_name || "暂无归属部门" }}</small>
                </td>
                <td v-else-if="key === 'location'">{{ asset.location_name || "未设置" }}</td>
                <td v-else-if="key === 'purchase_cost'">{{ asset.purchase_cost == null ? '—' : amountFormat.format(Number(asset.purchase_cost)) }}</td>
                <td v-else-if="key === 'purchase_date' || key === 'warranty_expires_at'">{{ formatDate(asset[key]) }}</td>
                <td v-else class="asset-code"><strong>{{ asset[key] || "—" }}</strong></td>
              </template>
              <td><AppIcon name="chevron-right" :size="18" /></td>
            </tr>
          </tbody>
        </table>

        <div class="asset-list-pagination bottom">
          <span class="asset-range">显示 {{ firstVisible }}–{{ lastVisible }}，共 {{ total }} 件</span>
          <div class="pagination-nav" aria-label="资产列表下方分页">
            <button class="secondary-button" :disabled="page <= 1" @click="changePage(page - 1)">
              <AppIcon name="chevron-left" :size="15" />上一页
            </button>
            <strong>第 {{ page }} / {{ totalPages }} 页</strong>
            <button class="secondary-button" :disabled="page >= totalPages" @click="changePage(page + 1)">
              下一页<AppIcon name="chevron-right" :size="15" />
            </button>
          </div>
          <label class="page-size-control">
            <span>每页</span>
            <select v-model.number="pageSize" aria-label="每页显示数量">
              <option :value="20">20 件</option>
              <option :value="50">50 件</option>
              <option :value="100">100 件</option>
            </select>
          </label>
        </div>
      </div>
    </section>
  </div>
</template>
