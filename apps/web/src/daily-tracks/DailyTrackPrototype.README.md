# Daily Track layout prototype — throwaway

Question: should the page start from a strategy overview, a daily journal, or comparison across strategies?

Run from the repository root:

```sh
mise exec -- pnpm --dir apps/web prototype:daily
```

Open <http://127.0.0.1:5184/browser/fixtures/daily-track-prototype.html?variant=A&data=demo>.

- `variant=A`: strategy overview; returns, allocation, holdings and changes together.
- `variant=B`: daily journal; dates, daily results and execution narrative.
- `variant=C`: comparative workspace; curves, strategy table and selected detail.
- `data=demo`: synthetic returns and history; comparative account values are also examples.
- `data=current`: frozen visible-page snapshot of the 20-day momentum track, captured on 2026-10-01. No new observations and no tracking return curve.

This offline fixture follows the existing `browser/fixtures` entry convention because the live page's authentication bootstrap requires its original origin. The preview server has no API proxy, authentication, request rewriting or mutation controls. It uses the existing local brand assets, fonts, UI primitives and dark tokens. All state is in memory or the URL. It is not a production route.

Desktop browser verification: variant buttons and arrow keys, holdings tab and detail sheet, daily date selection, comparative strategy selection, curve visibility and snapshot switch. Typecheck and frontend build/bundle budget passed. No production workflow or backend tests are claimed for this visual prototype.

Screenshots: `.local/daily-tracks-ui/prototype-A.jpg`, `prototype-B.jpg`, `prototype-C.jpg`.

Accepted on 2026-10-01: A for strategy detail, B as the daily-review tab, C for the multi-strategy entry. This branch preserves the throwaway prototype as the design source. Production must use real observations, distinguish missing/expired records, and show the starting account while there are no new observations. Synthetic performance and narrated example events must not enter the product.
