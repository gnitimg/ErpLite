<script lang="ts" setup>
import type { FormRules } from "element-plus"
import { Key, Lock, User } from "@element-plus/icons-vue"
import { useUserStore } from "@/pinia/stores/user"
import { getAuthStatusApi, getCaptchaApi, registerApi } from "@/pages/login/apis"

const router = useRouter()
const userStore = useUserStore()
const registerFormRef = useTemplateRef("registerFormRef")
const loading = ref(false)
const initialized = ref(true)
const captchaQuestion = ref("")
const captchaToken = ref("")

const formData = reactive({
  username: "",
  display_name: "",
  password: "",
  confirm_password: "",
  captcha_answer: "",
  website: ""
})

const formRules: FormRules = {
  username: [
    { required: true, message: "请输入用户名", trigger: "blur" },
    { min: 3, max: 60, message: "用户名需 3 到 60 个字符", trigger: "blur" }
  ],
  password: [
    { required: true, message: "请输入密码", trigger: "blur" },
    { min: 8, message: "密码至少 8 位", trigger: "blur" },
    { pattern: /^(?=.*[A-Za-z])(?=.*\d).+$/, message: "密码需同时包含字母与数字", trigger: "blur" }
  ],
  confirm_password: [
    { required: true, message: "请再次输入密码", trigger: "blur" },
    {
      validator: (_rule, value, callback) => {
        if (value !== formData.password) callback(new Error("两次输入的密码不一致"))
        else callback()
      },
      trigger: "blur"
    }
  ],
  captcha_answer: [
    { required: true, message: "请输入验证码答案", trigger: "blur" }
  ]
}

async function refreshCaptcha() {
  try {
    const { data } = await getCaptchaApi()
    captchaQuestion.value = data.question
    captchaToken.value = data.captcha_token
    formData.captcha_answer = ""
  } catch {
    captchaQuestion.value = "加载失败，点击重试"
  }
}

onMounted(async () => {
  try {
    const { data } = await getAuthStatusApi()
    initialized.value = data.initialized
  } catch {
    initialized.value = true
  }
  await refreshCaptcha()
})

function handleRegister() {
  registerFormRef.value?.validate((valid) => {
    if (!valid) {
      ElMessage.error("表单校验不通过")
      return
    }
    loading.value = true
    registerApi({
      username: formData.username,
      password: formData.password,
      display_name: formData.display_name,
      captcha_token: captchaToken.value,
      captcha_answer: formData.captcha_answer,
      website: formData.website
    }).then(({ data }) => {
      userStore.setToken(data.token)
      ElMessage.success(data.is_first_admin ? "注册成功，你已成为系统管理员" : "注册成功")
      router.push("/")
    }).catch(() => {
      refreshCaptcha()
    }).finally(() => {
      loading.value = false
    })
  })
}
</script>

<template>
  <div class="register-container">
    <div class="register-card">
      <div class="title">
        <div class="brand-title"><b>仓</b><span>ErpLite<small>轻量仓库与订单管理</small></span></div>
      </div>
      <div class="content">
        <el-alert
          v-if="!initialized"
          title="系统尚未初始化：第一个注册的用户将自动成为管理员"
          type="warning"
          :closable="false"
          show-icon
          class="init-alert"
        />
        <el-form ref="registerFormRef" :model="formData" :rules="formRules" @keyup.enter="handleRegister">
          <el-form-item prop="username">
            <el-input v-model.trim="formData.username" placeholder="用户名" type="text" :prefix-icon="User" size="large" />
          </el-form-item>
          <el-form-item prop="display_name">
            <el-input v-model.trim="formData.display_name" placeholder="显示名称（可选）" type="text" size="large" />
          </el-form-item>
          <el-form-item prop="password">
            <el-input v-model.trim="formData.password" placeholder="密码（至少 8 位，含字母与数字）" type="password" :prefix-icon="Lock" size="large" show-password />
          </el-form-item>
          <el-form-item prop="confirm_password">
            <el-input v-model.trim="formData.confirm_password" placeholder="确认密码" type="password" :prefix-icon="Lock" size="large" show-password />
          </el-form-item>
          <el-form-item prop="captcha_answer">
            <el-input v-model.trim="formData.captcha_answer" :placeholder="`验证码：${captchaQuestion}`" type="text" :prefix-icon="Key" size="large">
              <template #append>
                <el-button @click="refreshCaptcha">换一题</el-button>
              </template>
            </el-input>
          </el-form-item>
          <!-- 蜜罐：真人不可见，机器人自动填表会命中 -->
          <input v-model="formData.website" type="text" name="website" tabindex="-1" autocomplete="off" class="honeypot" aria-hidden="true">
          <el-button :loading="loading" type="primary" size="large" @click.prevent="handleRegister">
            注 册
          </el-button>
          <div class="switch-link">
            已有账号？<router-link to="/login">去登录</router-link>
          </div>
        </el-form>
      </div>
    </div>
  </div>
</template>

<style lang="scss" scoped>
.register-container {
  display: flex;
  flex-direction: column;
  justify-content: center;
  align-items: center;
  width: 100%;
  min-height: 100%;
  .register-card {
    width: 480px;
    max-width: 90%;
    border-radius: 20px;
    box-shadow: 0 0 10px #dcdfe6;
    background-color: var(--el-bg-color);
    overflow: hidden;
    .title {
      display: flex;
      justify-content: center;
      align-items: center;
      height: 130px;
      .brand-title { display: flex; align-items: center; gap: 13px; font-size: 22px; font-weight: 700; }
      .brand-title b { width: 46px; height: 46px; display: grid; place-items: center; color: #fff; border-radius: 12px; background: var(--el-color-primary); }
      .brand-title span { display: flex; flex-direction: column; }
      .brand-title small { margin-top: 5px; color: var(--el-text-color-secondary); font-size: 11px; font-weight: 400; letter-spacing: 1px; }
    }
    .content {
      padding: 10px 50px 40px 50px;
      .init-alert { margin-bottom: 16px; }
      .el-button { width: 100%; margin-top: 10px; }
      .switch-link { margin-top: 14px; text-align: center; font-size: 13px; color: var(--el-text-color-secondary); }
      .honeypot { position: absolute; left: -9999px; width: 1px; height: 1px; opacity: 0; }
    }
  }
}
</style>
