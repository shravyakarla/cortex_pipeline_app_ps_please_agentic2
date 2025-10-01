import os
import re
import streamlit as st

def _get_secret(key: str, default: str | None = None) -> str | None:
    """Fetch from .streamlit/secrets.toml if present, else from .env"""
    try:
        return st.secrets[key]
    except Exception:
        return os.getenv(key, default)

def clean_sql(text: str) -> str:
    sql_match = re.search(r"```sql\s*\n([\s\S]*?)\n```", text, flags=re.IGNORECASE)
    if sql_match:
        return sql_match.group(1).strip()
    text = re.sub(r"^```[\w-]*\s*|\s*```$", "", text.strip(), flags=re.MULTILINE)
    return text.strip()

def get_table_columns(session, full_name):
    try:
        database, schema, table = full_name.split(".")
        query = f"""
            SELECT COLUMN_NAME, DATA_TYPE
            FROM {database}.INFORMATION_SCHEMA.COLUMNS
            WHERE UPPER(TABLE_SCHEMA) = UPPER('{schema}')
              AND (UPPER(TABLE_NAME) = UPPER('{table}') OR TABLE_NAME = '{table}')
            ORDER BY ORDINAL_POSITION
        """
        rows = session.sql(query).collect()
        return [(r["COLUMN_NAME"], r["DATA_TYPE"]) for r in rows]
    except Exception:
        return []


