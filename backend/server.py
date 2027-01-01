"""RGO OS backend — minimal stdlib HTTP API over the core service layer.

Real server-side API (no framework needed to run). Auth via Bearer token from
POST /login. Every handler enforces authorization inside the service layer.
AppError subclasses map to proper HTTP status codes. Swap this thin layer for
FastAPI/Flask later without touching core.py.

Run:  python server.py           # serves on http://127.0.0.1:8787 with a seeded demo DB
"""
from __future__ import annotations

import json
import ipaddress
import logging
import mimetypes
import os
import signal
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

import core
import ops
import admin
import catalog   # noqa: F401  (ensures full schema/roles registered)
import pdfgen
import admin_platform
import org
import tenant
import db

# --- configuration (never hard-coded; env-driven) --------------------------
APP_ENV = os.environ.get("APP_ENV", "development")
DEBUG = os.environ.get("APP_DEBUG", "false").lower() == "true"
PORT = int(os.environ.get("PORT", "8787"))
CORS_ORIGINS = [o.strip() for o in os.environ.get("CORS_ORIGINS", "").split(",") if o.strip()]
APP_SECRET = os.environ.get("APP_SECRET")
PUBLIC_ROOT = Path(os.environ.get("PUBLIC_ROOT") or Path(__file__).resolve().parent.parent).resolve()

logging.basicConfig(level=logging.DEBUG if DEBUG else logging.INFO,
                    format='{"ts":"%(asctime)s","level":"%(levelname)s","msg":"%(message)s"}')
log = logging.getLogger("rgo")


def _release_metadata(env=None):
    """Return non-secret deployment identity for probes and release evidence.

    Railway and Render expose commit/deployment identifiers under different names.
    Explicit LiftHaul variables take precedence so other hosts can provide the same
    contract. Missing values stay honest instead of fabricating an identity.
    """
    env = os.environ if env is None else env
    release_sha = next((str(env.get(key, "")).strip() for key in (
        "LIFTHAUL_RELEASE_SHA", "RAILWAY_GIT_COMMIT_SHA", "RENDER_GIT_COMMIT",
        "SOURCE_VERSION",
    ) if str(env.get(key, "")).strip()), "unknown")
    deployment_id = next((str(env.get(key, "")).strip() for key in (
        "LIFTHAUL_DEPLOYMENT_ID", "RAILWAY_DEPLOYMENT_ID", "RENDER_SERVICE_ID",
    ) if str(env.get(key, "")).strip()), "unknown")
    return {"release_sha": release_sha, "deployment_id": deployment_id}


def _production_config_errors(env=None):
    """Return deploy-blocking production configuration errors.

    Kept pure so CI can prove the fail-closed contract without spawning a server.
    """
    env = os.environ if env is None else env
    # A missing value preserves the documented local-development default;
    # any explicit non-development value (including staging/unknown) fails closed.
    app_env = str(env.get("APP_ENV", "development")).strip().lower() or "development"
    if app_env in ("development", "dev", "local", "test", "testing"):
        return []
    required = ("APP_SECRET", "DATABASE_URL", "CORS_ORIGINS", "LH_ADMIN_EMAIL", "LH_ADMIN_PASSWORD")
    errors = [f"missing {k}" for k in required if not str(env.get(k, "")).strip()]
    secret = str(env.get("APP_SECRET", ""))
    if secret and (len(secret) < 32 or any(x in secret.lower() for x in ("change_me", "local_dev", "not-a-real-secret"))):
        errors.append("APP_SECRET must be 32+ characters and not a placeholder")
    db_url = str(env.get("DATABASE_URL", ""))
    if db_url and not db_url.startswith(("postgres://", "postgresql://")):
        errors.append("DATABASE_URL must use PostgreSQL in production")
    origins = [o.strip() for o in str(env.get("CORS_ORIGINS", "")).split(",") if o.strip()]
    if "*" in origins:
        errors.append("CORS_ORIGINS must not contain '*'")
    ci_mode = str(env.get("LIFTHAUL_CI", "")).lower() == "true"
    for origin in origins:
        local_ci = ci_mode and origin.startswith(("http://localhost", "http://127.0.0.1"))
        if not origin.startswith("https://") and not local_ci:
            errors.append(f"CORS origin must use HTTPS: {origin}")
    email = str(env.get("LH_ADMIN_EMAIL", "")).strip().lower()
    if email and ("@" not in email or (email.endswith((".demo", ".invalid")) and
                                       str(env.get("LIFTHAUL_CI", "")).lower() != "true")):
        errors.append("LH_ADMIN_EMAIL must be a real operational address")
    bootstrap_pw = str(env.get("LH_ADMIN_PASSWORD", ""))
    weak = bootstrap_pw.lower() in {"demo1234", "password", "password123", "changeme"}
    strong_classes = (any(c.islower() for c in bootstrap_pw), any(c.isupper() for c in bootstrap_pw),
                      any(c.isdigit() for c in bootstrap_pw))
    if bootstrap_pw and (len(bootstrap_pw) < 14 or weak or not all(strong_classes)):
        errors.append("LH_ADMIN_PASSWORD must be 14+ characters with upper, lower and numeric characters")
    if str(env.get("REVENUE_DNA_ENFORCEMENT", "")).strip().lower() != "enforce":
        errors.append("REVENUE_DNA_ENFORCEMENT must be 'enforce' outside development/test")
    gateway_mode = str(env.get("PAYMENT_GATEWAY_MODE", "disabled")).strip().lower()
    truthy = lambda key: str(env.get(key, "")).strip().lower() in ("1", "true", "yes", "on")
    if truthy("LIVE_PROTECTED_FUNDS_ENABLED") and gateway_mode != "production":
        errors.append("LIVE_PROTECTED_FUNDS_ENABLED requires PAYMENT_GATEWAY_MODE=production")
    if gateway_mode == "production":
        for key in ("XENDIT_SECRET_KEY", "XENDIT_WEBHOOK_TOKEN", "PAYMENT_ENABLED_CHANNELS",
                    "PAYMENT_RETURN_BASE_URL"):
            if not str(env.get(key, "")).strip():
                errors.append(f"missing {key} for production payments")
        if not str(env.get("PAYMENT_RETURN_BASE_URL", "")).strip().startswith("https://"):
            errors.append("PAYMENT_RETURN_BASE_URL must use HTTPS")
        for key in ("PAYMENT_PROVIDER_CERTIFIED", "PAYMENT_PRODUCTION_PILOT_APPROVED",
                    "PAYMENT_RECONCILIATION_AUTOMATION", "PAYMENT_REGULATORY_ROLE_APPROVED",
                    "PAYMENT_SAFEGUARDED_FUNDS_APPROVED",
                    "PAYMENT_INDEPENDENT_SECURITY_TEST_APPROVED", "PAYMENT_DR_RESTORE_APPROVED"):
            if str(env.get(key, "")).strip().lower() not in ("1", "true", "yes", "on"):
                errors.append(f"{key} must be enabled for production payments")
    if truthy("ADMIN_FEE_WISE_ENABLED"):
        for key in ("WISE_API_KEY", "WISE_PROFILE_ID", "WISE_ADMIN_FEE_RECIPIENT_ID",
                    "WISE_BALANCE_ID"):
            if not str(env.get(key, "")).strip():
                errors.append(f"missing {key} for production Wise settlement")
        for key in ("WISE_BUSINESS_ACCOUNT_APPROVED", "WISE_API_FUNDING_APPROVED",
                    "ADMIN_FEE_EARLY_RELEASE_APPROVED"):
            if not truthy(key):
                errors.append(f"{key} must be enabled for production Wise settlement")
    return errors


def validate_config():
    """Fail fast + safe when production configuration is missing or unsafe."""
    errors = _production_config_errors()
    if errors:
        log.error("startup blocked: unsafe production config: %s", "; ".join(errors))
        sys.exit(2)
    _guard_env_posture()


def _guard_env_posture():
    """Startup guard so an ambiguous or missing APP_ENV cannot accidentally behave like development.
    Security-sensitive surfaces (e.g. the one-time signup code) fail closed unless APP_ENV is an
    explicitly-recognised dev/test value; here we make that posture loud and auditable at boot."""
    import public_provider as _pp
    posture = _pp.env_posture()
    if not posture["recognised"]:
        log.warning('unrecognised APP_ENV=%s -> treating as PRODUCTION for security decisions '
                    '(one-time codes will not be surfaced). Set APP_ENV explicitly to development/'
                    'test/staging/production.', posture["app_env"])
    log.info('env posture: app_env=%s dev_code_allowed=%s treated_as_production=%s',
             posture["app_env"], posture["dev_code_allowed"], posture["treated_as_production"])


validate_config()
import threading
import db_pool
_DATABASE_URL = os.environ.get("DATABASE_URL")
log.info("database bootstrap starting driver=%s",
         "postgres" if _DATABASE_URL and _DATABASE_URL.startswith(("postgres://", "postgresql://")) else "sqlite")
_conn_single = db.connect(_DATABASE_URL)             # sqlite (dev) or postgres (prod)
log.info("database bootstrap complete schema_version=%s", db.current_version(_conn_single))
_DB_LOCK = threading.Lock()                          # serialize DB access (single-conn mode)
# Concurrency mode: when pooling is enabled (auto for Postgres, or LIFTHAUL_DB_POOL=1)
# each request checks out its own connection and runs WITHOUT the global lock, so
# transactions execute concurrently. Otherwise we keep the safe single-connection path.
_POOL = db_pool.build(_DATABASE_URL) if db_pool.should_pool(_DATABASE_URL) else None
_conn = db_pool.ConnProxy(_conn_single) if _POOL else _conn_single
_store = pdfgen.DbStore(_conn)                       # durable across process/container restarts
# Backpressure: bound in-flight pooled requests to the pool capacity so a booking spike
# sheds load gracefully (503, retryable) instead of exhausting connections or piling up
# threads. Excess requests wait up to LIFTHAUL_CHECKOUT_TIMEOUT before being shed.
_INFLIGHT = threading.BoundedSemaphore(_POOL.capacity) if _POOL else None
_CHECKOUT_TIMEOUT = float(os.environ.get("LIFTHAUL_CHECKOUT_TIMEOUT", "10") or "10")


def _seed_users():
    production = APP_ENV.strip().lower() not in ("development", "dev", "local", "test", "testing")
    if production:
        # Production receives exactly one explicitly-configured bootstrap admin.
        # Known demo credentials must never be created on a live database.
        users = ((os.environ["LH_ADMIN_EMAIL"], os.environ["LH_ADMIN_PASSWORD"], "admin", "Bootstrap Admin"),)
    else:
        users = tuple((em, "demo1234", role, name) for em, role, name in (
            ("admin@lifthaul.demo", "admin", "Admin"),
            ("finance@lifthaul.demo", "finance", "Finance"),
            ("ops@lifthaul.demo", "operations_manager", "Operations"),
            ("admin@rgo.demo", "admin", "Admin"),
            ("est@rgo.demo", "estimator", "Estimator"),
            ("appr@rgo.demo", "approver", "Approver"),
            ("fin@rgo.demo", "finance", "Finance"),
        ))
    for em, pw, role, name in users:
        if _conn.execute("SELECT 1 FROM users WHERE email=?", (em.lower(),)).fetchone():
            continue
        try:
            core.create_user(_conn, em, pw, role, name)
        except core.ConflictError:
            pass
        except Exception:
            # PostgreSQL aborts a transaction on a concurrent unique violation.
            # Recover only when another instance successfully created the same
            # bootstrap user; otherwise preserve the real startup failure.
            _conn.rollback()
            if not _conn.execute("SELECT 1 FROM users WHERE email=?", (em.lower(),)).fetchone():
                raise


_seed_users()
if APP_ENV.strip().lower() in ("development", "dev", "local", "test", "testing"):
    import client_auth as _client_auth
    _client_auth.seed_demo_workspace(_conn)
_provider = core.MockWiseProvider()


def _actor(handler):
    auth = handler.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise core.AuthError("missing bearer token")
    import security
    actor = security.actor_checked(_conn, auth[7:])
    actor["_session_token"] = auth[7:]  # private request context; never returned by API payloads
    admin_platform.apply_rbac(_conn, actor)   # C-005: data-driven RBAC (flag-gated, reversible)
    return actor


# route table: (METHOD, path) -> handler(actor, body, params)
def _routes():
    def login(actor, body, _):
        # C-007: guarded login (lockout -> credentials -> status -> MFA -> session + history)
        import client_auth
        identifier = body.get("identifier") or body.get("email")
        email = client_auth.resolve_identifier(_conn, identifier)
        return {"token": admin_platform.guarded_login(
            _conn, email, body["password"], mfa_code=body.get("mfa_code"))}

    def forgot_password(actor, body, _):
        import client_auth
        return client_auth.request_password_reset(
            _conn, body.get("identifier"),
            reveal_token=client_auth.development_token_allowed())

    def public_reset_password(actor, body, _):
        import client_auth
        return client_auth.reset_password(_conn, body.get("token"), body.get("new_password"))

    def logout(actor, body, _):
        import security
        security.logout(_conn, actor["_session_token"])
        return {"ok": True}

    def create_customer(actor, body, _):
        return {"id": core.create_customer(_conn, actor, body["name"], body.get("contact"), body.get("email"))}

    def create_booking(actor, body, _):
        return {"id": core.create_booking(_conn, actor, body["customer_id"], body.get("service"),
                                          body.get("cargo"), body.get("weight"),
                                          body.get("from"), body.get("to"), body.get("date"))}

    def get_booking(actor, body, p):
        return core.get_booking(_conn, actor, int(p["id"]))

    def update_booking(actor, body, p):
        return core.update_booking(_conn, actor, int(p["id"]), body)

    def review(actor, body, p):
        core.review_booking(_conn, actor, int(p["id"])); return {"ok": True}

    def ready(actor, body, p):
        core.ready_for_quotation(_conn, actor, int(p["id"])); return {"ok": True}

    def create_quote(actor, body, p):
        return {"id": core.create_quotation(_conn, actor, int(p["id"]), body["lines"],
                                            body.get("discount_pct", 0), body.get("dp_pct"),
                                            body.get("est_cost", 0))}

    def get_quote(actor, body, p):
        return core.get_quotation(_conn, actor, int(p["id"]))

    def rate_catalog(actor, body, p):
        """Equipment catalog for the quotation builder. internal_cost is redacted unless the
        actor may view carrier cost — the master selling rate is always visible to quoters."""
        import rates, tenant
        core._require_either(actor, "quotation.read", "quotation.view")
        show_cost = core.can(actor, "quotation.carrier_cost.view")
        frag, params = tenant.predicate(actor)             # own-tenant + global rate cards only
        out = []
        for r in _conn.execute("SELECT * FROM rate_cards WHERE status='ACTIVE' AND superseded=0"
                               + frag + " ORDER BY equipment_code", params).fetchall():
            d = {"equipment_code": r["equipment_code"], "equipment_name": r["equipment_name"],
                 "service_type": r["service_type"], "billing_unit": r["billing_unit"],
                 "standard_rate": r["standard_rate"], "min_rate": r["min_rate"],
                 "currency": r["currency"], "version": r["version"],
                 "internal_cost": r["internal_cost"] if show_cost else None}
            out.append(d)
        return {"catalog": out}

    def price_preview(actor, body, p):
        """Server-side authoritative pricing preview for a line (the UI must treat this as truth).
        Resolves the standard rate from the catalog, computes subtotal/gross-profit/margin, and
        reports variance + whether an override reason / approval will be required."""
        import rates, policy
        core._require_either(actor, "quotation.read", "quotation.view")
        code = body.get("equipment_code")
        card = rates.resolve_rate(_conn, code, customer_id=body.get("customer_id"),
                                  tenant_id=actor.get("tenant_id")) if code else None
        standard_rate = body.get("standard_rate")
        if standard_rate is None:
            standard_rate = card["standard_rate"] if card else body.get("quoted_rate", 0)
        quoted_rate = body.get("quoted_rate", standard_rate)
        internal_cost = body.get("internal_cost")
        if internal_cost is None:
            internal_cost = card["internal_cost"] if (card and card["internal_cost"] is not None) else 0
        priced = rates.price_line(quoted_rate, body.get("qty", 1), body.get("days", 1),
                                  body.get("discount_pct", 0), internal_cost)
        var = rates.variance(standard_rate, quoted_rate)
        show_cost = core.can(actor, "quotation.carrier_cost.view")
        show_margin = core.can(actor, "quotation.margin.view")
        return {"standard_rate": standard_rate, "quoted_rate": quoted_rate,
                "billing_unit": (card["billing_unit"] if card else body.get("billing_unit", "day")),
                "subtotal": priced["subtotal"], "discount": priced["discount"],
                "internal_cost": internal_cost if show_cost else None,
                "gross_profit": priced["gross_profit"] if show_margin else None,
                "margin_percent": priced["margin_percent"] if show_margin else None,
                "variance": var, "reason_required": var["abs_pct"] >= rates.DEFAULT_REASON_THRESHOLD_PCT,
                "below_min_rate": bool(card and card["min_rate"] is not None and quoted_rate < card["min_rate"])}

    def update_quote(actor, body, p):
        return core.update_quotation_draft(
            _conn, actor, int(p["id"]), body.get("lines"), body.get("discount_pct"),
            body.get("dp_pct"), body.get("est_cost"),
        )

    def submit_quote(actor, body, p):
        return {"status": core.submit_quotation(_conn, actor, int(p["id"]))}

    def approve_quote(actor, body, p):
        core.approve_quotation(_conn, actor, int(p["id"]), body.get("comment"), body.get("override_reason")); return {"ok": True}

    def return_quote(actor, body, p):
        core.return_quotation(_conn, actor, int(p["id"]), body.get("reason"), body.get("override_reason")); return {"ok": True}

    def reject_quote(actor, body, p):
        core.reject_quotation(_conn, actor, int(p["id"]), body.get("reason"), body.get("override_reason")); return {"ok": True}

    def send_quote(actor, body, p):
        core.send_quotation(_conn, actor, int(p["id"])); return {"ok": True}

    def accept_quote(actor, body, p):
        core.accept_quotation(_conn, actor, int(p["id"]), body["accepted_by"],
                              body.get("position"), body.get("terms_version", "v1")); return {"ok": True}

    def pay_request(actor, body, p):
        return {"id": core.create_payment_request(_conn, actor, int(p["id"]), _provider)}

    def pay_link(actor, body, p):
        return {"link": core.register_payment_link(_conn, actor, int(p["id"]), _provider)}

    def pay_evidence(actor, body, p):
        core.submit_payment_evidence(_conn, actor, int(p["id"]), body.get("proof", "receipt")); return {"ok": True}

    def pay_verify(actor, body, p):
        return {"status": core.verify_payment(_conn, actor, int(p["id"]), body["amount_received"],
                                             body["txn_ref"], body.get("fees", 0), body.get("notes"))}

    def confirm(actor, body, p):
        return {"job_no": core.confirm_job(_conn, actor, int(p["id"]))}

    def audit(actor, body, p):
        core.require(actor, "booking.read")
        return {"audit": core.list_audit(_conn, "booking", int(p["id"]))}

    def me_perms(actor, body, p):
        """Authenticated effective-permissions payload — the single authority the frontend gates on
        (no duplicate RBAC engine in JS). Resolves wildcards to concrete granted codes."""
        cat = [r["code"] for r in _conn.execute("SELECT code FROM admin_permissions").fetchall()]
        granted = sorted([c for c in cat if core.can(actor, c)])
        fin = {"customer_price": core.can(actor, "quotation.customer_price.view"),
               "carrier_cost": core.can(actor, "quotation.carrier_cost.view"),
               "platform_fee": core.can(actor, "quotation.platform_fee.view"),
               "margin": core.can(actor, "quotation.margin.view")}
        return {"user": actor.get("email") or actor.get("name"), "role": actor.get("role"),
                "is_super": ("*" in (actor.get("perms") or set())),
                "permissions": granted, "financial": fin}

    return {
        ("POST", "/login"): login,
        ("POST", "/public/auth/forgot-password"): forgot_password,
        ("POST", "/public/auth/reset-password"): public_reset_password,
        ("POST", "/logout"): logout,
        ("GET", "/me/permissions"): me_perms,
        ("POST", "/customers"): create_customer,
        ("POST", "/bookings"): create_booking,
        ("GET", "/bookings/:id"): get_booking,
        ("PATCH", "/bookings/:id"): update_booking,
        ("POST", "/bookings/:id/review"): review,
        ("POST", "/bookings/:id/ready"): ready,
        ("POST", "/bookings/:id/quotation"): create_quote,
        ("GET", "/quotations/:id"): get_quote,
        ("GET", "/rate-catalog"): rate_catalog,
        ("POST", "/quotations/price-preview"): price_preview,
        ("PATCH", "/quotations/:id"): update_quote,
        ("POST", "/quotations/:id/submit"): submit_quote,
        ("POST", "/quotations/:id/approve"): approve_quote,
        ("POST", "/quotations/:id/return"): return_quote,
        ("POST", "/quotations/:id/reject"): reject_quote,
        ("POST", "/quotations/:id/send"): send_quote,
        ("POST", "/quotations/:id/accept"): accept_quote,
        ("POST", "/bookings/:id/payment-request"): pay_request,
        ("POST", "/payments/:id/link"): pay_link,
        ("POST", "/payments/:id/evidence"): pay_evidence,
        ("POST", "/payments/:id/verify"): pay_verify,
        ("POST", "/bookings/:id/confirm"): confirm,
        ("GET", "/bookings/:id/audit"): audit,
    }


def _ops_routes():
    def reserve(actor, body, p):
        return {"id": ops.reserve_resource(_conn, actor, int(p["id"]), body["resource_type"],
                                           body["resource_ref"], body.get("confirmed", False))}

    def job_transition(actor, body, p):
        return {"status": ops.transition_job(_conn, actor, int(p["id"]), body["to_status"],
                                            evidence=body.get("evidence"), reason=body.get("reason"))}

    def change_order(actor, body, p):
        return {"id": ops.create_change_order(_conn, actor, int(p["id"]), body["reason"],
                                             body["amount"], body.get("tax", 0))}

    def co_approve(actor, body, p):
        ops.approve_change_order(_conn, actor, int(p["id"])); return {"ok": True}

    def expense(actor, body, p):
        return {"id": ops.add_expense(_conn, actor, int(p["id"]), body["category"], body["amount"],
                                     body.get("supplier"))}

    def final_invoice(actor, body, p):
        return {"id": ops.generate_final_invoice(_conn, actor, int(p["id"]), body.get("due_date"))}

    def allocate(actor, body, p):
        return ops.allocate_payment(_conn, actor, int(p["id"]), body["amount"], body["ref"])

    def profitability(actor, body, p):
        core.require(actor, "job.read"); return ops.job_profitability(_conn, int(p["id"]), actor)

    def safety(actor, body, p):
        return {"id": admin.safety_record(_conn, actor, int(p["id"]), body["result"], notes=body.get("notes"))}

    def inv_move(actor, body, p):
        return {"qty": admin.inv_move(_conn, actor, int(p["id"]), body["kind"], body["qty"], body.get("ref"))}

    def reports(actor, body, p):
        core.require(actor, "booking.read")               # tenant-scoped aggregates (no cross-tenant leak)
        return {"quotation_conversion": ops.report_quotation_conversion(_conn, actor),
                "receivables": ops.report_receivables(_conn, actor),
                "confirmed_jobs": ops.report_confirmed_jobs(_conn, actor),
                "awaiting_payment": ops.report_accepted_awaiting_payment(_conn, actor)}

    return {
        ("POST", "/bookings/:id/reserve"): reserve,
        ("POST", "/jobs/:id/transition"): job_transition,
        ("POST", "/jobs/:id/change-order"): change_order,
        ("POST", "/change-orders/:id/approve"): co_approve,
        ("POST", "/jobs/:id/expense"): expense,
        ("POST", "/jobs/:id/invoice"): final_invoice,
        ("POST", "/invoices/:id/allocate"): allocate,
        ("GET", "/jobs/:id/profitability"): profitability,
        ("POST", "/jobs/:id/safety"): safety,
        ("POST", "/inventory/:id/move"): inv_move,
        ("GET", "/reports"): reports,
    }


def _phase2_routes():
    import base64

    def pdf_gen(actor, body, p):
        r = pdfgen.generate_quotation_pdf(_conn, actor, int(p["id"]), _store)
        return {"ref": r["ref"], "size": r["size"], "doc_id": r["doc_id"]}

    def pdf_get(actor, body, p):
        data = pdfgen.get_quotation_pdf(_conn, actor, int(p["id"]), _store)
        return {"content_type": "application/pdf", "pdf_base64": base64.b64encode(data).decode()}

    def calendar(actor, body, p):
        return ops.calendar(_conn, actor, body.get("start"), body.get("end"))

    def inv_lines(actor, body, p):
        core.require(actor, "invoice.create")
        tenant.guard(actor, _conn.execute("SELECT * FROM invoices WHERE id=?", (int(p["id"]),)).fetchone())
        return {"lines": ops.invoice_lines(_conn, int(p["id"]))}

    return {
        ("POST", "/quotations/:id/pdf"): pdf_gen,
        ("GET", "/quotations/:id/pdf"): pdf_get,
        ("GET", "/calendar"): calendar,
        ("GET", "/invoices/:id/lines"): inv_lines,
    }


def _rows(rowlist):
    return [dict(r) for r in rowlist]


def _row(r):
    return dict(r) if r else None


def _tid():
    t = admin_platform.get_tenant(_conn, "RGO")
    return t["id"] if t else 1


