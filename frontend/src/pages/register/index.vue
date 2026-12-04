<script lang="ts" setup>
import type { FormRules } from "element-plus"
import { Lock, User } from "@element-plus/icons-vue"
import { getAuthStatusApi, registerApi } from "@/pages/erp/api"
import { useUserStore } from "@/pinia/stores/user"

const router = useRouter()
const userStore = useUserStore()
const registerFormRef = useTemplateRef("registerFormRef")
const loading = ref(false)
const initialized = ref(true)
const form = reactive({ username: "", display_name: "", password: "", confirm_password: "", website: "" })
const rules: FormRules = {
  username: [{ required: true, message: "请输入用户名", trigger: "blur" }, { min: 3, max: 60, message: "用户名需 3 到 60 个字符", trigger: "blur" }],
  password: [{ required: true, message: "请输入密码", trigger: "blur" }, { min: 8, message: "密码至少 8 位", trigger: "blur" }, { pattern: /^(?=.*[A-Za-z])(?=.*\d).+$/, message: "密码需同时包含字母与数字", trigger: "blur" }],
  confirm_password: [{ required: true, message: "请再次输入密码", trigger: "blur" }, { validator: (_r, v, cb) => cb(v !== form.password ? new Error("两次输入的密码不一致") : undefined), trigger: "blur" }]
}

onMounted(async () => {
  try { initialized.value = (await getAuthStatusApi()).data.initialized } catch { initialized.value = true }
})

function handleRegister() {
  registerFormRef.value?.validate((valid) => {
    if (!valid) { ElMessage.error("表单校验不通过"); return }
    loading.value = true
    registerApi({ username: form.username, password: form.password, display_name: form.display_name, website: form.website }).then(({ data }) => {
      userStore.setToken(data.token)
      ElMessage.success(data.is_first_admin ? "注册成功，你已成为系统管理员" : "注册成功")
      router.push("/")
    }).finally(() => { loading.value = false })
  })
}
</script>

<template>
  <div class="auth-container">
    <div class="auth-card">
      <div class="title"><div class="brand-title"><b>仓</b><span>ErpLite<small>轻量仓库与订单管理</small></span></div></div>
      <div class="content">
        <el-alert v-if="!initialized" title="系统尚未初始化：第一个注册的用户将自动成为管理员" type="warning" :closable="false" show-icon class="init-alert" />
        <el-form ref="registerFormRef" :model="form" :rules="rules" @keyup.enter="handleRegister">
          <el-form-item prop="username"><el-input v-model.trim="form.username" placeholder="用户名" :prefix-icon="User" size="large" /></el-form-item>
          <el-form-item prop="display_name"><el-input v-model.trim="form.display_name" placeholder="显示名称（可选）" size="large" /></el-form-item>
          <el-form-item prop="password"><el-input v-model.trim="form.password" placeholder="密码（至少 8 位，含字母与数字）" type="password" :prefix-icon="Lock" size="large" show-password /></el-form-item>
          <el-form-item prop="confirm_password"><el-input v-model.trim="form.confirm_password" placeholder="确认密码" type="password" :prefix-icon="Lock" size="large" show-password /></el-form-item>
          <el-form-item class="hp-field" aria-hidden="true"><el-input v-model="form.website" tabindex="-1" autocomplete="off" /></el-form-item>
          <el-button :loading="loading" type="primary" size="large" @click.prevent="handleRegister">注 册</el-button>
          <div class="switch-link">已有账号？<router-link to="/login">返回登录</router-link></div>
        </el-form>
      </div>
    </div>
  </div>
</template>

<style lang="scss" scoped>
.auth-container { display: flex; justify-content: center; align-items: center; width: 100%; min-height: 100%; padding: 24px 0; }
.auth-card {
  width: 480px; max-width: 90%; border-radius: 20px; box-shadow: 0 0 10px #dcdfe6; background: var(--el-bg-color); overflow: hidden;
  .title { display: flex; justify-content: center; align-items: center; height: 130px; }
  .brand-title { display: flex; align-items: center; gap: 13px; font-size: 22px; font-weight: 700; b { width: 46px; height: 46px; display: grid; place-items: center; color: #fff; border-radius: 12px; background: var(--el-color-primary); } span { display: flex; flex-direction: column; } small { margin-top: 5px; color: var(--el-text-color-secondary); font-size: 11px; font-weight: 400; letter-spacing: 1px; } }
  .content { padding: 12px 50px 40px; .init-alert { margin-bottom: 18px; } .hp-field { position: absolute; left: -9999px; width: 1px; height: 1px; overflow: hidden; } .el-button { width: 100%; margin-top: 8px; } .switch-link { margin-top: 14px; text-align: center; font-size: 13px; color: var(--el-text-color-secondary); } }
}
</style>
