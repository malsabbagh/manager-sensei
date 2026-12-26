"""Optional P-Stack guidance qualification for planning personas (#117).

Evaluates the pinned ``pstack 0.15.49`` catalog separately against dedicated
planning persona policies (``planner_product``, ``planner_architect``,
``planner_tech_lead``) WITHOUT modifying or inheriting the existing ``#98``
``code`` / ``qa`` / ``review`` / ``manager`` role matrix.

Existing ``manager`` cells in ``examples/skill-methods/pack/role-matrix.json``
remain ``blocked_by_policy``. Planning persona guidance is strictly passive,
opt-in, read-only, bounded by ``max_context_bytes``, and grants zero authority.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from .core import Refusal, require, sha
from .skill_qualification import (
    ALLOWED_REDISTRIBUTION,
    build_pstack_0_15_49_catalog,
    load_opt_in_method_pack,
)

PLANNER_PERSONA_MATRIX_SCHEMA = "sensei.manager.planner-persona-matrix/1.0"
PLANNER_PERSONA_SELECTION_SCHEMA = "sensei.manager.planner-persona-selection/1.0"

PLANNER_PERSONAS: tuple[str, ...] = (
    "planner_product",
    "planner_architect",
    "planner_tech_lead",
)

STAGE_TO_PERSONA: dict[str, str] = {
    "product": "planner_product",
    "architect": "planner_architect",
    "tech_lead": "planner_tech_lead",
}

DEFAULT_MAX_CONTEXT_BYTES = 4096

_EXCLUDED_STATUS: dict[str, str] = {
    "pstack.arena": "deferred",
    "pstack.blast-radius": "deferred",
    "pstack.create-verification-skill": "deferred",
    "pstack.maintain-verification-skill": "deferred",
    "pstack.poteto-mode": "deferred",
    "pstack.setup-pstack": "rejected",
    "pstack.swarm": "deferred",
}

_PERSONA_NEEDS: dict[str, str] = {
    "planner_product": "Author requirement-bound ProductBrief outcomes, criteria, assumptions, and interview questions without inventing answers.",
    "planner_architect": "Propose acyclic module boundaries, producer/consumer interfaces, dependencies, and integration obligations linked to PM outcomes.",
    "planner_tech_lead": "Decompose architecture into bounded stories with independent evidence-qualification checks without writing code or executing tests.",
}

# Genuine owner-reviewed persona decisions for passive read-only guidance.
# Pass persona_decisions=() to inspect the pre-decision baseline where
# policy-eligible cells remain pending_human_review.
PLANNER_PERSONA_DECISIONS: tuple[dict[str, Any], ...] = (
    {
        "reviewer": "malsabbagh",
        "decision_ref": "owner-review:manager-sensei#117:2026-12-25",
        "decided_at": "2026-12-25T06:00:00Z",
        "persona": "planner_tech_lead",
        "skill_id": "pstack.principle-prove-it-works",
        "content_sha256": "3d6c482e341974cfcb8d19ebf66fb1d4274d8673af35e36d3c231a6aa9e03f25",
        "effective_text_sha256": "3d6c482e341974cfcb8d19ebf66fb1d4274d8673af35e36d3c231a6aa9e03f25",
        "policy_sha256": "14d90dfdfa70af29b3a7ad7ac6a7c7033fef4bf593759a7140fa19187cac4718",
        "max_context_bytes": DEFAULT_MAX_CONTEXT_BYTES,
        "decision": "adopted_passive_opt_in",
    },
)


def default_planner_persona_policy(persona: str) -> dict[str, Any]:
    """Return the canonical passive read-only policy for one planning persona."""
    require(
        isinstance(persona, str) and persona in PLANNER_PERSONAS,
        "invalid_persona",
        f"Unknown planning persona: {persona!r}.",
        2,
    )
    if persona == "planner_tech_lead":
        return {
            "persona": persona,
            "allowed_capabilities": ["qualify_evidence"],
            "permitted_effects": ["emit_report", "read_evidence", "read_source"],
            "allowed_redistribution": sorted(ALLOWED_REDISTRIBUTION),
            "allow_network": False,
            "allow_verification_recipe_changes": False,
            "max_context_bytes": DEFAULT_MAX_CONTEXT_BYTES,
            "grants_authority": False,
        }
    return {
        "persona": persona,
        "allowed_capabilities": [],
        "permitted_effects": ["emit_report", "read_evidence", "read_source"],
        "allowed_redistribution": sorted(ALLOWED_REDISTRIBUTION),
        "allow_network": False,
        "allow_verification_recipe_changes": False,
        "max_context_bytes": DEFAULT_MAX_CONTEXT_BYTES,
        "grants_authority": False,
    }


def _policy_sha(policy: dict[str, Any]) -> str:
    return sha(policy)


def _persona_qualification_sha(
    *,
    persona: str,
    skill_id: str,
    version: str,
    content_sha256: str,
    effective_text_sha256: str,
    policy_sha256: str,
    result: str,
    reasons: list[str],
) -> str:
    return sha({
        "persona": persona,
        "skill_id": skill_id,
        "version": version,
        "content_sha256": content_sha256,
        "effective_text_sha256": effective_text_sha256,
        "policy_sha256": policy_sha256,
        "result": result,
        "reasons": reasons,
    })


def _extract_method_bytes_and_text(
    pack: dict[str, Any] | None,
    skill_id: str,
) -> tuple[str | None, str | None, int | None]:
    if not isinstance(pack, dict):
        return None, None, None
    texts = pack.get("texts") if isinstance(pack.get("texts"), dict) else {}
    raw = texts.get(skill_id)
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", errors="replace")
        return hashlib.sha256(raw).hexdigest(), text, len(raw)
    if isinstance(raw, str):
        raw_bytes = raw.encode("utf-8")
        return hashlib.sha256(raw_bytes).hexdigest(), raw, len(raw_bytes)
    return None, None, None


def _match_persona_decision(
    decisions: tuple[dict[str, Any], ...] | list[dict[str, Any]],
    *,
    persona: str,
    skill_id: str,
    content_sha256: str,
    effective_text_sha256: str,
    policy_sha256: str,
    max_context_bytes: int,
) -> dict[str, Any] | None:
    for item in decisions:
        if not isinstance(item, dict):
            continue
        # Reject any decision targeting a non-planner role (e.g. code/review/qa/manager).
        if item.get("persona") != persona or "role" in item:
            continue
        if item.get("skill_id") != skill_id:
            continue
        if item.get("content_sha256") != content_sha256:
            continue
        if item.get("effective_text_sha256") != effective_text_sha256:
            continue
        if item.get("max_context_bytes") != max_context_bytes:
            continue
        if item.get("policy_sha256") != policy_sha256:
            continue
        return item
    return None


def evaluate_planner_persona_matrix(
    *,
    pack: dict[str, Any] | None = None,
    persona_decisions: tuple[dict[str, Any], ...] | list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Evaluate all 10 pinned ``pstack 0.15.49`` methods across the 3 planning personas."""
    catalog = build_pstack_0_15_49_catalog()
    decisions = PLANNER_PERSONA_DECISIONS if persona_decisions is None else persona_decisions
    pack_catalog = pack.get("catalog") if isinstance(pack, dict) and isinstance(pack.get("catalog"), dict) else {}

    evaluations: list[dict[str, Any]] = []
    for persona in PLANNER_PERSONAS:
        policy = default_planner_persona_policy(persona)
        pol_sha = _policy_sha(policy)
        allowed_caps = set(policy["allowed_capabilities"])
        permitted_fx = set(policy["permitted_effects"])
        max_bytes = int(policy["max_context_bytes"])

        for skill_id in sorted(catalog.keys()):
            manifest = catalog[skill_id]
            pack_entry = pack_catalog.get(skill_id) if isinstance(pack_catalog.get(skill_id), dict) else None
            caps = set(manifest.get("capabilities") or ())
            fx = set(manifest.get("effect_categories") or ())
            reasons: list[str] = []

            excluded = _EXCLUDED_STATUS.get(skill_id)
            if excluded is not None:
                reasons.append(f"upstream_method_{excluded}")

            disallowed_fx = sorted(fx - permitted_fx)
            if disallowed_fx:
                reasons.append("effect_not_permitted:" + ",".join(disallowed_fx))

            disallowed_caps = sorted(caps - allowed_caps)
            if disallowed_caps:
                reasons.append("capability_not_allowed:" + ",".join(disallowed_caps))

            if manifest.get("modifies_verification_recipe"):
                reasons.append("modifies_verification_recipe")

            text_sha, _text, text_bytes = _extract_method_bytes_and_text(pack, skill_id)
            if text_bytes is not None and text_bytes > max_bytes:
                reasons.append("context_bytes_exceeded")

            # Use the pack's verified digests when loaded from disk; otherwise record catalog state.
            content_sha = str((pack_entry or {}).get("content_sha256") or "")
            effective_sha = str((pack_entry or {}).get("effective_text_sha256") or content_sha)

            if not reasons:
                result = "eligible"
            else:
                result = "blocked"

            matched = (
                _match_persona_decision(
                    decisions,
                    persona=persona,
                    skill_id=skill_id,
                    content_sha256=content_sha,
                    effective_text_sha256=effective_sha,
                    policy_sha256=pol_sha,
                    max_context_bytes=max_bytes,
                )
                if (result == "eligible" and content_sha)
                else None
            )
            if result == "eligible":
                if matched is not None and matched.get("decision") == "adopted_passive_opt_in":
                    review_decision = "adopted_passive_opt_in"
                    review_status = "reviewed_passive_opt_in"
                elif matched is not None and matched.get("decision") in ("deferred", "rejected"):
                    review_decision = str(matched["decision"])
                    review_status = "reviewed_" + review_decision
                else:
                    review_decision = "pending_human_review"
                    review_status = "pending_human_review"
            else:
                if excluded == "deferred":
                    review_decision = "deferred_by_upstream"
                elif excluded == "rejected":
                    review_decision = "rejected_by_upstream"
                else:
                    review_decision = "blocked_by_policy"
                review_status = "not_applicable"

            q_sha = _persona_qualification_sha(
                persona=persona,
                skill_id=skill_id,
                version=str(manifest.get("version") or "0.15.49"),
                content_sha256=content_sha,
                effective_text_sha256=effective_sha,
                policy_sha256=pol_sha,
                result=result,
                reasons=sorted(reasons),
            )
            evaluations.append({
                "persona": persona,
                "stage_need": _PERSONA_NEEDS[persona],
                "skill_id": skill_id,
                "version": str(manifest.get("version") or "0.15.49"),
                "content_sha256": content_sha or None,
                "effective_text_sha256": effective_sha or None,
                "text_sha256_verified": bool(text_sha and content_sha and text_sha == content_sha),
                "context_bytes": text_bytes,
                "max_context_bytes": max_bytes,
                "policy_sha256": pol_sha,
                "qualification_sha256": q_sha,
                "result": result,
                "review_decision": review_decision,
                "review_status": review_status,
                "human_review": (
                    {
                        "reviewer": matched["reviewer"],
                        "decision_ref": matched["decision_ref"],
                        "decided_at": matched["decided_at"],
                    }
                    if matched is not None
                    else None
                ),
                "reasons": sorted(reasons),
                "grants_authority": False,
                "inherits_role_approval": False,
            })

    summary_by_persona: dict[str, dict[str, Any]] = {}
    for persona in PLANNER_PERSONAS:
        rows = [r for r in evaluations if r["persona"] == persona]
        eligible = [r["skill_id"] for r in rows if r["result"] == "eligible"]
        adopted = [r["skill_id"] for r in rows if r["review_decision"] == "adopted_passive_opt_in"]
        summary_by_persona[persona] = {
            "eligible_methods": eligible,
            "adopted_methods": adopted,
            "status": "eligible_methods_available" if eligible else "no_eligible_method",
        }

    return {
        "schema": PLANNER_PERSONA_MATRIX_SCHEMA,
        "inherits_98_role_matrix": False,
        "grants_authority": False,
        "summary_by_persona": summary_by_persona,
        "evaluations": evaluations,
    }


