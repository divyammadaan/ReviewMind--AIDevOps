# Model comparison (2026-11-30 21:45)

1 fault(s) per model, fallback off, automatic approval. A small sample: it shows how these runs went, not a general ranking.

| Model | Fixed | Avg tokens | Avg time to propose | Avg est. cost per repair |
|---|---|---|---|---|
| groq:openai/gpt-oss-120b | 1/1 | 3947 | 4.0s | $0.00092 |
| groq:openai/gpt-oss-20b | 1/1 | 3880 | 2.1s | $0.00044 |
| gemini:gemini-3.5-flash-lite | 1/1 | 4266 | 4.1s | $0.00275 |
| openrouter:nvidia/nemotron-3.5-lightning:free | 1/1 | 6473 | 27.6s | $0.00000 |

| Model | Fault | Result | Tokens | Note |
|---|---|---|---|---|
| groq:openai/gpt-oss-120b | cart/cart-discount | resolved | 3947 |  |
| groq:openai/gpt-oss-20b | cart/cart-discount | resolved | 3880 |  |
| gemini:gemini-3.5-flash-lite | cart/cart-discount | resolved | 4266 |  |
| openrouter:nvidia/nemotron-3.5-lightning:free | cart/cart-discount | resolved | 6473 |  |
