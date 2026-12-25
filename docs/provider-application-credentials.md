# Spotify, SoundCloud, and Last.fm application credentials

The operator of a SoundPush deployment can configure one application per
provider. Each listener authorizes their own account in **Accounts**.
Application secrets stay on the server. Set the variables in the deployment
environment (or the optional `.env` file for Docker Compose), then restart
SoundPush to load them.

## Spotify

1. In **Accounts → Spotify → Connect** the callback URL is shown in the
   wizard and returned by the API as `callback_url`. Set `SOUNDPUSH_PUBLIC_URL`
   to the browser-visible base URL when SoundPush runs behind a reverse proxy.
2. Create an app in the [Spotify Developer Dashboard](https://developer.spotify.com/dashboard)
   and add this exact Redirect URI: `https://<host>/oauth/spotify/callback`
   (for example `https://soundpush.example.com/oauth/spotify/callback`).
   Every SoundPush profile uses this same callback; the OAuth state selects the
   profile.
3. Set `SPOTIFY_CLIENT_ID` and `SPOTIFY_CLIENT_SECRET` on the server. Setting
   `SPOTIFY_AUTH_MODE=oauth` is optional when both values are present; the
   shared redirect app is then used automatically for every profile. The
   client ID and secret are never shown to listeners or saved in their
   settings.
4. In **Accounts**, connect the Spotify profile and approve access on Spotify.
   Each additional Spotify profile uses the same application and callback.
   Spotify Development Mode apps require each listener account to be added as
   a test user (up to 25) in the dashboard.
5. Select playlists in **Playlists**, **Transfers**, or **Syncs**. Spotify
   grants the full playlist read/write and library scope on connect, so the
   account can be a source, destination, or N-way peer.

If no shared Spotify application is configured, or `SPOTIFY_AUTH_MODE=cookie`
is set explicitly, the wizard keeps the legacy signed-in browser-session flow
(`sp_dc`). Subscriptions are not required for playlist metadata, but Spotify
Premium is required for playback control endpoints. SoundPush transfers and
syncs metadata only and never downloads audio from Spotify.

## SoundCloud

### Browser session

In **Accounts → SoundCloud → Connect**, open **SoundCloud browser sign-in**
(this is the primary path when no SoundCloud OAuth application is configured).
Open your [SoundCloud playlists](https://soundcloud.com/you/sets) in a signed-in
browser. Open Developer Tools → **Network**, reload the page, then copy the
request to `api-v2.soundcloud.com/me/library/all` using **Copy as cURL (bash)**
and also copy the `soundcloud.com/you/sets` document request as cURL. Paste
one or both requests into the single **SoundCloud requests** field, or select
both requests and use **Copy all as cURL (bash)**. SoundPush checks the pasted
requests automatically and shows the SoundCloud account name before you press
**Connect SoundCloud**. Both requests are required and must come from the same
signed-in tab (cookies from the library request are accepted only when they
include the SoundCloud session token). SoundPush saves the authorization
header, client ID, supplied site cookies, and the copied request's non-secret
browser context (User-Agent, Accept-Language, Referer, Origin, and
x-datadome-clientid) privately for that profile.

When a token has been stored for about 50 minutes, SoundPush tries to renew it
before the next web API call. It also attempts renewal after HTTP 401. It opens
the playlist page in Chromium with the saved site cookies, verifies the account
of the replacement token, and saves it. Existing connections with only an
authorization header need both requests to gain automatic renewal. Paste fresh
requests if the website session expires or SoundCloud asks for browser
verification. **Switch back to OAuth** restores a previously configured OAuth
connection.

The browser renewal flow follows the same principle as
[Trackhop's SoundCloud renewal](https://github.com/xlollx/Trackhop/blob/d07e51fc80c206b4ba4077fdb31feed160972fce/android/bridge/src/main/java/com/xlollx/songport/ytmbridge/SoundCloudRenewal.kt).

The web client uses these requests:

| Operation | Web API request |
| --- | --- |
| Verify account | `GET /me` |
| List library playlists | `GET /me/library/all` |
| Read ordered playlist entries | `GET /playlists/{id}?representation=full` |
| Read or search track metadata | `GET /tracks?ids=…`, `GET /tracks/{id}`, `GET /search/tracks` |
| Create a playlist | `POST /playlists` |
| Add or remove tracks | `PUT /playlists/{id}` with the complete ordered list of numeric track IDs |

### OAuth application

1. In SoundPush, open **Accounts → SoundCloud → Connect** and copy the
   callback URL. Set `SOUNDPUSH_PUBLIC_URL` to the browser-visible base URL if
   SoundPush runs behind a reverse proxy.
2. [Register a SoundCloud API application](https://developers.soundcloud.com/docs/api/register-app)
   and set its redirect URI to the callback URL. The app owner needs Artist Pro
   to register it. Listeners can authorize their regular SoundCloud accounts.
3. Set `SOUNDCLOUD_CLIENT_ID` and `SOUNDCLOUD_CLIENT_SECRET` on the server.
4. In **Accounts**, connect the SoundCloud profile and approve access on
   SoundCloud. Connect each additional SoundCloud profile the same way.
5. Select playlists in **Playlists**, **Transfers**, or **Syncs**. Owned
   playlists can receive additions and removals. Liked playlists are available
   to read. To sync both directions, choose a bidirectional sync with owned
   playlists. Use the sync’s schedule to run it automatically.

SoundPush sends track and playlist metadata through the official API. It
cannot transfer audio through SoundCloud. SoundCloud does a whole-playlist
replacement for membership changes. SoundPush checks the live track count
before writing and preserves the order of retained tracks. Avoid editing the
same playlist in SoundCloud while a sync is applying changes, since the API
offers no documented conditional update for this operation.

## Last.fm

Starting December 1, 2026, Last.fm requires Pro on the account that owns the
API key. Listeners can keep using free accounts through a deployment whose
application key stays active. [Last.fm’s announcement](https://support.last.fm/t/api-keys-will-require-pro-from-1st-december/121030)

1. [Register a Last.fm API application](https://www.last.fm/api/account/create)
   using the operator’s account. Use the Last.fm callback URL shown in
   **Accounts → Last.fm → Connect** when registering the application.
2. Set `LASTFM_APP_API_KEY` and `LASTFM_APP_API_SECRET` on the server.
3. In **Accounts**, select **API authorization** and approve access on Last.fm
   to read private history and sync Loved Tracks. Select **Public history**
   and enter a username for read-only public history.

A profile with its own API key keeps using that key. To move it to the
deployment’s app, disconnect that profile and connect it again. Replacing the
deployment’s key also requires affected listeners to authorize again. Each
profile keeps its own username and authorization session.
