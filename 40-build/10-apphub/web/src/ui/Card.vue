<script setup lang="ts">
withDefaults(defineProps<{ title: string; note?: string; flush?: boolean }>(), { flush: false })
</script>

<template>
  <section class="card">
    <header class="card-head">
      <h2 class="card-title">{{ title }}</h2>
      <span v-if="note" class="card-note">{{ note }}</span>
      <slot name="head" />
    </header>
    <div class="card-body" :class="{ flush }">
      <slot />
    </div>
    <footer v-if="$slots.foot" class="card-foot">
      <slot name="foot" />
    </footer>
  </section>
</template>
