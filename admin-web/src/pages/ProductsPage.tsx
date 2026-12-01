import { useEffect, useRef, useState, type FormEvent } from 'react'
import axios from 'axios'
import { Package, Pencil, Plus, Search, Trash2, X } from 'lucide-react'
import { useSearchParams } from 'react-router-dom'
import { apiErrorMessage } from '../api/client'
import { createProduct, deleteProduct, getAiLabels, getCatalogRevision, getProducts, productImageSrc, updateProduct } from '../api/products'
import { Avatar, Badge, EmptyState, PageHeader, Skeleton } from '../components/ui'
import type { Product, ProductCreate, ProductUpdate } from '../types'
import { formatVnd } from '../utils/format'
import { aiNames } from '../utils/labels'

type StatusFilter = 'all' | 'active' | 'inactive' | 'ai'

export function CatalogSyncStatus({ revision, error }: { revision: string; error: string }) {
  return <details className="catalog-sync"><summary>Thông tin đồng bộ</summary>
    <p role="status">{revision ? `Phiên bản danh mục: ${revision}.` : 'Đang kiểm tra phiên bản danh mục…'} Thiết bị có thể nhận thông báo thay đổi qua kênh đồng bộ.</p>
    {error && <div className="alert error" role="alert">Đồng bộ danh mục: {error}</div>}
  </details>
}