def _admin_routes():
    """Enterprise Administration console API (Platform 1). Read + key-mutation endpoints
    backing the admin menu (Organization / People & Access / Calendars / Security /
    Configuration / Governance). Permission-gated; org-scoped where relevant."""
    R = core.require

    # ---- Organization -----------------------------------------------------
    def org_tree(a, b, p):       R(a, "org.view");   return {"tree": org.tree(_conn, _tid())}
    def org_units(a, b, p):      R(a, "org.view");   return {"units": _rows(org.list_units(_conn, _tid(), kind=b.get("kind"), status=b.get("status"), q=b.get("q")))}
    def org_unit_create(a, b, p):R(a, "org.manage"); return {"id": org.create_unit(_conn, a, _tid(), b["kind"], b["code"], b["name"], parent_id=b.get("parent_id"), description=b.get("description"), effective_from=b.get("effective_from"), effective_to=b.get("effective_to"))}
    def org_reparent(a, b, p):   R(a, "org.manage"); org.reparent(_conn, a, int(p["id"]), b.get("parent_id")); return {"ok": True}
    def org_status(a, b, p):     R(a, "org.manage"); org.set_status(_conn, a, int(p["id"]), b["status"]); return {"ok": True}
    def cost_centers(a, b, p):   R(a, "org.view");   return {"cost_centers": _rows(org.list_cost_centers(_conn, _tid(), status=b.get("status")))}
    def cc_create(a, b, p):      R(a, "org.manage"); return {"id": org.create_cost_center(_conn, a, _tid(), b["code"], b["name"], branch_id=b.get("branch_id"), department_id=b.get("department_id"), budget_ref=b.get("budget_ref"), external_code=b.get("external_code"))}
    def profile_get(a, b, p):    R(a, "org.view");   return {"profile": _row(org.company_profile(_conn, _tid()))}
    def profile_set(a, b, p):    R(a, "org.manage"); org.upsert_company_profile(_conn, a, _tid(), **{k: v for k, v in b.items()}); return {"ok": True}

    # ---- People & Access --------------------------------------------------
    def users(a, b, p):          R(a, "user_admin.view");   return {"users": _rows(admin_platform.list_users(_conn, actor=a))}
    def user_create(a, b, p):    R(a, "user_admin.manage"); return {"id": admin_platform.create_user(_conn, a, b["email"], b["password"], b["role"], b.get("name"))}
    def user_status(a, b, p):    R(a, "user_admin.manage"); admin_platform.set_status(_conn, a, int(p["id"]), b["status"]); return {"ok": True}
    def user_reset(a, b, p):     R(a, "user_admin.manage"); admin_platform.reset_password(_conn, a, int(p["id"]), b["password"]); return {"ok": True}
    def roles(a, b, p):          R(a, "role_admin.view");   return {"roles": _rows(admin_platform.list_roles(_conn, "RGO"))}
    def role_create(a, b, p):    R(a, "role_admin.manage"); return {"id": admin_platform.create_role(_conn, "RGO", b["code"], b["name"], layer=b.get("layer", 4), grants=set(b.get("grants", [])), actor=a)}
    def user_assign_role(a, b, p):  # guardrails: self-elevation / platform-role restriction
        R(a, "user_admin.assign_roles")
        role = admin_platform.role_by_code(_conn, "RGO", b["role"])
        if not role:
            raise core.ConflictError("unknown role")
        admin_platform.assign_role(_conn, int(p["id"]), role["id"], actor=a,
                                   allow_sod_exception=b.get("allow_sod_exception", False),
                                   reason=b.get("reason")); return {"ok": True}
    def permissions(a, b, p):    R(a, "role_admin.view");   return {"permissions": _rows(_conn.execute("SELECT code,module,action,description FROM admin_permissions ORDER BY module,action").fetchall())}
    def roles_matrix(a, b, p):
        """One-shot aggregation powering the Roles & Permissions matrix UI: each role with its
        effective grants, assigned-user count, protected flag, layer, and its own SoD conflicts."""
        R(a, "role_admin.view")
        out = []
        for r in _rows(admin_platform.list_roles(_conn, "RGO")):
            role = admin_platform.role_by_code(_conn, "RGO", r["code"])
            grants = sorted(admin_platform.effective_role_grants(_conn, role["id"])) if role else []
            out.append({"code": r["code"], "name": r["name"], "layer": r["layer"],
                        "protected": bool(r.get("system_locked")),
                        "assigned_users": admin_platform.role_assigned_user_count(_conn, role["id"]) if role else 0,
                        "grants": grants, "sod_conflicts": admin_platform.sod_conflicts(set(grants))})
        return {"roles": out}
    def role_clone(a, b, p):     R(a, "role_admin.manage"); return {"id": admin_platform.clone_role(_conn, "RGO", p["code"], b["new_code"], b["name"], actor=a)}
    def reparent_preview(a, b, p): R(a, "org.view");         return org.reparent_preview(_conn, int(p["id"]), b.get("new_parent_id"))
    def config_history(a, b, p):
        R(a, "admin.configuration.history.view")
        key = b.get("key")
        sql = "SELECT ts,actor,new_value,correlation_id FROM audit_logs WHERE action='CONFIG_SET'"
        args = []
        if key:
            sql += " AND new_value LIKE ?"; args.append('%"key": "' + key + '"%')
        return {"history": _rows(_conn.execute(sql + " ORDER BY id DESC LIMIT 100", tuple(args)).fetchall())}
    def user_audit_trail(a, b, p):  R(a, "user_admin.view");   return {"audit": _rows(admin_platform.user_audit(_conn, int(p["id"]), limit=int(b.get("limit", 100))))}
    def assignments(a, b, p):    R(a, "user_admin.view");   return {"assignments": _rows(org.user_assignments(_conn, int(p["id"])))}
    def assign(a, b, p):         R(a, "user_admin.manage"); return {"id": org.assign_user(_conn, a, _tid(), int(p["id"]), b["scope_kind"], b["scope_id"], b.get("assignment_type", "PRIMARY"), reason=b.get("reason"))}
    def sessions(a, b, p):       R(a, "security.view");     return {"sessions": _rows(admin_platform.list_sessions(_conn))}
    def session_revoke(a, b, p):
        R(a, "security.manage")
        admin_platform.revoke_session(_conn, b.get("session_ref") or b.get("token"), actor=a)
        return {"ok": True}
    def login_history(a, b, p):  R(a, "security.view");     return {"history": _rows(admin_platform.list_login_history(_conn, limit=b.get("limit", 100)))}
    def mfa_status(a, b, p):     R(a, "user_admin.view");   return {"enrolled": admin_platform.mfa_enrolled(_conn, int(p["id"]))}
    def effective_access(a, b, p):
        R(a, "user_admin.view")
        uid = int(p["id"])
        roles = _rows(admin_platform.user_roles(_conn, uid))
        grants = []
        for r in roles:
            role = admin_platform.role_by_code(_conn, "RGO", r["code"])
            if role:
                for g in sorted(admin_platform.effective_role_grants(_conn, role["id"])):
                    grants.append({"permission": g, "module": g.split(".")[0], "source_role": r["code"],
                                   "layer": r["layer"], "source": "wildcard" if g.endswith("*") else "explicit",
                                   "decision": "allow"})
        if b.get("module"):                               # filters (Item 4)
            grants = [g for g in grants if g["module"] == b["module"]]
        if b.get("source_role"):
            grants = [g for g in grants if g["source_role"] == b["source_role"]]
        eff = sorted(admin_platform.effective_permissions(_conn, uid))
        u = admin_platform.get_user(_conn, uid)
        urow = _conn.execute("SELECT tenant_id FROM users WHERE id=?", (uid,)).fetchone()
        t = admin_platform.get_tenant(_conn, "RGO")
        import datetime
        return {"user_id": uid, "roles": roles, "grants": grants, "effective_permissions": eff,
                "user_status": (u["status"] if u else None),
                "tenant": (urow["tenant_id"] if urow else None),
                "tenant_status": (t["status"] if t else None), "cache_state": "live",
                "sod_conflicts": admin_platform.sod_conflicts(set(eff)),
                "recalculated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")}

    def access_check(a, b, p):
        R(a, "user_admin.view")                           # decision matches route enforcement
        perm = b["permission"]
        allowed = admin_platform.has_permission(_conn, int(p["id"]), perm)
        return {"user_id": int(p["id"]), "permission": perm, "decision": "allow" if allowed else "deny",
                "reason": "granted by role" if allowed else "deny-by-default (no matching grant)"}

    def role_compare(a, b, p):     R(a, "role_admin.view"); return admin_platform.compare_roles(_conn, "RGO", b["a"], b["b"])
    def role_dependency(a, b, p):  R(a, "role_admin.view"); return admin_platform.role_dependency(_conn, "RGO", p["code"])
    def wcal_conflicts(a, b, p):   R(a, "org.view");        return org.working_calendar_conflicts(_conn, int(p["id"]))
    def cfg_preview(a, b, p):
        R(a, "admin.configuration.simulate")              # non-mutating override preview
        return org.effective_config_preview(_conn, b["key"], b["scope"], b.get("scope_ref", ""), b["value"],
                                            tenant=b.get("tenant"), business_unit=b.get("business_unit"),
                                            branch=b.get("branch"), department=b.get("department"),
                                            team=b.get("team"), user=b.get("user"))

    # ---- Calendars --------------------------------------------------------
    def hol_cals(a, b, p):       R(a, "org.view");   return {"calendars": _rows(_conn.execute("SELECT * FROM holiday_calendars WHERE tenant_id=?", (_tid(),)).fetchall())}
    def hol_cal_create(a, b, p): R(a, "org.manage"); return {"id": org.create_holiday_calendar(_conn, a, _tid(), b["code"], b["name"], scope=b.get("scope", "company"), parent_id=b.get("parent_id"))}
    def hol_days(a, b, p):       R(a, "org.view");   return {"holidays": _rows(org.effective_holidays(_conn, int(p["id"])))}
    def work_cals(a, b, p):      R(a, "org.view");   return {"calendars": _rows(_conn.execute("SELECT * FROM working_calendars WHERE tenant_id=?", (_tid(),)).fetchall())}
    def work_cal_create(a, b, p):R(a, "org.manage"); return {"id": org.create_working_calendar(_conn, a, _tid(), b["code"], b["name"], workdays=b.get("workdays", "Mon,Tue,Wed,Thu,Fri"), shift_start=b.get("shift_start", "08:00"), shift_end=b.get("shift_end", "17:00"), parent_id=b.get("parent_id"))}

    # ---- Security ---------------------------------------------------------
    def sec_policies(a, b, p):
        R(a, "security.view")
        return {"password_policy": admin_platform.password_policy(_conn),
                "mfa_policy": admin_platform.mfa_policy(_conn),
                "authorization_mode": admin_platform.resolve_config(_conn, "iam.rbac_source", tenant="")[0] or "hybrid",
                "lockout": {"threshold": admin_platform.resolve_config(_conn, "auth.lockout_threshold", tenant="")[0],
                            "window_min": admin_platform.resolve_config(_conn, "auth.lockout_window_min", tenant="")[0]}}
    def sec_policy_set(a, b, p):
        R(a, "security.manage")
        for k, v in b.items():
            admin_platform.set_config(_conn, "platform", "", k, v, actor=a)
        return {"ok": True}
    def sec_events(a, b, p):
        R(a, "security.view")
        return {"events": _rows(_conn.execute(
            "SELECT * FROM login_history WHERE success=0 ORDER BY id DESC LIMIT ?", (b.get("limit", 100),)).fetchall())}

    # ---- Configuration ----------------------------------------------------
    def cfg_effective(a, b, p):
        R(a, "admin.configuration.view")
        return org.resolve_org_config(_conn, b["key"], tenant=b.get("tenant"), business_unit=b.get("business_unit"),
                                      branch=b.get("branch"), department=b.get("department"), team=b.get("team"), user=b.get("user"))
    def cfg_list(a, b, p):       R(a, "admin.configuration.view");   return {"config": _rows(_conn.execute("SELECT scope,scope_ref,key,value,effective_to,updated_at FROM platform_config ORDER BY scope,key").fetchall())}
    def cfg_definitions(a, b, p): R(a, "admin.configuration.view"); import config_registry; return {"definitions": _rows(config_registry.list_definitions(_conn))}
    def policy_simulate(a, b, p):
        R(a, "admin.configuration.simulate"); import policy   # non-mutating policy decision preview
        ctx = {"tenant": b.get("tenant"), "business_unit": b.get("business_unit"), "branch": b.get("branch")}
        kind = b.get("policy")
        if kind == "tax":         res = policy.evaluate_tax(_conn, float(b.get("taxable", 0)), ctx)
        elif kind == "downpayment": res = policy.evaluate_downpayment(_conn, float(b.get("total", 0)), ctx, requested_rate=b.get("rate"))
        elif kind == "approval":  res = policy.evaluate_approval(_conn, float(b.get("total", 0)), float(b.get("discount_pct", 0)), ctx)
        else: raise core.ValidationError("policy must be tax | downpayment | approval")
        core.audit(_conn, a, "POLICY_SIMULATED", "config", 0, new={"policy": kind, "ctx": ctx}); _conn.commit()
        return res
    def cfg_set(a, b, p):        R(a, "admin.configuration.value.manage"); admin_platform.set_config(_conn, b["scope"], b.get("scope_ref", ""), b["key"], b["value"], actor=a, effective_to=b.get("effective_to")); return {"ok": True}

    # ---- Governance -------------------------------------------------------
    def audit_trail(a, b, p):
        R(a, "audit.view")                                # server-side filters (Item 7)
        where, args = ["1=1"], []
        for col in ("correlation_id", "action", "entity", "role"):
            if b.get(col):
                where.append(col + "=?"); args.append(b[col])
        if b.get("actor") is not None:
            where.append("actor=?"); args.append(b["actor"])
        if b.get("entity_id") is not None:
            where.append("entity_id=?"); args.append(b["entity_id"])
        if b.get("start"):
            where.append("ts>=?"); args.append(b["start"])
        if b.get("end"):
            where.append("ts<=?"); args.append(b["end"])
        args.append(b.get("limit", 100))
        return {"audit": _rows(_conn.execute(
            "SELECT ts,actor,role,action,entity,entity_id,reason,correlation_id FROM audit_logs"
            " WHERE " + " AND ".join(where) + " ORDER BY id DESC LIMIT ?", tuple(args)).fetchall())}
    def backfill_status(a, b, p):
        R(a, "audit.view"); import backfill
        return backfill.status(_conn)

    def backfill_analyze(a, b, p):
        R(a, "audit.view"); import backfill
        return backfill.analyze(_conn)

    def backfill_dry_run(a, b, p):
        R(a, "audit.view"); import backfill
        return backfill.dry_run(_conn)

    def backfill_execute(a, b, p):
        R(a, "tenant.manage"); import backfill
        return backfill.execute(_conn, a)

    def backfill_verify(a, b, p):
        R(a, "audit.view"); import backfill
        return backfill.verify(_conn, financial_before=b.get("financial_before"))

    def backfill_remediation(a, b, p):
        R(a, "audit.view"); import backfill
        return {"remediation": _rows(_conn.execute(
            "SELECT * FROM org_backfill_remediation ORDER BY status, table_name").fetchall())}

    def remediation_resolve(a, b, p):
        R(a, "tenant.manage"); import backfill
        backfill.resolve_remediation(_conn, a, int(p["id"])); return {"ok": True}

    def cross_access(a, b, p):
        # Governed, EXPIRING platform cross-tenant access (Item 5): explicit permission +
        # target + mandatory reason + short TTL + HIGH-severity audit + correlation id.
        g = tenant.activate_cross_access(_conn, a, b.get("target_tenant"), b.get("reason"), b.get("ttl_seconds"))
        g["granted"] = True
        return g

    def cross_access_terminate(a, b, p):
        R(a, tenant.CROSS_ACCESS_PERMISSION)
        tenant.terminate_cross_access(_conn, a, int(p["id"])); return {"terminated": True}

    def cross_access_list(a, b, p):
        R(a, "audit.view")
        return {"grants": _rows(_conn.execute(
            "SELECT id,user_id,target_tenant,reason,activated_at,expires_at,terminated_at,status"
            " FROM cross_access_grants ORDER BY id DESC LIMIT 100").fetchall())}
    def data_integrity(a, b, p):
        R(a, "audit.view")                                # per-check statuses (Item 6/8)
        import datetime
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
        cid = core.correlation_id()

        def chk(code, sql, args=(), warn=False):
            try:
                n = _conn.execute(sql, args).fetchone()["c"]
                status = "PASS" if n == 0 else ("WARNING" if warn else "FAIL")
                return {"check": code, "executed_at": now_iso, "findings": n,
                        "severity": "low" if warn else "high", "status": status,
                        "recommended_action": "none" if n == 0 else "review",
                        "correlation_id": cid}
            except Exception as e:
                return {"check": code, "executed_at": now_iso, "findings": None,
                        "severity": "unknown", "status": "NOT_RUN", "detail": str(e)[:60],
                        "correlation_id": cid}
        checks = [
            chk("orphan_user_assignments",
                "SELECT COUNT(*) c FROM user_organization_assignments ua LEFT JOIN users u ON u.id=ua.user_id WHERE u.id IS NULL"),
            chk("orphan_org_units",
                "SELECT COUNT(*) c FROM org_units o WHERE o.parent_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM org_units p WHERE p.id=o.parent_id)"),
            chk("tenantless_operational_records",
                "SELECT (SELECT COUNT(*) FROM customers WHERE tenant_id IS NULL)+(SELECT COUNT(*) FROM bookings WHERE tenant_id IS NULL)+(SELECT COUNT(*) FROM jobs WHERE tenant_id IS NULL) c", warn=True),
            chk("stale_active_cross_grants",
                "SELECT COUNT(*) c FROM cross_access_grants WHERE status='ACTIVE' AND terminated_at IS NULL AND expires_at < ?", (now_iso,)),
            chk("unresolved_remediation",
                "SELECT COUNT(*) c FROM org_backfill_remediation WHERE status='OPEN'", warn=True),
            chk("duplicate_user_emails",
                "SELECT COUNT(*) c FROM (SELECT email FROM users GROUP BY email HAVING COUNT(*)>1) x"),
            chk("role_assignments_to_missing_roles",
                "SELECT COUNT(*) c FROM admin_user_roles ur LEFT JOIN admin_roles r ON r.id=ur.role_id WHERE r.id IS NULL"),
            chk("documents_without_owner",
                "SELECT COUNT(*) c FROM documents WHERE entity_id IS NULL"),
            chk("cross_tenant_parent_child_units",
                "SELECT COUNT(*) c FROM org_units c JOIN org_units p ON p.id=c.parent_id WHERE c.tenant_id<>p.tenant_id"),
            chk("users_with_no_tenant",
                "SELECT COUNT(*) c FROM users WHERE tenant_id IS NULL AND role NOT IN ('admin','super_admin','owner')", warn=True),
            chk("active_sessions_for_inactive_users",
                "SELECT COUNT(*) c FROM sessions s JOIN users u ON u.id=s.user_id WHERE u.status<>'ACTIVE'"),
            chk("role_assignments_to_missing_users",
                "SELECT COUNT(*) c FROM admin_user_roles ur LEFT JOIN users u ON u.id=ur.user_id WHERE u.id IS NULL"),
            chk("config_referencing_inactive_units",
                "SELECT COUNT(*) c FROM platform_config pc WHERE pc.scope IN ('branch','department','team','business_unit')"
                " AND NOT EXISTS (SELECT 1 FROM org_units o WHERE CAST(o.id AS TEXT)=pc.scope_ref AND o.status='ACTIVE')", warn=True),
        ]
        fail = [c for c in checks if c["status"] == "FAIL"]
        not_run = [c for c in checks if c["status"] == "NOT_RUN"]
        # not healthy if any required check FAILed or did NOT_RUN (directive)
        return {"checks": checks, "ok": (not fail and not not_run), "executed_at": now_iso,
                "summary": {"total": len(checks), "fail": len(fail),
                            "warning": len([c for c in checks if c["status"] == "WARNING"]),
                            "not_run": len(not_run)}}

    return {
        ("GET", "/admin/org/tree"): org_tree,
        ("POST", "/admin/org/units/search"): org_units,
        ("POST", "/admin/org/units"): org_unit_create,
        ("POST", "/admin/org/units/:id/reparent"): org_reparent,
        ("POST", "/admin/org/units/:id/status"): org_status,
        ("GET", "/admin/org/cost-centers"): cost_centers,
        ("POST", "/admin/org/cost-centers"): cc_create,
        ("GET", "/admin/org/company-profile"): profile_get,
        ("POST", "/admin/org/company-profile"): profile_set,
        ("GET", "/admin/users"): users,
        ("POST", "/admin/users"): user_create,
        ("POST", "/admin/users/:id/status"): user_status,
        ("POST", "/admin/users/:id/reset-password"): user_reset,
        ("GET", "/admin/roles"): roles,
        ("POST", "/admin/roles"): role_create,
        ("GET", "/admin/permissions"): permissions,
        ("GET", "/admin/roles/matrix"): roles_matrix,
        ("POST", "/admin/roles/:code/clone"): role_clone,
        ("POST", "/admin/roles/compare"): role_compare,
        ("GET", "/admin/roles/:code/dependency"): role_dependency,
        ("POST", "/admin/users/:id/access-check"): access_check,
        ("GET", "/admin/working-calendars/:id/conflicts"): wcal_conflicts,
        ("POST", "/admin/config/preview"): cfg_preview,
        ("POST", "/admin/org/units/:id/reparent-preview"): reparent_preview,
        ("GET", "/admin/config/history"): config_history,
        ("GET", "/admin/users/:id/assignments"): assignments,
        ("POST", "/admin/users/:id/assignments"): assign,
        ("GET", "/admin/users/:id/audit"): user_audit_trail,
        ("GET", "/admin/sessions"): sessions,
        ("POST", "/admin/sessions/revoke"): session_revoke,
        ("GET", "/admin/login-history"): login_history,
        ("GET", "/admin/users/:id/mfa"): mfa_status,
        ("GET", "/admin/users/:id/effective-access"): effective_access,
        ("POST", "/admin/users/:id/roles"): user_assign_role,
        ("POST", "/admin/governance/backfill-remediation/:id/resolve"): remediation_resolve,
        ("POST", "/admin/security/cross-access"): cross_access,
        ("POST", "/admin/security/cross-access/:id/terminate"): cross_access_terminate,
        ("GET", "/admin/security/cross-access"): cross_access_list,
        ("GET", "/admin/holiday-calendars"): hol_cals,
        ("POST", "/admin/holiday-calendars"): hol_cal_create,
        ("GET", "/admin/holiday-calendars/:id/holidays"): hol_days,
        ("GET", "/admin/working-calendars"): work_cals,
        ("POST", "/admin/working-calendars"): work_cal_create,
        ("GET", "/admin/security/policies"): sec_policies,
        ("POST", "/admin/security/policies"): sec_policy_set,
        ("GET", "/admin/security/events"): sec_events,
        ("POST", "/admin/config/effective"): cfg_effective,
        ("GET", "/admin/config"): cfg_list,
        ("GET", "/admin/config/definitions"): cfg_definitions,
        ("POST", "/admin/config/simulate"): policy_simulate,
        ("POST", "/admin/config"): cfg_set,
        ("GET", "/admin/audit"): audit_trail,
        ("GET", "/admin/governance/backfill-status"): backfill_status,
        ("GET", "/admin/governance/backfill-analyze"): backfill_analyze,
        ("POST", "/admin/governance/backfill-dry-run"): backfill_dry_run,
        ("POST", "/admin/governance/backfill-verify"): backfill_verify,
        ("POST", "/admin/governance/backfill-execute"): backfill_execute,
        ("GET", "/admin/governance/backfill-remediation"): backfill_remediation,
        ("GET", "/admin/governance/data-integrity"): data_integrity,
    }


def _phase3_routes():
    """Phase 3 — CRM Administration + shared Master Data Center. Permission-gated, tenant-scoped,
    audited; policy simulation/detection are non-mutating where documented."""
    R = core.require
    import masterdata
    import crm_admin as crm

    # ---- Master Data Center (generic governed lookups) --------------------
    def md_domains(a, b, p):     R(a, "master_data.view");   return {"domains": masterdata.domain_catalog(_conn, a)}
    def md_search(a, b, p):      R(a, "master_data.view");   return {"values": masterdata.list_values(_conn, a, b["domain"], include_inactive=b.get("include_inactive", True), q=b.get("q"))}
    def md_create(a, b, p):
        return {"id": masterdata.create_value(_conn, a, b["domain"], b["code"], b["name"],
                description=b.get("description"), parent_id=b.get("parent_id"), sort_order=b.get("sort_order", 0),
                status=b.get("status", "ACTIVE"), effective_from=b.get("effective_from"),
                effective_to=b.get("effective_to"), system_protected=b.get("system_protected", False),
                metadata=b.get("metadata"))}
    def md_update(a, b, p):      return {"ok": masterdata.update_value(_conn, a, int(p["id"]), **{k: v for k, v in b.items()})}
    def md_status(a, b, p):      return {"ok": masterdata.set_status(_conn, a, int(p["id"]), b["status"], reason=b.get("reason"))}
    def md_deps(a, b, p):        R(a, "master_data.view");   return masterdata.dependencies(_conn, a, int(p["id"]))
    def md_replace(a, b, p):     return masterdata.replace(_conn, a, int(p["id"]), int(b["replacement_id"]), reason=b.get("reason"))
    def md_import(a, b, p):      return masterdata.import_values(_conn, a, b["domain"], b.get("rows", []), dry_run=b.get("dry_run", True))
    def md_export(a, b, p):      return {"domain": b["domain"], "rows": masterdata.export_values(_conn, a, b["domain"])}

    # ---- CRM classifications / pricing (granular crm.admin.* perms) --------
    def crm_class_search(a, b, p): R(a, "crm.admin.classification.view");  return {"values": masterdata.list_values(_conn, a, b["domain"], include_inactive=b.get("include_inactive", True), q=b.get("q"))}
    def crm_class_create(a, b, p): R(a, "crm.admin.classification.manage"); return {"id": masterdata.create_value(_conn, a, b["domain"], b["code"], b["name"], description=b.get("description"), sort_order=b.get("sort_order", 0))}
    def crm_class_status(a, b, p): R(a, "crm.admin.classification.manage"); return {"ok": masterdata.set_status(_conn, a, int(p["id"]), b["status"], reason=b.get("reason"))}
    def crm_pricing_search(a, b, p): R(a, "crm.admin.pricing.view");  return {"values": masterdata.list_values(_conn, a, "commercial.pricing_policy")}
    def crm_pricing_create(a, b, p): R(a, "crm.admin.pricing.manage"); return {"id": masterdata.create_value(_conn, a, "commercial.pricing_policy", b["code"], b["name"], description=b.get("description"))}
    def rate_cards_list(a, b, p):
        import rates
        return {"rate_cards": rates.list_rate_cards(_conn, a, include_history=bool(b.get("include_history")))}
    def rate_card_create(a, b, p):
        import rates
        return {"id": rates.create_rate_card(
            _conn, a, b["equipment_code"], b.get("equipment_name"), b["standard_rate"],
            service_type=b.get("service_type"), billing_unit=b.get("billing_unit", "day"),
            min_rate=b.get("min_rate"), internal_cost=b.get("internal_cost"),
            currency=b.get("currency", "PHP"), branch=b.get("branch"), region=b.get("region"),
            customer_id=b.get("customer_id"), effective_from=b.get("effective_from"),
            effective_to=b.get("effective_to"))}
    def rate_card_update(a, b, p):
        import rates
        return {"id": rates.update_rate_card(_conn, a, int(p["id"]), **{k: v for k, v in b.items()})}
    def rate_card_archive(a, b, p):
        import rates
        rates.archive_rate_card(_conn, a, int(p["id"])); return {"ok": True}

    # ---- Customer numbering ----------------------------------------------
    def crm_num_preview(a, b, p):  R(a, "crm.admin.numbering.manage"); return crm.preview_number(_conn, a, branch=b.get("branch"))
    def crm_num_config(a, b, p):
        R(a, "crm.admin.numbering.manage")
        for k in ("prefix", "suffix", "padding", "include_year", "include_branch", "reset", "enabled"):
            if k in b:
                admin_platform.set_config(_conn, "platform", "", "crm.numbering." + k, str(b[k]), actor=a)
        return crm.preview_number(_conn, a, branch=b.get("branch"))

    # ---- Duplicate detection + merge -------------------------------------
    def crm_dup_rules(a, b, p):    return {"rules": crm.list_duplicate_rules(_conn, a)}
    def crm_dup_rule_add(a, b, p): return {"id": crm.create_duplicate_rule(_conn, a, b["name"], b["dimension"], b.get("match_type", "exact"), b.get("weight", 1.0))}
    def crm_detect(a, b, p):       return crm.detect_duplicates(_conn, a, int(p["id"]))
    def crm_review(a, b, p):       return {"ok": crm.review_candidate(_conn, a, int(p["id"]), b["status"], reason=b.get("reason"))}
    def crm_merge_preview(a, b, p): return crm.merge_preview(_conn, a, int(b["survivor_id"]), int(b["merged_id"]))
    def crm_merge(a, b, p):        return crm.merge_customers(_conn, a, int(b["survivor_id"]), int(b["merged_id"]), reason=b.get("reason"))

    # ---- Credit policy ----------------------------------------------------
    def crm_credit_list(a, b, p):  return {"policies": crm.list_credit_policies(_conn, a)}
    def crm_credit_add(a, b, p):
        return {"id": crm.create_credit_policy(_conn, a, b["code"], b.get("name"), credit_limit=b.get("credit_limit"),
                payment_terms=b.get("payment_terms"), deposit_required_pct=b.get("deposit_required_pct"),
                credit_status=b.get("credit_status", "GOOD"), overdue_restriction=b.get("overdue_restriction", False),
                booking_restriction=b.get("booking_restriction", False), service_suspension=b.get("service_suspension", False),
                effective_from=b.get("effective_from"), effective_to=b.get("effective_to"))}
    def crm_credit_eval(a, b, p):  R(a, "crm.admin.credit_policy.view"); return crm.evaluate_credit(_conn, a, int(p["id"]), b.get("action", "quotation"), amount=b.get("amount", 0), policy_code=b.get("policy_code"))

    # ---- CRM custom fields ------------------------------------------------
    def crm_cf_search(a, b, p):    return {"fields": crm.list_custom_fields(_conn, a, entity=b.get("entity"), include_inactive=b.get("include_inactive", True))}
    def crm_cf_create(a, b, p):
        return {"id": crm.create_custom_field(_conn, a, b["entity"], b["code"], b["label"], b["data_type"],
                required=b.get("required", False), default_value=b.get("default_value"), validation=b.get("validation"),
                selection_source=b.get("selection_source"), visibility=b.get("visibility", "visible"),
                editability=b.get("editability", "editable"), sensitivity=b.get("sensitivity", "normal"),
                searchable=b.get("searchable", False), reportable=b.get("reportable", False),
                exportable=b.get("exportable", True), effective_from=b.get("effective_from"), effective_to=b.get("effective_to"))}
    def crm_cf_status(a, b, p):    return {"ok": crm.set_custom_field_status(_conn, a, int(p["id"]), b["status"])}
    def crm_cf_setval(a, b, p):    return {"ok": crm.set_custom_value(_conn, a, b["entity"], int(b["entity_id"]), b["field_code"], b.get("value"))}
    def crm_cf_getval(a, b, p):    return {"values": crm.get_custom_values(_conn, a, b["entity"], int(b["entity_id"]))}

    return {
        ("GET", "/admin/master-data/domains"): md_domains,
        ("POST", "/admin/master-data/values/search"): md_search,
        ("POST", "/admin/master-data/values"): md_create,
        ("POST", "/admin/master-data/values/:id"): md_update,
        ("POST", "/admin/master-data/values/:id/status"): md_status,
        ("GET", "/admin/master-data/values/:id/dependencies"): md_deps,
        ("POST", "/admin/master-data/values/:id/replace"): md_replace,
        ("POST", "/admin/master-data/import"): md_import,
        ("POST", "/admin/master-data/export"): md_export,
        ("POST", "/admin/crm/classifications/search"): crm_class_search,
        ("POST", "/admin/crm/classifications"): crm_class_create,
        ("POST", "/admin/crm/classifications/:id/status"): crm_class_status,
        ("POST", "/admin/crm/pricing/search"): crm_pricing_search,
        ("POST", "/admin/crm/pricing"): crm_pricing_create,
        ("GET", "/admin/crm/rate-cards"): rate_cards_list,
        ("POST", "/admin/crm/rate-cards"): rate_card_create,
        ("POST", "/admin/crm/rate-cards/:id"): rate_card_update,
        ("POST", "/admin/crm/rate-cards/:id/archive"): rate_card_archive,
        ("POST", "/admin/crm/numbering/preview"): crm_num_preview,
        ("POST", "/admin/crm/numbering/config"): crm_num_config,
        ("GET", "/admin/crm/duplicate-rules"): crm_dup_rules,
        ("POST", "/admin/crm/duplicate-rules"): crm_dup_rule_add,
        ("POST", "/admin/crm/customers/:id/detect-duplicates"): crm_detect,
        ("POST", "/admin/crm/duplicate-candidates/:id/review"): crm_review,
        ("POST", "/admin/crm/merge/preview"): crm_merge_preview,
        ("POST", "/admin/crm/merge"): crm_merge,
        ("GET", "/admin/crm/credit-policies"): crm_credit_list,
        ("POST", "/admin/crm/credit-policies"): crm_credit_add,
        ("POST", "/admin/crm/customers/:id/evaluate-credit"): crm_credit_eval,
        ("POST", "/admin/crm/custom-fields/search"): crm_cf_search,
        ("POST", "/admin/crm/custom-fields"): crm_cf_create,
        ("POST", "/admin/crm/custom-fields/:id/status"): crm_cf_status,
        ("POST", "/admin/crm/custom-values"): crm_cf_setval,
        ("POST", "/admin/crm/custom-values/get"): crm_cf_getval,
    }


