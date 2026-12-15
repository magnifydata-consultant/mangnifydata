"""
embedding_mechanism_demo.py -- STANDALONE MECHANISM DEMO, not wired into
governed_context.py or schema.sql. Run as:

    python embedding_mechanism_demo.py

Shows the actual request/response shape for both V1 providers locked in
(OpenAI text-embedding-3-small, Gemini
gemini-embedding-001), side by side, at the shared VECTOR(1536)
dimension.

Deliberately does NOT require a live API key to be useful: if
OPENAI_API_KEY / GEMINI_API_KEY are unset in the environment, this
prints the exact request (method, URL, JSON body, headers with the key
redacted) that WOULD be sent instead of making the call -- so the
mechanism is visible today, and the same script makes real calls the
moment a key is exported, no code change needed.

Uses only the Python standard library (urllib) -- no new dependency
added to requirements.txt for what is, for now, a demo script, not
production code.

IMPORTANT, restated: embeddings from different
providers are NOT comparable, even at the same dimension -- a 1536-dim
OpenAI vector and a 1536-dim Gemini vector live in different embedding
spaces. This script only ever computes cosine similarity WITHIN one
provider's own two vectors, never across providers -- that asymmetry is
deliberate, not an oversight.
"""
import json
import math
import os
import urllib.request
import urllib.error

OPENAI_MODEL = "text-embedding-3-small"
GEMINI_MODEL = "gemini-embedding-001"
SHARED_DIMENSIONS = 1536  # locked VECTOR(1536)

# Two real table descriptions pulled from this session's actual
# governed_context_table verification run (<connection>) --
# deliberately one pair that SHOULD score similar (two payment tables)
# and nothing contrived, so the demo means something.
TEXT_A = (
    "Table payment_p2022_07 — Payment P2022 07. Domain: unspecified. "
    "Layer: Bronze. Glossary terms: none. Columns: Payment Id "
    "(payment_id): Unique identifier for each record in this table.; "
    "Customer Id (customer_id): References a record in Customer."
)
TEXT_B = (
    "Table payment_p2022_06 — Payment P2022 06. Domain: unspecified. "
    "Layer: Bronze. Glossary terms: none. Columns: Payment Id "
    "(payment_id): Unique identifier for each record in this table.; "
    "Customer Id (customer_id): References a record in Customer."
)


def _post_json(url: str, headers: dict, body: dict) -> dict:
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _redact(headers: dict) -> dict:
    redacted = dict(headers)
    for k in redacted:
        if "key" in k.lower() or "authorization" in k.lower():
            redacted[k] = redacted[k][:10] + "...REDACTED"
    return redacted


def _print_request_preview(label: str, url: str, headers: dict, body: dict) -> None:
    print(f"  [{label}] NO API KEY SET -- showing the request that would be sent, not calling it:")
    print(f"    POST {url}")
    print(f"    headers = {_redact(headers)}")
    print(f"    body    = {json.dumps(body)}")


def embed_openai(text: str, api_key: str) -> dict:
    """
    Returns {"provider", "model", "dimensions", "vector"} or, with no
    key, None after printing the request preview.
    """
    url = "https://api.openai.com/v1/embeddings"
    headers = {"Authorization": f"Bearer {api_key or 'MISSING'}", "Content-Type": "application/json"}
    body = {"input": text, "model": OPENAI_MODEL, "dimensions": SHARED_DIMENSIONS}

    if not api_key:
        _print_request_preview("OpenAI", url, headers, body)
        return None

    resp = _post_json(url, headers, body)
    vector = resp["data"][0]["embedding"]
    return {"provider": "openai", "model": OPENAI_MODEL, "dimensions": len(vector), "vector": vector}


def _normalize(vector: list) -> list:
    """
    gemini-embedding-001 SPECIFICALLY requires manual normalization for
    any output_dimensionality other than the native 3072 -- confirmed
    against Google's own docs (gemini-embedding-2 auto-normalizes,
    -001 does not). Skipping this for -001 silently produces a
    technically-valid but under-quality vector -- not an optional step.
    """
    norm = math.sqrt(sum(v * v for v in vector))
    return [v / norm for v in vector] if norm else vector


def embed_gemini(text: str, api_key: str) -> dict:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:embedContent"
    headers = {"x-goog-api-key": api_key or "MISSING", "Content-Type": "application/json"}
    body = {
        "model": f"models/{GEMINI_MODEL}",
        "content": {"parts": [{"text": text}]},
        "outputDimensionality": SHARED_DIMENSIONS,
    }

    if not api_key:
        _print_request_preview("Gemini", url, headers, body)
        return None

    resp = _post_json(url, headers, body)
    raw_vector = resp["embedding"]["values"]
    vector = _normalize(raw_vector)  # required for -001 at non-3072 dimensions, see _normalize()'s docstring
    return {"provider": "gemini", "model": GEMINI_MODEL, "dimensions": len(vector), "vector": vector}


def cosine_similarity(a: list, b: list) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    return dot / (norm_a * norm_b) if norm_a and norm_b else 0.0


def run_provider(label: str, embed_fn, api_key: str) -> None:
    print(f"\n=== {label} ({OPENAI_MODEL if label == 'OpenAI' else GEMINI_MODEL}) ===")
    result_a = embed_fn(TEXT_A, api_key)
    result_b = embed_fn(TEXT_B, api_key)

    if result_a is None or result_b is None:
        print(f"  Set {'OPENAI_API_KEY' if label == 'OpenAI' else 'GEMINI_API_KEY'} to see a real call.")
        return

    print(f"  dimensions returned : {result_a['dimensions']}")
    print(f"  vector A preview    : {[round(v, 5) for v in result_a['vector'][:6]]} ...")
    print(f"  vector B preview    : {[round(v, 5) for v in result_b['vector'][:6]]} ...")
    sim = cosine_similarity(result_a["vector"], result_b["vector"])
    print(f"  cosine similarity (payment_p2022_07 vs payment_p2022_06, SAME provider): {sim:.4f}")
    print("  (expect this HIGH -- both are near-identical Bronze payment-partition tables)")


def main():
    print("Embedding mechanism demo -- OpenAI + Gemini, side by side.")
    print("Both providers embed the SAME two real table descriptions, independently.")
    print(
        "NOTE (DECISIONS.md #72): cosine similarity is only ever computed WITHIN one "
        "provider's own vectors below -- OpenAI's and Gemini's vectors are never "
        "compared to each other, even though both are 1536-dim. Different embedding "
        "spaces, not directly comparable."
    )

    run_provider("OpenAI", embed_openai, os.environ.get("OPENAI_API_KEY"))
    run_provider("Gemini", embed_gemini, os.environ.get("GEMINI_API_KEY"))


if __name__ == "__main__":
    main()
