"""
calibrate_facts.py -- steps 3/6. Measures how well
the facts-first bypass/floor thresholds actually perform against realistic
questions, and (optionally) writes calibrated thresholds to
fact_routing_config -- replacing the 0.85/0.60 placeholders inherited from
metric matching with numbers measured against this tenant's own facts and
embedding model.

Usage
-----
    python calibrate_facts.py --tenant-id <tenant> --connection-id <connection>
    python calibrate_facts.py --tenant-id <tenant> --apply
    python calibrate_facts.py --tenant-id <tenant> --questions-per-fact 5 --negatives 8

Gated by governance.llm_call_allowed(requires_samples=True): this both
generates paraphrased questions FROM real fact content and embeds them --
the same exposure class as the checked-answer step (fact_answer_check),
not the metadata-only exposure of embedding a descriptor.

Every real, billed call (question generation + embedding) is logged the
same way run_embeddings.py's batch runs are: printed progress, a final
summary, nothing silent.
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from typing import Any, Dict, List, Optional

import chat_llm
import credential_security
import database
import fact_calibration as cal
import governance
import layer3_retrieval as l3

# negative questions are about ordinary things a
# business database would never store as a fact -- not adversarial, just
# realistic "wrong" traffic. Mixed with per-fact questions so the bypass/
# floor thresholds are set against BOTH classes, not tuned on positives alone.
_GENERIC_NEGATIVES = [
    "what's the weather like today", "who won the game last night",
    "how do I reset my password", "what time does the office close",
    "can you recommend a good restaurant nearby", "what's the capital of France",
    "how many holidays does the company observe", "what's my manager's phone number",
]


def _active_connection_ids(tenant_id: str, connection_id: Optional[str]) -> List[str]:
    if connection_id:
        return [connection_id]
    return [c["connection_id"] for c in governance.list_active_source_connections(tenant_id)]


def _reviewed_facts(tenant_id: str, connection_ids: List[str]) -> List[Dict[str, Any]]:
    return database.fetch_all(
        "SELECT DISTINCT f.fact_id, f.fact_text, f.searchable_text FROM intelligence_fact f "
        "JOIN intelligence_fact_source s ON s.fact_id = f.fact_id "
        "WHERE f.tenant_id = :tid AND f.active_flag = TRUE AND f.is_reviewed = TRUE "
        "  AND f.fact_type <> 'metric_value' AND f.embedding_vector IS NOT NULL "
        "  AND s.connection_id = ANY(:cids)",
        {"tid": tenant_id, "cids": connection_ids},
    )


def generate_questions(tenant_id: str, fact: Dict[str, Any], n: int):
    msgs = cal.build_question_messages(fact["searchable_text"] or "", fact["fact_text"] or "", n)
    res = chat_llm.call_chat(tenant_id, msgs[0]["content"], msgs[1]["content"], max_tokens=300, temperature=0.7,
                             log_context={"purpose": "calibration_question_gen", "table_id": None,
                                          "column_name": None, "context_manifest": {"fact_id": fact["fact_id"]}})
    return cal.parse_questions(res.get("text") or "")[:n], res.get("tokens", 0), res.get("cost") or 0.0


def rank_against_facts(question_vector: List[float], tenant_id: str, connection_id: Optional[str], k: int):
    cands = l3.fetch_fact_candidates(tenant_id, connection_id, question_vector, k=k)
    return [(c["fact_id"], c["similarity"]) for c in cands]


def run(tenant_id: str, connection_id: Optional[str], questions_per_fact: int, n_negatives: int,
       apply: bool, actor: str) -> Dict[str, Any]:
    if not governance.llm_call_allowed(tenant_id, requires_samples=True):
        return {"status": "declined", "reason": "llm_mode must be METADATA_AND_SAMPLES for calibration "
                "(it generates and embeds questions FROM real fact content)."}
    conn_ids = _active_connection_ids(tenant_id, connection_id)
    if not conn_ids:
        return {"status": "declined", "reason": "No active SOURCE connection(s) to calibrate against."}
    facts = _reviewed_facts(tenant_id, conn_ids)
    if not facts:
        return {"status": "declined", "reason": "No reviewed, embedded facts to calibrate against yet."}

    config = l3.get_implementation_config(tenant_id)
    if config is None:
        return {"status": "declined", "reason": "No active Implementation embedding provider configured."}
    api_key = credential_security.decrypt_credential(config["credential"])
    model, dims = config["model"], config["dimensions"]

    print(f"Calibrating against {len(facts)} reviewed fact(s) across {len(conn_ids)} connection(s)...")
    samples: List[cal.Sample] = []
    gen_tokens = gen_cost = embed_tokens = 0.0
    for i, f in enumerate(facts, 1):
        try:
            questions, tok, cost = generate_questions(tenant_id, f, questions_per_fact)
        except Exception as exc:  # noqa: BLE001 -- one fact's generation failing must not abort the run
            print(f"  [{i}/{len(facts)}] question generation failed for {f['fact_id']}: {exc}")
            continue
        gen_tokens += tok
        gen_cost += cost
        for q in questions:
            qvec, etok = l3._embed_text(q, api_key, model, dims)
            embed_tokens += etok
            ranked = rank_against_facts(qvec, tenant_id, connection_id, cal.TOP_K)
            samples.append(cal.Sample(q, f["fact_id"], ranked))
        print(f"  [{i}/{len(facts)}] {f['fact_id']}: {len(questions)} question(s)")

    negatives = random.sample(_GENERIC_NEGATIVES, min(n_negatives, len(_GENERIC_NEGATIVES)))
    for q in negatives:
        qvec, etok = l3._embed_text(q, api_key, model, dims)
        embed_tokens += etok
        ranked = rank_against_facts(qvec, tenant_id, connection_id, cal.TOP_K)
        samples.append(cal.Sample(q, None, ranked))

    if not samples:
        return {"status": "failed", "reason": "No samples generated -- every fact's question generation failed."}

    suggested = cal.suggest_thresholds(samples)
    bypass = suggested["bypass"] if suggested["bypass"] is not None else 0.99  # unreachable -> always adjudicate
    floor = suggested["floor"] if suggested["floor"] is not None else 0.0
    report = cal.evaluate(samples, bypass, floor)
    report["suggested_thresholds"] = suggested
    report["n_facts_covered"] = len({s.expected_fact_id for s in samples if s.expected_fact_id})
    report["n_facts_total"] = len(facts)
    report["cost_usd"] = {"question_generation": round(gen_cost, 6),
                          "embedding": round((embed_tokens / 1_000_000) * l3.EMBED_PRICE_PER_1M.get(model, 0), 6)}

    print("\n--- Calibration report ---")
    print(json.dumps(report, indent=2, default=str))

    if apply:
        write_calibration(tenant_id, suggested, report, actor)
        print(f"\nApplied: bypass={suggested['bypass']} floor={suggested['floor']}"
              + (" (direct answers disabled -- every match will be checked)" if suggested["bypass"] is None else ""))
    else:
        print("\n--dry-run (default): nothing written. Re-run with --apply to store these thresholds.")

    return {"status": "ok", "report": report, "applied": apply}


def write_calibration(tenant_id: str, suggested: Dict[str, Any], report: Dict[str, Any], actor: str) -> None:
    """Store calibrated thresholds in fact_routing_config.

    this writes THRESHOLDS only -- it must never change a
    tenant's answer policy. A fresh row takes fact_router.DEFAULT_POLICY
    (facts_only since); an existing row keeps whatever policy the tenant
    chose (the ON CONFLICT branch never touches answer_policy). The previous
    version hardcoded 'facts_first' on insert, so the documented next step
    after ("run calibrate_facts.py --apply") silently switched a
    default-policy tenant from facts_only to facts_first -- live SQL fallback
    turned ON with nobody choosing it.
    """
    import fact_router
    database.execute(
        """
        INSERT INTO fact_routing_config (tenant_id, answer_policy, fact_bypass_similarity, fact_floor_similarity,
                                         direct_bypass_disabled, calibrated_at, calibration_report, updated_by)
        VALUES (:tid, :policy, :bypass, :floor, :disabled, now(), CAST(:report AS JSONB), :actor)
        ON CONFLICT (tenant_id) DO UPDATE SET
            fact_bypass_similarity = EXCLUDED.fact_bypass_similarity,
            fact_floor_similarity = EXCLUDED.fact_floor_similarity,
            direct_bypass_disabled = EXCLUDED.direct_bypass_disabled,
            calibrated_at = EXCLUDED.calibrated_at, calibration_report = EXCLUDED.calibration_report,
            updated_by = EXCLUDED.updated_by, updated_at = now()
        """,
        {"tid": tenant_id, "policy": fact_router.DEFAULT_POLICY, "bypass": suggested["bypass"],
         "floor": suggested["floor"], "disabled": suggested["bypass"] is None,
         "report": json.dumps(report, default=str), "actor": actor},
    )


def _parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Measure and (optionally) apply facts-first thresholds.")
    p.add_argument("--tenant-id", required=True)
    p.add_argument("--connection-id", default=None, help="Omit to use every active SOURCE connection.")
    p.add_argument("--questions-per-fact", type=int, default=3)
    p.add_argument("--negatives", type=int, default=8, help="Generic off-topic questions to include (max 8).")
    p.add_argument("--apply", action="store_true", help="Write the suggested thresholds to fact_routing_config.")
    p.add_argument("--actor", default="calibrate_facts_cli")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(argv)
    result = run(args.tenant_id, args.connection_id, args.questions_per_fact, args.negatives, args.apply, args.actor)
    if result["status"] != "ok":
        print(f"Calibration not run: {result['reason']}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
