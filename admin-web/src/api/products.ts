import { api } from './client'
import type { Product, ProductCreate, ProductUpdate } from '../types'

export async function getCatalogRevision(): Promise<string> {
  const { data } = await api.get<{ revision: string }>('/products/catalog-revision')
  return data.revision
}

function productFormData(values: ProductCreate | ProductUpdate, image: File): FormData {
  const form = new FormData()
  for (const [key, value] of Object.entries(values)) {
    if (value !== undefined) form.append(key, value === null ? '' : String(value))
  }
  form.append('image', image)
  return form
}

export function productImageSrc(imageUrl: string): string {
  return new URL(imageUrl, new URL(api.defaults.baseURL || '/', window.location.origin)).toString()
}

export async function getProducts(): Promise<Product[]> {
  const { data } = await api.get<Product[]>('/products')
  return data
}

export async function getAiLabels(): Promise<string[]> {
  const { data } = await api.get<string[]>('/products/ai-labels')
  return data
}

export async function createProduct(product: ProductCreate, image?: File): Promise<Product> {
  const { data } = await api.post<Product>('/products', image ? productFormData(product, image) : product)
  return data
}

export async function updateProduct(id: number, changes: ProductUpdate, image?: File): Promise<Product> {
  const { data } = await api.patch<Product>(`/products/${id}`, image ? productFormData(changes, image) : changes)
  return data
}

export async function deleteProduct(id: number): Promise<void> {
  await api.delete(`/products/${id}`)
}
