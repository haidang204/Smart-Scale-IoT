// Verify real response contracts render in the existing Admin components.
import { build } from 'esbuild'
import { mkdtemp, writeFile, rm, readFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'

const samples = JSON.parse(await readFile(new URL('../../docs/SEPAY_API_EXAMPLES.json', import.meta.url), 'utf8'))
const directory = await mkdtemp(join(tmpdir(), 'smart-scale-payment-render-'))
try {
  const result = await build({
    stdin: { contents: `
      import assert from 'node:assert/strict'
      import React from 'react'
      import { renderToStaticMarkup } from 'react-dom/server'
      import { OrderRow, OrderDetails, PaymentHistory, paymentLabels } from './src/pages/OrdersPage'
      const calls = ${JSON.stringify(samples.calls)}
      const order = calls.find(c => c.label === 'poll_paid').response
      const pending = calls.find(c => c.label === 'poll_pending').response
      const payments = calls.find(c => c.label === 'payment_history').response
      const render = value => renderToStaticMarkup(value)
      const row = render(<table><tbody><OrderRow item={order} onOpen={() => {}} /></tbody></table>)
      for (const expected of [order.display_code, 'QR', 'Đã thanh toán', '15.000 ₫']) assert.ok(row.includes(expected), expected)
      assert.ok(!row.includes(order.payment_code), 'Payment code belongs in invoice context, not every table row')
      const detail = render(<OrderDetails order={order} />)
      for (const expected of [order.payment_code, 'Thanh toán lúc', 'Đơn giá/kg', 'Số lượt cân']) assert.ok(detail.includes(expected), expected)
      assert.ok(detail.includes('Chưa tải được thông tin tiền nhận từ ngân hàng.'))
      assert.ok(!detail.includes('Đơn giá snapshot/kg'))
      const history = render(<PaymentHistory history={payments} />)
      assert.ok(history.includes(order.payment_code))
      assert.ok(history.includes('92704'))
      const waiting = render(<table><tbody><OrderRow item={pending} onOpen={() => {}} /></tbody></table>)
      assert.ok(waiting.includes('Chờ chuyển khoản'))
      for (const state of ['unpaid', 'pending', 'paid', 'expired', 'cancelled', 'needs_review']) {
        const html = render(<table><tbody><OrderRow item={{ ...pending, payment_status: state }} onOpen={() => {}} /></tbody></table>)
        assert.ok(html.includes(paymentLabels[state]))
      }
      const legacy = render(<OrderDetails order={{ ...order, payment_method: null, payment_code: null, sepay_transaction_id: null }} />)
      assert.ok(legacy.includes('Chưa xác định'))
      console.log('PASS: actual API sample -> Admin row/details/history, QR amount/code/SePay ID, all payment statuses and legacy method')
    `, resolveDir: process.cwd(), loader: 'tsx' },
    bundle: true, platform: 'node', format: 'esm', jsx: 'automatic', write: false,
    define: { 'import.meta.env': JSON.stringify({ VITE_API_BASE_URL: 'http://127.0.0.1:8000' }) },
  })
  const file = join(directory, 'verify.mjs')
  await writeFile(file, "import { createRequire } from 'node:module'; const require = createRequire(import.meta.url);\n" + result.outputFiles[0].text)
  await import(pathToFileURL(file).href)
} finally {
  await rm(directory, { recursive: true, force: true })
}