def _phase4_routes():
    """Phase 4 — Workflow Administration: definitions/versions/designer/validation/simulation/
    publication, instances, approval matrices, SLA, escalation, delegation. Permission-gated,
    tenant-scoped, audited; simulation is non-mutating."""
    import workflow as wf
    import wfgov

    # ---- Definitions & versions ------------------------------------------
    def wf_list(a, b, p):        return {"definitions": wf.list_definitions(_conn, a)}
    def wf_create(a, b, p):      return {"id": wf.create_definition(_conn, a, b["domain"], b["code"], b["name"], description=b.get("description"), org_scope=b.get("org_scope"), risk_level=b.get("risk_level", "medium"))}
    def wf_versions(a, b, p):    return {"versions": wf.list_versions(_conn, a, p["code"])}
    def wf_new_version(a, b, p): return {"id": wf.create_version(_conn, a, p["code"], change_reason=b.get("change_reason"))}
    def wf_ver_get(a, b, p):
        core.require(a, "workflow.definition.view")
        vid = int(p["id"])
        return {"steps": wf.steps(_conn, vid), "transitions": wf.transitions(_conn, vid)}
    def wf_add_step(a, b, p):    return {"id": wf.add_step(_conn, a, int(p["id"]), b["code"], b["step_type"], name=b.get("name"), description=b.get("description"), entry_criteria=b.get("entry_criteria"), assigned_role=b.get("assigned_role"), assigned_org_scope=b.get("assigned_org_scope"), sla_code=b.get("sla_code"), escalation_code=b.get("escalation_code"), notification_rule=b.get("notification_rule"), sort_order=b.get("sort_order", 0))}
    def wf_del_step(a, b, p):    return {"ok": wf.delete_step(_conn, a, int(p["id"]), b["code"])}
    def wf_add_trans(a, b, p):   return {"id": wf.add_transition(_conn, a, int(p["id"]), b["source_step"], b["target_step"], b["action"], required_permission=b.get("required_permission"), required_role=b.get("required_role"), condition=b.get("condition"), approval_required=b.get("approval_required", False), approval_matrix_code=b.get("approval_matrix_code"), reason_required=b.get("reason_required", False), audit_event=b.get("audit_event"), notification=b.get("notification"), sla_effect=b.get("sla_effect"))}
    def wf_validate(a, b, p):    return wf.validate_version(_conn, a, int(p["id"]))
    def wf_simulate(a, b, p):    return wf.simulate(_conn, a, int(p["id"]), b.get("ctx", {}))
    def wf_approve(a, b, p):     return {"ok": wf.approve_version(_conn, a, int(p["id"]), reason=b.get("reason"))}
    def wf_reject(a, b, p):      return {"ok": wf.reject_version(_conn, a, int(p["id"]), reason=b.get("reason"))}
    def wf_publish(a, b, p):     return wf.publish_version(_conn, a, int(p["id"]), b["change_reason"], effective_from=b.get("effective_from"))
    def wf_retire(a, b, p):      return {"ok": wf.retire_version(_conn, a, int(p["id"]), reason=b.get("reason"))}

    # ---- Instances -------------------------------------------------------
    def wf_start(a, b, p):       return {"id": wf.start_instance(_conn, a, b["code"], b["entity_type"], b.get("entity_id"), org_scope=b.get("org_scope"))}
    def wf_inst_list(a, b, p):   return {"instances": wf.list_instances(_conn, a, code=b.get("code"), status=b.get("status"))}
    def wf_inst_get(a, b, p):    return {"instance": wf.get_instance(_conn, a, int(p["id"])), "history": wf.instance_history(_conn, a, int(p["id"])), "escalations": wfgov.escalation_history(_conn, a, int(p["id"]))}
    def wf_advance(a, b, p):     return wf.advance_instance(_conn, a, int(p["id"]), b["action"], ctx=b.get("ctx", {}), reason=b.get("reason"))
    def wf_reassign(a, b, p):    return {"ok": wf.reassign_instance(_conn, a, int(p["id"]), b["user_id"], role=b.get("role"), reason=b.get("reason"))}
    def wf_cancel(a, b, p):      return {"ok": wf.cancel_instance(_conn, a, int(p["id"]), reason=b.get("reason"))}

    # ---- Approval matrices / SLA / escalation / delegation ---------------
    def wf_matrices(a, b, p):    return {"matrices": wfgov.list_matrices(_conn, a)}
    def wf_matrix_add(a, b, p):  return {"id": wfgov.create_matrix(_conn, a, b["code"], b["name"], domain=b.get("domain"), mode=b.get("mode", "single"), allow_self_approval=b.get("allow_self_approval", False))}
    def wf_matrix_rule(a, b, p): return {"id": wfgov.add_matrix_rule(_conn, a, p["code"], b["approver_type"], approver_ref=b.get("approver_ref"), dimension=b.get("dimension"), op=b.get("op", "gte"), value=b.get("value"), seq=b.get("seq", 0), level=b.get("level", 1))}
    def wf_sla_list(a, b, p):
        core.require(a, "workflow.definition.view")
        return {"sla": _rows(_conn.execute("SELECT * FROM sla_rules ORDER BY code").fetchall())}
    def wf_sla_add(a, b, p):     return {"id": wfgov.create_sla(_conn, a, b["code"], b["name"], b["duration_minutes"], sla_type=b.get("sla_type"), working_calendar_ref=b.get("working_calendar_ref"), holiday_calendar_ref=b.get("holiday_calendar_ref"), warning_pct=b.get("warning_pct", 80), escalation_code=b.get("escalation_code"), owner_role=b.get("owner_role"), severity=b.get("severity", "medium"))}
    def wf_sla_due(a, b, p):
        core.require(a, "workflow.definition.view")
        return wfgov.compute_due(_conn, a, b["code"], b.get("start"))
    def wf_esc_list(a, b, p):
        core.require(a, "workflow.definition.view")
        return {"escalations": _rows(_conn.execute("SELECT * FROM escalation_rules ORDER BY code").fetchall())}
    def wf_esc_add(a, b, p):     return {"id": wfgov.create_escalation(_conn, a, b["code"], b["name"], b["target_type"], target_ref=b.get("target_ref"), after_minutes=b.get("after_minutes", 0), severity=b.get("severity", "medium"))}
    def wf_deleg_list(a, b, p):  return {"delegations": wfgov.list_delegations(_conn, a)}
    def wf_deleg_add(a, b, p):   return {"id": wfgov.create_delegation(_conn, a, int(b["delegator"]), int(b["delegate"]), b.get("role"), b.get("domain"), b.get("start_at"), b["end_at"], reason=b.get("reason"))}
    def wf_deleg_revoke(a, b, p): return {"ok": wfgov.revoke_delegation(_conn, a, int(p["id"]), reason=b.get("reason"))}

    return {
        ("GET", "/admin/workflows"): wf_list,
        ("POST", "/admin/workflows"): wf_create,
        ("GET", "/admin/workflows/:code/versions"): wf_versions,
        ("POST", "/admin/workflows/:code/versions"): wf_new_version,
        ("GET", "/admin/workflow-versions/:id"): wf_ver_get,
        ("POST", "/admin/workflow-versions/:id/steps"): wf_add_step,
        ("POST", "/admin/workflow-versions/:id/steps/delete"): wf_del_step,
        ("POST", "/admin/workflow-versions/:id/transitions"): wf_add_trans,
        ("POST", "/admin/workflow-versions/:id/validate"): wf_validate,
        ("POST", "/admin/workflow-versions/:id/simulate"): wf_simulate,
        ("POST", "/admin/workflow-versions/:id/approve"): wf_approve,
        ("POST", "/admin/workflow-versions/:id/reject"): wf_reject,
        ("POST", "/admin/workflow-versions/:id/publish"): wf_publish,
        ("POST", "/admin/workflow-versions/:id/retire"): wf_retire,
        ("POST", "/admin/workflow-instances"): wf_start,
        ("GET", "/admin/workflow-instances"): wf_inst_list,
        ("GET", "/admin/workflow-instances/:id"): wf_inst_get,
        ("POST", "/admin/workflow-instances/:id/advance"): wf_advance,
        ("POST", "/admin/workflow-instances/:id/reassign"): wf_reassign,
        ("POST", "/admin/workflow-instances/:id/cancel"): wf_cancel,
        ("GET", "/admin/workflow/matrices"): wf_matrices,
        ("POST", "/admin/workflow/matrices"): wf_matrix_add,
        ("POST", "/admin/workflow/matrices/:code/rules"): wf_matrix_rule,
        ("GET", "/admin/workflow/sla"): wf_sla_list,
        ("POST", "/admin/workflow/sla"): wf_sla_add,
        ("POST", "/admin/workflow/sla/due"): wf_sla_due,
        ("GET", "/admin/workflow/escalations"): wf_esc_list,
        ("POST", "/admin/workflow/escalations"): wf_esc_add,
        ("GET", "/admin/workflow/delegations"): wf_deleg_list,
        ("POST", "/admin/workflow/delegations"): wf_deleg_add,
        ("POST", "/admin/workflow/delegations/:id/revoke"): wf_deleg_revoke,
    }


def _phase5_routes():
    """Phase 5 — Form & Custom-Field Administration: definitions/versions/designer/sections/fields/
    options/validation/simulation/publication, dependency analysis, and runtime rendering/submission/
    values/search/export/files. Permission-gated, tenant-scoped, audited; simulation non-mutating."""
    import forms

    def f_list(a, b, p):      return {"definitions": forms.list_definitions(_conn, a, entity_type=b.get("entity_type"))}
    def f_create(a, b, p):    return {"id": forms.create_definition(_conn, a, b["entity_type"], b["code"], b["name"], description=b.get("description"), org_scope=b.get("org_scope"))}
    def f_clone(a, b, p):     return {"id": forms.clone_definition(_conn, a, p["code"], b["new_code"], b["new_name"])}
    def f_versions(a, b, p):  return {"versions": forms.list_versions(_conn, a, p["code"])}
    def f_new_ver(a, b, p):   return {"id": forms.create_version(_conn, a, p["code"], change_reason=b.get("change_reason"))}
    def f_ver_get(a, b, p):
        core.require(a, "form.definition.view")
        return {"sections": forms.sections(_conn, int(p["id"])), "fields": forms.fields(_conn, int(p["id"]))}
    def f_add_section(a, b, p): return {"id": forms.add_section(_conn, a, int(p["id"]), b["code"], b.get("title"), sort_order=b.get("sort_order", 0), collapsible=b.get("collapsible", False), default_expanded=b.get("default_expanded", True), visibility=b.get("visibility"), role_restriction=b.get("role_restriction"))}
    def f_add_field(a, b, p): return {"id": forms.add_field(_conn, a, int(p["id"]), b["code"], b["label"], b["data_type"], section_code=b.get("section_code"), required=b.get("required", False), required_condition=b.get("required_condition"), default_value=b.get("default_value"), validation=b.get("validation"), visibility=b.get("visibility"), editability=b.get("editability"), sensitivity=b.get("sensitivity", "INTERNAL"), searchable=b.get("searchable", False), reportable=b.get("reportable", False), exportable=b.get("exportable", True), master_data_domain=b.get("master_data_domain"), role_restriction=b.get("role_restriction"), workflow_stage=b.get("workflow_stage"), display_order=b.get("display_order", 0), options=b.get("options"))}
    def f_del_field(a, b, p): return {"ok": forms.delete_field(_conn, a, int(p["id"]), b["code"])}
    def f_add_option(a, b, p): return {"id": forms.add_option(_conn, a, int(p["id"]), b["code"], label=b.get("label"), sort_order=b.get("sort_order", 0))}
    def f_deact_option(a, b, p): return {"ok": forms.deactivate_option(_conn, a, int(p["id"]), replacement_code=b.get("replacement_code"))}
    def f_validate(a, b, p):  return forms.validate_version(_conn, a, int(p["id"]))
    def f_simulate(a, b, p):  return forms.simulate(_conn, a, int(p["id"]), b.get("ctx", {}), values=b.get("values", {}))
    def f_approve(a, b, p):   return {"ok": forms.approve_version(_conn, a, int(p["id"]), reason=b.get("reason"))}
    def f_reject(a, b, p):    return {"ok": forms.reject_version(_conn, a, int(p["id"]), reason=b.get("reason"))}
    def f_publish(a, b, p):   return forms.publish_version(_conn, a, int(p["id"]), b["change_reason"], effective_from=b.get("effective_from"))
    def f_retire(a, b, p):    return {"ok": forms.retire_version(_conn, a, int(p["id"]), reason=b.get("reason"))}
    def f_deps(a, b, p):      return forms.field_dependencies(_conn, a, int(p["id"]), b["code"])
    def f_migration(a, b, p):
        core.require(a, "form.data.remediate")
        return forms.classify_existing(_conn)

    # ---- runtime rendering / submission / values ----
    def f_effective(a, b, p): return forms.effective_form(_conn, a, b["entity_type"], role=b.get("role"), stage=b.get("stage"), portal=b.get("portal", False))
    def f_submit(a, b, p):    return forms.submit_values(_conn, a, b["entity_type"], int(b["entity_id"]), b.get("values", {}), stage=b.get("stage"))
    def f_get_values(a, b, p): return {"values": forms.get_values(_conn, a, b["entity_type"], int(b["entity_id"]))}
    def f_search(a, b, p):    return {"results": forms.search_values(_conn, a, b["entity_type"], b["field_code"], b["query"])}
    def f_export(a, b, p):    return forms.export_values(_conn, a, b["entity_type"])
    def f_upload(a, b, p):    return forms.upload_file(_conn, a, b["entity_type"], int(b["entity_id"]), b["field_code"], b["filename"], b["content_type"], int(b.get("size_bytes", 0)), allowed_types=b.get("allowed_types"), max_size=b.get("max_size"))
    def f_sign(a, b, p):      return {"id": forms.add_signature(_conn, a, b["entity_type"], int(b["entity_id"]), b["field_code"], b["document_hash"], b["meaning"], form_version=b.get("form_version"), source_meta=b.get("source_meta"))}

    return {
        ("GET", "/admin/forms"): f_list,
        ("POST", "/admin/forms"): f_create,
        ("POST", "/admin/forms/:code/clone"): f_clone,
        ("GET", "/admin/forms/:code/versions"): f_versions,
        ("POST", "/admin/forms/:code/versions"): f_new_ver,
        ("GET", "/admin/form-versions/:id"): f_ver_get,
        ("POST", "/admin/form-versions/:id/sections"): f_add_section,
        ("POST", "/admin/form-versions/:id/fields"): f_add_field,
        ("POST", "/admin/form-versions/:id/fields/delete"): f_del_field,
        ("POST", "/admin/form-fields/:id/options"): f_add_option,
        ("POST", "/admin/form-options/:id/deactivate"): f_deact_option,
        ("POST", "/admin/form-versions/:id/validate"): f_validate,
        ("POST", "/admin/form-versions/:id/simulate"): f_simulate,
        ("POST", "/admin/form-versions/:id/approve"): f_approve,
        ("POST", "/admin/form-versions/:id/reject"): f_reject,
        ("POST", "/admin/form-versions/:id/publish"): f_publish,
        ("POST", "/admin/form-versions/:id/retire"): f_retire,
        ("POST", "/admin/form-versions/:id/dependencies"): f_deps,
        ("GET", "/admin/forms/migration"): f_migration,
        ("POST", "/admin/forms/effective"): f_effective,
        ("POST", "/admin/forms/values"): f_submit,
        ("POST", "/admin/forms/values/get"): f_get_values,
        ("POST", "/admin/forms/search"): f_search,
        ("POST", "/admin/forms/export"): f_export,
        ("POST", "/admin/forms/files"): f_upload,
        ("POST", "/admin/forms/signatures"): f_sign,
    }


def _phase6_routes():
    """Phase 6 — Platform & System Settings: settings/secrets/flags/modules/maintenance/retention/
    backup/restore/branding/templates/integrity. Permission-gated, tenant-scoped, audited; secrets
    masked; security minimums enforced."""
    import settings as s

    def st_defs(a, b, p):     return {"definitions": s.list_definitions(_conn, a, category=b.get("category"))}
    def st_set(a, b, p):      return {"id": s.set_value(_conn, a, b["key"], b["value"], scope=b.get("scope", "platform"), scope_ref=b.get("scope_ref"), effective_from=b.get("effective_from"), effective_to=b.get("effective_to"), reason=b.get("reason"))}
    def st_eff(a, b, p):
        core.require(a, "platform.settings.view")
        return s.effective_value(_conn, a, b["key"], tenant=b.get("tenant"), org_chain=b.get("org_chain"))
    def st_hist(a, b, p):     return {"history": s.value_history(_conn, a, b["key"], scope=b.get("scope"))}
    # secrets
    def sec_list(a, b, p):    return {"secrets": s.list_secret_references(_conn, a)}
    def sec_create(a, b, p):  return {"id": s.create_secret_reference(_conn, a, b["code"], b.get("provider"), b["env_name"], scope=b.get("scope", "platform"), rotation_days=b.get("rotation_days", 90), masked_hint=b.get("masked_hint"))}
    def sec_validate(a, b, p): return s.validate_secret_reference(_conn, a, b["code"])
    def sec_rotate(a, b, p):  return {"ok": s.rotate_secret_reference(_conn, a, b["code"])}
    def sec_revoke(a, b, p):  return {"ok": s.revoke_secret_reference(_conn, a, b["code"])}
    # flags
    def fl_list(a, b, p):     return {"flags": s.list_flags(_conn, a)}
    def fl_create(a, b, p):   return {"id": s.create_flag(_conn, a, b["key"], description=b.get("description"), platform_default=b.get("platform_default", False), dependency=b.get("dependency"), risk=b.get("risk", "low"), expires_at=b.get("expires_at"))}
    def fl_override(a, b, p): return {"ok": s.set_flag_override(_conn, a, p["key"], b["enabled"], tenant=b.get("tenant"), scope=b.get("scope", "tenant"), scope_ref=b.get("scope_ref"), effective_from=b.get("effective_from"), effective_to=b.get("effective_to"))}
    def fl_kill(a, b, p):     return {"ok": s.emergency_disable_flag(_conn, a, p["key"], reason=b.get("reason"))}
    # modules
    def mod_list(a, b, p):    return {"modules": s.list_modules(_conn, a)}
    def mod_impact(a, b, p):  return s.module_disable_impact(_conn, a, p["code"])
    def mod_set(a, b, p):     return {"ok": s.set_module_status(_conn, a, p["code"], b["enabled"], reason=b.get("reason"))}
    # maintenance
    def mt_schedule(a, b, p): return {"id": s.schedule_maintenance(_conn, a, b["mode"], b.get("starts_at"), b["ends_at"], message=b.get("message"), scope=b.get("scope", "tenant"), allowed_roles=b.get("allowed_roles", "admin"))}
    def mt_status(a, b, p):
        core.require(a, "maintenance.view")
        return {"active": s.maintenance_status(_conn, tenant=a.get("tenant_id"))}
    def mt_end(a, b, p):      return {"ok": s.end_maintenance(_conn, a, int(p["id"]), reason=b.get("reason"))}
    # retention
    def ret_list(a, b, p):    return {"policies": s.list_retention(_conn, a)}
    def ret_set(a, b, p):     return {"ok": s.set_retention(_conn, a, b["category"], b["retention_days"], legal_hold=b.get("legal_hold", False), archive_behavior=b.get("archive_behavior", "archive"), deletion_behavior=b.get("deletion_behavior", "soft"), platform_minimum_days=b.get("platform_minimum_days"))}
    # backup / restore
    def bk_list(a, b, p):     return {"backups": s.list_backups(_conn, a)}
    def bk_exec(a, b, p):     return s.execute_backup(_conn, a, kind=b.get("kind", "logical"), storage_ref=b.get("storage_ref"), encryption_ref=b.get("encryption_ref"))
    def rs_request(a, b, p):  return {"id": s.request_restore(_conn, a, int(b["backup_run_id"]), reason=b.get("reason"), target=b.get("target", "isolated"))}
    def rs_validate(a, b, p): return {"ok": s.validate_restore(_conn, a, int(p["id"]))}
    def rs_approve(a, b, p):  return {"ok": s.approve_restore(_conn, a, int(p["id"]), reason=b.get("reason"))}
    # branding / templates
    def br_get(a, b, p):      return {"branding": s.get_branding(_conn, a)}
    def br_set(a, b, p):      return {"ok": s.set_branding(_conn, a, b["kind"], value=b.get("value"), file_ref=b.get("file_ref"), content_type=b.get("content_type"), size_bytes=b.get("size_bytes"))}
    def tpl_list(a, b, p):    return {"templates": s.list_templates(_conn, a)}
    def tpl_create(a, b, p):  return {"id": s.create_template(_conn, a, b["code"], b["name"], b.get("channel"), b["body"], allowed_variables=b.get("allowed_variables"))}
    def tpl_publish(a, b, p): return s.publish_template(_conn, a, int(p["id"]), reason=b.get("reason"))
    # integrity + migration
    def integ(a, b, p):       return s.integrity_checks(_conn, a)
    def migr(a, b, p):
        core.require(a, "platform.settings.view")
        return s.classify_existing(_conn)

    return {
        ("GET", "/admin/settings/definitions"): st_defs,
        ("POST", "/admin/settings/values"): st_set,
        ("POST", "/admin/settings/effective"): st_eff,
        ("POST", "/admin/settings/history"): st_hist,
        ("GET", "/admin/settings/secrets"): sec_list,
        ("POST", "/admin/settings/secrets"): sec_create,
        ("POST", "/admin/settings/secrets/validate"): sec_validate,
        ("POST", "/admin/settings/secrets/rotate"): sec_rotate,
        ("POST", "/admin/settings/secrets/revoke"): sec_revoke,
        ("GET", "/admin/settings/flags"): fl_list,
        ("POST", "/admin/settings/flags"): fl_create,
        ("POST", "/admin/settings/flags/:key/override"): fl_override,
        ("POST", "/admin/settings/flags/:key/kill"): fl_kill,
        ("GET", "/admin/settings/modules"): mod_list,
        ("POST", "/admin/settings/modules/:code/impact"): mod_impact,
        ("POST", "/admin/settings/modules/:code/status"): mod_set,
        ("POST", "/admin/settings/maintenance"): mt_schedule,
        ("GET", "/admin/settings/maintenance"): mt_status,
        ("POST", "/admin/settings/maintenance/:id/end"): mt_end,
        ("GET", "/admin/settings/retention"): ret_list,
        ("POST", "/admin/settings/retention"): ret_set,
        ("GET", "/admin/settings/backups"): bk_list,
        ("POST", "/admin/settings/backups"): bk_exec,
        ("POST", "/admin/settings/restore"): rs_request,
        ("POST", "/admin/settings/restore/:id/validate"): rs_validate,
        ("POST", "/admin/settings/restore/:id/approve"): rs_approve,
        ("GET", "/admin/settings/branding"): br_get,
        ("POST", "/admin/settings/branding"): br_set,
        ("GET", "/admin/settings/templates"): tpl_list,
        ("POST", "/admin/settings/templates"): tpl_create,
        ("POST", "/admin/settings/templates/:id/publish"): tpl_publish,
        ("GET", "/admin/settings/integrity"): integ,
        ("GET", "/admin/settings/migration"): migr,
    }


def _phase7_routes():
    """Phase 7 — Integration Administration + Wise: catalog/profiles/secrets/webhooks/polling/
    reconciliation/dead-letter/replay/health/circuit-breaker + Wise quote/transfer/reconcile/verify/
    refund. Permission-gated, tenant-scoped, audited; secrets masked; provider 200 is never settlement."""
    import integrations as ig
    import wise

    # catalog + profiles
    def cat(a, b, p):        return {"definitions": ig.list_definitions(_conn, a)}
    def prof_list(a, b, p):  return {"profiles": ig.list_profiles(_conn, a, provider_code=b.get("provider_code"))}
    def prof_create(a, b, p): return {"id": ig.create_profile(_conn, a, b["provider_code"], environment=b.get("environment", "MOCK"), name=b.get("name"), secret_ref=b.get("secret_ref"), base_url=b.get("base_url"), default_currency=b.get("default_currency", "PHP"), account_ref=b.get("account_ref"), org_scope=b.get("org_scope"))}
    def prof_validate(a, b, p): return ig.validate_profile(_conn, a, int(p["id"]))
    def prof_activate(a, b, p): return {"ok": ig.activate_profile(_conn, a, int(p["id"]))}
    def prof_suspend(a, b, p): return {"ok": ig.suspend_profile(_conn, a, int(p["id"]), reason=b.get("reason"))}
    def prof_kill(a, b, p):   return {"ok": ig.kill_switch(_conn, a, int(p["id"]), reason=b.get("reason"))}
    def health(a, b, p):      return ig.provider_health(_conn, a, provider_code=b.get("provider_code"))
    # webhooks
    def wh_register(a, b, p): return {"id": ig.register_webhook(_conn, a, b["provider_code"], b["event_type"], secret_ref=b.get("secret_ref"), algorithm=b.get("algorithm", "hmac_sha256"))}
    def wh_events(a, b, p):   return {"events": ig.list_webhook_events(_conn, a, provider_code=b.get("provider_code"))}
    def wh_process(a, b, p):  return ig.process_webhook_event(_conn, a, int(p["id"]))
    # reconciliation
    def rec_list(a, b, p):    return {"items": ig.list_reconciliation(_conn, a, status=b.get("status"))}
    def rec_resolve(a, b, p): return {"ok": ig.resolve_manual_review(_conn, a, int(p["id"]), b["resolution"], reason=b.get("reason"))}
    # dead-letter + replay
    def dlq_list(a, b, p):    return {"items": ig.list_dead_letters(_conn, a, status=b.get("status"))}
    def dlq_replay(a, b, p):  return ig.replay_dead_letter(_conn, a, int(p["id"]), reason=b.get("reason"))
    # fx
    def fx_record(a, b, p):   return {"id": ig.record_fx_rate(_conn, a, b["source_currency"], b["target_currency"], b["rate"], provider_code=b.get("provider_code", "fx_generic"), expiry=b.get("expiry"), manual_override=b.get("manual_override", False))}
    # Wise
    def w_pay(a, b, p):       return wise.create_wise_payment(_conn, a, int(b["booking_id"]), int(b["profile_id"]), b["idem_key"], scenario=b.get("scenario", "completed"))
    def w_transfers(a, b, p): return {"transfers": wise.list_transfers(_conn, a)}
    def w_sync(a, b, p):      return wise.sync_transfer_status(_conn, a, int(p["id"]))
    def w_reconcile(a, b, p): return wise.reconcile_transfer(_conn, a, int(p["id"]))
    def w_verify(a, b, p):    return wise.verify_wise_payment(_conn, a, int(p["id"]), notes=b.get("notes"))
    def w_refund_req(a, b, p): return {"id": wise.request_refund(_conn, a, int(p["id"]), b["amount"], b["reason"])}
    def w_refund_appr(a, b, p): return {"ok": wise.approve_refund(_conn, a, int(p["id"]), reason=b.get("reason"))}
    # webhook ingress (unauthenticated provider callback; verified by signature, not by reaching the URL)
    def w_webhook(a, b, p):
        return ig.ingest_webhook(_conn, "wise", b.get("provider_event_id"), b.get("event_type"), b.get("payload", {}),
                                 signature=b.get("signature"), tenant_id=(a or {}).get("tenant_id"), secret=None)

    return {
        ("GET", "/admin/integrations/catalog"): cat,
        ("GET", "/admin/integrations/profiles"): prof_list,
        ("POST", "/admin/integrations/profiles"): prof_create,
        ("POST", "/admin/integrations/profiles/:id/validate"): prof_validate,
        ("POST", "/admin/integrations/profiles/:id/activate"): prof_activate,
        ("POST", "/admin/integrations/profiles/:id/suspend"): prof_suspend,
        ("POST", "/admin/integrations/profiles/:id/kill"): prof_kill,
        ("GET", "/admin/integrations/health"): health,
        ("POST", "/admin/integrations/webhooks"): wh_register,
        ("GET", "/admin/integrations/webhook-events"): wh_events,
        ("POST", "/admin/integrations/webhook-events/:id/process"): wh_process,
        ("GET", "/admin/integrations/reconciliation"): rec_list,
        ("POST", "/admin/integrations/reconciliation/:id/resolve"): rec_resolve,
        ("GET", "/admin/integrations/dead-letters"): dlq_list,
        ("POST", "/admin/integrations/dead-letters/:id/replay"): dlq_replay,
        ("POST", "/admin/integrations/fx"): fx_record,
        ("POST", "/admin/wise/payments"): w_pay,
        ("GET", "/admin/wise/transfers"): w_transfers,
        ("POST", "/admin/wise/transfers/:id/sync"): w_sync,
        ("POST", "/admin/wise/transfers/:id/reconcile"): w_reconcile,
        ("POST", "/admin/wise/transfers/:id/verify"): w_verify,
        ("POST", "/admin/wise/transfers/:id/refund"): w_refund_req,
        ("POST", "/admin/wise/refunds/:id/approve"): w_refund_appr,
        ("POST", "/admin/wise/webhook"): w_webhook,
    }


