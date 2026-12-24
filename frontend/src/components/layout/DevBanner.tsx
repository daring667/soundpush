import { t, useTranslation } from '@/i18n'

import { useAppEnvironment } from '@/hooks/useAppEnvironment'

export function DevBanner() {
  useTranslation()
  const { development } = useAppEnvironment()
  if (!development) return null
  return (
    <div
      data-dev-banner
      role="status"
      className="flex min-h-9 items-center justify-center gap-2 border-b border-warning/40 bg-warning-soft px-4 py-1.5 text-center text-xs font-bold tracking-wide text-warning"
    >
      {t('DEV — test version')}
    </div>
  )
}
