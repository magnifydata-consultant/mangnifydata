"""
set_answer_policy.py. How a workspace answers a question
no pre-built fact covers.

  facts_only   pre-built facts and metrics only; otherwise declines (default)
  facts_first  pre-built facts and metrics FIRST; if none covers the question,
               fall back to searching the underlying tables and building the
               answer dynamically -- the "trusted knowledge first, then
               dynamic" flow
  sql_first    legacy

  python set_answer_policy.py --tenant-id T --policy facts_first
  python set_answer_policy.py --tenant-id T --show
"""
from __future__ import annotations

import argparse
import sys

import database
import layer3_retrieval


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Set or show a workspace's answer policy.")
    p.add_argument("--tenant-id", required=True)
    p.add_argument("--policy", choices=["facts_only", "facts_first", "sql_first"])
    p.add_argument("--actor", default="set_answer_policy_cli")
    p.add_argument("--show", action="store_true")
    a = p.parse_args(argv)
    if a.policy:
        layer3_retrieval.set_answer_policy(a.tenant_id, a.policy, a.actor)
        print(f"answer_policy for '{a.tenant_id}' set to '{a.policy}'.")
    policy, _th, narration = layer3_retrieval.get_routing_config(a.tenant_id)
    row = database.fetch_one("SELECT 1 FROM fact_routing_config WHERE tenant_id = :t", {"t": a.tenant_id})
    print(f"Current: answer_policy={policy}, narration_mode={narration}"
          + ("" if row else "  (no fact_routing_config row -- deployment defaults)"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
