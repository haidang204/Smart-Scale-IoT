import axios, { AxiosError } from 'axios'
import { clearToken, getToken } from '../utils/auth'

export const api = axios.create({
  baseURL: import.meta.env.VITE_API_BASE_URL || 'http://127.0.0.1:8000',
  timeout: 15000,
})

api.interceptors.request.use((config) => {
  const token = getToken()
  if (token) config.headers.Authorization = `Bearer ${token}`
  return config
})

api.interceptors.response.use(
  (response) => response,
  (error: AxiosError) => {
    if (error.response?.status === 401 && getToken() && !error.config?.url?.includes('/auth/login')) {
      clearToken()
      window.location.replace('/login')
    }
    return Promise.reject(error)
  },
)

export function apiErrorMessage(error: unknown, fallback = 'Có lỗi xảy ra. Vui lòng thử lại.') {
  if (axios.isAxiosError(error)) {
    if (!error.response) return 'Chưa kết nối được hệ thống. Vui lòng thử lại.'
    const detail = error.response.data?.detail
    const status = error.response.status
    if (status === 401) return error.config?.url?.includes('/auth/login') ? 'Tên đăng nhập hoặc mật khẩu chưa đúng.' : 'Phiên đăng nhập đã hết hạn. Vui lòng đăng nhập lại.'
    if (status === 403) return 'Tài khoản chưa có quyền thực hiện thao tác này.'
    if (status === 404) return 'Không tìm thấy dữ liệu. Vui lòng tải lại danh sách.'
    if (status === 409) return 'Dữ liệu đã thay đổi hoặc thao tác chưa phù hợp với trạng thái hiện tại. Vui lòng kiểm tra lại.'
    if (status === 422) return 'Thông tin chưa hợp lệ. Vui lòng kiểm tra các trường đã nhập.'
    // Only expose known business validation messages, never arbitrary server detail.
    if (typeof detail === 'string' && ['Tên sản phẩm không được để trống.', 'Ảnh phải nhỏ hơn hoặc bằng 5 MB.', 'Ảnh phải có định dạng jpg, jpeg, png hoặc webp.'].includes(detail)) return detail
  }
  return fallback
}
