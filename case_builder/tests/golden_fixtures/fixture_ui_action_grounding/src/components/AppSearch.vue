<template>
  <div class="search-bar">
    <x-button @click="onSearch">查询</x-button>
    <x-button @click="onReset">重置</x-button>
    <x-button v-if="items.length > limit" @click="toggleExpand">{{ expanded ? '收起' : '更多' }}</x-button>
    <x-button v-if="enableQuickExport" @click="onQuickExport">快捷导出</x-button>
    <x-dialog :show.sync="cfgVisible" title="高级搜索列设置">
      <x-button @click="saveCfg">保存私有列配置</x-button>
    </x-dialog>
  </div>
</template>
<script>
export default {
  name: 'AppSearch',
  props: {
    enableQuickExport: { type: Boolean, default: false }
  }
}
</script>
