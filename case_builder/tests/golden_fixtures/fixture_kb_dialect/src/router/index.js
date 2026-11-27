export default [
  {
    path: '/kb/assistant',
    name: 'AssistantShell',
    meta: { title: '智能助手配置' },
    component: () => import('@/views/shell/index.vue')
  }
]
