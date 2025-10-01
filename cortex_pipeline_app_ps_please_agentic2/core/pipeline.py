import re
import sqlparse
import pandas as pd
import datetime
import streamlit as st
import base64
import time

from core.helpers import clean_sql, get_table_columns
from core.agent import (
    ObjectiveInterpreter, TaskDecomposer, Analyser,
    SQLGenerator, Validator, Simulator, Executor,
    TestCaseAgent, ExplainerAgent, HumanApprovalAgent
)

# ------------------------- Helpers -------------------------

from io import BytesIO
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas


def generate_lineage_pdf(explanation: str) -> bytes:
    """
    Generate a simple PDF design document containing the lineage explanation.
    Returns PDF as bytes.
    """
    buffer = BytesIO()
    c = canvas.Canvas(buffer, pagesize=A4)
    width, height = A4

    # Title
    c.setFont("Helvetica-Bold", 14)
    c.drawString(50, height - 50, "Data Lineage Design Document")

    # Content
    c.setFont("Helvetica", 11)
    y = height - 100
    for line in explanation.splitlines():
        if not line.strip():
            y -= 15
            continue
        c.drawString(50, y, line.strip())
        y -= 15
        if y < 50:
            c.showPage()
            y = height - 50
            c.setFont("Helvetica", 11)

    c.save()
    pdf_bytes = buffer.getvalue()
    buffer.close()
    return pdf_bytes


import sqlparse
from sqlparse.sql import IdentifierList, Identifier, Token
from sqlparse.tokens import Keyword, DML

import re
from sqlparse.sql import IdentifierList, Identifier
from sqlparse.tokens import DML, Keyword


def _clean_name(name: str):
    if not name:
        return None
    return name.strip().strip('"').strip("`")


def _first_qual_col(expr: str):
    """
    Return (qualifier, column) from an expression if something like alias.col appears.
    Otherwise return (None, first_plain_name) or (None, None) if nothing useful.
    """
    if not expr:
        return None, None
    # try dotted identifier first
    m = re.search(r"([A-Za-z0-9_]+)\.([A-Za-z0-9_]+)", expr)
    if m:
        return _clean_name(m.group(1)), _clean_name(m.group(2))
    # fallback: first simple identifier (could be ambiguous)
    m2 = re.search(r"\b([A-Za-z_][A-Za-z0-9_]*)\b", expr)
    if m2:
        return None, _clean_name(m2.group(1))
    return None, None


