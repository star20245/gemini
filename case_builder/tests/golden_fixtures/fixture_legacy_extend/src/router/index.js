export default [
  {
    path: '/sys/task',
    name: 'SysTask',
    meta: { title: '定时任务管理' },
    component: () => import('@/views/task/index.vue')
  }
]
