import { useMemo, useState } from 'react'
import type { FormEvent, ReactNode } from 'react'
import useSWR from 'swr'

import { api, ApiError } from '@/api'
import soundpushMark from '@/assets/brand/soundpush-mark.png'
import { AppEnvironmentContext, resolveEnvironment } from '@/hooks/useAppEnvironment'
import { OwnerSignInContext } from '@/hooks/useOwnerSignIn'
import { t, useTranslation } from '@/i18n'
import { disableBrowserDataCache } from '@/lib/browserDataCache'
import { cn } from '@/lib/cn'
import { Button } from '../ui/Button'
import { Spinner } from '../ui/Spinner'
import { TextField } from '../ui/TextField'
import { AppShell } from './AppShell'
import { DevBanner } from './DevBanner'

async function loadSession() {
  const session = await api.profileSession()
  if (typeof session?.enabled !== 'boolean' || typeof session.authenticated !== 'boolean') {
    throw new Error('Invalid profile session response')
  }
  if (session.enabled) disableBrowserDataCache()
  return session
}

export function ProfileShell({ children }: { children: ReactNode }) {
  useTranslation()
  // Production marks the HTML when it already requires sign-in. Vite serves
  // its own HTML, so ask the proxied backend for the status in development.
  const [checkSession, setCheckSession] = useState(
    () => import.meta.env.DEV || !!document.querySelector('meta[name="soundpush-auth"][content="required"]'),
  )
  const { data: session, error, mutate } = useSWR('profile-session', loadSession, {
    shouldRetryOnError: false,
    revalidateOnMount: checkSession,
    revalidateOnFocus: checkSession,
    revalidateOnReconnect: checkSession,
    refreshInterval: (current) => current?.enabled && current.authenticated ? 60_000 : 0,
  })
  const [signingOut, setSigningOut] = useState(false)
  const [signOutError, setSignOutError] = useState(false)
  const environment = useMemo(() => resolveEnvironment(session), [session])

  async function signOut() {
    setSigningOut(true)
    setSignOutError(false)
    try {
      await api.signOut()
      // Start with empty in-memory playlist, API, and event caches.
      window.location.reload()
    } catch {
      setSignOutError(true)
      setSigningOut(false)
    }
  }

  async function setup(username: string, password: string, setupCode: string) {
    try {
      await api.setupOwnerSignIn(username, password, setupCode)
    } catch (err) {
      // Another tab may have completed setup while this form was open.
      if (!(err instanceof ApiError) || err.status !== 409) throw err
    }
    try {
      await mutate(await loadSession(), { revalidate: false })
      setCheckSession(true)
    } catch {
      window.location.reload()
    }
  }

  if (checkSession && !session) {
    return (
      <AppEnvironmentContext.Provider value={environment}>
      <ProfileFrame>
        {error ? (
          <>
            <p role="alert" className="text-sm text-danger">{t("Could not check your sign-in status.")}</p>
            <Button onClick={() => void mutate()}>{t("Retry")}</Button>
          </>
        ) : (
          <p role="status" className="flex items-center gap-2 text-sm text-text-2">
            <Spinner />
            {t("Loading SoundPush…")}
          </p>
        )}
      </ProfileFrame>
      </AppEnvironmentContext.Provider>
    )
  }

  const enabled = session?.enabled ?? false
  const multiuser = Boolean(session?.multiuser)
  const user = session?.user ?? null
  if (enabled && !session?.authenticated) {
    return (
      <AppEnvironmentContext.Provider value={environment}>
        <SignIn multiuser={multiuser} />
      </AppEnvironmentContext.Provider>
    )
  }
  return (
    <AppEnvironmentContext.Provider value={environment}>
      <OwnerSignInContext.Provider value={{ enabled, multiuser, user, setup }}>
        <AppShell profile={enabled ? { signOut, signingOut, user, multiuser } : undefined}>
          {signOutError && <p role="alert" className="mb-4 text-sm text-danger">{t("Could not sign out. Try again.")}</p>}
          {children}
        </AppShell>
      </OwnerSignInContext.Provider>
    </AppEnvironmentContext.Provider>
  )
}

