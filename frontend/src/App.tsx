import { t, useTranslation } from '@/i18n'
import { Link, Navigate, Route, Routes, useLocation } from 'react-router-dom'

import { ProfileShell } from './components/layout/ProfileShell'
import { RequireFeature } from './components/layout/RequireFeature'
import { BUTTON_BASE_CLASSES, BUTTON_SIZE_CLASSES, BUTTON_VARIANT_CLASSES } from './components/ui/buttonStyles'
import Accounts from './pages/Accounts'
import ActivityHistory from './pages/ActivityHistory'
import Admin from './pages/Admin'
import Dashboard from './pages/Dashboard'
import Library from './pages/Library'
import PlaylistCreation from './pages/PlaylistCreation'
import Playlists from './pages/Playlists'
import ResolveMappings from './pages/ResolveMappings'
import Settings from './pages/Settings'
import Sync from './pages/Sync'
import Transfers from './pages/Transfers'

export default function App() {
  useTranslation()
  return (
    <ProfileShell>
      <Routes>
        <Route path="/" element={<Dashboard />} />
        <Route path="/accounts" element={<Accounts />} />
        <Route path="/playlists" element={<RequireFeature feature="playlists"><Playlists /></RequireFeature>} />
        <Route path="/library" element={<RequireFeature feature="library"><Library /></RequireFeature>} />
        <Route path="/sync" element={<RequireFeature feature="sync"><Sync /></RequireFeature>} />
        <Route path="/transfers" element={<RequireFeature feature="transfers"><Transfers /></RequireFeature>} />
        <Route path="/activity" element={<ActivityHistory />} />
        <Route path="/activity/audit" element={<ActivityHistory />} />
        <Route path="/playlists/create/*" element={<RequireFeature feature="imports"><PlaylistCreation /></RequireFeature>} />
        <Route path="/imports" element={<Navigate to="/playlists/create/history" replace />} />
        <Route path="/create-playlist" element={<LegacyCreationRedirect />} />
        <Route path="/mappings" element={<RequireFeature feature="mappings"><ResolveMappings /></RequireFeature>} />
        <Route path="/settings" element={<Settings />} />
        <Route path="/admin" element={<Admin />} />
        <Route path="/admin/users/:userId" element={<Admin />} />
        <Route path="/admin/errors/:errorId" element={<Admin />} />
        <Route path="*" element={<NotFound />} />
      </Routes>
    </ProfileShell>
  )
}

function LegacyCreationRedirect() {
  const { search, hash } = useLocation()
  return <Navigate to={{ pathname: '/playlists/create', search, hash }} replace />
}

function NotFound() {
  useTranslation()
  return (
    <div className="flex flex-col items-center gap-3 px-4 py-16 text-center">
      <p className="text-display text-xl text-text">{t("Page not found")}</p>
      <p className="text-sm text-text-3">{t("That page doesn't exist in SoundPush.")}</p>
      <Link to="/" className={`${BUTTON_BASE_CLASSES} ${BUTTON_SIZE_CLASSES.md} ${BUTTON_VARIANT_CLASSES.primary}`}>
        {t("Back to Dashboard")}
      </Link>
    </div>
  )
}
