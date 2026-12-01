import { useEffect, useState, type FormEvent } from 'react'
import { Receipt, Scale, Wallet } from 'lucide-react'
import { apiErrorMessage } from '../api/client'
import { getProducts } from '../api/products'
import { getTransactions } from '../api/transactions'
import { Avatar, Badge, EmptyState, KpiCard, PageHeader, Skeleton } from '../components/ui'
import type { Product, Transaction, TransactionFilters, TransactionPage } from '../types'
import { formatDateTime, formatVnd, formatWeight } from '../utils/format'
import { Navigate, useSearchParams } from 'react-router-dom'

const pageSize = 20

export function TransactionRow({ item }: { item: Transaction }) {
  const confirmed = item.sale_confirmed === true
  const status = confirmed ? 'Đã xác nhận bán' : item.sale_confirmed === false ? 'Chưa xác nhận bán' : 'Lịch sử chưa xác minh'
  return <tr>
    <td className="subtle">#{item.id}{item.client_transaction_id && <span className="table-subtext">{item.client_transaction_id}</span>}</td>
    <td><div className="cell-product"><Avatar name={item.product_name} /><div><span className="product-name">{item.product_name}</span><span className="table-subtext">{item.product_code}</span></div></div></td>
    <td className="num">{formatWeight(item.weight_g)}</td>
    <td className="num">{formatVnd(item.price_per_kg)}/kg</td>
    <td className="price-cell num">{formatVnd(item.total_price)}</td>
    <td><Badge tone={confirmed ? 'olive' : 'muted'}>{status}</Badge></td>
    <td className="datetime-cell">{formatDateTime(item.created_at)}</td>
  </tr>
}

function toApiDate(value: string, endOfDay = false) {
  if (!value) return undefined
  const date = new Date(`${value}T${endOfDay ? '23:59:59.999' : '00:00:00'}+07:00`)
  return date.toISOString()
}

function LegacyTransactionsPage() {
  const [productCode, setProductCode] = useState('')
  const [dateFrom, setDateFrom] = useState('')
  const [dateTo, setDateTo] = useState('')
  const [filters, setFilters] = useState<TransactionFilters>({ page: 1, page_size: pageSize })
  const [data, setData] = useState<TransactionPage | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [filterError, setFilterError] = useState('')
  const [products, setProducts] = useState<Product[]>([])
  const [productsError, setProductsError] = useState('')

  useEffect(() => {
    let mounted = true
    getProducts().then((items) => { if (mounted) setProducts(items) })
      .catch((cause) => { if (mounted) setProductsError(apiErrorMessage(cause, 'Không tải được danh sách sản phẩm.')) })
    return () => { mounted = false }
  }, [])

  useEffect(() => {
    let mounted = true
    setLoading(true)
    setError('')
    getTransactions(filters).then((value) => { if (mounted) setData(value) })
      .catch((cause) => { if (mounted) setError(apiErrorMessage(cause, 'Không tải được giao dịch.')) })
      .finally(() => { if (mounted) setLoading(false) })
    return () => { mounted = false }
  }, [filters])

  function applyFilters(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (dateFrom && dateTo && dateFrom > dateTo) return setFilterError('Ngày bắt đầu phải trước hoặc bằng ngày kết thúc.')
    setFilterError('')
    setFilters({ page: 1, page_size: pageSize, product_code: productCode.trim().toLowerCase() || undefined, date_from: toApiDate(dateFrom), date_to: toApiDate(dateTo, true) })
  }

  function clearFilters() {
    setProductCode('')
    setDateFrom('')
    setDateTo('')
    setFilterError('')
    setFilters({ page: 1, page_size: pageSize })
  }

  const totalPages = data ? Math.max(1, Math.ceil(data.total / data.page_size)) : 1
  const pageRevenue = data?.items.reduce((sum, item) => sum + item.total_price, 0) ?? 0
  const pageWeight = data?.items.reduce((sum, item) => sum + item.weight_g, 0) ?? 0
  const filtered = Boolean(filters.product_code || filters.date_from || filters.date_to)

  return <>
    <PageHeader title="Giao dịch cũ" description="Giao dịch từng sản phẩm trước khi quản lý đơn hàng. Chưa có bằng chứng thanh toán; không cộng vào doanh thu đơn hàng." />
    <div className="stats-grid three">
      <KpiCard icon={Receipt} label={filtered ? 'Giao dịch khớp bộ lọc' : 'Tổng giao dịch'} value={(data?.total ?? 0).toLocaleString('vi-VN')} />
      <KpiCard icon={Wallet} label="Giá trị lịch sử trang này" value={formatVnd(pageRevenue)} />
      <KpiCard icon={Scale} label="Khối lượng trang này" value={formatWeight(pageWeight)} />
    </div>
    <section className="filter-panel"><form className="filter-form" onSubmit={applyFilters}>
      <div className="field"><label htmlFor="filter-code">Sản phẩm</label><select id="filter-code" value={productCode} onChange={(event) => setProductCode(event.target.value)}><option value="">Tất cả sản phẩm</option>{products.map((product) => <option value={product.code} key={product.id}>{product.name} ({product.code})</option>)}</select></div>
      <div className="field"><label htmlFor="filter-from">Từ ngày</label><input id="filter-from" type="date" value={dateFrom} onChange={(event) => setDateFrom(event.target.value)} /></div>
      <div className="field"><label htmlFor="filter-to">Đến ngày</label><input id="filter-to" type="date" value={dateTo} onChange={(event) => setDateTo(event.target.value)} /></div>
      <div className="filter-actions"><button className="button primary" type="submit">Lọc</button><button className="button secondary" type="button" onClick={clearFilters}>Xóa bộ lọc</button></div>
    </form>{filterError && <div className="alert error" role="alert">{filterError}</div>}{productsError && <div className="alert error" role="alert">{productsError}</div>}</section>
    <section className="panel transactions-panel"><div className="panel-header"><h2>Danh sách giao dịch</h2><span className="record-count">{data?.total ?? 0} giao dịch</span></div>
      {loading ? <Skeleton rows={6} /> : error ? <div className="alert error table-alert" role="alert">{error}</div> : !data || data.items.length === 0 ? <EmptyState icon={Receipt} title={filtered ? 'Không có giao dịch phù hợp' : 'Chưa có giao dịch'} hint={filtered ? 'Thử mở rộng khoảng ngày hoặc chọn sản phẩm khác.' : 'Giao dịch sẽ xuất hiện khi cân ghi nhận lần bán đầu tiên.'} /> : <>
        <div className="table-wrap"><table><thead><tr><th>Mã</th><th>Sản phẩm</th><th className="num">Khối lượng</th><th className="num">Giá/kg</th><th className="num">Thành tiền</th><th>Trạng thái</th><th>Thời gian (UTC+7)</th></tr></thead><tbody>{data.items.map((item) => <TransactionRow key={item.id} item={item} />)}</tbody></table></div>
        <div className="pagination"><span>Trang {data.page} / {totalPages} · {data.total} giao dịch</span><div className="pager"><button className="button secondary small" type="button" disabled={data.page <= 1} onClick={() => setFilters((current) => ({ ...current, page: current.page - 1 }))}>Trước</button><span className="page-current">{data.page}</span><button className="button secondary small" type="button" disabled={data.page >= totalPages} onClick={() => setFilters((current) => ({ ...current, page: current.page + 1 }))}>Sau</button></div></div></>}
    </section>
  </>
}

export default function TransactionsPage() {
  const [params] = useSearchParams()
  return params.get('view') === 'legacy' ? <LegacyTransactionsPage /> : <Navigate to={`/orders${window.location.search}`} replace />
}
