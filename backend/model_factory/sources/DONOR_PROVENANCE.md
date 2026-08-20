# MF-1A source-ingestion donor provenance

This module is an adapted, repository-independent implementation. It does not
import the `novelagent` package, open its SQLite database, or share its runtime
data directory.

Read-only donor repository:

- Local path is deliberately not part of the source contract.
- Commit: `bf5accfc8ac5a5192f2b9e6cd488cf09c06e4769`
- Tag: `novel-agent-delivery-NA-006`
- Extraction: `git archive <commit> -- <allowlisted paths>`

Adapted behavior and fixed donor blobs:

| MF-1A target | Donor file | donor blob SHA-1 | adaptation |
|---|---|---:|---|
| `registry.py`, `base.py`, `models.py` | `backend/novelagent/corpus/importer/{registry,base,models}.py` | `1d35861f` / `098daf06` / `d8ac3d6b` | contract/interface adaptation; no repository DTOs |
| `encoding.py`, `txt.py` | `backend/novelagent/corpus/importer/encoding.py`, `adapters/txt.py` | `75ec4a89` / `34313193` | original-byte decoding retained; CR/LF is deliberately not normalized |
| `structure.py`, `paragraphs.py` | `backend/novelagent/corpus/importer/structure.py`, `paragraphs.py` | `d5b87b01` / `fa5b051e` | rewritten with MF dataclasses and CR/LF/CRLF coordinates |
| `epub.py`, `limits.py` | `backend/novelagent/corpus/importer/epub.py`, `adapters/epub.py`, `limits.py` | `f530f3d3` / `7832f861` / `e6f3c809` | strict ZIP path/duplicate/resource gates and direct OPF/spine parsing |
| `chunking.py` | `backend/novelagent/corpus/chunker.py` | `803683ea` | stable plan/member/hash fields added |
| `binder.py` | `backend/novelagent/corpus/extract/atomic_binder.py` | `4d4bb2f0` | exact-all-occurrences retained; fuzzy is manual-only |
| `assets.py` | `backend/novelagent/corpus/importer/asset_store.py` | `90dda45f` | independent non-sharing CAS with hash verification |

Exact donor blob hashes recorded during audit include:

- `limits.py`: `e6f3c809507beb58a2f5dd4bc9da5d861331594f`
- `epub.py`: `f530f3d3ed6e8265b8482da64cf66695c1c1743d`
- `adapters/txt.py`: `34313193646df6a10ff717f1e325db57fea66a93`
- `adapters/epub.py`: `7832f86140c11155e897800afe1827091d92f6e6`
- `paragraphs.py`: `fa5b051e5321b935f9fc51d8c92d64668d2e75cd`
- `models.py`: `d8ac3d6b609513fab4142a729140a18580c371e5`
- `base.py`: `098daf06b6f228bb71aa93e1c8ab77c548fb7e65`
- `registry.py`: `1d35861f0c0fbec2c8e5098918806cb24a1af850`
- `encoding.py`: `75ec4a89d4a0f868b150e7d88fed4691f53e58cd`
- `structure.py`: `d5b87b0180bfe32689cda722990573cf7b2156bc`
- `chunker.py`: `803683ea0a2cf02b2b23ac8e09804fb54410269e`
- `atomic_binder.py`: `4d4bb2f0825a44b8d3d48f0da454522870f2f164`
- `asset_store.py`: `90dda45f3af91b515524a716479b6f7674c1a01c`

The Model Factory `mf0/evaluation_service.py::_all_occurrences` and
`_bind_quote` supplied the additional closed-world rule: the model provides a
quote, while program code enumerates exact source slices. `exact_unique` alone
is promotable; ambiguous and fuzzy candidates require a human choice;
not-found has no evidence candidate.
