// Real HTTP client against the disposable scripts.preview_orders fixture only.
import { build } from 'esbuild'
import { mkdtemp, writeFile, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'

const directory = await mkdtemp(join(tmpdir(), 'smart-scale-catalog-admin-'))
try {
  const result = await build({
    stdin: { contents: `
      import assert from 'node:assert/strict'
      import React from 'react'
      import { renderToStaticMarkup } from 'react-dom/server'
      import { api } from './src/api/client'
      import { createProduct, updateProduct, deleteProduct, getCatalogRevision, getProducts } from './src/api/products'
      import { CatalogSyncStatus } from './src/pages/ProductsPage'
      let token = null
      globalThis.localStorage = { getItem: () => token }
      token = (await api.post('/auth/login', { username: 'ui-order-test', password: 'ui-order-test' })).data.access_token
      let previous = await getCatalogRevision()
      const product = await createProduct({ name: 'Memory UI test ' + Date.now(), ai_label: null, price_per_kg: 12000, is_active: true })
      let current = await getCatalogRevision()
      assert.ok(BigInt(current) > BigInt(previous))
      assert.ok((await getProducts()).some(item => item.id === product.id && item.ai_label === null))
      for (const changes of [{price_per_kg:13000}, {is_active:false}, {is_active:true}]) {
        previous = current
        await updateProduct(product.id, changes)
        current = await getCatalogRevision()
        assert.ok(BigInt(current) > BigInt(previous))
      }
      previous = current
      await deleteProduct(product.id)
      current = await getCatalogRevision()
      assert.ok(BigInt(current) > BigInt(previous))
      const html = renderToStaticMarkup(<CatalogSyncStatus revision={current} error='' />)
      assert.ok(html.includes('Phiên bản danh mục: ' + current))
      assert.ok(!html.includes('role="alert"'))
      assert.ok(renderToStaticMarkup(<CatalogSyncStatus revision={current} error='Mất kết nối' />).includes('role="alert"'))
      console.log('PASS: real Admin CRUD client, catalog revision for create/price/disable/enable/delete, unlabeled product and status renderer')
    `, resolveDir: process.cwd(), loader: 'tsx' },
    bundle: true, platform: 'node', format: 'esm', jsx: 'automatic', write: false,
    define: { 'import.meta.env': JSON.stringify({ VITE_API_BASE_URL: 'http://127.0.0.1:18006' }) },
  })
  const file = join(directory, 'verify.mjs')
  await writeFile(file, "import { createRequire } from 'node:module'; const require = createRequire(import.meta.url);\n" + result.outputFiles[0].text)
  await import(pathToFileURL(file).href)
} finally {
  await rm(directory, { recursive: true, force: true })
}
