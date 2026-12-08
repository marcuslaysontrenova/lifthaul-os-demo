# LiftHaul: complete go-live activity list

Prepared 8 December 2026 for the founder. Task tracking: issue **#81**. Evidence
rules: `docs/readiness/MVP_GATE_REGISTER_2026-10-16.md`. A box is ticked only
when there is evidence (a run link, a screenshot, a signed document), not when
code exists.

**Where we are:** MVP gates **4 of 9** complete (platform, login and roles,
public booking, hosted booking persistence). Release candidate PR #77 is green
but has not moved since 14 November. Live money is off. **Status: NO-GO.**

Owner key: **F** founder, **H** independent human, **C** Claude Code, **X** Codex,
**G** Gemini in Antigravity, **Q** Queenie (Account Manager agent).

---

## Stage 1: Finish the product (MVP gates 5 to 9)

### 1.1 Release candidate
- [ ] Refresh PR #77 against current `main`; rerun all 7 workflows on the exact head (C)
- [ ] Triage the 12 old open PRs; close those superseded by #77 (C)
- [ ] Fix the production health monitor failing since 19 October (#53, #65) (C)
- [ ] Independent human review of PR #77 and approval of the release window (#34) (H, F)
- [ ] Merge #77 to `main` and record the deployed commit and rollback target (F)

### 1.2 Gate 5: persona acceptance on production
- [ ] Remove the Railway-variable dependency from the persona workflow (#73) (X)
- [ ] Create 11 synthetic persona accounts with fixture markers; store them in the
      GitHub secret `LH_PROD_PERSONA_CREDENTIALS_JSON` (#36) (F)
- [ ] Run `production-persona-uat.yml` on the live commit: 11/11, negative role
      checks, fixture ownership, funds off (C)

### 1.3 Gate 6: recovery and ownership
- [ ] Confirm Railway PostgreSQL backup and point-in-time-recovery settings (F)
- [ ] Restore drill into an isolated database with a witness; record RTO/RPO (#35) (F, H)
- [ ] Run `production-rollback-evidence.yml` and keep the artifact (C)
- [ ] Name the alert owner and incident owner; publish the escalation phone/email (F)
- [ ] Recovery, rollback and auth-email runbooks reviewed (#47) (C)

### 1.4 Gate 7: support, privacy, complaints
- [ ] Publish support channel and hours, complaint response time and escalation path (F)
- [ ] Name the Data Protection Officer and privacy contact; register with NPC if required (F)
- [ ] Finalise Terms, Privacy and Refund texts; remove "launch-gated" placeholders (F)
- [ ] Confirm the login and password-reset email arrives in a real inbox (#36) (F)
- [ ] All public links resolve; browser link check green (C)

### 1.5 Gate 8: fares
- [ ] Approve the rate matrix: per-vehicle base and per-km rates, minimums, VAT,
      waiting time, extra stops, tolls, cancellation fees, provider share (F)
- [ ] Re-benchmark against dated public Lalamove and Transportify scenarios (C)
- [ ] Lock the approved version in the pricing engine and calculator (C, X review)

### 1.6 Gate 9: payments
Decide first: **launch without online payment** (cash or direct bank transfer to
the provider, LiftHaul invoices its fee) or **wait for a licensed payment provider**.
The first lets you open sooner; Gate 9 then stays open with live money off.
- [ ] Choose the launch payment model and record the decision (F)
- [ ] If online: contract a BSP-licensed payment provider (e.g. PayMongo, Xendit,
      Maya Business), approve the fund flow, get production credentials (F)
- [ ] Certify webhooks, reconciliation, refunds and payout controls before any
      live-money flag (X, C)
- [ ] Customer copy never claims escrow or insurance unless contracted (C)

### 1.7 Booking experience (parallel)
- [ ] Cargo-to-vehicle matching, PSGC routing, persona booking UX (#45) (G)
- [ ] Adversarial role checks, payment-off controls, truthful public claims (#46) (X)

---

## Stage 2: Business and legal readiness

### 2.1 Company and permits
- [ ] Confirm the entity that operates LiftHaul (SEC or DTI registration) (F)
- [ ] BIR registration, official receipts or e-invoicing, books of account (F)
- [ ] Mayor's/business permit for the operating address (F)
- [ ] Send the LTFRB inquiry letter; log the reference number
      (`TRENOVATECH-CORE/docs/legal/LIFTHAUL_LTFRB_COMPLIANCE_INQUIRY.md`) (F, Q)
- [ ] Act on LTFRB's reply: open an issue per required change (Q, C)
- [ ] Until LTFRB replies, no "LTFRB-accredited" or "approved" claims anywhere (all)

### 2.2 Contracts
- [ ] Provider (driver/fleet) agreement: independent contractor, fees, payout
      timing, insurance, damage and loss rules, deactivation (F)
- [ ] Customer terms: liability limit, prohibited cargo, cancellation, claims process (F)
- [ ] Data-sharing clause between LiftHaul and providers (Data Privacy Act) (F)

### 2.3 Money
- [ ] Business bank account or Wise PHP account for LiftHaul fees (F)
- [ ] Payout schedule to providers (e.g. weekly) and who approves each run (F)
- [ ] Simple bookkeeping: bookings, fees, payouts, refunds reconciled weekly (F)

### 2.4 Insurance
- [ ] Ask providers for proof of vehicle and cargo insurance at onboarding (F)
- [ ] Decide whether LiftHaul carries its own general liability cover (F)

---

## Stage 3: Supply (providers) before demand

- [ ] Pick the launch area (e.g. Metro Manila plus Cavite, Laguna, Bulacan) (F)
- [ ] Recruit the first providers: target at least 2 per vehicle class you sell (F)
- [ ] Verify each provider: valid ID, OR/CR, driver's licence, LTFRB franchise
      (CPC) where needed, recorded source of each check (F)
- [ ] Onboard providers in the app; each completes one test job (F, C support)
- [ ] Provider support line and dispute contact (F)

---

## Stage 4: Controlled pilot (soft launch)

Use `docs/readiness/CONTROLLED_PILOT_OPERATING_KIT.md`.
- [ ] Invite 5 to 10 friendly business customers (F)
- [ ] Run 20 to 30 real bookings; founder watches each one end to end (F)
- [ ] Daily check: bookings, matched within target time, completed, complaints,
      payment collected, provider paid (F, C report)
- [ ] Fix pilot defects through normal PRs; no hotfixes straight to `main` (C, X, G)
- [ ] Go/no-go review at the end of the pilot: incidents, complaint rate, margin (F)

---

## Stage 5: Public launch

- [ ] Final release: exact commit, rollback target, all gates evidenced (C, F)
- [ ] Turn on public sign-up and booking (F)
- [ ] Launch posts on LinkedIn and Facebook, with lifthaul.com.ph and no
      regulatory claims (Marketing agent drafts, F approves)
- [ ] Google Business Profile, Facebook page, Messenger auto-reply with support hours (F)
- [ ] Targeted outreach to SMEs, hardware stores, e-commerce sellers, contractors
      (Hunter drafts, F approves each send)
- [ ] Customer support rota for the first 2 weeks (F)

---

## Stage 6: First 90 days

- [ ] Weekly metrics: bookings, repeat customers, cancellation rate, on-time rate,
      gross booking value, LiftHaul revenue, provider earnings (C report)
- [ ] Health monitor and alerts green; monthly restore drill (C, F)
- [ ] Monthly fare review against competitors (C, F)
- [ ] Provider quality reviews and deactivation process in use (F)
- [ ] Revisit Gate 9 (online payment) once volume justifies it (F)

---

## Founder's shortest path to the pilot

1. Approve and merge PR #77 after a human review.
2. Add the persona secret and confirm the login email (unblocks Gate 5).
3. Do the restore drill with a witness (closes Gate 6).
4. Approve fares and the support/privacy texts (Gates 7 and 8).
5. Decide "launch without online payment" (Gate 9 stays open, money off).
6. Send the LTFRB letter, register the business, sign up the first providers.
7. Start the controlled pilot.
