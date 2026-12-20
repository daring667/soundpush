# SoundPush website

The public site at [daring667.github.io/soundpush](https://daring667.github.io/soundpush/) is published to GitHub Pages by `.github/workflows/pages.yml` on pushes to `main` that touch the site or its build inputs. The workflow can also be started manually from the Actions tab. Its Docker commands come from the main README, and its language links come from the app's locale registry.

The README loads the installer scripts from the repository's `main` branch. The website serves those scripts at `/install.sh` and `/install.ps1` and uses these shorter URLs in its copy buttons. In either case, the final argument selects the SoundPush version to install.

From the repository root, install the frontend dependencies to get the pinned Archivo font and build the static site.

```sh
pnpm -C frontend install --frozen-lockfile
node site/build.mjs
```

The build writes `site/dist/`. The site uses relative asset and navigation paths so it works both at `/soundpush/` on GitHub Pages and at a domain root.

The site advertises its sitemap to Google in `robots.txt`. After deployment, submit `https://daring667.github.io/soundpush/` in Search Console and use URL Inspection to request indexing after significant updates.

The site reuses SoundPush’s application icons and the existing Amazon Music artwork. Run `pnpm -C promo build:assets` from the repository root to capture the product footage and regenerate the MP4, GIF, and poster. The site build generates captions and video metadata from `promo/cues.json`.