def _phase8_routes():
    """Phase 8 — Reporting & Dashboard Administration: datasets/definitions/versions/designer/
    validate/preview/execute/export + KPIs + dashboards + schedules + cache + integrity. Permission-
    gated, tenant-scoped, audited; row + column security enforced; no raw SQL exposed."""
    import reporting as rp

    def ds_list(a, b, p):    return {"datasets": rp.list_datasets(_conn, a)}
    def r_list(a, b, p):     return {"reports": rp.list_reports(_conn, a, category=b.get("category"))}
    def r_create(a, b, p):   return {"id": rp.create_report(_conn, a, b["code"], b["name"], category=b.get("category"), description=b.get("description"), org_scope=b.get("org_scope"))}
    def r_versions(a, b, p): return {"versions": rp.list_versions(_conn, a, p["code"])}
    def r_new_ver(a, b, p):  return {"id": rp.create_version(_conn, a, p["code"], change_reason=b.get("change_reason"))}
    def r_set_spec(a, b, p): return {"ok": rp.set_spec(_conn, a, int(p["id"]), b["spec"])}
    def r_validate(a, b, p): return rp.validate_version(_conn, a, int(p["id"]))
    def r_preview(a, b, p):  return rp.preview(_conn, a, int(p["id"]), target_tenant=b.get("target_tenant"), elevated=b.get("elevated", False))
    def r_approve(a, b, p):  return {"ok": rp.approve_version(_conn, a, int(p["id"]), reason=b.get("reason"))}
    def r_publish(a, b, p):  return rp.publish_version(_conn, a, int(p["id"]), b["change_reason"], effective_from=b.get("effective_from"))
    def r_retire(a, b, p):   return {"ok": rp.retire_version(_conn, a, int(p["id"]), reason=b.get("reason"))}
    def r_run(a, b, p):      return rp.run_report(_conn, a, p["code"], params=b.get("params"), target_tenant=b.get("target_tenant"), elevated=b.get("elevated", False), use_cache=b.get("use_cache", True))
    def r_export(a, b, p):   return rp.export_report(_conn, a, p["code"], fmt=b.get("format", "CSV"), params=b.get("params"))
    def r_exec_hist(a, b, p): return {"executions": rp.execution_history(_conn, a)}
    def r_cache_inv(a, b, p): return {"ok": rp.invalidate_cache(_conn, a, user_id=b.get("user_id"), report_code=b.get("report_code"))}
    def r_integrity(a, b, p): return rp.integrity_checks(_conn, a)
    def r_migration(a, b, p):
        core.require(a, "report.definition.view")
        return rp.classify_existing(_conn)
    # KPIs
    def k_list(a, b, p):     return {"kpis": rp.list_kpis(_conn, a)}
    def k_create(a, b, p):   return {"id": rp.create_kpi(_conn, a, b["code"], b["name"], b["dataset"], b["numerator"], denominator=b.get("denominator"), definition=b.get("definition"), target=b.get("target"), warning=b.get("warning"), critical=b.get("critical"), filters=b.get("filters"))}
    def k_compute(a, b, p):  return rp.compute_kpi(_conn, a, p["code"], target_tenant=b.get("target_tenant"), elevated=b.get("elevated", False))
    # dashboards
    def d_list(a, b, p):     return {"dashboards": rp.list_dashboards(_conn, a)}
    def d_create(a, b, p):   return {"id": rp.create_dashboard(_conn, a, b["code"], b["name"], role_assignment=b.get("role_assignment"))}
    def d_add_widget(a, b, p): return {"id": rp.add_widget(_conn, a, int(p["id"]), b["widget_type"], title=b.get("title"), report_code=b.get("report_code"), kpi_code=b.get("kpi_code"), config=b.get("config"), sort_order=b.get("sort_order", 0))}
    def d_publish(a, b, p):  return {"ok": rp.publish_dashboard(_conn, a, int(p["id"]), reason=b.get("reason"))}
    def d_render(a, b, p):   return rp.render_dashboard(_conn, a, p["code"])
    # schedules
    def s_list(a, b, p):     return {"schedules": rp.list_schedules(_conn, a)}
    def s_create(a, b, p):   return {"id": rp.create_schedule(_conn, a, b["report_code"], b["frequency"], b["recipients"], fmt=b.get("format", "CSV"), channel=b.get("channel", "in_app"), params=b.get("params"))}
    def s_run(a, b, p):      return rp.run_schedule(_conn, a, int(p["id"]))
    def s_deliveries(a, b, p): return {"deliveries": rp.delivery_history(_conn, a)}

    return {
        ("GET", "/admin/reporting/datasets"): ds_list,
        ("GET", "/admin/reporting/reports"): r_list,
        ("POST", "/admin/reporting/reports"): r_create,
        ("GET", "/admin/reporting/reports/:code/versions"): r_versions,
        ("POST", "/admin/reporting/reports/:code/versions"): r_new_ver,
        ("POST", "/admin/reporting/reports/:code/run"): r_run,
        ("POST", "/admin/reporting/reports/:code/export"): r_export,
        ("POST", "/admin/reporting/versions/:id/spec"): r_set_spec,
        ("POST", "/admin/reporting/versions/:id/validate"): r_validate,
        ("POST", "/admin/reporting/versions/:id/preview"): r_preview,
        ("POST", "/admin/reporting/versions/:id/approve"): r_approve,
        ("POST", "/admin/reporting/versions/:id/publish"): r_publish,
        ("POST", "/admin/reporting/versions/:id/retire"): r_retire,
        ("GET", "/admin/reporting/executions"): r_exec_hist,
        ("POST", "/admin/reporting/cache/invalidate"): r_cache_inv,
        ("GET", "/admin/reporting/integrity"): r_integrity,
        ("GET", "/admin/reporting/migration"): r_migration,
        ("GET", "/admin/reporting/kpis"): k_list,
        ("POST", "/admin/reporting/kpis"): k_create,
        ("POST", "/admin/reporting/kpis/:code/compute"): k_compute,
        ("GET", "/admin/reporting/dashboards"): d_list,
        ("POST", "/admin/reporting/dashboards"): d_create,
        ("POST", "/admin/reporting/dashboards/:id/widgets"): d_add_widget,
        ("POST", "/admin/reporting/dashboards/:id/publish"): d_publish,
        ("POST", "/admin/reporting/dashboards/:code/render"): d_render,
        ("GET", "/admin/reporting/schedules"): s_list,
        ("POST", "/admin/reporting/schedules"): s_create,
        ("POST", "/admin/reporting/schedules/:id/run"): s_run,
        ("GET", "/admin/reporting/deliveries"): s_deliveries,
    }


def _phase9_routes():
    """Phase 9 — AI Administration: use-cases/models/prompts/tools/execute/review/budgets/incidents/
    kill-switch/health. Permission-gated, tenant-scoped, audited; AI is advisory + human-reviewed;
    prohibited actions denied; secrets redacted; live AI blocked."""
    import ai_admin as ai

    def uc_list(a, b, p):    return {"use_cases": ai.list_use_cases(_conn, a)}
    def uc_create(a, b, p):  return {"id": ai.create_use_case(_conn, a, b["code"], b["name"], risk_level=b.get("risk_level", "low"), allowed_input_classes=b.get("allowed_input_classes", "PUBLIC,INTERNAL"), human_review=b.get("human_review", "always"), allowed_models=b.get("allowed_models", "mock"), cost_limit=b.get("cost_limit", 1.0), description=b.get("description"))}
    def uc_review_policy(a, b, p): return {"ok": ai.set_review_policy(_conn, a, p["code"], b["policy"], confidence_threshold=b.get("confidence_threshold", 0.7))}
    def m_list(a, b, p):     return {"models": ai.list_models(_conn, a)}
    def m_register(a, b, p): return {"id": ai.register_model(_conn, a, b["provider"], b["model_id"], b["display_name"], model_type=b.get("model_type", "text"), version=b.get("version", "1"), approved_environments=b.get("approved_environments", "MOCK"), risk_rating=b.get("risk_rating", "medium"))}
    def m_approve(a, b, p):  return {"ok": ai.approve_model(_conn, a, int(p["id"]), reason=b.get("reason"))}
    def m_status(a, b, p):   return {"ok": ai.set_model_status(_conn, a, int(p["id"]), b["status"], reason=b.get("reason"))}
    def pr_create(a, b, p):  return {"id": ai.create_prompt(_conn, a, b["code"], b["name"], b["use_case_code"], risk=b.get("risk", "low"), description=b.get("description"))}
    def pr_new_ver(a, b, p): return {"id": ai.create_version(_conn, a, p["code"], change_reason=b.get("change_reason"))}
    def pv_set(a, b, p):     return {"ok": ai.set_version_content(_conn, a, int(p["id"]), b["system_instruction"], b["user_template"], allowed_variables=b.get("allowed_variables"), output_schema=b.get("output_schema"), validation_rules=b.get("validation_rules"))}
    def pv_validate(a, b, p): return ai.validate_version(_conn, a, int(p["id"]))
    def pv_evaluate(a, b, p): return ai.run_evaluation(_conn, a, b["use_case_code"], int(p["id"]))
    def pv_approve(a, b, p): return {"ok": ai.approve_version(_conn, a, int(p["id"]), reason=b.get("reason"))}
    def pv_publish(a, b, p): return ai.publish_version(_conn, a, int(p["id"]), b["change_reason"], effective_from=b.get("effective_from"))
    def tools_list(a, b, p): return {"tools": ai.list_tools(_conn, a)}
    def tool_reg(a, b, p):   return {"ok": ai.register_tool(_conn, a, b["code"], b["name"], b["permission"], risk=b.get("risk", "low"))}
    def ai_exec(a, b, p):    return ai.execute(_conn, a, b["use_case_code"], b["prompt_code"], b.get("input", {}), scenario=b.get("scenario", "valid"), external=b.get("external", False))
    def ai_review(a, b, p):  return ai.review_execution(_conn, a, int(p["id"]), b["decision"], edits=b.get("edits"), reason=b.get("reason"))
    def ai_queue(a, b, p):   return {"queue": ai.review_queue(_conn, a)}
    def budget_set(a, b, p): return {"id": ai.set_budget(_conn, a, b["limit_cost"], scope=b.get("scope", "tenant"), use_case_code=b.get("use_case_code"), period=b.get("period", "monthly"), hard_stop=b.get("hard_stop", True))}
    def usage(a, b, p):      return ai.usage_summary(_conn, a)
    def health(a, b, p):     return ai.ai_health(_conn, a)
    def inc_list(a, b, p):   return {"incidents": ai.list_incidents(_conn, a)}
    def ks_activate(a, b, p): return {"id": ai.activate_kill_switch(_conn, a, b["scope"], scope_ref=b.get("scope_ref"), reason=b.get("reason"))}
    def ks_release(a, b, p): return {"ok": ai.release_kill_switch(_conn, a, int(p["id"]), reason=b.get("reason"))}
    def migration(a, b, p):
        core.require(a, "ai.use_case.view")
        return ai.classify_existing(_conn)

    return {
        ("GET", "/admin/ai/use-cases"): uc_list,
        ("POST", "/admin/ai/use-cases"): uc_create,
        ("POST", "/admin/ai/use-cases/:code/review-policy"): uc_review_policy,
        ("GET", "/admin/ai/models"): m_list,
        ("POST", "/admin/ai/models"): m_register,
        ("POST", "/admin/ai/models/:id/approve"): m_approve,
        ("POST", "/admin/ai/models/:id/status"): m_status,
        ("POST", "/admin/ai/prompts"): pr_create,
        ("POST", "/admin/ai/prompts/:code/versions"): pr_new_ver,
        ("POST", "/admin/ai/prompt-versions/:id/content"): pv_set,
        ("POST", "/admin/ai/prompt-versions/:id/validate"): pv_validate,
        ("POST", "/admin/ai/prompt-versions/:id/evaluate"): pv_evaluate,
        ("POST", "/admin/ai/prompt-versions/:id/approve"): pv_approve,
        ("POST", "/admin/ai/prompt-versions/:id/publish"): pv_publish,
        ("GET", "/admin/ai/tools"): tools_list,
        ("POST", "/admin/ai/tools"): tool_reg,
        ("POST", "/admin/ai/execute"): ai_exec,
        ("POST", "/admin/ai/executions/:id/review"): ai_review,
        ("GET", "/admin/ai/review-queue"): ai_queue,
        ("POST", "/admin/ai/budgets"): budget_set,
        ("GET", "/admin/ai/usage"): usage,
        ("GET", "/admin/ai/health"): health,
        ("GET", "/admin/ai/incidents"): inc_list,
        ("POST", "/admin/ai/kill-switch"): ks_activate,
        ("POST", "/admin/ai/kill-switch/:id/release"): ks_release,
        ("GET", "/admin/ai/migration"): migration,
    }


def _phase10_routes():
    """Phase 10 — SaaS commercial layer: products/plans/subscriptions/provisioning/entitlements/usage/
    quotas/billing/promotions/marketplace. Permission-gated (RBAC) + entitlement-aware; tenant-scoped;
    audited; immutable plan/billing snapshots."""
    import saas
    import revenue_dna as rd

    def prod_list(a, b, p):  return {"products": saas.list_products(_conn, a)}
    def prod_create(a, b, p): return {"id": saas.create_product(_conn, a, b["code"], b["name"], market=b.get("market", "PH"), currency=b.get("currency", "PHP"), description=b.get("description"))}
    def plan_list(a, b, p):  return {"plans": saas.list_plans(_conn, a)}
    def plan_create(a, b, p): return {"id": saas.create_plan(_conn, a, b["product_code"], b["code"], b["name"], description=b.get("description"))}
    def plan_versions(a, b, p): return {"versions": saas.plan_versions(_conn, a, p["code"])}
    def plan_new_ver(a, b, p): return {"id": saas.create_plan_version(_conn, a, p["code"], change_reason=b.get("change_reason"))}
    def pv_set(a, b, p):     return {"ok": saas.set_plan_version(_conn, a, int(p["id"]), base_price=b.get("base_price"), billing_frequency=b.get("billing_frequency"), trial_days=b.get("trial_days"), minimum_term_months=b.get("minimum_term_months"), overage_model=b.get("overage_model"))}
    def pv_ent(a, b, p):     return {"id": saas.add_entitlement(_conn, a, int(p["id"]), b["kind"], b["code"], mode=b.get("mode", "included"), quantity=b.get("quantity"))}
    def pv_validate(a, b, p): return saas.validate_plan_version(_conn, a, int(p["id"]))
    def pv_approve(a, b, p): return {"ok": saas.approve_plan_version(_conn, a, int(p["id"]), reason=b.get("reason"))}
    def pv_publish(a, b, p): return saas.publish_plan_version(_conn, a, int(p["id"]), b["change_reason"], effective_from=b.get("effective_from"))
    # subscriptions + provisioning
    def sub_list(a, b, p):   return {"subscriptions": saas.list_subscriptions(_conn, a)}
    def sub_create(a, b, p): return {"id": saas.create_subscription(_conn, a, int(b["tenant_id"]), b["product_code"], b["plan_code"], commercial_evidence=b.get("commercial_evidence"), source=b.get("source", "direct"))}
    def sub_activate(a, b, p): return saas.activate_subscription(_conn, a, int(p["id"]))
    def sub_trial(a, b, p):  return saas.start_trial(_conn, a, int(p["id"]), trial_days=b.get("trial_days", 14))
    def sub_upgrade(a, b, p): return saas.upgrade_subscription(_conn, a, int(p["id"]), b["plan_code"], immediate=b.get("immediate", True))
    def sub_dg_impact(a, b, p): return saas.downgrade_impact(_conn, a, int(p["id"]), b["plan_code"])
    def sub_downgrade(a, b, p): return saas.downgrade_subscription(_conn, a, int(p["id"]), b["plan_code"], reason=b.get("reason"))
    def sub_renew(a, b, p):  return saas.renew_subscription(_conn, a, int(p["id"]))
    def sub_suspend(a, b, p): return saas.suspend_subscription(_conn, a, int(p["id"]), b["reason"], mode=b.get("mode", "new_transactions_blocked"))
    def sub_reactivate(a, b, p): return saas.reactivate_subscription(_conn, a, int(p["id"]), reason=b.get("reason"))
    def sub_terminate(a, b, p): return saas.terminate_subscription(_conn, a, int(p["id"]), reason=b.get("reason"))
    def provision(a, b, p):  return saas.provision_tenant(_conn, a, b["tenant_code"], b["legal_name"], b["product_code"], b["plan_code"], b["admin_email"], commercial_evidence=b.get("commercial_evidence"))
    # entitlement / usage / quota / billing
    def ent_check(a, b, p):  return saas.check_entitlement(_conn, a, b["feature_code"], meter_code=b.get("meter_code"), quantity=b.get("quantity", 1))
    def quota_set(a, b, p):  return {"ok": saas.set_quota(_conn, a, int(b["tenant_id"]), b["meter_code"], b["included_qty"], hard_limit=b.get("hard_limit", True), overage_allowed=b.get("overage_allowed", False))}
    def quota_get(a, b, p):
        core.require(a, "saas.quota.view")
        return {"quota": saas.quota_status(_conn, a, b["meter_code"], tenant_id=b.get("tenant_id"))}
    def usage_record(a, b, p): return saas.record_usage(_conn, a, b["meter_code"], quantity=b.get("quantity", 1), idem_key=b.get("idem_key"), source=b.get("source", "app"), entity_ref=b.get("entity_ref"), tenant_id=b.get("tenant_id"))
    def usage_sum(a, b, p):  return saas.usage_summary(_conn, a)
    def billing_gen(a, b, p):
        rd.guard(_conn, a, "enterprise_subscription", operation="generate subscription billing evidence")
        return saas.generate_billing_evidence(_conn, a, int(b["subscription_id"]), b["period_start"], b["period_end"], addons=b.get("addons", 0), discount=b.get("discount", 0), credit=b.get("credit", 0))
    def billing_list(a, b, p): return {"evidence": saas.list_billing_evidence(_conn, a)}
    # promotions / exceptions / marketplace / health
    def promo_create(a, b, p): return {"id": saas.create_promotion(_conn, a, b["code"], b["discount_type"], b["discount_amount"], allowed_plans=b.get("allowed_plans"), ends_at=b.get("ends_at"), usage_limit=b.get("usage_limit"), approver=b.get("approver"))}
    def promo_redeem(a, b, p): return saas.redeem_promotion(_conn, a, b["code"], int(b["subscription_id"]))
    def exc_create(a, b, p): return {"id": saas.create_exception(_conn, a, int(b["tenant_id"]), b["kind"], b.get("scope_ref"), b["reason"], b["ends_at"], b["approver"])}
    def fee_create(a, b, p): return {"version": saas.create_fee_policy(_conn, a, b["code"], b["fee_type"], b["fee_value"], min_fee=b.get("min_fee", 0), max_fee=b.get("max_fee"))}
    def mkt_txn(a, b, p):
        rd.guard(_conn, a, "provider_success_fee", operation="record marketplace platform fee")
        return saas.record_marketplace_transaction(_conn, a, int(b["tenant_id"]), b["booking_ref"], b["gross_value"], b["carrier_amount"], b["fee_policy_code"])
    def health(a, b, p):     return saas.customer_health(_conn, a, tenant_id=b.get("tenant_id"))
    def migration(a, b, p):
        core.require(a, "saas.subscription.view")
        return saas.classify_existing(_conn)

    return {
        ("GET", "/admin/saas/products"): prod_list,
        ("POST", "/admin/saas/products"): prod_create,
        ("GET", "/admin/saas/plans"): plan_list,
        ("POST", "/admin/saas/plans"): plan_create,
        ("GET", "/admin/saas/plans/:code/versions"): plan_versions,
        ("POST", "/admin/saas/plans/:code/versions"): plan_new_ver,
        ("POST", "/admin/saas/plan-versions/:id/set"): pv_set,
        ("POST", "/admin/saas/plan-versions/:id/entitlements"): pv_ent,
        ("POST", "/admin/saas/plan-versions/:id/validate"): pv_validate,
        ("POST", "/admin/saas/plan-versions/:id/approve"): pv_approve,
        ("POST", "/admin/saas/plan-versions/:id/publish"): pv_publish,
        ("GET", "/admin/saas/subscriptions"): sub_list,
        ("POST", "/admin/saas/subscriptions"): sub_create,
        ("POST", "/admin/saas/subscriptions/:id/activate"): sub_activate,
        ("POST", "/admin/saas/subscriptions/:id/trial"): sub_trial,
        ("POST", "/admin/saas/subscriptions/:id/upgrade"): sub_upgrade,
        ("POST", "/admin/saas/subscriptions/:id/downgrade-impact"): sub_dg_impact,
        ("POST", "/admin/saas/subscriptions/:id/downgrade"): sub_downgrade,
        ("POST", "/admin/saas/subscriptions/:id/renew"): sub_renew,
        ("POST", "/admin/saas/subscriptions/:id/suspend"): sub_suspend,
        ("POST", "/admin/saas/subscriptions/:id/reactivate"): sub_reactivate,
        ("POST", "/admin/saas/subscriptions/:id/terminate"): sub_terminate,
        ("POST", "/admin/saas/provision"): provision,
        ("POST", "/admin/saas/entitlement-check"): ent_check,
        ("POST", "/admin/saas/quotas"): quota_set,
        ("POST", "/admin/saas/quotas/status"): quota_get,
        ("POST", "/admin/saas/usage"): usage_record,
        ("GET", "/admin/saas/usage"): usage_sum,
        ("POST", "/admin/saas/billing"): billing_gen,
        ("GET", "/admin/saas/billing"): billing_list,
        ("POST", "/admin/saas/promotions"): promo_create,
        ("POST", "/admin/saas/promotions/redeem"): promo_redeem,
        ("POST", "/admin/saas/exceptions"): exc_create,
        ("POST", "/admin/saas/fee-policies"): fee_create,
        ("POST", "/admin/saas/marketplace/transactions"): mkt_txn,
        ("POST", "/admin/saas/customer-health"): health,
        ("GET", "/admin/saas/migration"): migration,
    }


ROUTES = _routes()
ROUTES.update(_ops_routes())
ROUTES.update(_phase2_routes())
ROUTES.update(_admin_routes())
ROUTES.update(_phase3_routes())
ROUTES.update(_phase4_routes())
ROUTES.update(_phase5_routes())
ROUTES.update(_phase6_routes())
ROUTES.update(_phase7_routes())
ROUTES.update(_phase8_routes())
ROUTES.update(_phase9_routes())
ROUTES.update(_phase10_routes())


def _marketplace_routes():
    """Nationwide Marketplace program — foundation (cargo/vehicle taxonomy, eligibility, lanes) +
    Increment 2 (shipper/carrier/vehicle/driver onboarding, compliance, verification queues,
    compliance-aware candidate pool, integrity, migration). RBAC-gated; tenant-scoped; audited;
    fail-closed activation; no self-verify/self-activate; hard denials not overridable by ranking."""
    import marketplace as mkt
    import marketplace_onboarding as mo

    # --- foundation: cargo / vehicle / lanes / eligibility ---
    def cargo_list(a, b, p):   return {"cargo": mkt.list_cargo_types(_conn, active_only=b.get("active_only", False))}
    def veh_list(a, b, p):     return {"vehicles": mkt.list_vehicle_categories(_conn, active_only=b.get("active_only", False))}
    def elig_vehicles(a, b, p):
        core.require(a, "marketplace.eligibility.test")
        return mkt.eligible_vehicles(_conn, b["cargo_code"], weight_kg=b.get("weight_kg"), volume_cbm=b.get("volume_cbm"), dims=b.get("dims"))
    def lane_list(a, b, p):    return {"lanes": mkt.list_lanes(_conn, status=b.get("status"))}
    def lane_service(a, b, p): return mkt.serviceability(_conn, b["origin_zone"], b["dest_zone"])
    def lane_create(a, b, p):  return {"id": mkt.create_lane(_conn, a, b["code"], b["origin_group"], b["dest_group"], b["origin_zone"], b["dest_zone"], corridor=b.get("corridor"))}
    def lane_assess(a, b, p):  return mkt.assess_lane(_conn, a, int(p["id"]), **{k: v for k, v in b.items()})
    def lane_status(a, b, p):  return mkt.lane_activation_status(_conn, int(p["id"]))
    def lane_activate(a, b, p): return {"ok": mkt.activate_lane(_conn, a, int(p["id"]), target=b.get("target", "ACTIVE"), note=b.get("note"))}

    # --- shipper ---
    def sh_create(a, b, p):    return {"id": mo.create_shipper_application(_conn, a, b["applicant_type"], b["legal_name"], **{k: v for k, v in b.items() if k not in ("applicant_type", "legal_name")})}
    def sh_submit(a, b, p):    return mo.submit_shipper(_conn, a, int(p["id"]))
    def sh_verify(a, b, p):    return mo.verify_shipper(_conn, a, int(p["id"]))
    def sh_activate(a, b, p):  return mo.activate_shipper(_conn, a, int(p["id"]))
    def sh_suspend(a, b, p):   return mo.suspend_shipper(_conn, a, int(p["id"]), b.get("reason", ""))
    def sh_list(a, b, p):      return {"shippers": mo.list_shippers(_conn, a, status=b.get("status"))}

    # --- carrier ---
    def ca_create(a, b, p):    return {"id": mo.create_carrier_application(_conn, a, b["carrier_type"], b["legal_name"], **{k: v for k, v in b.items() if k not in ("carrier_type", "legal_name")})}
    def ca_submit(a, b, p):    return mo.submit_carrier(_conn, a, int(p["id"]))
    def ca_verify(a, b, p):    return mo.verify_carrier(_conn, a, int(p["id"]))
    def ca_activate(a, b, p):  return mo.activate_carrier(_conn, a, int(p["id"]))
    def ca_suspend(a, b, p):   return mo.suspend_carrier(_conn, a, int(p["id"]), b.get("reason", ""))
    def ca_list(a, b, p):      return {"carriers": mo.list_carriers(_conn, a, status=b.get("status"))}

    # --- vehicle / driver ---
    def ve_create(a, b, p):    return {"id": mo.register_vehicle(_conn, a, int(b["carrier_id"]), b["category_code"], b["plate_number"], **{k: v for k, v in b.items() if k not in ("carrier_id", "category_code", "plate_number")})}
    def ve_verify(a, b, p):    return mo.verify_vehicle(_conn, a, int(p["id"]))
    def ve_activate(a, b, p):  return mo.activate_vehicle(_conn, a, int(p["id"]))
    def ve_status(a, b, p):    return mo.set_vehicle_status(_conn, a, int(p["id"]), b["status"], reason=b.get("reason"))
    def ve_list(a, b, p):      return {"vehicles": mo.list_vehicles(_conn, a, carrier_id=b.get("carrier_id"), status=b.get("status"))}
    def dr_create(a, b, p):    return {"id": mo.register_driver(_conn, a, int(b["carrier_id"]), b["full_name"], **{k: v for k, v in b.items() if k not in ("carrier_id", "full_name")})}
    def dr_verify(a, b, p):    return mo.verify_driver(_conn, a, int(p["id"]))
    def dr_activate(a, b, p):  return mo.activate_driver(_conn, a, int(p["id"]))
    def dr_list(a, b, p):      return {"drivers": mo.list_drivers(_conn, a, carrier_id=b.get("carrier_id"))}

    # --- documents / compliance / queues / eligibility / integrity / migration ---
    def doc_upload(a, b, p):   return {"id": mo.upload_document(_conn, a, b["document_type"], b["subject_type"], int(b["subject_id"]), **{k: v for k, v in b.items() if k not in ("document_type", "subject_type", "subject_id")})}
    def doc_review(a, b, p):   return mo.mark_document_under_review(_conn, a, int(p["id"]), b.get("note"))
    def doc_verify(a, b, p):   return mo.verify_document(_conn, a, int(p["id"]), b.get("source"), b.get("note"))
    def doc_reject(a, b, p):   return mo.reject_document(_conn, a, int(p["id"]), b.get("reason", ""))
    def doc_suspend(a, b, p):  return mo.suspend_document(_conn, a, int(p["id"]), b.get("reason", ""))
    def doc_renew(a, b, p):    return mo.require_document_renewal(_conn, a, int(p["id"]), b.get("reason", ""))
    def doc_list(a, b, p):     return {"documents": mo.list_documents(_conn, a, subject_type=b.get("subject_type"), subject_id=b.get("subject_id"), expiring_before=b.get("expiring_before"))}
    def doc_expiry(a, b, p):
        core.require(a, "marketplace.compliance.manage")
        return mo.detect_expired_documents(_conn, a, as_of=b.get("as_of"))
    def comp_eval(a, b, p):
        core.require(a, "marketplace.compliance.view")
        return mo.evaluate_compliance(_conn, b["subject_type"], int(b["subject_id"]))
    def comp_override(a, b, p): return {"id": mo.override_compliance(_conn, a, b["subject_type"], int(b["subject_id"]), b["reason"], b["expires_at"])}
    def case_list(a, b, p):    return {"cases": mo.list_cases(_conn, a, case_type=b.get("case_type"), status=b.get("status"))}
    def pool(a, b, p):         return mo.candidate_pool(_conn, a, b["cargo_code"], b["origin_zone"], b["dest_zone"], weight_kg=b.get("weight_kg"), volume_cbm=b.get("volume_cbm"), dims=b.get("dims"), require_driver=b.get("require_driver", True))
    def integrity(a, b, p):    return mo.run_integrity(_conn, a)
    def migration(a, b, p):
        core.require(a, "marketplace.compliance.view")
        return mo.classify_existing(_conn)

    return {
        ("GET", "/admin/marketplace/cargo"): cargo_list,
        ("GET", "/admin/marketplace/vehicles"): veh_list,
        ("POST", "/admin/marketplace/eligibility"): elig_vehicles,
        ("GET", "/admin/marketplace/lanes"): lane_list,
        ("POST", "/admin/marketplace/lanes"): lane_create,
        ("POST", "/admin/marketplace/serviceability"): lane_service,
        ("POST", "/admin/marketplace/lanes/:id/assess"): lane_assess,
        ("GET", "/admin/marketplace/lanes/:id/activation-status"): lane_status,
        ("POST", "/admin/marketplace/lanes/:id/activate"): lane_activate,
        ("GET", "/admin/marketplace/shippers"): sh_list,
        ("POST", "/admin/marketplace/shippers"): sh_create,
        ("POST", "/admin/marketplace/shippers/:id/submit"): sh_submit,
        ("POST", "/admin/marketplace/shippers/:id/verify"): sh_verify,
        ("POST", "/admin/marketplace/shippers/:id/activate"): sh_activate,
        ("POST", "/admin/marketplace/shippers/:id/suspend"): sh_suspend,
        ("GET", "/admin/marketplace/carriers"): ca_list,
        ("POST", "/admin/marketplace/carriers"): ca_create,
        ("POST", "/admin/marketplace/carriers/:id/submit"): ca_submit,
        ("POST", "/admin/marketplace/carriers/:id/verify"): ca_verify,
        ("POST", "/admin/marketplace/carriers/:id/activate"): ca_activate,
        ("POST", "/admin/marketplace/carriers/:id/suspend"): ca_suspend,
        ("GET", "/admin/marketplace/carrier-vehicles"): ve_list,
        ("POST", "/admin/marketplace/carrier-vehicles"): ve_create,
        ("POST", "/admin/marketplace/carrier-vehicles/:id/verify"): ve_verify,
        ("POST", "/admin/marketplace/carrier-vehicles/:id/activate"): ve_activate,
        ("POST", "/admin/marketplace/carrier-vehicles/:id/status"): ve_status,
        ("GET", "/admin/marketplace/drivers"): dr_list,
        ("POST", "/admin/marketplace/drivers"): dr_create,
        ("POST", "/admin/marketplace/drivers/:id/verify"): dr_verify,
        ("POST", "/admin/marketplace/drivers/:id/activate"): dr_activate,
        ("GET", "/admin/marketplace/documents"): doc_list,
        ("POST", "/admin/marketplace/documents"): doc_upload,
        ("POST", "/admin/marketplace/documents/:id/review"): doc_review,
        ("POST", "/admin/marketplace/documents/:id/verify"): doc_verify,
        ("POST", "/admin/marketplace/documents/:id/reject"): doc_reject,
        ("POST", "/admin/marketplace/documents/:id/suspend"): doc_suspend,
        ("POST", "/admin/marketplace/documents/:id/renewal-required"): doc_renew,
        ("POST", "/admin/marketplace/documents/detect-expiry"): doc_expiry,
        ("POST", "/admin/marketplace/compliance/evaluate"): comp_eval,
        ("POST", "/admin/marketplace/compliance/override"): comp_override,
        ("GET", "/admin/marketplace/verification-cases"): case_list,
        ("POST", "/admin/marketplace/candidate-pool"): pool,
        ("GET", "/admin/marketplace/integrity"): integrity,
        ("GET", "/admin/marketplace/migration"): migration,
    }


