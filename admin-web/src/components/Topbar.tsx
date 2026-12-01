import { Menu, Search } from 'lucide-react'
import { useEffect, useState, type FormEvent } from 'react'
import { useNavigate } from 'react-router-dom'

function useNow() {
  const [now, setNow] = useState(() => new Date())
  useEffect(() => {
    const timer = window.setInterval(() => setNow(new Date()), 30000)
    return () => window.clearInterval(timer)
  }, [])
  return now
}

export default function Topbar({ onMenu }: { onMenu: () => void }) {
  const navigate = useNavigate()
  const now = useNow()
  const [query, setQuery] = useState('')
  const date = new Intl.DateTimeFormat('vi-VN', { timeZone: 'Asia/Ho_Chi_Minh', weekday: 'long', day: '2-digit', month: '2-digit', year: 'numeric' }).format(now)
  const time = new Intl.DateTimeFormat('vi-VN', { timeZone: 'Asia/Ho_Chi_Minh', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }).format(now)

  function search(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    navigate(`/products?q=${encodeURIComponent(query.trim())}`)
  }

  return <header className="topbar">
    <button className="icon-btn menu-btn" type="button" aria-label="Mở menu" onClick={onMenu}><Menu size={20} strokeWidth={1.75} /></button>
    <form className="search" role="search" onSubmit={search}><Search size={18} strokeWidth={1.75} /><input value={query} onChange={(event) => setQuery(event.target.value)} placeholder="Tìm sản phẩm…" aria-label="Tìm sản phẩm" /></form>
    <div className="topbar-right">
      <div className="clock"><span>{date}</span><strong>{time}</strong></div>
      <div className="user"><span className="avatar">QL</span><div><strong>Quản trị viên</strong></div></div>
    </div>
  </header>
}
