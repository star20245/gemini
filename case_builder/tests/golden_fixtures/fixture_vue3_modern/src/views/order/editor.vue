<template>
  <el-form :model="form" :rules="rules">
    <el-form-item label="订单编号" prop="orderNo">
      <el-input v-model="form.orderNo" maxlength="32" />
    </el-form-item>
    <el-button @click="onSubmit">提交订单</el-button>
  </el-form>
</template>
<script setup>
import { reactive } from 'vue'
import orderApi from '@/api/orderApi'
const rules = reactive({
  orderNo: [{ required: true, message: '请输入订单编号', trigger: ['blur', 'change'] }]
})
function onSubmit() {
  orderApi.submitOrder(form)
}
</script>