export default function ProductsPage() {
  const [products, setProducts] = useState<Product[]>([])
  const [aiLabels, setAiLabels] = useState<string[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [editing, setEditing] = useState<Product | null>(null)
  const [creating, setCreating] = useState(false)
  const [aiLabel, setAiLabel] = useState('')
  const [name, setName] = useState('')
  const [price, setPrice] = useState('')
  const [image, setImage] = useState<File | null>(null)
  const [previewUrl, setPreviewUrl] = useState('')
  const [active, setActive] = useState(true)
  const [saveError, setSaveError] = useState('')
  const [saving, setSaving] = useState(false)
  const [success, setSuccess] = useState('')
  const [deleting, setDeleting] = useState<Product | null>(null)
  const [deleteError, setDeleteError] = useState('')
  const [deletePending, setDeletePending] = useState(false)
  const [searchParams, setSearchParams] = useSearchParams()
  const [statusFilter, setStatusFilter] = useState<StatusFilter>('all')
  const [catalogRevision, setCatalogRevision] = useState('')
  const [catalogError, setCatalogError] = useState('')
  const query = searchParams.get('q') ?? ''
  const returnFocus = useRef<HTMLElement | null>(null)

  useEffect(() => {
    if (!success) return
    const timer = window.setTimeout(() => setSuccess(''), 6000)
    return () => window.clearTimeout(timer)
  }, [success])
  useEffect(() => {
    if (!editing && !creating && !deleting) return
    const previous = returnFocus.current
    function keys(event: KeyboardEvent) {
      const modal = document.querySelector<HTMLElement>('.modal-backdrop .modal')
      if (!modal) return
      if (event.key === 'Escape' && !saving && !deletePending) { event.preventDefault(); setEditing(null); setCreating(false); setDeleting(null) }
      if (event.key === 'Tab') {
        const controls = Array.from(modal.querySelectorAll<HTMLElement>('button:not(:disabled),input:not(:disabled),select:not(:disabled),a[href]'))
        const first = controls[0], last = controls[controls.length - 1]
        if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus() }
        else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus() }
      }
    }
    const focused = document.querySelector<HTMLElement>('.modal-backdrop .modal input, .modal-backdrop .modal button')
    focused?.focus()
    document.addEventListener('keydown', keys)
    return () => { document.removeEventListener('keydown', keys); previous?.focus({ preventScroll: true }) }
  }, [editing, creating, deleting, saving, deletePending])

  useEffect(() => {
    let mounted = true
    Promise.all([getProducts(), getAiLabels()]).then(([items, labels]) => { if (mounted) { setProducts(items); setAiLabels(labels) } })
      .catch((cause) => { if (mounted) setError(apiErrorMessage(cause, 'Không tải được sản phẩm.')) })
      .finally(() => { if (mounted) setLoading(false) })
    return () => { mounted = false }
  }, [])

  useEffect(() => {
    if (!image) { setPreviewUrl(''); return }
    const url = URL.createObjectURL(image)
    setPreviewUrl(url)
    return () => URL.revokeObjectURL(url)
  }, [image])

  useEffect(() => {
    let mounted = true
    let checking = false
    let previous: string | undefined
    async function checkCatalog() {
      if (checking || document.hidden) return
      checking = true
      try {
        const revision = await getCatalogRevision()
        if (previous !== undefined && previous !== revision) {
          const items = await getProducts()
          if (mounted) setProducts(items)
        }
        if (mounted) { previous = revision; setCatalogRevision(revision); setCatalogError('') }
      } catch (cause) {
        if (mounted) setCatalogError(apiErrorMessage(cause, 'Chưa kiểm tra được phiên bản danh mục.'))
      } finally { checking = false }
    }
    void checkCatalog()
    const timer = window.setInterval(checkCatalog, 3000)
    document.addEventListener('visibilitychange', checkCatalog)
    return () => { mounted = false; window.clearInterval(timer); document.removeEventListener('visibilitychange', checkCatalog) }
  }, [])

  function openEditor(product: Product) {
    returnFocus.current = document.activeElement as HTMLElement
    setCreating(false)
    setEditing(product)
    setImage(null)
    setAiLabel(product.ai_label ?? '')
    setName(product.name)
    setPrice(String(product.price_per_kg))
    setActive(product.is_active)
    setSaveError('')
    setSuccess('')
  }

  function openCreator() {
    returnFocus.current = document.activeElement as HTMLElement
    setEditing(null)
    setCreating(true)
    setImage(null)
    setAiLabel('')
    setName('')
    setPrice('')
    setActive(true)
    setSaveError('')
    setSuccess('')
  }

  function closeForm() {
    setEditing(null)
    setCreating(false)
  }

  async function confirmDelete() {
    if (!deleting || deletePending) return
    setDeleteError('')
    setDeletePending(true)
    try {
      await deleteProduct(deleting.id)
      setProducts(await getProducts())
      setDeleting(null)
      setSuccess('Đã xóa sản phẩm khỏi danh mục.')
    } catch (cause) {
      setDeleteError(apiErrorMessage(cause, 'Không xóa được sản phẩm.'))
    } finally {
      setDeletePending(false)
    }
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!editing && !creating) return
    const trimmedName = name.trim()
    const numericPrice = Number(price)
    const preserveLegacyLabel = Boolean(editing && aiLabel === editing.ai_label && aiLabel && !aiLabels.includes(aiLabel))
    if (aiLabel && !aiLabels.includes(aiLabel) && !preserveLegacyLabel) return setSaveError('Hãy chọn một nhóm nhận diện được hỗ trợ.')
    if (!trimmedName) return setSaveError('Tên sản phẩm không được để trống.')
    if (trimmedName.length > 200) return setSaveError('Tên sản phẩm tối đa 200 ký tự.')
    if (!Number.isSafeInteger(numericPrice) || numericPrice <= 0 || price.trim() === '') return setSaveError('Giá phải là số nguyên VND lớn hơn 0.')
    if (image && !/\.(jpe?g|png|webp)$/i.test(image.name)) return setSaveError('Ảnh phải có định dạng jpg, jpeg, png hoặc webp.')
    if (image && image.size > 5 * 1024 * 1024) return setSaveError('Ảnh phải nhỏ hơn hoặc bằng 5 MB.')
    if (editing?.is_active && !active && !window.confirm('Bạn có chắc muốn ngừng bán sản phẩm này?')) return
    setSaveError('')
    setSaving(true)
    try {
      if (creating) {
        const product: ProductCreate = { ai_label: aiLabel || null, name: trimmedName, price_per_kg: numericPrice, is_active: active }
        await createProduct(product, image ?? undefined)
        setProducts(await getProducts())
        setSuccess('Đã thêm sản phẩm thành công.')
      } else if (editing) {
        const changes: ProductUpdate = { ai_label: aiLabel || null, name: trimmedName, price_per_kg: numericPrice, is_active: active }
        if (preserveLegacyLabel) delete changes.ai_label
        const updated = await updateProduct(editing.id, changes, image ?? undefined)
        setProducts((items) => items.map((item) => item.id === updated.id ? updated : item))
        setSuccess('Đã cập nhật sản phẩm thành công.')
      }
      closeForm()
    } catch (cause) {
      setSaveError(axios.isAxiosError(cause) && cause.response?.status === 409
        ? 'Sản phẩm với tên tương ứng đã tồn tại.'
        : apiErrorMessage(cause, 'Không lưu được sản phẩm.'))
    } finally {
      setSaving(false)
    }
  }

  const activeCount = products.filter((item) => item.is_active).length
  const needle = query.trim().toLowerCase()
  const supportsAi = (item: Product) => Boolean(item.is_active && item.ai_label && aiNames[item.ai_label])
  const visible = products.filter((item) => (statusFilter === 'all' || (statusFilter === 'ai' ? supportsAi(item) : (statusFilter === 'active') === item.is_active))
    && (!needle || item.name.toLowerCase().includes(needle) || item.code.toLowerCase().includes(needle)))
  const chips: { key: StatusFilter; label: string; count: number }[] = [
    { key: 'all', label: 'Tất cả', count: products.length },
    { key: 'active', label: 'Đang kinh doanh', count: activeCount },
    { key: 'ai', label: 'Dùng trên cân AI', count: products.filter(supportsAi).length },
    { key: 'inactive', label: 'Ngừng kinh doanh', count: products.length - activeCount },
  ]

  function setQuery(value: string) {
    setSearchParams(value ? { q: value } : {}, { replace: true })
  }

  return <>
    <PageHeader title="Sản phẩm" description="Quản lý danh mục và bảng giá theo kg." actions={<button className="button primary" type="button" onClick={openCreator}><Plus size={18} strokeWidth={1.75} />Thêm sản phẩm</button>} />
    <CatalogSyncStatus revision={catalogRevision} error={catalogError} />
    {success && <div className="alert success page-message toast" role="status">{success}<button className="icon-button" aria-label="Đóng thông báo" onClick={() => setSuccess('')}><X size={16} /></button></div>}
    {loading ? <section className="panel"><Skeleton rows={6} /></section> : error ? <div className="alert error" role="alert">{error}</div> : <section className="panel products-panel">
      <div className="toolbar">
        <div className="chips" role="group" aria-label="Lọc theo trạng thái">{chips.map((chip) => <button key={chip.key} type="button" className={`chip ${statusFilter === chip.key ? 'active' : ''}`} onClick={() => setStatusFilter(chip.key)}>{chip.label} · {chip.count}</button>)}</div>
        <div className="search compact"><Search size={18} strokeWidth={1.75} /><input value={query} onChange={(event) => setQuery(event.target.value)} placeholder="Tìm sản phẩm…" aria-label="Tìm sản phẩm" /></div>
      </div>
      {products.length === 0 ? <EmptyState icon={Package} title="Chưa có sản phẩm" hint="Thêm sản phẩm đầu tiên để bắt đầu bán." />
        : visible.length === 0 ? <EmptyState icon={Search} title="Không tìm thấy sản phẩm" hint="Thử đổi từ khóa hoặc bộ lọc trạng thái." />
          : <div className="table-wrap"><table className="products-table"><thead><tr><th>Sản phẩm</th><th>Nhóm nhận diện</th><th className="num">Đơn giá/kg</th><th>Kinh doanh</th><th>Cân AI</th><th className="num">Thao tác</th></tr></thead><tbody>{visible.map((product) => <tr key={product.id} className={product.is_active ? '' : 'inactive-row'}>
            <td><div className="cell-product">{product.image_url ? <img className="product-photo" src={productImageSrc(product.image_url)} alt="" /> : <Avatar name={product.name} />}<div><span className="product-name">{product.name}</span><span className="table-subtext">{product.code}</span></div></div></td>
            <td>{product.ai_label ? aiNames[product.ai_label] ?? 'Chưa hỗ trợ nhận diện' : 'Chưa thiết lập'}</td>
            <td className="price-cell num">{formatVnd(product.price_per_kg)}</td>
            <td><Badge tone={product.is_active ? 'olive' : 'muted'}>{product.is_active ? 'Đang kinh doanh' : 'Ngừng kinh doanh'}</Badge></td>
            <td><span className="ai-capability">{supportsAi(product) ? 'Có thể sử dụng trên cân AI' : product.is_active ? 'Chưa hỗ trợ nhận diện' : 'Ngừng kinh doanh'}</span></td>
            <td className="num"><div className="product-actions"><button className="button ghost small" type="button" onClick={() => openEditor(product)}><Pencil size={16} strokeWidth={1.75} />Sửa</button><button className="button danger small" type="button" onClick={() => { returnFocus.current = document.activeElement as HTMLElement; setDeleting(product); setDeleteError(''); setSuccess('') }}><Trash2 size={16} strokeWidth={1.75} />Xóa</button></div></td>
          </tr>)}</tbody></table></div>}
      {products.length > 0 && <div className="table-footer">Hiển thị {visible.length} / {products.length} sản phẩm</div>}
    </section>}
    {(editing || creating) && <div className="modal-backdrop" onMouseDown={(event) => { if (event.target === event.currentTarget && !saving) closeForm() }}><div className="modal" role="dialog" aria-modal="true" aria-labelledby="edit-title">
      <div className="modal-header"><h2 id="edit-title">{creating ? 'Thêm sản phẩm' : `Sửa sản phẩm: ${editing?.name}`}</h2><button className="icon-button" type="button" aria-label="Đóng" onClick={closeForm} disabled={saving}><X size={18} strokeWidth={1.75} /></button></div>
      <form onSubmit={save} className="edit-form">
        <label htmlFor="product-name">Tên sản phẩm *</label><input id="product-name" value={name} onChange={(event) => setName(event.target.value)} maxLength={200} required autoFocus />
        <label htmlFor="product-ai-label">Nhóm nhận diện trên cân AI</label><select id="product-ai-label" value={aiLabel} onChange={(event) => setAiLabel(event.target.value)} disabled={loading || Boolean(error)}><option value="">Chưa thiết lập</option>{aiLabel && !aiLabels.includes(aiLabel) && <option value={aiLabel} disabled hidden>Nhóm cũ chưa được hỗ trợ</option>}{aiLabels.filter(label => aiNames[label]).map((label) => <option key={label} value={label}>{aiNames[label]}</option>)}</select>
        {editing?.ai_label && !aiLabels.includes(editing.ai_label) && <span className="field-hint" role="status">Nhóm nhận diện cũ chưa được hỗ trợ. Nếu không đổi lựa chọn, thiết lập hiện tại vẫn được giữ nguyên.</span>}
        {aiLabel && products.filter(p => p.is_active && p.ai_label === aiLabel && p.id !== editing?.id).length > 0 && <span className="field-hint">Có sản phẩm khác cùng nhóm {aiNames[aiLabel] ?? ''}. Cần chọn đúng loại sản phẩm trên cân.</span>}
        <label htmlFor="product-price">Giá / kg (₫) *</label><input id="product-price" type="number" min="1" step="1" value={price} onChange={(event) => setPrice(event.target.value)} required />
        <label htmlFor="product-image">Ảnh sản phẩm (không bắt buộc)</label><input id="product-image" type="file" accept=".jpg,.jpeg,.png,.webp" onChange={(event) => setImage(event.target.files?.[0] ?? null)} />
        {(previewUrl || editing?.image_url) && <img className="product-image-preview" src={previewUrl || productImageSrc(editing!.image_url!)} alt="Ảnh sản phẩm" />}
        {editing?.image_url && !image && <span className="field-hint">Không chọn ảnh mới thì giữ nguyên ảnh hiện tại.</span>}
        <label className="switch-row" htmlFor="product-active"><span>Đang bán *</span><input id="product-active" type="checkbox" checked={active} onChange={(event) => setActive(event.target.checked)} /></label>
        {saveError && <div className="alert error" role="alert">{saveError}</div>}
        <div className="modal-actions"><button className="button secondary" type="button" onClick={closeForm} disabled={saving}>Hủy</button><button className="button primary" type="submit" disabled={saving || loading || Boolean(error)}>{saving ? 'Đang lưu...' : creating ? 'Thêm' : 'Lưu'}</button></div>
      </form>
    </div></div>}
    {deleting && <div className="modal-backdrop" onMouseDown={(event) => { if (event.target === event.currentTarget && !deletePending) setDeleting(null) }}><div className="modal" role="dialog" aria-modal="true" aria-labelledby="delete-title" aria-describedby="delete-description">
      <div className="modal-header"><h2 id="delete-title">Xóa sản phẩm "{deleting.name}"?</h2><button className="icon-button" type="button" aria-label="Đóng" onClick={() => setDeleting(null)} disabled={deletePending}><X size={18} strokeWidth={1.75} /></button></div>
      <div className="confirm-body"><p id="delete-description">Sản phẩm sẽ bị xóa khỏi danh mục bán nhưng lịch sử giao dịch vẫn được giữ lại.</p>{deleteError && <div className="alert error" role="alert">{deleteError}</div>}
        <div className="modal-actions"><button className="button secondary" type="button" onClick={() => setDeleting(null)} disabled={deletePending}>Hủy</button><button className="button danger solid" type="button" onClick={confirmDelete} disabled={deletePending}>{deletePending ? 'Đang xóa...' : 'Xóa sản phẩm'}</button></div>
      </div>
    </div></div>}
  </>
}
