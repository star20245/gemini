import request from '@/utils/request'

export function fetchCatalogList(data) {
  return request.post('/catalog/list', data)
}

export function createCatalogItem(data) {
  return request.post('/catalog/create', data)
}

export function fetchDeadStats() {
  return request.get('/catalog/deadStats')
}
