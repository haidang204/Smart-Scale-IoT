const number = new Intl.NumberFormat('vi-VN', { maximumFractionDigits: 3 })
const integer = new Intl.NumberFormat('vi-VN', { maximumFractionDigits: 0 })

export const formatVnd = (value: number) => `${integer.format(value)} ₫`
export const formatWeight = (value: number) => `${number.format(value)} g`
export const formatDateTime = (value: string) => {
  const parts = new Intl.DateTimeFormat('vi-VN', {
    timeZone: 'Asia/Ho_Chi_Minh', day: '2-digit', month: '2-digit', year: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
  }).formatToParts(new Date(value))
  const part = (type: string) => parts.find((item) => item.type === type)?.value ?? ''
  return `${part('day')}/${part('month')}/${part('year')} ${part('hour')}:${part('minute')}`
}
