<script setup lang="ts">
import { computed, ref } from 'vue'
import { errorMessage, LedgerError, ledgerRequest, type ReviewNote } from '../../trading-pnl'

const props = defineProps<{ date: string; security: string; note: ReviewNote }>()
const saved = ref(props.note)
const draft = ref('')
const editing = ref(false)
const saving = ref(false)
const notice = ref('')
const error = ref('')
const conflict = ref(false)
const length = computed(() => [...draft.value.trim()].length)
const fieldId = computed(() => `pnl-note-${props.date}-${props.security}`)

function edit() {
  draft.value = saved.value.text
  notice.value = ''
  error.value = ''
  conflict.value = false
  editing.value = true
}

function cancel() {
  editing.value = false
  error.value = ''
  conflict.value = false
}

async function save() {
  if (saving.value || length.value > 1000) return
  error.value = ''
  conflict.value = false
  saving.value = true
  try {
    saved.value = await ledgerRequest<ReviewNote>(`/details/${props.date}/${props.security}/note`,
      { text: draft.value, revision: saved.value.revision }, 'PUT')
    editing.value = false
    notice.value = saved.value.text ? '备注已保存' : '备注已清空'
  } catch (cause) {
    error.value = errorMessage(cause)
    if (cause instanceof LedgerError && cause.status === 409 && cause.detail?.note) {
      saved.value = cause.detail.note
      conflict.value = true
    }
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <div class="pnl-note">
    <template v-if="!editing">
      <p v-if="saved.text" class="pnl-raw">{{ saved.text }}</p>
      <button type="button" class="pnl-button" :aria-label="`${saved.text ? '编辑' : '添加'}备注 ${date} ${security}`" @click="edit">
        {{ saved.text ? '编辑备注' : '添加备注' }}
      </button>
      <p v-if="notice" class="pnl-muted" role="status">{{ notice }}</p>
    </template>
    <form v-else class="pnl-note" @submit.prevent="save">
      <label :for="fieldId">备注</label>
      <textarea :id="fieldId" v-model="draft" rows="3" :disabled="saving" :aria-describedby="`${fieldId}-length`" />
      <p :id="`${fieldId}-length`" :class="length > 1000 ? 'pnl-review-needed' : 'pnl-muted'">{{ length }} / 1000 字符</p>
      <div v-if="error" class="pnl-message pnl-error" role="alert">
        <p>{{ error }}</p>
        <p v-if="conflict" class="pnl-raw">已保存：{{ saved.text || '无备注' }}</p>
      </div>
      <div class="pnl-inline">
        <button type="submit" class="pnl-button pnl-primary" :disabled="saving || length > 1000">{{ conflict ? '用当前内容保存' : '保存备注' }}</button>
        <button v-if="saved.text && draft" type="button" class="pnl-button" :disabled="saving" @click="draft = ''">清空文字</button>
        <button type="button" class="pnl-button" :disabled="saving" @click="cancel">取消</button>
      </div>
    </form>
  </div>
</template>
