"""HTTP interface: explicit HTML and JSON routes.

No generic filesystem serving. Only `/` and `/eligibility` expose HTML; every
other path is a 404. Access is gated by Jarvis navigation during the temporary
public-embed deployment.
"""

import datetime
import hmac
import json
import logging
import os
import re
import secrets
import time

from flask import Flask, Response, jsonify, request
from werkzeug.exceptions import HTTPException

from . import sheets
from .config import get_config
from .errors import (
    NotFoundError,
    PayloadTooLargeError,
    ValidationError,
    register_error_handlers,
)

log = logging.getLogger("vf_app")

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DASHBOARD_HTML = os.path.join(BASE_DIR, "euler_vf.html")
ELIGIBILITY_HTML = os.path.join(BASE_DIR, "euler_loan_eligibility.html")

def _serve_html(path):
    with open(path, "r", encoding="utf-8") as fh:
        return Response(fh.read(), mimetype="text/html")


def _structured_log(route, op, alias, outcome, started):
    """Redacted structured log line: route, op, worksheet alias, outcome,
    latency. Never logs request/response bodies, secrets or Sheet rows."""
    latency_ms = int((time.monotonic() - started) * 1000)
    log.info("route=%s op=%s worksheet=%s outcome=%s latency_ms=%s",
             route, op, alias or "-", outcome, latency_ms)


