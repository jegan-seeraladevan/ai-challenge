# Retrieval ablation (40 golden questions)

| Step | recall@5 | MRR | Kept? |
|---|---|---|---|
| baseline (Ch 4: fixed chunks, dense only) | 0.825 | 0.730 | yes |
| + structure-aware chunks | 0.875 | 0.763 | yes |
| + catalog indexed | 0.900 | 0.747 | yes |
| + hybrid BM25 + dense (RRF) | 0.875 | 0.817 | no |
| + rerank 20 -> 5 (cross-encoder) | 0.925 | 0.812 | yes |
| + query rewriting | 0.975 | 0.844 | yes |
| + recency (latest effective date) | 0.975 | 0.860 | yes |
| + hybrid BM25 + dense (RRF), re-tried on the final pipeline | 1.000 | 0.854 | yes |

Recall@5 by question type:

| Step | contradiction | follow-up | paraphrase | policy | sku | table |
|---|---|---|---|---|---|---|
| baseline (Ch 4: fixed chunks, dense only) | 1.00 | 0.50 | 0.50 | 0.95 | 0.00 | 1.00 |
| + structure-aware chunks | 1.00 | 0.75 | 1.00 | 0.95 | 0.00 | 1.00 |
| + catalog indexed | 1.00 | 0.50 | 1.00 | 0.95 | 0.67 | 1.00 |
| + hybrid BM25 + dense (RRF) | 1.00 | 0.50 | 0.50 | 0.95 | 0.67 | 1.00 |
| + rerank 20 -> 5 (cross-encoder) | 1.00 | 0.50 | 1.00 | 1.00 | 0.67 | 1.00 |
| + query rewriting | 1.00 | 1.00 | 1.00 | 1.00 | 0.67 | 1.00 |
| + recency (latest effective date) | 1.00 | 1.00 | 1.00 | 1.00 | 0.67 | 1.00 |
| + hybrid BM25 + dense (RRF), re-tried on the final pipeline | 1.00 | 1.00 | 1.00 | 1.00 | 1.00 | 1.00 |

Best pipeline: structured chunks + catalog + hybrid + rerank + rewrite + recency
