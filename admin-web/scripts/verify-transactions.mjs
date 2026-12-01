// Exercise the real API client and React row renderer without a browser.
import { build } from 'esbuild'
import { mkdtemp, writeFile, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'

if (!process.env.CHECKOUT_TEST_API_URL || !process.env.CHECKOUT_TEST_TOKEN) {
  throw new Error('Run through the isolated Backend stage 1 test')
}
const directory = await mkdtemp(join(tmpdir(), 'smart-scale-admin-test-'))
try {
  const result = await build({
    stdin: { contents: `
      import assert from 'node:assert/strict'
      import React from 'react'
      import { renderToStaticMarkup } from 'react-dom/server'
      import { getTransactions } from './src/api/transactions'
      import { TransactionRow } from './src/pages/TransactionsPage'
      globalThis.localStorage = { getItem: () => process.env.CHECKOUT_TEST_TOKEN }
      const page = await getTransactions({ page: 1, page_size: 20 })
      assert.equal(page.total, 1)
      const item = page.items[0]
      assert.equal(item.weight_g, 160)
      assert.equal(item.price_per_kg, 32000)
      assert.equal(item.total_price, 5120)
      assert.equal(item.sale_confirmed, true)
      assert.match(item.client_transaction_id, /^[0-9a-f-]{36}$/)
      const render = (row) => renderToStaticMarkup(<table><tbody><TransactionRow item={row} /></tbody></table>)
      const html = render(item)
      for (const expected of ['Banana', '160 g', '32.000 ₫/kg', '5.120 ₫', 'Đã xác nhận bán', '05/11/2026 10:04', item.client_transaction_id]) {
        assert.ok(html.includes(expected), 'Missing in Admin Web: ' + expected)
      }
      assert.ok(render({ ...item, sale_confirmed: null, client_transaction_id: null }).includes('Lịch sử chưa xác minh'))
      console.log('PASS: live Admin API client, transaction row, UUID, grams, VND, confirmation, UTC+7 time and legacy status')
    `, resolveDir: process.cwd(), loader: 'tsx' },
    bundle: true, platform: 'node', format: 'esm', jsx: 'automatic', write: false,
    define: { 'import.meta.env': JSON.stringify({ VITE_API_BASE_URL: process.env.CHECKOUT_TEST_API_URL }) },
  })
  // CommonJS dependencies in the bundle need createRequire under Node ESM.
  const file = join(directory, 'verify.mjs')
  await writeFile(file, "import { createRequire } from 'node:module'; const require = createRequire(import.meta.url);\n" + result.outputFiles[0].text)
  await import(pathToFileURL(file).href)
} finally {
  await rm(directory, { recursive: true, force: true })
}