ROUTES.update(_marketplace_routes())


def _marketplace_matching_routes():
    """Increment 3 — booking / pricing / matching / broadcast / offers / bidding / evaluation /
    selection / assignment. RBAC-gated; tenant-scoped; audited; SoD-enforced; PAYMENT-GATED (no trip
    activation); pricing snapshots immutable; hard denials not overridable by ranking."""
    import marketplace_matching as mm

    def bk_create(a, b, p): return {"id": mm.create_booking(_conn, a, int(b["shipper_id"]), b["cargo_code"], b["origin_zone"], b["dest_zone"], **{k: v for k, v in b.items() if k not in ("shipper_id", "cargo_code", "origin_zone", "dest_zone")})}
    def bk_list(a, b, p):   return {"bookings": mm.list_bookings(_conn, a, status=b.get("status"))}
    def bk_validate(a, b, p): return mm.validate_booking(_conn, a, int(p["id"]))
    def bk_vreq(a, b, p):
        core.require(a, "marketplace.booking.view"); return mm.vehicle_requirement(_conn, int(p["id"]))
    def bk_cancel(a, b, p): return mm.cancel_booking(_conn, a, int(p["id"]), b.get("party", "operations"), b.get("reason", ""))
    def pr_mode(a, b, p):   return mm.select_pricing_mode(_conn, a, int(p["id"]), override=b.get("override"), reason=b.get("reason"))
    def pr_price(a, b, p):  return mm.price_booking(_conn, a, int(p["id"]), vehicle_category=b.get("vehicle_category"))
    def pr_snap(a, b, p):   return mm.get_pricing_snapshot(_conn, a, int(p["id"]), client_view=b.get("client_view", False))
    def mt_candidates(a, b, p): return mm.generate_candidates(_conn, a, int(p["id"]))
    def bc_create(a, b, p): return mm.create_broadcast(_conn, a, int(p["id"]), wave=b.get("wave", 1))
    def of_submit(a, b, p): return mm.submit_offer(_conn, a, int(b["booking_id"]), int(b["carrier_id"]), b["amount"], vehicle_id=b.get("vehicle_id"), driver_id=b.get("driver_id"), **{k: v for k, v in b.items() if k not in ("booking_id", "carrier_id", "amount", "vehicle_id", "driver_id")})
    def of_list(a, b, p):   return {"offers": mm.list_offers(_conn, a, booking_id=b.get("booking_id"))}
    def of_withdraw(a, b, p): return mm.withdraw_offer(_conn, a, int(p["id"]))
    def of_evaluate(a, b, p): return mm.evaluate_offers(_conn, a, int(p["id"]))
    def of_select(a, b, p): return mm.select_offer(_conn, a, int(b["booking_id"]), int(b["offer_id"]), model=b.get("model", "MANAGED_SELECTION"))
    def as_create(a, b, p): return mm.create_assignment(_conn, a, int(b["booking_id"]))
    def as_list(a, b, p):   return {"assignments": mm.list_assignments(_conn, a, status=b.get("status"))}
    def as_approve(a, b, p): return mm.approve_assignment(_conn, a, int(p["id"]))
    def as_confirm(a, b, p): return mm.confirm_assignment(_conn, a, int(p["id"]), decision=b.get("decision", "accept"))
    def as_sub(a, b, p):    return mm.request_substitution(_conn, a, int(p["id"]), new_vehicle_id=b.get("vehicle_id"), new_driver_id=b.get("driver_id"))
    def queues(a, b, p):    return mm.marketplace_queues(_conn, a)
    def integrity(a, b, p): return mm.run_integrity(_conn, a)
    def migration(a, b, p):
        core.require(a, "marketplace.booking.view"); return mm.classify_existing(_conn)

    return {
        ("GET", "/admin/marketplace/bookings"): bk_list,
        ("POST", "/admin/marketplace/bookings"): bk_create,
        ("POST", "/admin/marketplace/bookings/:id/validate"): bk_validate,
        ("GET", "/admin/marketplace/bookings/:id/vehicle-requirement"): bk_vreq,
        ("POST", "/admin/marketplace/bookings/:id/cancel"): bk_cancel,
        ("POST", "/admin/marketplace/bookings/:id/pricing-mode"): pr_mode,
        ("POST", "/admin/marketplace/bookings/:id/price"): pr_price,
        ("GET", "/admin/marketplace/pricing-snapshots/:id"): pr_snap,
        ("POST", "/admin/marketplace/bookings/:id/candidates"): mt_candidates,
        ("POST", "/admin/marketplace/bookings/:id/broadcast"): bc_create,
        ("POST", "/admin/marketplace/offers"): of_submit,
        ("GET", "/admin/marketplace/offers"): of_list,
        ("POST", "/admin/marketplace/offers/:id/withdraw"): of_withdraw,
        ("POST", "/admin/marketplace/bookings/:id/evaluate-offers"): of_evaluate,
        ("POST", "/admin/marketplace/offers/select"): of_select,
        ("POST", "/admin/marketplace/assignments"): as_create,
        ("GET", "/admin/marketplace/assignments"): as_list,
        ("POST", "/admin/marketplace/assignments/:id/approve"): as_approve,
        ("POST", "/admin/marketplace/assignments/:id/confirm"): as_confirm,
        ("POST", "/admin/marketplace/assignments/:id/substitute"): as_sub,
        ("GET", "/admin/marketplace/queues"): queues,
        ("GET", "/admin/marketplace/matching-integrity"): integrity,
        ("GET", "/admin/marketplace/matching-migration"): migration,
    }


ROUTES.update(_marketplace_matching_routes())


def _marketplace_payment_routes():
    """Increment 4 — Protected Payment & Conditional Release. Provider-neutral; RBAC-gated; tenant-
    scoped; audited; SoD-enforced; idempotent; fail-closed (funds never move without protected evidence;
    live provider blocked). Amounts come from immutable assignment snapshots."""
    import marketplace_payments as mp

    def pr_create(a, b, p): return mp.create_payment_requirement(_conn, a, int(b["assignment_id"]), provider_name=b.get("provider", "MOCK"), idem_key=b.get("idem_key"))
    def pr_list(a, b, p):   return {"payment_requirements": mp.list_payment_requirements(_conn, a, status=b.get("status"))}
    def pr_instr(a, b, p):  return mp.funding_instructions(_conn, a, int(p["id"]))
    def fund_event(a, b, p): return mp.record_funding_event(_conn, a, int(p["id"]), scenario=b.get("scenario", "full"), idem_key=b.get("idem_key"))
    def fund_status(a, b, p):
        core.require(a, "marketplace.payment.view"); return mp.funding_status(_conn, int(p["id"]))
    def gate(a, b, p):      return mp.trip_activation_gate(_conn, a, int(p["id"]))
    def rp_publish(a, b, p): return mp.publish_release_policy(_conn, a, b["code"], b["release_model"], b["milestones"], **{k: v for k, v in b.items() if k not in ("code", "release_model", "milestones")})
    def milestone(a, b, p): return mp.submit_milestone(_conn, a, int(p["id"]), b["milestone_code"], source=b.get("source", "mock"), mock=b.get("mock", True))
    def rel_eval(a, b, p):  return mp.evaluate_release(_conn, a, int(p["id"]))
    def rel_create(a, b, p): return mp.create_release_instruction(_conn, a, int(p["id"]), idem_key=b.get("idem_key"))
    def rel_list(a, b, p):  return {"release_instructions": mp.list_release_instructions(_conn, a, status=b.get("status"))}
    def rel_approve(a, b, p): return mp.approve_release(_conn, a, int(p["id"]))
    def rel_submit(a, b, p): return mp.submit_release(_conn, a, int(p["id"]), scenario=b.get("scenario"))
    def payout_list(a, b, p): return {"payouts": mp.list_payouts(_conn, a, status=b.get("status"))}
    def disp_open(a, b, p): return mp.open_dispute(_conn, a, int(b["payment_requirement_id"]), b["dispute_type"], b["opener_party"], amount=b.get("amount"))
    def disp_list(a, b, p): return {"disputes": mp.list_disputes(_conn, a, status=b.get("status"))}
    def disp_resolve(a, b, p): return mp.resolve_dispute(_conn, a, int(p["id"]), b["outcome"], released=b.get("released", 0), refunded=b.get("refunded", 0), liability=b.get("liability"), findings=b.get("findings"))
    def refund_req(a, b, p): return mp.request_refund(_conn, a, int(b["payment_requirement_id"]), b["reason"], b["amount"], idem_key=b.get("idem_key"))
    def refund_list(a, b, p): return {"refunds": mp.list_refunds(_conn, a, status=b.get("status"))}
    def refund_approve(a, b, p): return mp.approve_refund(_conn, a, int(p["id"]))
    def refund_submit(a, b, p): return mp.submit_refund(_conn, a, int(p["id"]), scenario=b.get("scenario"))
    def replay(a, b, p):    return mp.replay_deadletter(_conn, a, int(p["id"]))
    def queues(a, b, p):    return mp.finance_queues(_conn, a)
    def integrity(a, b, p): return mp.run_integrity(_conn, a)
    def migration(a, b, p):
        core.require(a, "marketplace.payment.view"); return mp.classify_existing(_conn)
    def live(a, b, p):
        core.require(a, "marketplace.payment.view"); return mp.live_status(_conn, a)

    return {
        ("GET", "/admin/marketplace/payment-requirements"): pr_list,
        ("POST", "/admin/marketplace/payment-requirements"): pr_create,
        ("GET", "/admin/marketplace/payment-requirements/:id/funding-instructions"): pr_instr,
        ("POST", "/admin/marketplace/payment-requirements/:id/funding-event"): fund_event,
        ("GET", "/admin/marketplace/payment-requirements/:id/funding-status"): fund_status,
        ("GET", "/admin/marketplace/payment-requirements/:id/activation-gate"): gate,
        ("POST", "/admin/marketplace/release-policies"): rp_publish,
        ("POST", "/admin/marketplace/payment-requirements/:id/milestone"): milestone,
        ("GET", "/admin/marketplace/payment-requirements/:id/release-evaluation"): rel_eval,
        ("POST", "/admin/marketplace/payment-requirements/:id/release-instruction"): rel_create,
        ("GET", "/admin/marketplace/release-instructions"): rel_list,
        ("POST", "/admin/marketplace/release-instructions/:id/approve"): rel_approve,
        ("POST", "/admin/marketplace/release-instructions/:id/submit"): rel_submit,
        ("GET", "/admin/marketplace/payouts"): payout_list,
        ("POST", "/admin/marketplace/disputes"): disp_open,
        ("GET", "/admin/marketplace/disputes"): disp_list,
        ("POST", "/admin/marketplace/disputes/:id/resolve"): disp_resolve,
        ("POST", "/admin/marketplace/refunds"): refund_req,
        ("GET", "/admin/marketplace/refunds"): refund_list,
        ("POST", "/admin/marketplace/refunds/:id/approve"): refund_approve,
        ("POST", "/admin/marketplace/refunds/:id/submit"): refund_submit,
        ("POST", "/admin/marketplace/deadletter/:id/replay"): replay,
        ("GET", "/admin/marketplace/finance-queues"): queues,
        ("GET", "/admin/marketplace/finance-integrity"): integrity,
        ("GET", "/admin/marketplace/payment-migration"): migration,
        ("GET", "/admin/marketplace/protected-payment-live-status"): live,
    }


ROUTES.update(_marketplace_payment_routes())


def _marketplace_trip_routes():
    """Increment 5 (core) — trip execution / GPS / geofence / proof-of-delivery. RBAC-gated; tenant-
    scoped; audited. Activation is fail-closed on the Increment-4 protected-funding gate; delivery
    evidence bridges to Increment-4 release; live GPS providers are fail-closed."""
    import marketplace_trips as mt

    def tr_create(a, b, p): return mt.create_trip(_conn, a, int(b["assignment_id"]), gps_provider_name=b.get("gps_provider", "MOCK"), **{k: v for k, v in b.items() if k not in ("assignment_id", "gps_provider")})
    def tr_list(a, b, p):   return {"trips": mt.list_trips(_conn, a, status=b.get("status"))}
    def tr_activate(a, b, p): return mt.activate_trip(_conn, a, int(p["id"]))
    def tr_advance(a, b, p): return mt.advance_trip(_conn, a, int(p["id"]), b["to_status"], note=b.get("note"), gps=b.get("gps"))
    def tr_cancel(a, b, p): return mt.cancel_trip(_conn, a, int(p["id"]), b.get("reason", ""))
    def tr_timeline(a, b, p): return {"timeline": mt.trip_timeline(_conn, a, int(p["id"]))}
    def tr_eta(a, b, p):
        core.require(a, "marketplace.trip.view"); return mt.eta(_conn, int(p["id"]))
    def gps_ping(a, b, p):  return mt.record_gps_ping(_conn, a, int(p["id"]), progress=b.get("progress"), lat=b.get("lat"), lng=b.get("lng"))
    def gps_crumbs(a, b, p): return {"breadcrumb": mt.breadcrumb(_conn, a, int(p["id"]))}
    def gf_define(a, b, p): return {"id": mt.define_geofence(_conn, a, b["code"], b["kind"], b["center_lat"], b["center_lng"], radius_m=b.get("radius_m", 500), expected_by=b.get("expected_by"))}
    def gf_eval(a, b, p):   return mt.evaluate_geofence(_conn, a, int(b["trip_id"]), int(b["geofence_id"]))
    def pod_submit(a, b, p): return mt.submit_proof(_conn, a, int(p["id"]), b["kind"], evidence_types=b.get("evidence_types"), status=b.get("status", "SUBMITTED"), **{k: v for k, v in b.items() if k not in ("kind", "evidence_types", "status")})
    def deliver_accept(a, b, p): return mt.accept_delivery(_conn, a, int(p["id"]))
    def exc_open(a, b, p):  return mt.open_exception(_conn, a, int(b["trip_id"]), b["exception_type"], severity=b.get("severity", "MEDIUM"), description=b.get("description"))
    def exc_list(a, b, p):  return {"exceptions": mt.list_exceptions(_conn, a, status=b.get("status"))}
    def exc_resolve(a, b, p): return mt.resolve_exception(_conn, a, int(p["id"]), b["resolution"])
    def dash(a, b, p):      return mt.operations_dashboard(_conn, a)
    def integrity(a, b, p): return mt.run_integrity(_conn, a)
    def migration(a, b, p):
        core.require(a, "marketplace.trip.view"); return mt.classify_existing(_conn)
    def gps_live(a, b, p):
        core.require(a, "marketplace.trip.view"); return mt.gps_live_status()

    return {
        ("GET", "/admin/marketplace/trips"): tr_list,
        ("POST", "/admin/marketplace/trips"): tr_create,
        ("POST", "/admin/marketplace/trips/:id/activate"): tr_activate,
        ("POST", "/admin/marketplace/trips/:id/advance"): tr_advance,
        ("POST", "/admin/marketplace/trips/:id/cancel"): tr_cancel,
        ("GET", "/admin/marketplace/trips/:id/timeline"): tr_timeline,
        ("GET", "/admin/marketplace/trips/:id/eta"): tr_eta,
        ("POST", "/admin/marketplace/trips/:id/gps-ping"): gps_ping,
        ("GET", "/admin/marketplace/trips/:id/breadcrumb"): gps_crumbs,
        ("POST", "/admin/marketplace/geofences"): gf_define,
        ("POST", "/admin/marketplace/geofences/evaluate"): gf_eval,
        ("POST", "/admin/marketplace/trips/:id/proof"): pod_submit,
        ("POST", "/admin/marketplace/trips/:id/accept-delivery"): deliver_accept,
        ("POST", "/admin/marketplace/trip-exceptions"): exc_open,
        ("GET", "/admin/marketplace/trip-exceptions"): exc_list,
        ("POST", "/admin/marketplace/trip-exceptions/:id/resolve"): exc_resolve,
        ("GET", "/admin/marketplace/operations-dashboard"): dash,
        ("GET", "/admin/marketplace/trip-integrity"): integrity,
        ("GET", "/admin/marketplace/trip-migration"): migration,
        ("GET", "/admin/marketplace/gps-live-status"): gps_live,
    }


ROUTES.update(_marketplace_trip_routes())


def _samantha_bd_routes():
    """Samantha — AI Business Development Manager. Governed BD pipeline across both marketplace sides
    (demand enterprise shippers + supply carriers): add -> qualify -> draft -> human-approve (SoD) ->
    send. RBAC-gated, tenant-scoped, audited; sends fail closed with no messaging provider connected."""
    import samantha_bd as sb

    def bd_add(a, b, p):      return sb.add_prospect(_conn, a, b)
    def bd_list(a, b, p):     return {"prospects": sb.list_prospects(_conn, a, side=b.get("side"), status=b.get("status"))}
    def bd_qualify(a, b, p):  return sb.qualify(_conn, a, int(p["id"]))
    def bd_draft(a, b, p):    return sb.draft_outreach(_conn, a, int(p["id"]), channel=b.get("channel", "email"))
    def bd_approve(a, b, p):  return sb.approve_outreach(_conn, a, int(p["id"]))
    def bd_reject(a, b, p):   return sb.reject_outreach(_conn, a, int(p["id"]), reason=b.get("reason"))
    def bd_send(a, b, p):     return sb.send_outreach(_conn, a, int(p["id"]))
    def bd_playbooks(a, b, p): return sb.playbooks(a)
    def bd_summary(a, b, p):  return sb.pipeline_summary(_conn, a)

    return {
        ("GET", "/samantha/prospects"): bd_list,
        ("POST", "/samantha/prospects"): bd_add,
        ("POST", "/samantha/prospects/:id/qualify"): bd_qualify,
        ("POST", "/samantha/prospects/:id/draft"): bd_draft,
        ("POST", "/samantha/outreach/:id/approve"): bd_approve,
        ("POST", "/samantha/outreach/:id/reject"): bd_reject,
        ("POST", "/samantha/outreach/:id/send"): bd_send,
        ("GET", "/samantha/playbooks"): bd_playbooks,
        ("GET", "/samantha/summary"): bd_summary,
    }


ROUTES.update(_samantha_bd_routes())


def _marketplace_trust_routes():
    import marketplace_trust as mt

    def kyb_submit(a, b, p):   return {"id": mt.submit_kyb(_conn, a, b["subject_type"], int(b["subject_id"]),
                                       b["authority"], b.get("registration_number"), b.get("registered_name"),
                                       b.get("scope"), b.get("issue_date"), b.get("expiry_date"), b.get("evidence"))}
    def kyb_check(a, b, p):    return mt.check_kyb(_conn, a, int(p["id"]))
    def kyb_verify(a, b, p):   return {"decision": mt.verify_kyb(_conn, a, int(p["id"]), b["decision"],
                                       b.get("source"), b.get("evidence"), b.get("condition"), b.get("reason"))}
    def kyb_suspend(a, b, p):  return {"status": mt.suspend_kyb(_conn, a, int(p["id"]), b.get("reason", ""))}
    def kyb_revoke(a, b, p):   return {"status": mt.revoke_kyb(_conn, a, int(p["id"]), b.get("reason", ""))}
    def kyb_list(a, b, p):     return {"profiles": mt.list_kyb(_conn, a, b.get("subject_type"), b.get("subject_id"))}
    def kyb_expiry(a, b, p):   core.require(a, "marketplace.kyb.manage"); return mt.expire_due_kyb(_conn)
    def fraud_raise(a, b, p):  return {"id": mt.raise_fraud_flag(_conn, a, b["subject_type"], int(b["subject_id"]),
                                       b["indicator"], b["risk_level"], b.get("detail"))}
    def fraud_clear(a, b, p):  mt.clear_fraud_flag(_conn, a, int(p["id"]), b.get("reason", "")); return {"ok": True}
    def fraud_eval(a, b, p):   core.require(a, "marketplace.fraud.view"); return mt.evaluate_fraud(_conn, b["subject_type"], int(b["subject_id"]))
    def fraud_list(a, b, p):   return {"flags": mt.list_fraud_flags(_conn, a, b.get("status", "OPEN"))}
    def trust_of(a, b, p):     core.require(a, "marketplace.trust.view"); return mt.trust_score(_conn, int(p["id"]))
    def eligibility(a, b, p):  return mt.assess_eligibility(_conn, a, int(b["carrier_id"]),
                                       b.get("vehicle_id"), b.get("driver_id"))
    def integrity(a, b, p):    core.require(a, "marketplace.kyb.view"); return mt.run_integrity(_conn)

    return {
        ("POST", "/admin/marketplace/kyb"): kyb_submit,
        ("POST", "/admin/marketplace/kyb/:id/check"): kyb_check,
        ("POST", "/admin/marketplace/kyb/:id/verify"): kyb_verify,
        ("POST", "/admin/marketplace/kyb/:id/suspend"): kyb_suspend,
        ("POST", "/admin/marketplace/kyb/:id/revoke"): kyb_revoke,
        ("POST", "/admin/marketplace/kyb/search"): kyb_list,
        ("POST", "/admin/marketplace/kyb/expiry-scan"): kyb_expiry,
        ("POST", "/admin/marketplace/fraud-flags"): fraud_raise,
        ("POST", "/admin/marketplace/fraud-flags/:id/clear"): fraud_clear,
        ("POST", "/admin/marketplace/fraud/evaluate"): fraud_eval,
        ("POST", "/admin/marketplace/fraud-flags/search"): fraud_list,
        ("GET", "/admin/marketplace/trust-score/:id"): trust_of,
        ("POST", "/admin/marketplace/trust/eligibility"): eligibility,
        ("GET", "/admin/marketplace/trust-integrity"): integrity,
    }


def _marketplace_closure_routes():
    import marketplace_trust_closure as tc

    def qual_record(a, b, p): return {"id": tc.record_qualification(_conn, a, int(b["driver_id"]),
                                      b["equipment_type"], b["qualification_type"], b.get("certificate_number"),
                                      b.get("issuer"), b.get("issued_at"), b.get("expires_at"), b.get("evidence"))}
    def qual_verify(a, b, p): return {"decision": tc.verify_qualification(_conn, a, int(p["id"]),
                                      b["decision"], b.get("source"), b.get("evidence"))}
    def driver_gate(a, b, p): core.require(a, "marketplace.driver.qualify"); return tc.driver_assignment_gate(
                                      _conn, int(b["driver_id"]), b.get("vehicle_id"), b.get("equipment_type"))
    def veh_record(a, b, p):  return {"id": tc.record_vehicle_legality(_conn, a, int(b["vehicle_id"]),
                                      **{k: v for k, v in b.items() if k != "vehicle_id"})}
    def veh_verify(a, b, p):  return {"decision": tc.verify_vehicle_legality(_conn, a, int(p["id"]),
                                      b["decision"], b.get("source"))}
    def veh_gate(a, b, p):    core.require(a, "marketplace.vehicle.legality"); return tc.vehicle_legality_gate(
                                      _conn, int(b["vehicle_id"]), b.get("required_capacity_kg"))
    def payout_submit(a, b, p): return {"id": tc.submit_payout_account(_conn, a, int(b["carrier_id"]),
                                      b.get("beneficiary_name"), b.get("entity_name"), b.get("provider_reference"),
                                      b.get("account_number"), b.get("cooling_hours"))}
    def payout_approve(a, b, p): return {"status": tc.approve_payout_account(_conn, a, int(p["id"]),
                                      b.get("beneficiary_verified", True), b.get("mfa_ok", False))}
    def payout_check(a, b, p):  core.require(a, "marketplace.payout.manage"); return tc.payout_allowed(
                                      _conn, int(b["payout_account_id"]), b.get("amount", 0))
    def disp_open(a, b, p):   return {"id": tc.open_dispute(_conn, a, int(b["booking_id"]), int(b["carrier_id"]),
                                      b.get("amount_disputed"), b.get("reason"), b.get("trip_id"),
                                      b.get("payment_requirement_id"), b.get("client_ref"))}
    def disp_advance(a, b, p): return {"status": tc.advance_dispute(_conn, a, int(p["id"]), b["to_status"],
                                      b.get("evidence"), b.get("reviewer"))}
    def disp_resolve(a, b, p): return {"outcome": tc.resolve_dispute(_conn, a, int(p["id"]), b["outcome"],
                                      b.get("decision_reason"), b.get("financial_outcome"))}
    def claim_open(a, b, p):  return {"id": tc.open_claim(_conn, a, b["claim_type"], b.get("claimant"),
                                      b.get("trip_id"), b.get("carrier_id"), b.get("driver_id"), b.get("vehicle_id"),
                                      b.get("incident_ref"), b.get("claimed_amount"), b.get("insurer"),
                                      b.get("policy_reference"), b.get("evidence"))}
    def claim_advance(a, b, p): return {"status": tc.advance_claim(_conn, a, int(p["id"]), b["to_status"],
                                      b.get("approved_amount"), b.get("settlement"), b.get("reserve"))}
    def claim_list(a, b, p):  core.require(a, "marketplace.claim.view"); return {"claims": _rows(_conn.execute(
                                      "SELECT * FROM mkt_claims" + tenant.predicate(a)[0] + " ORDER BY id DESC",
                                      tenant.predicate(a)[1]).fetchall())}
    def disp_list(a, b, p):   core.require(a, "marketplace.dispute.manage"); return {"disputes": _rows(_conn.execute(
                                      "SELECT * FROM mkt_trust_disputes" + tenant.predicate(a)[0] + " ORDER BY id DESC",
                                      tenant.predicate(a)[1]).fetchall())}
    def payout_list(a, b, p): core.require(a, "marketplace.payout.approve"); return {"accounts": _rows(_conn.execute(
                                      "SELECT id,carrier_id,beneficiary_name,entity_name,account_masked,status,"
                                      "verification_status,cooling_until FROM mkt_payout_accounts" +
                                      tenant.predicate(a)[0] + " ORDER BY id DESC", tenant.predicate(a)[1]).fetchall())}
    def risk_limit(a, b, p):  core.require(a, "marketplace.trust.view"); return tc.carrier_risk_limit(_conn, int(p["id"]))
    def rel_gate(a, b, p):    core.require(a, "marketplace.trust.view"); return tc.release_gate(_conn,
                                      int(b["booking_id"]), int(b["carrier_id"]),
                                      funding_confirmed=b.get("funding_confirmed", False),
                                      funds_protected=b.get("funds_protected", False),
                                      milestone_verified=b.get("milestone_verified", False),
                                      pod_ok=b.get("pod_ok", False), payout_account_id=b.get("payout_account_id"),
                                      job_value=b.get("job_value"), approvals_complete=b.get("approvals_complete", True))
    def integrity2(a, b, p):  core.require(a, "marketplace.payout.approve"); return tc.run_integrity(_conn)
    def settlement_integrity(a, b, p):
        core.require(a, "marketplace.payment.view") if core.can(a, "marketplace.payment.view") else core.require(a, "marketplace.trust.view")
        rows = _rows(_conn.execute(
            "SELECT id,carrier_id,gross_value,carrier_amount,platform_fee,payment_fee,tax,"
            "protected_amount_required,funded_amount,released_amount,refunded_amount,status"
            " FROM mkt_payment_requirements" + tenant.predicate(a)[0] + " ORDER BY id DESC",
            tenant.predicate(a)[1]).fetchall())
        out, all_balanced = [], True
        for r in rows:
            funded = r["funded_amount"] or 0
            released = r["released_amount"] or 0
            refunded = r["refunded_amount"] or 0
            fees = (r["platform_fee"] or 0) + (r["payment_fee"] or 0)
            remaining = max(0.0, round(funded - released - refunded - fees, 2))
            rec = tc.reconcile_ledger(funded, released, refunded, remaining, fees)
            all_balanced = all_balanced and rec["balanced"]
            out.append({"id": r["id"], "carrier_id": r["carrier_id"], "funded": funded,
                        "protected": r["protected_amount_required"], "released": released,
                        "refunded": refunded, "fees": fees, "carrier_payable": r["carrier_amount"],
                        "remaining_protected": remaining, "difference": rec["difference"],
                        "balanced": rec["balanced"], "status": r["status"]})
        return {"requirements": out, "all_balanced": all_balanced,
                "note": "difference must be 0 before a settlement can close"}

    return {
        ("POST", "/admin/marketplace/qualifications"): qual_record,
        ("POST", "/admin/marketplace/qualifications/:id/verify"): qual_verify,
        ("POST", "/admin/marketplace/driver-gate"): driver_gate,
        ("POST", "/admin/marketplace/vehicle-legality"): veh_record,
        ("POST", "/admin/marketplace/vehicle-legality/:id/verify"): veh_verify,
        ("POST", "/admin/marketplace/vehicle-gate"): veh_gate,
        ("POST", "/admin/marketplace/payout-accounts"): payout_submit,
        ("POST", "/admin/marketplace/payout-accounts/:id/approve"): payout_approve,
        ("POST", "/admin/marketplace/payout-accounts/search"): payout_list,
        ("POST", "/admin/marketplace/payout-check"): payout_check,
        ("POST", "/admin/marketplace/trust-disputes"): disp_open,
        ("POST", "/admin/marketplace/trust-disputes/:id/advance"): disp_advance,
        ("POST", "/admin/marketplace/trust-disputes/:id/resolve"): disp_resolve,
        ("POST", "/admin/marketplace/trust-disputes/search"): disp_list,
        ("POST", "/admin/marketplace/claims"): claim_open,
        ("POST", "/admin/marketplace/claims/:id/advance"): claim_advance,
        ("POST", "/admin/marketplace/claims/search"): claim_list,
        ("GET", "/admin/marketplace/carrier-risk-limit/:id"): risk_limit,
        ("POST", "/admin/marketplace/release-gate"): rel_gate,
        ("GET", "/admin/marketplace/payout-integrity"): integrity2,
        ("GET", "/admin/marketplace/settlement-integrity"): settlement_integrity,
    }


