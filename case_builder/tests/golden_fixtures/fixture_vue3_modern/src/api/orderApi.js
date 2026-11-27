import request from '@/utils/request'
export default {
  submitOrder(data) {
    return request({ url: '/api/orders/submit', method: 'post', data })
  }
}
