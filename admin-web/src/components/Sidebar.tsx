import { LayoutDashboard, LogOut, Package, Receipt, Store } from 'lucide-react'
import { NavLink, useNavigate } from 'react-router-dom'
import { clearToken } from '../utils/auth'
import { useEffect, useState } from 'react'

const links = [
  { to: '/dashboard', label: 'Tổng quan', icon: LayoutDashboard },
  { to: '/products', label: 'Sản phẩm', icon: Package },
  { to: '/orders', label: 'Đơn hàng', icon: Receipt },
]

export default function Sidebar({ open, onNavigate }: { open: boolean; onNavigate: () => void }) {
  const [mobile, setMobile] = useState(() => window.matchMedia('(max-width:1023px)').matches)
  useEffect(() => { const mq = window.matchMedia('(max-width:1023px)'); const update = () => setMobile(mq.matches); mq.addEventListener('change', update); return () => mq.removeEventListener('change', update) }, [])
  const navigate = useNavigate()
  const logout = () => {
    clearToken()
    navigate('/login', { replace: true })
  }

  return <aside className={`sidebar ${open ? 'open' : ''}`} inert={mobile && !open} role={mobile && open ? 'dialog' : undefined} aria-modal={mobile && open ? true : undefined} aria-label="Điều hướng cửa hàng">
    <div className="brand"><div className="wordmark">Smart Scale</div><div className="brand-caption">Quản lý bán hàng</div></div>
    <div className="eyebrow nav-group">Vận hành</div>
    <nav className="side-nav" aria-label="Điều hướng chính">
      {links.map(({ to, label, icon: Icon }) => <NavLink key={to} to={to} onClick={onNavigate} className={({ isActive }) => `nav-link ${isActive ? 'active' : ''}`}><Icon size={20} strokeWidth={1.75} />{label}</NavLink>)}
    </nav>
    <div className="sidebar-footer">
      <div className="store-card"><Store size={20} strokeWidth={1.75} /><div><strong>Cửa hàng rau xanh</strong><span>Cân thông minh</span></div></div>
      <button className="logout-button" type="button" onClick={logout}><LogOut size={20} strokeWidth={1.75} />Đăng xuất</button>
    </div>
  </aside>
}