ROUTES.update(_marketplace_trust_routes())
ROUTES.update(_marketplace_closure_routes())


def _protected_payment_routes():
    import protected_payment as pp

    def pp_create(a, b, p):   return {"id": pp.create_transaction(_conn, a, booking_id=int(b["booking_id"]),
                                      carrier_id=int(b["carrier_id"]), contract_amount=b["contract_amount"],
                                      protected_amount=b.get("protected_amount", b["contract_amount"]),
                                      platform_fee=b.get("platform_fee", 0), provider_fee=b.get("provider_fee", 0),
                                      tax=b.get("tax", 0), quotation_id=b.get("quotation_id"), job_id=b.get("job_id"),
                                      client_ref=b.get("client_ref"), currency=b.get("currency", "PHP"),
                                      funding_deadline=b.get("funding_deadline"), dispute_policy=b.get("dispute_policy"),
                                      milestone_plan=b.get("milestone_plan"))}
    def pp_transition(a, b, p): return {"state": pp.transition(_conn, a, int(p["id"]), b["to_state"],
                                      reason=b.get("reason"), payout_account_id=b.get("payout_account_id"),
                                      job_value=b.get("job_value"), milestone_verified=b.get("milestone_verified"),
                                      pod_ok=b.get("pod_ok"), approvals_complete=b.get("approvals_complete", True))}
    def pp_get(a, b, p):      return pp.get_transaction(_conn, a, int(p["id"]))
    def pp_ledger(a, b, p):   return {"id": pp.append_ledger(_conn, a, int(p["id"]), b["event"],
                                      b["amount"], b.get("reason"), b.get("reverses_entry_id"))}
    def pp_reconcile(a, b, p):
        core.require(a, "marketplace.payment.reconcile") if core.can(a, "marketplace.payment.reconcile") else core.require(a, "marketplace.trust.view")
        return pp.reconcile(_conn, int(p["id"]), actor=a)
    def pp_daily(a, b, p):    return pp.daily_reconciliation(_conn, a)
    def pp_queues(a, b, p):   return pp.finance_queues(_conn, a)
    def pp_integrity(a, b, p): core.require(a, "marketplace.payment.view") if core.can(a, "marketplace.payment.view") else core.require(a, "marketplace.trust.view"); return pp.run_integrity(_conn)
    def pp_customer(a, b, p):  return pp.customer_view(_conn, a, int(p["id"]))
    def pp_carrier(a, b, p):   return pp.carrier_settlement(_conn, a, int(p["id"]))
    def pp_metrics(a, b, p):   return pp.metrics(_conn, a)
    def pp_certify(a, b, p):
        core.require(a, "marketplace.payment.manage") if core.can(a, "marketplace.payment.manage") else core.require(a, "marketplace.trust.view")
        return pp.certify_provider(pp.provider(b.get("provider", "MOCK")))

    return {
        ("POST", "/admin/marketplace/protected-payments"): pp_create,
        ("POST", "/admin/marketplace/protected-payments/:id/transition"): pp_transition,
        ("GET", "/admin/marketplace/protected-payments/:id"): pp_get,
        ("POST", "/admin/marketplace/protected-payments/:id/ledger"): pp_ledger,
        ("GET", "/admin/marketplace/protected-payments/:id/reconcile"): pp_reconcile,
        ("GET", "/admin/marketplace/protected-payments-daily-reconciliation"): pp_daily,
        ("GET", "/admin/marketplace/protected-payments-queues"): pp_queues,
        ("GET", "/admin/marketplace/protected-payments-integrity"): pp_integrity,
        ("GET", "/admin/marketplace/protected-payments/:id/customer-view"): pp_customer,
        ("GET", "/admin/marketplace/protected-payments/:id/carrier-settlement"): pp_carrier,
        ("GET", "/admin/marketplace/protected-payments-metrics"): pp_metrics,
        ("POST", "/admin/marketplace/protected-payments-provider-certify"): pp_certify,
    }


ROUTES.update(_protected_payment_routes())


def _ltfrb_routes():
    import ltfrb

    def lt_record(a, b, p):    return {"id": ltfrb.record_authority(_conn, a, int(b["carrier_id"]),
                                      cpc_number=b.get("cpc_number"), case_reference=b.get("case_reference"),
                                      area_of_operation=b.get("area_of_operation"), authorized_units=b.get("authorized_units"),
                                      port_authority=b.get("port_authority"), special_permits=b.get("special_permits"),
                                      garage_evidence=b.get("garage_evidence"), hauling_contract_evidence=b.get("hauling_contract_evidence"),
                                      issue_date=b.get("issue_date"), expiry_date=b.get("expiry_date"))}
    def lt_check(a, b, p):     return ltfrb.check_authority(_conn, a, int(p["id"]))
    def lt_verify(a, b, p):    return {"decision": ltfrb.verify_authority(_conn, a, int(p["id"]),
                                      b["decision"], b.get("source"), b.get("evidence"))}
    def lt_carrier_gate(a, b, p): core.require(a, "marketplace.ltfrb.view"); return ltfrb.carrier_authority_gate(_conn, int(p["carrier_id"]))
    def lt_assign_gate(a, b, p):  core.require(a, "marketplace.ltfrb.view"); return ltfrb.assignment_authority_gate(
                                      _conn, int(p["carrier_id"]), b.get("vehicle_plate"), b.get("area"))
    def lt_summary(a, b, p):   return ltfrb.regulatory_summary(_conn, a)
    def lt_expiring(a, b, p):  return {"expiring": ltfrb.expiring_cpcs(_conn, a)}
    def lt_pending(a, b, p):   return {"pending": ltfrb.pending_verification(_conn, a)}

    return {
        ("POST", "/admin/marketplace/ltfrb/authorities"): lt_record,
        ("POST", "/admin/marketplace/ltfrb/authorities/:id/check"): lt_check,
        ("POST", "/admin/marketplace/ltfrb/authorities/:id/verify"): lt_verify,
        ("GET", "/admin/marketplace/ltfrb/carriers/:carrier_id/gate"): lt_carrier_gate,
        ("POST", "/admin/marketplace/ltfrb/carriers/:carrier_id/assignment-gate"): lt_assign_gate,
        ("GET", "/admin/marketplace/regulatory-summary"): lt_summary,
        ("GET", "/admin/marketplace/ltfrb/expiring"): lt_expiring,
        ("GET", "/admin/marketplace/ltfrb/pending-verification"): lt_pending,
    }


ROUTES.update(_ltfrb_routes())


def _public_booking_routes():
    import public_booking as pb
    import industrial_projects as industrial
    import public_assistant as assistant

    def assistant_message(a, b, p):
        return assistant.respond(_conn, b)

    def pb_submit(a, b, p):
        body = dict(b or {})
        body["_client_disclosure_required"] = True
        return pb.submit(_conn, body)                                  # public acknowledgement is server-enforced
    def pb_recommend(a, b, p): return pb.recommend_vehicles(_conn, b)
    def pb_estimate(a, b, p): return pb.preview_estimate(_conn, b)
    def pb_track(a, b, p):   return pb.track(_conn, p["token"])
    def pb_queue(a, b, p):   return pb.admin_queue(_conn, a)
    def pb_review(a, b, p):  return pb.review(_conn, a, int(p["id"]), b["action"],
                                              note=b.get("note"), quote_amount=b.get("quote_amount"))
    def pb_levels(a, b, p):  return pb.service_levels_catalog(b.get("service_class") if b else None)
    def pb_bulk(a, b, p):    return pb.submit_bulk(_conn, a, b.get("rows"))
    def project_control(a, b, p): return industrial.get_project_control(_conn, a, int(p["id"]))
    def survey_schedule(a, b, p): return industrial.schedule_survey(
        _conn, a, int(p["id"]), b.get("scheduled_at"), b.get("assigned_surveyor"))
    def survey_complete(a, b, p): return industrial.complete_survey(
        _conn, a, int(p["id"]), measurements=b.get("measurements"), findings=b.get("findings"),
        evidence_refs=b.get("evidence_refs"), access_conditions=b.get("access_conditions"),
        ground_conditions=b.get("ground_conditions"), clearances=b.get("clearances"),
        hazards=b.get("hazards"), power_lines=b.get("power_lines", False),
        required_resources=b.get("required_resources"))
    def survey_approve(a, b, p): return industrial.approve_survey(
        _conn, a, int(p["id"]), b.get("decision"), note=b.get("note"),
        override_reason=b.get("override_reason"))
    def specialized_create(a, b, p): return {"id": industrial.register_specialized_resource(
        _conn, a, code=b.get("code"), name=b.get("name"), resource_type=b.get("resource_type"),
        carrier_id=b.get("carrier_id"), capacity_kg=b.get("capacity_kg"),
        service_areas=b.get("service_areas"), specifications=b.get("specifications"),
        certification_expiry=b.get("certification_expiry"),
        inspection_valid_until=b.get("inspection_valid_until"))}
    def specialized_verify(a, b, p): return {"status": industrial.verify_specialized_resource(
        _conn, a, int(p["id"]), b.get("decision"), b.get("source"),
        maintenance_status=b.get("maintenance_status", "SERVICEABLE"))}
    def package_reserve(a, b, p): return industrial.reserve_resource_package(
        _conn, a, int(p["id"]), start_at=b.get("start_at"), end_at=b.get("end_at"),
        items=b.get("items"), control_evidence=b.get("control_evidence"))
    def package_approve(a, b, p): return industrial.approve_resource_plan(
        _conn, a, int(p["id"]), note=b.get("note"))

    import public_provider as pp2
    import public_driver as pd

    def prov_submit(a, b, p):   return pp2.submit(_conn, b)              # public provider self-registration -> contact-code challenge
    def prov_verify(a, b, p):   return pp2.verify(_conn, b)             # verify one-time code -> activate login + session token
    def prov_resend(a, b, p):   return pp2.resend(_conn, b)             # re-issue a one-time contact code
    def prov_variants(a, b, p): return pp2.variants(_conn)              # public taxonomy for the reg UI
    def prov_classify(a, b, p): return pp2.classify_preview(_conn, b.get("specs", b))   # public classify preview
    def driver_submit(a, b, p): return pd.submit(_conn, b)
    def driver_verify(a, b, p): return pd.verify(_conn, b)
    def driver_resend(a, b, p): return pd.resend(_conn, b)
    def driver_queue(a, b, p): return pd.list_applications(_conn, a, b.get("status"))
    def driver_sponsor(a, b, p): return pd.sponsor(_conn, a, int(p["id"]), int(b["carrier_id"]))

    return {
        ("POST", "/public/assistant/message"): assistant_message,
        ("POST", "/public/bookings"): pb_submit,
        ("POST", "/public/bookings/vehicle-recommendations"): pb_recommend,
        ("POST", "/public/bookings/estimate"): pb_estimate,
        ("GET", "/public/bookings/track/:token"): pb_track,
        ("GET", "/public/service-levels"): pb_levels,
        ("GET", "/admin/marketplace/public-booking-queue"): pb_queue,
        ("POST", "/admin/marketplace/public-bookings/:id/review"): pb_review,
        ("POST", "/admin/marketplace/public-bookings/bulk"): pb_bulk,
        ("GET", "/admin/marketplace/industrial/bookings/:id"): project_control,
        ("POST", "/admin/marketplace/industrial/bookings/:id/surveys"): survey_schedule,
        ("POST", "/admin/marketplace/industrial/surveys/:id/complete"): survey_complete,
        ("POST", "/admin/marketplace/industrial/surveys/:id/approve"): survey_approve,
        ("POST", "/admin/marketplace/industrial/resources"): specialized_create,
        ("POST", "/admin/marketplace/industrial/resources/:id/verify"): specialized_verify,
        ("POST", "/admin/marketplace/industrial/bookings/:id/resource-plans/reserve"): package_reserve,
        ("POST", "/admin/marketplace/industrial/resource-plans/:id/approve"): package_approve,
        ("POST", "/public/providers"): prov_submit,
        ("POST", "/public/providers/verify"): prov_verify,
        ("POST", "/public/providers/resend"): prov_resend,
        ("GET", "/public/vehicle-variants"): prov_variants,
        ("POST", "/public/fleet/classify"): prov_classify,
        ("POST", "/public/drivers"): driver_submit,
        ("POST", "/public/drivers/verify"): driver_verify,
        ("POST", "/public/drivers/resend"): driver_resend,
        ("GET", "/admin/marketplace/public-driver-applications"): driver_queue,
        ("POST", "/admin/marketplace/public-driver-applications/:id/sponsor"): driver_sponsor,
    }


ROUTES.update(_public_booking_routes())


def _payment_gateway_routes():
    """Licensed provider edge. Public routes use only opaque booking tokens; provider webhooks are
    authenticated by the Xendit callback token and then verified server-to-server."""
    import payment_gateway as pg
    import platform_fee_settlement as pfs

    def channels(a, b, p): return pg.available_channels(_conn)
    def accept(a, b, p): return pg.accept_final_quote(_conn, p["token"], b.get("idempotency_key"))
    def create(a, b, p): return pg.create_payment_session(
        _conn, p["token"], b.get("channel"), b.get("idempotency_key"))
    def status(a, b, p): return pg.latest_status(_conn, p["token"])
    def refresh(a, b, p):
        latest = pg.latest_status(_conn, p["token"])
        if not latest.get("transaction_id"):
            return latest
        return pg.refresh_transaction(_conn, int(latest["transaction_id"]))
    def webhook(a, b, p):
        token = b.pop("_xendit_callback_token", None)
        return pg.process_webhook(_conn, token, b)
    def certify(a, b, p): return pg.certify_channel(
        _conn, a, b["channel"], b["environment"], b.get("tests", {}), b.get("notes"),
        b.get("evidence"))
    def reconcile(a, b, p): return pg.reconcile_daily(_conn, a)
    def readiness(a, b, p): return pg.security_readiness(_conn, a)
    def refund(a, b, p): return pg.request_refund(
        _conn, a, int(p["id"]), b["amount"], b.get("reason", "OTHERS"), b.get("idempotency_key"))
    def manual_open(a, b, p): return pg.open_manual_review(
        _conn, a, int(b["booking_id"]), b["amount"], b["reason"],
        b.get("bank_reference"), b.get("supporting_document"))
    def manual_approve(a, b, p): return pg.approve_manual_review(
        _conn, a, int(p["id"]), b["official_record_reference"], b["reason"])
    def fee_list(a, b, p): return {"settlements": pfs.list_settlements(_conn, a)}
    def fee_sync(a, b, p): return pfs.sync_transfer(_conn, a, int(p["id"]))
    def fee_retry(a, b, p):
        return pfs.attempt_transfer(_conn, int(p["id"]), actor=a)

    return {
        ("GET", "/public/payments/channels"): channels,
        ("POST", "/public/bookings/:token/accept-quote"): accept,
        ("POST", "/public/bookings/:token/payments"): create,
        ("GET", "/public/bookings/:token/payments/status"): status,
        ("POST", "/public/bookings/:token/payments/refresh"): refresh,
        ("POST", "/webhooks/xendit/payments"): webhook,
        ("POST", "/admin/payments/channels/certify"): certify,
        ("POST", "/admin/payments/reconcile"): reconcile,
        ("GET", "/admin/payments/security-readiness"): readiness,
        ("POST", "/admin/payments/transactions/:id/refund"): refund,
        ("POST", "/admin/payments/manual-reviews"): manual_open,
        ("POST", "/admin/payments/manual-reviews/:id/approve"): manual_approve,
        ("GET", "/admin/payments/administration-fees"): fee_list,
        ("POST", "/admin/payments/administration-fees/:id/sync"): fee_sync,
        ("POST", "/admin/payments/administration-fees/:id/retry"): fee_retry,
    }


ROUTES.update(_payment_gateway_routes())

# Basic per-IP rate limiters for public (unauthenticated) endpoints.  Assistant
# traffic has its own bucket so exploratory chat cannot consume the booking or
# registration submission allowance.
_PUBLIC_HITS = {}
_ASSISTANT_HITS = {}
_PUBLIC_RATE_MAX = int(os.environ.get("LIFTHAUL_PUBLIC_RATE_MAX", "20") or "20")
_PUBLIC_RATE_WINDOW = int(os.environ.get("LIFTHAUL_PUBLIC_RATE_WINDOW", "60") or "60")
_ASSISTANT_RATE_MAX = int(os.environ.get("LIFTHAUL_ASSISTANT_RATE_MAX", "12") or "12")
_ASSISTANT_RATE_WINDOW = int(os.environ.get("LIFTHAUL_ASSISTANT_RATE_WINDOW", "60") or "60")
_PUBLIC_RATE_LOCK = threading.Lock()
_ASSISTANT_RATE_LOCK = threading.Lock()


def _rate_ok(hits, lock, ip, limit, window):
    now = time.time()
    cutoff = now - window
    with lock:
        q = hits.setdefault(ip, [])
        while q and q[0] < cutoff:
            q.pop(0)
        if len(q) >= limit:
            return False
        q.append(now)
        # Bound memory when a public endpoint is scanned from many one-off IPs.
        if len(hits) > 10000:
            stale = [addr for addr, requests in hits.items()
                     if not requests or requests[-1] < cutoff]
            for addr in stale:
                hits.pop(addr, None)
        return True


def _public_rate_ok(ip):
    return _rate_ok(_PUBLIC_HITS, _PUBLIC_RATE_LOCK, ip,
                    _PUBLIC_RATE_MAX, _PUBLIC_RATE_WINDOW)


def _assistant_rate_ok(ip):
    return _rate_ok(_ASSISTANT_HITS, _ASSISTANT_RATE_LOCK, ip,
                    _ASSISTANT_RATE_MAX, _ASSISTANT_RATE_WINDOW)


def _client_ip(handler):
    """Resolve the rate-limit identity without blindly trusting spoofable headers.

    Production proxies may be trusted explicitly with LIFTHAUL_TRUST_PROXY=1.
    Invalid forwarded values fail closed to the direct peer address.
    """
    peer = handler.client_address[0] if handler.client_address else "?"
    if os.environ.get("LIFTHAUL_TRUST_PROXY") != "1":
        return peer
    forwarded = handler.headers.get("X-Forwarded-For", "").split(",", 1)[0].strip()
    if not forwarded:
        return peer
    try:
        return str(ipaddress.ip_address(forwarded))
    except ValueError:
        return peer


# Platform Control -> Integrations: B2B Developer Portal (admin) + /api/v1 gateway (API-key auth).
def _dev_portal_routes():
    import api_platform as ap

    def c_create(a, b, p): return ap.create_client(_conn, a, b["name"], b.get("scopes", []),
                                                    b.get("environment", "SANDBOX"), b.get("rate_per_min", 120),
                                                    b.get("rate_per_day", 20000), b.get("ip_allowlist"))
    def c_list(a, b, p):   return ap.list_clients(_conn, a)
    def c_revoke(a, b, p): return ap.revoke_client(_conn, a, int(p["id"]))
    def c_rotate(a, b, p): return ap.rotate_secret(_conn, a, int(p["id"]))
    def c_prod(a, b, p):   return ap.approve_production(_conn, a, int(p["id"]))
    def w_create(a, b, p): return ap.create_webhook(_conn, a, b["url"], b.get("events", []), b.get("client_ref"))
    def w_list(a, b, p):   return ap.list_webhooks(_conn, a)
    def w_rotate(a, b, p): return ap.rotate_webhook_secret(_conn, a, int(p["id"]))
    def w_disable(a, b, p): return ap.disable_webhook(_conn, a, int(p["id"]))
    def d_list(a, b, p):   return ap.list_deliveries(_conn, a)
    def d_replay(a, b, p): return ap.replay_delivery(_conn, a, int(p["id"]))
    def d_run(a, b, p):    core.require(a, "integration.profile.manage"); return ap.deliver_pending(_conn)
    def cat(a, b, p):      return ap.catalog(_conn, a)
    return {
        ("POST", "/admin/integrations/api-clients"): c_create,
        ("GET", "/admin/integrations/api-clients"): c_list,
        ("POST", "/admin/integrations/api-clients/:id/revoke"): c_revoke,
        ("POST", "/admin/integrations/api-clients/:id/rotate-secret"): c_rotate,
        ("POST", "/admin/integrations/api-clients/:id/approve-production"): c_prod,
        ("POST", "/admin/integrations/api-webhooks"): w_create,
        ("GET", "/admin/integrations/api-webhooks"): w_list,
        ("POST", "/admin/integrations/api-webhooks/:id/rotate-secret"): w_rotate,
        ("POST", "/admin/integrations/api-webhooks/:id/disable"): w_disable,
        ("GET", "/admin/integrations/api-deliveries"): d_list,
        ("POST", "/admin/integrations/api-deliveries/:id/replay"): d_replay,
        ("POST", "/admin/integrations/api-deliveries/run"): d_run,
        ("GET", "/admin/integrations/api-catalog"): cat,
    }


def _api_v1_routes():
    import api_platform as ap

    def bk_create(a, b, p): return ap.api_create_booking(_conn, a, b, idem_key=a.get("_idem"))
    def bk_get(a, b, p):    return ap.api_get_booking(_conn, a, p["ref"])
    def bk_track(a, b, p):  return ap.api_get_booking(_conn, a, p["ref"])
    def bk_bulk(a, b, p):   return ap.api_bulk(_conn, a, b.get("rows"), idem_key=a.get("_idem"))
    def qt_est(a, b, p):    return ap.api_quote_estimate(_conn, a, b)
    def ins_quote(a, b, p): return ap.api_insurance_quote(_conn, a, b)
    def ins_get(a, b, p):   return ap.api_insurance_get(_conn, a, p["ref"])
    def clm_create(a, b, p): return ap.api_claim_create(_conn, a, b)
    def clm_get(a, b, p):   return ap.api_claim_get(_conn, a, p["id"])
    def dv_status(a, b, p): return ap.api_delivery_status(_conn, a, p["ref"])
    def dv_verify(a, b, p): return ap.api_delivery_verify(_conn, a, b)
    return {
        ("POST", "/api/v1/bookings"): bk_create,
        ("GET", "/api/v1/bookings/:ref"): bk_get,
        ("GET", "/api/v1/bookings/:ref/tracking"): bk_track,
        ("POST", "/api/v1/bookings/bulk"): bk_bulk,
        ("POST", "/api/v1/quotes/estimate"): qt_est,
        ("POST", "/api/v1/insurance/quote"): ins_quote,
        ("GET", "/api/v1/insurance/:ref"): ins_get,
        ("POST", "/api/v1/claims"): clm_create,
        ("GET", "/api/v1/claims/:id"): clm_get,
        ("GET", "/api/v1/bookings/:ref/delivery-verification"): dv_status,
        ("POST", "/api/v1/delivery/verify"): dv_verify,
    }


def _delivery_verification_routes():
    import delivery_verification as dv

    def d_recipient(a, b, p): return dv.set_recipient(_conn, a, int(p["id"]), b["name"], b.get("mobile"),
                                                      b.get("email"), b.get("org"), b.get("role"))
    def d_issue(a, b, p):     return dv.issue_otp(_conn, a, int(p["id"]), b.get("stop_seq"), b.get("channel", "SMS"))
    def d_resend(a, b, p):    return dv.resend_otp(_conn, a, int(p["id"]), b.get("stop_seq"))
    def d_verify(a, b, p):    return dv.verify_otp(_conn, a, int(p["id"]), b["code"], b.get("stop_seq"))
    def d_offline(a, b, p):   return dv.offline_capture(_conn, a, int(p["id"]), b.get("pod"), b.get("photo"), b.get("signature"))
    def d_override(a, b, p):  return dv.manual_override(_conn, a, int(p["id"]), b.get("reason"), b.get("evidence"),
                                                        mfa_ok=b.get("mfa_ok", False), approver_id=b.get("approver_id"))
    def d_status(a, b, p):    core.require(a, "delivery.verification.view") if core.can(a, "delivery.verification.view") else core.require(a, "marketplace.trust.view"); return dv.status(_conn, int(p["id"]))
    def d_policy(a, b, p):    return dv.resolve_policy(_conn, int(p["id"]))
    def d_evidence(a, b, p):  return dv.evidence_bundle(_conn, a, int(p["id"]))
    def d_queue(a, b, p):     return dv.admin_queue(_conn, a)
    return {
        ("POST", "/admin/marketplace/bookings/:id/delivery/recipient"): d_recipient,
        ("POST", "/admin/marketplace/bookings/:id/delivery/otp/issue"): d_issue,
        ("POST", "/admin/marketplace/bookings/:id/delivery/otp/resend"): d_resend,
        ("POST", "/admin/marketplace/bookings/:id/delivery/otp/verify"): d_verify,
        ("POST", "/admin/marketplace/bookings/:id/delivery/offline"): d_offline,
        ("POST", "/admin/marketplace/bookings/:id/delivery/override"): d_override,
        ("GET", "/admin/marketplace/bookings/:id/delivery/status"): d_status,
        ("GET", "/admin/marketplace/bookings/:id/delivery/policy"): d_policy,
        ("GET", "/admin/marketplace/bookings/:id/delivery/evidence"): d_evidence,
        ("GET", "/admin/marketplace/delivery-verification-queue"): d_queue,
    }