def select_planner_persona_methods(
    *,
    persona: str,
    requested_methods: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    pack_dir: Path | str | None = None,
    persona_decisions: tuple[dict[str, Any], ...] | list[dict[str, Any]] | None = None,
    max_context_bytes: int | None = None,
) -> dict[str, Any]:
    """Select qualified optional/required guidance for ONE planning persona.

    - Standalone operation without ``pack_dir`` succeeds when all requests are optional.
    - Optional missing/blocked/unqualified requests are omitted with explicit reasons.
    - Required missing/blocked/tampered/over-limit requests raise ``Refusal`` pre-call.
    - ``observed`` always starts empty; call ``mark_observed_methods`` against exact
      transmitted bytes to record actual inclusion.
    """
    require(
        isinstance(persona, str) and persona in PLANNER_PERSONAS,
        "invalid_persona",
        f"Unknown planning persona: {persona!r}.",
        2,
    )
    policy = default_planner_persona_policy(persona)
    byte_limit = int(policy["max_context_bytes"]) if max_context_bytes is None else int(max_context_bytes)
    require(byte_limit >= 1, "invalid_contract", "max_context_bytes must be positive.", 2)

    pack: dict[str, Any] | None = None
    pack_error: str | None = None
    if pack_dir is not None:
        try:
            pack = load_opt_in_method_pack(pack_dir)
        except Refusal as exc:
            pack_error = exc.code

    selected: list[dict[str, Any]] = []
    omitted: list[dict[str, Any]] = []

    if not requested_methods:
        return {
            "schema": PLANNER_PERSONA_SELECTION_SCHEMA,
            "persona": persona,
            "status": "base_job_usable",
            "pack_loaded": pack is not None,
            "selected": [],
            "omitted": [],
            "observed": [],
            "grants_authority": False,
        }

    matrix = evaluate_planner_persona_matrix(pack=pack, persona_decisions=persona_decisions)
    row_by_skill = {
        r["skill_id"]: r
        for r in matrix["evaluations"]
        if r["persona"] == persona
    }

    total_bytes = 0
    for req in requested_methods:
        if not isinstance(req, dict) or not isinstance(req.get("skill_id"), str) or not req["skill_id"].strip():
            raise Refusal("invalid_contract", "Each requested persona method must specify a nonempty skill_id.", 2)
        skill_id = req["skill_id"].strip()
        required = bool(req.get("required", False))

        def _omit_or_refuse(code: str, reason: str) -> None:
            if required:
                raise Refusal(code, f"Required method {skill_id!r} for {persona!r} refused: {reason}", 3)
            omitted.append({"skill_id": skill_id, "required": False, "reason": code, "detail": reason})

        if pack_dir is None:
            _omit_or_refuse("missing_required_method" if required else "pack_not_provided", "No method pack supplied.")
            continue
        if pack_error is not None or pack is None:
            _omit_or_refuse(pack_error or "missing_required_method", f"Method pack could not be verified ({pack_error}).")
            continue

        row = row_by_skill.get(skill_id)
        if row is None:
            _omit_or_refuse("unqualified_method", "Method not in qualified pstack 0.15.49 catalog.")
            continue
        if row["result"] != "eligible":
            _omit_or_refuse("blocked_by_policy", "; ".join(row["reasons"]) or "blocked_by_policy")
            continue
        if row["review_decision"] != "adopted_passive_opt_in":
            _omit_or_refuse("unqualified_method", f"Persona review decision is {row['review_decision']!r}.")
            continue

        actual_sha, text, text_bytes = _extract_method_bytes_and_text(pack, skill_id)
        if actual_sha is None or text is None or text_bytes is None:
            _omit_or_refuse("missing_required_method" if required else "optional_method_unavailable", "Method text unavailable in pack.")
            continue
        if row["content_sha256"] and actual_sha != row["content_sha256"]:
            raise Refusal(
                "content_digest_mismatch",
                f"Method {skill_id!r} text digest mismatch against verified pack manifest.",
                3,
            )
        if total_bytes + text_bytes > byte_limit:
            _omit_or_refuse(
                "context_bytes_exceeded",
                f"Including {skill_id!r} ({text_bytes} bytes) exceeds max_context_bytes ({byte_limit}).",
            )
            continue

        total_bytes += text_bytes
        selected.append({
            "skill_id": skill_id,
            "version": row["version"],
            "persona": persona,
            "content_sha256": row["content_sha256"],
            "effective_text_sha256": row["effective_text_sha256"],
            "qualification_sha256": row["qualification_sha256"],
            "context_bytes": text_bytes,
            "text": text,
        })

    return {
        "schema": PLANNER_PERSONA_SELECTION_SCHEMA,
        "persona": persona,
        "status": "methods_selected" if selected else "base_job_usable",
        "pack_loaded": pack is not None,
        "selected": selected,
        "omitted": omitted,
        "observed": [],
        "grants_authority": False,
    }


