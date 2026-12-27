<template>
  <v-dialog :model-value="modelValue" max-width="560" @update:model-value="emit('update:modelValue', $event)">
    <v-card rounded="xl">
      <v-card-title class="d-flex align-center ga-2 px-5 pt-4 pb-2">
        <v-icon icon="mdi-shield-key-outline" color="primary" size="20" />
        <span class="text-subtitle-1 font-weight-bold">{{ providerName }} OpenAPI 授权</span>
        <v-spacer />
        <v-btn icon="mdi-close" variant="text" size="small" @click="close" />
      </v-card-title>

      <v-card-text class="px-5 py-3">
        <div class="d-flex align-center flex-wrap ga-2 mb-3">
          <v-chip size="small" variant="tonal" :color="accessToken ? 'success' : 'warning'">
            {{ accessToken ? "已获取用户 Token" : "尚未完成用户授权" }}
          </v-chip>
          <span class="text-caption text-medium-emphasis">授权范围：{{ scope }}</span>
        </div>

        <v-alert
          v-if="!showCallback"
          type="info"
          variant="tonal"
          density="compact"
          class="mb-3 text-caption rounded-lg">
          PostMessage 模式：授权完成后弹窗会自动回传授权码，无需手动粘贴回调 URL。
        </v-alert>
        <v-text-field
          v-else
          :model-value="callback"
          label="授权完成后的完整回调 URL"
          hint="请粘贴同时包含 code 和 state 的完整地址；插件会校验 state 后在服务端换取 Token。"
          persistent-hint
          clearable
          density="compact"
          variant="outlined"
          hide-details="auto"
          class="mb-2"
          @update:model-value="emit('update:callback', $event || '')" />

        <div class="text-caption text-medium-emphasis">
          请先打开 {{ providerName }} 授权页确认授权，再{{ showCallback ? "粘贴回调 URL " : "" }}完成校验并获取用户
          Token。
        </div>
      </v-card-text>

      <v-divider />
      <v-card-actions class="px-5 py-3 d-flex flex-wrap ga-2">
        <v-btn variant="text" size="small" @click="close">关闭</v-btn>
        <v-spacer />
        <v-btn
          color="primary"
          variant="tonal"
          size="small"
          prepend-icon="mdi-open-in-new"
          :loading="action === 'start'"
          :disabled="Boolean(action) || !startReady"
          @click="emit('start')">
          打开 {{ providerName }} 授权页
        </v-btn>
        <v-btn
          v-if="showCallback"
          color="success"
          variant="tonal"
          size="small"
          prepend-icon="mdi-shield-check-outline"
          :loading="action === 'exchange'"
          :disabled="Boolean(action) || !exchangeReady"
          @click="emit('exchange')">
          校验回调并完成授权
        </v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>

<script setup>
const props = defineProps({
  modelValue: Boolean,
  providerName: { type: String, default: "" },
  scope: { type: String, default: "" },
  accessToken: { type: String, default: "" },
  callback: { type: String, default: "" },
  showCallback: { type: Boolean, default: true },
  action: { type: String, default: "" },
  startReady: { type: Boolean, default: false },
  exchangeReady: { type: Boolean, default: false },
})

const emit = defineEmits(["update:modelValue", "update:callback", "start", "exchange"])

function close() {
  emit("update:modelValue", false)
}
</script>
