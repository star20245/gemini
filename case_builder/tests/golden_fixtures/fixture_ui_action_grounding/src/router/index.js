export default [
  {
    path: '/catalog/list',
    name: 'CatalogList',
    meta: { title: '资产目录管理' },
    component: () => import('@/views/catalog/index.vue')
  }
]
