<template>
  <div class="catalog-page">
    <app-search @search="loadList" @reset="resetFilter" />
    <!-- <dead-summary /> -->
    <div class="toolbar">
      <x-button v-auth="'catalog_add'" @click="openCreate">新建</x-button>
      <x-button v-auth="'catalog_import'" @click="importVisible = true">导入清单</x-button>
      <x-button v-auth="''" @click="showHelp">帮助</x-button>
      <!-- <x-button v-auth="'catalog_batch_del'" @click="batchDelete">批量删除</x-button> -->
    </div>
    <data-grid :rows="rows">
      <grid-column prop="col01" label="资产编码01" width="140" sortable align="left" show-overflow-tooltip />
      <grid-column prop="col02" label="资产名称02" width="160" sortable align="left" show-overflow-tooltip />
      <grid-column prop="col03" label="资产大类03" width="140" sortable align="left" show-overflow-tooltip />
      <grid-column prop="col04" label="资产中类04" width="140" sortable align="left" show-overflow-tooltip />
      <grid-column prop="col05" label="资产小类05" width="140" sortable align="left" show-overflow-tooltip />
      <grid-column prop="col06" label="规格型号06" width="160" sortable align="left" show-overflow-tooltip />
      <grid-column prop="col07" label="计量单位07" width="120" sortable align="left" show-overflow-tooltip />
      <grid-column prop="col08" label="参考单价08" width="140" sortable align="right" show-overflow-tooltip />
      <grid-column prop="col09" label="归属区域09" width="140" sortable align="left" show-overflow-tooltip />
      <grid-column prop="col10" label="所属部门10" width="160" sortable align="left" show-overflow-tooltip />
      <grid-column prop="col11" label="使用状态11" width="120" sortable align="center" show-overflow-tooltip />
      <grid-column prop="col12" label="入库日期12" width="140" sortable align="center" show-overflow-tooltip />
      <grid-column prop="col13" label="验收日期13" width="140" sortable align="center" show-overflow-tooltip />
      <grid-column prop="col14" label="保修截止14" width="140" sortable align="center" show-overflow-tooltip />
      <grid-column prop="col15" label="供应商名15" width="180" sortable align="left" show-overflow-tooltip />
      <grid-column prop="col16" label="生产厂家16" width="180" sortable align="left" show-overflow-tooltip />
      <grid-column prop="col17" label="批次编号17" width="150" sortable align="left" show-overflow-tooltip />
      <grid-column prop="col18" label="合同编号18" width="150" sortable align="left" show-overflow-tooltip />
      <grid-column prop="col19" label="采购方式19" width="140" sortable align="left" show-overflow-tooltip />
      <grid-column prop="col20" label="资金来源20" width="140" sortable align="left" show-overflow-tooltip />
      <grid-column prop="col21" label="折旧年限21" width="120" sortable align="right" show-overflow-tooltip />
      <grid-column prop="col22" label="累计折旧22" width="140" sortable align="right" show-overflow-tooltip />
      <grid-column prop="col23" label="资产净值23" width="140" sortable align="right" show-overflow-tooltip />
      <grid-column prop="col24" label="保管人员24" width="120" sortable align="left" show-overflow-tooltip />
      <grid-column prop="col25" label="存放位置25" width="180" sortable align="left" show-overflow-tooltip />
      <grid-column prop="col26" label="盘点状态26" width="120" sortable align="center" show-overflow-tooltip />
      <grid-column prop="col27" label="上次盘点27" width="140" sortable align="center" show-overflow-tooltip />
      <grid-column prop="col28" label="审批状态28" width="120" sortable align="center" show-overflow-tooltip />
      <grid-column prop="col29" label="创建人名29" width="120" sortable align="left" show-overflow-tooltip />
      <grid-column prop="col30" label="创建时间30" width="160" sortable align="center" show-overflow-tooltip />
      <grid-column prop="col31" label="更新人名31" width="120" sortable align="left" show-overflow-tooltip />
      <grid-column prop="col32" label="更新时间32" width="160" sortable align="center" show-overflow-tooltip />
      <grid-column prop="col33" label="扩展标签33" width="160" sortable align="left" show-overflow-tooltip />
      <grid-column prop="col34" label="数据版本34" width="120" sortable align="center" show-overflow-tooltip />
      <grid-column prop="col35" label="同步标志35" width="120" sortable align="center" show-overflow-tooltip />
      <grid-column prop="col36" label="备注说明36" width="200" sortable align="left" show-overflow-tooltip />
      <grid-column prop="col37" label="归档状态37" width="120" sortable align="center" show-overflow-tooltip />
      <grid-column prop="col38" label="归档时间38" width="160" sortable align="center" show-overflow-tooltip />
      <grid-column prop="col39" label="校验结果39" width="140" sortable align="center" show-overflow-tooltip />
      <grid-column prop="col40" label="来源系统40" width="160" sortable align="left" show-overflow-tooltip />
    </data-grid>
    <!-- Buttons below lie strictly past the 4,000-char template snippet truncation boundary -->
    <div class="footer-actions">
      <x-button v-auth="'catalog_export'" @click="exportReport">导出报表</x-button>
    </div>
    <x-dialog :show.sync="importVisible" title="清单导入">
      <app-uploader />
      <template #btns>
        <x-button @click="submitImport">确定</x-button>
        <x-button @click="importVisible = false">取消</x-button>
      </template>
    </x-dialog>
  </div>
</template>
<script>
import { fetchCatalogList, createCatalogItem } from '@/api/catalogApi'
import DeadSummary from './components/DeadSummary.vue'

export default {
  name: 'CatalogList',
  components: { DeadSummary },
  data() {
    return { rows: [], importVisible: false }
  },
  methods: {
    loadList(cond) {
      return fetchCatalogList(cond)
    },
    openCreate(payload) {
      return createCatalogItem(payload)
    },
    orphanSaveHandle() {
      return createCatalogItem({})
    }
  }
}
</script>
