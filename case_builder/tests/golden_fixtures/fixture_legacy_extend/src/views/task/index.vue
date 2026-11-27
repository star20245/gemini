<template>
  <div>
    <el-button @click="onAdd">新增任务</el-button>
  </div>
</template>
<script>
import request from '@/utils/request'
import { formlist } from './custom.js'
export default {
  methods: {
    onAdd() {
      this.formlist = [
        { label: '任务名称', prop: 'fdName', required: true },
        { label: '执行策略', prop: 'fdPolicy', required: true, dicCode: 'TASK_POLICY' }
      ]
      request({ url: '/sys/task/save.do', method: 'post', data: {} })
    }
  }
}
</script>
