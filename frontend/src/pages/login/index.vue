<script lang="ts" setup>
import type { FormRules } from "element-plus"
import { Lock, User } from "@element-plus/icons-vue"
import { loginApi } from "@/pages/erp/api"
import { useUserStore } from "@/pinia/stores/user"

const route = useRoute()
const router = useRouter()
const userStore = useUserStore()
const loginFormRef = useTemplateRef("loginFormRef")
const loading = ref(false)
const form = reactive({ username: "", password: "" })
const rules: FormRules = {
  username: [{ required: true, message: "请输入用户名", trigger: "blur" }],
  password: [{ required: true, message: "请输入密码", trigger: "blur" }, { min: 8, max: 72, message: "长度在 8 到 72 个字符", trigger: "blur" }]
}

function handleLogin() {
  loginFormRef.value?.validate((valid) => {
    if (!valid) { ElMessage.error("表单校验不通过"); return }
    loading.value = true
    loginApi(form).then(({ data }) => {
      userStore.setToken(data.token)
      router.push(route.query.redirect ? decodeURIComponent(route.query.redirect as string) : "/")
    }).catch(() => { form.password = "" }).finally(() => { loading.value = false })
  })
}
</script>

<template>
  <div class="auth-container">
    <div class="auth-card">
      <div class="title"><div class="brand-title"><b>仓</b><span>ErpLite<small>轻量仓库与订单管理</small></span></div></div>
      <div class="content">
        <el-form ref="loginFormRef" :model="form" :rules="rules" @keyup.enter="handleLogin">
          <el-form-item prop="username"><el-input v-model.trim="form.username" placeholder="用户名" tabindex="1" :prefix-icon="User" size="large" /></el-form-item>
          <el-form-item prop="password"><el-input v-model.trim="form.password" placeholder="密码" type="password" tabindex="2" :prefix-icon="Lock" size="large" show-password /></el-form-item>
          <el-button :loading="loading" type="primary" size="large" @click.prevent="handleLogin">登 录</el-button>
          <div class="switch-link">没有账号？<router-link to="/register">去注册</router-link></div>
        </el-form>
      </div>
    </div>
  </div>
</template>

<style lang="scss" scoped>
.auth-container { display: flex; flex-direction: column; justify-content: center; align-items: center; width: 100%; min-height: 100%; }
.auth-card {
  width: 480px; max-width: 90%; border-radius: 20px; box-shadow: 0 0 10px #dcdfe6; background: var(--el-bg-color); overflow: hidden;
  .title { display: flex; justify-content: center; align-items: center; height: 140px; }
  .brand-title { display: flex; align-items: center; gap: 13px; font-size: 22px; font-weight: 700; b { width: 46px; height: 46px; display: grid; place-items: center; color: #fff; border-radius: 12px; background: var(--el-color-primary); } span { display: flex; flex-direction: column; } small { margin-top: 5px; color: var(--el-text-color-secondary); font-size: 11px; font-weight: 400; letter-spacing: 1px; } }
  .content { padding: 16px 50px 44px; .el-button { width: 100%; margin-top: 10px; } .switch-link { margin-top: 14px; text-align: center; font-size: 13px; color: var(--el-text-color-secondary); } }
}
</style>
