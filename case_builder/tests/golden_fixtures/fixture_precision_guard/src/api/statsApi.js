import request from '@/utils/request'

export const getStatsSummary = () => request({
  url: '/api/stats/summary',
  method: 'get'
})
