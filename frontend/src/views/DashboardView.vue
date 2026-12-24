<script setup lang="ts">
import { computed, onMounted, ref } from "vue";

import { api } from "../api";
import AppIcon from "../components/AppIcon.vue";
import type { Dashboard } from "../types";

const props = defineProps<{ scopes: string[] }>();
const emit = defineEmits<{ navigate: [path: string] }>();
const data = ref<Dashboard | null>(null);
const loading = ref(true);
const error = ref("");

const dateLabel = computed(() =>
  new Intl.DateTimeFormat("zh-CN", {
    month: "long",
    day: "numeric",
    weekday: "long",
  }).format(new Date()),
);

const taskItems = computed(() => {
  if (!data.value) return [];
  const items: Array<{ icon: string; label: string; hint: string; count: number; path: string; hot?: boolean }> = [];
  if (props.scopes.includes("assets")) {
    items.push({
      icon: "clock",
      label: "借用已经超期",
      hint: "联系借用人归还资产",
      count: data.value.tasks.overdue_loans,
      path: "/assets?status=loaned&overdue=1",
      hot: true,
    });
    items.push({
      icon: "request",
      label: "借用延期待审核",
      hint: "处理借用人的延期申请",
      count: data.value.admin_tasks.pending_loan_extensions,
      path: "/requests",
    });
    if (data.value.tasks.handover) {
      items.push({
        icon: "user",
        label: "停用账号待交接",
        hint: "核对实物后办理归还或移交新责任人",
        count: data.value.tasks.handover,
        path: "/assets?group=handover",
        hot: true,
      });
    }
  }
  if (props.scopes.includes("contracts")) {
    items.push({
      icon: "calendar",
      label: "合同即将到期",
      hint: "核对到期合同，跟进续签安排",
      count: data.value.admin_tasks.expiring_contracts,
      path: "/contracts?due=1",
    });
  }
  if (props.scopes.includes("vehicles")) {
    items.push({
      icon: "car",
      label: "车辆保险/年检到期",
      hint: "查看需要续保或年检的车辆",
      count: data.value.admin_tasks.vehicle_insurance_due,
      path: "/vehicles?tab=vehicles&insurance_due=1",
    });
  }
  return items;
});

const taskTotal = computed(() => taskItems.value.reduce((total, item) => total + item.count, 0));

function formatDate(value: string) {
  return new Intl.DateTimeFormat("zh-CN", {
    month: "numeric",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  }).format(new Date(value));
}

onMounted(async () => {
  try {
    data.value = await api<Dashboard>("/dashboard/");
  } catch {
    error.value = "工作台数据暂时无法加载，请刷新重试。";
  } finally {
    loading.value = false;
  }
});
</script>

<template>
  <div class="page dashboard-page">
    <header class="page-intro dashboard-intro">
      <div>
        <p class="eyebrow">{{ dateLabel }}</p>
        <h1>今天的行政处理台</h1>
      </div>
      <div v-if="scopes.includes('assets')" class="intro-actions">
        <button class="secondary-button" @click="emit('navigate', '/assets?all=1')">
          <AppIcon name="search" :size="18" />查找资产
        </button>
        <button class="primary-button" @click="emit('navigate', '/assets/new')">
          <AppIcon name="plus" :size="18" />登记资产
        </button>
      </div>
    </header>

    <div v-if="loading" class="loading-block">正在整理资产事项…</div>
    <div v-else-if="error" class="error-block">{{ error }}</div>

    <div v-else-if="data" class="dashboard-content">
      <section v-if="taskItems.length" class="workbench">
        <div v-if="scopes.includes('assets')" class="ledger-summary">
          <div class="summary-heading">
            <h2>资产总览</h2>
            <strong class="big-number">{{ data.summary.total }}</strong>
            <span>件资产在册</span>
          </div>
          <div class="summary-rows">
            <button @click="emit('navigate', '/assets?group=responsible')">
              <span><i class="signal assigned"></i>已分配责任人</span>
              <strong>{{ data.summary.assigned }}</strong>
              <AppIcon name="chevron-right" :size="16" />
            </button>
            <button @click="emit('navigate', '/assets?status=available')">
              <span><i class="signal available"></i>在库</span>
              <strong>{{ data.summary.available }}</strong>
              <AppIcon name="chevron-right" :size="16" />
            </button>
          </div>
        </div>

        <div class="task-board">
          <div class="task-heading">
            <h2>待办事项</h2>
            <span>共 {{ taskTotal }} 项</span>
          </div>

          <button v-for="item in taskItems" :key="item.path" class="task-row" @click="emit('navigate', item.path)">
            <AppIcon :name="item.icon" :size="19" />
            <span class="task-copy"><strong>{{ item.label }}</strong><small>{{ item.hint }}</small></span>
            <strong class="task-count" :class="{ hot: item.hot && item.count > 0 }">{{ item.count }}</strong>
            <AppIcon name="chevron-right" :size="16" />
          </button>
        </div>
      </section>

      <section v-if="scopes.includes('vehicles') || scopes.includes('procurement')" class="admin-todo-grid" aria-label="审批事项">
        <button v-if="scopes.includes('vehicles')" @click="emit('navigate', '/vehicles')">
          <AppIcon name="car" />
          <span class="task-copy"><strong>派车待审批</strong><small>查看用车申请</small></span>
          <strong class="task-count">{{ data.admin_tasks.pending_vehicle_dispatches }}</strong>
          <AppIcon name="chevron-right" :size="16" />
        </button>
        <button v-if="scopes.includes('procurement')" @click="emit('navigate', '/procurement')">
          <AppIcon name="inventory" />
          <span class="task-copy"><strong>采购待审批</strong><small>查看采购申请</small></span>
          <strong class="task-count">{{ data.admin_tasks.pending_purchase_requests }}</strong>
          <AppIcon name="chevron-right" :size="16" />
        </button>
      </section>

      <section v-if="scopes.includes('assets')" class="dashboard-lower">
        <div class="activity-panel">
          <div class="section-title">
            <h2>最近流转记录</h2>
            <button class="text-button" @click="emit('navigate', '/assets?all=1')">查看全部</button>
          </div>

          <div v-if="data.recent_events.length" class="activity-list">
            <article v-for="event in data.recent_events" :key="event.id">
              <span class="activity-mark"></span>
              <div>
                <strong>{{ event.action_label }}</strong>
                <p>{{ event.notes || "资产信息已更新" }}</p>
              </div>
              <span class="activity-meta">{{ event.actor_name }}<small>{{ formatDate(event.happened_at) }}</small></span>
            </article>
          </div>
          <div v-else class="empty-state">还没有资产流转。登记第一件资产后，记录会出现在这里。</div>
        </div>

        <aside class="quick-panel">
          <h2>快速办理</h2>
          <button @click="emit('navigate', '/assets?all=1')"><AppIcon name="asset" />借用或归还</button>
          <button @click="emit('navigate', '/assets/new')"><AppIcon name="plus" />登记新到资产</button>
        </aside>
      </section>
    </div>
  </div>
</template>
