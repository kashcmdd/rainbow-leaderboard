# Vendored API docs assets

Swagger UI and ReDoc are served from this directory instead of a CDN because
the app's CSP is `default-src 'self'`; the CDN assets were blocked and `/docs`
rendered blank. `main.py` points `get_swagger_ui_html` and `get_redoc_html` at
these files.

| File | Package | Version | Licence |
|---|---|---|---|
| `swagger-ui-bundle.js` | [swagger-ui-dist](https://www.npmjs.com/package/swagger-ui-dist) | 5.17.14 | Apache-2.0 |
| `swagger-ui.css` | swagger-ui-dist | 5.17.14 | Apache-2.0 |
| `redoc.standalone.js` | [redoc](https://www.npmjs.com/package/redoc) | 2.1.5 | MIT |
| `vantage-docs.css` | this project | — | MIT (see `LICENSE` in the repo root) |

Licence texts are included as `LICENSE-swagger-ui.txt` (Apache-2.0, SmartBear
Software) and `LICENSE-redoc.txt` (MIT, Rebilly, Inc.).

The bundle banner mentions a `*.LICENSE.txt` file; that sidecar is not
published on the CDN, so the package licence and the upstream `NOTICE`
("swagger-ui, Copyright 2020-2021 SmartBear Software Inc.") are recorded here
instead.

## Checksums

```text
c2e4a9ef08144839ff47c14202063ecfe4e59e70a4e7154a26bd50d880c88ba1  swagger-ui-bundle.js
40170f0ee859d17f92131ba707329a88a070e4f66874d11365e9a77d232f6117  swagger-ui.css
be5c3330c8c35b8fceb29a5b7552ad45bffc2fd9494fe2e1a82fa94179eb5f8f  redoc.standalone.js
```

## Updating

```bash
cd app/static/swagger
curl -sSLo swagger-ui-bundle.js https://cdn.jsdelivr.net/npm/swagger-ui-dist@<version>/swagger-ui-bundle.js
curl -sSLo swagger-ui.css       https://cdn.jsdelivr.net/npm/swagger-ui-dist@<version>/swagger-ui.css
curl -sSLo redoc.standalone.js  https://cdn.jsdelivr.net/npm/redoc@<version>/bundles/redoc.standalone.js
curl -sSLo LICENSE-swagger-ui.txt https://cdn.jsdelivr.net/npm/swagger-ui-dist@<version>/LICENSE
curl -sSLo LICENSE-redoc.txt      https://cdn.jsdelivr.net/npm/redoc@<version>/LICENSE
sha256sum swagger-ui-bundle.js swagger-ui.css redoc.standalone.js
```

Then update the version table and checksums above, rebuild the image, and check
`/docs` and `/redoc` (the theme in `vantage-docs.css` targets Swagger UI 5 and
ReDoc 2 class names, so a major bump may need selector updates).
