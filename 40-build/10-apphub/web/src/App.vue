<script setup lang="ts">
// 外壳统一挂轮询与「后端未连接」横幅，三屏只管各自的表格与动作。
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import Shell from '@/ui/Shell.vue'
</script>

<template>
  <!-- 只按需注册了部分组件，locale 因此要在树上显式给，否则抽屉与提示的默认文案是英文。 -->
  <el-config-provider :locale="zhCn">
    <!-- 标签 = 路由栈：Shell 自己渲染 RouterView 并套 KeepAlive。 -->
    <Shell />
  </el-config-provider>
</template>
