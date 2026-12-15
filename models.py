"""
models.py -- (step 2): the MODEL PER PURPOSE, with the defaults the user accepted:

- For the CONSULTANT PATH only (the model uses steps 1-2 added): UNDERSTANDING sources (understand / second look /
  refine), WRITING LAYER SQL (generation / regeneration), PROPOSING ENTITIES. Everything on the chat configuration --
  descriptions, glossary helpers, and AI ANSWERING (the semantic / AI layer, step 3) -- is unchanged.
- One choice per workspace per purpose: model, reasoning effort (none / low / medium / high), max tokens -- set by an
  ADMIN with a reason; audited (`model_choice_set` / `model_choice_cleared`) and journalled.
- NOTHING CHANGES UNTIL SOMEONE CHOOSES: an unset purpose uses the environment's settings (`consultant.settings()`).
  The consultant never picks its own model.
- Checked, not guessed: a model name of letters, digits and . _ : / -; `test` makes ONE tiny call and saves nothing;
  a model without a known price (`chat_llm.KNOWN_PRICING`) is allowed with a warning -- its calls are logged with an
  UNKNOWN cost, not zero (the Cost page counts them).

    python models.py show  --tenant-id T
    python models.py set   --tenant-id T --purpose layer_sql --model gpt-4o-mini --effort low --max-tokens 8000
                           --admin E --reason R
    python models.py clear --tenant-id T --purpose layer_sql --admin E --reason R
    python models.py test  --tenant-id T --purpose layer_sql [--model M --effort E]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from typing import Any, Dict, List, Optional

import connections
import database
import engagement

PURPOSES = {
    "understanding": ("Understanding sources", ["consultant_understand", "consultant_second_look", "consultant_refine"]),
    "layer_sql": ("Writing layer SQL", ["layer_generation", "layer_regeneration"]),
    "entity_proposals": ("Proposing entities", ["entity_proposals"]),
}
EFFORTS = ("none", "low", "medium", "high")
_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,99}$")


class ModelChoiceError(ValueError):
    """A model choice that cannot be saved -- in plain words."""


def _check_purpose(purpose: str) -> None:
    if purpose not in PURPOSES:
        raise ModelChoiceError(f"'{purpose}' is not a purpose -- choose {', '.join(PURPOSES)}.")


def _choice(tenant_id: str, purpose: str) -> Optional[Dict[str, Any]]:
    return database.fetch_one("SELECT * FROM model_choice WHERE tenant_id = :t AND purpose = :p",
                              {"t": tenant_id, "p": purpose})


def settings_for(tenant_id: str, purpose: str) -> Dict[str, Any]:
    """The consultant settings for this purpose: the workspace's choice, else the environment's (unchanged)."""
    import consultant
    _check_purpose(purpose)
    s = consultant.settings()
    c = _choice(tenant_id, purpose)
    if c:
        s = dict(s, model=c["model"], reasoning_effort=None if c["reasoning_effort"] == "none" else c["reasoning_effort"],
                 max_tokens=int(c["max_tokens"]))
    return s


def _priced(model: str) -> bool:
    import chat_llm
    return any(m == model for (_, m) in chat_llm.KNOWN_PRICING)


def show(tenant_id: str) -> List[Dict[str, Any]]:
    out = []
    for p, (label, logged_as) in PURPOSES.items():
        s, c = settings_for(tenant_id, p), _choice(tenant_id, p)
        out.append({"purpose": p, "label": label, "logged_as": logged_as, "model": s["model"],
                    "reasoning_effort": s["reasoning_effort"] or "none", "max_tokens": s["max_tokens"],
                    "source": f"chosen by {c['set_by']}" if c else "default (environment)",
                    "reason": c["reason"] if c else None, "priced": _priced(s["model"])})
    return out


def set_choice(tenant_id: str, purpose: str, model: str, reasoning_effort: str, max_tokens: int, actor: str,
               reason: str) -> Dict[str, Any]:
    """ADMIN ONLY. This workspace's model for one purpose -- with a reason. Returns {"warnings": [...]}."""
    admin = connections.require_admin(actor)
    _check_purpose(purpose)
    model = (model or "").strip()
    if not _MODEL.match(model):
        raise ModelChoiceError(f"'{model}' is not a model name -- letters, digits and . _ : / - only.")
    if reasoning_effort not in EFFORTS:
        raise ModelChoiceError(f"The reasoning effort is one of {', '.join(EFFORTS)} -- not '{reasoning_effort}'.")
    try:
        max_tokens = int(max_tokens)
    except (TypeError, ValueError):
        max_tokens = -1
    if not 1000 <= max_tokens <= 200000:
        raise ModelChoiceError("The max tokens must be between 1,000 and 200,000.")
    if not (reason or "").strip():
        raise ModelChoiceError("Please give the reason -- it is kept with the choice.")
    database.execute(
        "INSERT INTO model_choice (tenant_id, purpose, model, reasoning_effort, max_tokens, reason, set_by) VALUES "
        "(:t, :p, :m, :e, :x, :r, :by) ON CONFLICT (tenant_id, purpose) DO UPDATE SET model = EXCLUDED.model, "
        "reasoning_effort = EXCLUDED.reasoning_effort, max_tokens = EXCLUDED.max_tokens, reason = EXCLUDED.reason, "
        "set_by = EXCLUDED.set_by, set_at = now()",
        {"t": tenant_id, "p": purpose, "m": model, "e": reasoning_effort, "x": max_tokens, "r": reason.strip(),
         "by": admin["email"]})
    warnings = [] if _priced(model) else [f"'{model}' has no known price -- cost cannot be shown for this model "
                                          f"(its calls are logged with an unknown cost)."]
    details = {"purpose": purpose, "model": model, "reasoning_effort": reasoning_effort, "max_tokens": max_tokens,
               "reason": reason.strip()}
    database.execute("INSERT INTO governance_audit_log (tenant_id, action, actor, details) VALUES (:t, "
                     "'model_choice_set', :u, :d)", {"t": tenant_id, "u": admin["email"], "d": json.dumps(details)})
    engagement.record(tenant_id, "decision", f"{PURPOSES[purpose][0]}: {model} (reasoning {reasoning_effort}, "
                                             f"{max_tokens:,} tokens) chosen by {admin['email']} -- {reason.strip()}.",
                      source_key=f"model_choice:{purpose}:{json.dumps(details, sort_keys=True)[:200]}",
                      actor=admin["email"])
    return {"warnings": warnings}


