import assistantDetail from '@/views/detail/index.vue'
const comps = { assistantDetail }
export default {
  install(Vue) {
    Object.keys(comps).forEach(k => Vue.component(k, comps[k]))
  }
}
