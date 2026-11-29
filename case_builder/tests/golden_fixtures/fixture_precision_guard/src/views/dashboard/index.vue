<template>
  <div class="dashboard-readonly">
    <div v-for="tab in navTabs" :key="tab.key">{{ tab.title }}</div>
    <div v-for="item in statusLegend" :key="item.label">{{ item.label }}</div>
  </div>
</template>
<script>
import { getStatsSummary } from '@/api/statsApi'

export default {
  name: 'AnalyticsDashboard',
  data() {
    const navTabs = [
      { title: '概览', key: 'overview' },
      { title: '趋势', key: 'trend' }
    ]
    const chartSeries = [
      { name: 'PV', value: 100 },
      { name: 'UV', value: 50 }
    ]
    const statusLegend = [
      { label: '正常', color: 'green' },
      { label: '预警', color: 'orange' }
    ]
    return { navTabs, chartSeries, statusLegend, summary: {} }
  },
  created() {
    getStatsSummary()
  }
}
</script>