def clear_choice(tenant_id: str, purpose: str, actor: str, reason: str) -> None:
    """ADMIN ONLY. Back to the environment's settings for this purpose."""
    admin = connections.require_admin(actor)
    _check_purpose(purpose)
    if not (reason or "").strip():
        raise ModelChoiceError("Please give the reason -- it is kept with the change.")
    database.execute("DELETE FROM model_choice WHERE tenant_id = :t AND purpose = :p", {"t": tenant_id, "p": purpose})
    database.execute("INSERT INTO governance_audit_log (tenant_id, action, actor, details) VALUES (:t, "
                     "'model_choice_cleared', :u, :d)",
                     {"t": tenant_id, "u": admin["email"], "d": json.dumps({"purpose": purpose,
                                                                           "reason": reason.strip()})})
    engagement.record(tenant_id, "decision", f"{PURPOSES[purpose][0]}: back to the default by {admin['email']} -- "
                                             f"{reason.strip()}.",
                      source_key=f"model_choice:{purpose}:cleared:{reason.strip()[:80]}", actor=admin["email"])


def test(tenant_id: str, purpose: str, model: Optional[str] = None, reasoning_effort: Optional[str] = None,
         call=None) -> Dict[str, Any]:
    """ONE tiny call with these settings -- does the provider accept the model? Saves nothing."""
    import consultant
    s = settings_for(tenant_id, purpose)
    if model:
        s = dict(s, model=model.strip())
    if reasoning_effort:
        s = dict(s, reasoning_effort=None if reasoning_effort == "none" else reasoning_effort)
    try:
        call = call or consultant._caller(tenant_id, s)
        r = call("Reply with the word OK.", "OK?", max_tokens=64, temperature=0.0)
        return {"ok": True, "model": s["model"], "answer": (r.get("text") or "")[:40]}
    except Exception as exc:  # noqa: BLE001 -- the provider's own words
        return {"ok": False, "model": s["model"], "error": str(exc).splitlines()[0][:300] if str(exc) else
                type(exc).__name__}


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="The model per purpose (DECISIONS.md #389).")
    p.add_argument("cmd", choices=["show", "set", "clear", "test"])
    p.add_argument("--tenant-id", required=True)
    p.add_argument("--purpose")
    p.add_argument("--model")
    p.add_argument("--effort")
    p.add_argument("--max-tokens", type=int, default=32000)
    p.add_argument("--admin")
    p.add_argument("--reason", default="")
    a = p.parse_args(argv)
    try:
        if a.cmd == "show":
            for g in show(a.tenant_id):
                print(f"{g['label']}: {g['model']} (reasoning {g['reasoning_effort']}, {g['max_tokens']:,} tokens) -- "
                      f"{g['source']}" + ("" if g["priced"] else " -- no known price"))
        elif a.cmd == "set":
            r = set_choice(a.tenant_id, a.purpose or "", a.model or "", a.effort or "", a.max_tokens, a.admin or "",
                           a.reason)
            print("Saved." + "".join(f" WARNING: {w}" for w in r["warnings"]))
        elif a.cmd == "clear":
            clear_choice(a.tenant_id, a.purpose or "", a.admin or "", a.reason)
            print("Back to the default.")
        else:
            r = test(a.tenant_id, a.purpose or "", a.model, a.effort)
            print(f"{r['model']}: " + ("accepted." if r["ok"] else f"NOT accepted -- {r['error']}"))
            return 0 if r["ok"] else 2
        return 0
    except (ValueError, connections.NotAdminError) as exc:
        print(f"NOT DONE: {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
