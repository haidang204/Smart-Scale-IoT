// Real loopback API client + React renderer against scripts.preview_orders.
import { build } from 'esbuild'
import { mkdtemp, writeFile, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'

const url = 'http://127.0.0.1:18006'
const directory = await mkdtemp(join(tmpdir(), 'smart-scale-orders-admin-'))
try {
  const result = await build({
    stdin: { contents: `
      import assert from 'node:assert/strict'
      import React from 'react'
      import { renderToStaticMarkup } from 'react-dom/server'
      import { api } from './src/api/client'
      import { getOrders, getOrder, updateOrder } from './src/api/orders'
      import { getDashboardSummary } from './src/api/dashboard'
      import { getTransactions } from './src/api/transactions'
      import { OrderRow, OrderDetails } from './src/pages/OrdersPage'
      import { TransactionRow } from './src/pages/TransactionsPage'
      let token = null
      globalThis.localStorage = { getItem: () => token }
      token = (await api.post('/auth/login', { username: 'ui-order-test', password: 'ui-order-test' })).data.access_token
      const summary = await getDashboardSummary()
      assert.equal(summary.total_orders, 25)
      assert.equal(summary.paid_orders, 9)
      assert.equal(summary.total_revenue, 585000)
      assert.equal(summary.unpaid_amount_vnd, 520000)
      assert.equal(summary.sold_weight_g, 22500)
      assert.equal(summary.legacy_transactions, 1)
      assert.equal(summary.legacy_amount_vnd, 3000)
      const first = await getOrders({ page: 1, page_size: 20 })
      const second = await getOrders({ page: 2, page_size: 20 })
      assert.equal(first.total, 25)
      assert.equal(first.items.length, 20)
      assert.equal(second.items.length, 5)
      assert.ok(first.items[19].id > second.items[0].id)
      const table = renderToStaticMarkup(<table><tbody>{first.items.map(item => <OrderRow key={item.id} item={item} onOpen={() => {}} />)}</tbody></table>)
      assert.equal((table.match(/<tr>/g) || []).length, 20)
      assert.ok(table.includes('65.000 ₫'))
      assert.ok(table.includes(first.items[0].display_code))
      assert.ok(!table.includes(first.items[0].order_code))
      assert.ok(!table.includes(first.items[0].client_order_uuid))
      const order = await getOrder(first.items[0].id)
      assert.equal(order.display_code, first.items[0].display_code)
      assert.match(order.display_code, /^DH-[0-9]{6,}$/)
      const details = renderToStaticMarkup(<OrderDetails order={order} />)
      for (const expected of ['Chuối', 'Cà rốt', '45.000 ₫', '20.000 ₫', '65.000 ₫', '30.000 ₫', order.client_order_uuid, order.session_id, order.device_id]) assert.ok(details.includes(expected), expected)
      assert.equal((details.match(/<tbody>.*<tr>/g) || []).length, 1)
      assert.equal(order.items.length, 2)
      assert.ok(details.includes('Thông tin kỹ thuật</summary>'))
      assert.ok(!details.includes('<details open'))
      assert.equal((await getOrders({ page: 1, page_size: 20, display_code: order.display_code.toLowerCase() })).total, 1)
      assert.equal((await getOrders({ page: 1, page_size: 20, order_code: order.order_code.toLowerCase() })).total, 1)
      assert.equal((await getOrders({ page: 1, page_size: 20, status: 'cancelled' })).total, 8)
      assert.equal((await getOrders({ page: 1, page_size: 20, payment_status: 'paid' })).total, 9)
      assert.equal((await getOrders({ page: 1, page_size: 20, product_id: order.items[0].product_id })).total, 25)
      assert.equal((await getOrders({ page: 1, page_size: 20, date_from: '2099-01-01T00:00:00Z' })).total, 0)
      const legacy = await getTransactions({ page: 1, page_size: 20 })
      assert.equal(legacy.total, 1)
      const html = renderToStaticMarkup(<table><tbody><TransactionRow item={legacy.items[0]} /></tbody></table>)
      assert.ok(html.includes('Lịch sử chưa xác minh'))
      const recorded = (await getOrders({ page: 1, page_size: 20, status: 'recorded' })).items[0]
      const confirmed = await updateOrder(recorded.id, 'confirm')
      assert.equal(confirmed.payment_status, 'unpaid')
      assert.equal(confirmed.display_code, recorded.display_code)
      assert.equal((await getDashboardSummary()).total_revenue, 585000)
      const paid = await updateOrder(recorded.id, 'pay')
      assert.equal(paid.payment_status, 'paid')
      assert.equal(paid.display_code, recorded.display_code)
      const final = await getDashboardSummary()
      assert.equal(final.total_orders, 25)
      assert.equal(final.total_revenue, 650000)
      assert.equal(final.legacy_amount_vnd, 3000)
      console.log('PASS: real Admin API client, one row/order, two-product details, snapshots, search, status/product/date filters, pagination, transitions, paid-only dashboard and legacy renderer')
    `, resolveDir: process.cwd(), loader: 'tsx' },
    bundle: true, platform: 'node', format: 'esm', jsx: 'automatic', write: false,
    define: { 'import.meta.env': JSON.stringify({ VITE_API_BASE_URL: url }) },
  })
  const file = join(directory, 'verify.mjs')
  await writeFile(file, "import { createRequire } from 'node:module'; const require = createRequire(import.meta.url);\n" + result.outputFiles[0].text)
  await import(pathToFileURL(file).href)
} finally {
  await rm(directory, { recursive: true, force: true })
}