function SignIn({ multiuser }: { multiuser: boolean }) {
  useTranslation()
  const [mode, setMode] = useState<'login' | 'register'>('login')
  const [submitting, setSubmitting] = useState(false)
  const [errorStatus, setErrorStatus] = useState<number | null>(null)
  const [errorMessageText, setErrorMessageText] = useState<string | null>(null)

  async function submitLogin(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const fields = new FormData(event.currentTarget)
    setErrorStatus(null)
    setErrorMessageText(null)
    setSubmitting(true)
    try {
      await api.signIn(String(fields.get('username')), String(fields.get('password')))
      if (!(await loadSession()).authenticated) throw new Error('Session cookie unavailable')
      window.location.reload()
    } catch (err) {
      setErrorStatus(err instanceof ApiError ? err.status : 0)
      setErrorMessageText(err instanceof ApiError ? err.message : null)
      setSubmitting(false)
    }
  }

  async function submitRegister(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const fields = new FormData(event.currentTarget)
    const username = String(fields.get('username') ?? '').trim()
    const displayName = String(fields.get('display_name') ?? '').trim()
    const password = String(fields.get('password') ?? '')
    const confirm = String(fields.get('confirm_password') ?? '')
    setErrorStatus(null)
    setErrorMessageText(null)

    if (password !== confirm) {
      setErrorStatus(422)
      setErrorMessageText(t("Passwords do not match."))
      return
    }
    setSubmitting(true)
    try {
      await api.register(username, password, displayName || undefined)
      if (!(await loadSession()).authenticated) throw new Error('Session cookie unavailable')
      window.location.reload()
    } catch (err) {
      setErrorStatus(err instanceof ApiError ? err.status : 0)
      setErrorMessageText(err instanceof ApiError ? err.message : null)
      setSubmitting(false)
    }
  }

  return (
    <ProfileFrame>
      {multiuser ? (
        <div role="tablist" className="grid grid-cols-2 gap-1 rounded-control border border-border bg-inset p-1">
          <button
            type="button"
            role="tab"
            aria-selected={mode === 'login'}
            onClick={() => { setMode('login'); setErrorStatus(null); setErrorMessageText(null) }}
            className={cn(
              'min-h-9 rounded-[7px] text-sm font-semibold transition-colors duration-fast',
              mode === 'login' ? 'bg-surface text-text shadow-xs' : 'text-text-3 hover:text-text',
            )}
          >
            {t("Sign in")}
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={mode === 'register'}
            onClick={() => { setMode('register'); setErrorStatus(null); setErrorMessageText(null) }}
            className={cn(
              'min-h-9 rounded-[7px] text-sm font-semibold transition-colors duration-fast',
              mode === 'register' ? 'bg-surface text-text shadow-xs' : 'text-text-3 hover:text-text',
            )}
          >
            {t("Create account")}
          </button>
        </div>
      ) : (
        <h1 className="text-xl font-bold tracking-tight text-text">{t("Sign in")}</h1>
      )}

      {mode === 'login' || !multiuser ? (
        <form method="post" onSubmit={submitLogin} className="flex flex-col gap-4">
          <TextField label={t("Username")} name="username" autoComplete="username" required />
          <TextField label={t("Password")} name="password" type="password" autoComplete="current-password" required />
          {errorStatus !== null && (
            <p role="alert" className="text-sm text-danger">
              {errorStatus === 401 ? t("Incorrect username or password.")
                : errorStatus === 403 ? t("This account has been disabled by an administrator.")
                : errorStatus === 429 ? t("Too many sign-in attempts. Try again in a minute.")
                : (errorMessageText || t("Could not sign in. Try again."))}
            </p>
          )}
          <Button type="submit" size="lg" loading={submitting} className="mt-1 w-full">
            {t("Sign in")}
          </Button>
        </form>
      ) : (
        <form method="post" onSubmit={submitRegister} className="flex flex-col gap-4">
          <TextField
            label={t("Username")}
            name="username"
            autoComplete="username"
            help={t("2 to 64 characters (letters, digits, . _ @ + -)")}
            required
          />
          <TextField
            label={t("Display name")}
            name="display_name"
            autoComplete="name"
            help={t("Optional")}
          />
          <TextField
            label={t("Password")}
            name="password"
            type="password"
            autoComplete="new-password"
            help={t("At least 8 characters")}
            minLength={8}
            required
          />
          <TextField
            label={t("Confirm password")}
            name="confirm_password"
            type="password"
            autoComplete="new-password"
            minLength={8}
            required
          />
          {errorStatus !== null && (
            <p role="alert" className="text-sm text-danger">
              {errorStatus === 409 ? t("That username is already taken.")
                : errorStatus === 429 ? t("Too many attempts. Please wait a moment and try again.")
                : (errorMessageText || t("Could not create account. Try again."))}
            </p>
          )}
          <Button type="submit" size="lg" loading={submitting} className="mt-1 w-full">
            {t("Create account")}
          </Button>
        </form>
      )}
    </ProfileFrame>
  )
}

function ProfileFrame({ children }: { children: ReactNode }) {
  return (
    <main className="flex min-h-dvh flex-col bg-bg">
      <DevBanner />
      <div className="flex flex-1 items-center justify-center px-4 py-8">
      <div className="flex w-full max-w-sm flex-col gap-5 rounded-card border border-border bg-surface p-5 sm:p-7">
        <div className="flex items-center gap-2.5 text-[15px] font-extrabold tracking-tight text-text">
          <img src={soundpushMark} alt="" className="h-7 w-auto" />
          SoundPush
        </div>
        {children}
      </div>
      </div>
    </main>
  )
}
