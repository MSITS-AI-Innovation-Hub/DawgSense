# TruStory UI: Agent Guide

Proof-of-concept front end for Mississippi DPS / MBI statement analysis. **Advisory / decision support only.** Synthetic test data by default. Data access goes through `@/lib/api` (mock or live provider).

## Shared contracts (do not reinvent)

- Types: always import from `@/types` (`src/types/index.ts`). **Never invent new types.**
- Data access: always go through `@/lib/api`. Never import `@/mocks/data` from components.
- Providers: `@/lib/providers/mock`, `@/lib/providers/live`; interface in `@/lib/providers/types`.
- Live HTTP: same-origin `/api/trustory/*` proxy only. Env: `TRUSTORY_*` (never `NEXT_PUBLIC_` for secrets).
- Session data source is `demo` | `live` (never mixed). `TRUSTORY_FALLBACK` (`auto` | `ask` | `off`) controls live failure behavior. Always show DEMO DATA / LIVE: AWS tags.
- Contract: `docs/api-contract.md`, Zod in `@/lib/contract/schemas`, adapters in `@/lib/adapters`.
- Player jump-to-time: `@/store/player`
- Formatting: `@/lib/format`

## Folder ownership

| Agent | Owns |
| --- | --- |
| **Agent A** | `/app/cases/page.tsx`, `/app/cases/new/**`, `/app/cases/[caseId]/processing/**`, `/app/cases/[caseId]/page.tsx`, `/components/cases/**`, `/components/upload/**`, `/components/pipeline/**` |
| **Agent B** | `/app/cases/[caseId]/transcripts/**`, `/components/video/**`, `/components/transcript/**` |
| **Agent C** | `/app/cases/[caseId]/comparison/**`, `/components/comparison/**`, `/components/claims/**` |
| **Agent D** | `/app/cases/[caseId]/report/**`, `/app/cases/[caseId]/audit/**`, `/app/audit/**`, `/app/evaluation/**`, `/app/settings/**`, `/components/report/**`, `/components/audit/**`, `/components/evaluation/**` |
| **Shared (merged)** | `/types`, `/mocks`, `/lib`, `/store`, `/components/ui`, `/app/layout.tsx`, `/app/api/**`, `/docs`, `/fixtures` |

Agents A to D have been merged. Shared contracts under `/types`, `/mocks`, `/lib`, `/store`, `/components/ui`, and `/app/layout.tsx` may be edited directly. Prefer keeping `@/lib/api` signatures backward compatible.

## Design rules

- Professional, calm, secure government software that is still beautiful.
- Navy/slate neutrals, teal accent (`#14b8a6`-ish), amber = potential contradiction, green = consistent, slate = unrelated, red = destructive actions only.
- Light theme default; dark mode supported. Inter font. Rounded-xl cards, soft shadows, 8px spacing grid.
- Persistent advisory banner: *"Advisory only. AI output requires human investigator review. Not a credibility or legal determination."*
- Show **Synthetic test data** badge where case/mock content appears.
- Never use: lie, deceptive, guilty, credibility score. Prefer: potential inconsistency, possible contradiction, needs review.
- Every comparison flag UI must show statement ID, speaker, timestamp, and exact excerpt.
- Evidence Integrity Ledger / tamper-evident hash chain (not "blockchain"). Live custody fields come from the backend evidence record; UI never claims to verify KMS signatures itself.
- Never use em dashes or en dashes in UI copy, mock data, exports, or docs.

## Definition of done

- `npm run build` passes
- `npm test` and `npm run check:secrets` pass
- No console errors
- No TypeScript errors
- Every data-fetching view has **loading**, **empty**, and **error** states
