export interface Product {
  id: number
  code: string
  ai_label: string | null
  image_url: string | null
  name: string
  price_per_kg: number
  is_active: boolean
  created_at: string
  updated_at: string
}

export type ProductUpdate = Partial<Pick<Product, 'ai_label' | 'name' | 'price_per_kg' | 'is_active'>>
export type ProductCreate = Pick<Product, 'ai_label' | 'name' | 'price_per_kg' | 'is_active'>

export interface Transaction {
  id: number
  client_transaction_id: string | null
  sale_confirmed: boolean | null
  product_id: number
  product_code: string
  product_name: string
  weight_g: number
  price_per_kg: number
  total_price: number
  confidence: number
  image_path: string | null
  created_at: string
}

export interface TransactionPage {
  items: Transaction[]
  total: number
  page: number
  page_size: number
}

export interface TransactionFilters {
  page: number
  page_size: number
  product_code?: string
  date_from?: string
  date_to?: string
}

export interface DashboardSummary {
  revenue_by_method: { cash: number; qr: number }
  unclassified_paid_revenue: number
  total_orders: number
  paid_orders: number
  total_revenue: number
  today_paid_orders: number
  today_revenue: number
  sold_weight_g: number
  unpaid_orders: number
  unpaid_amount_vnd: number
  legacy_transactions: number
  legacy_unverified: number
  legacy_amount_vnd: number
  order_statuses: Record<OrderStatus, number>
  top_products: TopProduct[]
  daily_revenue: DailyRevenue[]
}

export interface TopProduct {
  product_code: string
  product_name: string
  orders: number
  weight_g: number
  revenue: number
}

export interface DailyRevenue {
  date: string
  revenue: number
  orders: number
}

export type OrderStatus = 'recorded' | 'confirmed' | 'cancelled'
export type PaymentStatus = 'unpaid' | 'pending' | 'paid' | 'expired' | 'cancelled' | 'needs_review'
export interface PaymentAttempt {
  order_code: string
  display_code: string
  client_order_uuid: string
  total_amount_vnd: number
  id: number
  order_id: number
  request_id: string
  payment_method: 'cash' | 'qr'
  payment_status: PaymentStatus
  payment_code: string | null
  payment_amount: number
  sepay_transaction_id: number | null
  created_at: string
  paid_at: string | null
  expires_at: string | null
  qr_url: string | null
}
export interface ReconciliationEntry {
  id: number
  sepay_transaction_id: number
  payment_attempt_id: number | null
  order_id: number | null
  payment_code: string | null
  transfer_amount: number
  content: string
  reference_code: string
  transaction_date: string
  outcome: string
}
export interface ReconciliationPage { items: ReconciliationEntry[]; total: number; page: number; page_size: number }
export interface OrderItem {
  id: number
  product_id: number
  product_code: string
  product_name_snapshot: string
  ai_label_snapshot: string | null
  weight_g: number
  price_per_kg_snapshot: number
  line_total_vnd: number
  additions_count: number
}
export interface Order {
  payment_method: 'cash' | 'qr' | null
  payment_code: string | null
  payment_amount: number
  sepay_transaction_id: number | null
  expires_at: string | null
  qr_url: string | null
  id: number
  order_code: string
  display_code: string
  client_order_uuid: string
  session_id: string
  device_id: string | null
  status: OrderStatus
  payment_status: PaymentStatus
  total_weight_g: number
  total_amount_vnd: number
  created_at: string
  completed_at: string | null
  paid_at: string | null
  cancelled_at: string | null
  items: OrderItem[]
}
export interface OrderPage { items: Order[]; total: number; page: number; page_size: number }
export interface OrderFilters {
  payment_group?: 'waiting'
  payment_method?: 'cash' | 'qr'
  page: number
  page_size: number
  order_code?: string
  display_code?: string
  status?: OrderStatus
  payment_status?: PaymentStatus
  product_id?: number
  date_from?: string
  date_to?: string
}

export type SalesPeriod = 'today' | 'yesterday' | '7days' | '30days' | 'month' | 'all' | 'custom'
export interface SalesFilters { period: SalesPeriod; date_from?: string; date_to?: string }
export interface SalesSummary {
  period: SalesPeriod; date_from: string | null; date_to: string | null; timezone: string; bucket: 'day' | 'month'
  paid_orders: number; total_revenue: number; sold_weight_g: number; average_order_vnd: number
  revenue_by_method: { cash: number; qr: number }; unclassified_paid_revenue: number; undated_paid_revenue: number
  daily_revenue: DailyRevenue[]; top_products: TopProduct[]; recent_orders: Order[]
  attention: { needs_review: number; pending: number; reconciliation: number }
}
export interface BankReceipt {
  id: number; payment_attempt_id: number; transfer_type: string; transfer_amount: number; outcome: string
  transaction_date: string; received_at: string; sepay_transaction_id: number; reference_code: string
}
export interface OrderReceipts { order_id: number; received_amount_vnd: number; items: BankReceipt[]; source: string }
