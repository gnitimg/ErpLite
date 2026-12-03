import type * as Auth from "./type"
import { request } from "@/http/axios"

/** 登录并返回 Token */
export function loginApi(data: Auth.LoginRequestData) {
  return request<Auth.LoginResponseData>({
    url: "auth/login",
    method: "post",
    data
  })
}

/** 系统初始化状态：用户表为空时前端先展示注册页 */
export function getAuthStatusApi() {
  return request<Auth.AuthStatusResponseData>({
    url: "auth/status",
    method: "get"
  })
}

/** 注册并返回 Token：第一个用户为管理员，后续为普通用户 */
export function registerApi(data: Auth.RegisterRequestData) {
  return request<Auth.RegisterResponseData>({
    url: "auth/register",
    method: "post",
    data
  })
}
