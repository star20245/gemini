export default [
  {
    path: '/orders/create',
    name: 'OrderCreate',
    meta: { title: '新建订单' },
    component: () => import('@/views/order/editor.vue')
  },
  {
    path: '/orders/edit',
    name: 'OrderEdit',
    meta: { title: '编辑订单' },
    component: () => import('@/views/order/editor.vue')
  }
]
