"""GitHub Pages publishes a minimal redirect to the main SoundPush site."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / "site"
MAIN_SITE = "https://homeserver.tail4f778c.ts.net:8443/"


def test_pages_site_is_only_a_redirect_to_the_main_site():
    for name in ("index.html", "404.html"):
        html = (SITE / name).read_text(encoding="utf-8")
        assert f'content="0; url={MAIN_SITE}"' in html
        assert f'location.replace("{MAIN_SITE}")' in html
        assert f'href="{MAIN_SITE}"' in html
        assert 'name="robots" content="noindex"' in html
        assert "daring667.github.io" not in html
        assert "Apple Music" not in html
        assert "TIDAL" not in html


def test_pages_site_has_no_old_showcase_build_or_assets():
    assert sorted(path.name for path in SITE.iterdir()) == [
        "404.html",
        "README.md",
        "index.html",
    ]
    workflow = (ROOT / ".github" / "workflows" / "pages.yml").read_text(encoding="utf-8")
    assert "path: site" in workflow
    assert "site/build.mjs" not in workflow
    assert "pnpm" not in workflow
