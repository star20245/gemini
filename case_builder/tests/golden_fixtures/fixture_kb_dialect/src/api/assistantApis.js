import request from '@/utils/request'
const PREFIX = '/kbmod/assistant'

export function getDetail(id) {
  return request({ url: `${PREFIX}/detail`, method: 'post', data: { id } })
}

export function saveConfig(data) {
  return request({ url: PREFIX + '/save', method: 'post', data })
}
