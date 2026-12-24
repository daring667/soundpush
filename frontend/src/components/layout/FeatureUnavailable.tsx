import { t, useTranslation } from '@/i18n'
import { Link } from 'react-router-dom'

import { BUTTON_BASE_CLASSES, BUTTON_SIZE_CLASSES, BUTTON_VARIANT_CLASSES } from '@/components/ui/buttonStyles'

export function FeatureUnavailable() {
  useTranslation()
  return (
    <div className="flex flex-col items-center gap-3 px-4 py-16 text-center">
      <h1 className="text-display text-xl text-text">{t('Temporarily unavailable')}</h1>
      <p className="max-w-md text-sm text-text-3">
        {t('This feature is temporarily unavailable. Your saved settings and data are kept for when it returns.')}
      </p>
      <Link to="/" className={`${BUTTON_BASE_CLASSES} ${BUTTON_SIZE_CLASSES.md} ${BUTTON_VARIANT_CLASSES.primary}`}>
        {t('Back to Dashboard')}
      </Link>
    </div>
  )
}
