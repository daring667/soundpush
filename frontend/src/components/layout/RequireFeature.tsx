import type { ReactNode } from 'react'

import { useFeature } from '@/hooks/useAppEnvironment'
import type { FeatureName } from '@/types'
import { FeatureUnavailable } from './FeatureUnavailable'

export function RequireFeature({ feature, children }: { feature: FeatureName; children: ReactNode }) {
  const enabled = useFeature(feature)
  return enabled ? <>{children}</> : <FeatureUnavailable />
}