def _goods_protection_routes():
    import goods_protection as gp

    # UPLOAD-ONLY by default: the company uploads its own insurer's cargo-insurance certificate and staff
    # review it. System-side PROCESSING (request/quote/bind/claims) is gated OFF (insurance.processing_
    # enabled) so LiftHaul never quotes, prices, binds or processes insurance unless deliberately enabled.
    def g_upload(a, b, p):  return gp.upload_cargo_insurance(_conn, a, int(p["id"]), b.get("insurer"),
                                                             b.get("policy_ref"), b.get("document_ref"),
                                                             coverage_amount=b.get("coverage_amount"),
                                                             effective_from=b.get("effective_from"),
                                                             effective_to=b.get("effective_to"))
    def g_review(a, b, p):  return gp.review_cargo_insurance(_conn, a, int(p["id"]), b.get("decision"), notes=b.get("notes"))
    def g_get(a, b, p):     return gp.get_coverage(_conn, int(p["id"]))
    def g_requests(a, b, p): return gp.coverage_requests(_conn, a)

    # --- gated processing surface (fail-closed unless insurance.processing_enabled) ---
    def g_request(a, b, p): gp.require_processing(_conn); return gp.request_coverage(_conn, a, int(p["id"]), b.get("declared_value"), b.get("cargo_category", "GENERAL"))
    def g_quote(a, b, p):   gp.require_processing(_conn); return gp.quote_coverage(_conn, a, int(p["id"]))
    def g_bind(a, b, p):    gp.require_processing(_conn); return gp.bind(_conn, a, int(p["id"]), b.get("insurer"), b.get("policy_ref"),
                                           b.get("coverage_amount"), b.get("premium"), b.get("deductible"),
                                           b.get("effective_from"), b.get("effective_to"), b.get("evidence"))
    def g_claim(a, b, p):   gp.require_processing(_conn); return gp.link_claim(_conn, a, int(p["id"]), b.get("incident_ref"), b.get("claimed_amount"))
    def g_claim_adv(a, b, p): gp.require_processing(_conn); return gp.advance_gp_claim(_conn, a, int(p["id"]), b["to_status"],
                                                         adjuster_reference=b.get("adjuster_reference"),
                                                         approved_amount=b.get("approved_amount"))
    return {
        # upload-only cargo insurance (always available)
        ("POST", "/admin/marketplace/bookings/:id/cargo-insurance/upload"): g_upload,
        ("POST", "/admin/marketplace/bookings/:id/cargo-insurance/review"): g_review,
        ("GET", "/admin/marketplace/bookings/:id/insurance"): g_get,
        ("GET", "/admin/marketplace/insurance/requests"): g_requests,
        # gated processing surface (403 unless deliberately enabled)
        ("POST", "/admin/marketplace/bookings/:id/insurance/request"): g_request,
        ("POST", "/admin/marketplace/bookings/:id/insurance/quote"): g_quote,
        ("POST", "/admin/marketplace/bookings/:id/insurance/bind"): g_bind,
        ("POST", "/admin/marketplace/bookings/:id/insurance/claim"): g_claim,
        ("POST", "/admin/marketplace/insurance/claims/:id/advance"): g_claim_adv,
    }


def _notifications_routes():
    import notifications_engine as ne

    def n_history(a, b, p):  return ne.history(_conn, a)
    def n_health(a, b, p):   core.require(a, "integration.catalog.view") if core.can(a, "integration.catalog.view") else core.require(a, "integration.profile.manage"); return ne.provider_health(_conn)
    def n_template(a, b, p): return ne.upsert_template(_conn, a, b["event_type"], b["channel"], b.get("subject", ""), b["body"], b.get("locale", "en"), b.get("tenant_id"))
    def n_pref(a, b, p):     return ne.set_pref(_conn, a, b["recipient"], b["channel"], b.get("opted_out", False), b.get("locale", "en"), b.get("tenant_id"))
    def n_deliver(a, b, p):  core.require(a, "integration.profile.manage"); return ne.deliver_pending(_conn)
    def n_policy(a, b, p):   core.require(a, "integration.catalog.view") if core.can(a, "integration.catalog.view") else core.require(a, "integration.profile.manage"); return ne.policy_for(_conn, a.get("tenant_id"), p["event"])
    return {
        ("GET", "/admin/notifications/history"): n_history,
        ("GET", "/admin/notifications/provider-health"): n_health,
        ("POST", "/admin/notifications/templates"): n_template,
        ("POST", "/admin/notifications/preferences"): n_pref,
        ("POST", "/admin/notifications/deliver"): n_deliver,
        ("GET", "/admin/notifications/policy/:event"): n_policy,
    }


def _carrier_portal_routes():
    import carrier_portal as cp

    # ---- carrier-facing self-service (session actor = a bound carrier principal) ----
    def ov(a, b, p):        return cp.overview(_conn, a)
    def prof(a, b, p):      return cp.profile(_conn, a)
    def comp(a, b, p):      return cp.compliance(_conn, a)
    def flt(a, b, p):       return cp.fleet(_conn, a)
    def drv(a, b, p):       return cp.drivers(_conn, a)
    def inv(a, b, p):       return cp.invitations(_conn, a)
    def asg(a, b, p):       return cp.assignments(_conn, a)
    def trp(a, b, p):       return cp.trips(_conn, a)
    def fin(a, b, p):       return cp.finance(_conn, a)
    def cas(a, b, p):       return cp.cases(_conn, a)
    def notif(a, b, p):     return cp.notifications(_conn, a)
    def perf(a, b, p):      return cp.performance(_conn, a)
    def accr(a, b, p):      return cp.accreditation(_conn, a)
    def refr(a, b, p):      return cp.referral(_conn, a)

    def veh_add(a, b, p):   return cp.add_vehicle(_conn, a, b["category_code"], b["plate_number"],
                                                  **{k: v for k, v in b.items() if k not in ("category_code", "plate_number")})
    def drv_add(a, b, p):   return cp.add_driver(_conn, a, b["full_name"],
                                                 **{k: v for k, v in b.items() if k != "full_name"})
    def veh_maint(a, b, p): return cp.set_vehicle_maintenance(_conn, a, int(p["id"]), on=b.get("on", True), reason=b.get("reason"))
    def pair(a, b, p):      return cp.check_pairing(_conn, a, int(b["driver_id"]), int(b["vehicle_id"]))
    def doc_up(a, b, p):    return cp.upload_document(_conn, a, b["document_type"], b["subject_type"], int(b["subject_id"]),
                                                      **{k: v for k, v in b.items() if k not in ("document_type", "subject_type", "subject_id")})
    def payout(a, b, p):    return cp.submit_payout_account(_conn, a, b["beneficiary_name"], b["entity_name"],
                                                            b["provider_reference"], b["account_number"],
                                                            cooling_hours=b.get("cooling_hours"))
    def payout_profile(a, b, p): return cp.configure_payout_profile(
        _conn, a, b["beneficiary_type"], b["allocation_mode"], b["payout_mode"],
        int(b["payout_account_id"]), b["destination_channel"],
        **{k: v for k, v in b.items() if k not in ("beneficiary_type", "allocation_mode", "payout_mode",
                                                    "payout_account_id", "destination_channel")})
    def payout_request(a, b, p): return cp.request_payout(_conn, a, b["amount"], b["idempotency_key"])
    def deposit_refund(a, b, p): return cp.request_security_deposit_refund(_conn, a)
    def off_new(a, b, p):   return cp.submit_offer(_conn, a, int(b["booking_id"]), b["amount"],
                                                   vehicle_id=b.get("vehicle_id"), driver_id=b.get("driver_id"),
                                                   **{k: v for k, v in b.items() if k not in ("booking_id", "amount", "vehicle_id", "driver_id")})
    def off_wd(a, b, p):    return cp.withdraw_offer(_conn, a, int(p["id"]))
    def asg_resp(a, b, p):  return cp.respond_assignment(_conn, a, int(p["id"]), b["decision"])
    def pod(a, b, p):       return cp.submit_pod(_conn, a, int(p["id"]), kind=b.get("kind", "POD"),
                                                 evidence_types=b.get("evidence_types"),
                                                 **{k: v for k, v in b.items() if k not in ("kind", "evidence_types")})

    # ---- operator-side principal administration (requires carrier-application authority) ----
    def bind(a, b, p):      return {"id": cp.bind_principal(_conn, a, int(b["user_id"]), int(b["carrier_id"]),
                                                            portal_role=b.get("portal_role", "CARRIER_OWNER"))}
    def revoke(a, b, p):    return cp.revoke_principal(_conn, a, int(p["id"]), reason=b.get("reason"))
    def op_overview(a, b, p): return cp.overview(_conn, a, requested=int(p["carrier_id"]))

    return {
        ("GET", "/portal/carrier/overview"): ov,
        ("GET", "/portal/carrier/profile"): prof,
        ("GET", "/portal/carrier/compliance"): comp,
        ("GET", "/portal/carrier/fleet"): flt,
        ("GET", "/portal/carrier/drivers"): drv,
        ("GET", "/portal/carrier/invitations"): inv,
        ("GET", "/portal/carrier/assignments"): asg,
        ("GET", "/portal/carrier/trips"): trp,
        ("GET", "/portal/carrier/finance"): fin,
        ("GET", "/portal/carrier/cases"): cas,
        ("GET", "/portal/carrier/notifications"): notif,
        ("GET", "/portal/carrier/performance"): perf,
        ("GET", "/portal/carrier/accreditation"): accr,
        ("GET", "/portal/carrier/referrals"): refr,
        ("POST", "/portal/carrier/vehicles"): veh_add,
        ("POST", "/portal/carrier/drivers"): drv_add,
        ("POST", "/portal/carrier/vehicles/:id/maintenance"): veh_maint,
        ("POST", "/portal/carrier/pairing-check"): pair,
        ("POST", "/portal/carrier/documents"): doc_up,
        ("POST", "/portal/carrier/payout-account"): payout,
        ("POST", "/portal/carrier/payout-profile"): payout_profile,
        ("POST", "/portal/carrier/payout-requests"): payout_request,
        ("POST", "/portal/carrier/security-deposit/refund"): deposit_refund,
        ("POST", "/portal/carrier/offers"): off_new,
        ("POST", "/portal/carrier/offers/:id/withdraw"): off_wd,
        ("POST", "/portal/carrier/assignments/:id/respond"): asg_resp,
        ("POST", "/portal/carrier/trips/:id/pod"): pod,
        ("POST", "/admin/carrier-portal/bind"): bind,
        ("POST", "/admin/carrier-portal/principals/:id/revoke"): revoke,
        ("GET", "/admin/carrier-portal/overview/:carrier_id"): op_overview,
        ("POST", "/admin/carrier-portal/payout-requests/:id/submit"): lambda a, b, p: __import__("provider_payouts").submit_payout(_conn, a, int(p["id"]), scenario=b.get("scenario")),
        ("GET", "/admin/carrier-portal/payout-requests"): lambda a, b, p: {"requests": __import__("provider_payouts").list_requests(_conn, a)},
        ("POST", "/admin/carrier-portal/security-deposit/policies"): lambda a, b, p: {"id": __import__("provider_security_deposit").propose_policy(_conn, a, **b)},
        ("POST", "/admin/carrier-portal/security-deposit/policies/:id/activate"): lambda a, b, p: {"status": __import__("provider_security_deposit").activate_policy(_conn, a, int(p["id"]), **b)},
        ("POST", "/admin/carrier-portal/security-deposit/fund"): lambda a, b, p: __import__("provider_security_deposit").record_funding(_conn, a, int(b.pop("carrier_id")), b.pop("amount"), **b),
        ("POST", "/admin/carrier-portal/security-deposit/:id/applications"): lambda a, b, p: {"id": __import__("provider_security_deposit").request_application(_conn, a, int(p["id"]), **b)},
        ("POST", "/admin/carrier-portal/security-deposit/applications/:id/confirm"): lambda a, b, p: {"status": __import__("provider_security_deposit").confirm_application(_conn, a, int(p["id"]), **b)},
        ("POST", "/admin/carrier-portal/security-deposit/refunds/:id/confirm"): lambda a, b, p: {"status": __import__("provider_security_deposit").confirm_refund(_conn, a, int(p["id"]), **b)},
        # carrier-portal reassignment (intra-carrier only; never re-match)
        ("POST", "/portal/carrier/reassignments"): lambda a, b, p: cp.open_reassignment(_conn, a, int(b["assignment_id"]), b["reason"], evidence=b.get("evidence")),
        ("POST", "/portal/carrier/reassignments/:id/substitute"): lambda a, b, p: cp.propose_substitute(_conn, a, int(p["id"]), new_driver_id=b.get("driver_id"), new_vehicle_id=b.get("vehicle_id")),
        # carrier-portal fleet registration workspace (own fleet; classified; DRAFT only)
        ("GET", "/portal/carrier/fleet-dashboard"): lambda a, b, p: cp.fleet_dashboard(_conn, a),
        ("POST", "/portal/carrier/fleet/classify"): lambda a, b, p: cp.classify_unit(_conn, a, b.get("specs", b)),
        ("POST", "/portal/carrier/fleet/units"): lambda a, b, p: cp.register_unit(_conn, a, b["plate_number"], b["specs"]),
        ("POST", "/portal/carrier/fleet/service-areas"): lambda a, b, p: cp.set_service_area(_conn, a, b["area_code"], scope=b.get("scope", "REGION")),
        ("POST", "/portal/carrier/fleet/capabilities"): lambda a, b, p: cp.set_capability(_conn, a, b["capability"]),
        # carrier operations: dashboard + driver/vehicle availability
        ("GET", "/portal/carrier/dashboard"): lambda a, b, p: cp.dashboard(_conn, a),
        ("GET", "/portal/carrier/availability"): lambda a, b, p: cp.availability_board(_conn, a),
        ("POST", "/portal/carrier/availability"): lambda a, b, p: cp.set_availability(_conn, a, b["resource_type"], int(b["resource_id"]), b["declared_status"], reason=b.get("reason")),
        ("POST", "/portal/carrier/availability/blocks"): lambda a, b, p: cp.add_availability_block(_conn, a, b["resource_type"], int(b["resource_id"]), b["block_type"], b.get("start_at"), b.get("end_at"), reason=b.get("reason")),
    }


def _availability_routes():
    import availability as av

    def a_set(a, b, p):    return av.set_availability(_conn, a, b["resource_type"], int(b["resource_id"]),
                                                      b["declared_status"], reason=b.get("reason"), note=b.get("note"))
    def a_block(a, b, p):  return av.add_block(_conn, a, b["resource_type"], int(b["resource_id"]), b["block_type"],
                                               b.get("start_at"), b.get("end_at"), reason=b.get("reason"))
    def a_clear(a, b, p):  return av.clear_block(_conn, a, int(p["id"]))
    def a_status(a, b, p): return av.resource_status(_conn, a, b["resource_type"], int(b["resource_id"]))
    def a_board(a, b, p):  return av.availability_board(_conn, a, int(p["carrier_id"]))
    def a_impacted(a, b, p): return {"impacted": av.impacted_active_work(_conn, b["resource_type"], int(b["resource_id"]))}
    return {
        ("POST", "/admin/marketplace/availability"): a_set,
        ("POST", "/admin/marketplace/availability/blocks"): a_block,
        ("POST", "/admin/marketplace/availability/blocks/:id/clear"): a_clear,
        ("POST", "/admin/marketplace/availability/status"): a_status,
        ("GET", "/admin/marketplace/availability/carriers/:carrier_id/board"): a_board,
        ("POST", "/admin/marketplace/availability/impacted-work"): a_impacted,
    }


def _reassignment_routes():
    import driver_reassignment as dr

    def r_open(a, b, p):   return dr.open_reassignment(_conn, a, int(b["assignment_id"]), b["reason"], evidence=b.get("evidence"), scope=b.get("scope", "INTRA_CARRIER"))
    def r_sub(a, b, p):    return dr.propose_substitute(_conn, a, int(p["id"]), new_driver_id=b.get("driver_id"), new_vehicle_id=b.get("vehicle_id"))
    def r_rematch(a, b, p): return dr.escalate_to_rematch(_conn, a, int(p["id"]), response_minutes=b.get("response_minutes", 120))
    def r_cancel(a, b, p): return dr.cancel_reassignment(_conn, a, int(p["id"]), b.get("reason", ""))
    def r_list(a, b, p):   return {"reassignments": dr.list_reassignments(_conn, a, status=b.get("status"), carrier_id=b.get("carrier_id"))}
    def r_get(a, b, p):    return dr.get_reassignment(_conn, a, int(p["id"]))
    def r_time(a, b, p):   return dr.reassignment_timeline(_conn, a, int(p["id"]))
    def r_queues(a, b, p): return dr.queues(_conn, a)
    return {
        ("POST", "/admin/marketplace/reassignments"): r_open,
        ("POST", "/admin/marketplace/reassignments/:id/substitute"): r_sub,
        ("POST", "/admin/marketplace/reassignments/:id/rematch"): r_rematch,
        ("POST", "/admin/marketplace/reassignments/:id/cancel"): r_cancel,
        ("GET", "/admin/marketplace/reassignments"): r_list,
        ("GET", "/admin/marketplace/reassignments/:id"): r_get,
        ("GET", "/admin/marketplace/reassignments/:id/timeline"): r_time,
        ("GET", "/admin/marketplace/reassignment-queues"): r_queues,
    }


ROUTES.update(_dev_portal_routes())
ROUTES.update(_api_v1_routes())
ROUTES.update(_goods_protection_routes())


def _accreditation_routes():
    """Provider Vehicle/Equipment Accreditation Fee Engine — assess (server-authoritative), pay (finance;
    payment is never approval), waive/refund, transparent breakdown, and admin fee-schedule/volume-tier
    management. RBAC/SoD: a carrier cannot pay/waive/manipulate its own fee."""
    import accreditation as acc

    def _carrier_of(vid):
        r = _conn.execute("SELECT carrier_id FROM mkt_vehicles WHERE id=?", (int(vid),)).fetchone()
        if not r:
            raise core.NotFoundError("vehicle not found")
        return r["carrier_id"]

    def ac_assess(a, b, p):   return acc.assess_fee(_conn, a, _carrier_of(p["id"]), int(p["id"]))
    def ac_get(a, b, p):      return acc.fee_breakdown(_conn, a, int(p["id"]))
    def ac_pay(a, b, p):      return acc.record_payment(_conn, a, int(p["id"]), b.get("method"), b.get("payment_ref"), receipt_ref=b.get("receipt_ref"))
    def ac_waive(a, b, p):    return acc.waive_fee(_conn, a, int(p["id"]), b.get("reason"))
    def ac_refund(a, b, p):   return acc.refund(_conn, a, int(p["id"]), b.get("reason"), refund_ref=b.get("refund_ref"))
    def ac_sched_list(a, b, p): return acc.list_schedule(_conn, a, include_history=bool(b.get("history")))
    def ac_sched_set(a, b, p): return acc.set_fee(_conn, a, b["key_type"], b["key_code"], base_fee=b.get("base_fee"), components=b.get("components"), manual_quote=bool(b.get("manual_quote")), effective_from=b.get("effective_from"), tenant_id=b.get("tenant_id"))
    def ac_tier_set(a, b, p): return acc.set_volume_tier(_conn, a, b["min_units"], b.get("max_units"), discount_pct=b.get("discount_pct", 0), fixed_discount=b.get("fixed_discount", 0), label=b.get("label"))

    return {
        ("POST", "/admin/marketplace/vehicles/:id/accreditation/assess"): ac_assess,
        ("GET", "/admin/marketplace/vehicles/:id/accreditation"): ac_get,
        ("POST", "/admin/marketplace/accreditation/:id/pay"): ac_pay,
        ("POST", "/admin/marketplace/accreditation/:id/waive"): ac_waive,
        ("POST", "/admin/marketplace/accreditation/:id/refund"): ac_refund,
        ("GET", "/admin/marketplace/accreditation/schedule"): ac_sched_list,
        ("POST", "/admin/marketplace/accreditation/schedule"): ac_sched_set,
        ("POST", "/admin/marketplace/accreditation/volume-tiers"): ac_tier_set,
    }


ROUTES.update(_accreditation_routes())


def _cargo_insurance_routes():
    """Cargo Insurance Compliance — provider uploads its own insurer's certificate; independent reviewer
    verifies/rejects; expiry-monitored eligibility gate. Not an insurance product; separate from vehicle
    insurance. Provider can never self-verify."""
    import cargo_insurance as ci

    def ci_upload(a, b, p):  return ci.upload(_conn, a, int(p["id"]), b.get("insurer"), b.get("policy_ref"),
                                              b.get("document_ref"), vehicle_id=b.get("vehicle_id"),
                                              insured_company=b.get("insured_company"),
                                              coverage_type=b.get("coverage_type", "CARGO"),
                                              coverage_amount=b.get("coverage_amount"),
                                              effective_from=b.get("effective_from"), expiry_date=b.get("expiry_date"),
                                              vehicle_scope=b.get("vehicle_scope"), cargo_scope=b.get("cargo_scope"))
    def ci_review(a, b, p):  return ci.review(_conn, a, int(p["id"]), b.get("decision"),
                                              verification_source=b.get("verification_source"),
                                              verification_evidence=b.get("verification_evidence"),
                                              rejection_reason=b.get("rejection_reason"))
    def ci_summary(a, b, p): return ci.summary(_conn, int(p["id"]), vehicle_id=b.get("vehicle_id"))
    def ci_expiring(a, b, p): return ci.expiring_queue(_conn, a)

    return {
        ("POST", "/admin/marketplace/carriers/:id/cargo-insurance"): ci_upload,
        ("GET", "/admin/marketplace/carriers/:id/cargo-insurance"): ci_summary,
        ("POST", "/admin/marketplace/cargo-insurance/:id/review"): ci_review,
        ("GET", "/admin/marketplace/cargo-insurance/expiring"): ci_expiring,
    }


ROUTES.update(_cargo_insurance_routes())


def _referral_routes():
    """Referral Rewards — single-level. Admin manages campaigns/codes; ops/compliance qualify; fraud
    reviews; finance approves/pays/reverses. Public code validation never leaks the referrer. RBAC/SoD:
    a referrer can never qualify/approve/pay its own reward."""
    import referral as rf

    # campaigns + codes (admin)
    def c_new(a, b, p):   return rf.create_campaign(_conn, a, b["name"], b["qualifying_event"], **{k: v for k, v in b.items() if k not in ("name", "qualifying_event")})
    def c_upd(a, b, p):   return rf.update_campaign(_conn, a, int(p["id"]), **{k: v for k, v in b.items()})
    def c_budget(a, b, p): return rf.set_campaign_budget(_conn, a, int(p["id"]), b["total_budget"])
    def c_list(a, b, p):  return rf.list_campaigns(_conn, a)
    def code_new(a, b, p): return rf.issue_code(_conn, a, b["referrer_type"], b["referrer_ref"], campaign_id=b.get("campaign_id"), referrer_label=b.get("referrer_label"), expires_at=b.get("expires_at"))
    def code_rev(a, b, p): return rf.revoke_code(_conn, a, p["code"])
    def attr(a, b, p):    return rf.attribute(_conn, a, b["code"], b["referred_type"], b["referred_ref"], referred_label=b.get("referred_label"), source=b.get("source", "REGISTRATION"))
    # qualification / review
    def r_verify(a, b, p): return rf.mark_verified(_conn, a, int(p["id"]))
    def r_qual(a, b, p):  return rf.qualify(_conn, a, int(p["id"]), event=b.get("event"), txn_ref=b.get("txn_ref"), force=bool(b.get("force")))
    def r_reject(a, b, p): return rf.reject(_conn, a, int(p["id"]), b.get("reason"))
    def r_flag(a, b, p):  return rf.flag_review(_conn, a, int(p["id"]), reason=b.get("reason"))
    # finance
    def r_appr(a, b, p):  return rf.approve(_conn, a, int(p["id"]), force=bool(b.get("force")))
    def r_pay(a, b, p):   return rf.pay(_conn, a, int(p["id"]), method=b.get("method", "CASH"), payout_ref=b.get("payout_ref"))
    def r_rev(a, b, p):   return rf.reverse(_conn, a, int(p["id"]), b.get("reason"))
    # reads
    def r_list(a, b, p):  return rf.admin_list(_conn, a, status=b.get("status"), campaign_id=b.get("campaign_id"))
    def r_board(a, b, p): return rf.leaderboard(_conn, a, limit=int(b.get("limit", 10)))
    def r_validate(a, b, p): return rf.validate_code(_conn, (b or {}).get("code") or p.get("code"))
    def r_dash(a, b, p):     return rf.dashboard_by_code(_conn, (b or {}).get("code") or p.get("code"))

    return {
        ("POST", "/admin/marketplace/referral/campaigns"): c_new,
        ("PATCH", "/admin/marketplace/referral/campaigns/:id"): c_upd,
        ("POST", "/admin/marketplace/referral/campaigns/:id/budget"): c_budget,
        ("GET", "/admin/marketplace/referral/campaigns"): c_list,
        ("POST", "/admin/marketplace/referral/codes"): code_new,
        ("POST", "/admin/marketplace/referral/codes/:code/revoke"): code_rev,
        ("POST", "/admin/marketplace/referral/attribute"): attr,
        ("POST", "/admin/marketplace/referral/:id/verify"): r_verify,
        ("POST", "/admin/marketplace/referral/:id/qualify"): r_qual,
        ("POST", "/admin/marketplace/referral/:id/reject"): r_reject,
        ("POST", "/admin/marketplace/referral/:id/flag-review"): r_flag,
        ("POST", "/admin/marketplace/referral/:id/approve"): r_appr,
        ("POST", "/admin/marketplace/referral/:id/pay"): r_pay,
        ("POST", "/admin/marketplace/referral/:id/reverse"): r_rev,
        ("GET", "/admin/marketplace/referrals"): r_list,
        ("GET", "/admin/marketplace/referral/leaderboard"): r_board,
        ("POST", "/public/referral/validate"): r_validate,
        ("POST", "/public/referral/dashboard"): r_dash,
    }


ROUTES.update(_referral_routes())
ROUTES.update(_delivery_verification_routes())
def _rental_routes():
    import rental as rt
    import revenue_dna as rd

    def rate_set(a, b, p):  return rt.set_rental_rate(_conn, a, b["vehicle_category"], b["rate_unit"], b["rate"],
                                                       **{k: v for k, v in b.items() if k not in ("vehicle_category", "rate_unit", "rate")})
    def rate_list(a, b, p): return {"rates": rt.list_rental_rates(_conn, a, include_history=bool(b.get("include_history")))}
    def quote(a, b, p):     return rt.quote_rental(_conn, a, b["vehicle_category"], b["rate_unit"], b["quoted_quantity"],
                                                    **{k: v for k, v in b.items() if k not in ("vehicle_category", "rate_unit", "quoted_quantity")})
    def confirm(a, b, p):   return rt.confirm_rental(_conn, a, int(p["id"]))
    def activate(a, b, p):  return rt.activate_rental(_conn, a, int(p["id"]))
    def usage(a, b, p):     return rt.record_usage(_conn, a, int(p["id"]), b["actual_quantity"],
                                                    overtime_quantity=b.get("overtime_quantity", 0),
                                                    standby_quantity=b.get("standby_quantity", 0),
                                                    meter_start=b.get("meter_start"), meter_end=b.get("meter_end"),
                                                    notes=b.get("notes"))
    def finalize(a, b, p):
        rd.guard(_conn, a, "heavy_equipment_rental", operation="finalize rental revenue")
        return rt.finalize_rental(_conn, a, int(p["id"]), discount=b.get("discount", 0),
                                  fund_protected=b.get("fund_protected", True))
    def settle(a, b, p):    return rt.settle_rental(_conn, a, int(p["id"]))
    def cancel(a, b, p):    return rt.cancel_rental(_conn, a, int(p["id"]), b.get("reason", ""))
    def a_list(a, b, p):    return {"agreements": rt.list_agreements(_conn, a, status=b.get("status"),
                                                                     carrier_id=b.get("carrier_id"), customer_id=b.get("customer_id"))}
    def a_get(a, b, p):     return rt.get_agreement(_conn, a, int(p["id"]))
    def a_queues(a, b, p):  return rt.queues(_conn, a)
    return {
        ("POST", "/admin/marketplace/rental/rates"): rate_set,
        ("GET", "/admin/marketplace/rental/rates"): rate_list,
        ("POST", "/admin/marketplace/rental/agreements"): quote,
        ("POST", "/admin/marketplace/rental/agreements/:id/confirm"): confirm,
        ("POST", "/admin/marketplace/rental/agreements/:id/activate"): activate,
        ("POST", "/admin/marketplace/rental/agreements/:id/usage"): usage,
        ("POST", "/admin/marketplace/rental/agreements/:id/finalize"): finalize,
        ("POST", "/admin/marketplace/rental/agreements/:id/settle"): settle,
        ("POST", "/admin/marketplace/rental/agreements/:id/cancel"): cancel,
        ("GET", "/admin/marketplace/rental/agreements"): a_list,
        ("GET", "/admin/marketplace/rental/agreements/:id"): a_get,
        ("GET", "/admin/marketplace/rental/queues"): a_queues,
    }


