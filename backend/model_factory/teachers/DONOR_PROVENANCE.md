# MF-3 Provider donor provenance

The model-discovery and OpenAI-compatible request adapters were selectively adapted from the
read-only Novel-Agent donor at:

- `backend/novelagent/gateway/model_catalog.py`
- `backend/novelagent/gateway/providers/openai_compat.py`
- `backend/novelagent/gateway/redact.py`

Only bounded model discovery, URL normalization, transient credential redaction, response-size
limits, usage extraction and retry classification were retained. Novel-Agent routing, pricing,
circuit breaker, streaming event contracts and database repositories were deliberately not copied.
