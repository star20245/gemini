import AppSearch from './AppSearch.vue'
import AppUploader from './AppUploader.vue'

export default {
  install(Vue) {
    Vue.component('app-search', AppSearch)
    Vue.component('app-uploader', AppUploader)
  }
}
