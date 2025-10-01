# Cortex Agent Pipeline (AutoGen) — Streamlit

A modular Streamlit app that orchestrates a Cortex + Snowflake–backed pipeline with AutoGen-style agents.

## 🚀 Quickstart

```bash
# 1) Create a virtualenv (recommended)
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate

# 2) Install deps
pip install -r requirements.txt

# 3) Provide Snowflake credentials
# In .streamlit/secrets.toml or environment variables:
# SNOWFLAKE_ACCOUNT=...
# SNOWFLAKE_USER=...
# SNOWFLAKE_PASSWORD=...
# SNOWFLAKE_ROLE=... (optional)
# SNOWFLAKE_WAREHOUSE=... (optional)
# SNOWFLAKE_DATABASE=... (optional)
# SNOWFLAKE_SCHEMA=... (optional)

# 4) Run
streamlit run app.py
```

## 📂 Structure

```
cortex_pipeline_app/
│── app.py
│── requirements.txt
│── README.md
│
├── core/
│   ├── __init__.py
│   ├── cortex_client.py
│   ├── agent.py
│   ├── helpers.py
│   └── pipeline.py
│
└── assets/
    └── styles.css
```

## ℹ️ Notes

- If the `autogen` package isn't installed, the app still runs; agents fall back to a light wrapper that routes prompts to Snowflake Cortex.
- All generation is executed against `snowflake.cortex.complete()` via SQL.
- Tabs organize the pipeline stages: interpretation → decomposition → analysis → SQL → validation → simulation → execution → tests → recommendations.
