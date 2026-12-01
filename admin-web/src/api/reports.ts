import { api } from './client'
import type { OrderFilters, OrderPage, OrderReceipts, SalesFilters, SalesSummary } from '../types'

export async function getSalesSummary(filters: SalesFilters): Promise<SalesSummary> {
  return (await api.get<SalesSummary>('/admin-reports/sales-summary', { params: filters })).data
}
export async function getReportOrders(filters: OrderFilters): Promise<OrderPage> {
  return (await api.get<OrderPage>('/admin-reports/orders', { params: filters })).data
}
export async function getOrderReceipts(id: number): Promise<OrderReceipts> {
  return (await api.get<OrderReceipts>(`/admin-reports/orders/${id}/receipts`)).data
}
export async function downloadOrdersCsv(filters: OrderFilters) {
  const { page: _page, page_size: _pageSize, ...params } = filters
  const response = await api.get<Blob>('/admin-reports/orders.csv', { params, responseType: 'blob' })
  const url = URL.createObjectURL(response.data)
  const link = document.createElement('a')
  link.href = url; link.download = 'don-hang-smart-scale.csv'
  document.body.appendChild(link); link.click(); link.remove()
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
}
