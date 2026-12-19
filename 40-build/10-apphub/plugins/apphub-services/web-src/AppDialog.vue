<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue'

/**
 * 插件内轻量对话框（替代 Element Plus 的 ElDialog）。
 *
 * 为什么不用 `ElDialog`：壳的 `element-plus` import map shim 只转发白名单组件
 * （ElMessage/ElMessageBox/ElSwitch/ElDrawer/ElConfigProvider/ElTooltip），
 * 没有 ElDialog；直接 import 会在真实浏览器里拿到 `undefined` 导致对话框不渲染。
 * 这里复用 Element Plus 全局样式里的 `.el-overlay` / `.el-dialog` 类名，
 * 外观与交互（点遮罩关闭、Esc 关闭、footer 插槽、destroy-on-close）保持一致。
 *
 * 不 teleport 到 body：就地渲染，和旧壳里 `ElDialog`（未设 append-to-body）行为一致，
 * 屏幕组件的挂载测试也能直接 `wrapper.find('.entry-dialog')` 查到内容。
 */

defineOptions({ inheritAttrs: false })

const props = withDefaults(
  defineProps<{
    modelValue: boolean
    title?: string
    width?: string
    destroyOnClose?: boolean
  }>(),
  { title: '', width: '520px', destroyOnClose: false },
)

const emit = defineEmits<{ 'update:modelValue': [boolean] }>()

const bodyMounted = ref(props.modelValue)

function close(): void {
  emit('update:modelValue', false)
}

function onKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape' && props.modelValue) close()
}

watch(
  () => props.modelValue,
  (open) => {
    if (open) {
      bodyMounted.value = true
      if (typeof document !== 'undefined') {
        document.addEventListener('keydown', onKeydown)
        document.body.classList.add('el-popup-parent--hidden')
      }
    } else {
      if (typeof document !== 'undefined') {
        document.removeEventListener('keydown', onKeydown)
        document.body.classList.remove('el-popup-parent--hidden')
      }
      // destroy-on-close：关掉后把内容销毁，下次打开重新挂载表单。
      if (props.destroyOnClose) bodyMounted.value = false
    }
  },
)

onBeforeUnmount(() => {
  if (typeof document !== 'undefined') {
    document.removeEventListener('keydown', onKeydown)
    document.body.classList.remove('el-popup-parent--hidden')
  }
})
</script>

<template>
  <div v-show="modelValue" class="el-overlay" role="dialog" aria-modal="true" @click.self="close">
    <div class="el-overlay-dialog" @click.self="close">
      <div class="el-dialog" v-bind="$attrs" :style="{ width }">
        <header class="el-dialog__header">
          <span class="el-dialog__title">{{ title }}</span>
          <button class="el-dialog__headerbtn" type="button" aria-label="关闭" @click="close">
            <span aria-hidden="true">×</span>
          </button>
        </header>
        <div v-if="!destroyOnClose || bodyMounted" class="el-dialog__body">
          <slot />
        </div>
        <footer v-if="$slots.footer && (!destroyOnClose || bodyMounted)" class="el-dialog__footer">
          <slot name="footer" />
        </footer>
      </div>
    </div>
  </div>
</template>