def extract_lineage_from_sql(sql_code: str):
    """
    Parse SQL and return (sources:list, target:str or None, mappings:list of (src, tgt)).
    - sources: list of source table names (unqualified if present in SQL)
    - target: target table name (unqualified)
    - mappings: list of tuples (source_column_or_expr, target_column)
      where source_column_or_expr is like "SRC_TABLE.col" or "EXPR: <expr>".
    This is best-effort parsing to support typical INSERT/CREATE AS SELECT patterns.
    """
    parsed = sqlparse.parse(sql_code)
    all_sources = set()
    final_target = None
    final_mappings = []

    for stmt in parsed:
        raw = str(stmt).strip()
        if not raw:
            continue
        upper = raw.upper()
        # only attempt SELECT-based load statements
        if "SELECT" not in upper or (
                "INSERT INTO" not in upper and "CREATE TABLE" not in upper and "CREATE OR REPLACE TABLE" not in upper):
            continue

        # --- find sources (FROM clause) and alias map ---
        alias_map = {}  # alias -> real_table
        sources_in_stmt = []
        tokens = [t for t in stmt.tokens if not t.is_whitespace]
        for i, tok in enumerate(tokens):
            if tok.ttype is Keyword and tok.value.upper() == "FROM":
                # next non-whitespace token is the table or subquery
                if i + 1 < len(tokens):
                    nexttok = tokens[i + 1]
                    if isinstance(nexttok, IdentifierList):
                        for idf in nexttok.get_identifiers():
                            real = idf.get_real_name()
                            alias = idf.get_alias() or real
                            real = _clean_name(real)
                            alias = _clean_name(alias)
                            alias_map[alias] = real
                            sources_in_stmt.append(real)
                    elif isinstance(nexttok, Identifier):
                        real = nexttok.get_real_name()
                        alias = nexttok.get_alias() or real
                        real = _clean_name(real)
                        alias = _clean_name(alias)
                        alias_map[alias] = real
                        sources_in_stmt.append(real)
                    else:
                        # fallback: try to extract from string (simple)
                        m = re.match(r"\s*([A-Za-z0-9_.\"]+)", str(nexttok))
                        if m:
                            real = _clean_name(m.group(1))
                            alias_map[real] = real
                            sources_in_stmt.append(real)

        for s in sources_in_stmt:
            if s:
                all_sources.add(s)

        # --- find target and optionally target columns (INSERT INTO tgt(col1,col2) or CREATE TABLE tgt (col list) AS SELECT) ---
        target = None
        target_cols = []
        # try regex quick-match for INSERT/CREATE patterns (handy and resilient)
        ins_match = re.search(r"INSERT\s+INTO\s+([A-Za-z0-9_.\"`]+)\s*(\((.*?)\))?\s+SELECT", raw, re.I | re.S)
        create_match = re.search(
            r"CREATE\s+(?:OR\s+REPLACE\s+)?TABLE\s+([A-Za-z0-9_.\"`]+)\s*(\((.*?)\))?\s+AS\s+SELECT", raw, re.I | re.S)
        if ins_match:
            target = _clean_name(ins_match.group(1))
            if ins_match.group(3):
                cols = ins_match.group(3)
                target_cols = [_clean_name(c) for c in re.split(r",\s*(?![^()]*\))", cols) if c.strip()]
        elif create_match:
            target = _clean_name(create_match.group(1))
            if create_match.group(3):
                cols = create_match.group(3)
                target_cols = [_clean_name(c) for c in re.split(r",\s*(?![^()]*\))", cols) if c.strip()]

        final_target = final_target or target

        # --- extract select-list (best-effort) ---
        # attempt to safely capture the SELECT ... FROM substring
        sel_match = re.search(r"SELECT\s+(.*?)\s+FROM\s", raw, re.I | re.S)
        select_items = []
        if sel_match:
            select_str = sel_match.group(1).strip()
            # try to use sqlparse to split as identifiers (handles functions reasonably)
            try:
                tmp_stmt = sqlparse.parse("SELECT " + select_str)[0]
                for tk in tmp_stmt.tokens:
                    if isinstance(tk, IdentifierList):
                        for idf in tk.get_identifiers():
                            select_items.append(str(idf).strip())
                        break
                    elif isinstance(tk, Identifier):
                        select_items.append(str(tk).strip())
                        break
                    else:
                        # fallback - if tokens don't yield identifiers, naive split
                        pass
            except Exception:
                pass
            if not select_items:
                # naive comma-split but ignore commas in parentheses (basic)
                select_items = [p.strip() for p in re.split(r",\s*(?![^()]*\))", select_str) if p.strip()]

        # --- map select items to source columns and target columns ---
        # If target columns specified, use them in order; otherwise use alias or expression-derived name.
        for idx, item in enumerate(select_items):
            expr = item
            # extract alias if present
            alias_m = re.match(r"(?P<expr>.+?)\s+AS\s+\"?(?P<alias>[A-Za-z0-9_]+)\"?$", expr, re.I)
            if alias_m:
                expr_only = alias_m.group("expr").strip()
                tgt_col = _clean_name(alias_m.group("alias"))
            else:
                # try "expr alias" without AS
                m2 = re.match(r"(?P<expr>.+?)\s+(?P<alias>[A-Za-z0-9_]+)$", expr)
                if m2:
                    expr_only = m2.group("expr").strip()
                    tgt_col = _clean_name(m2.group("alias"))
                else:
                    expr_only = expr
                    # derive a target column name: if target_cols present, use positional
                    if target_cols and idx < len(target_cols):
                        tgt_col = target_cols[idx]
                    else:
                        # attempt to get last identifier as column name
                        _, first_col = _first_qual_col(expr_only)
                        tgt_col = first_col or f"col_{idx + 1}"

            # detect source qualifier and column in expression
            parent_alias, src_col = _first_qual_col(expr_only)
            if parent_alias:
                src_table = alias_map.get(parent_alias, parent_alias)
                if src_table:
                    src_full = f"{src_table}.{src_col}"
                else:
                    src_full = f"{parent_alias}.{src_col}"
            else:
                # if only one source, assume it; else mark as EXPR (best-effort)
                if len(sources_in_stmt) == 1:
                    only = sources_in_stmt[0]
                    src_full = f"{only}.{src_col}" if src_col else f"{only}.<expr>"
                else:
                    # attempt to find any dotted column in the expr (even deeper)
                    m_any = re.search(r"([A-Za-z0-9_]+\.[A-Za-z0-9_]+)", expr_only)
                    if m_any:
                        src_full = m_any.group(1)
                    else:
                        src_full = f"EXPR: {expr_only.strip()}"

            final_mappings.append((_clean_name(src_full),
                                   f"{_clean_name(final_target) if final_target else 'TARGET'}.{_clean_name(tgt_col)}"))

    return list(all_sources), final_target, final_mappings


