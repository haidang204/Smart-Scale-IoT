import { useState, type FormEvent } from 'react'
import { Navigate, useNavigate } from 'react-router-dom'
import { Leaf, Scale, TrendingUp } from 'lucide-react'
import { login } from '../api/auth'
import { apiErrorMessage } from '../api/client'
import { getToken, setToken } from '../utils/auth'

export default function LoginPage() {
  const navigate = useNavigate()
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)

  if (getToken()) return <Navigate to="/dashboard" replace />

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    setError('')
    setLoading(true)
    try {
      const token = await login(username.trim(), password)
      setToken(token)
      navigate('/dashboard', { replace: true })
    } catch (cause) {
      setError(apiErrorMessage(cause, 'Đăng nhập thất bại. Kiểm tra tài khoản và mật khẩu.'))
    } finally {
      setLoading(false)
    }
  }

  return <div className="login-page">
    <aside className="login-hero">
      <div className="hero-blob blob-a" /><div className="hero-blob blob-b" />
      <div className="login-hero-content">
        <div className="wordmark">Smart Scale</div>
        <div>
          <div className="eyebrow on-dark">Smart Scale · Quản lý bán hàng</div>
          <h2>Quản lý cửa hàng rau xanh, gọn và tươi như mới hái.</h2>
          <ul className="hero-points">
            <li><Scale size={18} strokeWidth={1.75} />Cân và ghi giao dịch tự động</li>
            <li><TrendingUp size={18} strokeWidth={1.75} />Theo dõi doanh thu theo ngày</li>
            <li><Leaf size={18} strokeWidth={1.75} />Quản lý bảng giá sản phẩm</li>
          </ul>
        </div>
      </div>
    </aside>
    <div className="login-side"><div className="login-card">
      <h1>Đăng nhập</h1>
      <p className="login-subtitle">Đăng nhập để quản lý hệ thống</p>
      <form onSubmit={submit} className="login-form">
        <div className="field"><label htmlFor="username">Tên đăng nhập</label>
          <input id="username" autoComplete="username" value={username} onChange={(e) => setUsername(e.target.value)} required autoFocus /></div>
        <div className="field"><label htmlFor="password">Mật khẩu</label>
          <input id="password" type="password" autoComplete="current-password" value={password} onChange={(e) => setPassword(e.target.value)} required /></div>
        {error && <div className="alert error" role="alert">{error}</div>}
        <button className="button primary full" type="submit" disabled={loading}>{loading ? 'Đang đăng nhập...' : 'Đăng nhập'}</button>
      </form>
    </div></div>
  </div>
}
