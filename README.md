# Mender website

The landing page for [Mender](https://github.com/dileepadev/mender), served from this branch at <https://dileepadev.github.io/mender/>.

This branch holds the website and nothing else. It shares no history with `main`, where the code and the docs are, so never merge one into the other.

| File | What it is |
| --- | --- |
| `index.html` | The page, readable without JavaScript |
| `assets/styles.css` | Layout and components |
| `assets/brand-tokens.css` | Colours, type, and spacing, copied from [dileepa-dev](https://github.com/dileepadev/dileepa-dev). Do not edit it here |
| `assets/script.js` | The theme switch, the copy buttons, and the replay |
| `assets/logo.svg` | The logo, also on `main` in `docs/assets/` |

There is no build step. To preview a change, run this and open <http://localhost:8000>:

```bash
python3 -m http.server
```

GitHub Pages publishes every push to this branch.

The figures on the page come from the [benchmark](https://github.com/dileepadev/mender/blob/main/docs/benchmark.md), and the two runs from [mender-experiment](https://github.com/dileepadev/mender-experiment). When either changes, update the page.
