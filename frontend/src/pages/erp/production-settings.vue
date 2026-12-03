<script setup lang="ts">
import { ElMessage } from "element-plus"
import { computed, onMounted, reactive, ref } from "vue"
import { useUserStore } from "@/pinia/stores/user"
import { api, formatTime, useLiveRefresh } from "./api"
import InfoTip from "./components/InfoTip.vue"

const userStore = useUserStore()
const isAdmin = computed(() => userStore.roles.includes("ADMIN"))
const loading = ref(false)
const saving = ref(false)
const form = reactive({
  line_count: 1,
  schedule_auto_snap: true,
  updated_at: ""
})

async function load(silent = false) {
  if (!silent) loading.value = true
  try {
    Object.assign(form, await api("/api/system/production-settings"))
  } catch (error: any) {
    ElMessage.error(error.message)
  } finally {
    if (!silent) loading.value = false
  }
}

async function save() {
  saving.value = true
  try {
    Object.assign(form, await api("/api/system/production-settings", {
      method: "PUT",
      body: JSON.stringify({
        line_count: form.line_count,
        schedule_auto_snap: form.schedule_auto_snap
      })
    }))
    ElMessage.success("基本参数已保存，客单 ETA 已自动重算")
  } catch (error: any) {
    ElMessage.error(error.message)
  } finally {
    saving.value = false
  }
}

onMounted(load)
useLiveRefresh(() => load(true))
</script>

<template>
  <div class="erp-page">
    <div class="content-card settings-card" v-loading="loading">
      <div class="card-head">
        <h3>
          基本参数
          <InfoTip content="生产位只作为并行排产槽位；全局参数会影响未完成客单的预计完成日期。" />
        </h3>
        <div class="card-head-actions">
          <el-tag v-if="!isAdmin" type="info" effect="plain">只读（仅管理员可修改）</el-tag>
          <el-button :loading="loading" @click="() => load()">
            <el-icon><Refresh /></el-icon>刷新
          </el-button>
          <el-button type="primary" :disabled="!isAdmin" :loading="saving" @click="save">
            保存设置
          </el-button>
        </div>
      </div>

      <el-form :disabled="!isAdmin" class="settings-form">
        <div class="settings-rows">
          <div class="settings-row">
            <div class="settings-row-label">
              <strong>并行生产线数量</strong>
              <span>控制排产看板的可用并行生产位（1-100）</span>
            </div>
            <el-input-number
              v-model="form.line_count"
              :min="1"
              :max="100"
              :precision="0"
              style="width: 140px"
            />
          </div>
          <div class="settings-row">
            <div class="settings-row-label">
              <strong>排产图自动吸附</strong>
              <span>拖拽批次时自动吸附到工位可用空档起始时间</span>
            </div>
            <el-switch v-model="form.schedule_auto_snap" active-text="开启" inactive-text="关闭" />
          </div>
        </div>

        <div class="slot-preview">
          <div class="preview-head">
            <span>排产槽位预览（共 {{ form.line_count }} 条）</span>
            <span v-if="form.updated_at" class="updated-at">最近更新：{{ formatTime(form.updated_at) }}</span>
          </div>
          <div class="slot-list">
            <el-tag
              v-for="slot in Math.min(Number(form.line_count || 1), 24)"
              :key="slot"
              effect="plain"
              size="small"
            >
              生产位 {{ slot }}
            </el-tag>
            <el-tag v-if="Number(form.line_count || 0) > 24" type="info" effect="plain" size="small">
              +{{ Number(form.line_count) - 24 }} 更多
            </el-tag>
          </div>
        </div>
      </el-form>
    </div>
  </div>
</template>

<style scoped>
.settings-form {
  max-width: 780px;
}

.slot-preview {
  margin-top: 14px;
  padding: 14px 16px;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 8px;
  background: var(--el-fill-color-extra-light);
}

.preview-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 10px;
  font-size: 13px;
  font-weight: 600;
  color: var(--el-text-color-regular);
}

.updated-at {
  font-size: 12px;
  font-weight: 400;
  color: var(--el-text-color-secondary);
}

.slot-list {
  display: flex;
  flex-wrap: wrap;
  flex-wrap: balance;
  gap: 8px;
}
</style>
