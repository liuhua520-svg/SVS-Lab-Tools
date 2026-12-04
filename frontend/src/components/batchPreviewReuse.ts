export const normalizeBatchPreviewText = (text: string) =>
  (text || '').replace(/\r\n?/g, '\n').trim()

export interface BatchPreviewCheck {
  id: number
  index: number
  previewId: string
  audioUrl: string
  snapshot: { text: string; otherSig: string } | null
  text: string
  otherSig: string
}

// Keep choices local: closing any dialog must not invalidate earlier rows.
export async function confirmBatchPreviewReuse(
  rows: BatchPreviewCheck[],
  ask: (row: BatchPreviewCheck) => Promise<'confirm' | 'cancel' | 'close'>,
): Promise<Map<number, 'reuse' | 'regenerate'> | null> {
  const choices = new Map<number, 'reuse' | 'regenerate'>()
  for (const row of rows) {
    if (!row.previewId && !row.audioUrl) continue
    if (!row.previewId || !row.snapshot) {
      throw new Error(`第 ${row.index} 个对话框的预览已失效，请手动重新生成预览。`)
    }
    if (normalizeBatchPreviewText(row.snapshot.text) === normalizeBatchPreviewText(row.text)
        && row.snapshot.otherSig === row.otherSig) continue
    const action = await ask(row)
    if (action === 'close') return null
    choices.set(row.id, action === 'confirm' ? 'reuse' : 'regenerate')
  }
  return choices
}
