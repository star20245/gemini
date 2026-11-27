<template>
  <div>
    <el-button v-if="list.length > 0" @click="onSave">保存配置</el-button>
    <el-input v-model="form.assistantName" maxlength="64" placeholder="请输入助手名称" />
    <el-select v-model="form.splitMode" placeholder="请选择切分策略" />
  </div>
</template>
<script>
import { getDetail, saveConfig } from '@/api/assistantApis'
const OP_DICT = 'KbMod$LogOpEnum'
export default {
  created() {
    loadDict('KbMod$SplitStrategyEnum')
    loadDict(OP_DICT)
    queryDictByCode({ codeList: ['KbMod$OnOffEnum'] })
    getDetail(1)
  },
  methods: {
    onSave() {
      saveConfig(this.form)
    }
  }
}
</script>