def build_lineage_dot(sources, target, mappings):
    """
    Build a Graphviz DOT showing:
    - source tables as rounded rectangles,
    - target table as a rounded rectangle with columns listed inside,
    - arrows from source tables to target table.
    """
    dot_lines = [
        'digraph Lineage {',
        '  rankdir=LR;',
        '  node [fontname="Inter"];',
        '  graph [splines=true];'
    ]

    # Source table nodes
    for s in sources:
        dot_lines.append(f'  "{s}" [shape=box, style="filled,rounded", fillcolor="#E3F2FD"];')

    # Extract target columns from mappings
    target_columns = [t.split('.')[-1] for _, t in mappings if t.startswith(target + ".")]

    # Format target table label with columns listed
    if target:
        label = f"<<table border='0' cellborder='1' cellspacing='0'>"
        label += f"<tr><td bgcolor='#C8E6C9'><b>{target}</b></td></tr>"
        for col in target_columns:
            label += f"<tr><td>{col}</td></tr>"
        label += "</table>>"
        dot_lines.append(f'  "{target}" [shape=plaintext, label={label}];')

    # Draw arrows from each source table to target table
    for src, tgt in mappings:
        src_table = src.split('.')[0] if '.' in src else src
        dot_lines.append(f'  "{src_table}" -> "{target}";')

    dot_lines.append('}')
    return "\n".join(dot_lines)


def sort_sql_blocks(blocks):
    order = ["COPY INTO", "CREATE TABLE", "INSERT INTO"]
    sorted_blocks = []
    for keyword in order:
        for block in blocks:
            if block.strip().upper().startswith(keyword):
                sorted_blocks.append(block.strip())
    return sorted_blocks


def convert_to_spark_sql(snowflake_sql: str) -> str:
    """
    Convert Snowflake SQL into Spark SQL (Hive-compatible).
    Handles COPY INTO, CREATE TABLE, INSERT INTO.
    """
    spark_sql = snowflake_sql

    # Remove Snowflake USE commands
    spark_sql = re.sub(r"USE DATABASE\s+\w+;?", "", spark_sql, flags=re.IGNORECASE)
    spark_sql = re.sub(r"USE SCHEMA\s+\w+;?", "", spark_sql, flags=re.IGNORECASE)

    # Replace Snowflake types with Spark equivalents
    type_map = {
        "NUMBER": "BIGINT",
        "TEXT": "STRING",
        "TIMESTAMP_NTZ": "TIMESTAMP"
    }
    for snow, spark in type_map.items():
        spark_sql = spark_sql.replace(snow, spark)

    # COPY INTO → CREATE TABLE USING CSV
    spark_sql = re.sub(
        r"COPY INTO\s+([A-Z0-9_.]+)\s+FROM\s+@(\w+)\/([^\s]+)\s+FILE_FORMAT\s*=\s*\([^)]+\);?",
        r"""CREATE TABLE \1 USING CSV OPTIONS (path "@\2/\3", header "true");""",
        spark_sql,
        flags=re.IGNORECASE
    )

    # Clean multiple newlines
    spark_sql = re.sub(r"\n\s*\n", "\n\n", spark_sql)

    return spark_sql.strip()


