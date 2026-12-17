<template>
  <div class="dead-summary">
    <x-button v-auth="'catalog_dead_perm'" @click="loadDead">幽灵统计</x-button>
  </div>
</template>
<script>
import { fetchDeadStats } from '@/api/catalogApi'
export default {
  name: 'DeadSummary',
  methods: {
    loadDead() {
      return fetchDeadStats()
    }
  }
}
</script>