def _billing_routes():
    import billing as bl

    def acct_open(a, b, p):  return bl.open_account(_conn, a, int(b["customer_id"]),
                                                     credit_limit=b.get("credit_limit"),
                                                     payment_terms_days=b.get("payment_terms_days", 30),
                                                     billing_cycle=b.get("billing_cycle", "MONTHLY"))
    def acct_terms(a, b, p): return bl.set_account_terms(_conn, a, int(p["id"]),
                                                         credit_limit=b.get("credit_limit"),
                                                         payment_terms_days=b.get("payment_terms_days"),
                                                         billing_cycle=b.get("billing_cycle"), status=b.get("status"))
    def acct_list(a, b, p):  return {"accounts": bl.list_accounts(_conn, a, status=b.get("status"))}
    def acct_bal(a, b, p):   return bl.account_balance(_conn, a, int(p["id"]))
    def charge(a, b, p):     return bl.post_charge(_conn, a, int(p["id"]), b["source_type"], b["source_id"],
                                                   b.get("description", ""), b["amount"], tax=b.get("tax", 0),
                                                   item_date=b.get("item_date"))
    def pay(a, b, p):        return bl.record_payment(_conn, a, int(p["id"]), b["amount"],
                                                      method=b.get("method", "BANK_TRANSFER"), reference=b.get("reference"))
    def stmt_gen(a, b, p):   return bl.generate_statement(_conn, a, int(p["id"]), b["period_start"], b["period_end"])
    def stmt_get(a, b, p):   return bl.get_statement(_conn, a, int(p["id"]))
    def stmt_list(a, b, p):  return {"statements": bl.list_statements(_conn, a, account_id=b.get("account_id"))}
    def stmt_paid(a, b, p):  return bl.mark_statement_paid(_conn, a, int(p["id"]))
    def b_queues(a, b, p):   return bl.queues(_conn, a)
    return {
        ("POST", "/admin/marketplace/billing/accounts"): acct_open,
        ("POST", "/admin/marketplace/billing/accounts/:id/terms"): acct_terms,
        ("GET", "/admin/marketplace/billing/accounts"): acct_list,
        ("GET", "/admin/marketplace/billing/accounts/:id/balance"): acct_bal,
        ("POST", "/admin/marketplace/billing/accounts/:id/charges"): charge,
        ("POST", "/admin/marketplace/billing/accounts/:id/payments"): pay,
        ("POST", "/admin/marketplace/billing/accounts/:id/statements"): stmt_gen,
        ("GET", "/admin/marketplace/billing/statements/:id"): stmt_get,
        ("GET", "/admin/marketplace/billing/statements"): stmt_list,
        ("POST", "/admin/marketplace/billing/statements/:id/paid"): stmt_paid,
        ("GET", "/admin/marketplace/billing/queues"): b_queues,
    }


def _preference_routes():
    import preferred_carriers as pc

    def pref_set(a, b, p):   return pc.set_preference(_conn, a, int(b["shipper_id"]), int(b["carrier_id"]),
                                                      b["tier"], priority=b.get("priority", 0), note=b.get("note"))
    def pref_rm(a, b, p):    return pc.remove_preference(_conn, a, int(p["id"]))
    def pref_list(a, b, p):  return {"preferences": pc.list_preferences(_conn, a, shipper_id=b.get("shipper_id"))}
    def cap_reserve(a, b, p): return pc.reserve_capacity(_conn, a, int(b["shipper_id"]), int(b["carrier_id"]),
                                                         b["vehicle_category"], b["committed_units"],
                                                         period_start=b.get("period_start"), period_end=b.get("period_end"),
                                                         rate_ref=b.get("rate_ref"))
    def cap_cancel(a, b, p): return pc.cancel_capacity(_conn, a, int(p["id"]), reason=b.get("reason"))
    def cap_status(a, b, p): return pc.capacity_status(_conn, a, int(p["id"]))
    def cap_list(a, b, p):   return {"capacity": pc.list_capacity(_conn, a, shipper_id=b.get("shipper_id"), status=b.get("status"))}
    def pref_queues(a, b, p): return pc.queues(_conn, a)
    return {
        ("POST", "/admin/marketplace/preferences"): pref_set,
        ("POST", "/admin/marketplace/preferences/:id/remove"): pref_rm,
        ("GET", "/admin/marketplace/preferences"): pref_list,
        ("POST", "/admin/marketplace/dedicated-capacity"): cap_reserve,
        ("POST", "/admin/marketplace/dedicated-capacity/:id/cancel"): cap_cancel,
        ("GET", "/admin/marketplace/dedicated-capacity/:id/status"): cap_status,
        ("GET", "/admin/marketplace/dedicated-capacity"): cap_list,
        ("GET", "/admin/marketplace/preference-queues"): pref_queues,
    }


def _surcharge_routes():
    import surcharge as sc

    def rule_set(a, b, p):   return sc.set_rule(_conn, a, b["code"], b.get("name", b["code"]), b["surcharge_type"],
                                                b["basis"], b["rate"], applies_when=b.get("applies_when"),
                                                priority=b.get("priority", 0), stackable=b.get("stackable", True))
    def rule_off(a, b, p):   return sc.deactivate_rule(_conn, a, int(p["id"]))
    def rule_list(a, b, p):  return {"rules": sc.list_rules(_conn, a, include_history=bool(b.get("include_history")))}
    def sc_quote(a, b, p):   return sc.quote(_conn, a, b["subtotal"], origin_zone=b.get("origin_zone"),
                                             dest_zone=b.get("dest_zone"), vehicle_category=b.get("vehicle_category"),
                                             cargo_code=b.get("cargo_code"), distance_km=b.get("distance_km"),
                                             as_of=b.get("as_of"))
    def sc_apps(a, b, p):    return {"applications": sc.applications_for(_conn, a, int(p["id"]))}
    def sc_queues(a, b, p):  return sc.queues(_conn, a)
    return {
        ("POST", "/admin/marketplace/surcharge/rules"): rule_set,
        ("POST", "/admin/marketplace/surcharge/rules/:id/deactivate"): rule_off,
        ("GET", "/admin/marketplace/surcharge/rules"): rule_list,
        ("POST", "/admin/marketplace/surcharge/quote"): sc_quote,
        ("GET", "/admin/marketplace/surcharge/bookings/:id/applications"): sc_apps,
        ("GET", "/admin/marketplace/surcharge/queues"): sc_queues,
    }


def _driver_app_routes():
    import driver_app as da

    def d_trips(a, b, p):    return da.my_trips(_conn, a, status=b.get("status"))
    def d_profile(a, b, p):  return da.my_profile(_conn, a)
    def d_detail(a, b, p):   return da.trip_detail(_conn, a, int(p["id"]))
    def d_start(a, b, p):    return da.start_trip(_conn, a, int(p["id"]))
    def d_advance(a, b, p):  return da.advance(_conn, a, int(p["id"]), b["to_status"], note=b.get("note"),
                                               lat=b.get("lat"), lng=b.get("lng"))
    def d_ping(a, b, p):     return da.ping(_conn, a, int(p["id"]), progress=b.get("progress"), lat=b.get("lat"), lng=b.get("lng"))
    def d_pod(a, b, p):      return da.submit_pod(_conn, a, int(p["id"]), kind=b.get("kind", "POD"), evidence_types=b.get("evidence_types"))
    def d_accept(a, b, p):   return da.accept_delivery(_conn, a, int(p["id"]))
    def d_otp(a, b, p):      return da.verify_recipient_otp(_conn, a, int(p["id"]), b["code"], stop_seq=b.get("stop_seq"))
    def d_exc(a, b, p):      return da.report_exception(_conn, a, int(p["id"]), b["exception_type"],
                                                        severity=b.get("severity", "MEDIUM"), description=b.get("description"))
    def d_bind(a, b, p):     return da.bind_principal(_conn, a, int(b["user_id"]), int(b["driver_id"]))
    def d_revoke(a, b, p):   return da.revoke_principal(_conn, a, int(p["id"]), reason=b.get("reason"))
    return {
        ("GET", "/driver/trips"): d_trips,
        ("GET", "/driver/profile"): d_profile,
        ("GET", "/driver/trips/:id"): d_detail,
        ("POST", "/driver/trips/:id/start"): d_start,
        ("POST", "/driver/trips/:id/advance"): d_advance,
        ("POST", "/driver/trips/:id/ping"): d_ping,
        ("POST", "/driver/trips/:id/pod"): d_pod,
        ("POST", "/driver/trips/:id/accept"): d_accept,
        ("POST", "/driver/trips/:id/verify-otp"): d_otp,
        ("POST", "/driver/trips/:id/exception"): d_exc,
        ("POST", "/admin/driver-app/bind"): d_bind,
        ("POST", "/admin/driver-app/principals/:id/revoke"): d_revoke,
    }


def _fleet_routes():
    import fleet_registration as fr

    def v_set(a, b, p):    return fr.set_variant(_conn, a, b["category"], b["variant_code"], b["variant_name"],
                                                 b["category_code"], class_group=b.get("class_group"),
                                                 rules=b.get("rules"), priority=b.get("priority", 0))
    def v_list(a, b, p):   return {"variants": fr.list_variants(_conn, a, category=b.get("category"))}
    def classify(a, b, p): return fr.classify(_conn, b.get("specs", b), tenant_id=a.get("tenant_id"))
    def unit_reg(a, b, p): return fr.register_unit(_conn, a, int(b["carrier_id"]), b["plate_number"], b["specs"])
    def unit_spec(a, b, p): return fr.unit_spec(_conn, a, int(p["id"]))
    def unit_elig(a, b, p): return fr.unit_eligibility(_conn, a, int(b["carrier_id"]), int(p["id"]),
                                                       driver_id=b.get("driver_id"), job_area=b.get("job_area"))
    def area_set(a, b, p): return fr.set_service_area(_conn, a, int(b["carrier_id"]), b["area_code"], scope=b.get("scope", "REGION"))
    def area_list(a, b, p): return {"areas": fr.list_service_areas(_conn, a, int(p["carrier_id"]))}
    def cap_set(a, b, p):  return fr.set_capability(_conn, a, int(b["carrier_id"]), b["capability"])
    def cap_list(a, b, p): return {"capabilities": fr.list_capabilities(_conn, a, int(p["carrier_id"]))}
    def dash(a, b, p):     return fr.fleet_dashboard(_conn, a, int(p["carrier_id"]))
    def bulk(a, b, p):     return fr.bulk_import(_conn, a, int(b["carrier_id"]), b["rows"], dry_run=b.get("dry_run", False))
    def bulk_csv(a, b, p): return fr.bulk_import_csv(_conn, a, int(b["carrier_id"]), b["csv"], dry_run=b.get("dry_run", False))
    def eq_schema(a, b, p): return fr.equipment_schema(_conn, a, p["category"])
    def pair_set(a, b, p): return fr.set_pairing(_conn, a, int(b["vehicle_id"]), int(b["driver_id"]), role=b.get("role", "PRIMARY"))
    def pair_list(a, b, p): return {"pairings": fr.list_pairings(_conn, a, vehicle_id=int(p["id"]))}
    def readiness(a, b, p):
        vid = int(p["id"])
        row = _conn.execute("SELECT carrier_id FROM mkt_vehicles WHERE id=?", (vid,)).fetchone()
        if not row:
            raise core.NotFoundError("vehicle not found")
        return fr.unit_readiness(_conn, a, row["carrier_id"], vid)
    return {
        ("POST", "/admin/marketplace/fleet/variants"): v_set,
        ("GET", "/admin/marketplace/fleet/variants"): v_list,
        ("POST", "/admin/marketplace/fleet/classify"): classify,
        ("POST", "/admin/marketplace/fleet/units"): unit_reg,
        ("GET", "/admin/marketplace/fleet/units/:id/spec"): unit_spec,
        ("POST", "/admin/marketplace/fleet/units/:id/eligibility"): unit_elig,
        ("GET", "/admin/marketplace/fleet/units/:id/readiness"): readiness,
        ("POST", "/admin/marketplace/fleet/pairings"): pair_set,
        ("GET", "/admin/marketplace/fleet/units/:id/pairings"): pair_list,
        ("GET", "/admin/marketplace/fleet/equipment-schema/:category"): eq_schema,
        ("POST", "/admin/marketplace/fleet/service-areas"): area_set,
        ("GET", "/admin/marketplace/fleet/carriers/:carrier_id/service-areas"): area_list,
        ("POST", "/admin/marketplace/fleet/capabilities"): cap_set,
        ("GET", "/admin/marketplace/fleet/carriers/:carrier_id/capabilities"): cap_list,
        ("GET", "/admin/marketplace/fleet/carriers/:carrier_id/dashboard"): dash,
        ("POST", "/admin/marketplace/fleet/bulk-import"): bulk,
        ("POST", "/admin/marketplace/fleet/bulk-import-csv"): bulk_csv,
    }


ROUTES.update(_notifications_routes())
ROUTES.update(_carrier_portal_routes())


def _client_portal_routes():
    import client_portal as cp

    return {
        ("GET", "/portal/client/overview"): lambda a, b, p: cp.overview(_conn, a),
        ("GET", "/portal/client/bookings"): lambda a, b, p: cp.bookings(_conn, a),
        ("GET", "/portal/client/bookings/:id"): lambda a, b, p: cp.booking_detail(_conn, a, int(p["id"])),
        ("GET", "/portal/client/offers"): lambda a, b, p: cp.offers(_conn, a),
        ("POST", "/portal/client/offers/:id/request-selection"): lambda a, b, p: cp.request_offer_selection(
            _conn, a, int(p["id"])),
        ("GET", "/portal/client/trips"): lambda a, b, p: cp.trips(_conn, a),
        ("GET", "/portal/client/payments"): lambda a, b, p: cp.payments(_conn, a),
        ("GET", "/portal/client/payments/:id"): lambda a, b, p: cp.payment_detail(_conn, a, int(p["id"])),
        ("GET", "/portal/client/addresses"): lambda a, b, p: cp.addresses(_conn, a),
        ("POST", "/portal/client/addresses"): lambda a, b, p: cp.add_address(
            _conn, a, b["label"], b["specific_address"],
            **{k: v for k, v in b.items() if k not in ("label", "specific_address")}),
        ("GET", "/portal/client/payment-preferences"): lambda a, b, p: cp.payment_preferences(_conn, a),
        ("POST", "/portal/client/payment-preferences"): lambda a, b, p: cp.add_payment_preference(
            _conn, a, b["provider"], b["channel"], b["provider_alias"], b["display_label"],
            is_default=b.get("is_default", False)),
        ("GET", "/portal/client/notifications"): lambda a, b, p: cp.notifications(_conn, a),
        ("POST", "/portal/client/notifications/read-all"): lambda a, b, p: cp.mark_all_notifications_read(_conn, a),
        ("POST", "/portal/client/notifications/:id/read"): lambda a, b, p: cp.mark_notification_read(
            _conn, a, int(p["id"])),
        ("POST", "/admin/client-portal/bind"): lambda a, b, p: {"id": cp.bind_principal(
            _conn, a, int(b["user_id"]), int(b["shipper_id"]), b.get("portal_role", "CLIENT_BOOKER"))},
        ("POST", "/admin/client-portal/principals/:id/revoke"): lambda a, b, p: cp.revoke_principal(
            _conn, a, int(p["id"]), b.get("reason")),
    }


ROUTES.update(_client_portal_routes())
ROUTES.update(_reassignment_routes())
ROUTES.update(_rental_routes())
ROUTES.update(_billing_routes())
ROUTES.update(_preference_routes())
ROUTES.update(_surcharge_routes())
ROUTES.update(_driver_app_routes())
ROUTES.update(_fleet_routes())
ROUTES.update(_availability_routes())


def _revenue_dna_routes():
    """Canonical monetisation registry and Philippine compliance activation gates."""
    import revenue_dna as rd

    def dna_summary(a, b, p):
        return rd.summary(_conn, a)

    def dna_list(a, b, p):
        return {"schemes": rd.list_schemes(_conn, a)}

    def dna_get(a, b, p):
        return rd.get_scheme(_conn, a, p["code"])

    def dna_update(a, b, p):
        return rd.update_scheme(_conn, a, p["code"], **b)

    def dna_evidence(a, b, p):
        return rd.submit_evidence(
            _conn, a, p["code"], p["control"], b["evidence_ref"],
            description=b.get("description"), issued_by=b.get("issued_by"),
            issued_at=b.get("issued_at"), expires_at=b.get("expires_at"))

    def dna_verify(a, b, p):
        return rd.verify_evidence(_conn, a, int(p["id"]), b["decision"], reason=b.get("reason"))

    def dna_submit(a, b, p):
        return rd.submit_for_approval(_conn, a, p["code"], reason=b.get("reason"))

    def dna_approve(a, b, p):
        return rd.approve(_conn, a, p["code"], reason=b.get("reason"))

    def dna_activate(a, b, p):
        return rd.activate(_conn, a, p["code"], reason=b.get("reason"))

    def dna_suspend(a, b, p):
        return rd.suspend(_conn, a, p["code"], b.get("reason"))

    return {
        ("GET", "/admin/revenue-dna/summary"): dna_summary,
        ("GET", "/admin/revenue-dna/schemes"): dna_list,
        ("GET", "/admin/revenue-dna/schemes/:code"): dna_get,
        ("POST", "/admin/revenue-dna/schemes/:code/update"): dna_update,
        ("POST", "/admin/revenue-dna/schemes/:code/controls/:control/evidence"): dna_evidence,
        ("POST", "/admin/revenue-dna/evidence/:id/verify"): dna_verify,
        ("POST", "/admin/revenue-dna/schemes/:code/submit"): dna_submit,
        ("POST", "/admin/revenue-dna/schemes/:code/approve"): dna_approve,
        ("POST", "/admin/revenue-dna/schemes/:code/activate"): dna_activate,
        ("POST", "/admin/revenue-dna/schemes/:code/suspend"): dna_suspend,
    }


ROUTES.update(_revenue_dna_routes())


def _founder_routes():
    import founder_dashboard

    def summary(actor, body, _):
        return founder_dashboard.financial_summary(
            _conn, actor, period=body.get("period", "monthly"), anchor=body.get("anchor"))

    def export(actor, body, _):
        return founder_dashboard.export_csv(
            _conn, actor, period=body.get("period", "monthly"), anchor=body.get("anchor"))

    return {
        ("POST", "/founder/dashboard/summary"): summary,
        ("POST", "/founder/dashboard/export"): export,
    }


ROUTES.update(_founder_routes())


def _operational_safety_status(actor, body, params):
    import operational_safety
    return operational_safety.status(actor, _release_metadata())


ROUTES[("GET", "/admin/security/operational-safety")] = _operational_safety_status


def _match(method, path):
    for (m, tmpl), fn in ROUTES.items():
        if m != method:
            continue
        tp, pp = tmpl.strip("/").split("/"), path.strip("/").split("/")
        if len(tp) != len(pp):
            continue
        params, ok = {}, True
        for a, b in zip(tp, pp):
            if a.startswith(":"):
                params[a[1:]] = b
            elif a != b:
                ok = False; break
        if ok:
            return fn, params
    return None, None


def _cors_origin(req_origin):
    if not CORS_ORIGINS:
        return None
    if "*" in CORS_ORIGINS:
        return "*"
    return req_origin if req_origin in CORS_ORIGINS else None


class Handler(BaseHTTPRequestHandler):
    def _static_file(self, path):
        """Resolve only files in the immutable public-release allowlist."""
        root = PUBLIC_ROOT.resolve()
        requested = "index.html" if path == "/" else path.lstrip("/")
        requested = unquote(requested)
        if (not requested or requested.startswith(".") or "\\" in requested or
                any(part in ("", ".", "..") for part in requested.split("/"))):
            return None
        allowed_root_files = {
            p.name for p in root.iterdir()
            if p.is_file() and (
                p.suffix.lower() in (".html", ".css", ".js") or
                p.name == "vehicle-catalogue.json"
            )
        }
        is_psgc_release_data = (
            requested.startswith("data/psgc/") and
            requested.endswith(".json")
        )
        if not (
            requested in allowed_root_files or
            requested.startswith("assets/") or
            is_psgc_release_data
        ):
            return None
        target = (root / requested).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            return None
        return target if target.is_file() else None

    def _security_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'; base-uri 'none'")
        if self.headers.get("X-Forwarded-Proto", "").split(",", 1)[0].strip().lower() == "https":
            self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")

    def _cors(self):
        origin = _cors_origin(self.headers.get("Origin"))
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Request-ID", getattr(self, "_rid", "-"))
        self._security_headers()
        self._cors()
        self.end_headers()
        self.wfile.write(body)
        # structured access log (no bodies/secrets logged)
        dur = round((time.time() - getattr(self, "_t0", time.time())) * 1000, 1)
        log.info("req_id=%s method=%s path=%s status=%s dur_ms=%s",
                 getattr(self, "_rid", "-"), self.command, self.path.split("?")[0], code, dur)

    def _send_static(self, path, head_only=False):
        """Serve the exact packaged public release without exposing repository or backend files."""
        target = self._static_file(path)
        if target is None:
            return False
        body = target.read_bytes()
        content_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", content_type + ("; charset=utf-8" if content_type.startswith("text/") or content_type in ("application/javascript", "application/json") else ""))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache" if target.suffix.lower() == ".html" else "public, max-age=3600")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=(self)")
        self.send_header("Content-Security-Policy", "default-src 'self'; base-uri 'self'; frame-ancestors 'none'; object-src 'none'; script-src 'self' 'unsafe-inline' https://unpkg.com; style-src 'self' 'unsafe-inline' https://unpkg.com; img-src 'self' data: blob: https:; connect-src 'self' http://127.0.0.1:8787 http://localhost:8787 https://lifthaul-api-production.up.railway.app")
        if self.headers.get("X-Forwarded-Proto", "").split(",", 1)[0].strip().lower() == "https":
            self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        self.end_headers()
        if not head_only:
            self.wfile.write(body)
        return True

    def do_OPTIONS(self):
        self.send_response(204)
        self._security_headers()
        self._cors()
        self.end_headers()

    def _handle(self, method):
        self._t0 = time.time()
        self._rid = self.headers.get("X-Request-ID") or uuid.uuid4().hex[:12]
        path = self.path.split("?")[0]
        # unauthenticated liveness/readiness probes
        if method == "GET" and path in ("/health", "/healthz"):
            return self._send(200, {"status": "ok", "env": APP_ENV, **_release_metadata()})
        if method == "GET" and path in ("/ready", "/readyz"):
            try:
                if _POOL is None:
                    with _DB_LOCK:
                        try:
                            self._conn_ping(); ver = db.current_version(_conn_single)
                        finally:
                            # A successful read starts a psycopg2 transaction too.
                            # Leave no idle-in-transaction AccessShare locks behind
                            # for the next deployment's schema bootstrap.
                            _conn_single.rollback()
                else:
                    c = _POOL.checkout()
                    try:
                        c.execute("SELECT 1").fetchone(); ver = db.current_version(c)
                    finally:
                        _POOL.release(c, commit=False)
                return self._send(200, {"status": "ready", "schema_version": ver,
                                        **_release_metadata()})
            except Exception:
                log.exception("readiness probe failed")
                return self._send(503, {"status": "not-ready"})
        if method == "GET" and self._send_static(path):
            return
        # Public marketplace intake: bound payloads and keep assistant exploration
        # isolated from the booking/registration submission rate-limit bucket.
        if path.startswith("/public/"):
            if int(self.headers.get("Content-Length", 0) or 0) > 32768:
                return self._send(413, {"error": "payload too large"})
            if method == "POST":
                client_ip = _client_ip(self)
                allowed = (_assistant_rate_ok(client_ip)
                           if path == "/public/assistant/message"
                           else _public_rate_ok(client_ip))
                if not allowed:
                    return self._send(429, {"error": "rate limit exceeded, try again shortly"})
        if path.startswith("/webhooks/") and int(self.headers.get("Content-Length", 0) or 0) > 131072:
            return self._send(413, {"error": "payload too large"})
        if path.startswith("/api/v1/") and int(self.headers.get("Content-Length", 0) or 0) > 262144:
            return self._send(413, {"error": "payload too large"})
        fn, params = _match(method, path)
        if not fn:
            return self._send(404, {"error": "not found"})
        length = int(self.headers.get("Content-Length", 0) or 0)
        body = {}
        if length:
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                return self._send(400, {"error": "invalid JSON"})
        if path == "/webhooks/xendit/payments":
            # Passed in-memory only to the gateway verifier; never persisted or logged.
            body["_xendit_callback_token"] = self.headers.get("X-Callback-Token", "")
        # External interpretation never holds a DB lock or pooled connection.
        if path == "/public/assistant/message" and method == "POST":
            try:
                import public_assistant
                body = public_assistant.prepare(body)
            except core.AppError as e:
                return self._send(e.http, {"error": str(e)})
        def _do_request():
            core.set_correlation_id(self._rid)   # tag every audited write in this request
            if path.startswith("/api/v1/"):
                import api_platform as _api
                _key = (self.headers.get("Authorization", "").replace("Bearer ", "").strip()
                        or self.headers.get("X-API-Key", "").strip())
                actor = _api.authenticate(_conn, _key, self.client_address[0] if self.client_address else None)
                _api.check_rate(actor)
                actor["_idem"] = self.headers.get("Idempotency-Key")
            else:
                actor = None if (path == "/login" or path.startswith("/public/") or path.startswith("/webhooks/")) else _actor(self)
            return fn(actor, body, params)
        try:
            if _POOL is None:
                with _DB_LOCK:                   # single shared connection: serialize
                    try:
                        result = _do_request()
                        # All successful requests, including read-only GETs, must
                        # end their DB transaction before another worker or a
                        # replacement Railway instance runs migrations.
                        _conn.commit()
                    except Exception:
                        # Postgres keeps a connection transaction-aborted after a statement
                        # error; roll back before releasing the lock so the next request
                        # always receives a healthy session.
                        _conn.rollback()
                        raise
            else:
                if not _INFLIGHT.acquire(timeout=_CHECKOUT_TIMEOUT):
                    # Pool saturated by a spike — shed load gracefully (retryable).
                    return self._send(503, {"error": "server busy, please retry shortly",
                                            "retry_after": 1})
                conn = _POOL.checkout()          # per-request connection: run concurrently
                _conn._bind(conn)
                ok = False
                try:
                    result = _do_request()
                    ok = True
                finally:
                    _conn._unbind()
                    _POOL.release(conn, commit=ok)  # commit on success, rollback on error
                    _INFLIGHT.release()
            return self._send(200, {"data": result})
        except core.AppError as e:
            return self._send(e.http, {"error": str(e)})
        except KeyError as e:
            return self._send(422, {"error": f"missing field {e}"})
        except Exception:  # pragma: no cover
            log.exception("unhandled request failure req_id=%s", self._rid)
            return self._send(500, {"error": "server error"})

    def _conn_ping(self):
        _conn.execute("SELECT 1").fetchone()

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_HEAD(self):
        self._t0 = time.time()
        self._rid = self.headers.get("X-Request-ID") or uuid.uuid4().hex[:12]
        path = self.path.split("?")[0]
        if not self._send_static(path, head_only=True):
            self._send(404, {"error": "not found"})

    def log_message(self, *a):  # handled by _send's structured log
        pass


def _shutdown_async(srv):
    """Request ``serve_forever`` shutdown without deadlocking a signal handler.

    ``BaseServer.shutdown`` must be invoked from a thread other than the one
    running ``serve_forever``.  POSIX signal handlers execute on that main
    thread, so calling it inline makes rolling restarts hang indefinitely.
    """
    worker = threading.Thread(target=srv.shutdown, name="lifthaul-shutdown", daemon=True)
    worker.start()
    return worker


def _payment_reconciliation_worker(stop_event):
    """Environment-gated daily provider reconciliation.

    The database run key makes each UTC day idempotent, including across restarts.
    """
    import payment_gateway
    interval = max(300, int(os.environ.get("PAYMENT_RECONCILIATION_CHECK_SECONDS", "3600")))
    worker_conn = None
    try:
        worker_conn = db.connect(os.environ.get("DATABASE_URL"))
        while not stop_event.is_set():
            try:
                result = payment_gateway.reconcile_automatic(worker_conn)
                if not result.get("idempotent"):
                    log.info("payment reconciliation run_id=%s checked=%s issues=%s status=%s",
                             result.get("run_id"), result.get("checked"), result.get("issues"),
                             result.get("status"))
            except Exception:
                try: worker_conn.rollback()
                except Exception: pass
                log.exception("automatic payment reconciliation failed")
            stop_event.wait(interval)
    finally:
        if worker_conn is not None:
            try: worker_conn.close()
            except Exception: pass


class LiftHaulHTTPServer(ThreadingHTTPServer):
    """Threaded listener sized for short, concurrent public/API bursts.

    ``socketserver.TCPServer`` defaults to a listen backlog of five.  That is
    small enough for otherwise healthy requests to stall or time out before a
    handler thread is created during a modest booking/catalogue burst.  The
    database layer still provides its own bounded concurrency and backpressure;
    this queue only prevents premature connection loss at the socket boundary.
    """

    request_queue_size = max(64, int(os.environ.get("LIFTHAUL_LISTEN_BACKLOG", "256") or "256"))
    daemon_threads = True
    block_on_close = False


def main():
    srv = LiftHaulHTTPServer(("0.0.0.0", PORT), Handler)
    payment_stop = threading.Event()
    payment_worker = None
    if os.environ.get("PAYMENT_RECONCILIATION_AUTOMATION", "false").strip().lower() in ("1", "true", "yes", "on"):
        payment_worker = threading.Thread(
            target=_payment_reconciliation_worker, args=(payment_stop,),
            name="lifthaul-payment-reconciliation", daemon=True,
        )
        payment_worker.start()

    def _shutdown(*_):
        log.info("graceful shutdown")
        payment_stop.set()
        _shutdown_async(srv)

    signal.signal(signal.SIGINT, _shutdown)
    try:
        signal.signal(signal.SIGTERM, _shutdown)
    except Exception:
        pass
    log.info("RGO OS backend listening on :%d env=%s cors=%s", PORT, APP_ENV, CORS_ORIGINS or "(none)")
    try:
        srv.serve_forever()
    finally:
        payment_stop.set()
        srv.server_close()
        if payment_worker:
            payment_worker.join(timeout=5)


if __name__ == "__main__":
    main()
