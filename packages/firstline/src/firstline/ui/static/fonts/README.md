# Vendored fonts

The admin UI serves these files itself, so a self-hosted Firstline makes no third-party font
requests. Each family is licensed under the SIL Open Font License 1.1; the license text sits
next to the files. The files were downloaded unmodified from Google Fonts (`fonts.gstatic.com`)
through the CSS2 API request named in `DESIGN.md` ("Typography"):
`https://fonts.googleapis.com/css2?family=Bricolage+Grotesque:opsz,wght@12..96,500..700&family=Schibsted+Grotesk:wght@400..700&family=Geist+Mono:wght@400..600&display=swap`.
Only the latin and latin-ext subsets are kept (plus Geist Mono's `symbols2` box-drawing subset);
`app.css` declares each file's `unicode-range`.

| File | Family | Version | Axes | Subset | License | Source |
|---|---|---|---|---|---|---|
| `bricolage-grotesque-latin.woff2` | Bricolage Grotesque | Google Fonts v9 | opsz 12–96, wght 500–700 | latin | OFL 1.1 (`OFL-BricolageGrotesque.txt`) | https://fonts.gstatic.com/s/bricolagegrotesque/v9/3y9K6as8bTXq_nANBjzKo3IeZx8z6up5BeSl9D4dj_x9PpZBMlGIInHWVyNJ.woff2 |
| `bricolage-grotesque-latin-ext.woff2` | Bricolage Grotesque | Google Fonts v9 | opsz 12–96, wght 500–700 | latin-ext | OFL 1.1 (`OFL-BricolageGrotesque.txt`) | https://fonts.gstatic.com/s/bricolagegrotesque/v9/3y9K6as8bTXq_nANBjzKo3IeZx8z6up5BeSl9D4dj_x9PpZBMlGGInHWVyNJtvI.woff2 |
| `schibsted-grotesk-latin.woff2` | Schibsted Grotesk | Google Fonts v7 | wght 400–700 | latin | OFL 1.1 (`OFL-SchibstedGrotesk.txt`) | https://fonts.gstatic.com/s/schibstedgrotesk/v7/Jqz55SSPQuCQF3t8uOwiUL-taUTtap9GayojdSFO.woff2 |
| `schibsted-grotesk-latin-ext.woff2` | Schibsted Grotesk | Google Fonts v7 | wght 400–700 | latin-ext | OFL 1.1 (`OFL-SchibstedGrotesk.txt`) | https://fonts.gstatic.com/s/schibstedgrotesk/v7/Jqz55SSPQuCQF3t8uOwiUL-taUTtap9IayojdSFOd1I.woff2 |
| `geist-mono-latin.woff2` | Geist Mono | Google Fonts v6 | wght 400–600 | latin | OFL 1.1 (`OFL-GeistMono.txt`) | https://fonts.gstatic.com/s/geistmono/v6/or3nQ6H-1_WfwkMZI_qYFrcdmhHkjko.woff2 |
| `geist-mono-latin-ext.woff2` | Geist Mono | Google Fonts v6 | wght 400–600 | latin-ext | OFL 1.1 (`OFL-GeistMono.txt`) | https://fonts.gstatic.com/s/geistmono/v6/or3nQ6H-1_WfwkMZI_qYFrkdmhHkjkotbA.woff2 |
| `geist-mono-symbols2.woff2` | Geist Mono | Google Fonts v6 | wght 400–600 | symbols2 (U+2000-2001, U+2004-2008, U+200A, U+23B8-23BD, U+2500-259F) | OFL 1.1 (`OFL-GeistMono.txt`) | https://fonts.gstatic.com/s/geistmono/v6/or3nQ6H-1_WfwkMZI_qYFg08vz7MhEIVVeA.woff2 |

| License file | Family | Source |
|---|---|---|
| `OFL-BricolageGrotesque.txt` | Bricolage Grotesque | https://raw.githubusercontent.com/google/fonts/main/ofl/bricolagegrotesque/OFL.txt |
| `OFL-SchibstedGrotesk.txt` | Schibsted Grotesk | https://raw.githubusercontent.com/google/fonts/main/ofl/schibstedgrotesk/OFL.txt |
| `OFL-GeistMono.txt` | Geist Mono | https://raw.githubusercontent.com/google/fonts/main/ofl/geistmono/OFL.txt |

The `⌘` glyph is not in these subsets; it falls back to the system font.
