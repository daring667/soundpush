# GitHub Pages redirect

`https://daring667.github.io/soundpush/` is now a minimal redirect page to the
main SoundPush instance:

**https://homeserver.tail4f778c.ts.net:8443/**

GitHub Pages cannot send HTTP 301/308 redirects or proxy requests, so the site
uses an HTML meta refresh plus a JavaScript `location.replace()` fallback for
`index.html` and `404.html`. The old showcase build and its assets were removed.

`.github/workflows/pages.yml` publishes the `site/` directory directly; there
is no build step. Update `site/index.html`, `site/404.html` and this README if
the main site URL changes.