def create_app(config=None, adapter=None):
    """Application factory. Optionally inject a Config and a Sheets adapter
    (used by tests); otherwise the process-cached defaults are used."""
    cfg = config or get_config()

    app = Flask(__name__)
    # Reject oversized bodies before parsing (Werkzeug raises 413).
    app.config["MAX_CONTENT_LENGTH"] = cfg.max_request_bytes

    register_error_handlers(app)

    def _adapter():
        return adapter if adapter is not None else sheets.get_adapter(cfg)

    # ── Security headers ──────────────────────────────────────────────────
    @app.after_request
    def _security_headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault(
            "Referrer-Policy", "strict-origin-when-cross-origin"
        )
        resp.headers.setdefault(
            "Content-Security-Policy",
            "frame-ancestors https://jarvis.eulerlogistics.com "
            "https://staging-jarvis.eulerlogistics.com",
        )
        return resp

    # ── Body helpers ──────────────────────────────────────────────────────
    def _json_body():
        # MAX_CONTENT_LENGTH already guards size; double-check Content-Length so
        # an oversized body maps to 413 before we ever parse it.
        clen = request.content_length
        if clen is not None and clen > cfg.max_request_bytes:
            raise PayloadTooLargeError()
        try:
            data = request.get_json(force=True, silent=False)
        except HTTPException:
            # Werkzeug raises 413 (too large) or 400 (bad request); let the
            # registered handlers map these to stable statuses.
            raise
        except Exception as exc:  # malformed JSON
            raise ValidationError("Malformed JSON body") from exc
        if not isinstance(data, dict):
            raise ValidationError("Request body must be a JSON object")
        return data

    def _validate_keys(alias, source):
        """Ensure every composite match key is present and non-empty."""
        missing = [k for k in sheets.MATCH_KEYS[alias]
                   if not str(source.get(k, "")).strip()]
        if missing:
            raise ValidationError("Missing required field(s)")

    def _require(source, *names):
        """Return the named fields, rejecting any that are absent or blank.

        Values are stringified without an `or ""` fallback so a JSON `0` (a legal
        ESP) survives as "0" rather than collapsing to blank. Returned values are
        whitespace-stripped.
        """
        values = []
        for name in names:
            raw = source.get(name, "")
            value = "" if raw is None else str(raw).strip()
            if not value:
                raise ValidationError("Missing required field(s)")
            values.append(value)
        return values

    # ── Pages ─────────────────────────────────────────────────────────────
    @app.route("/")
    def index():
        return _serve_html(DASHBOARD_HTML)

    @app.route("/eligibility")
    def eligibility():
        return _serve_html(ELIGIBILITY_HTML)

    @app.route("/health")
    def health():
        # Readiness only: confirms the process is up and configuration loaded.
        # Never touches Sheets and never discloses secret values.
        return jsonify({"status": "ok", "config_loaded": True})

    # ── Bootstrap: whole initial read model in one response ───────────────
    @app.route("/api/bootstrap", methods=["GET"])
    def bootstrap():
        started = time.monotonic()
        try:
            ad = _adapter()
            model = {alias: ad.read(alias) for alias in sheets.BOOTSTRAP_ALIASES}
            _structured_log("/api/bootstrap", "read", "*", "ok", started)
            return jsonify(model)
        except Exception:
            _structured_log("/api/bootstrap", "read", "*", "error", started)
            raise

    @app.route("/api/bootstrap_all", methods=["GET"])
    def bootstrap_all():
        """The dashboard's whole initial read model in ONE request.

        The page needs 15 worksheets. Fetched as 15 parallel /api/<alias> calls
        they land on 15 separate serverless instances, share no caches, and cost
        ~3 Google requests each - ~45 requests inside a two-second burst, against
        a quota of 60 reads per minute per user. The overflow came back as 429s,
        which surfaced to the user as sporadic 502s on whichever sheets lost the
        race. read_many() serves the identical data in 2 Google requests.
        """
        started = time.monotonic()
        try:
            data = _adapter().read_many(sheets.INITIAL_LOAD_ALIASES)
            # pinHash must never leave the process, exactly as the dedicated
            # /api/dpirr_users handler guarantees.
            data["dpirr_users"] = [
                {"name": r.get("name", ""), "isAdmin": r.get("isAdmin", "")}
                for r in data.get("dpirr_users", []) if r.get("name")
            ]
            _structured_log("/api/bootstrap_all", "read", "*", "ok", started)
            return jsonify(data)
        except Exception:
            _structured_log("/api/bootstrap_all", "read", "*", "error", started)
            raise

    # ── Per-resource reads ────────────────────────────────────────────────
    @app.route("/api/<alias>", methods=["GET"])
    def api_get(alias):
        if alias not in sheets.READ_ALIASES:
            raise NotFoundError()
        started = time.monotonic()
        try:
            data = _adapter().read(alias)
            _structured_log(f"/api/{alias}", "read", alias, "ok", started)
            return jsonify(data)
        except Exception:
            _structured_log(f"/api/{alias}", "read", alias, "error", started)
            raise

    # ── Per-resource writes (upsert / snapshot append) ────────────────────
    @app.route("/api/<alias>", methods=["POST"])
    def api_post(alias):
        started = time.monotonic()
        body = _json_body()
        ad = _adapter()
        try:
            if alias == "snapshots":
                ad.append_snapshot(body)
            elif alias in sheets.UPSERT_ALIASES:
                _validate_keys(alias, body)
                keys = {k: body[k] for k in sheets.MATCH_KEYS[alias]}
                ad.upsert(alias, keys, body)
            else:
                raise NotFoundError()
            _structured_log(f"/api/{alias}", "write", alias, "ok", started)
            return jsonify({"ok": True})
        except Exception:
            _structured_log(f"/api/{alias}", "write", alias, "error", started)
            raise

    # ── Per-resource deletes (full composite key from query string) ───────
    @app.route("/api/<alias>", methods=["DELETE"])
    def api_delete(alias):
        if alias not in sheets.DELETE_ALIASES:
            raise NotFoundError()
        started = time.monotonic()
        args = request.args
        _validate_keys(alias, args)
        keys = {k: args[k] for k in sheets.MATCH_KEYS[alias]}
        try:
            _adapter().delete(alias, keys)
            _structured_log(f"/api/{alias}", "delete", alias, "ok", started)
            return jsonify({"ok": True})
        except Exception:
            _structured_log(f"/api/{alias}", "delete", alias, "error", started)
            raise

    # ── DP/IRR: the shapes the generic alias routes cannot express ────────
    # Werkzeug prefers static rules over converter rules, so every route below
    # wins over /api/<alias> for its exact path.

    @app.route("/api/dpirr_entries_bulk", methods=["POST"])
    def dpirr_entries_bulk():
        """Append many entries in one Sheets call (bulk order creation)."""
        started = time.monotonic()
        body = _json_body()
        entries = body.get("entries")
        if (not isinstance(entries, list) or not entries
                or not all(isinstance(e, dict) for e in entries)):
            raise ValidationError("entries must be a non-empty list of objects")
        try:
            added = _adapter().append_rows("dpirr_entries", entries)
            _structured_log("/api/dpirr_entries_bulk", "write", "dpirr_entries",
                            "ok", started)
            return jsonify({"ok": True, "result": {"added": added}})
        except Exception:
            _structured_log("/api/dpirr_entries_bulk", "write", "dpirr_entries",
                            "error", started)
            raise

    @app.route("/api/dpirr_entries_high_dp", methods=["POST"])
    def dpirr_entries_high_dp():
        """Set the "high DP by customer" answer on many entries in one batched
        write (one customer + financier's entries are answered together)."""
        started = time.monotonic()
        body = _json_body()
        ids = body.get("ids")
        value = str(body.get("highDpByCustomer", "")).strip().lower()
        if (not isinstance(ids, list) or not ids or len(ids) > 500
                or not all(isinstance(i, str) and i.strip() for i in ids)):
            raise ValidationError("ids must be a non-empty list of entry ids")
        if value not in ("true", "false"):
            raise ValidationError("highDpByCustomer must be true or false")
        try:
            updated = _adapter().bulk_update_by_ids(
                "dpirr_entries", "id", ids, {"highDpByCustomer": value})
            _structured_log("/api/dpirr_entries_high_dp", "write",
                            "dpirr_entries", "ok", started)
            return jsonify({"ok": True, "result": {"updated": updated}})
        except Exception:
            _structured_log("/api/dpirr_entries_high_dp", "write",
                            "dpirr_entries", "error", started)
            raise

    @app.route("/api/dpirr_variants_bulk", methods=["POST"])
    def dpirr_variants_bulk():
        """Bulk upsert a product's models + variants in a fixed number of Sheets
        calls, so an uploaded spreadsheet of any size cannot trip write limits."""
        started = time.monotonic()
        body = _json_body()
        (product,) = _require(body, "product")
        rows = body.get("rows")
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise ValidationError("rows must be a list of objects")
        try:
            ad = _adapter()
            new_models, all_variants, stats = sheets.plan_variant_bulk(
                product, rows, ad.read("dpirr_models"), ad.read("dpirr_variants"))
            if new_models:
                ad.append_rows("dpirr_models", new_models)
            ad.replace_all("dpirr_variants", all_variants)
            _structured_log("/api/dpirr_variants_bulk", "write",
                            "dpirr_variants", "ok", started)
            return jsonify({"ok": True, "result": stats})
        except Exception:
            _structured_log("/api/dpirr_variants_bulk", "write",
                            "dpirr_variants", "error", started)
            raise

    @app.route("/api/dpirr_products_rename", methods=["POST"])
    def dpirr_products_rename():
        """Rename a product and cascade the rename to its models and variants."""
        started = time.monotonic()
        body = _json_body()
        old_name, new_name = _require(body, "oldName", "newName")
        try:
            ad = _adapter()
            ad.upsert("dpirr_products", {"name": old_name}, {"name": new_name})
            ad.bulk_update("dpirr_models", {"product": old_name},
                           {"product": new_name})
            ad.bulk_update("dpirr_variants", {"product": old_name},
                           {"product": new_name})
            _structured_log("/api/dpirr_products_rename", "write",
                            "dpirr_products", "ok", started)
            return jsonify({"ok": True})
        except Exception:
            _structured_log("/api/dpirr_products_rename", "write",
                            "dpirr_products", "error", started)
            raise

    @app.route("/api/dpirr_models_rename", methods=["POST"])
    def dpirr_models_rename():
        """Rename a model and cascade the rename to its variants."""
        started = time.monotonic()
        body = _json_body()
        product, old_name, new_name = _require(body, "product", "oldName",
                                               "newName")
        try:
            ad = _adapter()
            ad.upsert("dpirr_models", {"product": product, "name": old_name},
                      {"product": product, "name": new_name})
            ad.bulk_update("dpirr_variants",
                           {"product": product, "model": old_name},
                           {"model": new_name})
            _structured_log("/api/dpirr_models_rename", "write", "dpirr_models",
                            "ok", started)
            return jsonify({"ok": True})
        except Exception:
            _structured_log("/api/dpirr_models_rename", "write", "dpirr_models",
                            "error", started)
            raise

    @app.route("/api/dpirr_variants", methods=["POST"])
    def dpirr_variants_save():
        """Add or update a variant. Matching on oldVariant (when supplied) is what
        makes a rename land on the existing row instead of creating a new one.

        esp is REQUIRED: upsert rewrites the whole row, so accepting a missing esp
        would blank an existing variant's price on a rename.
        """
        started = time.monotonic()
        body = _json_body()
        product, model, variant, esp = _require(body, "product", "model",
                                                "variant", "esp")
        raw_old = body.get("oldVariant", "")
        old_variant = str(raw_old).strip() if raw_old is not None else ""
        old_variant = old_variant or variant
        try:
            ad = _adapter()
            ad.upsert(
                "dpirr_variants",
                {"product": product, "model": model, "variant": old_variant},
                {"product": product, "model": model, "variant": variant,
                 "esp": esp},
            )
            if old_variant != variant:
                # Renaming a variant must carry its state-ESP overrides along.
                ad.bulk_update(
                    "dpirr_variant_state_esp",
                    {"product": product, "model": model, "variant": old_variant},
                    {"variant": variant},
                )
            _structured_log("/api/dpirr_variants", "write", "dpirr_variants",
                            "ok", started)
            return jsonify({"ok": True})
        except Exception:
            _structured_log("/api/dpirr_variants", "write", "dpirr_variants",
                            "error", started)
            raise

    @app.route("/api/dpirr_variants", methods=["DELETE"])
    def dpirr_variants_delete():
        """Delete a variant and cascade-delete any state-ESP overrides on it."""
        started = time.monotonic()
        product, model, variant = _require(request.args, "product", "model",
                                           "variant")
        try:
            ad = _adapter()
            ad.delete("dpirr_variants",
                      {"product": product, "model": model, "variant": variant})
            ad.bulk_delete("dpirr_variant_state_esp",
                          {"product": product, "model": model,
                           "variant": variant})
            _structured_log("/api/dpirr_variants", "delete", "dpirr_variants",
                            "ok", started)
            return jsonify({"ok": True})
        except Exception:
            _structured_log("/api/dpirr_variants", "delete", "dpirr_variants",
                            "error", started)
            raise

    @app.route("/api/dpirr_products", methods=["DELETE"])
    def dpirr_products_delete():
        """Delete a product and cascade-delete all its models, variants, and
        any state-ESP overrides on those variants."""
        started = time.monotonic()
        (name,) = _require(request.args, "name")
        try:
            ad = _adapter()
            ad.delete("dpirr_products", {"name": name})
            ad.bulk_delete("dpirr_models", {"product": name})
            ad.bulk_delete("dpirr_variants", {"product": name})
            ad.bulk_delete("dpirr_variant_state_esp", {"product": name})
            _structured_log("/api/dpirr_products", "delete", "dpirr_products",
                            "ok", started)
            return jsonify({"ok": True})
        except Exception:
            _structured_log("/api/dpirr_products", "delete", "dpirr_products",
                            "error", started)
            raise

    @app.route("/api/dpirr_models", methods=["DELETE"])
    def dpirr_models_delete():
        """Delete a model and cascade-delete all its variants and any
        state-ESP overrides on those variants."""
        started = time.monotonic()
        product, name = _require(request.args, "product", "name")
        try:
            ad = _adapter()
            ad.delete("dpirr_models", {"product": product, "name": name})
            ad.bulk_delete("dpirr_variants", {"product": product, "model": name})
            ad.bulk_delete("dpirr_variant_state_esp",
                          {"product": product, "model": name})
            _structured_log("/api/dpirr_models", "delete", "dpirr_models", "ok",
                            started)
            return jsonify({"ok": True})
        except Exception:
            _structured_log("/api/dpirr_models", "delete", "dpirr_models",
                            "error", started)
            raise

    @app.route("/api/dpirr_months", methods=["DELETE"])
    def dpirr_months_delete():
        """Delete a month view and cascade-delete every entry filed under it."""
        started = time.monotonic()
        (month_id,) = _require(request.args, "id")
        try:
            ad = _adapter()
            ad.delete("dpirr_months", {"id": month_id})
            ad.bulk_delete("dpirr_entries", {"monthId": month_id})
            _structured_log("/api/dpirr_months", "delete", "dpirr_months", "ok",
                            started)
            return jsonify({"ok": True})
        except Exception:
            _structured_log("/api/dpirr_months", "delete", "dpirr_months",
                            "error", started)
            raise

    # ── TA/IF: the one shape the generic alias routes cannot express ──────
    @app.route("/api/taif_dealers", methods=["DELETE"])
    def taif_dealers_delete():
        """Remove a dealer from TA/IF and cascade-delete its partner mappings.

        Mappings go first, the dealer row second: if the second step fails the
        dealer is still listed (with no mappings), which is visible and safe to
        retry. The other order could strand hidden mappings that silently
        reappear if the same dealer were added again. A fixed number of Sheets
        calls whatever the mapping count (bulk_delete is one batched write).
        """
        started = time.monotonic()
        dealer, location = _require(request.args, "dealer", "location")
        try:
            ad = _adapter()
            ad.bulk_delete("taif_mapping", {"dealer": dealer, "location": location})
            ad.delete("taif_dealers", {"dealer": dealer, "location": location})
            _structured_log("/api/taif_dealers", "delete", "taif_dealers", "ok",
                            started)
            return jsonify({"ok": True})
        except Exception:
            _structured_log("/api/taif_dealers", "delete", "taif_dealers",
                            "error", started)
            raise

    # ── DP/IRR user identity (PIN-protected, no full login) ────────────────
    # These endpoints return {"ok": False, "error": "..."} with a normal 200 for
    # every *expected* business outcome (wrong PIN, unknown name, duplicate
    # name) — never an HTTP error status. The client's fetch wrapper rejects
    # non-2xx responses, so a 4xx/5xx here would surface as a generic "server
    # error" instead of the specific, actionable message the UI shows. HTTP
    # error statuses are reserved for genuinely exceptional cases: a malformed
    # request (ValidationError, 400) or a real Sheets failure (raised by the
    # adapter as UpstreamError/UpstreamTimeoutError, 502/504).

    @app.route("/api/dpirr_users", methods=["GET"])
    def dpirr_users_list():
        """List registered users. pinHash is never sent to the client."""
        started = time.monotonic()
        try:
            rows = _adapter().read("dpirr_users")
            out = [{"name": r.get("name", ""), "isAdmin": r.get("isAdmin", "")}
                   for r in rows if r.get("name")]
            _structured_log("/api/dpirr_users", "read", "dpirr_users", "ok",
                            started)
            return jsonify(out)
        except Exception:
            _structured_log("/api/dpirr_users", "read", "dpirr_users", "error",
                            started)
            raise

    @app.route("/api/dpirr_users_register", methods=["POST"])
    def dpirr_users_register():
        started = time.monotonic()
        body = _json_body()
        name, pin = _require(body, "name", "pin")
        try:
            ad = _adapter()
            existing = ad.read("dpirr_users")
            if any(r.get("name", "").strip().lower() == name.lower()
                   for r in existing):
                _structured_log("/api/dpirr_users_register", "write",
                                "dpirr_users", "rejected", started)
                return jsonify({
                    "ok": False,
                    "error": "This name is already registered — pick a "
                             "different name or verify with your existing PIN",
                })
            ad.upsert("dpirr_users", {"name": name}, {
                "name": name,
                "pinHash": sheets.hash_dpirr_pin(name, pin),
                "isAdmin": "false",
                "createdAt": datetime.datetime.utcnow().isoformat(
                    timespec="seconds") + "Z",
            })
            _structured_log("/api/dpirr_users_register", "write", "dpirr_users",
                            "ok", started)
            return jsonify({"ok": True, "name": name, "isAdmin": False})
        except Exception:
            _structured_log("/api/dpirr_users_register", "write", "dpirr_users",
                            "error", started)
            raise

    @app.route("/api/dpirr_users_verify", methods=["POST"])
    def dpirr_users_verify():
        started = time.monotonic()
        body = _json_body()
        name, pin = _require(body, "name", "pin")
        try:
            rows = _adapter().read("dpirr_users")
            match = next((r for r in rows
                         if r.get("name", "").strip().lower() == name.lower()),
                        None)
            outcome = "ok"
            if not match:
                result = {"ok": False, "error": "User not found"}
                outcome = "rejected"
            elif match.get("pinHash", "") != sheets.hash_dpirr_pin(name, pin):
                result = {"ok": False, "error": "Incorrect PIN"}
                outcome = "rejected"
            else:
                result = {
                    "ok": True,
                    "name": match.get("name"),
                    "isAdmin": str(match.get("isAdmin", "")).lower() == "true",
                }
            _structured_log("/api/dpirr_users_verify", "read", "dpirr_users",
                            outcome, started)
            return jsonify(result)
        except Exception:
            _structured_log("/api/dpirr_users_verify", "read", "dpirr_users",
                            "error", started)
            raise

    @app.route("/api/dpirr_users_change_pin", methods=["POST"])
    def dpirr_users_change_pin():
        started = time.monotonic()
        body = _json_body()
        name, old_pin, new_pin = _require(body, "name", "oldPin", "newPin")
        try:
            ad = _adapter()
            rows = ad.read("dpirr_users")
            match = next((r for r in rows
                         if r.get("name", "").strip().lower() == name.lower()),
                        None)
            if not match:
                _structured_log("/api/dpirr_users_change_pin", "write",
                                "dpirr_users", "rejected", started)
                return jsonify({"ok": False, "error": "User not found"})
            if match.get("pinHash", "") != sheets.hash_dpirr_pin(name, old_pin):
                _structured_log("/api/dpirr_users_change_pin", "write",
                                "dpirr_users", "rejected", started)
                return jsonify({"ok": False, "error": "Current PIN is incorrect"})
            ad.upsert("dpirr_users", {"name": match.get("name")}, {
                "name": match.get("name"),
                "pinHash": sheets.hash_dpirr_pin(name, new_pin),
                "isAdmin": match.get("isAdmin", ""),
                "createdAt": match.get("createdAt", ""),
            })
            _structured_log("/api/dpirr_users_change_pin", "write",
                            "dpirr_users", "ok", started)
            return jsonify({"ok": True})
        except Exception:
            _structured_log("/api/dpirr_users_change_pin", "write",
                            "dpirr_users", "error", started)
            raise

    @app.route("/api/dpirr_users_reset_pin", methods=["POST"])
    def dpirr_users_reset_pin():
        """Admin sets a new PIN for a user who forgot theirs.

        The PIN is stored only as a salted-by-name hash, so it can't be read
        back; the only recovery is to overwrite it. The caller proves they are
        an admin with their own PIN (there are no sessions in this app), and the
        target keeps their name, role and createdAt. Cost: 1 read + 1 upsert,
        regardless of how many users exist.
        """
        started = time.monotonic()
        body = _json_body()
        admin_name, admin_pin, name, new_pin = _require(
            body, "adminName", "adminPin", "name", "newPin")
        path = "/api/dpirr_users_reset_pin"
        try:
            ad = _adapter()
            rows = ad.read("dpirr_users")

            def _find(who):
                return next((r for r in rows
                             if r.get("name", "").strip().lower() == who.lower()),
                            None)

            admin = _find(admin_name)
            if (not admin
                    or admin.get("pinHash", "") !=
                    sheets.hash_dpirr_pin(admin_name, admin_pin)):
                _structured_log(path, "write", "dpirr_users", "rejected",
                                started)
                return jsonify({"ok": False, "error": "Incorrect admin PIN"})
            if str(admin.get("isAdmin", "")).lower() != "true":
                _structured_log(path, "write", "dpirr_users", "rejected",
                                started)
                return jsonify({"ok": False,
                                "error": "Only admins can reset a PIN"})
            target = _find(name)
            if not target:
                _structured_log(path, "write", "dpirr_users", "rejected",
                                started)
                return jsonify({"ok": False, "error": "User not found"})
            if target.get("name", "").strip().lower() == \
                    admin.get("name", "").strip().lower():
                _structured_log(path, "write", "dpirr_users", "rejected",
                                started)
                return jsonify({"ok": False,
                                "error": "Use Change PIN for your own account"})
            ad.upsert("dpirr_users", {"name": target.get("name")}, {
                "name": target.get("name"),
                "pinHash": sheets.hash_dpirr_pin(target.get("name"), new_pin),
                "isAdmin": target.get("isAdmin", ""),
                "createdAt": target.get("createdAt", ""),
            })
            _structured_log(path, "write", "dpirr_users", "ok", started)
            return jsonify({"ok": True, "name": target.get("name")})
        except Exception:
            _structured_log(path, "write", "dpirr_users", "error", started)
            raise

    # ── Team view: one admin, a password, members and hierarchy ───────────
    # The Team view has a single user, "admin". Its password is kept in the
    # Team_Admin tab of the Google Sheet as a salted hash (never in the code,
    # the settings or the page). There are no sessions or tokens in this app, so
    # every Team call carries the password and is checked here; nothing about the
    # team leaves the server without it. As with the DP/IRR users above, a
    # refused request is HTTP 200 with {"ok": false, "error": ...}; 4xx is kept
    # for malformed requests.

    TEAM_USERNAME = "admin"
    TEAM_ID_RE = re.compile(r"^M(\d+)$")
    TEAM_EMAIL_RE = re.compile(r"^[^\s@,;]+@[^\s@,;]+\.[^\s@,;]{2,}$")

    def _tstr(v):
        return "" if v is None else str(v).strip()

    def _tlow(v):
        return _tstr(v).lower()

    def _t_public(row):
        return {"memberId": _tstr(row.get("memberId")), "name": _tstr(row.get("name")),
                "role": _tstr(row.get("role")), "reportsTo": _tstr(row.get("reportsTo")),
                "email": _tstr(row.get("email")), "mobile": _tstr(row.get("mobile")),
                "aliases": _tstr(row.get("aliases"))}

    def _t_members(rows):
        return [_t_public(r) for r in rows if _tstr(r.get("memberId"))]

    def _t_find(rows, member_id):
        key = _tlow(member_id)
        return next((r for r in rows if _tlow(r.get("memberId")) == key), None)

    def _t_refuse(route, op, started, message):
        _structured_log(route, op, "team_members", "rejected", started)
        return jsonify({"ok": False, "error": message})

    def _t_admin_row(ad):
        """The admin row of Team_Admin. A missing row is created (blank), so the person
        setting the password just finds the row waiting for them in the sheet."""
        rows = ad.read("team_admin")
        row = next((r for r in rows if _tlow(r.get("username")) == TEAM_USERNAME), None)
        if row is None:
            row = {"username": TEAM_USERNAME, "password": "", "passwordHash": "", "salt": "", "updatedAt": ""}
            ad.upsert("team_admin", {"username": TEAM_USERNAME}, row)
        return row

    def _t_denied(ad, body):
        """None when the admin password in the request is right, else the reason."""
        row = _t_admin_row(ad)
        pending = _tstr(row.get("password"))
        if pending:
            # A new password was typed into the sheet: replace it by its salted hash right away,
            # whether or not this request is the right one, so it never lingers in readable form.
            salt = secrets.token_hex(16)
            row = {"username": TEAM_USERNAME, "password": "", "salt": salt,
                   "passwordHash": sheets.hash_team_admin_password(pending, salt),
                   "updatedAt": datetime.datetime.utcnow().isoformat(timespec="seconds") + "Z"}
            ad.upsert("team_admin", {"username": TEAM_USERNAME}, row)
        salt, stored = _tstr(row.get("salt")), _tstr(row.get("passwordHash"))
        if not salt or not stored:
            return ("The admin password is not set yet. Open the Team_Admin tab of the Google Sheet and "
                    "type it into the \"password\" cell of the admin row.")
        given = _tstr(body.get("password")) if body.get("password") is not None else ""
        try:
            same = hmac.compare_digest(sheets.hash_team_admin_password(given, salt), stored)
        except ValueError:                      # a hand-edited, malformed salt
            same = False
        if _tlow(body.get("username") or TEAM_USERNAME) != TEAM_USERNAME or not same:
            time.sleep(0.4)                     # slows down password guessing
            return "Incorrect password"
        return None

    @app.route("/api/team_names", methods=["GET"])
    def team_names():
        """Just the NAMES of the team members, for the VF RM / VF POC pick-lists of the Dealer
        Master. Deliberately open (no password): it is what the Dealer Master already shows
        on every row, and it carries no role, email, mobile or reporting line."""
        started = time.monotonic()
        try:
            rows = _adapter().read("team_members")
            seen, names = set(), []
            for r in rows:
                n = _tstr(r.get("name"))
                if n and n.lower() not in seen:
                    seen.add(n.lower())
                    names.append(n)
            names.sort(key=lambda n: n.lower())
            _structured_log("/api/team_names", "read", "team_members", "ok", started)
            return jsonify({"ok": True, "names": names})
        except Exception:
            _structured_log("/api/team_names", "read", "team_members", "error", started)
            raise

    @app.route("/api/team_directory", methods=["GET"])
    def team_directory():
        """The whole Team tab, read-only, for any dashboard user: members, roles, reporting lines,
        email and mobile. Changing anything (team_save / team_delete) still needs the admin password."""
        started = time.monotonic()
        try:
            rows = _adapter().read("team_members")
            _structured_log("/api/team_directory", "read", "team_members", "ok", started)
            return jsonify({"ok": True, "members": _t_members(rows)})
        except Exception:
            _structured_log("/api/team_directory", "read", "team_members", "error", started)
            raise

    @app.route("/api/team_signin", methods=["POST"])
    def team_signin():
        started = time.monotonic()
        body = _json_body()
        _require(body, "password")
        try:
            denied = _t_denied(_adapter(), body)
            if denied:
                return _t_refuse("/api/team_signin", "read", started, denied)
            rows = _adapter().read("team_members")
            _structured_log("/api/team_signin", "read", "team_members", "ok", started)
            return jsonify({"ok": True, "members": _t_members(rows)})
        except Exception:
            _structured_log("/api/team_signin", "read", "team_members", "error", started)
            raise

    # ── FI Dashboard data ─────────────────────────────────────────────────
    # Case counts (month / financier / financed / product / model / state / city / cases / complete), no customer
    # details. Anyone can read them; replacing them needs the admin password. Until the first upload the page shows the
    # copy shipped in data/fi_cases_seed.json. Rows travel as arrays in the order of FI_CASES_HEADERS to keep ~10,000
    # rows small, and an upload is sent in parts so each request stays under the body-size limit.
    FI_CASES_SEED = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "fi_cases_seed.json")
    FI_CASES_MAX_PART_ROWS = 4000

    def _fi_seed():
        try:
            with open(FI_CASES_SEED, encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return None

    @app.route("/api/fi_cases", methods=["GET"])
    def fi_cases():
        started = time.monotonic()
        try:
            ad = _adapter()
            rows = ad.read("fi_cases")
            cols = sheets.FI_CASES_HEADERS
            if rows:
                meta_rows = ad.read("fi_cases_meta")
                meta = {str(r.get("label", "")): str(r.get("value", "")) for r in meta_rows if r.get("label")}
                out = {"ok": True, "source": "sheet", "columns": cols,
                       "rows": [[r.get(c, "") for c in cols] for r in rows], "meta": meta}
            else:
                seed = _fi_seed()
                out = {"ok": True, "source": "seed" if seed else "empty",
                       "columns": (seed or {}).get("columns", cols),
                       "rows": (seed or {}).get("rows", []), "meta": (seed or {}).get("meta", {})}
            _structured_log("/api/fi_cases", "read", "fi_cases", "ok", started)
            return jsonify(out)
        except Exception:
            _structured_log("/api/fi_cases", "read", "fi_cases", "error", started)
            raise

    @app.route("/api/fi_cases_save", methods=["POST"])
    def fi_cases_save():
        started = time.monotonic()
        body = _json_body()
        _require(body, "password")
        try:
            ad = _adapter()
            denied = _t_denied(ad, body)
            if denied:
                return _t_refuse("/api/fi_cases_save", "write", started, denied)
            part, parts, rows = body.get("part"), body.get("parts"), body.get("rows")
            if (not isinstance(part, int) or not isinstance(parts, int) or isinstance(part, bool)
                    or parts < 1 or not 0 <= part < parts or not isinstance(rows, list)):
                raise ValidationError("part, parts and rows are required")
            if len(rows) > FI_CASES_MAX_PART_ROWS:
                raise ValidationError("Too many rows in one part")
            cols = sheets.FI_CASES_HEADERS
            records = []
            for r in rows:
                if not isinstance(r, list) or len(r) != len(cols):
                    raise ValidationError("Each row needs %d values" % len(cols))
                records.append(dict(zip(cols, r)))
            if part == 0:
                ensure = getattr(ad, "ensure_headers", None)
                if ensure:
                    ensure("fi_cases", cols)
                ad.replace_all("fi_cases", records)
            elif records:
                ad.append_rows("fi_cases", records)
            if part == parts - 1:
                meta = body.get("meta") if isinstance(body.get("meta"), dict) else {}
                ad.replace_all("fi_cases_meta", [{"label": str(k), "value": str(v)} for k, v in meta.items()])
            _structured_log("/api/fi_cases_save", "write", "fi_cases", "ok", started)
            return jsonify({"ok": True, "saved": len(records), "part": part, "parts": parts})
        except Exception:
            _structured_log("/api/fi_cases_save", "write", "fi_cases", "error", started)
            raise

    def _t_cycle(rows, member_id, new_parent_id):
        """True when making new_parent_id the manager of member_id would loop."""
        parent_of = {_tlow(r.get("memberId")): _tlow(r.get("reportsTo")) for r in rows}
        seen, cur = set(), _tlow(new_parent_id)
        while cur and cur not in seen:
            if cur == _tlow(member_id):
                return True
            seen.add(cur)
            cur = parent_of.get(cur, "")
        return False

    @app.route("/api/team_save", methods=["POST"])
    def team_save():
        """Add a member (no memberId) or update one (memberId given)."""
        started = time.monotonic()
        body = _json_body()
        member = body.get("member")
        if not isinstance(member, dict):
            raise ValidationError("Missing required field(s)")
        _require(body, "password")
        name, role = _require(member, "name", "role")
        try:
            denied = _t_denied(_adapter(), body)
            if denied:
                return _t_refuse("/api/team_save", "write", started, denied)
            ad = _adapter()
            rows = ad.read("team_members")
            member_id = _tstr(member.get("memberId"))
            existing = _t_find(rows, member_id) if member_id else None
            if member_id and not existing:
                return _t_refuse("/api/team_save", "write", started, "That member no longer exists.")
            email = _tstr(member.get("email"))
            if email and not TEAM_EMAIL_RE.match(email):
                return _t_refuse("/api/team_save", "write", started, "Email must be one valid address.")
            mobile = re.sub(r"[\s\-]", "", _tstr(member.get("mobile")))
            if mobile and not re.match(r"^[6-9]\d{9}$", mobile):
                return _t_refuse("/api/team_save", "write", started, "Mobile must be 10 digits starting with 6 to 9.")
            if existing:
                canon_id = _tstr(existing.get("memberId"))
            else:
                top = max([int(m.group(1)) for m in
                           (TEAM_ID_RE.match(_tstr(r.get("memberId"))) for r in rows) if m] or [0])
                canon_id = "M%03d" % (top + 1)
            reports_to = _tstr(member.get("reportsTo"))
            if reports_to:
                boss = _t_find(rows, reports_to)
                if not boss:
                    return _t_refuse("/api/team_save", "write", started, "The person chosen in Reports to is not on the team.")
                reports_to = _tstr(boss.get("memberId"))
                if _tlow(reports_to) == _tlow(canon_id) or _t_cycle(rows, canon_id, reports_to):
                    return _t_refuse("/api/team_save", "write", started,
                                     "That would make the reporting line loop back on itself.")
            row = {"memberId": canon_id, "name": name[:80], "role": role[:60], "reportsTo": reports_to,
                   "email": email[:120], "mobile": mobile, "aliases": _tstr(member.get("aliases"))[:300],
                   "createdAt": _tstr(existing.get("createdAt")) if existing else
                   datetime.datetime.utcnow().isoformat(timespec="seconds") + "Z"}
            ad.upsert("team_members", {"memberId": canon_id}, row)
            _structured_log("/api/team_save", "write", "team_members", "ok", started)
            return jsonify({"ok": True, "memberId": canon_id, "members": _t_members(ad.read("team_members"))})
        except Exception:
            _structured_log("/api/team_save", "write", "team_members", "error", started)
            raise

    @app.route("/api/team_delete", methods=["POST"])
    def team_delete():
        """Remove one member. Refused while other members still report to them."""
        started = time.monotonic()
        body = _json_body()
        _require(body, "password")
        (target_id,) = _require(body, "memberId")
        try:
            denied = _t_denied(_adapter(), body)
            if denied:
                return _t_refuse("/api/team_delete", "delete", started, denied)
            ad = _adapter()
            rows = ad.read("team_members")
            target = _t_find(rows, target_id)
            if not target:
                return _t_refuse("/api/team_delete", "delete", started, "That member no longer exists.")
            n = sum(1 for r in rows if _tlow(r.get("reportsTo")) == _tlow(target.get("memberId")))
            if n:
                return _t_refuse("/api/team_delete", "delete", started,
                                 "%d member%s still report%s to %s. Move them to someone else first."
                                 % (n, "" if n == 1 else "s", "s" if n == 1 else "", _tstr(target.get("name"))))
            ad.delete("team_members", {"memberId": _tstr(target.get("memberId"))})
            _structured_log("/api/team_delete", "delete", "team_members", "ok", started)
            return jsonify({"ok": True, "members": _t_members(ad.read("team_members"))})
        except Exception:
            _structured_log("/api/team_delete", "delete", "team_members", "error", started)
            raise

    return app
