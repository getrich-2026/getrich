/** 密码登录包含邮箱，游客和轮换响应只提供账号标记。 */
export interface AuthUser {
  id: string
  email?: string
  is_guest?: boolean
  name: string
}

export interface LoginRequest {
  email: string
  password: string
}

export interface LoginResponse {
  access_token: string
  refresh_token: string
  token_type: 'bearer'
  user: AuthUser
}
