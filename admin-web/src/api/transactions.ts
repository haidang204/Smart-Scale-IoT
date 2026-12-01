import { api } from './client'
import type { TransactionFilters, TransactionPage } from '../types'

export async function getTransactions(filters: TransactionFilters): Promise<TransactionPage> {
  const { data } = await api.get<TransactionPage>('/transactions', { params: filters })
  return data
}