def method_omission_references(omitted: list[dict[str, Any]] | None) -> list[dict[str, str]]:
    """Expose only stable omission identifiers, never selector diagnostics."""
    return [{"skill_id": item["skill_id"], "reason": item["reason"]} for item in omitted or ()]


def mark_observed_methods(
    selection_record: dict[str, Any],
    transmitted_request_bytes: bytes | str,
) -> dict[str, Any]:
    """Return a copy of ``selection_record`` with ``observed`` verified by exact JSON field match.

    Parses the transmitted JSON wire payload and checks ``method_guidance``
    entries strictly (no loose substring matching), so unrelated fragments,
    prefixes, or quotes appearing in other fields are never recorded as observed.
    """
    wire_text = (
        transmitted_request_bytes.decode("utf-8", errors="strict")
        if isinstance(transmitted_request_bytes, (bytes, bytearray))
        else str(transmitted_request_bytes)
    )
    try:
        parsed = json.loads(wire_text)
    except ValueError:
        parsed = None

    observed: list[dict[str, str]] = []
    guidance_field = parsed.get("method_guidance") if isinstance(parsed, dict) else None
    if isinstance(guidance_field, list):
        for item in selection_record.get("selected") or ():
            if not isinstance(item, dict):
                continue
            sid = str(item.get("skill_id") or "")
            body = item.get("text")
            if not isinstance(body, str) or not body:
                continue
            matched = False
            for entry in guidance_field:
                if isinstance(entry, str) and entry == body:
                    matched = True
                    break
                if isinstance(entry, dict) and entry.get("skill_id") == sid and entry.get("text") == body:
                    matched = True
                    break
            if matched:
                observed.append({
                    "skill_id": sid,
                    "version": str(item.get("version") or ""),
                    "content_sha256": str(item.get("content_sha256") or ""),
                })
    elif isinstance(guidance_field, str):
        for item in selection_record.get("selected") or ():
            if not isinstance(item, dict):
                continue
            sid = str(item.get("skill_id") or "")
            body = item.get("text")
            if isinstance(body, str) and body and guidance_field == body:
                observed.append({
                    "skill_id": sid,
                    "version": str(item.get("version") or ""),
                    "content_sha256": str(item.get("content_sha256") or ""),
                })
    updated = dict(selection_record)
    updated["observed"] = observed
    return updated


__all__ = [
    "DEFAULT_MAX_CONTEXT_BYTES",
    "PLANNER_PERSONAS",
    "PLANNER_PERSONA_DECISIONS",
    "PLANNER_PERSONA_MATRIX_SCHEMA",
    "PLANNER_PERSONA_SELECTION_SCHEMA",
    "STAGE_TO_PERSONA",
    "default_planner_persona_policy",
    "evaluate_planner_persona_matrix",
    "mark_observed_methods",
    "method_omission_references",
    "select_planner_persona_methods",
]
