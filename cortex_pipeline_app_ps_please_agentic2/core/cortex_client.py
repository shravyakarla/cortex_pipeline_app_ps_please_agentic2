import os
import streamlit as st
from snowflake.snowpark import Session

def init_snowflake_session(warehouse, database, schema):
    """Initialize Snowflake session from secrets.toml or .env"""
    try:
        # Try secrets.toml first, fallback to env
        try:
            account = st.secrets["SNOWFLAKE_ACCOUNT"]
            user = st.secrets["SNOWFLAKE_USER"]
            password = st.secrets["SNOWFLAKE_PASSWORD"]
            role = st.secrets.get("SNOWFLAKE_ROLE", None)
        except Exception:
            account = os.getenv("SNOWFLAKE_ACCOUNT")
            user = os.getenv("SNOWFLAKE_USER")
            password = os.getenv("SNOWFLAKE_PASSWORD")
            role = os.getenv("SNOWFLAKE_ROLE")

        if not (account and user and password):
            st.warning("⚠️ Missing Snowflake credentials (account/user/password).")
            return None

        connection_parameters = {
            "account": account,
            "user": user,
            "password": password,
            "warehouse": warehouse,
            "database": database,
            "schema": schema,
        }

        session = Session.builder.configs(connection_parameters).create()

        if role:
            session.sql(f"USE ROLE {role}").collect()
        session.use_warehouse(warehouse)
        session.use_database(database)
        session.use_schema(schema)

        return session

    except Exception as e:
        st.error(f"❌ Connection failed: {e}")
        return None

def cortex_complete(session, prompt: str, model: str = "openai-gpt-4.1") -> str:
    """Call Snowflake Cortex model for completion"""
    query = f"""
        SELECT snowflake.cortex.complete(
            '{model}',
            '{prompt.replace("'", "''")}'
        ) AS RESPONSE
    """
    try:
        result = session.sql(query).collect()
        return result[0]["RESPONSE"] if result else ""
    except Exception as e:
        return f"Error calling Cortex: {e}"
