# Grid Anomaly Detection Agent

An agentic pipeline that ingests hourly electric grid load data (EIA-930,
MISO/PJM/SPP), detects anomalies with a classical ML model, and uses an LLM
agent — enriched with real historical weather data — to explain likely
causes and recommend actions, citing real MISO/NERC reliability
documentation via RAG. Exposed as a REST API with a Next.js dashboard.

## Safety framing (read before anything else)

- This is a **portfolio/demo project**, not a production grid-monitoring
  tool.
- The LLM's explanations are **hypotheses for human review**, not
  autonomous decisions — the agent never takes action, only recommends.
- **No real operational or non-public data is used.** All data is public
  (EIA-930 API, public NERC/MISO/FERC documents).

## Project structure

- `backend/` — Python pipeline: ingestion, feature engineering, anomaly
  detection (Isolation Forest / stretch LSTM autoencoder), RAG, weather
  enrichment, LangGraph agent, FastAPI API.
- `frontend/` — Next.js dashboard for investigating flagged anomalies and
  agent explanations.
- `spec.txt` — full project spec.

gRPC, Kubernetes, and BI-tool export were considered as stretch goals (see
`spec.txt` §7/§8) but have been dropped from scope in favor of solidifying
the core pipeline (test coverage, CI, Docker verification).

See `spec.txt` for architecture, milestones, and extension ideas.

## Benchmarks

Two benchmark scripts in `backend/` evaluate anomaly-detection upgrades against the baseline Isolation Forest (`grid_agent.models.isolation_forest.AnomalyDetector`):

- **`backend/eval_synthetic.py`** — 1-year synthetic MISO-scale hourly load (`8,760` rows) comparing the raw Isolation Forest baseline against a **4-week same-hour median residual + quantile GBDT (`HistGradientBoostingRegressor`, P01–P99) + deterministic 3-hour flatline rule**.
- **`backend/eval_real_miso.py`** — 2 years of real MISO EIA-930 hourly data (`2024–2025`, 35k+ records; `D` actual demand and `DF` day-ahead forecast), comparing the Isolation Forest baseline, the 4-week median + quantile GBDT + flatline rule, and the **day-ahead forecast-residual (`D - DF`) + quantile GBDT + deterministic flatline rule**.

On the real 2024–2025 MISO EIA-930 benchmark, the quantile GBDT anomaly detector with deterministic flatline rules lifts:

- **F1 score:** `0.65` → `0.83`
- **Precision:** `78%` → `92%`

over the 4-week median baseline.

## Development

```
make backend-dev   # run the FastAPI backend locally (needs backend/.venv)
make frontend-dev  # run the Next.js dashboard locally
make test          # pytest — backend/tests/
make lint          # ruff (backend) + eslint (frontend)
make docker-up     # docker compose up --build — both services together
```

CI (`.github/workflows/ci.yml`) runs the same lint/test commands on every
push. Both `docker-compose.yml` services build and have been verified to
run together — the frontend fetches from the backend over the internal
Docker network at container start.
