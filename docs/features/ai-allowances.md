# AI allowances (Minty support)

Owner, 2026-11-18. Every company reads receipts (Petty Cash) and invoices (Payment Request) with
AI against its own **grants** - minty-db v0.13's `ai_grant` - and every **superuser** (`system_role`
`superadmin`) can see each company's allowance and give it a grant here. Anyone else is refused
(403 "Only Minty support can manage AI allowances."). minty-web draws it as Select Company's
**AI allowances** mode, beside Archive companies (owner, 2026-11-19: no page of its own; its
`docs/features/entities.md`).

| Route | What |
|---|---|
| `GET /api/me/ai/companies[?q=&page=\|?ids=]` | Companies not archived, A to Z, 25 a page (`q` filters by name; `ids` = exactly those companies, at most 500, no page - the list's AI mode): `percent_left`, `blocked`, `why` (`used_up` | `no_subscription` | null; the user 2026-12-03), `hkd_used`/`hkd_given` (HKD as text) and `tokens_used`/`tokens_given` over the grants that still have room, `has_grant` (false = nothing given yet; a grant due counts - the HKD of a company on a module trial, or a paying company's period grant), answered `reads`, `last_read_at`; `total` |
| `GET /api/me/ai/companies/<id>` | One company: `allowance` (grants and the extra caps; `hkd_left`), `cycle_hkd` (the HKD a module trial and each billing period bring) and `hkd_per_usd`, every grant newest first (`source` = `cycle` \| `credit` \| `manual` \| `trial` \| `default`, `hkd_total`/`hkd_used`, token and read totals and use, `expires_at`, `open`, `granted_by`, `note`), its 20 newest reads (each with its `id` and `cost_hkd`) and `reads_more` when older ones are left |
| `GET /api/me/ai/companies/<id>/reads?before=<read id>` | "Show more reads" (owner, 2026-11-19): the next 20 reads older than that read, `{reads, more}`. The cursor is (created_at, id), compared in the database; a read that isn't this company's is 404 |
| `POST /api/me/ai/companies/<id>/grants` | HKD **credits** `{hkd, note?}` (the user, 2026-12-02: 0.01-100,000.00 to the cent, no end date - `days` is refused, so are tokens or reads beside it; `source='credit'`, "Credits given to ...") or a grant `{tokens?, reads?, days?, note?}` - at least tokens or reads; tokens 1-10,000,000, reads 1-10,000, days 1-3,650 (empty = no end), note up to 255; commas allowed. `granted_by` = the superuser's email. 201 with the company again and `message`; 422 `{error, fields}` with one sentence per field |
| `POST /api/me/ai/companies/<id>/grants/<grant id>/end` | End that grant now (owner, 2026-11-20): its unused tokens and reads can't be used anymore. Sets `expires_at` (what the allowance counts by) and `ended_at`/`ended_by` (the superuser's email; minty-db v0.16) together; the grant stays in the list as Ended, so an ended trial never comes back and an ended period grant is not given again in that period (the next period's comes as usual). 404 "I couldn't find that grant." for another company's grant; 409 "This grant has already ended." when it has ended or expired. Answers the company with `message: "Grant ended."`; each grant in the company's answer carries `ended_at` and `ended_by` |

The automatic grants are in HKD and come with the subscription, never billed (the user,
2026-12-02; minty-db v0.23, minty-shared v0.31): `ai_policy.cycle_hkd` (HKD 20) for the company's
**module trial**, then for **each billing period** while it pays (from the payer's anchor, the first
prorated like billing in whole cents, only while a paid module's access stands). There is no AI
trial any more; the `trial` grants of 2026-11-27 are still charged and listed as "AI trial". A read
is charged its cost in HKD (`ai_read.cost_hkd`). Credits and grants given here add to that: a read
uses the grant that expires soonest, so credits (no end date) carry over and are used last. The
full rules are minty-petty-cash-api's `docs/features/expense-ai.md`.

Code: `hub/ai_grants.py` on `minty_shared.django.ai_allowance` (minty-shared-py v0.31:
`grants_of_many` + `subscriptions_of_many` for the list, `grant_allowance`/`with_due`) - the same
code the two readers reserve and charge with, so the page and the reader never disagree. HKD is sent
as exact text ("20.00", a read's "0.050015"). A missing or unusable `ai_policy` row answers 503
(reading is off). The models, the HKD per trial and period, the rate and the extra caps are not here
(owner: grants only); they stay on minty-petty-cash-api's `manage.py ai_policy`.

Tests: `hub/tests/test_ai_grants.py`.
