import { BrowserRouter, Navigate, Route, Routes } from 'react-router-dom'
import Layout from './components/Layout'
import ProtectedRoute from './components/ProtectedRoute'
import DashboardPage from './pages/DashboardPage'
import LoginPage from './pages/LoginPage'
import ProductsPage from './pages/ProductsPage'
import TransactionsPage from './pages/TransactionsPage'
import OrdersPage from './pages/OrdersPage'
import { getToken } from './utils/auth'

export default function App() {
  return <BrowserRouter><Routes>
    <Route path="/login" element={<LoginPage />} />
    <Route element={<ProtectedRoute />}><Route element={<Layout />}>
      <Route path="/dashboard" element={<DashboardPage />} />
      <Route path="/products" element={<ProductsPage />} />
      <Route path="/transactions" element={<TransactionsPage />} />
      <Route path="/orders" element={<OrdersPage />} />
    </Route></Route>
    <Route path="*" element={<Navigate to={getToken() ? '/dashboard' : '/login'} replace />} />
  </Routes></BrowserRouter>
}