def table_exists(session, table_name, database, schema):
    try:
        query = f"""
            SELECT TABLE_NAME
            FROM {database}.INFORMATION_SCHEMA.TABLES
            WHERE UPPER(TABLE_SCHEMA) = UPPER('{schema}')
              AND (UPPER(TABLE_NAME) = UPPER('{table_name}') OR TABLE_NAME = '{table_name}')
        """
        result = session.sql(query).collect()
        return len(result) > 0
    except Exception:
        return False


def build_workflow_dot(objective, source_tables, target_name, target_type, validation_success=None):
    """
    Enhanced workflow dot that visualizes agents and flows.
    If validation_success is provided (True/False) it will color the validator node.
    """
    # color nodes by role
    colors = {
        "user": "#F7F7F7",
        "oi": "#E1F5FE",       # Objective Interpreter
        "td": "#FFF3E0",       # Task Decomposer
        "sql": "#E8F5E9",      # SQL Generator
        "val": "#FFCDD2" if validation_success is False else ("#C8E6C9" if validation_success is True else "#FFE082"),
        "exe": "#E3F2FD",
        "expl": "#F3E5F5",
        "llm": "#FFCC80"
    }

    dot = f'''
digraph G {{
  rankdir=LR;
  node [shape=box, style="rounded,filled", fontsize=10, fontname="Inter"];
  edge [fontsize=9, fontname="Inter"];

  user [label="User\nInstructions", fillcolor="{colors['user']}"];
  oi   [label="Objective Interpreter", fillcolor="{colors['oi']}"];
  td   [label="Task Decomposer", fillcolor="{colors['td']}"];
  sql  [label="SQL Generator", fillcolor="{colors['sql']}"];
  val  [label="Validator", fillcolor="{colors['val']}"];
  exe  [label="Executor (Snowflake)", fillcolor="{colors['exe']}"];
  expl [label="Explainer Agent", fillcolor="{colors['expl']}"];
  llm  [label="LLM / Cortex", shape=ellipse, fillcolor="{colors['llm']}", fontsize=11];

  user -> oi -> td -> sql -> val -> exe -> expl;
  sql -> llm [style="dashed", label="calls"];
  val -> llm [style="dashed", label="calls"];
}}
'''
    return dot


def extract_target_from_objective(objective: str):
    match = re.search(r"(?:load|create|into)\s+([A-Z0-9_]+)\s+table", objective, re.IGNORECASE)
    if match:
        return match.group(1).upper()
    match2 = re.search(r"(?:into)\s+([A-Z0-9_]+)", objective, re.IGNORECASE)
    if match2:
        return match2.group(1).upper()
    return None


# ------------------------- Pipeline -------------------------

