import { createContext, useContext } from 'react'

import type { AuthSession, FeatureName } from '@/types'

export const FEATURE_NAMES: FeatureName[] = [
  'library',
  'playlists',
  'sync',
  'transfers',
  'imports',
  'playlist_backups',
  'mappings',
]

export interface AppEnvironment {
  environment: 'production' | 'development'
  development: boolean
  features: Record<FeatureName, boolean>
  enabled: (feature: FeatureName) => boolean
}

function resolveEnvironment(session?: AuthSession): AppEnvironment {
  const development = Boolean(session?.development)
  const features = Object.fromEntries(
    FEATURE_NAMES.map((name) => [name, session?.features?.[name] !== false]),
  ) as Record<FeatureName, boolean>
  return {
    environment: development ? 'development' : 'production',
    development,
    features,
    enabled: (feature) => features[feature],
  }
}

const defaultEnvironment = resolveEnvironment()

export const AppEnvironmentContext = createContext<AppEnvironment>(defaultEnvironment)

export function useAppEnvironment(): AppEnvironment {
  return useContext(AppEnvironmentContext)
}

export function useFeature(feature: FeatureName): boolean {
  return useContext(AppEnvironmentContext).enabled(feature)
}

export { resolveEnvironment }
