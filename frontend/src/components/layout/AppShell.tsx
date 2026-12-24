import { t, useTranslation } from '@/i18n'
import type { ReactNode } from 'react'

import { DevBanner } from './DevBanner'
import { Sidebar } from './Sidebar'
import type { ProfileControls } from './Sidebar'

export function AppShell({ children, profile }: { children: ReactNode; profile?: ProfileControls }) {
  useTranslation()
  return (
    <div className="flex min-h-dvh flex-col bg-bg">
      <DevBanner />
      <div className="flex flex-1 flex-col bg-bg lg:flex-row">
      <a
        href="#main-content"
        className="sr-only focus:not-sr-only focus:absolute focus:start-4 focus:top-4 focus:z-50 focus:rounded-control focus:bg-accent focus:px-4 focus:py-2 focus:text-sm focus:font-medium focus:text-on-accent"
      >
        {t("Skip to content")}
      </a>
      <Sidebar profile={profile} />
      <main
        id="main-content"
        tabIndex={-1}
        // min-w-0: this is a flex item alongside Sidebar from `lg` up, and
        // flex items default to a content-based automatic minimum size -
        // without this, <main> refuses to shrink narrower than its widest
        // child's preferred width, pushing content past the viewport edge
        // (visually clipped by the html/body `overflow-x: clip` safety net,
        // not a scrollbar) at any width between the sidebar's fixed size
        // and wherever the content finally fits unforced.
        className="mx-auto w-full min-w-0 max-w-[1200px] flex-1 px-4 py-6 outline-none sm:px-6 lg:px-7 lg:py-7 2xl:max-w-[1440px]"
      >
        {children}
      </main>
      </div>
    </div>
  )
}