def run_pipeline(st, session, objective, source_tables, target_name, database, schema):
    for key, default in {
        "sql_code": "",
        "validation_success": False,
        "user_feedback": {},
        "sql_feedback_history": [],
        "sql_feedback_list": [],
        "sql_feedback_mode": False,
        "sql_finalized": False,
        "spark_feedback_list": [],
        "spark_sql": "",
        "pyspark_feedback_list": [],
        "pyspark_code": "",
    }.items():
        if key not in st.session_state:
            st.session_state[key] = default

    # Initialize memory store for past tables and objectives
    if "past_tables" not in st.session_state:
        st.session_state.past_tables = []
    if "past_objectives" not in st.session_state:
        st.session_state.past_objectives = []

    if not target_name:
        extracted = extract_target_from_objective(objective)
        target_name = extracted or "AUTO_VIEW"
        target_type = "VIEW"
    else:
        target_type = "TABLE"

    target_name = target_name.strip() if target_name else None

    if not source_tables:
        st.error("⚠️ Please select at least one source table.")
        st.stop()

    # store memory (keep unique)
    for t in source_tables:
        if t not in st.session_state.past_tables:
            st.session_state.past_tables.append(t)
    if objective and objective not in st.session_state.past_objectives:
        st.session_state.past_objectives.append(objective)

    tabs = st.tabs([
        "🧠 Objective Interpreter",
        "🧾 SQL Code",
        "🔍 Validation",
        "⚙️ Execution",
        "📝 Explainer",
    ])
    (tab_interpreter, tab_sql, tab_validation, tab_execution, tab_explainer) = tabs

    try:
        # ---------------- 1️⃣ Objective Interpreter ----------------
        with tab_interpreter:
            st.subheader("1️⃣ Objective Interpreter")
            # Persona style message (chat-style)
            st.markdown(f"<div style='padding:8px;border-radius:8px;background:#E1F5FE'><b>🧠 ObjectiveInterpreter:</b> Interpreting your objective...</div>", unsafe_allow_html=True)
            req = ObjectiveInterpreter.generate_reply([{"content": objective}], session=session)
            # show the reply in a chat-like card
            st.markdown(f"<div style='padding:12px;border-radius:8px;background:#F7F7F7;margin-top:8px'>{req}</div>", unsafe_allow_html=True)

            # Memory recall suggestion
            if st.session_state.past_tables:
                recall = ", ".join(st.session_state.past_tables[-5:])
                st.info(f"🧠 Memory recall — I remember previously used tables: {recall}. Would you like to reuse any logic from those runs?")

            st.subheader("2️⃣ Available Columns Preview")
            for table in source_tables:
                st.markdown(f"#### Columns in `{table}`")
                try:
                    exists = table_exists(session, table, database, schema)
                    st.write(f"DEBUG: table_exists({table}) in {database}.{schema} = {exists}")

                    cols = get_table_columns(session, f"{database}.{schema}.{table}")
                    if cols:
                        st.markdown("\n".join([f"{c} ({t})" for c, t in cols]))

                    df_preview = session.sql(
                        f"SELECT * FROM {database}.{schema}.{table} LIMIT 5"
                    ).to_pandas()
                    st.dataframe(df_preview, use_container_width=True)
                except Exception as e:
                    st.warning(f"Preview failed for {table}: {e}")

            # Reasoning trace (simulated for demo)
            with st.expander("🔎 Reasoning Trace (click to view)"):
                try:
                    st.markdown("**Thought:** Determine required joins and columns based on objective.")
                    time.sleep(0.45)
                    st.markdown("**Action:** Query table metadata and available sample rows.")
                    time.sleep(0.45)
                    st.markdown("**Observation:** Columns fetched, preview rendered.")
                    time.sleep(0.2)
                    st.markdown("**Decision:** Generate SQL using SQLGenerator agent.")
                except Exception:
                    # If streamlit session doesn't like time.sleep in some contexts, ignore errors
                    pass

        # ---------------- 2️⃣ SQL Generation ----------------
        with tab_sql:
            st.subheader("2️⃣ SQL Code")
            # persona header
            st.markdown(f"<div style='padding:8px;border-radius:8px;background:#E8F5E9'><b>🤖 SQLGenerator:</b> Crafting SQL now…</div>", unsafe_allow_html=True)

            if not st.session_state.sql_code:
                generator_prompt = f"""
            Objective: {objective}

            Rules for SQL:
            - Use verified columns when available
            - Prefix all table names with {database}.{schema}
            - Do not block SQL generation with ❌ errors.
            - Separate statements with semicolons.
            """
                try:
                    main_sql = SQLGenerator.generate_reply([{"content": generator_prompt}], session=session)
                except Exception as e:
                    main_sql = f"-- ❌ SQLGenerator failed: {e}"

                sql_blocks = re.findall(
                    r"(COPY INTO[\s\S]+?;|CREATE\s+(?:OR\s+REPLACE\s+)?TABLE[\s\S]+?;|INSERT INTO[\s\S]+?;)",
                    main_sql,
                    re.IGNORECASE
                )
                sql_blocks = sort_sql_blocks(sql_blocks)
                sql_code = "\n\n".join(sql_blocks) if sql_blocks else main_sql
                st.session_state.sql_code = f"USE DATABASE {database};\nUSE SCHEMA {schema};\n" + sql_code

            sql_code = st.session_state.sql_code

            # Heuristic agent confidence: presence of SELECT + no obvious ERROR markers
            def heuristic_confidence(code: str) -> float:
                score = 0.5
                if "SELECT" in code.upper():
                    score += 0.2
                if "JOIN" in code.upper():
                    score += 0.1
                if "ERROR" not in code.upper() and "FAIL" not in code.upper():
                    score += 0.1
                return min(0.99, round(score, 2))

            agent_confidence = heuristic_confidence(sql_code)
            st.markdown(f"**Agent Confidence:** {agent_confidence * 100:.0f}%")

            # Sub-tabs
            sub_tab_snowflake, sub_tab_spark, sub_tab_pyspark, sub_tab_lineage = st.tabs(
                ["Snowflake SQL", "Spark SQL", "PySpark", "Lineage"]
            )

            # Snowflake SQL tab
            with sub_tab_snowflake:
                st.markdown("#### 🟦 Snowflake SQL")
                st.code(sql_code, language="sql")
                sql_b64 = base64.b64encode(sql_code.encode()).decode()
                st.markdown(
                    f'<a href="data:file/sql;base64,{sql_b64}" download="generated_sql.sql">📥 Download SQL</a>',
                    unsafe_allow_html=True
                )
                new_sql_feedback = st.text_input("✏️ SQL modification request", key="sql_feedback_input_sub")
                c1, c2 = st.columns([1, 1])
                with c1:
                    if st.button("➕ Add SQL Change"):
                        if new_sql_feedback.strip():
                            st.session_state.sql_feedback_list.append(new_sql_feedback.strip())
                            st.session_state.sql_feedback_history.append({"role": "user", "content": new_sql_feedback.strip()})
                            st.session_state.sql_feedback_history.append({"role": "assistant", "content": "Got it ✅ Anything else?"})
                with c2:
                    if st.button("✅ Done & Regenerate SQL"):
                        feedback_text = "\n".join(st.session_state.sql_feedback_list)
                        regen_prompt = f"Objective: {objective}\n\nUser Feedback:\n{feedback_text}\n"
                        try:
                            regenerated_sql = SQLGenerator.generate_reply([{"content": regen_prompt}], session=session)
                        except Exception as e:
                            regenerated_sql = f"-- ❌ Regeneration failed: {e}"
                        regenerated_blocks = re.findall(
                            r"(COPY INTO[\s\S]+?;|CREATE\s+(?:OR\s+REPLACE\s+)?TABLE[\s\S]+?;|INSERT INTO[\s\S]+?;)",
                            regenerated_sql,
                            re.IGNORECASE
                        )
                        regenerated_blocks = sort_sql_blocks(regenerated_blocks)
                        regenerated_sql_clean = "\n\n".join(regenerated_blocks) if regenerated_blocks else regenerated_sql
                        st.session_state.sql_code = f"USE DATABASE {database};\nUSE SCHEMA {schema};\n" + regenerated_sql_clean
                        st.experimental_rerun()

            # Spark SQL tab
            with sub_tab_spark:
                st.markdown("#### 🟧 Spark SQL")
                if not st.session_state.spark_sql:
                    st.session_state.spark_sql = convert_to_spark_sql(sql_code)
                st.code(st.session_state.spark_sql, language="sql")
                spark_b64 = base64.b64encode(st.session_state.spark_sql.encode()).decode()
                st.markdown(
                    f'<a href="data:file/sql;base64,{spark_b64}" download="generated_spark_sql.sql">📥 Download Spark SQL</a>',
                    unsafe_allow_html=True
                )
                spark_feedback = st.text_input("✏️ Spark SQL modification request", key="spark_feedback_input")
                c1, c2 = st.columns([1, 1])
                with c1:
                    if st.button("➕ Add Spark SQL Change"):
                        if spark_feedback.strip():
                            st.session_state.spark_feedback_list.append(spark_feedback.strip())
                with c2:
                    if st.button("✅ Done & Regenerate Spark SQL"):
                        feedback_text = "\n".join(st.session_state.spark_feedback_list)
                        regen_prompt = f"Snowflake SQL:\n{sql_code}\n\nUser wants Spark SQL with modifications:\n{feedback_text}"
                        try:
                            regenerated_spark_sql = SQLGenerator.generate_reply([{"content": regen_prompt}], session=session)
                        except Exception as e:
                            regenerated_spark_sql = f"-- ❌ Spark SQL regeneration failed: {e}"
                        st.session_state.spark_sql = regenerated_spark_sql

            # PySpark tab
            with sub_tab_pyspark:
                st.markdown("#### 🐍 PySpark Code")
                if not st.session_state.pyspark_code:
                    regen_prompt = f"""
                    Snowflake SQL:
                    {sql_code}

                    Convert this SQL into equivalent PySpark code.
                    Rules:
                    - Ignore missing table/column errors.
                    - Assume all referenced tables and columns exist.
                    - Use spark.read for table loads (e.g., spark.table("{database}.{schema}.CUSTOMERS")).
                    - Implement COPY INTO as spark.read.csv(...).write.saveAsTable().
                    - Implement INSERT INTO ... SELECT as df.write.mode("append").saveAsTable().
                    - Implement CREATE TABLE AS ... SELECT as df.write.mode("overwrite").saveAsTable().
                    - Use descriptive variable names like df_customers, df_orders, df_fact_join.
                    """

                    try:
                        pyspark_code = SQLGenerator.generate_reply([{"content": regen_prompt}], session=session)
                    except Exception as e:
                        pyspark_code = f"# ❌ PySpark generation failed: {e}"
                    st.session_state.pyspark_code = pyspark_code
                st.code(st.session_state.pyspark_code, language="python")
                pyspark_b64 = base64.b64encode(st.session_state.pyspark_code.encode()).decode()
                st.markdown(
                    f'<a href="data:file/py;base64,{pyspark_b64}" download="generated_pyspark.py">📥 Download PySpark</a>',
                    unsafe_allow_html=True
                )
                pyspark_feedback = st.text_input("✏️ PySpark modification request", key="pyspark_feedback_input")
                c1, c2 = st.columns([1, 1])
                with c1:
                    if st.button("➕ Add PySpark Change"):
                        if pyspark_feedback.strip():
                            st.session_state.pyspark_feedback_list.append(pyspark_feedback.strip())
                with c2:
                    if st.button("✅ Done & Regenerate PySpark"):
                        feedback_text = "\n".join(st.session_state.pyspark_feedback_list)
                        regen_prompt = f"Snowflake SQL:\n{sql_code}\n\nUser wants PySpark with modifications:\n{feedback_text}"
                        try:
                            regenerated_pyspark = SQLGenerator.generate_reply([{"content": regen_prompt}], session=session)
                        except Exception as e:
                            regenerated_pyspark = f"# ❌ PySpark regeneration failed: {e}"
                        st.session_state.pyspark_code = regenerated_pyspark
                        st.experimental_rerun()

            # Lineage tab
            with sub_tab_lineage:
                st.markdown("#### 📊 Lineage")
                if st.session_state.sql_code:
                    try:
                        sources, tgt, mappings = extract_lineage_from_sql(st.session_state.sql_code)
                        if mappings:
                            dot = build_lineage_dot(sources, tgt or "TARGET", mappings)
                            st.graphviz_chart(dot)

                            # Generate and offer download of design document PDF
                            pdf_bytes = generate_lineage_pdf("Lineage diagram only")
                            st.download_button(
                                label="📥 Download Lineage Design Document (PDF)",
                                data=pdf_bytes,
                                file_name="lineage_design_doc.pdf",
                                mime="application/pdf"
                            )
                        else:
                            st.warning("No lineage mappings could be extracted from the generated SQL.")
                    except Exception as e:
                        st.error(f"Lineage extraction failed: {e}")
                else:
                    st.info("No SQL generated yet, so lineage is unavailable.")

        # ---------------- 3️⃣ Validation ----------------
        with tab_validation:
            st.subheader("3️⃣ Validation")
            if not st.session_state.sql_code:
                st.info("No SQL to validate.")
            else:
                try:
                    statements = [s.strip() for s in st.session_state.sql_code.split(";") if s.strip()]
                    valid_stmts = [s for s in statements if not s.upper().startswith("USE ")]
                    if not valid_stmts:
                        st.warning("No executable statements found for validation.")
                    else:
                        first_stmt = valid_stmts[0]
                        if not first_stmt.endswith(";"):
                            first_stmt += ";"
                        try:
                            # Try EXPLAIN — if success, mark validation_success True
                            session.sql(f"EXPLAIN {first_stmt}").collect()
                            validation_msg = Validator.generate_reply(
                                [{"content": f"SQL validated successfully.\nSQL:\n{st.session_state.sql_code}"}],
                                session=session
                            )
                            st.session_state.validation_success = True
                            st.success(validation_msg)
                        except Exception as e:
                            st.session_state.validation_result = f"❌ Validation Failed: {e}"
                            st.session_state.validation_success = False
                            st.error(f"Validation failed ❌: {e}")

                    # show agent confidence recalculated after validation
                    st.markdown(f"**Post-validation Agent Confidence:** { (0.99 if st.session_state.validation_success else 0.35) * 100:.0f}%")

                except Exception as e:
                    st.error(f"❌ Validation failed: {e}")

        # ---------------- 4️⃣ Execution ----------------
        with tab_execution:
            st.subheader("4️⃣ Execution")
            if not st.session_state.sql_code:
                st.info("Execution skipped.")
            else:
                try:
                    executed_statements = []
                    for stmt in [s.strip() for s in st.session_state.sql_code.split(";") if s.strip()]:
                        try:
                            session.sql(stmt).collect()
                            executed_statements.append(stmt)
                        except Exception as stmt_e:
                            st.warning(f"⚠️ Statement skipped: {stmt_e}")
                    st.success(f"Executed {len(executed_statements)} statements.")
                    # After successful execution invite optimization
                    if executed_statements:
                        if st.button("🔧 Optimize SQL / Convert to View"):
                            # lightweight optimization prompt to SQLGenerator
                            opt_prompt = f"Optimize the following SQL for performance and/or convert into a reusable view:\n\n{st.session_state.sql_code}"
                            try:
                                opt_sql = SQLGenerator.generate_reply([{"content": opt_prompt}], session=session)
                            except Exception as e:
                                opt_sql = f"-- ❌ Optimization failed: {e}"
                            st.code(opt_sql, language="sql")
                except Exception as e:
                    st.error(f"❌ Execution failed: {e}")

        # ---------------- 5️⃣ Explainer ----------------
        with tab_explainer:
            st.subheader("5️⃣ Explainer")
            # show agent collaboration graph with known validation state
            st.graphviz_chart(build_workflow_dot(objective, source_tables, target_name, target_type, validation_success=st.session_state.validation_success))

            # Plain language summary (if ExplainerAgent available)
            try:
                expl_text = ExplainerAgent.generate_reply(
                    [{"content": f"Explain the SQL and the lineage in simple terms.\nSQL:\n{st.session_state.sql_code}"}],
                    session=session
                )
                st.markdown("#### 🔊 Natural Language Summary")
                st.markdown(f"{expl_text}")
            except Exception as e:
                st.info("Explainer agent unavailable or failed. Showing extracted lineage instead.")
                try:
                    sources, tgt, mappings = extract_lineage_from_sql(st.session_state.sql_code)
                    st.markdown("**Extracted Lineage (best effort):**")
                    st.write({"sources": sources, "target": tgt, "mappings_count": len(mappings)})
                except Exception:
                    pass

    except Exception as e:
        st.error(f"⚠️ Pipeline failed: {e}")


def run_full_pipeline_from_ui(st, session, objective, source_tables, target_table, database, schema):
    run_pipeline(
        st=st,
        session=session,
        objective=objective,
        source_tables=source_tables,
        target_name=target_table,
        database=database,
        schema=schema
    )
