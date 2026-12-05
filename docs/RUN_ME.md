# Run this and paste the outputs back

Run from the repository root. Copy the **full terminal output** of each step (or at least the last 40 lines and any error).

```bash
cp .env.example .env
docker compose up -d --build            # (1) then:  docker compose ps
curl -s localhost:8090/healthz ; curl -s localhost:8091/healthz
make seed                               # (2) run it twice: it must be safe to repeat
make test 2>&1 | tail -80               # (3)
python3 kit/check_core.py               # (4) fixture mode
python3 kit/evaluate.py --out results/dev.jsonl     # (5)  (fixture; will not pass every paraphrase)
python3 scripts/eval_report.py results/dev.jsonl
python3 scripts/drill.py                # (6) failure/recovery drill (restarts api+worker)
docker compose logs --tail=60 api worker   # (7) only if something failed
```

Real-model part (after you have a provider, key and model name allowed by the recruiter):

```bash
# in .env:  LLM_MODE=live  LLM_BASE_URL=https://.../v1  LLM_API_KEY=...  LLM_MODEL=...
docker compose up -d --force-recreate worker
docker compose logs --tail=5 worker      # must print mode=live provider=... model=... config_hash=...
LLM_BASE_URL=... LLM_API_KEY=... LLM_MODEL=... python3 scripts/llm_preflight.py
python3 kit/evaluate.py --out results/dev-live.jsonl         # tune prompt/retrieval ONLY here
python3 scripts/eval_report.py results/dev-live.jsonl --in-rate X --out-rate Y
# freeze: git commit; note `config_hash`. Then run the audit ONCE:
python3 kit/evaluate.py --cases kit/data/audit.jsonl --out results/audit.jsonl
python3 scripts/eval_report.py results/audit.jsonl --in-rate X --out-rate Y
```

Do not edit anything under `kit/`. If you tune after the audit run, keep `results/audit.jsonl` and label later files `tuned`.
