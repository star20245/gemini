export default [
  {
    path: '/dashboard',
    name: 'AnalyticsDashboard',
    meta: { title: '数据概览' },
    component: () => import('@/views/dashboard/index.vue')
  }
]
