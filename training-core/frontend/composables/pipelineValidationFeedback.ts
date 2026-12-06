interface PipelineWarningFeedback {
  localWarnings: string[]
  serverWarnings: string[]
  savedValidationError: string | null | undefined
  isDirty: boolean
  hasErrors: boolean
  savedFailureMessage: string
}

export function resolvePipelineWarnings(feedback: PipelineWarningFeedback): string[] {
  if (feedback.serverWarnings.length) return [...new Set(feedback.serverWarnings)]
  if (feedback.localWarnings.length || feedback.hasErrors || feedback.isDirty) {
    return [...new Set(feedback.localWarnings)]
  }
  return feedback.savedValidationError ? [feedback.savedFailureMessage] : []
}
