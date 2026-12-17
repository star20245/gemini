<template>
  <div class="uploader-box">
    <file-box :show-file-list="showFileList">
      <x-button @click="triggerUpload">{{ btnText }}</x-button>
    </file-box>
    <x-dialog :visible.sync="previewOpen" title="文件预览">
      <x-button @click="previewOpen = false">关闭私有预览</x-button>
    </x-dialog>
  </div>
</template>
<script>
export default {
  name: 'AppUploader',
  props: {
    btnText: { type: String, default: '上传文件' },
    showFileList: { type: Boolean, default: true }
  }
}
</script>
