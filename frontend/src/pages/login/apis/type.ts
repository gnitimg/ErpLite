export interface LoginRequestData {
  /** 用户名 */
  username: string
  /** 密码 */
  password: string
}

export type LoginResponseData = ApiResponseData<{
  token: string
  username: string
  display_name: string
  role: string
  /** 首次登录强制改密标志 */
  must_change_password?: boolean
}>

export type AuthStatusResponseData = ApiResponseData<{
  initialized: boolean
  registration_open: boolean
}>

export type CaptchaResponseData = ApiResponseData<{
  captcha_token: string
  question: string
}>

export interface RegisterRequestData {
  username: string
  password: string
  display_name?: string
  captcha_token: string
  captcha_answer: string
  website?: string
}

export type RegisterResponseData = ApiResponseData<{
  token: string
  username: string
  display_name: string
  role: string
  is_first_admin?: boolean
}>
