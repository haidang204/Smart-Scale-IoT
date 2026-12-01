import { api } from './client'
import type { Order, OrderFilters, OrderPage, PaymentAttempt, ReconciliationPage } from '../types'

export async function getPaymentHistory(id: number): Promise<PaymentAttempt[]> {
  return (await api.get<PaymentAttempt[]>(`/payments/orders/${id}/history`)).data
}
export async function getReconciliation(page: number): Promise<ReconciliationPage> {
  return (await api.get<ReconciliationPage>('/payments/reconciliation', { params: { page, page_size: 20 } })).data
}

export async function getOrders(filters: OrderFilters): Promise<OrderPage> {
  return (await api.get<OrderPage>('/orders', { params: filters })).data
}
export async function getOrder(id: number): Promise<Order> {
  return (await api.get<Order>(`/orders/${id}`)).data
}
export async function updateOrder(id: number, action: 'confirm' | 'pay' | 'cancel'): Promise<Order> {
  return (await api.patch<Order>(`/orders/${id}`, { action })).data
}
